#!/usr/bin/env python3
"""可转债双低轮动策略 —— 每日执行引擎（信号 + 纸面账户记账）

每个交易日收盘后运行:
  1. 拉取全市场转债实时快照 (东财 datacenter + quoteColumns, 免费公开接口)
  2. g3 过滤: 95<=价格<=120, 溢价率<=30%, 评级>=AA-, 非ST, 距到期>90天, 上市>10天, 排除强赎临近
  3. 双低值 = 价格 + 溢价率, 目标前15只等权, 缓冲带前30
  4. 对比纸面账户持仓, 生成调仓指令, 按收盘价记账 (单边千一)
  5. 输出日报, 净值追加 live_equity.csv

目录约定 (遵循 distills 仓库规范):
  数据/快照/日报:  $DISTILL_CACHE (默认 ~/.cache/distill/cb-double-low/)
  纸面账户账本:    $DISTILL_STATE/paper/ (默认 ~/.local/share/distills/cb-double-low/paper/)
  若本目录下已有 paper/ 则优先用本目录 (方便从工作区迁移)

不下真单。手动运行: python3 daily_run.py
"""
import json, os, time, urllib.request, urllib.parse
from datetime import datetime, date

BASE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.environ.get("DISTILL_CACHE",
                       os.path.expanduser("~/.cache/distill/cb-double-low"))
_local_paper = os.path.join(BASE, "paper")
_default_state = os.path.expanduser("~/.local/share/distills/cb-double-low")
STATE = os.environ.get("DISTILL_STATE", _default_state)
PAPER_DIR = _local_paper if os.path.isdir(_local_paper) else os.path.join(STATE, "paper")
os.makedirs(CACHE, exist_ok=True)
os.makedirs(PAPER_DIR, exist_ok=True)

# ---- g3 参数 ----
N_HOLD, BUFFER = 15, 30
PRICE_CAP, PRICE_FLOOR, PREMIUM_CAP = 120.0, 95.0, 30.0
EXIT_PRICE = 135.0
MIN_LIST_DAYS, MIN_REMAIN_DAYS = 10, 90
RATING_OK = {"AA-", "AA", "AA+", "AAA"}
COST = 0.001
INIT_CASH = 1_000_000.0

QC = ",".join([
    "f2~10~SECURITY_CODE~PRICE", "f3~10~SECURITY_CODE~PCT",
    "f5~10~SECURITY_CODE~VOLUME", "f6~10~SECURITY_CODE~AMOUNT",
    "f235~10~SECURITY_CODE~TRANSFER_PRICE", "f236~10~SECURITY_CODE~TRANSFER_VALUE",
    "f237~10~SECURITY_CODE~PREMIUM", "f238~10~SECURITY_CODE~PUREBOND_VALUE",
    "f239~10~SECURITY_CODE~RESALE_TRIG", "f240~10~SECURITY_CODE~REDEEM_TRIG",
    "f2~01~CONVERT_STOCK_CODE~STOCK_PRICE", "f3~01~CONVERT_STOCK_CODE~STOCK_PCT",
])

def fetch_snapshot():
    rows, page = [], 1
    while True:
        params = {
            "sortColumns": "SECURITY_CODE", "sortTypes": "1",
            "pageSize": "500", "pageNumber": str(page),
            "reportName": "RPT_BOND_CB_LIST", "columns": "ALL", "quoteColumns": QC,
            "source": "WEB", "client": "WEB",
        }
        url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        d = json.load(urllib.request.urlopen(req, timeout=40))
        rows += d["result"]["data"]
        if page >= d["result"]["pages"]:
            break
        page += 1
        time.sleep(0.3)
    return rows

def to_float(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None

def build_universe(rows):
    today = date.today()
    uni = []
    for r in rows:
        if r.get("TRADE_MARKET") not in ("CNSESH", "CNSESZ"):
            continue
        if not r.get("LISTING_DATE") or r.get("DELIST_DATE"):
            continue
        p, pr = to_float(r.get("PRICE")), to_float(r.get("PREMIUM"))
        if p is None or pr is None or p <= 0:
            continue
        list_d = datetime.strptime(r["LISTING_DATE"][:10], "%Y-%m-%d").date()
        if (today - list_d).days < MIN_LIST_DAYS:
            continue
        exp = r.get("EXPIRE_DATE")
        if exp and (datetime.strptime(exp[:10], "%Y-%m-%d").date() - today).days < MIN_REMAIN_DAYS:
            continue
        if str(r.get("RATING") or "") not in RATING_OK:
            continue
        stk = str(r.get("SECURITY_SHORT_NAME") or "")
        if "ST" in stk.upper() or "退" in stk:
            continue
        # 强赎临近: 赎回登记日已公布且距今 -30 ~ +45 天
        redeeming = False
        for k in ("RECORD_DATE_SH", "RECORD_DATE_HS"):
            rd = r.get(k)
            if rd and -30 <= (datetime.strptime(rd[:10], "%Y-%m-%d").date() - today).days <= 45:
                redeeming = True
        if redeeming:
            continue
        uni.append({
            "code": r["SECUCODE"], "name": r["SECURITY_NAME_ABBR"],
            "price": p, "premium": round(pr, 2),
            "double_low": round(p + pr, 2),
            "stock": stk, "stock_pct": to_float(r.get("STOCK_PCT")),
            "rating": r.get("RATING"), "amount_wan": (to_float(r.get("AMOUNT")) or 0) / 1e4,
            "transfer_price": to_float(r.get("TRANSFER_PRICE")),
            "expire": (exp or "")[:10],
        })
    uni.sort(key=lambda x: x["double_low"])
    return uni

def main():
    today = date.today().isoformat()
    rows = fetch_snapshot()
    uni = build_universe(rows)
    json.dump(uni, open(os.path.join(CACHE, f"snapshot_{today}.json"), "w"),
              ensure_ascii=False, indent=1)

    eligible = [b for b in uni
                if PRICE_FLOOR <= b["price"] <= PRICE_CAP and b["premium"] <= PREMIUM_CAP]
    top = eligible[:N_HOLD]
    rank = {b["code"]: i + 1 for i, b in enumerate(eligible)}
    pmap = {b["code"]: b for b in uni}

    hpath = os.path.join(PAPER_DIR, "holdings.json")
    if os.path.exists(hpath):
        pf = json.load(open(hpath))
    else:
        pf = {"cash": INIT_CASH, "positions": {}, "inception": today}
    orders = []

    # 卖出: 跌出缓冲带 / 超强制卖出价 / 已退市无报价
    for code in list(pf["positions"]):
        b = pmap.get(code)
        sell_reason = None
        if b is None:
            sell_reason = "退市/无报价"
        elif rank.get(code, 10**9) > BUFFER:
            sell_reason = f"排名跌出前{BUFFER}"
        elif b["price"] > EXIT_PRICE:
            sell_reason = f"价格{b['price']:.1f}超{EXIT_PRICE}"
        if sell_reason:
            pos = pf["positions"].pop(code)
            if b is not None:
                pf["cash"] += pos["qty"] * b["price"] * (1 - COST)
                orders.append(f"卖出 {code} {b['name']} @ {b['price']:.2f} ({sell_reason})")
            else:
                pf["cash"] += pos["qty"] * pos["last_price"] * (1 - COST)
                orders.append(f"卖出 {code} (退市, 按最后价 {pos['last_price']:.2f})")

    # 买入: 补齐前15, 等权
    port_val = pf["cash"] + sum(
        pf["positions"][c]["qty"] * pmap[c]["price"] for c in pf["positions"] if c in pmap)
    slot = port_val / N_HOLD
    for b in top:
        if b["code"] in pf["positions"] or pf["cash"] < slot * 0.5:
            continue
        buy_val = min(slot, pf["cash"])
        qty = buy_val * (1 - COST) / b["price"]
        pf["cash"] -= buy_val
        pf["positions"][b["code"]] = {"qty": qty, "cost": b["price"], "last_price": b["price"],
                                      "name": b["name"]}
        orders.append(f"买入 {b['code']} {b['name']} @ {b['price']:.2f} 金额{buy_val:.0f}")

    for c in pf["positions"]:
        if c in pmap:
            pf["positions"][c]["last_price"] = pmap[c]["price"]
    json.dump(pf, open(hpath, "w"), ensure_ascii=False, indent=1)

    equity = pf["cash"] + sum(
        pf["positions"][c]["qty"] * pmap[c]["price"] for c in pf["positions"] if c in pmap)
    eq_path = os.path.join(PAPER_DIR, "live_equity.csv")
    new_row = f"{today},{equity:.2f},{len(pf['positions'])}\n"
    if not os.path.exists(eq_path):
        open(eq_path, "w").write("date,equity,n_positions\n" + new_row)
    else:
        lines = open(eq_path).read().strip().split("\n")
        if lines[-1].split(",")[0] != today:
            open(eq_path, "a").write(new_row)

    lines = [f"# 可转债双低轮动日报 {today}",
             f"\n纸面账户净值: **{equity:,.0f}** (建仓日 {pf['inception']}, 初始 {INIT_CASH:,.0f})",
             f"持仓 {len(pf['positions'])} 只 | 现金 {pf['cash']:,.0f} | 候选池 {len(eligible)} 只",
             "\n## 今日调仓指令" if orders else "\n## 今日无调仓",
             *["- " + o for o in orders],
             "\n## 目标持仓 Top15 (双低值=价格+溢价率)",
             "| 排名 | 代码 | 名称 | 价格 | 溢价率% | 双低值 | 评级 | 正股 |",
             "|---|---|---|---|---|---|---|---|"]
    for i, b in enumerate(top, 1):
        hold = " ✅持有" if b["code"] in pf["positions"] else ""
        lines.append(f"| {i} | {b['code']} | {b['name']} | {b['price']:.2f} | "
                     f"{b['premium']:.1f} | {b['double_low']:.1f} | {b['rating']} | {b['stock']} |{hold}")
    rep = "\n".join(lines)
    open(os.path.join(CACHE, f"report_{today}.md"), "w").write(rep)
    print(rep)

if __name__ == "__main__":
    main()
