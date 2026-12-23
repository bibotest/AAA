from __future__ import annotations
import json, math, os, ssl, statistics, sys, time, urllib.request
from datetime import datetime, timedelta

try:
    import certifi
    SSL_CTX = ssl.create_default_context(cafile=certifi.where())
except Exception:
    SSL_CTX = ssl.create_default_context()

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
TIMEOUT = 8
ROUNDS = 2
START_DATE = (datetime.now() - timedelta(days=45)).strftime("%Y-%m-%d")
START_YMD = START_DATE.replace("-", "")

SYMS = {
    "CN": [
        {"id": "600519", "tx": "sh600519", "em": "1.600519", "yh": "600519.SS", "tf": "600519.SH", "bs": "sh.600519"},
        {"id": "300502", "tx": "sz300502", "em": "0.300502", "yh": "300502.SZ", "tf": "300502.SZ", "bs": "sz.300502"},
        {"id": "000001", "tx": "sz000001", "em": "0.000001", "yh": "000001.SZ", "tf": "000001.SZ", "bs": "sz.000001"},
    ],
    "HK": [
        {"id": "00700", "tx": "hk00700", "sina": "rt_hk00700", "em": "116.00700", "yh": "0700.HK"},
        {"id": "09988", "tx": "hk09988", "sina": "rt_hk09988", "em": "116.09988", "yh": "9988.HK"},
        {"id": "03690", "tx": "hk03690", "sina": "rt_hk03690", "em": "116.03690", "yh": "3690.HK"},
    ],
    "US": [
        {"id": "NVDA", "tx": "usNVDA", "txk": "usNVDA.OQ", "sina": "gb_nvda", "em": "105.NVDA", "yh": "NVDA"},
        {"id": "AAPL", "tx": "usAAPL", "txk": "usAAPL.OQ", "sina": "gb_aapl", "em": "105.AAPL", "yh": "AAPL"},
        {"id": "MSFT", "tx": "usMSFT", "txk": "usMSFT.OQ", "sina": "gb_msft", "em": "105.MSFT", "yh": "MSFT"},
    ],
}

def http_get(url: str, referer: str = "", encoding: str = "utf-8") -> str:
    hdrs = {"User-Agent": UA, "Connection": "close"}
    if referer:
        hdrs["Referer"] = referer
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=TIMEOUT, context=SSL_CTX) as resp:
        return resp.read().decode(encoding, errors="ignore")

def check_bars(bars: list[tuple[float, float, float, float]]) -> tuple[int, int]:
    bad = 0
    for o, h, l, c in bars:
        vals = (o, h, l, c)
        if any(v is None or math.isnan(v) or v <= 0 for v in vals) or h < l or h < max(o, c) * 0.999 or l > min(o, c) * 1.001:
            bad += 1
    return len(bars), bad

# --- Realtime fetchers: return (price, timestamp_str) ---
def rt_tencent(mkt, s):
    txt = http_get(f"https://qt.gtimg.cn/q={s['tx']}", encoding="gbk")
    parts = txt.split("~")
    p = float(parts[3])
    if p <= 0:
        raise ValueError("price<=0")
    ts = parts[30] if len(parts) > 30 else ""
    return p, ts

def rt_sina(mkt, s):
    code = s["tx"] if mkt == "CN" else s["sina"]
    txt = http_get(f"https://hq.sinajs.cn/list={code}", referer="https://finance.sina.com.cn", encoding="gbk")
    body = txt.split('"', 2)[1]
    parts = body.split(",")
    if mkt == "CN":
        p, ts = float(parts[3]), parts[30]
    elif mkt == "HK":
        p, ts = float(parts[6]), parts[17]
    else:
        p, ts = float(parts[1]), parts[3]
    if p <= 0:
        raise ValueError("price<=0")
    return p, ts

def rt_eastmoney(mkt, s):
    url = f"https://push2.eastmoney.com/api/qt/stock/get?secid={s['em']}&fields=f43,f57,f58,f60&fltt=2"
    d = json.loads(http_get(url, referer="https://quote.eastmoney.com/")).get("data") or {}
    p = float(d.get("f43") or 0)
    if p <= 0:
        raise ValueError("price<=0")
    return p, "live"

def rt_yahoo(mkt, s):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{s['yh']}?range=5d&interval=1d"
    j = json.loads(http_get(url))
    meta = j["chart"]["result"][0]["meta"]
    p = float(meta["regularMarketPrice"])
    ts = datetime.fromtimestamp(meta.get("regularMarketTime", 0)).strftime("%Y-%m-%d")
    if p <= 0:
        raise ValueError("price<=0")
    return p, ts

# --- Kline fetchers: return (last_close, bars_count, bad_bars) ---
def kl_eastmoney(mkt, s):
    url = (f"https://push2his.eastmoney.com/api/qt/stock/kline/get?secid={s['em']}"
           "&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57&klt=101&fqt=1&end=20500101&lmt=25")
    klines = (json.loads(http_get(url, referer="https://quote.eastmoney.com/")).get("data") or {}).get("klines") or []
    bars = []
    for row in klines[-20:]:
        p = row.split(",")
        bars.append((float(p[1]), float(p[3]), float(p[4]), float(p[2])))
    if not bars:
        raise ValueError("empty")
    cnt, bad = check_bars(bars)
    return bars[-1][3], cnt, bad

def kl_tencent(mkt, s):
    code = s.get("txk", s["tx"])
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={code},day,,,25,qfq"
    node = json.loads(http_get(url))["data"][code]
    raw = node.get("qfqday") or node.get("day") or []
    bars = [(float(r[1]), float(r[3]), float(r[4]), float(r[2])) for r in raw[-20:]]
    if not bars:
        raise ValueError("empty")
    cnt, bad = check_bars(bars)
    return bars[-1][3], cnt, bad

def kl_yahoo(mkt, s):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{s['yh']}?range=1mo&interval=1d"
    q = json.loads(http_get(url))["chart"]["result"][0]["indicators"]["quote"][0]
    bars = []
    for o, h, l, c in zip(q["open"], q["high"], q["low"], q["close"]):
        if None not in (o, h, l, c):
            bars.append((float(o), float(h), float(l), float(c)))
    bars = bars[-20:]
    if not bars:
        raise ValueError("empty")
    cnt, bad = check_bars(bars)
    return bars[-1][3], cnt, bad

# --- Optional SDKs ---
SDK = {}
for mod in ("tickflow", "adata", "akshare", "baostock", "yfinance"):
    try:
        SDK[mod] = __import__(mod)
    except Exception:
        SDK[mod] = None

TF_CLIENT = None
if SDK["tickflow"]:
    try:
        TF_CLIENT = SDK["tickflow"].TickFlow.free()
    except Exception:
        TF_CLIENT = None

def kl_tickflow(mkt, s):
    df = TF_CLIENT.klines.batch([s["tf"]], period="1d", count=25, adjust="forward", as_dataframe=True)[s["tf"]]
    bars = [(float(r.open), float(r.high), float(r.low), float(r.close)) for r in df.tail(20).itertuples(index=False)]
    cnt, bad = check_bars(bars)
    return bars[-1][3], cnt, bad

def rt_adata(mkt, s):
    df = SDK["adata"].stock.market.list_market_current(code_list=[s["id"]])
    p = float(df.iloc[0]["price"])
    if p <= 0:
        raise ValueError("price<=0")
    return p, "live"

def kl_adata(mkt, s):
    df = SDK["adata"].stock.market.get_market(stock_code=s["id"], k_type=1, start_date=START_DATE)
    bars = [(float(r.open), float(r.high), float(r.low), float(r.close)) for r in df.tail(20).itertuples(index=False)]
    cnt, bad = check_bars(bars)
    return bars[-1][3], cnt, bad

def kl_akshare(mkt, s):
    ak = SDK["akshare"]
    if mkt == "CN":
        df = ak.stock_zh_a_hist(symbol=s["id"], period="daily", start_date=START_YMD, adjust="qfq")
        cols = ("开盘", "最高", "最低", "收盘")
    elif mkt == "HK":
        df = ak.stock_hk_hist(symbol=s["id"], period="daily", start_date=START_YMD, adjust="qfq")
        cols = ("开盘", "最高", "最低", "收盘")
    else:
        df = ak.stock_us_hist(symbol=s["em"], period="daily", start_date=START_YMD, adjust="qfq")
        cols = ("开盘", "最高", "最低", "收盘")
    bars = [(float(r[cols[0]]), float(r[cols[1]]), float(r[cols[2]]), float(r[cols[3]])) for _, r in df.tail(20).iterrows()]
    cnt, bad = check_bars(bars)
    return bars[-1][3], cnt, bad

def kl_baostock(mkt, s):
    bs = SDK["baostock"]
    rs = bs.query_history_k_data_plus(s["bs"], "date,open,high,low,close", start_date=START_DATE, frequency="d", adjustflag="2")
    rows = []
    while rs.error_code == "0" and rs.next():
        rows.append(rs.get_row_data())
    bars = [(float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in rows[-20:]]
    cnt, bad = check_bars(bars)
    return bars[-1][3], cnt, bad

def kl_yfinance(mkt, s):
    df = SDK["yfinance"].Ticker(s["yh"]).history(period="1mo")
    bars = [(float(r.Open), float(r.High), float(r.Low), float(r.Close)) for r in df.tail(20).itertuples(index=False)]
    cnt, bad = check_bars(bars)
    return bars[-1][3], cnt, bad

TESTS = [
    # (Market, Kind, SourceName, ProjectRef, RequiresSDK, Fn)
    ("CN", "RT", "Tencent_qt",       "AAA/UZI/PanWatch",    None,       rt_tencent),
    ("CN", "RT", "Sina_hq",          "PanWatch",            None,       rt_sina),
    ("CN", "RT", "Eastmoney_push2",  "AAA/UZI/PanWatch",    None,       rt_eastmoney),
    ("CN", "RT", "Yahoo_v8",         "UZI/PanWatch",        None,       rt_yahoo),
    ("CN", "RT", "adata_rt",         "adata",               "adata",    rt_adata),
    ("CN", "KL", "TickFlow_qfq",     "AAA",                 "tickflow", kl_tickflow),
    ("CN", "KL", "Eastmoney_kline",  "AAA/UZI",             None,       kl_eastmoney),
    ("CN", "KL", "Tencent_kline",    "UZI_fallback",        None,       kl_tencent),
    ("CN", "KL", "Yahoo_kline",      "UZI/PanWatch",        None,       kl_yahoo),
    ("CN", "KL", "adata_kline",      "adata",               "adata",    kl_adata),
    ("CN", "KL", "baostock_kline",   "Sequoia-X/TA",        "baostock", kl_baostock),
    ("CN", "KL", "akshare_kline",    "Sequoia-X/PW/UZI/TA", "akshare",  kl_akshare),
    ("CN", "KL", "yfinance_kline",   "UZI/PanWatch",        "yfinance", kl_yfinance),

    ("HK", "RT", "Tencent_qt_HK",    "UZI/PanWatch",        None,       rt_tencent),
    ("HK", "RT", "Sina_hq_HK",       "PanWatch",            None,       rt_sina),
    ("HK", "RT", "Eastmoney_HK",     "UZI/PanWatch",        None,       rt_eastmoney),
    ("HK", "RT", "Yahoo_v8_HK",      "UZI/PanWatch",        None,       rt_yahoo),
    ("HK", "KL", "Eastmoney_KL_HK",  "UZI/PanWatch",        None,       kl_eastmoney),
    ("HK", "KL", "Tencent_KL_HK",    "UZI_fallback",        None,       kl_tencent),
    ("HK", "KL", "Yahoo_KL_HK",      "UZI/PanWatch",        None,       kl_yahoo),
    ("HK", "KL", "akshare_KL_HK",    "PanWatch/UZI",        "akshare",  kl_akshare),
    ("HK", "KL", "yfinance_KL_HK",   "PanWatch/UZI",        "yfinance", kl_yfinance),

    ("US", "RT", "Tencent_qt_US",    "AAA/PanWatch",        None,       rt_tencent),
    ("US", "RT", "Sina_hq_US",       "PanWatch",            None,       rt_sina),
    ("US", "RT", "Eastmoney_US",     "PanWatch",            None,       rt_eastmoney),
    ("US", "RT", "Yahoo_v8_US",      "UZI/PanWatch",        None,       rt_yahoo),
    ("US", "KL", "Eastmoney_KL_US",  "PanWatch",            None,       kl_eastmoney),
    ("US", "KL", "Tencent_KL_US",    "Tencent",             None,       kl_tencent),
    ("US", "KL", "Yahoo_KL_US",      "UZI/PanWatch",        None,       kl_yahoo),
    ("US", "KL", "akshare_KL_US",    "PanWatch",            "akshare",  kl_akshare),
    ("US", "KL", "yfinance_KL_US",   "PanWatch/UZI",        "yfinance", kl_yfinance),
]

if SDK["baostock"]:
    try:
        SDK["baostock"].login()
    except Exception:
        pass

results = []
prices_by_sym = {}

for mkt, kind, name, ref, req_sdk, fn in TESTS:
    if req_sdk and not SDK.get(req_sdk):
        results.append((mkt, kind, name, ref, "NOT_INSTALLED", "-", "-", "-", {}))
        continue
    if req_sdk == "tickflow" and TF_CLIENT is None:
        results.append((mkt, kind, name, ref, "INIT_FAIL", "-", "-", "-", {}))
        continue

    ok, total, lats, bad_total, err_msg = 0, 0, [], 0, ""
    sym_prices = {}
    for _ in range(ROUNDS):
        for s in SYMS[mkt]:
            total += 1
            t0 = time.perf_counter()
            try:
                if kind == "RT":
                    p, _ts = fn(mkt, s)
                else:
                    p, _cnt, bad = fn(mkt, s)
                    bad_total += bad
                lats.append((time.perf_counter() - t0) * 1000.0)
                ok += 1
                sym_prices[s["id"]] = p
                prices_by_sym.setdefault((mkt, s["id"]), []).append(p)
            except Exception as e:
                err_msg = type(e).__name__ + ":" + str(e)[:35].replace("|", "/")
    rate = f"{ok}/{total}"
    avg_ms = f"{sum(lats)/len(lats):.0f}ms" if lats else "-"
    integrity = f"bad={bad_total}" if kind == "KL" and ok > 0 else ("ok" if ok > 0 else err_msg)
    results.append((mkt, kind, name, ref, rate, avg_ms, integrity, err_msg, sym_prices))

if SDK["baostock"]:
    try:
        SDK["baostock"].logout()
    except Exception:
        pass

medians = {k: statistics.median(v) for k, v in prices_by_sym.items() if v}

lines = [
    f"# 3-Market Data Source Benchmark ({datetime.now().strftime('%Y-%m-%d %H:%M:%S')})",
    f"- Installed SDKs: " + ", ".join(f"{k}={'YES' if v else 'NO'}" for k, v in SDK.items()),
    "",
    "| Mkt | Type | Source | Repo Ref | Success | Avg Latency | Max Diff vs Median | Integrity / Error |",
    "| :--- | :--- | :--- | :--- | ---: | ---: | ---: | :--- |",
]

for mkt, kind, name, ref, rate, avg_ms, integrity, err_msg, sym_prices in results:
    diffs = []
    for sid, p in sym_prices.items():
        med = medians.get((mkt, sid), 0)
        if med > 0:
            diffs.append(abs(p - med) / med * 100.0)
    max_diff = f"{max(diffs):.3f}%" if diffs else "-"
    note = integrity if rate not in ("NOT_INSTALLED", "INIT_FAIL") else rate
    lines.append(f"| {mkt} | {kind} | {name} | {ref} | {rate} | {avg_ms} | {max_diff} | {note} |")

report = "\n".join(lines)
os.makedirs("docs/research", exist_ok=True)
out_path = os.path.join("docs", "research", "datasource_benchmark_3markets.md")
with open(out_path, "w", encoding="utf-8") as f:
    f.write(report + "\n")
print(report)
print(f"\n[SAVED] {out_path}")
