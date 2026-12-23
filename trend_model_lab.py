#!/usr/bin/env python3
"""
四套锁定对照模型回测 + 每日收盘前瞻状态记录器 + 实盘多周期 MA55 引擎（Model A/B/C/D）

锁定规则（不做无限参数优化）：
  - 模型 A（日线 MA60 基准）：收盘 > MA60 次日开盘进，<= MA60 次日开盘出。
  - 模型 B（唐奇安 20/10）：收盘 > 过去20日最高次日开盘进，< 过去10日最低次日开盘出。
  - 模型 C（日线 MA55 + 60m MA55 双周期）：
      入场：日线收盘 > 日线MA55 且 60m收盘 > 60m MA55 且 60m MA55向上（下一根60m开盘买入）。
      退出：连续2根 60m 收盘 < 60m MA55，或日线收盘 <= 日线MA55（下一根开盘清仓）。
      防诱多：日线在 MA55 下方时，严禁因 60m 反弹买回。
  - 模型 D（日线 MA55 + 60m MA55 + 15m MA55 三级确认）：
      在模型 C 基础上，入场额外要求 15m 收盘 > 15m MA55 且 15m MA55 向上（短周期调整结束确认）；
      退出仍由 60m MA55 / 日线 MA55 主导，防止 15m 杂波洗出主升浪。

用法：
  python trend_model_lab.py              # 同时跑历史对照与前瞻记录
  python trend_model_lab.py --backtest   # 仅跑四套模型同口径历史对照
  python trend_model_lab.py --forward    # 仅计算最新四态判定并追加写入 model_forward_log.csv
"""
from __future__ import annotations

import csv
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

from config import DB_PATH
from aaa_core.paths import runtime_path
from aaa_core.symbols import to_tx_code, tx_to_symbol
from aaa_core.rebound import daily_structure, volume_profile

BJ_TZ = timezone(timedelta(hours=8))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FORWARD_CSV = str(runtime_path(BASE_DIR, "logs", "model_forward_log.csv"))
ONE_WAY_COST = 0.0015  # 单边 0.15%（双边 0.30%）

TARGETS = [
    ("300502.SZ", "新易盛", False),
    ("688521.SH", "芯原股份", False),
    ("159952.SZ", "创业板ETF", True),
    ("588170.SH", "科创半导ETF", True),
    ("588000.SH", "科创50ETF", True),
    ("510300.SH", "沪深300ETF", True),
    ("512100.SH", "中证1000ETF", True),
]


def get_targets(holdings: list[dict] | None = None) -> list[tuple[str, str, bool]]:
    """动态合并固定核心池与 config.HOLDINGS 中的最新持仓（自动纳入新开仓标的如田中精机）。"""
    out: list[tuple[str, str, bool]] = list(TARGETS)
    seen = {t[0] for t in out}
    if holdings is None:
        try:
            import config as _cfg
            _cfg_holds = getattr(_cfg, "HOLDINGS", []) or []
            _cfg_sh = getattr(_cfg, "POSITION_SHARES", {}) or {}
            _cfg_wt = getattr(_cfg, "POSITION_WEIGHTS", {}) or {}
        except Exception:
            _cfg_holds, _cfg_sh, _cfg_wt = [], {}, {}
        try:
            from aaa_core.position_history import load_effective_holdings
            holdings, _, _, _ = load_effective_holdings(_cfg_holds, _cfg_sh, _cfg_wt, warn=False)
        except Exception:
            holdings = _cfg_holds
    for h in holdings:
        tx = str(h.get("tx_code") or "").strip().lower()
        if not tx:
            continue
        sym = tx_to_symbol(tx)
        if sym in seen:
            continue
        seen.add(sym)
        out.append((sym, str(h.get("name") or sym), tx.startswith(("sh5", "sz1"))))
    return out


def load_daily(conn: sqlite3.Connection, sym: str, is_etf: bool, before_date: str | None = None) -> pd.DataFrame:
    table = "etf_daily_bars" if is_etf else "daily_bars"
    try:
        if before_date:
            df = pd.read_sql_query(
                f"SELECT trade_date, open, high, low, close, volume FROM {table} WHERE symbol=? AND trade_date < ? ORDER BY trade_date",
                conn,
                params=(sym, before_date),
            )
        else:
            df = pd.read_sql_query(
                f"SELECT trade_date, open, high, low, close, volume FROM {table} WHERE symbol=? ORDER BY trade_date",
                conn,
                params=(sym,),
            )
    except Exception:
        return pd.DataFrame()
    if df.empty:
        return df
    df["ma55"] = df["close"].rolling(55).mean()
    df["ma60"] = df["close"].rolling(60).mean()
    df["ma55_up"] = df["ma55"] >= df["ma55"].shift(3) * 0.998
    df["h20"] = df["high"].shift(1).rolling(20).max()
    df["l10"] = df["low"].shift(1).rolling(10).min()
    return df


def load_minutes(conn: sqlite3.Connection, sym: str, period: str, before_date: str | None = None) -> pd.DataFrame:
    try:
        if before_date:
            df = pd.read_sql_query(
                "SELECT bar_time, trade_date, open, high, low, close, volume FROM minute_bars WHERE symbol=? AND period=? AND trade_date < ? ORDER BY bar_time",
                conn,
                params=(sym, period, before_date),
            )
        else:
            df = pd.read_sql_query(
                "SELECT bar_time, trade_date, open, high, low, close, volume FROM minute_bars WHERE symbol=? AND period=? ORDER BY bar_time",
                conn,
                params=(sym, period),
            )
    except Exception:
        return pd.DataFrame()
    if df.empty:
        return df
    df["ma55"] = df["close"].rolling(55).mean()
    df["ma55_up"] = df["ma55"] >= df["ma55"].shift(2) * 0.999
    return df


def eval_daily_model(df: pd.DataFrame, mode: str, start_date: str) -> tuple[float, float, int, float]:
    sub = df[df["trade_date"] >= start_date].reset_index(drop=True)
    if len(sub) < 10:
        return 0.0, 0.0, 0, 0.0
    cash, shares, entry_p, trades, wins = 1.0, 0.0, 0.0, 0, 0
    eq = []
    for i in range(len(sub)):
        o, c = float(sub["open"].iloc[i]), float(sub["close"].iloc[i])
        if i > 0:
            pc = float(sub["close"].iloc[i - 1])
            pma60 = float(sub["ma60"].iloc[i - 1])
            ph20 = float(sub["h20"].iloc[i - 1])
            pl10 = float(sub["l10"].iloc[i - 1])
            want_in = False
            want_out = False
            if mode == "A_MA60" and not np.isnan(pma60):
                want_in = pc > pma60
                want_out = pc <= pma60
            elif mode == "B_DONCHIAN" and not np.isnan(ph20) and not np.isnan(pl10):
                want_in = pc > ph20
                want_out = pc < pl10
            if shares == 0 and want_in and o > 0:
                shares = (cash / (1.0 + ONE_WAY_COST)) / o
                cash = 0.0
                entry_p = o
                trades += 1
            elif shares > 0 and want_out and o > 0:
                cash = shares * o * (1.0 - ONE_WAY_COST)
                if o > entry_p * (1.0 + 2 * ONE_WAY_COST):
                    wins += 1
                shares = 0.0
        eq.append(cash + shares * c)
    arr = np.array(eq)
    ret = (arr[-1] - 1.0) * 100.0
    mdd = ((arr / np.maximum.accumulate(arr)) - 1.0).min() * 100.0
    win_rate = (wins / trades * 100.0) if trades else 0.0
    return ret, mdd, trades, win_rate


def eval_multi_tf_model(
    df_d: pd.DataFrame, df_60: pd.DataFrame, df_15: pd.DataFrame | None, use_15m: bool, start_date: str
) -> tuple[float, float, int, float]:
    """严格无未来函数：每根 60m K 线仅使用前一交易日已知日线 MA55 及已完成分钟 MA55，在下一根开盘成交。"""
    if df_d.empty or df_60.empty:
        return 0.0, 0.0, 0, 0.0
    d_prev = df_d[["trade_date", "close", "ma55"]].copy()
    d_prev["prev_d_above"] = (d_prev["close"] > d_prev["ma55"]).shift(1)
    d_map = dict(zip(d_prev["trade_date"], d_prev["prev_d_above"]))

    m15_ok_at_60: dict[str, bool] = {}
    if use_15m and df_15 is not None and not df_15.empty:
        for bt, cl, ma, up in zip(df_15["bar_time"], df_15["close"], df_15["ma55"], df_15["ma55_up"]):
            if not np.isnan(ma):
                m15_ok_at_60[str(bt)] = bool((cl > ma) and up)

    sub = df_60[df_60["trade_date"] >= start_date].reset_index(drop=True)
    if len(sub) < 60:
        return 0.0, 0.0, 0, 0.0

    cash, shares, entry_p, trades, wins = 1.0, 0.0, 0.0, 0, 0
    below_cnt = 0
    eq = []

    for i in range(len(sub)):
        o, c = float(sub["open"].iloc[i]), float(sub["close"].iloc[i])
        if i > 0:
            p_bt = str(sub["bar_time"].iloc[i - 1])
            p_dt = str(sub["trade_date"].iloc[i - 1])
            pc = float(sub["close"].iloc[i - 1])
            pma = float(sub["ma55"].iloc[i - 1])
            pup = bool(sub["ma55_up"].iloc[i - 1])
            d_ok = bool(d_map.get(p_dt, False))

            if not np.isnan(pma):
                if pc < pma:
                    below_cnt += 1
                else:
                    below_cnt = 0

                if shares == 0:
                    cond_60 = d_ok and (pc > pma) and pup
                    cond_15 = m15_ok_at_60.get(p_bt, False) if use_15m else True
                    if cond_60 and cond_15 and o > 0:
                        shares = (cash / (1.0 + ONE_WAY_COST)) / o
                        cash = 0.0
                        entry_p = o
                        trades += 1
                        below_cnt = 0
                else:
                    if (below_cnt >= 2 or (not d_ok)) and o > 0:
                        cash = shares * o * (1.0 - ONE_WAY_COST)
                        if o > entry_p * (1.0 + 2 * ONE_WAY_COST):
                            wins += 1
                        shares = 0.0
        eq.append(cash + shares * c)

    arr = np.array(eq)
    ret = (arr[-1] - 1.0) * 100.0
    mdd = ((arr / np.maximum.accumulate(arr)) - 1.0).min() * 100.0
    win_rate = (wins / trades * 100.0) if trades else 0.0
    return ret, mdd, trades, win_rate


def _donchian_current_state(df: pd.DataFrame) -> str:
    in_pos = False
    for cl, h20, l10 in zip(df["close"], df["h20"], df["l10"]):
        if np.isnan(h20) or np.isnan(l10):
            continue
        if (not in_pos) and cl > h20:
            in_pos = True
        elif in_pos and cl < l10:
            in_pos = False
    return "HOLD" if in_pos else "CASH"


def _trailing_below_count(df: pd.DataFrame) -> int:
    cnt = 0
    for cl, ma in zip(reversed(df["close"].tolist()), reversed(df["ma55"].tolist())):
        if np.isnan(ma):
            break
        if float(cl) < float(ma):
            cnt += 1
        else:
            break
    return cnt


def classify_four_states(d_ok: bool, m60_ok: bool, m15_ok: bool) -> str:
    if d_ok and m60_ok and m15_ok:
        return "趋势持有/共振"
    if d_ok and m60_ok and (not m15_ok):
        return "趋势持有(短调)"
    if d_ok and (not m60_ok):
        return "趋势减弱(防守)"
    if (not d_ok) and m60_ok and m15_ok:
        return "趋势启动候选"
    return "趋势结束(空仓)"


def get_core_trend_snapshot(conn: sqlite3.Connection, include_tails: bool = False, before_date: str | None = None) -> list[dict]:
    """供盘后选股与盘中监控统一调用的核心标的 MA55 多周期快照（before_date 严格排除当日及之后数据，杜绝未来函数）。"""
    out: list[dict] = []
    for sym, name, is_etf in get_targets():
        df_d = load_daily(conn, sym, is_etf, before_date=before_date)
        df_60 = load_minutes(conn, sym, "60m", before_date=before_date)
        df_15 = load_minutes(conn, sym, "15m", before_date=before_date)
        if df_d.empty:
            continue
        ld = df_d.iloc[-1]
        dt = str(ld["trade_date"])
        cl = float(ld["close"])
        ma55_d = float(ld["ma55"]) if not np.isnan(ld["ma55"]) else 0.0
        ma60_d = float(ld["ma60"]) if not np.isnan(ld["ma60"]) else 0.0
        d_ok = (cl > ma55_d) if ma55_d > 0 else False
        a_sig = "HOLD" if (ma60_d > 0 and cl > ma60_d) else "CASH"
        b_sig = _donchian_current_state(df_d)

        m60_ok, m60_ma55, below60_cnt = False, 0.0, 0
        if not df_60.empty and not np.isnan(df_60["ma55"].iloc[-1]):
            l60 = df_60.iloc[-1]
            m60_ma55 = float(l60["ma55"])
            m60_ok = bool((float(l60["close"]) > m60_ma55) and bool(l60["ma55_up"]))
            below60_cnt = _trailing_below_count(df_60)

        m15_ok, m15_ma55 = False, 0.0
        if not df_15.empty and not np.isnan(df_15["ma55"].iloc[-1]):
            l15 = df_15.iloc[-1]
            m15_ma55 = float(l15["ma55"])
            m15_ok = bool((float(l15["close"]) > m15_ma55) and bool(l15["ma55_up"]))

        c_sig = "HOLD" if (d_ok and m60_ok) else "CASH"
        d_sig = "HOLD" if (d_ok and m60_ok and m15_ok) else "CASH"
        state = classify_four_states(d_ok, m60_ok, m15_ok)

        rec = {
            "trade_date": dt,
            "symbol": sym,
            "tx_code": to_tx_code(sym),
            "name": name,
            "is_etf": is_etf,
            "close": round(cl, 4),
            "d_ma55_hfq": round(ma55_d, 4),
            "m60_ma55_hfq": round(m60_ma55, 4),
            "m15_ma55_hfq": round(m15_ma55, 4),
            "below60_cnt": below60_cnt,
            "state": state,
            "model_A_ma60": a_sig,
            "model_B_donchian": b_sig,
            "model_C_d55_60m55": c_sig,
            "model_D_3tf": d_sig,
            "d_above_ma55": d_ok,
            "m60_above_ma55": m60_ok,
            "m15_above_ma55": m15_ok,
            "allow_pos_t": state in ("趋势持有/共振", "趋势持有(短调)"),
        }
        rec['structure'] = daily_structure(df_d)
        if include_tails:
            rec['volume_profile'] = volume_profile(df_d, df_15)
            rec["m60_tail_closes"] = [float(x) for x in df_60["close"].tail(60).tolist()] if not df_60.empty else []
            rec["m15_tail_closes"] = [float(x) for x in df_15["close"].tail(60).tolist()] if not df_15.empty else []
        out.append(rec)
    return out


def run_backtest(conn: sqlite3.Connection) -> None:
    print("=== 四套锁定对照模型历史验证（单边 0.15% / 双边 0.30% 成本）===\n", flush=True)
    for sym, name, is_etf in get_targets():
        df_d = load_daily(conn, sym, is_etf)
        df_60 = load_minutes(conn, sym, "60m")
        df_15 = load_minutes(conn, sym, "15m")
        if df_d.empty or df_60.empty:
            print(f"[{sym} {name}] 数据不足，请先运行 python sync_etf_and_minutes.py", flush=True)
            continue

        valid_60 = df_60.dropna(subset=["ma55"])
        start_60 = str(valid_60["trade_date"].iloc[0]) if not valid_60.empty else "2026-01-01"
        end_60 = str(df_60["trade_date"].iloc[-1])

        r_a = eval_daily_model(df_d, "A_MA60", start_60)
        r_b = eval_daily_model(df_d, "B_DONCHIAN", start_60)
        r_c = eval_multi_tf_model(df_d, df_60, None, False, start_60)

        print(f"【{sym} {name}】共同 60m 对比区间: {start_60} ~ {end_60}")
        print(f"  模型 A (日线 MA60)            : 收益 {r_a[0]:+6.2f}% | MDD {r_a[1]:+6.2f}% | {r_a[2]:2d}次")
        print(f"  模型 B (唐奇安 20/10)         : 收益 {r_b[0]:+6.2f}% | MDD {r_b[1]:+6.2f}% | {r_b[2]:2d}次")
        print(f"  模型 C (日线MA55 + 60m MA55)  : 收益 {r_c[0]:+6.2f}% | MDD {r_c[1]:+6.2f}% | {r_c[2]:2d}次")

        if not df_15.empty:
            valid_15 = df_15.dropna(subset=["ma55"])
            if not valid_15.empty:
                start_15 = str(valid_15["trade_date"].iloc[0])
                r_c15 = eval_multi_tf_model(df_d, df_60, None, False, start_15)
                r_d15 = eval_multi_tf_model(df_d, df_60, df_15, True, start_15)
                print(
                    f"  [15m 同窗口 {start_15}~{end_60}] C(双周期): {r_c15[0]:+6.2f}%/{r_c15[1]:+6.2f}%({r_c15[2]}次) | "
                    f"D(三级确认): {r_d15[0]:+6.2f}%/{r_d15[1]:+6.2f}%({r_d15[2]}次)"
                )
        print("", flush=True)


def run_forward_log(conn: sqlite3.Connection, quiet: bool = False) -> list[dict]:
    snaps = get_core_trend_snapshot(conn, include_tails=False)
    rows_out = []
    if not quiet:
        print("=== 四套锁定对照模型 · 最新收盘四态前瞻记录 ===\n", flush=True)
    for s in snaps:
        rec = {
            "trade_date": s["trade_date"],
            "symbol": s["symbol"],
            "name": s["name"],
            "close": f"{s['close']:.3f}",
            "state": s["state"],
            "model_A_ma60": s["model_A_ma60"],
            "model_B_donchian": s["model_B_donchian"],
            "model_C_d55_60m55": s["model_C_d55_60m55"],
            "model_D_3tf": s["model_D_3tf"],
            "d_above_ma55": "1" if s["d_above_ma55"] else "0",
            "m60_above_ma55": "1" if s["m60_above_ma55"] else "0",
            "m15_above_ma55": "1" if s["m15_above_ma55"] else "0",
            "logged_at": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        }
        rows_out.append(rec)
        if not quiet:
            print(
                f"  {s['symbol']} {s['name']:6s} ({s['trade_date']}) | 状态: {s['state']:10s} | "
                f"A(MA60)={s['model_A_ma60']:4s} B(唐奇安)={s['model_B_donchian']:4s} "
                f"C(双周期)={s['model_C_d55_60m55']:4s} D(三级)={s['model_D_3tf']:4s}",
                flush=True,
            )

    fields = [
        "trade_date", "symbol", "name", "close", "state",
        "model_A_ma60", "model_B_donchian", "model_C_d55_60m55", "model_D_3tf",
        "d_above_ma55", "m60_above_ma55", "m15_above_ma55", "logged_at",
    ]
    existing_rows = []
    if os.path.exists(FORWARD_CSV):
        with open(FORWARD_CSV, "r", encoding="utf-8-sig", newline="") as f:
            existing_rows = list(csv.DictReader(f))
    existing_keys = {(r["trade_date"], r["symbol"]) for r in existing_rows}
    added = 0
    for r in rows_out:
        if (r["trade_date"], r["symbol"]) not in existing_keys:
            existing_rows.append(r)
            added += 1
    os.makedirs(os.path.dirname(os.path.abspath(FORWARD_CSV)), exist_ok=True)
    with open(FORWARD_CSV, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in existing_rows:
            w.writerow({k: r.get(k, "") for k in fields})
    if not quiet:
        print(f"\n[已记录] 新增 {added} 条前瞻记录 -> {FORWARD_CSV}", flush=True)
    return snaps


def main() -> None:
    if not os.path.exists(DB_PATH):
        raise FileNotFoundError(f"未找到数据库: {DB_PATH}")
    conn = sqlite3.connect(DB_PATH)
    try:
        if "--backtest" in sys.argv:
            run_backtest(conn)
        elif "--forward" in sys.argv:
            run_forward_log(conn)
        else:
            run_backtest(conn)
            run_forward_log(conn)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
