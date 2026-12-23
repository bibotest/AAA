from __future__ import annotations
import os, sqlite3, time
from collections import defaultdict
import numpy as np
import pandas as pd

DB_PATH = "ashare_20y.db"
START_DATE = "2011-01-01"
COST_ONE_WAY = 0.0015  # 0.30% RT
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

def build_index_gates(raw: pd.DataFrame, sym: str, fallback: dict[str, tuple[bool, bool]] | None = None):
    sub = raw[raw["symbol"] == sym].sort_values("trade_date").reset_index(drop=True)
    dates = sub["trade_date"].to_numpy()
    c = sub["close"].to_numpy(dtype=np.float64)
    ma20 = pd.Series(c).rolling(20).mean().to_numpy()
    ma60 = pd.Series(c).rolling(60).mean().to_numpy()
    out = {}
    for i, d in enumerate(dates):
        ok20 = bool(c[i] > ma20[i]) if not np.isnan(ma20[i]) else False
        ok60 = bool(c[i] > ma60[i]) if not np.isnan(ma60[i]) else False
        out[d] = (ok20, ok60)
    if fallback:
        for d, val in fallback.items():
            if d not in out:
                out[d] = val
    return out, dates, c

def extract_champion_signals(g: pd.DataFrame):
    o = g["open"].to_numpy(dtype=np.float64)
    h = g["high"].to_numpy(dtype=np.float64)
    l = g["low"].to_numpy(dtype=np.float64)
    c = g["close"].to_numpy(dtype=np.float64)
    v = g["volume"].to_numpy(dtype=np.float64)
    amt = g["amount"].to_numpy(dtype=np.float64)
    n = len(c)
    idx = np.arange(n)

    s_c, s_l, s_v = pd.Series(c), pd.Series(l), pd.Series(v)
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
    score = ((c - l) / rng) * 3.0 + np.minimum(vr20, 4.0) * 0.6 + np.minimum((amt / 1e8) / 10.0, 2.5)
    return sig, score, o, h, l, c, prev_c, ma55, l10_prev

def simulate(
    calendar: list[str],
    cands_by_buy_dt: dict[str, list[tuple]],
    bars_map: dict[str, dict[str, tuple]],
    entry_gate_fn,
    max_slots: int,
    per_slot_pct: float,
    hard_sl: float = 0.08,
    dd_trigger: float | None = None,
    dd_recover: float | None = None,
    dd_slots: int | None = None,
    dd_mode: str = "A",  # A: stop new entries | B: trim to dd_slots strongest | C: trim all proportionally
    force_exit_fn=None,
):
    cash = 1.0
    positions = {}  # sym -> [shares, entry_px, buy_t, last_close, pending_exit]
    eq_curve = np.empty(len(calendar), dtype=np.float64)
    trade_rets, trade_holds, trade_reasons = [], [], []
    peak_eq = 1.0
    in_throttle = False

    for t, dt in enumerate(calendar):
        # 1) 09:30 Open Exits ONLY (pending exits & gap stop-loss)
        closed = []
        for sym, p in list(positions.items()):
            bar = bars_map[sym].get(dt)
            if bar is None:
                continue
            o, h, l, c, pc, _ma55, _l10p = bar
            locked_dn = (h == l) and (not np.isnan(pc)) and (pc > 0) and (c <= pc * 0.905)
            shares, entry_px, buy_t, _lc, pending = p

            exit_px, reason = None, None
            if pending:
                if not locked_dn and o > 0:
                    exit_px, reason = o, "signal_exit"
            elif t > buy_t:
                sl_px = entry_px * (1.0 - hard_sl)
                if o <= sl_px:
                    if not locked_dn and o > 0:
                        exit_px, reason = o, "gap_sl"
                    else:
                        p[4] = True

            if exit_px is not None:
                cash += shares * exit_px * (1.0 - COST_ONE_WAY)
                net_r = (exit_px * (1.0 - COST_ONE_WAY)) / (entry_px * (1.0 + COST_ONE_WAY)) - 1.0
                trade_rets.append(net_r)
                trade_holds.append(t - buy_t)
                trade_reasons.append(reason)
                closed.append(sym)
        for sym in closed:
            positions.pop(sym, None)

        # 1.5) Drawdown throttle check & active trim (B / C modes) at 09:30 Open
        active_slots = max_slots
        if dd_trigger is not None and dd_slots is not None:
            cur_eq_pre = cash + sum(p[0] * p[3] for p in positions.values())
            cur_dd = cur_eq_pre / peak_eq - 1.0
            if cur_dd <= -dd_trigger:
                in_throttle = True
            elif cur_dd >= -(dd_recover or dd_trigger * 0.5):
                in_throttle = False
            if in_throttle:
                active_slots = dd_slots
                if dd_mode == "B" and len(positions) > dd_slots:
                    # Keep strongest by unrealized return, sell weakest at open
                    ranked = sorted(positions.items(), key=lambda kv: kv[1][3] / kv[1][1], reverse=True)
                    for sym, p in ranked[dd_slots:]:
                        if t <= p[2]:
                            continue
                        bar = bars_map[sym].get(dt)
                        if bar is None:
                            continue
                        o, h, l, c, pc, _, _ = bar
                        locked_dn = (h == l) and (not np.isnan(pc)) and (pc > 0) and (c <= pc * 0.905)
                        if not locked_dn and o > 0:
                            cash += p[0] * o * (1.0 - COST_ONE_WAY)
                            net_r = (o * (1.0 - COST_ONE_WAY)) / (p[1] * (1.0 + COST_ONE_WAY)) - 1.0
                            trade_rets.append(net_r)
                            trade_holds.append(t - p[2])
                            trade_reasons.append("dd_trim_B")
                            positions.pop(sym, None)
                elif dd_mode == "C" and len(positions) > 0:
                    target_hold_val = cur_eq_pre * (dd_slots * per_slot_pct)
                    cur_hold_val = sum(p[0] * p[3] for p in positions.values())
                    if cur_hold_val > target_hold_val * 1.02:
                        keep_ratio = target_hold_val / cur_hold_val
                        for sym, p in list(positions.items()):
                            if t <= p[2]:
                                continue
                            bar = bars_map[sym].get(dt)
                            if bar is None:
                                continue
                            o, h, l, c, pc, _, _ = bar
                            locked_dn = (h == l) and (not np.isnan(pc)) and (pc > 0) and (c <= pc * 0.905)
                            if not locked_dn and o > 0:
                                sell_sh = p[0] * (1.0 - keep_ratio)
                                p[0] -= sell_sh
                                cash += sell_sh * o * (1.0 - COST_ONE_WAY)

        # 2) 09:30 Open Entries (P0-2: lock post-close Top2 first, skip if suspended or open>=9.5%, NO substitution)
        cands = cands_by_buy_dt.get(dt)
        if cands and len(positions) < active_slots:
            valid = [x for x in cands if entry_gate_fn(x[1])]
            if valid:
                valid.sort(key=lambda x: x[0], reverse=True)
                cur_eq = cash + sum(p[0] * p[3] for p in positions.values())
                for _sc, _sdt, sym, sig_close in valid[:MAX_DAILY_PICKS]:
                    if len(positions) >= active_slots or sym in positions:
                        continue
                    bar = bars_map[sym].get(dt)
                    if bar is None:
                        continue  # suspended on target buy date -> skip, do not defer
                    o = bar[0]
                    if o <= 0 or o >= sig_close * 1.095:
                        continue  # gap up >=9.5% -> skip, do not substitute #3
                    alloc = min(cash, cur_eq * per_slot_pct)
                    if alloc <= 1e-6:
                        continue
                    shares = (alloc * (1.0 - COST_ONE_WAY)) / o
                    cash -= alloc
                    positions[sym] = [shares, o, t, o, False]

        # 3) 09:30-15:00 Intraday Stop-Loss (P0-1: cash released here is ONLY available tomorrow!)
        intraday_cash = 0.0
        closed_intra = []
        for sym, p in list(positions.items()):
            if t <= p[2]:
                continue  # T+1: bought today cannot sell today
            bar = bars_map[sym].get(dt)
            if bar is None:
                continue
            o, h, l, c, pc, _ma55, _l10p = bar
            locked_dn = (h == l) and (not np.isnan(pc)) and (pc > 0) and (c <= pc * 0.905)
            shares, entry_px, buy_t, _lc, _pending = p
            sl_px = entry_px * (1.0 - hard_sl)
            if l <= sl_px:
                if not locked_dn:
                    intraday_cash += shares * sl_px * (1.0 - COST_ONE_WAY)
                    net_r = (sl_px * (1.0 - COST_ONE_WAY)) / (entry_px * (1.0 + COST_ONE_WAY)) - 1.0
                    trade_rets.append(net_r)
                    trade_holds.append(t - buy_t)
                    trade_reasons.append("intraday_sl")
                    closed_intra.append(sym)
                else:
                    p[4] = True
        for sym in closed_intra:
            positions.pop(sym, None)
        cash += intraday_cash

        # 4) 15:00 Close MTM & schedule exits for tomorrow
        mkt_bear_exit = (force_exit_fn is not None) and (not force_exit_fn(dt))
        hold_val = 0.0
        for sym, p in positions.items():
            bar = bars_map[sym].get(dt)
            if bar is not None:
                o, h, l, c, pc, ma55, l10p = bar
                if c > 0:
                    p[3] = c
                if (t - p[2]) >= 60 or (not np.isnan(ma55) and c <= ma55) or (not np.isnan(l10p) and c < l10p) or mkt_bear_exit:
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
    calmar = cagr / abs(max_dd) if max_dd < -1e-6 else 0.0
    drets = np.diff(eq_curve) / eq_curve[:-1]
    sharpe = float(np.mean(drets) / np.std(drets) * np.sqrt(242.0)) if np.std(drets) > 1e-12 else 0.0

    # 2022-2026 cumulative return
    idx_2022 = next((k for k, d in enumerate(calendar) if d >= "2022-01-01"), 0)
    ret_5y = (eq_curve[-1] / eq_curve[idx_2022] - 1.0) * 100.0

    rets = np.array(trade_rets, dtype=np.float64)
    wins, losses = rets[rets > 0], rets[rets <= 0]
    plr = (float(np.mean(wins)) / abs(float(np.mean(losses)))) if (len(wins) and len(losses)) else 0.0

    sl_rets = [r for r, rs in zip(trade_rets, trade_reasons) if rs in ("gap_sl", "intraday_sl")]
    gap_cnt = sum(1 for rs in trade_reasons if rs == "gap_sl")
    tail = (
        float(np.mean(sl_rets) * 100) if sl_rets else 0.0,
        float(np.mean(rets < -0.10) * 100) if len(rets) else 0.0,
        float(np.mean(rets < -0.15) * 100) if len(rets) else 0.0,
        gap_cnt,
        len(sl_rets),
    )
    stats = (len(rets), float(np.mean(trade_holds)), float(np.mean(rets)*100), float(np.mean(rets>0)*100),
             plr, tot, cagr, max_dd, calmar, sharpe, float(np.min(rets)*100), ret_5y)
    return stats, eq_curve, tail

def main():
    t0 = time.time()
    print("[1/3] Loading ashare_20y.db ...")
    raw = load_db()
    g300, d300, c300 = build_index_gates(raw, "000300.SH")
    g1000, _, _ = build_index_gates(raw, "000852.SH", fallback=g300)
    calendar = [d for d in d300 if d >= START_DATE]
    next_dt_map = {calendar[k]: calendar[k + 1] for k in range(len(calendar) - 1)}

    st_mask = raw["name"].fillna("").str.upper().str.contains("ST")
    stocks = raw[(~raw["symbol"].isin(INDEX_SYMS)) & (~st_mask)]

    print("[2/3] Extracting AAA_LowIgnite + UZI_Stage2 candidates (Strict Post-Close Top2) ...")
    cands_by_buy_dt = defaultdict(list)
    bars_map = {}
    for sym, g in stocks.groupby("symbol", sort=False):
        g = g.reset_index(drop=True)
        if len(g) < 225:
            continue
        dates = g["trade_date"].to_numpy()
        sig, score, o, h, l, c, pc, ma55, l10p = extract_champion_signals(g)
        idxs = np.where((dates >= START_DATE) & sig)[0]
        if len(idxs) > 0:
            added = False
            for i in idxs:
                buy_dt = next_dt_map.get(dates[i])
                if buy_dt is None:
                    continue
                cands_by_buy_dt[buy_dt].append((float(score[i]), dates[i], sym, float(c[i])))
                added = True
            if added:
                mask = dates >= START_DATE
                bars_map[sym] = {dates[k]: (o[k], h[k], l[k], c[k], pc[k], ma55[k], l10p[k]) for k in np.where(mask)[0]}

    print("[3/3] Running P0-Fixed & F8-A/B/C Defense Comparison ...")
    e1000_20 = lambda d: g1000.get(d, (False, False))[0]

    CONFIGS = [
        ("F6_Fixed_5x15% (No Throttle)",          5, 0.15, None, None, None, "A"),
        ("F8-A_5x16% (DD10%->StopNew)",           5, 0.16, 0.10, 0.05, 2,    "A"),
        ("F8-B_5x16% (DD10%->TrimTo2Strongest)",  5, 0.16, 0.10, 0.05, 2,    "B"),
        ("F8-C_5x16% (DD10%->PropTrimTo32%)",     5, 0.16, 0.10, 0.05, 2,    "C"),
    ]

    lines = [
        f"# V4.1 P0-Fixed Backtest & F8-A/B/C Defense ({START_DATE} ~ {calendar[-1]})",
        f"- Fixed: P0-1 Intraday Cash Timing | P0-2 Strict Post-Close Top2 | Elapsed: {time.time()-t0:.1f}s",
        "",
        "| Config | Trades | Hold | WinRate | PLR | TotalRet | CAGR | MaxDD | Sharpe | Worst | 2022-26 |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    tail_lines = [
        "",
        "## P0-4 Tail Risk & Stop-Loss Execution Breakdown",
        "| Config | Avg SL Loss | Loss >10% | Loss >15% | Gap SL / Total SL |",
        "| :--- | ---: | ---: | ---: | ---: |",
    ]

    for name, mslots, psp, ddt, ddr, dds, mode in CONFIGS:
        st, _eq, tl = simulate(calendar, cands_by_buy_dt, bars_map, e1000_20, mslots, psp, 0.08, ddt, ddr, dds, mode)
        tr, hd, _mn, wr, plr, tot, cagr, mdd, _cal, sh, wst, r5y = st
        lines.append(f"| {name} | {tr:,} | {hd:.1f}d | {wr:.1f}% | {plr:.2f} | {tot:+.1f}% | {cagr:+.2f}% | {mdd:.1f}% | {sh:.2f} | {wst:+.1f}% | {r5y:+.1f}% |")
        tail_lines.append(f"| {name} | {tl[0]:+.2f}% | {tl[1]:.1f}% | {tl[2]:.1f}% | {tl[3]} / {tl[4]} ({tl[3]/max(1,tl[4])*100:.1f}%) |")

    report = "\n".join(lines + tail_lines)
    os.makedirs("docs/research", exist_ok=True)
    out_md = os.path.join("docs", "research", "2026-12-23-v41-p0-fixed.md")
    with open(out_md, "w", encoding="utf-8") as f:
        f.write(report + "\n")
    print("\n" + report)
    print(f"\n[SAVED] {out_md}")

if __name__ == "__main__":
    main()
