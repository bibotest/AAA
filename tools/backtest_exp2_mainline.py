from __future__ import annotations
import os, sqlite3, time
from collections import defaultdict
import numpy as np
import pandas as pd

DB_PATH = "ashare_20y.db"
START_DATE = "2011-01-01"
COST_ONE_WAY = 0.0015
MAX_DAILY_PICKS = 2
INDEX_SYMS = {"000001.SH", "399006.SZ", "000688.SH", "000852.SH", "000300.SH"}

def load_db():
    conn = sqlite3.connect(DB_PATH)
    df = pd.read_sql_query(
        "SELECT symbol, name, trade_date, open, high, low, close, volume, amount "
        "FROM daily_bars WHERE trade_date >= '2009-06-01' ORDER BY symbol, trade_date",
        conn,
    )
    conn.close()
    return df

def build_index_gates(raw: pd.DataFrame, sym: str, fallback=None):
    sub = raw[raw["symbol"] == sym].sort_values("trade_date").reset_index(drop=True)
    dates = sub["trade_date"].to_numpy()
    c = sub["close"].to_numpy(dtype=np.float64)
    ma20 = pd.Series(c).rolling(20).mean().to_numpy()
    out = {d: (bool(c[i] > ma20[i]) if not np.isnan(ma20[i]) else False) for i, d in enumerate(dates)}
    if fallback:
        for d, val in fallback.items():
            if d not in out:
                out[d] = val
    return out, dates

def get_bar(arrs, dt: str):
    dates, o, h, l, c, pc, ma55, l10p = arrs
    k = int(np.searchsorted(dates, dt))
    if k < len(dates) and dates[k] == dt:
        return float(o[k]), float(h[k]), float(l[k]), float(c[k]), float(pc[k]), float(ma55[k]), float(l10p[k])
    return None

def simulate_f8a(calendar, cands_by_buy_dt, bars_map, entry_gate_fn, trail_trigger=None, trail_dd=None):
    cash = 1.0
    positions = {}
    eq_curve = np.empty(len(calendar), dtype=np.float64)
    trade_rets = []
    peak_eq = 1.0
    in_throttle = False

    for t, dt in enumerate(calendar):
        closed = []
        for sym, p in list(positions.items()):
            bar = get_bar(bars_map[sym], dt)
            if bar is None:
                continue
            o, h, l, c, pc, _ma55, _l10p = bar
            locked_dn = (h == l) and (not np.isnan(pc)) and (pc > 0) and (c <= pc * 0.905)
            shares, entry_px, buy_t, _lc, pending, max_px = p
            exit_px = None
            if pending:
                if not locked_dn and o > 0:
                    exit_px = o
            elif t > buy_t:
                sl_px = entry_px * 0.92
                if o <= sl_px:
                    if not locked_dn and o > 0:
                        exit_px = o
                    else:
                        p[4] = True
            if exit_px is not None:
                cash += shares * exit_px * (1.0 - COST_ONE_WAY)
                trade_rets.append((exit_px * (1.0 - COST_ONE_WAY)) / (entry_px * (1.0 + COST_ONE_WAY)) - 1.0)
                closed.append(sym)
        for sym in closed:
            positions.pop(sym, None)

        cur_eq_pre = cash + sum(p[0] * p[3] for p in positions.values())
        cur_dd = cur_eq_pre / peak_eq - 1.0
        if cur_dd <= -0.10:
            in_throttle = True
        elif cur_dd >= -0.05:
            in_throttle = False
        active_slots = 2 if in_throttle else 5

        cands = cands_by_buy_dt.get(dt)
        if cands and len(positions) < active_slots:
            valid = [x for x in cands if entry_gate_fn(x[1])]
            if valid:
                valid.sort(key=lambda x: x[0], reverse=True)
                for _sc, _sdt, sym, sig_close in valid[:MAX_DAILY_PICKS]:
                    if len(positions) >= active_slots or sym in positions:
                        continue
                    bar = get_bar(bars_map[sym], dt)
                    if bar is None or bar[0] <= 0 or bar[0] >= sig_close * 1.095:
                        continue
                    alloc = min(cash, cur_eq_pre * 0.16)
                    if alloc <= 1e-6:
                        continue
                    shares = (alloc * (1.0 - COST_ONE_WAY)) / bar[0]
                    cash -= alloc
                    positions[sym] = [shares, bar[0], t, bar[0], False, bar[1]]

        intraday_cash = 0.0
        closed_intra = []
        for sym, p in list(positions.items()):
            if t <= p[2]:
                continue
            bar = get_bar(bars_map[sym], dt)
            if bar is None:
                continue
            o, h, l, c, pc, _ma55, _l10p = bar
            locked_dn = (h == l) and (not np.isnan(pc)) and (pc > 0) and (c <= pc * 0.905)
            sl_px = p[1] * 0.92
            if l <= sl_px:
                if not locked_dn:
                    intraday_cash += p[0] * sl_px * (1.0 - COST_ONE_WAY)
                    trade_rets.append((sl_px * (1.0 - COST_ONE_WAY)) / (p[1] * (1.0 + COST_ONE_WAY)) - 1.0)
                    closed_intra.append(sym)
                else:
                    p[4] = True
        for sym in closed_intra:
            positions.pop(sym, None)
        cash += intraday_cash

        hold_val = 0.0
        for sym, p in positions.items():
            bar = get_bar(bars_map[sym], dt)
            if bar is not None:
                o, h, l, c, pc, ma55, l10p = bar
                if c > 0:
                    p[3] = c
                if h > p[5]:
                    p[5] = h
                profit_lock_hit = False
                if trail_trigger is not None and (p[5] / p[1] - 1.0) >= trail_trigger:
                    if c <= p[5] * (1.0 - trail_dd):
                        profit_lock_hit = True
                if (t - p[2]) >= 60 or (not np.isnan(ma55) and c <= ma55) or (not np.isnan(l10p) and c < l10p) or profit_lock_hit:
                    p[4] = True
            hold_val += p[0] * p[3]

        eq = cash + hold_val
        eq_curve[t] = eq
        if eq > peak_eq:
            peak_eq = eq

    years = len(calendar) / 242.0
    tot = (eq_curve[-1] / eq_curve[0] - 1.0) * 100.0
    cagr = ((eq_curve[-1] / eq_curve[0]) ** (1.0 / years) - 1.0) * 100.0
    max_dd = float(np.min(eq_curve / np.maximum.accumulate(eq_curve) - 1.0)) * 100.0
    drets = np.diff(eq_curve) / eq_curve[:-1]
    sharpe = float(np.mean(drets) / np.std(drets) * np.sqrt(242.0)) if np.std(drets) > 1e-12 else 0.0
    idx_2022 = next((k for k, d in enumerate(calendar) if d >= "2022-01-01"), 0)
    idx_2024 = next((k for k, d in enumerate(calendar) if d >= "2024-01-01"), 0)
    ret_22_26 = (eq_curve[-1] / eq_curve[idx_2022] - 1.0) * 100.0
    ret_24_26 = (eq_curve[-1] / eq_curve[idx_2024] - 1.0) * 100.0

    rets = np.array(trade_rets, dtype=np.float64)
    wr = float(np.mean(rets > 0) * 100) if len(rets) else 0.0
    max_consec, cur_consec = 0, 0
    for r in rets:
        if r <= 0:
            cur_consec += 1
            max_consec = max(max_consec, cur_consec)
        else:
            cur_consec = 0
    sorted_r = np.sort(rets)
    ex_top5_mean = float(np.mean(sorted_r[:-5]) * 100) if len(sorted_r) > 5 else 0.0
    gt30_cnt = int(np.sum(rets >= 0.30))
    return (len(rets), wr, tot, cagr, max_dd, sharpe, ret_22_26, ret_24_26, max_consec, ex_top5_mean, gt30_cnt)

def main():
    t0 = time.time()
    print("[1/3] Loading ashare_20y.db ...", flush=True)
    raw = load_db()
    g300, d300 = build_index_gates(raw, "000300.SH")
    g1000, _ = build_index_gates(raw, "000852.SH", fallback=g300)
    calendar = [d for d in d300 if d >= START_DATE]
    next_dt_map = {calendar[k]: calendar[k + 1] for k in range(len(calendar) - 1)}
    st_mask = raw["name"].fillna("").str.upper().str.contains("ST")
    stocks = raw[(~raw["symbol"].isin(INDEX_SYMS)) & (~st_mask)]
    e1000_20 = lambda d: g1000.get(d, False)

    print("[2/3] Fast array extraction ...", flush=True)
    cands_by_mode = {m: defaultdict(list) for m in ("L25", "L40", "L60", "NoCap_MA20")}
    bars_map = {}

    cnt = 0
    for sym, g in stocks.groupby("symbol", sort=False):
        cnt += 1
        if cnt % 1000 == 0:
            print(f"  processed {cnt} stocks ({time.time()-t0:.1f}s)...", flush=True)
        if len(g) < 225:
            continue
        dates = g["trade_date"].to_numpy()
        o = g["open"].to_numpy(dtype=np.float64)
        h = g["high"].to_numpy(dtype=np.float64)
        l = g["low"].to_numpy(dtype=np.float64)
        c = g["close"].to_numpy(dtype=np.float64)
        v = g["volume"].to_numpy(dtype=np.float64)
        amt = g["amount"].to_numpy(dtype=np.float64)
        n = len(c)
        idx = np.arange(n)

        s_c, s_l, s_v = pd.Series(c), pd.Series(l), pd.Series(v)
        ma20 = s_c.rolling(20).mean().to_numpy()
        ma50 = s_c.rolling(50).mean().to_numpy()
        ma55 = s_c.rolling(55).mean().to_numpy()
        ma55_p3 = s_c.rolling(55).mean().shift(3).to_numpy()
        ma150 = s_c.rolling(150).mean().to_numpy()
        ma200 = s_c.rolling(200).mean().to_numpy()
        ma200_p20 = s_c.rolling(200).mean().shift(20).to_numpy()

        vma20_prev = s_v.shift(1).rolling(20).mean().to_numpy()
        prev_c = np.concatenate([[np.nan], c[:-1]])
        l10_prev = s_l.shift(1).rolling(10).min().to_numpy()
        l60 = s_l.rolling(60).min().to_numpy()

        delta = s_c.diff()
        gain = delta.clip(lower=0.0).ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
        loss = (-delta).clip(lower=0.0).ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
        rs = gain / loss.replace(0.0, np.nan)
        rsi14 = (100.0 - 100.0 / (1.0 + rs)).fillna(50.0).to_numpy()
        vol_1y = (s_c.pct_change().rolling(250, min_periods=60).std() * np.sqrt(250.0) * 100.0).to_numpy()

        uzi_risk = (rsi14 < 75.0) & (vol_1y > 0.0) & (vol_1y < 60.0)
        stage2 = (idx >= 220) & (c > ma50) & (ma50 > ma150) & (ma150 > ma200) & (ma200 >= ma200_p20)
        vr20 = np.where(vma20_prev > 0, v / vma20_prev, 0.0)
        pct = np.where(prev_c > 0, (c / prev_c - 1.0) * 100.0, np.nan)
        ma55_up = ma55 >= ma55_p3 * 0.998

        base = (dates >= START_DATE) & (idx >= 220) & (c > ma55) & ma55_up & (vr20 >= 1.5) & (pct >= 3.0) & (pct <= 9.5) & (amt >= 2e8) & stage2 & uzi_risk
        if not np.any(base):
            continue

        rng = np.maximum(h - l, 1e-9)
        score = ((c - l) / rng) * 3.0 + np.minimum(vr20, 4.0) * 0.6 + np.minimum((amt / 1e8) / 10.0, 2.5)

        mode_sigs = {
            "L25": base & (l60 > 0) & (c <= l60 * 1.25),
            "L40": base & (l60 > 0) & (c <= l60 * 1.40),
            "L60": base & (l60 > 0) & (c <= l60 * 1.60),
            "NoCap_MA20": base & (ma20 > 0) & (c <= ma20 * 1.15),
        }
        any_added = False
        for m, sig in mode_sigs.items():
            for i in np.where(sig)[0]:
                buy_dt = next_dt_map.get(dates[i])
                if buy_dt is not None:
                    cands_by_mode[m][buy_dt].append((float(score[i]), dates[i], sym, float(c[i])))
                    any_added = True
        if any_added:
            mask = dates >= START_DATE
            bars_map[sym] = (dates[mask], o[mask], h[mask], l[mask], c[mask], prev_c[mask], ma55[mask], l10_prev[mask])

    print(f"[3/3] Extraction done in {time.time()-t0:.1f}s. Running 6 simulations ...", flush=True)
    MODES = [
        ("A_Base (Low60<=25%)",              "L25",        None, None),
        ("B_Relax40 (Low60<=40%)",           "L40",        None, None),
        ("C_Relax60 (Low60<=60%)",           "L60",        None, None),
        ("D_NoLowCap (Close<=MA20*1.15)",    "NoCap_MA20", None, None),
        ("E_Base + ProfitLock(25%->10%)",    "L25",        0.25, 0.10),
        ("F_Relax40 + ProfitLock(25%->10%)", "L40",        0.25, 0.10),
    ]

    lines = [
        f"# Exp 2 & 3: Low60 Relaxation, Profit-Lock & Execution Stress ({START_DATE} ~ {calendar[-1]})",
        f"- Engine: F8-A (P0-1/P0-2 Fixed) | Total Elapsed: {time.time()-t0:.1f}s",
        "",
        "| Model | Trades | WinRate | TotalRet | CAGR | MaxDD | Sharpe | 2022-26 | 2024-26 | MaxConsecLoss | ExTop5Mean | >=30%Trades |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for label, mode, tt, td in MODES:
        tr, wr, tot, cagr, mdd, sh, r22, r24, mcl, ex5, g30 = simulate_f8a(calendar, cands_by_mode[mode], bars_map, e1000_20, tt, td)
        row = f"| {label} | {tr:,} | {wr:.1f}% | {tot:+.1f}% | {cagr:+.2f}% | {mdd:.1f}% | {sh:.2f} | {r22:+.1f}% | {r24:+.1f}% | {mcl} | {ex5:+.2f}% | {g30} |"
        lines.append(row)
        print(f"  Done -> {row}", flush=True)

    report = "\n".join(lines)
    os.makedirs("docs/research", exist_ok=True)
    out_md = os.path.join("docs", "research", "2026-12-23-exp2-mainline-and-profit.md")
    with open(out_md, "w", encoding="utf-8") as f:
        f.write(report + "\n")
    print(f"\n[SAVED] {out_md}")

if __name__ == "__main__":
    main()
