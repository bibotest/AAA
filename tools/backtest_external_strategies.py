import argparse, os, sqlite3, time
from datetime import datetime
import numpy as np
import pandas as pd

COST = 0.0030
MIN_DAYS = 20

def find_db(cli_db):
    if cli_db and os.path.exists(cli_db):
        return cli_db
    for p in ("ashare_20y.db", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ashare_20y.db")):
        if os.path.exists(p):
            return p
    raise FileNotFoundError("ashare_20y.db not found; pass --db <path>")

def load_index(conn, warm, end):
    sh = pd.read_sql_query(
        "SELECT trade_date, open, close FROM daily_bars WHERE symbol='000001.SH' AND trade_date>=? AND trade_date<=? ORDER BY trade_date",
        conn, params=(warm, end),
    )
    bull = {}
    if not sh.empty:
        m55 = sh["close"].rolling(55).mean()
        for dt, cl, m in zip(sh["trade_date"], sh["close"], m55):
            if pd.notna(m) and m > 0:
                bull[str(dt)] = bool(float(cl) >= float(m))
    hs = pd.read_sql_query(
        "SELECT trade_date, open, close FROM daily_bars WHERE symbol IN ('000300.SH','000001.SH') AND trade_date>=? AND trade_date<=? ORDER BY symbol DESC, trade_date",
        conn, params=(warm, end),
    )
    bench = {}
    if not hs.empty:
        hs = hs.drop_duplicates("trade_date", keep="first").sort_values("trade_date").reset_index(drop=True)
        op, cl, dts = hs["open"].to_numpy(float), hs["close"].to_numpy(float), hs["trade_date"].astype(str).to_numpy()
        n = len(dts)
        for i in range(n - 1):
            bp = op[i + 1]
            if bp <= 0:
                continue
            r5 = (cl[i + 5] / bp - 1.0) if (i + 5 < n and cl[i + 5] > 0) else np.nan
            bench[dts[i]] = float(r5)
    return bull, bench

def eval_sym(df, sym, start, end):
    if len(df) < 130:
        return {}
    c = df["close"].astype(np.float64)
    o = df["open"].astype(np.float64)
    h = df["high"].astype(np.float64)
    l = df["low"].astype(np.float64)
    v = df["volume"].astype(np.float64)
    amt = df["amount"].astype(np.float64).fillna(0.0)
    dts = df["trade_date"].astype(str)
    rps = df["rps120"].astype(np.float64)

    valid = (c > 0) & (o > 0) & (h >= l) & (l > 0) & (v > 0)
    pc = c.shift(1)
    pct = (c / pc - 1.0) * 100.0
    is20 = sym.startswith(("30", "68"))
    zt = 19.3 if is20 else 9.5
    dt_th = -19.3 if is20 else -9.3
    one_zt = (l == h) & (pct >= zt)

    ma5, ma10, ma20 = c.rolling(5).mean(), c.rolling(10).mean(), c.rolling(20).mean()
    ma55, ma60 = c.rolling(55).mean(), c.rolling(60).mean()
    ma55_up = ma55 >= ma55.shift(5) * 0.997
    d55 = (c / ma55 - 1.0) * 100.0
    d10, d20 = (c / ma10 - 1.0) * 100.0, (c / ma20 - 1.0) * 100.0
    vr = v / v.shift(1).rolling(5).mean().replace(0.0, np.nan)
    vma20 = v.rolling(20).mean()
    amp = h - l
    cpos = pd.Series(np.where(amp > 0, (c - l) / amp, 1.0), index=df.index)
    p3, p5 = (c / c.shift(3) - 1.0) * 100.0, (c / c.shift(5) - 1.0) * 100.0
    pos60 = (c / l.rolling(60).min().replace(0.0, np.nan) - 1.0) * 100.0
    h20 = h.shift(1).rolling(20).max()
    h120 = h.rolling(120).max()

    ema12, ema26 = c.ewm(span=12, adjust=False).mean(), c.ewm(span=26, adjust=False).mean()
    dif = ema12 - ema26
    dea = dif.ewm(span=9, adjust=False).mean()
    mh = dif - dea
    chg = c.diff()
    rsi14 = 100.0 - 100.0 / (1.0 + chg.clip(lower=0.0).rolling(14).mean() / (-chg.clip(upper=0.0)).rolling(14).mean().replace(0.0, np.nan))
    obv = (np.sign(chg.fillna(0.0)) * v).cumsum()
    obv20 = obv.shift(1).rolling(20).max()

    ok = valid & (~one_zt) & (dts >= start) & (dts <= end)
    lu = (pct >= zt).astype(int)
    h40, l40 = h.rolling(40).max(), l.rolling(40).min()
    h10, l10 = h.rolling(10).max(), l.rolling(10).min()

    aaa_don = (c > h20) & (c > ma55) & ma55_up & (pct >= 2.0) & (pct <= 9.0) & (vr >= 1.6) & (cpos >= 0.65) & (amt >= 6e8) & (p5 <= 25.0)
    aaa_ign = (c > ma55) & ma55_up & (pos60 <= 22.0) & (pct >= 3.0) & (pct <= 9.0) & (vr >= 2.0) & (cpos >= 0.65) & (amt >= 5e8)
    masks = {
        "AAA_Swing": ok & (aaa_don | aaa_ign) & (d55 <= 12.0),
        "AAA_UZI_Low": ok & (d55 >= 0.0) & (d55 <= 8.0) & ma55_up & (pct >= 2.5) & (pct <= 7.5) & (vr >= 2.0) & (cpos >= 0.65) & (amt >= 5e8),
        "AAA_Apron": ok & (lu.shift(1).rolling(4).max() >= 1) & (pct >= -3.5) & (pct <= 3.5) & (vr <= 0.85) & (d55 <= 12.0) & (c > ma10) & (amt >= 4e8),
        "AAA_DragonPB": ok & (lu.shift(4).rolling(15).max() >= 1) & (((d10 >= -2.0) & (d10 <= 3.0)) | ((d20 >= -2.0) & (d20 <= 3.0))) & (pct >= -4.0) & (pct <= 3.0) & (vr <= 0.85) & (d55 <= 12.0) & (amt >= 4e8),
        "AAA_B_Rebound": ok & ((p3 <= -8.0) | (p5 <= -12.0)) & ((cpos >= 0.50) | (pct >= -1.5)) & (amt >= 5e8) & (d55 <= 5.0),
        "SeqX_HighTightFlag": ok & (h40 / l40.replace(0.0, np.nan) > 1.6) & (h10 / l10.replace(0.0, np.nan) < 1.15) & (l10 >= h40 * 0.80) & (v < vma20 * 0.60) & (amt >= 1e8),
        "SeqX_LimitUpShake": ok & (pct.shift(1) >= zt) & (c < o) & (v > v.shift(1) * 2.0) & (l >= pc) & (amt >= 1e8),
        "SeqX_Turtle20": ok & (c > h20) & (amt > 1e8) & (c > o) & (c > pc),
        "SeqX_RPS120": ok & (rps >= 90.0) & (c >= h120 * 0.95) & (c > o) & (amt > 1e8),
        "SeqX_MaVolume": ok & (ma5 > ma10) & (ma10 > ma20) & (ma20 > ma60) & (c > ma5) & (c > o) & (vr >= 1.8) & (amt > 1e8),
        "SeqX_UptrendLD": ok & (ma20 > ma60) & (pct.shift(1) <= dt_th) & (c > o) & (c > o.shift(1)) & (amt > 1e8),
        "PanWatch_TechConf": ok & (ma5 > ma10) & (ma10 > ma20) & (c > ma5) & (dif > dea) & (mh > mh.shift(1)) & (rsi14 >= 45.0) & (rsi14 <= 72.0) & (vr >= 1.5) & (c > o) & (amt >= 1e8),
        "UZI_TrendOBV": ok & (ma5 > ma20) & (ma20 > ma60) & (vr >= 1.8) & (obv > obv20) & (cpos >= 0.70) & (pct >= 2.0) & (pct <= 9.5) & (amt >= 2e8),
    }
    gate = ((d55 >= 0.0) & (d55 <= 15.0) & ma55_up).to_numpy()
    oa, ha, la, ca, da = o.to_numpy(), h.to_numpy(), l.to_numpy(), c.to_numpy(), dts.to_numpy()
    n, lim = len(df), (1.195 if is20 else 1.095)
    out = {}
    for name, m in masks.items():
        idxs = np.flatnonzero(m.to_numpy())
        if len(idxs) == 0:
            continue
        recs = []
        for i in idxs:
            if i + 1 >= n or oa[i + 1] <= 0:
                continue
            bp = oa[i + 1]
            if oa[i + 1] == ha[i + 1] == la[i + 1] and bp >= ca[i] * lim:
                continue
            r3 = (ca[i + 3] / bp - 1.0 - COST) if (i + 3 < n and ca[i + 3] > 0) else np.nan
            r5 = (ca[i + 5] / bp - 1.0 - COST) if (i + 5 < n and ca[i + 5] > 0) else np.nan
            r10 = (ca[i + 10] / bp - 1.0 - COST) if (i + 10 < n and ca[i + 10] > 0) else np.nan
            recs.append((da[i], r3, r5, r10, bool(gate[i])))
        if recs:
            out[name] = recs
    return out

def agg(recs, bull, bench):
    if not recs:
        return dict(sig=0, days=0, r3=np.nan, r5=np.nan, win=np.nan, plr=np.nan, a5=np.nan, r10=np.nan, bull5=np.nan, bear5=np.nan)
    df = pd.DataFrame(recs, columns=["date", "r3", "r5", "r10", "gate"])
    df["bull"] = df["date"].map(bull)
    df["a5"] = df["r5"] - df["date"].map(bench)
    d = df.groupby("date", as_index=False).agg(r3=("r3", "mean"), r5=("r5", "mean"), r10=("r10", "mean"), a5=("a5", "mean"), bull=("bull", "first"))
    rv = d["r5"].dropna()
    pos, neg = rv[rv > 0], rv[rv < 0]
    plr = (pos.mean() / abs(neg.mean())) if (len(pos) > 0 and len(neg) > 0) else np.nan
    b5 = d.loc[d["bull"] == True, "r5"].dropna()
    s5 = d.loc[d["bull"] == False, "r5"].dropna()
    return dict(
        sig=len(df), days=len(rv),
        r3=d["r3"].dropna().mean() * 100.0, r5=rv.mean() * 100.0,
        win=(rv > 0).mean() * 100.0 if len(rv) else np.nan, plr=plr,
        a5=d["a5"].dropna().mean() * 100.0, r10=d["r10"].dropna().mean() * 100.0,
        bull5=b5.mean() * 100.0 if len(b5) else np.nan, bear5=s5.mean() * 100.0 if len(s5) else np.nan,
    )

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=None)
    ap.add_argument("--start", default="2011-01-01")
    ap.add_argument("--end", default=datetime.now().strftime("%Y-%m-%d"))
    ap.add_argument("--out", default="docs/research/2026-12-23-external-strategies-15y.md")
    args = ap.parse_args()
    t0 = time.time()
    db = find_db(args.db)
    warm = (pd.Timestamp(args.start) - pd.Timedelta(days=220)).strftime("%Y-%m-%d")
    print(f"[1/4] Loading {db} ({args.start} ~ {args.end})...", flush=True)
    conn = sqlite3.connect(db)
    bull, bench = load_index(conn, warm, args.end)
    delist = "\u9000"
    df = pd.read_sql_query(
        "SELECT symbol, trade_date, open, high, low, close, volume, amount FROM daily_bars "
        "WHERE trade_date>=? AND trade_date<=? AND symbol NOT LIKE '000%.SH' AND symbol NOT LIKE '399%.SZ' "
        "AND symbol NOT LIKE '8%' AND symbol NOT LIKE '4%' AND symbol NOT LIKE '92%' "
        "AND COALESCE(name,'') NOT LIKE '%ST%' AND COALESCE(name,'') NOT LIKE ? ORDER BY symbol, trade_date",
        conn, params=(warm, args.end, f"%{delist}%"),
    )
    conn.close()
    for col in ("open", "high", "low", "close", "volume", "amount"):
        df[col] = df[col].astype(np.float32)
    nsym = df["symbol"].nunique()
    print(f"[2/4] Computing 120d cross-sectional RPS for {nsym} stocks ({len(df):,} rows)...", flush=True)
    df["ret120"] = df.groupby("symbol", sort=False)["close"].pct_change(120)
    df["rps120"] = (df.groupby("trade_date", sort=False)["ret120"].rank(pct=True) * 100.0).astype(np.float32)
    df.drop(columns=["ret120"], inplace=True)

    print("[3/4] Backtesting 13 strategies + AAA-gated fusions...", flush=True)
    bucket = {}
    for k, (sym, grp) in enumerate(df.groupby("symbol", sort=False), 1):
        res = eval_sym(grp, str(sym), args.start, args.end)
        for sname, recs in res.items():
            bucket.setdefault(sname, []).extend(recs)
        if k % 500 == 0 or k == nsym:
            print(f"  progress: {k}/{nsym} ({time.time()-t0:.1f}s)", flush=True)

    print("[4/4] Aggregating results...", flush=True)
    rows = []
    for sname, recs in bucket.items():
        rows.append({"strategy": sname, **agg(recs, bull, bench)})
        if not sname.startswith("AAA_"):
            gated = [r for r in recs if r[4] and bull.get(r[0], False)]
            rows.append({"strategy": sname + "+AAA_Gate", **agg(gated, bull, bench)})
    rdf = pd.DataFrame(rows).sort_values(["a5", "r5"], ascending=[False, False]).reset_index(drop=True)
    fp = lambda x: f"{x:+.2f}%" if pd.notna(x) else "-"
    fn = lambda x: f"{x:.2f}" if pd.notna(x) else "-"
    lines = [
        f"# 15Y Backtest: AAA vs External Strategies ({args.start} ~ {args.end})",
        f"- DB: `{db}` | Stocks: {nsym} | Elapsed: {time.time()-t0:.1f}s | Cost: 0.30% RT | Buy: T+1 Open | Benchmark: CSI300",
        "",
        "| Strategy | Signals | Days | T+3 | T+5 | Win5 | PLR5 | Alpha5 | T+10 | Bull5 | Bear5 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for _, r in rdf.iterrows():
        ds = f"{int(r['days'])}*" if r["days"] < MIN_DAYS else str(int(r["days"]))
        ws = f"{r['win']:.1f}%" if pd.notna(r["win"]) else "-"
        lines.append(f"| {r['strategy']} | {int(r['sig'])} | {ds} | {fp(r['r3'])} | {fp(r['r5'])} | {ws} | {fn(r['plr'])} | {fp(r['a5'])} | {fp(r['r10'])} | {fp(r['bull5'])} | {fp(r['bear5'])} |")
    md = "\n".join(lines) + "\n"
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(md)
    print("\n" + md)
    print(f"[DONE] Saved to {args.out}")

if __name__ == "__main__":
    main()
