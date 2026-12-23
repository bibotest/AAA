from __future__ import annotations
import ast, os, pathlib, sqlite3, sys, time
from collections import defaultdict
import numpy as np
import pandas as pd

DB_PATH = "ashare_20y.db"
START_DATE = "2011-01-01"
COST_RT = 0.0030
MAX_DAILY_PICKS = 2
INDEX_SYMS = {"000001.SH", "399006.SZ", "000688.SH", "000852.SH", "000300.SH"}

# --- 1. Load real Sequoia-X classes for parity verification ---
SQ_ROOT = str(pathlib.Path("_ext_repos/Sequoia-X").resolve())
if SQ_ROOT not in sys.path:
    sys.path.insert(0, SQ_ROOT)

SQ_CLASSES = {}
try:
    from sequoia_x.strategy.high_tight_flag import HighTightFlagStrategy
    from sequoia_x.strategy.limit_up_shakeout import LimitUpShakeoutStrategy
    from sequoia_x.strategy.ma_volume import MaVolumeStrategy
    from sequoia_x.strategy.turtle_trade import TurtleTradeStrategy
    from sequoia_x.strategy.uptrend_limit_down import UptrendLimitDownStrategy
    SQ_CLASSES = {
        "SeqX_HighTightFlag": HighTightFlagStrategy,
        "SeqX_LimitUpShake": LimitUpShakeoutStrategy,
        "SeqX_MaVolume": MaVolumeStrategy,
        "SeqX_Turtle": TurtleTradeStrategy,
        "SeqX_UptrendLD": UptrendLimitDownStrategy,
    }
except Exception as e:
    print(f"[WARN] Could not import Sequoia-X classes directly: {e}")

class _MockEngine:
    def __init__(self, frames: dict[str, pd.DataFrame]):
        self._frames = frames
    def get_local_symbols(self):
        return list(self._frames.keys())
    def get_ohlcv(self, sym):
        return self._frames[sym].copy()
    def get_circulating_market_caps(self, syms):
        return {s: 0.0 for s in syms}

def load_db():
    conn = sqlite3.connect(DB_PATH)
    df = pd.read_sql_query(
        "SELECT symbol, name, trade_date, open, high, low, close, volume, amount "
        "FROM daily_bars WHERE trade_date >= '2010-01-01' ORDER BY symbol, trade_date",
        conn,
    )
    conn.close()
    return df

def calc_ema(arr: np.ndarray, span: int) -> np.ndarray:
    alpha = 2.0 / (span + 1.0)
    out = np.empty_like(arr, dtype=np.float64)
    out[0] = arr[0]
    for i in range(1, len(arr)):
        out[i] = alpha * arr[i] + (1.0 - alpha) * out[i - 1]
    return out

def compute_stock_signals(g: pd.DataFrame) -> dict[str, np.ndarray]:
    o = g["open"].to_numpy(dtype=np.float64)
    h = g["high"].to_numpy(dtype=np.float64)
    l = g["low"].to_numpy(dtype=np.float64)
    c = g["close"].to_numpy(dtype=np.float64)
    v = g["volume"].to_numpy(dtype=np.float64)
    amt = g["amount"].to_numpy(dtype=np.float64)
    n = len(c)

    s_c = pd.Series(c)
    s_h = pd.Series(h)
    s_l = pd.Series(l)
    s_v = pd.Series(v)

    ma5 = s_c.rolling(5).mean().to_numpy()
    ma10 = s_c.rolling(10).mean().to_numpy()
    ma20 = s_c.rolling(20).mean().to_numpy()
    ma55 = s_c.rolling(55).mean().to_numpy()
    ma60 = s_c.rolling(60).mean().to_numpy()
    vma5_prev = s_v.shift(1).rolling(5).mean().to_numpy()
    vma20 = s_v.rolling(20).mean().to_numpy()
    vma20_prev = s_v.shift(1).rolling(20).mean().to_numpy()

    prev_c = np.concatenate([[np.nan], c[:-1]])
    prev2_c = np.concatenate([[np.nan, np.nan], c[:-2]])
    prev_v = np.concatenate([[np.nan], v[:-1]])
    prev_ma5 = np.concatenate([[np.nan], ma5[:-1]])
    prev_ma20 = np.concatenate([[np.nan], ma20[:-1]])
    prev_ma60 = np.concatenate([[np.nan], ma60[:-1]])

    h40 = s_h.rolling(40).max().to_numpy()
    l40 = s_l.rolling(40).min().to_numpy()
    h10 = s_h.rolling(10).max().to_numpy()
    l10 = s_l.rolling(10).min().to_numpy()
    h20_prev = s_h.shift(1).rolling(20).max().to_numpy()
    l20_prev = s_l.shift(1).rolling(20).min().to_numpy()
    l10_prev = s_l.shift(1).rolling(10).min().to_numpy()
    h120 = s_h.rolling(120, min_periods=60).max().to_numpy()
    c_shift120 = s_c.shift(120).to_numpy()

    # --- Exact Sequoia-X 5 per-stock strategies ---
    idx = np.arange(n)
    sig_htf = (idx >= 39) & (l40 > 0) & (l10 > 0) & (h40 / l40 > 1.6) & (h10 / l10 < 1.15) & (l10 >= h40 * 0.8) & (v < vma20_prev * 0.6)
    sig_lus = (idx >= 2) & (prev_c >= prev2_c * 1.095) & (c < o) & (v > prev_v * 2.0) & (l >= prev_c)
    sig_mav = (idx >= 19) & (prev_ma5 < prev_ma20) & (ma5 > ma20) & (v > vma20 * 1.5)
    sig_tur = (idx >= 20) & (c > h20_prev) & (amt > 100_000_000.0) & (c > o) & (c > prev_c)
    sig_uld = (idx >= 59) & (prev_ma20 > prev_ma60) & (c <= prev_c * 0.905) & (v > vma20 * 2.0)

    # --- Exact PanWatch _derive_market_scan_decision ---
    ema12 = calc_ema(c, 12)
    ema26 = calc_ema(c, 26)
    dif = ema12 - ema26
    dea = calc_ema(dif, 9)
    prev_dif = np.concatenate([[np.nan], dif[:-1]])
    prev_dea = np.concatenate([[np.nan], dea[:-1]])

    pts = np.zeros(n, dtype=np.int32)
    bull_ma = (ma5 > ma10) & (ma10 > ma20)
    bear_ma = (ma5 < ma10) & (ma10 < ma20)
    pts += np.where(bull_ma, 2, np.where(bear_ma, -2, 0))
    macd_gold = (prev_dif <= prev_dea) & (dif > dea)
    macd_dead = (prev_dif >= prev_dea) & (dif < dea)
    pts += np.where(macd_gold, 2, np.where(macd_dead, -2, 0))
    vr5 = np.where(vma5_prev > 0, v / vma5_prev, np.nan)
    pts += np.where(vr5 >= 1.8, 1, np.where(vr5 <= 0.7, -1, 0))
    pct = np.where(prev_c > 0, (c / prev_c - 1.0) * 100.0, np.nan)
    pts += np.where((pct >= 1.5) & (pct <= 8.5), 1, np.where(pct >= 10.5, -2, np.where(pct <= -5.5, 1, 0)))
    pullback = (l20_prev > 0) & (c > l20_prev) & (c <= l20_prev * 1.03)
    pts += np.where(pullback, 1, 0)

    sig_pw_buy = (idx >= 30) & (pts >= 4) & (amt > 50_000_000.0)
    sig_pw_add = (idx >= 30) & (pts >= 3) & (amt > 50_000_000.0)

    # --- AAA core strategies (daily_scanner.py / rebound.py) ---
    ma55_prev3 = np.concatenate([[np.nan]*3, ma55[:-3]])
    ma55_up = ma55 >= ma55_prev3 * 0.998
    vr20 = np.where(vma20_prev > 0, v / vma20_prev, 0.0)
    rng = np.maximum(h - l, 1e-9)
    close_pos = (c - l) / rng
    amt_yi = amt / 1e8
    aaa_score = close_pos * 3.0 + np.minimum(vr20, 4.0) * 0.6 + np.minimum(amt_yi / 10.0, 2.5)

    # AAA_Swing: close > MA55 & MA55 up & 20d breakout & vol >= 1.2x & amt >= 2yi
    sig_aaa_swing = (idx >= 60) & (c > ma55) & ma55_up & (c > h20_prev) & (c > o) & (vr20 >= 1.2) & (amt >= 2e8)
    # AAA_LowIgnite: close > MA55 & MA55 up & near 60d low (<1.25x) & vr >= 1.5 & pct 3%~9.5% & amt >= 2yi
    l60 = s_l.rolling(60).min().to_numpy()
    sig_aaa_low = (idx >= 60) & (c > ma55) & ma55_up & (l60 > 0) & (c <= l60 * 1.25) & (vr20 >= 1.5) & (pct >= 3.0) & (pct <= 9.5) & (amt >= 2e8)
    # AAA_DragonPB: had limit-up in past 10d, pullback near MA10/MA20 above MA55, shrink vol & red close
    lu = (prev_c > 0) & (c >= prev_c * 1.095)
    lu_10d = pd.Series(lu.astype(np.int32)).shift(1).rolling(10).max().fillna(0).to_numpy() > 0
    sig_aaa_dpb = (idx >= 60) & lu_10d & (c > ma55) & (c >= ma20 * 0.97) & (c <= ma10 * 1.03) & (v < vma20_prev * 0.85) & (c > o) & (amt >= 2e8)

    return {
        "SeqX_HighTightFlag": sig_htf,
        "SeqX_LimitUpShake": sig_lus,
        "SeqX_MaVolume": sig_mav,
        "SeqX_Turtle": sig_tur,
        "SeqX_UptrendLD": sig_uld,
        "PanWatch_Buy4": sig_pw_buy,
        "PanWatch_Add3": sig_pw_add,
        "AAA_Swing": sig_aaa_swing,
        "AAA_LowIgnite": sig_aaa_low,
        "AAA_DragonPB": sig_aaa_dpb,
        "_pct120": np.where(c_shift120 > 0, (c - c_shift120) / c_shift120, np.nan),
        "_h120": h120,
        "_ma55": ma55,
        "_l10_prev": l10_prev,
        "_l20_prev": l20_prev,
        "_h20_prev": h20_prev,
        "_score": aaa_score,
        "_open": o,
        "_high": h,
        "_low": l,
        "_close": c,
    }

def main():
    t0 = time.time()
    print("[1/4] Loading ashare_20y.db ...")
    raw = load_db()
    csi = raw[raw["symbol"] == "000300.SH"].sort_values("trade_date").reset_index(drop=True)
    csi_dates = csi["trade_date"].to_numpy()
    csi_close = csi["close"].to_numpy(dtype=np.float64)
    csi_ma20 = pd.Series(csi_close).rolling(20).mean().to_numpy()
    csi_idx_map = {d: i for i, d in enumerate(csi_dates)}
    csi_gate = {d: bool(csi_close[i] > csi_ma20[i]) for i, d in enumerate(csi_dates) if not np.isnan(csi_ma20[i])}

    def csi_ret(d: str, h: int) -> float:
        i = csi_idx_map.get(d)
        if i is None or i + 1 + h >= len(csi_close):
            return 0.0
        return csi_close[i + 1 + h] / csi_close[i + 1] - 1.0

    # Filter out indices and ST stocks
    st_mask = raw["name"].fillna("").str.upper().str.contains("ST")
    stocks = raw[(~raw["symbol"].isin(INDEX_SYMS)) & (~st_mask)]

    # --- 2. Parity verification on 120 sample stocks x 3 historical dates ---
    parity_lines = []
    if SQ_CLASSES:
        print("[2/4] Running 100% parity check against imported Sequoia-X classes ...")
        sample_syms = sorted(stocks["symbol"].unique())[:120]
        sub_df = stocks[stocks["symbol"].isin(sample_syms)]
        all_dates = sorted(d for d in sub_df["trade_date"].unique() if d >= "2018-01-01")
        check_dates = [all_dates[int(len(all_dates)*p)] for p in (0.25, 0.55, 0.85)] if len(all_dates) > 10 else []
        grouped_sample = {s: g.reset_index(drop=True) for s, g in sub_df.groupby("symbol", sort=False)}
        vec_sample = {s: compute_stock_signals(g) for s, g in grouped_sample.items()}

        for sname, cls in SQ_CLASSES.items():
            mismatches = 0
            total_checked = 0
            for dt in check_dates:
                frames = {}
                vec_set = set()
                for s, g in grouped_sample.items():
                    cut = g[g["trade_date"] <= dt]
                    if len(cut) == 0 or cut["trade_date"].iloc[-1] != dt:
                        continue
                    pos = len(cut) - 1
                    f = cut[["trade_date", "open", "high", "low", "close", "volume", "amount"]].rename(
                        columns={"trade_date": "date", "amount": "turnover"}
                    )
                    frames[s] = f
                    total_checked += 1
                    if bool(vec_sample[s][sname][pos]):
                        vec_set.add(s)
                eng = _MockEngine(frames)
                real_set = set(cls(eng, None).run())
                if real_set != vec_set:
                    mismatches += len(real_set ^ vec_set)
            status = "PASS 100%" if mismatches == 0 else f"DIFF={mismatches}"
            parity_lines.append(f"- `{sname}` (real `import` vs vectorized on {total_checked} stock-days): **{status}**")
            print(f"  [PARITY] {sname}: {status}")

    # --- 3. Full 15Y signal & return computation ---
    print("[3/4] Running full 15Y backtest across all stocks ...")
    STRAT_NAMES = [
        "SeqX_HighTightFlag", "SeqX_LimitUpShake", "SeqX_MaVolume",
        "SeqX_Turtle", "SeqX_UptrendLD", "SeqX_RpsBreakout",
        "PanWatch_Buy4", "PanWatch_Add3",
        "AAA_Swing", "AAA_LowIgnite", "AAA_DragonPB",
    ]
    # Also compute cross-sectional RPS120 >= 90 first
    rps_rows = []
    stock_cache = {}
    cnt_stocks = 0
    for sym, g in stocks.groupby("symbol", sort=False):
        g = g.reset_index(drop=True)
        if len(g) < 65:
            continue
        res = compute_stock_signals(g)
        dates = g["trade_date"].to_numpy()
        stock_cache[sym] = (dates, res)
        valid_rps = (dates >= START_DATE) & (~np.isnan(res["_pct120"])) & (res["_close"] >= res["_h120"] * 0.90)
        for idx in np.where(valid_rps)[0]:
            rps_rows.append((dates[idx], sym, idx, float(res["_pct120"][idx])))
        cnt_stocks += 1
        if cnt_stocks % 1000 == 0:
            print(f"  computed indicators: {cnt_stocks} stocks ({time.time()-t0:.1f}s)")

    # Cross-sectional rank for exact Sequoia-X RpsBreakoutStrategy (rps >= 90)
    print(f"  computing cross-sectional RPS120 across {len(rps_rows):,} candidate stock-days ...")
    rps_by_date = defaultdict(list)
    # Need ALL stocks with valid pct120 per date for exact percentile rank!
    all_pct_by_date = defaultdict(list)
    for sym, (dates, res) in stock_cache.items():
        p120 = res["_pct120"]
        mask = (dates >= START_DATE) & (~np.isnan(p120))
        for idx in np.where(mask)[0]:
            all_pct_by_date[dates[idx]].append((float(p120[idx]), sym, idx))

    rps_signals = defaultdict(set)
    for dt, arr in all_pct_by_date.items():
        m = len(arr)
        if m < 50:
            continue
        arr.sort(key=lambda x: x[0])
        thresh_idx = int(np.ceil(0.90 * m)) - 1
        thresh_val = arr[max(0, thresh_idx)][0]
        for val, sym, idx in arr:
            if val >= thresh_val:
                res = stock_cache[sym][1]
                if res["_close"][idx] >= res["_h120"][idx] * 0.90:
                    rps_signals[sym].add(idx)

    # Collect trades for both Protocol A (all signals fixed horizon) & Protocol B (daily Top-2 + trend exit)
    # Record: (date, score, r5, r10, r20, a10, trend_ret, trend_hold, pw_ret, pw_hold)
    records = {name: [] for name in STRAT_NAMES}

    def sim_trend_exit(o, c, ma55, l10_prev, buy_i):
        entry = o[buy_i]
        n = len(c)
        max_i = min(n - 1, buy_i + 60)
        for j in range(buy_i, max_i):
            # T+1 onwards: check daily close <= MA55 or close < 10d low -> exit next open
            if (not np.isnan(ma55[j]) and c[j] <= ma55[j]) or (not np.isnan(l10_prev[j]) and c[j] < l10_prev[j]):
                exit_i = min(j + 1, n - 1)
                return (o[exit_i] / entry - 1.0 - COST_RT), (exit_i - buy_i)
        return (c[max_i] / entry - 1.0 - COST_RT), (max_i - buy_i)

    def sim_pw_exit(o, h, l, c, support, resist, buy_i):
        entry = o[buy_i]
        sl = (support * 0.985) if (not np.isnan(support) and support > 0) else (entry * 0.95)
        tp = (resist * 0.99) if (not np.isnan(resist) and resist > entry) else (entry * 1.06)
        n = len(c)
        max_i = min(n - 1, buy_i + 10)
        for j in range(buy_i + 1, max_i + 1):
            if o[j] <= sl:
                return (o[j] / entry - 1.0 - COST_RT), (j - buy_i)
            if o[j] >= tp:
                return (o[j] / entry - 1.0 - COST_RT), (j - buy_i)
            if l[j] <= sl:
                return (sl / entry - 1.0 - COST_RT), (j - buy_i)
            if h[j] >= tp:
                return (tp / entry - 1.0 - COST_RT), (j - buy_i)
        return (c[max_i] / entry - 1.0 - COST_RT), (max_i - buy_i)

    for sym, (dates, res) in stock_cache.items():
        o, h, l, c = res["_open"], res["_high"], res["_low"], res["_close"]
        ma55, l10p = res["_ma55"], res["_l10_prev"]
        l20p, h20p = res["_l20_prev"], res["_h20_prev"]
        score = res["_score"]
        n = len(c)

        rps_idx_set = rps_signals.get(sym, set())
        for name in STRAT_NAMES:
            if name == "SeqX_RpsBreakout":
                idxs = sorted(rps_idx_set)
            else:
                idxs = np.where(res[name])[0]
            for i in idxs:
                if dates[i] < START_DATE or i + 21 >= n:
                    continue
                buy_i = i + 1
                if o[buy_i] <= 0 or o[buy_i] >= c[i] * 1.095:
                    continue  # skip unbuyable limit-up open
                entry = o[buy_i]
                r5 = c[buy_i + 4] / entry - 1.0 - COST_RT
                r10 = c[buy_i + 9] / entry - 1.0 - COST_RT
                r20 = c[buy_i + 19] / entry - 1.0 - COST_RT
                a10 = r10 - csi_ret(dates[i], 9)
                t_ret, t_hold = sim_trend_exit(o, c, ma55, l10p, buy_i)
                pw_ret, pw_hold = (0.0, 0)
                if name.startswith("PanWatch"):
                    pw_ret, pw_hold = sim_pw_exit(o, h, l, c, l20p[i], h20p[i], buy_i)
                records[name].append((dates[i], float(score[i]), r5, r10, r20, a10, t_ret, t_hold, pw_ret, pw_hold))

    # --- 4. Format Tables ---
    elapsed = time.time() - t0
    lines = [
        f"# 15Y Real Upstream Strategy Backtest ({START_DATE} ~ {csi_dates[-1]})",
        f"- DB: `{DB_PATH}` | Stocks: {cnt_stocks} (ex-ST/Index) | Elapsed: {elapsed:.1f}s | Cost: 0.30% RT | Buy: T+1 Open (skip >=+9.5% open)",
        "",
        "## Parity Check (Direct `import` of Upstream Sequoia-X Classes vs Vectorized)",
        *parity_lines,
        "",
        "## Table 1: Raw Signal Purity (All Signals, Fixed Horizon)",
        "| Strategy | Signals | Days | T+5 Net | T+10 Net | T+20 Net | Win10 | Alpha10 |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]

    for name in STRAT_NAMES:
        recs = records[name]
        if not recs:
            lines.append(f"| {name} | 0 | 0 | - | - | - | - | - |")
            continue
        days = len({r[0] for r in recs})
        r5 = np.mean([r[2] for r in recs]) * 100
        r10 = np.mean([r[3] for r in recs]) * 100
        r20 = np.mean([r[4] for r in recs]) * 100
        win10 = np.mean([r[3] > 0 for r in recs]) * 100
        a10 = np.mean([r[5] for r in recs]) * 100
        lines.append(f"| {name} | {len(recs):,} | {days} | {r5:+.2f}% | {r10:+.2f}% | {r20:+.2f}% | {win10:.1f}% | {a10:+.2f}% |")

    lines += [
        "",
        "## Table 2: Real Trading Loop (Daily Top-2 Picks + CSI300>MA20 Gate + MA55/10d-Low Trend Exit)",
        "| Strategy | Trades | AvgHold | NetMean | WinRate | PLR | SumRet% | WorstTrade |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]

    def summarize_top2(name: str, use_gate: bool, use_pw_exit: bool = False):
        by_day = defaultdict(list)
        for r in records[name]:
            if use_gate and not csi_gate.get(r[0], False):
                continue
            by_day[r[0]].append(r)
        picked = []
        for dt, arr in by_day.items():
            arr.sort(key=lambda x: x[1], reverse=True)
            picked.extend(arr[:MAX_DAILY_PICKS])
        if not picked:
            return None
        rets = np.array([r[8] if use_pw_exit else r[6] for r in picked], dtype=np.float64)
        holds = np.array([r[9] if use_pw_exit else r[7] for r in picked], dtype=np.float64)
        wins = rets[rets > 0]
        losses = rets[rets <= 0]
        plr = (np.mean(wins) / abs(np.mean(losses))) if (len(wins) > 0 and len(losses) > 0) else 0.0
        return (len(picked), float(np.mean(holds)), float(np.mean(rets)*100), float(np.mean(rets > 0)*100), plr, float(np.sum(rets)*100), float(np.min(rets)*100))

    for name in STRAT_NAMES:
        st = summarize_top2(name, use_gate=True, use_pw_exit=False)
        if st:
            tr, hd, mn, wr, plr, sm, wst = st
            lines.append(f"| {name} (Top2+Gate+TrendExit) | {tr:,} | {hd:.1f}d | {mn:+.2f}% | {wr:.1f}% | {plr:.2f} | {sm:+.0f}% | {wst:+.1f}% |")
        if name.startswith("PanWatch"):
            st2 = summarize_top2(name, use_gate=True, use_pw_exit=True)
            if st2:
                tr, hd, mn, wr, plr, sm, wst = st2
                lines.append(f"| {name} (Top2+Gate+PW_SL_TP) | {tr:,} | {hd:.1f}d | {mn:+.2f}% | {wr:.1f}% | {plr:.2f} | {sm:+.0f}% | {wst:+.1f}% |")

    report = "\n".join(lines)
    os.makedirs("docs/research", exist_ok=True)
    out_md = os.path.join("docs", "research", "2026-12-23-real-upstream-15y.md")
    with open(out_md, "w", encoding="utf-8") as f:
        f.write(report + "\n")
    print("\n" + report)
    print(f"\n[SAVED] {out_md}")

    # --- Bonus: dump UZI-Skill Group D & G exact rules for next-step UZI integration ---
    ic_p = pathlib.Path("_ext_repos/UZI-Skill/skills/deep-analysis/scripts/lib/investor_criteria.py")
    if ic_p.exists():
        src = ic_p.read_text(encoding="utf-8", errors="ignore")
        tree = ast.parse(src)
        wanted = {"LIVERMORE_RULES", "MINERVINI_RULES", "DARVAS_RULES", "GANN_RULES",
                  "SIMONS_RULES", "THORP_RULES", "SHAW_RULES", "ASNESS_RULES"}
        uz_out = []
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name) and t.id in wanted:
                        uz_out.append(ast.get_source_segment(src, node) or "")
        pathlib.Path("_ext_repos/uzi_dg_rules.txt").write_text("\n\n".join(uz_out), encoding="utf-8")
        print("[SAVED] _ext_repos/uzi_dg_rules.txt")

if __name__ == "__main__":
    main()
