#!/usr/bin/env python3
"""
V4.2 双轨前瞻引擎（冻结参数 · 与实盘账户严格隔离）

第一轨：F8-A 量化波段前瞻模拟账户 -> f8a_forward_state.json
  - 选股：Low60<=25% + UZI Stage2 + RSI14<75 + 0<Vol1Y<60 + MA55向上 + 量比>=1.5 + 涨幅3%~9.5% + 成交额>=2亿
  - 门禁：中证1000(000852.SH) > MA20（缺失时回退沪深300）
  - 执行：锁定昨日盘后 Top2，停牌或高开>=9.5%直接放弃不递补；开盘跌停按 open<=prev_close*0.905 判断（零未来数据）
  - 风控：单票16%参考、硬止损-8%（T+1，盘中止损释放资金次日可用）、趋势退出（MA55 / 前10日低点 / 满60交易日）
  - 防守：动态持仓名额限制（正常5只；昨收净值回撤>=10% 限2只；回撤收窄<=5% 恢复5只；已有持仓自然退出）

第二轨：D 强趋势观察池 -> d_strong_trend_pool.json
  - 选股：取消 60 日低位限制，改为 Close <= MA20 * 1.15，其余基础条件与 F8-A 一致
  - 定位：仅供网页复盘台与主观交易参考，独立记录历史候选与 5/10/20 日后验收益，不混入 F8-A 净值
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

INDEX_SYMS = {"000001.SH", "399006.SZ", "000688.SH", "000852.SH", "000300.SH"}
COST_ONE_WAY = 0.0015
MAX_DAILY_PICKS = 2
MAX_SLOTS = 5
DD_SLOTS = 2
PER_SLOT_PCT = 0.16
HARD_SL = 0.08
DD_TRIGGER = 0.10
DD_RECOVER = 0.05
MAX_HOLD_DAYS = 60
INITIAL_CAPITAL = 100000.0

F8A_STATE_FILE = "f8a_forward_state.json"
D_POOL_FILE = "d_strong_trend_pool.json"


def _sym_to_tx(sym: str) -> str:
    s = str(sym or "").strip().upper()
    if "." in s:
        code, mkt = s.split(".", 1)
        if mkt in ("SH", "SZ") and len(code) == 6:
            return f"{mkt.lower()}{code}"
    return s.lower()


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    if path.exists():
        try:
            bak = path.with_suffix(path.suffix + ".bak")
            bak.write_bytes(path.read_bytes())
        except Exception:
            pass
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _load_json_strict(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.exists():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None, f"JSON root is not dict: {path}"
        return data, None
    except Exception as exc:
        return None, f"JSON corrupted ({path}): {exc}"


def _compute_stock_indicators(g: pd.DataFrame) -> dict[str, np.ndarray]:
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
    rsi14_s = 100.0 - 100.0 / (1.0 + rs)
    rsi14_s = rsi14_s.where(~((loss == 0.0) & (gain > 0.0)), 100.0)
    rsi14 = rsi14_s.fillna(50.0).to_numpy()
    vol_1y = (s_c.pct_change().rolling(250, min_periods=60).std() * np.sqrt(250.0) * 100.0).to_numpy()

    uzi_risk = (rsi14 < 75.0) & (vol_1y > 0.0) & (vol_1y < 60.0)
    stage2 = (idx >= 220) & (c > ma50) & (ma50 > ma150) & (ma150 > ma200) & (ma200 >= ma200_p20)
    vr20 = np.where(vma20_prev > 0, v / vma20_prev, 0.0)
    pct = np.where(prev_c > 0, (c / prev_c - 1.0) * 100.0, np.nan)
    ma55_up = ma55 >= ma55_p3 * 0.998

    base = (
        (idx >= 220) & (c > ma55) & ma55_up
        & (vr20 >= 1.5) & (pct >= 3.0) & (pct <= 9.5) & (amt >= 2e8)
        & stage2 & uzi_risk
    )
    f8a_sig = base & (l60 > 0) & (c <= l60 * 1.25)
    d_sig = base & (ma20 > 0) & (c <= ma20 * 1.15)

    rng = np.maximum(h - l, 1e-9)
    score = ((c - l) / rng) * 3.0 + np.minimum(vr20, 4.0) * 0.6 + np.minimum((amt / 1e8) / 10.0, 2.5)

    return {
        "dates": g["trade_date"].to_numpy(),
        "o": o, "h": h, "l": l, "c": c, "prev_c": prev_c,
        "vr20": vr20, "pct": pct, "amt": amt,
        "ma20": ma20, "ma55": ma55, "l10_prev": l10_prev, "l60": l60,
        "score": score, "f8a_sig": f8a_sig, "d_sig": d_sig,
    }


def _build_index_gate_map(conn: sqlite3.Connection, min_date: str) -> tuple[dict[str, bool], list[str]]:
    df_idx = pd.read_sql_query(
        "SELECT symbol, trade_date, close FROM daily_bars "
        "WHERE symbol IN ('000852.SH', '000300.SH', '000001.SH') AND trade_date >= ? "
        "ORDER BY symbol, trade_date",
        conn,
        params=(min_date,),
    )
    if df_idx.empty:
        return {}, []

    def _gate_for(sym: str) -> tuple[dict[str, bool], list[str]]:
        sub = df_idx[df_idx["symbol"] == sym].sort_values("trade_date").reset_index(drop=True)
        if sub.empty:
            return {}, []
        c = sub["close"].to_numpy(dtype=np.float64)
        ma20 = pd.Series(c).rolling(20).mean().to_numpy()
        dts = sub["trade_date"].astype(str).tolist()
        gm = {dts[i]: (bool(c[i] > ma20[i]) if not np.isnan(ma20[i]) else False) for i in range(len(dts))}
        return gm, dts

    g300, d300 = _gate_for("000300.SH")
    g1000, d1000 = _gate_for("000852.SH")
    g001, d001 = _gate_for("000001.SH")
    cal = d300 or d1000 or d001
    merged = dict(g300)
    merged.update(g1000)
    if not merged:
        merged = g001
    return merged, cal


def _init_f8a_state(start_date: str) -> dict[str, Any]:
    return {
        "version": "V4.2",
        "strategy_name": "F8-A 动态持仓名额限制（正常5只 / 回撤>=10%限2只 / 收窄<=5%恢复）",
        "price_basis": "db_backward_adjusted",
        "frozen_params": {
            "low60_cap": 1.25,
            "market_gate": "000852.SH > MA20",
            "max_daily_picks": MAX_DAILY_PICKS,
            "max_slots": MAX_SLOTS,
            "dd_slots": DD_SLOTS,
            "per_slot_pct": PER_SLOT_PCT,
            "dd_trigger": DD_TRIGGER,
            "dd_recover": DD_RECOVER,
            "hard_sl": HARD_SL,
            "max_hold_days": MAX_HOLD_DAYS,
            "cost_one_way": COST_ONE_WAY,
            "profit_lock": None,
        },
        "start_date": start_date,
        "last_date": "",
        "initial_capital": INITIAL_CAPITAL,
        "cash": INITIAL_CAPITAL,
        "equity": INITIAL_CAPITAL,
        "nav": 1.0,
        "peak_nav": 1.0,
        "drawdown_pct": 0.0,
        "in_throttle": False,
        "active_slots": MAX_SLOTS,
        "csi1000_above_ma20": False,
        "positions": {},
        "pending_candidates": [],
        "nav_history": [],
        "closed_trades": [],
        "daily_log": [],
    }


def _scan_day_data(
    conn: sqlite3.Connection,
    target_dates: list[str],
    extra_syms: set[str],
) -> tuple[dict[str, dict[str, dict[str, Any]]], dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    """
    批量计算 target_dates 内每日的：
      - bars_by_dt[dt][sym]: OHLC + prev_c + ma55 + l10_prev + name
      - f8a_by_dt[dt]: F8-A 候选列表（按 score 降序）
      - d_by_dt[dt]: D 强趋势观察池候选列表（按 score 降序）
    """
    if not target_dates:
        return {}, {}, {}
    first_dt = datetime.strptime(target_dates[0], "%Y-%m-%d")
    lookback_start = (first_dt - timedelta(days=560)).strftime("%Y-%m-%d")
    last_dt = target_dates[-1]
    target_set = set(target_dates)

    df = pd.read_sql_query(
        "SELECT symbol, name, trade_date, open, high, low, close, volume, amount "
        "FROM daily_bars WHERE trade_date >= ? AND trade_date <= ? ORDER BY symbol, trade_date",
        conn,
        params=(lookback_start, last_dt),
    )
    if df.empty:
        return {}, {}, {}

    st_mask = df["name"].fillna("").str.upper().str.contains("ST")
    bars_by_dt: dict[str, dict[str, dict[str, Any]]] = {d: {} for d in target_dates}
    f8a_by_dt: dict[str, list[dict[str, Any]]] = {d: [] for d in target_dates}
    d_by_dt: dict[str, list[dict[str, Any]]] = {d: [] for d in target_dates}

    for sym, g in df.groupby("symbol", sort=False):
        if sym in INDEX_SYMS:
            continue
        is_st = bool(st_mask.loc[g.index[-1]])
        name = str(g["name"].iloc[-1] or sym)
        dts_arr = g["trade_date"].to_numpy()

        # 若既不是持仓/待观察标的，又是 ST 或长度不足 225，直接跳过
        if sym not in extra_syms and (is_st or len(g) < 225):
            continue

        ind = _compute_stock_indicators(g)
        for i, dt_val in enumerate(ind["dates"]):
            dt_str = str(dt_val)
            if dt_str not in target_set:
                continue
            bar_obj = {
                "name": name,
                "o": float(ind["o"][i]),
                "h": float(ind["h"][i]),
                "l": float(ind["l"][i]),
                "c": float(ind["c"][i]),
                "pc": float(ind["prev_c"][i]) if not np.isnan(ind["prev_c"][i]) else float("nan"),
                "ma55": float(ind["ma55"][i]) if not np.isnan(ind["ma55"][i]) else float("nan"),
                "l10p": float(ind["l10_prev"][i]) if not np.isnan(ind["l10_prev"][i]) else float("nan"),
            }
            if sym in extra_syms or bool(ind["f8a_sig"][i]) or bool(ind["d_sig"][i]):
                bars_by_dt[dt_str][sym] = bar_obj
            if is_st:
                continue
            is_f8a = bool(ind["f8a_sig"][i])
            is_d = bool(ind["d_sig"][i])
            if is_f8a or is_d:
                c_val = float(ind["c"][i])
                ma20_v = float(ind["ma20"][i])
                l60_v = float(ind["l60"][i])
                cand = {
                    "symbol": sym,
                    "tx_code": _sym_to_tx(sym),
                    "name": name,
                    "signal_date": dt_str,
                    "close": round(c_val, 4),
                    "pct": round(float(ind["pct"][i]), 2),
                    "vr20": round(float(ind["vr20"][i]), 2),
                    "amt_yi": round(float(ind["amt"][i]) / 1e8, 2),
                    "ma20_dist_pct": round((c_val / ma20_v - 1.0) * 100.0, 2) if ma20_v > 0 else 0.0,
                    "low60_dist_pct": round((c_val / l60_v - 1.0) * 100.0, 2) if l60_v > 0 else 0.0,
                    "score": round(float(ind["score"][i]), 4),
                    "also_in_f8a": is_f8a,
                }
                if is_f8a:
                    f8a_by_dt[dt_str].append(cand)
                if is_d:
                    d_by_dt[dt_str].append(cand)

    for d in target_dates:
        f8a_by_dt[d].sort(key=lambda x: x["score"], reverse=True)
        d_by_dt[d].sort(key=lambda x: x["score"], reverse=True)
    return bars_by_dt, f8a_by_dt, d_by_dt


def _evaluate_d_pool_history(conn: sqlite3.Connection, d_state: dict[str, Any], cal: list[str]) -> None:
    """独立回算 D 强趋势观察池历史候选的 5/10/20 交易日后验收益（不污染 F8-A）。"""
    history = d_state.get("history")
    if not isinstance(history, dict) or not history or not cal:
        d_state["stats"] = {"total_signals": 0, "eval_5d_cnt": 0, "avg_5d_pct": None, "win_5d_pct": None, "eval_20d_cnt": 0, "avg_20d_pct": None}
        return
    cal_idx = {d: i for i, d in enumerate(cal)}
    syms = {it["symbol"] for items in history.values() for it in items if isinstance(it, dict) and it.get("symbol")}
    if not syms:
        return
    min_dt = min(history.keys())
    placeholders = ",".join("?" for _ in syms)
    rows = conn.execute(
        f"SELECT symbol, trade_date, open, close FROM daily_bars WHERE trade_date >= ? AND symbol IN ({placeholders}) ORDER BY symbol, trade_date",
        (min_dt, *sorted(syms)),
    ).fetchall()
    px_map: dict[tuple[str, str], tuple[float, float]] = {(r[0], r[1]): (float(r[2]), float(r[3])) for r in rows}

    r5_list, r10_list, r20_list = [], [], []
    total_sig = 0
    for sig_dt, items in history.items():
        if sig_dt not in cal_idx:
            continue
        k0 = cal_idx[sig_dt]
        entry_dt = cal[k0 + 1] if k0 + 1 < len(cal) else None
        dt_5 = cal[k0 + 6] if k0 + 6 < len(cal) else None
        dt_10 = cal[k0 + 11] if k0 + 11 < len(cal) else None
        dt_20 = cal[k0 + 21] if k0 + 21 < len(cal) else None
        for it in items:
            total_sig += 1
            sym = it.get("symbol", "")
            if not entry_dt or (sym, entry_dt) not in px_map:
                continue
            ep = px_map[(sym, entry_dt)][0]
            if ep <= 0:
                continue
            if dt_5 and (sym, dt_5) in px_map:
                ret5 = round((px_map[(sym, dt_5)][1] / ep - 1.0) * 100.0, 2)
                it["ret_5d_pct"] = ret5
                r5_list.append(ret5)
            if dt_10 and (sym, dt_10) in px_map:
                ret10 = round((px_map[(sym, dt_10)][1] / ep - 1.0) * 100.0, 2)
                it["ret_10d_pct"] = ret10
                r10_list.append(ret10)
            if dt_20 and (sym, dt_20) in px_map:
                ret20 = round((px_map[(sym, dt_20)][1] / ep - 1.0) * 100.0, 2)
                it["ret_20d_pct"] = ret20
                r20_list.append(ret20)

    d_state["stats"] = {
        "total_signals": total_sig,
        "eval_5d_cnt": len(r5_list),
        "avg_5d_pct": round(float(np.mean(r5_list)), 2) if r5_list else None,
        "win_5d_pct": round(float(np.mean([x > 0 for x in r5_list]) * 100.0), 1) if r5_list else None,
        "eval_10d_cnt": len(r10_list),
        "avg_10d_pct": round(float(np.mean(r10_list)), 2) if r10_list else None,
        "eval_20d_cnt": len(r20_list),
        "avg_20d_pct": round(float(np.mean(r20_list)), 2) if r20_list else None,
    }


def step_dual_track_forward(
    db_path: str,
    repo_dir: str,
    *,
    as_of_date: str | None = None,
    quiet: bool = False,
) -> dict[str, Any]:
    """
    增量推进双轨前瞻状态至最新交易日（幂等，同一天重复运行不会重复成交）。
    返回 {"ok": bool, "latest_date": str, "f8a": dict, "d_pool": dict}。
    """
    if not db_path or not os.path.exists(db_path):
        return {"ok": False, "error": f"db not found: {db_path}"}

    repo = Path(repo_dir)
    f8a_path = repo / F8A_STATE_FILE
    d_path = repo / D_POOL_FILE

    conn = sqlite3.connect(db_path)
    try:
        max_row = conn.execute("SELECT MAX(trade_date) FROM daily_bars").fetchone()
        db_latest = str(max_row[0] or "") if max_row else ""
        if not db_latest:
            return {"ok": False, "error": "daily_bars is empty"}
        target_end = min(db_latest, as_of_date) if as_of_date else db_latest

        min_cal_dt = (datetime.strptime(target_end, "%Y-%m-%d") - timedelta(days=200)).strftime("%Y-%m-%d")
        gate_map, cal_all = _build_index_gate_map(conn, min_cal_dt)
        cal = [d for d in cal_all if d <= target_end]
        if not cal:
            cal = [target_end]
        latest_dt = cal[-1]

        f8a, f8a_err = _load_json_strict(f8a_path)
        if f8a_err:
            if not quiet:
                print(f"[F8-A 保护中止] {f8a_err}（已保留原文件，拒绝重置账户）", flush=True)
            return {"ok": False, "error": f8a_err}
        d_pool, d_err = _load_json_strict(d_path)
        if d_err:
            if not quiet:
                print(f"[D池保护中止] {d_err}（已保留原文件）", flush=True)
            return {"ok": False, "error": d_err}
        if d_pool is None:
            d_pool = {
                "version": "V4.2",
                "pool_name": "D 强趋势观察池（Close <= MA20×1.15 · 独立人工参考）",
                "latest_date": "",
                "csi1000_above_ma20": False,
                "latest_picks": [],
                "history": {},
                "stats": {},
            }

        if f8a is None:
            f8a = _init_f8a_state(latest_dt)
            todo_dates = [latest_dt]
            is_bootstrap = True
        else:
            last_done = str(f8a.get("last_date") or "")
            todo_dates = [d for d in cal if d > last_done]
            is_bootstrap = False

        if not todo_dates:
            _evaluate_d_pool_history(conn, d_pool, cal)
            _atomic_write_json(d_path, d_pool)
            return {"ok": True, "latest_date": latest_dt, "f8a": f8a, "d_pool": d_pool, "updated_days": 0}

        extra_syms = set(f8a.get("positions", {}).keys()) | {
            c.get("symbol", "") for c in (f8a.get("pending_candidates") or []) if isinstance(c, dict)
        }
        # 逐日推进时如果有多日积压，也拉取这些日期内所有候选标的的行情，确保前一日新买入次日能取到 bar
        bars_by_dt, f8a_by_dt, d_by_dt = _scan_day_data(conn, todo_dates, extra_syms)

        # 若 todo_dates 超过 1 天，补齐期间所有曾入围 F8-A Top2 标的在后续交易日的 bar
        if len(todo_dates) > 1:
            cand_syms = {c["symbol"] for d in todo_dates for c in f8a_by_dt.get(d, [])[:MAX_DAILY_PICKS]}
            missing_syms = cand_syms - extra_syms
            if missing_syms:
                extra_syms |= missing_syms
                bars_by_dt, f8a_by_dt, d_by_dt = _scan_day_data(conn, todo_dates, extra_syms)

        for dt in todo_dates:
            day_bars = bars_by_dt.get(dt, {})
            day_events: list[str] = []
            cash = float(f8a["cash"])
            positions: dict[str, dict[str, Any]] = f8a["positions"]
            prev_close_eq = float(f8a["equity"])

            # 首次建档日仅做收盘初始化 + 生成明日候选，不回溯历史成交
            if not is_bootstrap:
                # 1) 09:30 开盘退出（挂单信号退出 & 跳空跌破-8%止损；严格仅用开盘价判跌停，零未来数据）
                closed_open = []
                for sym, pos in list(positions.items()):
                    bar = day_bars.get(sym)
                    if not bar:
                        continue
                    o, pc = bar["o"], bar["pc"]
                    open_locked_dn = (not np.isnan(pc)) and (pc > 0) and (o <= pc * 0.905)
                    entry_px = float(pos["entry_px"])
                    sl_px = entry_px * (1.0 - HARD_SL)
                    exit_px, reason, exec_status = None, None, "normal"

                    if pos.get("pending_exit"):
                        if not open_locked_dn and o > 0:
                            exit_px = o
                            reason = pos.get("exit_trigger_reason") or "signal_exit"
                            exec_status = "gap_below_sl" if o <= sl_px else "normal"
                        else:
                            day_events.append(f"开盘跌停延迟卖出 {pos['name']}({sym})")
                    elif dt > str(pos["buy_date"]):
                        if o <= sl_px:
                            if not open_locked_dn and o > 0:
                                exit_px, reason, exec_status = o, "gap_sl", "gap_below_sl"
                            else:
                                pos["pending_exit"] = True
                                pos["exit_trigger_reason"] = "gap_sl_delayed"
                                day_events.append(f"跳空跌停挂单卖出 {pos['name']}({sym})")

                    if exit_px is not None:
                        sh = float(pos["shares"])
                        cash += sh * exit_px * (1.0 - COST_ONE_WAY)
                        net_ret = ((exit_px * (1.0 - COST_ONE_WAY)) / (entry_px * (1.0 + COST_ONE_WAY)) - 1.0) * 100.0
                        f8a["closed_trades"].append({
                            "symbol": sym,
                            "name": pos["name"],
                            "buy_date": pos["buy_date"],
                            "sell_date": dt,
                            "entry_px": round(entry_px, 4),
                            "exit_px": round(exit_px, 4),
                            "net_ret_pct": round(net_ret, 2),
                            "hold_days": int(pos.get("hold_days", 0)) + 1,
                            "exit_reason": reason,
                            "exec_status": exec_status,
                        })
                        day_events.append(f"开盘卖出 {pos['name']}({sym}) @{exit_px:.2f} ({reason}, {net_ret:+.2f}%)")
                        closed_open.append(sym)
                for sym in closed_open:
                    positions.pop(sym, None)

                # 2) 09:30 开盘买入（使用昨收净值确认的 active_slots；锁定昨日盘后 Top2 不递补）
                active_slots = int(f8a["active_slots"])
                pend_cands = list(f8a.get("pending_candidates") or [])
                if pend_cands and len(positions) < active_slots:
                    for cand in pend_cands[:MAX_DAILY_PICKS]:
                        sym = cand["symbol"]
                        if len(positions) >= active_slots or sym in positions:
                            continue
                        bar = day_bars.get(sym)
                        if not bar:
                            day_events.append(f"放弃买入 {cand['name']}({sym})：停牌/无行情不递补")
                            continue
                        o = bar["o"]
                        sig_c = float(cand["close"])
                        if o <= 0 or o >= sig_c * 1.095:
                            day_events.append(f"放弃买入 {cand['name']}({sym})：高开>={9.5}%不递补")
                            continue
                        alloc = min(cash, prev_close_eq * PER_SLOT_PCT)
                        if alloc <= 1.0:
                            continue
                        shares = (alloc * (1.0 - COST_ONE_WAY)) / o
                        cash -= alloc
                        positions[sym] = {
                            "name": cand["name"],
                            "tx_code": cand["tx_code"],
                            "shares": round(shares, 4),
                            "entry_px": round(o, 4),
                            "sl_px": round(o * (1.0 - HARD_SL), 4),
                            "buy_date": dt,
                            "hold_days": 0,
                            "last_close": round(o, 4),
                            "ma55": None,
                            "l10_prev": None,
                            "pending_exit": False,
                            "exit_trigger_reason": "",
                            "pnl_pct": 0.0,
                        }
                        day_events.append(f"开盘买入 {cand['name']}({sym}) @{o:.2f} (投入¥{alloc:,.0f})")

                # 3) 09:30-15:00 盘中止损（T+1，释放资金计入次日可用）
                intraday_cash = 0.0
                closed_intra = []
                for sym, pos in list(positions.items()):
                    if dt <= str(pos["buy_date"]):
                        continue
                    bar = day_bars.get(sym)
                    if not bar:
                        continue
                    o, h, l, c, pc = bar["o"], bar["h"], bar["l"], bar["c"], bar["pc"]
                    locked_dn_day = (h == l) and (not np.isnan(pc)) and (pc > 0) and (c <= pc * 0.905)
                    entry_px = float(pos["entry_px"])
                    sl_px = entry_px * (1.0 - HARD_SL)
                    if l <= sl_px:
                        if not locked_dn_day:
                            sh = float(pos["shares"])
                            is_gap_unseal = (o > 0 and o < sl_px)
                            fill_px = min(o, sl_px) if is_gap_unseal else sl_px
                            if h > 0:
                                fill_px = min(fill_px, h)
                            intraday_cash += sh * fill_px * (1.0 - COST_ONE_WAY)
                            net_ret = ((fill_px * (1.0 - COST_ONE_WAY)) / (entry_px * (1.0 + COST_ONE_WAY)) - 1.0) * 100.0
                            f8a["closed_trades"].append({
                                "symbol": sym,
                                "name": pos["name"],
                                "buy_date": pos["buy_date"],
                                "sell_date": dt,
                                "entry_px": round(entry_px, 4),
                                "exit_px": round(fill_px, 4),
                                "net_ret_pct": round(net_ret, 2),
                                "hold_days": int(pos.get("hold_days", 0)) + 1,
                                "exit_reason": "intraday_sl",
                                "exec_status": "gap_unseal_sl" if is_gap_unseal else "normal",
                            })
                            day_events.append(f"盘中止损 {pos['name']}({sym}) @{fill_px:.2f} ({net_ret:+.2f}%)")
                            closed_intra.append(sym)
                        else:
                            pos["pending_exit"] = True
                            pos["exit_trigger_reason"] = "intraday_sl_locked"
                for sym in closed_intra:
                    positions.pop(sym, None)
                cash += intraday_cash

            # 4) 15:00 收盘盯市 + 标记明日趋势退出 + 更新次日防守档位
            hold_val = 0.0
            for sym, pos in positions.items():
                bar = day_bars.get(sym)
                if bar:
                    c, ma55, l10p = bar["c"], bar["ma55"], bar["l10p"]
                    if c > 0:
                        pos["last_close"] = round(c, 4)
                    if not np.isnan(ma55):
                        pos["ma55"] = round(ma55, 4)
                    if not np.isnan(l10p):
                        pos["l10_prev"] = round(l10p, 4)
                    if dt > str(pos["buy_date"]):
                        pos["hold_days"] = int(pos.get("hold_days", 0)) + 1
                    pos["pnl_pct"] = round((float(pos["last_close"]) / float(pos["entry_px"]) - 1.0) * 100.0, 2)
                    reasons = []
                    if int(pos["hold_days"]) >= MAX_HOLD_DAYS:
                        reasons.append("max_hold_60d")
                    if not np.isnan(ma55) and c <= ma55:
                        reasons.append("below_ma55")
                    if not np.isnan(l10p) and c < l10p:
                        reasons.append("below_l10")
                    if reasons and not pos.get("pending_exit"):
                        pos["pending_exit"] = True
                        pos["exit_trigger_reason"] = "+".join(reasons)
                        day_events.append(f"收盘触发明日卖出 {pos['name']}({sym}) ({pos['exit_trigger_reason']})")
                hold_val += float(pos["shares"]) * float(pos["last_close"])

            equity = cash + hold_val
            nav = equity / float(f8a["initial_capital"])
            peak_nav = max(float(f8a["peak_nav"]), nav)
            dd = nav / peak_nav - 1.0
            in_throttle = bool(f8a["in_throttle"])
            if dd <= -DD_TRIGGER:
                in_throttle = True
            elif dd >= -DD_RECOVER:
                in_throttle = False
            next_slots = DD_SLOTS if in_throttle else MAX_SLOTS

            gate_ok = bool(gate_map.get(dt, False))
            f8a_cands = f8a_by_dt.get(dt, [])[:MAX_DAILY_PICKS] if gate_ok else []
            d_cands = d_by_dt.get(dt, [])[:15]

            f8a["cash"] = round(cash, 2)
            f8a["equity"] = round(equity, 2)
            f8a["nav"] = round(nav, 6)
            f8a["peak_nav"] = round(peak_nav, 6)
            f8a["drawdown_pct"] = round(dd * 100.0, 2)
            f8a["in_throttle"] = in_throttle
            f8a["active_slots"] = next_slots
            f8a["csi1000_above_ma20"] = gate_ok
            f8a["last_date"] = dt
            f8a["pending_candidates"] = f8a_cands
            f8a["nav_history"] = (f8a.get("nav_history") or [])[-249:] + [{
                "date": dt,
                "nav": round(nav, 6),
                "equity": round(equity, 2),
                "cash": round(cash, 2),
                "positions_cnt": len(positions),
                "drawdown_pct": round(dd * 100.0, 2),
                "in_throttle": in_throttle,
                "active_slots": next_slots,
            }]
            if day_events or is_bootstrap:
                f8a["daily_log"] = (f8a.get("daily_log") or [])[-29:] + [{
                    "date": dt,
                    "events": day_events if day_events else ["前瞻账户初始化完成（等待下一交易日信号执行）"],
                }]

            d_pool["latest_date"] = dt
            d_pool["csi1000_above_ma20"] = gate_ok
            d_pool["latest_picks"] = d_cands
            hist_d = d_pool.setdefault("history", {})
            hist_d[dt] = d_cands[:15]
            # 仅保留近 60 个交易日记录防止文件膨胀
            if len(hist_d) > 60:
                for old_k in sorted(hist_d.keys())[:-60]:
                    hist_d.pop(old_k, None)

            is_bootstrap = False

        _evaluate_d_pool_history(conn, d_pool, cal)
        _atomic_write_json(f8a_path, f8a)
        _atomic_write_json(d_path, d_pool)

        if not quiet:
            mode_str = f"防守限{f8a['active_slots']}只" if f8a["in_throttle"] else f"正常{f8a['active_slots']}只"
            gate_str = "中证1000>MA20(开)" if f8a["csi1000_above_ma20"] else "中证1000<=MA20(关)"
            print(
                f"[双轨前瞻 {latest_dt}] F8-A 净值={f8a['nav']:.4f} 回撤={f8a['drawdown_pct']:.2f}% ({mode_str}) "
                f"| 门禁:{gate_str} | 持仓:{len(f8a['positions'])} | 明日F8-A候选:{len(f8a['pending_candidates'])} | D强趋势池:{len(d_pool['latest_picks'])}",
                flush=True,
            )
        return {"ok": True, "latest_date": latest_dt, "f8a": f8a, "d_pool": d_pool, "updated_days": len(todo_dates)}
    finally:
        conn.close()


if __name__ == "__main__":
    base = os.path.dirname(os.path.abspath(__file__))
    db = os.path.join(base, "ashare_20y.db")
    step_dual_track_forward(db, base, quiet=False)
