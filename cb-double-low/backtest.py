#!/usr/bin/env python3
"""可转债双低轮动策略回测引擎

策略: 双低值 = 转债价格 + 转股溢价率(%), 每周最后一个交易日轮动, 等权持有前 N_HOLD 只
风控: 价格区间 / 溢价率上限 / 评级下限 / 剔除ST / 剔除临期债 / 缓冲带降换手
成本: 单边 0.1% (佣金+滑点)

用法:
  python3 backtest.py            # 基准参数(g3) + 三组变体
数据: 先跑 fetch_history.py; 读 $DISTILL_CACHE/hist/ 与 cb_list_raw.json
"""
import json, os, glob
import pandas as pd
import numpy as np

CACHE = os.environ.get("DISTILL_CACHE",
                       os.path.expanduser("~/.cache/distill/cb-double-low"))
OUT = os.environ.get("DISTILL_OUT", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
HIST_DIR = os.path.join(CACHE, "hist")

# ---------- 参数 (g3 稳健版) ----------
START = "2021-01-01"
END = "2026-10-14"
N_HOLD = 15           # 持仓数量
BUFFER = 30           # 排名缓冲带: 跌出前 BUFFER 才卖
PRICE_CAP = 120.0     # 买入价格上限
PRICE_FLOOR = 95.0    # 买入价格下限(排除信用危机债)
PREMIUM_CAP = 30.0    # 转股溢价率上限(%)
EXIT_PRICE = 135.0    # 调仓日强制卖出价
MIN_LIST_DAYS = 10    # 上市最少自然日
MIN_REMAIN_DAYS = 90  # 距到期最少自然日
MIN_RATING = {"AA-": 1, "AA": 2, "AA+": 3, "AAA": 4}   # 评级 >= AA-
COST = 0.001          # 单边成本

def load_data():
    archive = json.load(open(os.path.join(CACHE, "cb_list_raw.json")))
    meta = {r["SECURITY_CODE"]: r for r in archive
            if r["TRADE_MARKET"] in ("CNSESH", "CNSESZ") and r.get("LISTING_DATE")}
    frames = []
    for f in glob.glob(os.path.join(HIST_DIR, "*.csv")):
        code = os.path.basename(f)[:-4]
        if code not in meta:
            continue
        df = pd.read_csv(f)
        if df.empty:
            continue
        df["code"] = code
        frames.append(df)
    df = pd.concat(frames, ignore_index=True)
    df["DATE"] = pd.to_datetime(df["DATE"]).dt.normalize()
    df["FCLOSE"] = pd.to_numeric(df["FCLOSE"], errors="coerce")
    # 注意: SWAPOR 接口返回即为百分数 (30.5 = 30.5%), 不要乘 100
    df["SWAPOR"] = pd.to_numeric(df["SWAPOR"], errors="coerce")
    df = df.dropna(subset=["FCLOSE"])
    px = df.pivot_table(index="DATE", columns="code", values="FCLOSE")
    pm = df.pivot_table(index="DATE", columns="code", values="SWAPOR")
    return px.sort_index(), pm.sort_index(), meta

def rating_ok(r):
    return MIN_RATING.get(str(r.get("RATING") or ""), 0) >= 1

def name_ok(r):
    nm = str(r.get("SECURITY_SHORT_NAME") or "")
    return ("ST" not in nm.upper()) and ("退" not in nm)

def run_backtest(px, pm, meta, label="g3", quiet=False):
    dates = px.index[(px.index >= START) & (px.index <= END)]
    px_ff = px.ffill()
    codes = list(px.columns)
    list_date = {c: pd.Timestamp(meta[c]["LISTING_DATE"]) for c in codes}
    expire = {c: pd.Timestamp(meta[c]["EXPIRE_DATE"]) for c in codes
              if meta[c].get("EXPIRE_DATE")}
    rating_ok_map = {c: rating_ok(meta[c]) for c in codes}
    name_ok_map = {c: name_ok(meta[c]) for c in codes}

    week_key = pd.Series(dates.isocalendar().week, index=dates)
    year_key = pd.Series(dates.isocalendar().year, index=dates)
    is_rebal = (week_key.ne(week_key.shift(-1)) | year_key.ne(year_key.shift(-1))).values
    is_rebal[-1] = True

    cash, units = 1_000_000.0, {}
    equity_curve, trades = [], []
    pending_delist = {}

    for di, dt in enumerate(dates):
        port_val = 0.0
        for c in list(units):
            p_today = px.at[dt, c] if c in px.columns else np.nan
            if pd.isna(p_today):
                pending_delist[c] = pending_delist.get(c, 0) + 1
                if pending_delist[c] > 5:  # 退市: 按最后可得价卖出
                    last_p = px_ff.at[dt, c]
                    cash += units.pop(c) * last_p * (1 - COST)
                    trades.append((dt, "SELL_DELIST", c, last_p))
                    pending_delist.pop(c, None)
                    continue
                port_val += units[c] * px_ff.at[dt, c]
            else:
                pending_delist.pop(c, None)
                port_val += units[c] * p_today
        equity_curve.append((dt, cash + port_val))

        if not is_rebal[di]:
            continue

        row_p, row_pm = px.loc[dt], pm.loc[dt]
        cand = []
        for c in codes:
            p = row_p.get(c)
            if pd.isna(p):
                continue
            pr = row_pm.get(c)
            if pd.isna(pr):
                continue
            if (dt - list_date[c]).days < MIN_LIST_DAYS:
                continue
            ex = expire.get(c)
            if ex is not None and (ex - dt).days < MIN_REMAIN_DAYS:
                continue
            if not (rating_ok_map[c] and name_ok_map[c]):
                continue
            if not (PRICE_FLOOR <= p <= PRICE_CAP) or pr > PREMIUM_CAP:
                continue
            cand.append((c, p + pr))
        if not cand:
            continue
        cand.sort(key=lambda x: x[1])
        rank = {c: i + 1 for i, (c, _) in enumerate(cand)}
        top = [c for c, _ in cand[:N_HOLD]]

        for c in list(units):
            p = row_p.get(c)
            sell = (pd.isna(p) or rank.get(c, 10 ** 9) > BUFFER
                    or (not pd.isna(p) and p > EXIT_PRICE))
            if sell:
                sp = p if not pd.isna(p) else px_ff.at[dt, c]
                cash += units.pop(c) * sp * (1 - COST)
                trades.append((dt, "SELL", c, sp))

        need = [c for c in top if c not in units]
        total = cash + sum(units[c] * row_p[c] for c in units if not pd.isna(row_p.get(c)))
        if need:
            slot_val = total / N_HOLD
            for c in need:
                if cash < slot_val * 0.5:
                    break
                buy_val = min(slot_val, cash)
                qty = buy_val * (1 - COST) / row_p[c]
                cash -= buy_val
                units[c] = qty
                trades.append((dt, "BUY", c, row_p[c]))

    eq = pd.Series(dict(equity_curve)).sort_index()
    ret = eq.pct_change().dropna()
    years = (eq.index[-1] - eq.index[0]).days / 365.25
    ann = (eq.iloc[-1] / eq.iloc[0]) ** (1 / years) - 1
    mdd = (eq / eq.cummax() - 1).min()
    sharpe = ret.mean() / ret.std() * np.sqrt(252) if ret.std() > 0 else np.nan
    if not quiet:
        print(f"[{label}] 期末净值 {eq.iloc[-1]/eq.iloc[0]:.3f} | 年化 {ann*100:.1f}% | "
              f"最大回撤 {mdd*100:.1f}% | 夏普 {sharpe:.2f} | 交易 {len(trades)} 笔")
    os.makedirs(OUT, exist_ok=True)
    eq.to_csv(os.path.join(OUT, f"equity_{label}.csv"))
    pd.DataFrame(trades, columns=["date", "side", "code", "price"]).to_csv(
        os.path.join(OUT, f"trades_{label}.csv"), index=False)
    return eq

if __name__ == "__main__":
    px, pm, meta = load_data()
    print(f"数据: {len(px)} 交易日 x {len(px.columns)} 只转债")
    run_backtest(px, pm, meta, "g3")
    # 参数变体对照
    for n, cap, floor, pcap, lbl in [
        (15, 130, 85, 40, "cap130_A+"),
        (10, 130, 85, 40, "n10_cap130"),
        (20, 120, 85, 40, "n20_cap120_A+"),
        (15, 125, 90, 35, "cap125_AA-"),
        (15, 130, 90, 35, "cap130_AA-"),
    ]:
        globals()["N_HOLD"], globals()["BUFFER"] = n, n * 2
        globals()["PRICE_CAP"], globals()["PRICE_FLOOR"], globals()["PREMIUM_CAP"] = cap, floor, pcap
        if "A+" in lbl:
            globals()["MIN_RATING"] = {"A+": 1, "AA-": 2, "AA": 3, "AA+": 4, "AAA": 5}
        else:
            globals()["MIN_RATING"] = {"AA-": 1, "AA": 2, "AA+": 3, "AAA": 4}
        run_backtest(px, pm, meta, lbl)
