from __future__ import annotations
import os
import time
from collections import defaultdict
import numpy as np
import pandas as pd

if __package__:
    from .backtest_common import load_daily_bars
else:
    from backtest_common import load_daily_bars

DB_PATH = "ashare_20y.db"
START_DATE = "2011-01-01"
COST_ONE_WAY = 0.0015  # 0.30% RT
MAX_DAILY_PICKS = 2
MAX_SLOTS = 10
INDEX_SYMS = {"000001.SH", "399006.SZ", "000688.SH", "000852.SH", "000300.SH"}

def load_db():
    return load_daily_bars(DB_PATH)


def calc_stock(g: pd.DataFrame):
    o = g["open"].to_numpy(dtype=np.float64)
    h = g["high"].to_numpy(dtype=np.float64)
    l = g["low"].to_numpy(dtype=np.float64)
    c = g["close"].to_numpy(dtype=np.float64)
    v = g["volume"].to_numpy(dtype=np.float64)
    amt = g["amount"].to_numpy(dtype=np.float64)
    n = len(c)
    idx = np.arange(n)

    s_c = pd.Series(c)
    s_h = pd.Series(h)
    s_l = pd.Series(l)
    s_v = pd.Series(v)

    ma5 = s_c.rolling(5).mean().to_numpy()
    ma20 = s_c.rolling(20).mean().to_numpy()
    ma50 = s_c.rolling(50).mean().to_numpy()
    ma55 = s_c.rolling(55).mean().to_numpy()
    ma150 = s_c.rolling(150).mean().to_numpy()
    ma200 = s_c.rolling(200).mean().to_numpy()
    ma200_p20 = s_c.rolling(200).mean().shift(20).to_numpy()
    ma55_p3 = s_c.rolling(55).mean().shift(3).to_numpy()

    vma20 = s_v.rolling(20).mean().to_numpy()
    vma20_prev = s_v.shift(1).rolling(20).mean().to_numpy()
    prev_c = np.concatenate([[np.nan], c[:-1]])
    prev_ma5 = np.concatenate([[np.nan], ma5[:-1]])
    prev_ma20 = np.concatenate([[np.nan], ma20[:-1]])

    h40 = s_h.rolling(40).max().to_numpy()
    l40 = s_l.rolling(40).min().to_numpy()
    h10 = s_h.rolling(10).max().to_numpy()
    l10 = s_l.rolling(10).min().to_numpy()
    l10_prev = s_l.shift(1).rolling(10).min().to_numpy()
    l60 = s_l.rolling(60).min().to_numpy()

    # UZI-Skill Group D exact K-line indicators: RSI14, Volatility_1Y, Stage 2
    delta = s_c.diff()
    gain = delta.clip(lower=0.0).ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    loss = (-delta).clip(lower=0.0).ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    rs = gain / loss.replace(0.0, np.nan)
    rsi14 = (100.0 - 100.0 / (1.0 + rs)).fillna(50.0).to_numpy()
    vol_1y = (s_c.pct_change().rolling(250, min_periods=60).std() * np.sqrt(250.0) * 100.0).to_numpy()

    uzi_risk = (rsi14 < 75.0) & (vol_1y > 0.0) & (vol_1y < 60.0)
    stage2 = (idx >= 220) & (c > ma50) & (ma50 > ma150) & (ma150 > ma200) & (ma200 >= ma200_p20)
    uzi_s2 = stage2 & uzi_risk

    # Ranking scores
    vr20 = np.where(vma20_prev > 0, v / vma20_prev, 0.0)
    rng = np.maximum(h - l, 1e-9)
    close_pos = (c - l) / rng
    amt_yi = amt / 1e8
    aaa_score = close_pos * 3.0 + np.minimum(vr20, 4.0) * 0.6 + np.minimum(amt_yi / 10.0, 2.5)
    # Low-position rank: higher score when closer to 60d low
    low_rank = np.where(l60 > 0, -(c / l60), -999.0)

    pct = np.where(prev_c > 0, (c / prev_c - 1.0) * 100.0, np.nan)
    ma55_up = ma55 >= ma55_p3 * 0.998

    # 3 Winning Core Signals
    sig_low = (idx >= 60) & (c > ma55) & ma55_up & (l60 > 0) & (c <= l60 * 1.25) & (vr20 >= 1.5) & (pct >= 3.0) & (pct <= 9.5) & (amt >= 2e8)
    sig_htf = (idx >= 39) & (l40 > 0) & (l10 > 0) & (h40 / l40 > 1.6) & (h10 / l10 < 1.15) & (l10 >= h40 * 0.8) & (v < vma20_prev * 0.6)
    sig_mav = (idx >= 19) & (prev_ma5 < prev_ma20) & (ma5 > ma20) & (v > vma20 * 1.5) & (amt >= 1e8)

    return {
        "o": o, "c": c, "ma55": ma55, "l10p": l10_prev,
        "aaa_score": aaa_score, "low_rank": low_rank,
        "sig_low": sig_low, "sig_htf": sig_htf, "sig_mav": sig_mav,
        "uzi_risk": uzi_risk, "uzi_s2": uzi_s2,
    }

def sim_exit_idx(o, c, ma55, l10p, buy_i):
    n = len(c)
    max_i = min(n - 1, buy_i + 60)
    for j in range(buy_i, max_i):
        if (not np.isnan(ma55[j]) and c[j] <= ma55[j]) or (not np.isnan(l10p[j]) and c[j] < l10p[j]):
            exit_i = min(j + 1, n - 1)
            return exit_i, o[exit_i]
    return max_i, c[max_i]

def run_portfolio(calendar: list[str], events_by_buy_date: dict[str, list[tuple]], price_map: dict[str, dict[str, float]]):
    # events_by_buy_date[buy_dt] = list of (rank_score, sym, entry_px, exit_dt, exit_px, hold_days)
    cash = 1.0
    positions = {}  # sym -> [shares, entry_px, exit_dt, exit_px, last_close, hold_days]
    eq_curve = np.empty(len(calendar), dtype=np.float64)
    trade_rets = []
    trade_holds = []

    for t, dt in enumerate(calendar):
        # 1) Exits at open
        to_close = [s for s, p in positions.items() if p[2] <= dt]
        for s in to_close:
            shares, entry_px, _edt, exit_px, _lc, hdays = positions.pop(s)
            proceeds = shares * exit_px * (1.0 - COST_ONE_WAY)
            cash += proceeds
            net_ret = (exit_px * (1.0 - COST_ONE_WAY)) / (entry_px * (1.0 + COST_ONE_WAY)) - 1.0
            trade_rets.append(net_ret)
            trade_holds.append(hdays)

        # 2) Entries at open (from yesterday's Top-2 signals)
        cands = events_by_buy_date.get(dt)
        if cands and len(positions) < MAX_SLOTS:
            cands_sorted = sorted(cands, key=lambda x: x[0], reverse=True)[:MAX_DAILY_PICKS]
            cur_eq = cash + sum(p[0] * p[4] for p in positions.values())
            for _rk, sym, entry_px, exit_dt, exit_px, hdays in cands_sorted:
                if len(positions) >= MAX_SLOTS or sym in positions:
                    continue
                alloc = min(cash, cur_eq / MAX_SLOTS)
                if alloc <= 1e-6:
                    continue
                shares = (alloc * (1.0 - COST_ONE_WAY)) / entry_px
                cash -= alloc
                positions[sym] = [shares, entry_px, exit_dt, exit_px, entry_px, hdays]

        # 3) Mark-to-market at close
        holdings_val = 0.0
        for s, p in positions.items():
            px = price_map[s].get(dt)
            if px is not None and px > 0:
                p[4] = px
            holdings_val += p[0] * p[4]
        eq_curve[t] = cash + holdings_val

    # Metrics
    years = len(calendar) / 242.0
    total_ret = (eq_curve[-1] / eq_curve[0] - 1.0) * 100.0
    cagr = ((eq_curve[-1] / eq_curve[0]) ** (1.0 / years) - 1.0) * 100.0
    peaks = np.maximum.accumulate(eq_curve)
    dds = eq_curve / peaks - 1.0
    max_dd = float(np.min(dds)) * 100.0
    calmar = cagr / abs(max_dd) if max_dd < -1e-6 else 0.0
    drets = np.diff(eq_curve) / eq_curve[:-1]
    sharpe = (np.mean(drets) / np.std(drets) * np.sqrt(242.0)) if np.std(drets) > 1e-12 else 0.0

    rets = np.array(trade_rets, dtype=np.float64)
    if len(rets) == 0:
        return (0, 0.0, 0.0, 0.0, 0.0, total_ret, cagr, max_dd, calmar, sharpe, 0.0)
    wins = rets[rets > 0]
    losses = rets[rets <= 0]
    plr = (float(np.mean(wins)) / abs(float(np.mean(losses)))) if (len(wins) > 0 and len(losses) > 0) else 0.0
    return (
        len(rets), float(np.mean(trade_holds)), float(np.mean(rets) * 100.0),
        float(np.mean(rets > 0) * 100.0), plr,
        total_ret, cagr, max_dd, calmar, sharpe, float(np.min(rets) * 100.0),
    )

def main():
    t0 = time.time()
    print("[1/3] Loading ashare_20y.db ...")
    raw = load_db()
    csi = raw[raw["symbol"] == "000300.SH"].sort_values("trade_date").reset_index(drop=True)
    csi_dates = csi["trade_date"].to_numpy()
    csi_close = csi["close"].to_numpy(dtype=np.float64)
    csi_ma20 = pd.Series(csi_close).rolling(20).mean().to_numpy()
    csi_gate = {d: bool(csi_close[i] > csi_ma20[i]) for i, d in enumerate(csi_dates) if not np.isnan(csi_ma20[i])}
    calendar = [d for d in csi_dates if d >= START_DATE]

    # CSI300 benchmark metrics
    csi_sub = csi[csi["trade_date"] >= START_DATE]["close"].to_numpy(dtype=np.float64)
    csi_years = len(csi_sub) / 242.0
    csi_tot = (csi_sub[-1] / csi_sub[0] - 1.0) * 100.0
    csi_cagr = ((csi_sub[-1] / csi_sub[0]) ** (1.0 / csi_years) - 1.0) * 100.0
    csi_dd = float(np.min(csi_sub / np.maximum.accumulate(csi_sub) - 1.0)) * 100.0
    csi_calmar = csi_cagr / abs(csi_dd)
    csi_dr = np.diff(csi_sub) / csi_sub[:-1]
    csi_sh = float(np.mean(csi_dr) / np.std(csi_dr) * np.sqrt(242.0))

    st_mask = raw["name"].fillna("").str.upper().str.contains("ST")
    stocks = raw[(~raw["symbol"].isin(INDEX_SYMS)) & (~st_mask)]

    CONFIGS = [
        "1_AAA_LowIgnite_Base",
        "2_AAA_LowIgnite+UZI_Risk",
        "3_AAA_LowIgnite+UZI_Stage2",
        "4_SeqX_HTF_Base",
        "5_SeqX_HTF+UZI_Risk",
        "6_SeqX_HTF+UZI_Stage2",
        "7_SeqX_MaVol_HighRank",
        "8_SeqX_MaVol_LowRank",
        "9_SeqX_MaVol_LowRank+UZI_Risk",
        "10_Combo_Low+HTF",
        "11_Combo_Low+HTF+UZI_Risk",
        "12_Combo_3Core+UZI_Risk",
    ]
    events = {cfg: defaultdict(list) for cfg in CONFIGS}
    price_map = {}

    print("[2/3] Scanning 5,000+ stocks over 15 years ...")
    cnt = 0
    for sym, g in stocks.groupby("symbol", sort=False):
        g = g.reset_index(drop=True)
        if len(g) < 65:
            continue
        dates = g["trade_date"].to_numpy()
        d = calc_stock(g)
        o, c, ma55, l10p = d["o"], d["c"], d["ma55"], d["l10p"]
        n = len(c)

        # Build close map only for >= START_DATE
        mask_dt = dates >= START_DATE
        if np.any(mask_dt):
            price_map[sym] = dict(zip(dates[mask_dt], c[mask_dt]))

        def push(cfg_name, mask, score_arr, bonus=0.0):
            for i in np.where(mask)[0]:
                if dates[i] < START_DATE or i + 2 >= n:
                    continue
                if not csi_gate.get(dates[i], False):
                    continue
                buy_i = i + 1
                if o[buy_i] <= 0 or o[buy_i] >= c[i] * 1.095:
                    continue
                exit_i, exit_px = sim_exit_idx(o, c, ma55, l10p, buy_i)
                events[cfg_name][dates[buy_i]].append(
                    (float(score_arr[i]) + bonus, sym, float(o[buy_i]), dates[exit_i], float(exit_px), int(exit_i - buy_i))
                )

        low, htf, mav = d["sig_low"], d["sig_htf"], d["sig_mav"]
        ur, us2 = d["uzi_risk"], d["uzi_s2"]
        sc_aaa, sc_low = d["aaa_score"], d["low_rank"]

        push("1_AAA_LowIgnite_Base", low, sc_aaa)
        push("2_AAA_LowIgnite+UZI_Risk", low & ur, sc_aaa)
        push("3_AAA_LowIgnite+UZI_Stage2", low & us2, sc_aaa)

        push("4_SeqX_HTF_Base", htf, sc_aaa)
        push("5_SeqX_HTF+UZI_Risk", htf & ur, sc_aaa)
        push("6_SeqX_HTF+UZI_Stage2", htf & us2, sc_aaa)

        push("7_SeqX_MaVol_HighRank", mav, sc_aaa)
        push("8_SeqX_MaVol_LowRank", mav, sc_low)
        push("9_SeqX_MaVol_LowRank+UZI_Risk", mav & ur, sc_low)

        # Combo portfolios (priority bonus: LowIgnite +10, HTF +5, MaVol_Low +0)
        push("10_Combo_Low+HTF", low, sc_aaa, bonus=10.0)
        push("10_Combo_Low+HTF", htf, sc_aaa, bonus=5.0)

        push("11_Combo_Low+HTF+UZI_Risk", low & ur, sc_aaa, bonus=10.0)
        push("11_Combo_Low+HTF+UZI_Risk", htf & ur, sc_aaa, bonus=5.0)

        push("12_Combo_3Core+UZI_Risk", low & ur, sc_aaa, bonus=10.0)
        push("12_Combo_3Core+UZI_Risk", htf & ur, sc_aaa, bonus=5.0)
        push("12_Combo_3Core+UZI_Risk", mav & ur, sc_low, bonus=0.0)

        cnt += 1
        if cnt % 1000 == 0:
            print(f"  processed {cnt} stocks ({time.time()-t0:.1f}s)")

    print("[3/3] Simulating 10-slot daily mark-to-market equity curves ...")
    lines = [
        f"# 15Y Portfolio Ablation: AAA_LowIgnite + SeqX_HTF + SeqX_MaVol + UZI_D ({START_DATE} ~ {calendar[-1]})",
        f"- DB: `{DB_PATH}` | Stocks: {cnt} | Slots: {MAX_SLOTS} equal-weight | MaxDailyPicks: {MAX_DAILY_PICKS} | Gate: CSI300>MA20 | Exit: MA55 or 10d-Low (max 60d) | Cost: 0.30% RT | Elapsed: {time.time()-t0:.1f}s",
        "",
        "| Strategy / Combo | Trades | Hold | NetMean | WinRate | PLR | TotalRet | CAGR | MaxDD | Calmar | Sharpe | Worst |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for cfg in CONFIGS:
        tr, hd, mn, wr, plr, tot, cagr, mdd, cal, sh, wst = run_portfolio(calendar, events[cfg], price_map)
        lines.append(
            f"| {cfg} | {tr:,} | {hd:.1f}d | {mn:+.2f}% | {wr:.1f}% | {plr:.2f} | {tot:+.1f}% | {cagr:+.2f}% | {mdd:.1f}% | {cal:.2f} | {sh:.2f} | {wst:+.1f}% |"
        )
    lines.append(
        f"| Benchmark: CSI300 Buy&Hold | - | - | - | - | - | {csi_tot:+.1f}% | {csi_cagr:+.2f}% | {csi_dd:.1f}% | {csi_calmar:.2f} | {csi_sh:.2f} | - |"
    )

    report = "\n".join(lines)
    os.makedirs("docs/research", exist_ok=True)
    out_md = os.path.join("docs", "research", "2026-12-23-combo-ablation-15y.md")
    with open(out_md, "w", encoding="utf-8") as f:
        f.write(report + "\n")
    print("\n" + report)
    print(f"\n[SAVED] {out_md}")

if __name__ == "__main__":
    main()
