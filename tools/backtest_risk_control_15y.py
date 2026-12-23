from __future__ import annotations
import os
import time
from collections import defaultdict
import numpy as np
import pandas as pd

if __package__:
    from .backtest_common import build_index_gates, load_daily_bars
else:
    from backtest_common import build_index_gates, load_daily_bars

DB_PATH = "ashare_20y.db"
START_DATE = "2011-01-01"
COST_ONE_WAY = 0.0015  # 0.30% RT
MAX_DAILY_PICKS = 2
MAX_SLOTS = 10
INDEX_SYMS = {"000001.SH", "399006.SZ", "000688.SH", "000852.SH", "000300.SH"}

def load_db():
    return load_daily_bars(DB_PATH)


def extract_champion_signals(g: pd.DataFrame):
    o = g["open"].to_numpy(dtype=np.float64)
    h = g["high"].to_numpy(dtype=np.float64)
    l = g["low"].to_numpy(dtype=np.float64)
    c = g["close"].to_numpy(dtype=np.float64)
    v = g["volume"].to_numpy(dtype=np.float64)
    amt = g["amount"].to_numpy(dtype=np.float64)
    n = len(c)
    idx = np.arange(n)

    s_c = pd.Series(c)
    s_l = pd.Series(l)
    s_v = pd.Series(v)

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

    sig = (
        (idx >= 220) & (c > ma55) & ma55_up & (l60 > 0) & (c <= l60 * 1.25)
        & (vr20 >= 1.5) & (pct >= 3.0) & (pct <= 9.5) & (amt >= 2e8)
        & stage2 & uzi_risk
    )

    rng = np.maximum(h - l, 1e-9)
    close_pos = (c - l) / rng
    score = close_pos * 3.0 + np.minimum(vr20, 4.0) * 0.6 + np.minimum((amt / 1e8) / 10.0, 2.5)
    return sig, score, o, h, l, c, prev_c, ma55, l10_prev

def simulate(
    calendar: list[str],
    cands_by_buy_dt: dict[str, list[tuple]],
    bars_map: dict[str, dict[str, tuple]],
    entry_gate_fn,
    force_exit_fn=None,
    hard_sl: float | None = None,
    trail_trigger: float | None = None,
    trail_dd: float | None = None,
    dd_throttle: bool = False,
):
    cash = 1.0
    # sym -> [shares, entry_px, buy_t, last_close, peak_close, pending_exit]
    positions = {}
    eq_curve = np.empty(len(calendar), dtype=np.float64)
    trade_rets = []
    trade_holds = []
    peak_eq = 1.0
    in_throttle = False

    for t, dt in enumerate(calendar):
        # 1) Exits at open / intraday hard SL
        closed = []
        for sym, p in list(positions.items()):
            bar = bars_map[sym].get(dt)
            if bar is None:
                continue  # suspended
            o, h, l, c, pc, _ma55, _l10p = bar
            locked_dn = (h == l) and (not np.isnan(pc)) and (pc > 0) and (c <= pc * 0.905)
            shares, entry_px, buy_t, _lc, _pk, pending = p

            exit_px = None
            if pending:
                if not locked_dn and o > 0:
                    exit_px = o
            elif t > buy_t and hard_sl is not None:
                sl_px = entry_px * (1.0 - hard_sl)
                if o <= sl_px:
                    if not locked_dn and o > 0:
                        exit_px = o
                    else:
                        p[5] = True  # retry next non-locked open
                elif l <= sl_px:
                    if not locked_dn:
                        exit_px = sl_px
                    else:
                        p[5] = True

            if exit_px is not None:
                proceeds = shares * exit_px * (1.0 - COST_ONE_WAY)
                cash += proceeds
                net_r = (exit_px * (1.0 - COST_ONE_WAY)) / (entry_px * (1.0 + COST_ONE_WAY)) - 1.0
                trade_rets.append(net_r)
                trade_holds.append(t - buy_t)
                closed.append(sym)
        for sym in closed:
            positions.pop(sym, None)

        # 2) Entries at open
        active_slots = MAX_SLOTS
        if dd_throttle:
            cur_eq_pre = cash + sum(p[0] * p[3] for p in positions.values())
            cur_dd = cur_eq_pre / peak_eq - 1.0
            if cur_dd <= -0.12:
                in_throttle = True
            elif cur_dd >= -0.06:
                in_throttle = False
            if in_throttle:
                active_slots = MAX_SLOTS // 2

        cands = cands_by_buy_dt.get(dt)
        if cands and len(positions) < active_slots:
            valid = [x for x in cands if entry_gate_fn(x[1])]  # x = (score, sig_dt, sym, entry_px)
            if valid:
                valid.sort(key=lambda x: x[0], reverse=True)
                cur_eq = cash + sum(p[0] * p[3] for p in positions.values())
                for _sc, _sdt, sym, entry_px in valid[:MAX_DAILY_PICKS]:
                    if len(positions) >= active_slots or sym in positions:
                        continue
                    alloc = min(cash, cur_eq / active_slots)
                    if alloc <= 1e-6:
                        continue
                    shares = (alloc * (1.0 - COST_ONE_WAY)) / entry_px
                    cash -= alloc
                    positions[sym] = [shares, entry_px, t, entry_px, entry_px, False]

        # 3) Close mark-to-market & schedule tomorrow's exits
        mkt_bear_exit = (force_exit_fn is not None) and (not force_exit_fn(dt))
        hold_val = 0.0
        for sym, p in positions.items():
            bar = bars_map[sym].get(dt)
            if bar is not None:
                o, h, l, c, pc, ma55, l10p = bar
                if c > 0:
                    p[3] = c
                    if c > p[4]:
                        p[4] = c
                # Evaluate exit conditions at close (T+0 onwards -> exits T+1 open)
                if (t - p[2]) >= 60:
                    p[5] = True
                elif (not np.isnan(ma55) and c <= ma55) or (not np.isnan(l10p) and c < l10p):
                    p[5] = True
                elif mkt_bear_exit:
                    p[5] = True
                elif trail_trigger is not None and trail_dd is not None:
                    if p[4] >= p[1] * (1.0 + trail_trigger) and c <= p[4] * (1.0 - trail_dd):
                        p[5] = True
            hold_val += p[0] * p[3]

        eq = cash + hold_val
        eq_curve[t] = eq
        if eq > peak_eq:
            peak_eq = eq

    years = len(calendar) / 242.0
    tot = (eq_curve[-1] / eq_curve[0] - 1.0) * 100.0
    cagr = ((eq_curve[-1] / eq_curve[0]) ** (1.0 / years) - 1.0) * 100.0
    peaks = np.maximum.accumulate(eq_curve)
    dds = eq_curve / peaks - 1.0
    max_dd = float(np.min(dds)) * 100.0
    calmar = cagr / abs(max_dd) if max_dd < -1e-6 else 0.0
    drets = np.diff(eq_curve) / eq_curve[:-1]
    sharpe = float(np.mean(drets) / np.std(drets) * np.sqrt(242.0)) if np.std(drets) > 1e-12 else 0.0

    rets = np.array(trade_rets, dtype=np.float64)
    if len(rets) == 0:
        stats = (0, 0.0, 0.0, 0.0, 0.0, tot, cagr, max_dd, calmar, sharpe, 0.0)
    else:
        wins, losses = rets[rets > 0], rets[rets <= 0]
        plr = (float(np.mean(wins)) / abs(float(np.mean(losses)))) if (len(wins) and len(losses)) else 0.0
        stats = (
            len(rets), float(np.mean(trade_holds)), float(np.mean(rets) * 100.0),
            float(np.mean(rets > 0) * 100.0), plr, tot, cagr, max_dd, calmar, sharpe,
            float(np.min(rets) * 100.0),
        )
    return stats, eq_curve

def yearly_breakdown(calendar: list[str], eq: np.ndarray):
    by_y = defaultdict(list)
    for d, v in zip(calendar, eq):
        by_y[d[:4]].append(v)
    out = {}
    prev_end = eq[0]
    for y in sorted(by_y.keys()):
        arr = np.array(by_y[y], dtype=np.float64)
        yr_ret = (arr[-1] / prev_end - 1.0) * 100.0
        yr_dd = float(np.min(arr / np.maximum.accumulate(arr) - 1.0)) * 100.0
        out[y] = (yr_ret, yr_dd)
        prev_end = arr[-1]
    return out

def main():
    t0 = time.time()
    print("[1/3] Loading ashare_20y.db & index gates ...")
    raw = load_db()
    g300, d300, c300 = build_index_gates(raw, "000300.SH")
    g1000, d1000, _ = build_index_gates(raw, "000852.SH", fallback=g300)
    calendar = [d for d in d300 if d >= START_DATE]
    csi_eq = np.array([c300[i] for i, d in enumerate(d300) if d >= START_DATE], dtype=np.float64)
    csi_eq = csi_eq / csi_eq[0]

    st_mask = raw["name"].fillna("").str.upper().str.contains("ST")
    stocks = raw[(~raw["symbol"].isin(INDEX_SYMS)) & (~st_mask)]

    print("[2/3] Extracting AAA_LowIgnite + UZI_Stage2 candidates ...")
    cands_by_buy_dt = defaultdict(list)
    bars_map = {}
    cnt = 0
    for sym, g in stocks.groupby("symbol", sort=False):
        g = g.reset_index(drop=True)
        if len(g) < 225:
            continue
        dates = g["trade_date"].to_numpy()
        sig, score, o, h, l, c, pc, ma55, l10p = extract_champion_signals(g)
        idxs = np.where((dates >= START_DATE) & sig)[0]
        if len(idxs) > 0:
            n = len(c)
            added = False
            for i in idxs:
                if i + 2 >= n:
                    continue
                buy_i = i + 1
                if o[buy_i] <= 0 or o[buy_i] >= c[i] * 1.095:
                    continue
                cands_by_buy_dt[dates[buy_i]].append((float(score[i]), dates[i], sym, float(o[buy_i])))
                added = True
            if added:
                mask = dates >= START_DATE
                bars_map[sym] = {
                    dates[k]: (o[k], h[k], l[k], c[k], pc[k], ma55[k], l10p[k])
                    for k in np.where(mask)[0]
                }
        cnt += 1
        if cnt % 1000 == 0:
            print(f"  scanned {cnt} stocks ({time.time()-t0:.1f}s)")

    print(f"[3/3] Simulating 13 risk-control variants ({len(bars_map)} active stocks) ...")
    e300_20 = lambda d: g300.get(d, (False, False))[0]
    e300_60 = lambda d: g300.get(d, (False, False))[1]
    e1000_20 = lambda d: g1000.get(d, (False, False))[0]
    e1000_60 = lambda d: g1000.get(d, (False, False))[1]
    e_dual = lambda d: e300_60(d) and e1000_20(d)

    VARIANTS = [
        ("A0_Base (300>MA20)",                     e300_20,  None,     None, None, None, False),
        ("A1_Gate_300>MA60",                       e300_60,  None,     None, None, None, False),
        ("A2_Gate_1000>MA20",                      e1000_20, None,     None, None, None, False),
        ("A3_Gate_Dual(300>60&1000>20)",           e_dual,   None,     None, None, None, False),
        ("A4_300>20 + BearExit(300<60)",           e300_20,  e300_60,  None, None, None, False),
        ("A5_1000>20 + BearExit(1000<60)",         e1000_20, e1000_60, None, None, None, False),
        ("B1_Base + HardSL_-8%",                   e300_20,  None,     0.08, None, None, False),
        ("B2_Base + HardSL_-10%",                  e300_20,  None,     0.10, None, None, False),
        ("B3_Base + HardSL_-12%",                  e300_20,  None,     0.12, None, None, False),
        ("C1_DualGate + HardSL_-10%",              e_dual,   None,     0.10, None, None, False),
        ("C2_1000>20 + BearExit60 + SL10%",        e1000_20, e1000_60, 0.10, None, None, False),
        ("C3_300>20 + BearExit60 + SL12%+Tr15/8",  e300_20,  e300_60,  0.12, 0.15, 0.08, False),
        ("C4_Base + SL12% + DDThrottle(12%->50%)", e300_20,  None,     0.12, None, None, True),
    ]

    rows = []
    curves = {}
    for name, eg, fe, sl, tt, td, ddt in VARIANTS:
        st, eq = simulate(calendar, cands_by_buy_dt, bars_map, eg, fe, sl, tt, td, ddt)
        rows.append((name, st))
        curves[name] = eq

    # Pick best Calmar variant (with MaxDD > -30% preferred, else overall best Calmar)
    under30 = [r for r in rows if r[1][7] > -30.0]
    best_name = max(under30 if under30 else rows, key=lambda r: r[1][8])[0]

    lines = [
        f"# 15Y Risk-Control & Market-Gate Ablation on AAA_LowIgnite+UZI_Stage2 ({START_DATE} ~ {calendar[-1]})",
        f"- DB: `{DB_PATH}` | Active Stocks: {len(bars_map)} | Slots: {MAX_SLOTS} | Cost: 0.30% RT | Limit-Down Lock Handled | Elapsed: {time.time()-t0:.1f}s",
        "",
        "| Variant | Trades | Hold | NetMean | WinRate | PLR | TotalRet | CAGR | MaxDD | Calmar | Sharpe | Worst |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name, (tr, hd, mn, wr, plr, tot, cagr, mdd, cal, sh, wst) in rows:
        lines.append(
            f"| {name} | {tr:,} | {hd:.1f}d | {mn:+.2f}% | {wr:.1f}% | {plr:.2f} | {tot:+.1f}% | {cagr:+.2f}% | {mdd:.1f}% | {cal:.2f} | {sh:.2f} | {wst:+.1f}% |"
        )

    # CSI300 benchmark row
    yrs = len(calendar) / 242.0
    c_tot = (csi_eq[-1] - 1.0) * 100.0
    c_cagr = (csi_eq[-1] ** (1.0 / yrs) - 1.0) * 100.0
    c_dd = float(np.min(csi_eq / np.maximum.accumulate(csi_eq) - 1.0)) * 100.0
    c_dr = np.diff(csi_eq) / csi_eq[:-1]
    c_sh = float(np.mean(c_dr) / np.std(c_dr) * np.sqrt(242.0))
    lines.append(f"| Benchmark: CSI300 Buy&Hold | - | - | - | - | - | {c_tot:+.1f}% | {c_cagr:+.2f}% | {c_dd:.1f}% | {c_cagr/abs(c_dd):.2f} | {c_sh:.2f} | - |")

    # Yearly breakdown: A0_Base vs Best Variant vs CSI300
    yb_base = yearly_breakdown(calendar, curves["A0_Base (300>MA20)"])
    yb_best = yearly_breakdown(calendar, curves[best_name])
    yb_csi = yearly_breakdown(calendar, csi_eq)

    lines += [
        "",
        f"## Yearly Breakdown: Base vs Best Risk-Controlled (`{best_name}`) vs CSI300",
        "| Year | Base Ret (DD) | Best Ret (DD) | CSI300 Ret (DD) |",
        "| :--- | ---: | ---: | ---: |",
    ]
    for y in sorted(yb_base.keys()):
        b_r, b_d = yb_base[y]
        k_r, k_d = yb_best[y]
        c_r, c_d = yb_csi[y]
        lines.append(f"| {y} | {b_r:+.1f}% ({b_d:.1f}%) | {k_r:+.1f}% ({k_d:.1f}%) | {c_r:+.1f}% ({c_d:.1f}%) |")

    report = "\n".join(lines)
    os.makedirs("docs/research", exist_ok=True)
    out_md = os.path.join("docs", "research", "2026-12-23-risk-control-15y.md")
    with open(out_md, "w", encoding="utf-8") as f:
        f.write(report + "\n")
    print("\n" + report)
    print(f"\n[SAVED] {out_md}")

if __name__ == "__main__":
    main()
