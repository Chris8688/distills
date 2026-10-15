#!/usr/bin/env python3
"""抓取全部沪深可转债(含退市)的逐日价值分析历史数据 + 全市场档案

数据源: 东方财富 datacenter 免费公开接口, 无需登录
  - RPT_BOND_CB_LIST      全市场转债档案(评级/发行规模/到期日/条款/退市日)
  - RPTA_WEB_KZZ_LS       单只转债逐日: 收盘价/转股价值/转股溢价率/纯债价值/纯债溢价率/转股价

输出目录: $DISTILL_CACHE (默认 ~/.cache/distill/cb-double-low/)
  cb_list_raw.json    档案 (约 1050 只, 含已退市)
  hist/<code>.csv     逐日历史 (增量续传, 已有文件自动跳过)
"""
import json, os, time, random, urllib.request, urllib.parse, csv
from concurrent.futures import ThreadPoolExecutor, as_completed

CACHE = os.environ.get("DISTILL_CACHE",
                       os.path.expanduser("~/.cache/distill/cb-double-low"))
HIST_DIR = os.path.join(CACHE, "hist")
os.makedirs(HIST_DIR, exist_ok=True)

UA = {"User-Agent": "Mozilla/5.0"}
FIELDS = ["DATE", "FCLOSE", "SWAPVALUE", "SWAPOR", "PUREBONDVALUE", "PUREBONDOR", "SWAPPRICE"]

def fetch_archive():
    """全市场转债档案 -> cb_list_raw.json"""
    rows, page = [], 1
    while True:
        url = ("https://datacenter-web.eastmoney.com/api/data/v1/get?"
               "sortColumns=SECURITY_CODE&sortTypes=1&pageSize=500&pageNumber=%d&"
               "reportName=RPT_BOND_CB_LIST&columns=ALL&source=WEB&client=WEB" % page)
        d = json.load(urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30))
        rows += d["result"]["data"]
        if page >= d["result"]["pages"]:
            break
        page += 1
        time.sleep(0.3)
    out = os.path.join(CACHE, "cb_list_raw.json")
    json.dump(rows, open(out, "w"), ensure_ascii=False)
    print(f"archive: {len(rows)} bonds -> {out}")
    return rows

def fetch_one(code, max_retry=4):
    out = os.path.join(HIST_DIR, f"{code}.csv")
    if os.path.exists(out) and os.path.getsize(out) > 200:
        return code, "cached"
    url = ("https://datacenter-web.eastmoney.com/api/data/get?"
           "type=RPTA_WEB_KZZ_LS&sty=ALL&filter=(ZCODE%3D%22" + code + "%22)"
           "&p=1&ps=8000&source=WEB&sr=-1&st=date")
    for attempt in range(max_retry):
        try:
            d = json.load(urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30))
            rows = (d.get("result") or {}).get("data") or []
            if not rows:
                return code, "empty"
            with open(out, "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=FIELDS)
                w.writeheader()
                for r in rows:
                    w.writerow({k: r.get(k) for k in FIELDS})
            return code, f"ok:{len(rows)}"
        except Exception:
            time.sleep(1.5 * (attempt + 1) + random.random())
    return code, "FAILED"

def main():
    archive_path = os.path.join(CACHE, "cb_list_raw.json")
    archive = json.load(open(archive_path)) if os.path.exists(archive_path) else fetch_archive()
    bonds = [r for r in archive if r["TRADE_MARKET"] in ("CNSESH", "CNSESZ") and r.get("LISTING_DATE")]
    print(f"universe: {len(bonds)} bonds")
    ok, empty, failed = 0, 0, []
    with ThreadPoolExecutor(max_workers=12) as ex:
        futs = {ex.submit(fetch_one, r["SECURITY_CODE"]): r["SECURITY_CODE"] for r in bonds}
        for i, fut in enumerate(as_completed(futs), 1):
            code, status = fut.result()
            if status.startswith(("ok", "cached")):
                ok += 1
            elif status == "empty":
                empty += 1
            else:
                failed.append(code)
            if i % 200 == 0:
                print(f"progress {i}/{len(bonds)} ok={ok} empty={empty} failed={len(failed)}")
    print(f"DONE ok={ok} empty={empty} failed={failed}")

if __name__ == "__main__":
    main()
