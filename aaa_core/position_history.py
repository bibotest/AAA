"""每日盘后账户与持仓快照管理（严格 T+1 可卖底仓校验 + 昨日/今日调仓对比）。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from aaa_core.paths import ROOT

BASE_DIR = ROOT
DEFAULT_HISTORY_PATH = BASE_DIR / "position_history.json"
BJ_TZ = timezone(timedelta(hours=8))


def _load_history_with_status(path: Path | str | None = None) -> tuple[dict[str, dict[str, Any]], bool]:
    """返回 (history_dict, is_corrupted)。文件不存在不算损坏；JSON 解析失败或非 dict 视为损坏。"""
    p = Path(path) if path else DEFAULT_HISTORY_PATH
    if not p.exists():
        return {}, False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data, False
        return {}, True
    except Exception:
        return {}, True


def load_history(path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    hist, _ = _load_history_with_status(path)
    return hist


def get_prev_snapshot(
    target_date: str,
    history: dict[str, dict[str, Any]] | None = None,
    path: Path | str | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """返回严格早于 target_date 的最近一个交易日快照（即 target_date 开盘可卖底仓）。"""
    hist = history if history is not None else load_history(path)
    prev_dates = sorted(d for d in hist.keys() if d < target_date)
    if not prev_dates:
        return None, None
    d = prev_dates[-1]
    snap = hist.get(d)
    return d, (snap if isinstance(snap, dict) else None)


def get_day_snapshot(
    target_date: str,
    history: dict[str, dict[str, Any]] | None = None,
    path: Path | str | None = None,
) -> dict[str, Any] | None:
    hist = history if history is not None else load_history(path)
    snap = hist.get(target_date)
    return snap if isinstance(snap, dict) else None


def ensure_today_snapshot_from_config(
    target_date: str,
    config_holdings: list[dict[str, Any]] | None = None,
    pos_shares: dict[str, int] | None = None,
    pos_weights: dict[str, float] | None = None,
    path: Path | str | None = None,
    *,
    bj_today: str | None = None,
    allow_empty: bool = True,
) -> bool:
    """
    若本地缺少 position_history.json 或缺少当日快照，自动基于 config.py 持仓生成兜底快照：
      1. 不覆盖已有日期记录；
      2. 若 position_history.json 已损坏，拒绝静默覆盖；
      3. 回放历史日期（target_date < bj_today）时，不把当前 config 持仓写入过去日期；
      4. 支持空仓（positions={}）落盘，避免空仓日误沿用更早持仓。
    """
    if not target_date:
        return False
    cur_bj_date = bj_today if bj_today is not None else datetime.now(BJ_TZ).strftime("%Y-%m-%d")
    if cur_bj_date and target_date < cur_bj_date:
        return False

    p = Path(path) if path else DEFAULT_HISTORY_PATH
    hist, corrupted = _load_history_with_status(p)
    if corrupted:
        print(f"[持仓历史告警] {p} JSON 损坏，已跳过自动初始化以防覆盖原始记录！", flush=True)
        return False
    if target_date in hist:
        return False

    prev_date, prev_snap = get_prev_snapshot(target_date, history=hist)
    prev_pos = (prev_snap.get("positions") or {}) if isinstance(prev_snap, dict) else {}
    prev_costs = compute_weighted_costs(prev_snap) if isinstance(prev_snap, dict) else {}

    pos_shares = pos_shares or {}
    pos_weights = pos_weights or {}
    positions: dict[str, dict[str, Any]] = {}
    for h in (config_holdings or []):
        tx = str(h.get("tx_code") or "").strip().lower()
        if not tx:
            continue
        sh = int(pos_shares.get(tx) or h.get("shares") or 0)
        if sh <= 0:
            continue
        p_prev = prev_pos.get(tx) if isinstance(prev_pos, dict) else None
        entry: dict[str, Any] = {
            "name": h.get("name", tx),
            "shares": sh,
            "weight_pct": float(pos_weights.get(tx, h.get("weight_pct", 10.0))),
        }
        opened = h.get("opened_date") or (p_prev.get("opened_date") if isinstance(p_prev, dict) else None)
        if opened:
            entry["opened_date"] = str(opened).strip()
        cost_v = h.get("cost")
        if not (cost_v and float(cost_v) > 0):
            if isinstance(p_prev, dict) and float(p_prev.get("cost") or 0) > 0:
                cost_v = float(p_prev["cost"])
            elif prev_costs.get(tx, 0.0) > 0:
                cost_v = prev_costs[tx]
        if cost_v and float(cost_v) > 0:
            entry["cost"] = round(float(cost_v), 4)
        if isinstance(p_prev, dict) and p_prev.get("accounts"):
            entry["accounts"] = p_prev["accounts"]
        positions[tx] = entry

    if not positions and not allow_empty:
        return False

    snap_obj: dict[str, Any] = {
        "source": "auto_config_init",
        "auto_inherited": True,
        "confirmed": False,
        "position_pct": round(sum(v["weight_pct"] for v in positions.values()), 2) if positions else 0.0,
        "positions": positions,
    }
    if prev_date:
        snap_obj["inherited_from"] = prev_date
    if isinstance(prev_snap, dict) and prev_snap.get("accounts") and set(positions.keys()) == set(prev_pos.keys()):
        snap_obj["accounts"] = prev_snap["accounts"]
    hist[target_date] = snap_obj
    try:
        p.write_text(json.dumps(hist, ensure_ascii=False, indent=2), encoding="utf-8")
        return True
    except Exception:
        return False


def get_sellable_shares(
    tx_code: str,
    target_date: str,
    config_shares: int = 0,
    opened_date: str | None = None,
    history: dict[str, dict[str, Any]] | None = None,
    path: Path | str | None = None,
) -> int:
    """计算 target_date 当日按 A 股 T+1 规则可卖出的底仓股数/份数。"""
    if opened_date and str(opened_date).strip() == target_date:
        return 0
    _, prev_snap = get_prev_snapshot(target_date, history=history, path=path)
    if prev_snap is not None:
        pos = (prev_snap.get("positions") or {}).get(tx_code)
        if pos is None:
            return 0
        return max(0, int(pos.get("shares") or 0))
    return max(0, int(config_shares or 0))


def build_review_positions(
    target_date: str,
    config_holdings: list[dict[str, Any]],
    pos_shares: dict[str, int] | None = None,
    pos_weights: dict[str, float] | None = None,
    history: dict[str, dict[str, Any]] | None = None,
    path: Path | str | None = None,
) -> tuple[str | None, list[dict[str, Any]]]:
    """
    对比昨日收盘快照与今日收盘快照，生成当日复盘持仓清单：
      - 若存在前一日快照：
        * 昨日持有 & 今日清仓：保留在复盘里，按开盘底仓回测信号并标记 cleared_today=True
        * 昨日未持有 & 今日新开仓：标记 t1_locked=True，start_shares=0（禁止做T和止损卖出）
        * 昨日持有 & 今日继续持有：按 start_shares 作为 T+1 可卖底仓，并记录增减仓变化
      - 若无前一日快照（首次建档）：
        * 明确标记“首次建档·历史底仓”，不再误把原有老持仓全部当成今日新开；
        * 仅当 opened_date == target_date 时标记为今日新开(T+1锁定)。
    """
    pos_shares = pos_shares or {}
    pos_weights = pos_weights or {}
    cfg_by_code = {str(h["tx_code"]).strip().lower(): h for h in (config_holdings or []) if h.get("tx_code")}

    prev_date, prev_snap = get_prev_snapshot(target_date, history=history, path=path)
    today_snap = get_day_snapshot(target_date, history=history, path=path)

    prev_pos = (prev_snap or {}).get("positions") or {}
    today_pos = (today_snap or {}).get("positions") or {}
    prev_costs = compute_weighted_costs(prev_snap)
    today_costs = compute_weighted_costs(today_snap)

    if prev_snap is None and not today_pos and today_snap is None:
        # 完全无历史快照文件时的回退行为
        out = []
        for tx, h in cfg_by_code.items():
            sh = int(pos_shares.get(tx) or h.get("shares") or 0)
            is_new = str(h.get("opened_date") or "").strip() == target_date
            out.append({
                "tx_code": tx,
                "name": h.get("name", tx),
                "start_shares": 0 if is_new else sh,
                "end_shares": sh,
                "delta_shares": sh if is_new else 0,
                "weight_pct": float(pos_weights.get(tx, 10.0)),
                "cost": None,
                "stop_pct": float(h.get("stop_pct", -5.0)),
                "rev_t_vwap": float(h.get("rev_t_vwap", 2.0)),
                "pos_t_vwap": float(h.get("pos_t_vwap", -2.0)),
                "t1_locked": is_new,
                "cleared_today": False,
                "action_tag": "今日新开(T+1锁定)" if is_new else f"首次建档·历史底仓({sh})",
            })
        return None, out

    all_codes: list[str] = []
    for c in list(prev_pos.keys()) + list(today_pos.keys()) + list(cfg_by_code.keys()):
        cc = str(c).strip().lower()
        if cc and cc not in all_codes:
            all_codes.append(cc)

    has_prev_snap = prev_snap is not None
    rows: list[dict[str, Any]] = []
    for tx in all_codes:
        p_info = prev_pos.get(tx) or {}
        t_info = today_pos.get(tx) or {}
        c_info = cfg_by_code.get(tx) or {}

        if today_snap is not None:
            end_sh = int(t_info.get("shares") or 0)
        else:
            end_sh = int(pos_shares.get(tx) or c_info.get("shares") or 0)

        opened_dt = str(t_info.get("opened_date") or c_info.get("opened_date") or "").strip()
        is_explicit_new = opened_dt == target_date

        if has_prev_snap:
            start_sh = int(p_info.get("shares") or 0)
            if start_sh <= 0 and end_sh <= 0:
                continue
            t1_locked = (start_sh <= 0 and end_sh > 0) or (is_explicit_new and start_sh <= 0)
            cleared_today = start_sh > 0 and end_sh == 0
            delta_sh = end_sh - start_sh

            if cleared_today:
                action_tag = f"今日清仓({start_sh}→0)"
            elif t1_locked:
                action_tag = f"今日新开(0→{end_sh}｜T+1锁定)"
            elif delta_sh < 0:
                action_tag = f"今日净减({start_sh}→{end_sh})"
            elif delta_sh > 0:
                action_tag = f"今日净加({start_sh}→{end_sh})"
            else:
                action_tag = f"持仓未动({end_sh})"
        else:
            # 首次建档（无前一日快照）：不妄断全部为今日新开，仅 opened_date==target_date 判新开
            if end_sh <= 0:
                continue
            if is_explicit_new:
                start_sh = 0
                delta_sh = end_sh
                t1_locked = True
                action_tag = f"今日新开(0→{end_sh}｜T+1锁定)"
            else:
                start_sh = end_sh
                delta_sh = 0
                t1_locked = False
                action_tag = f"首次建档·历史底仓({end_sh})"
            cleared_today = False

        is_etf = tx.startswith(("sh5", "sz1"))
        default_stop = -3.0 if is_etf else -5.0
        default_rev = 1.4 if is_etf else 2.0
        default_pos = -1.4 if is_etf else -2.0

        weight_pct = float(
            p_info.get("weight_pct")
            or t_info.get("weight_pct")
            or pos_weights.get(tx)
            or 10.0
        )
        rows.append({
            "tx_code": tx,
            "name": str(t_info.get("name") or p_info.get("name") or c_info.get("name") or tx),
            "start_shares": start_sh,
            "end_shares": end_sh,
            "delta_shares": delta_sh,
            "weight_pct": weight_pct,
            "cost": t_info.get("cost") or today_costs.get(tx) or p_info.get("cost") or prev_costs.get(tx),
            "stop_pct": float(c_info.get("stop_pct", p_info.get("stop_pct", default_stop))),
            "rev_t_vwap": float(c_info.get("rev_t_vwap", default_rev)),
            "pos_t_vwap": float(c_info.get("pos_t_vwap", default_pos)),
            "t1_locked": t1_locked,
            "cleared_today": cleared_today,
            "action_tag": action_tag,
        })

    return prev_date, rows


def _norm_tx(code: str) -> str:
    s = str(code or "").strip().lower()
    if "." in s:
        p, m = s.split(".", 1)
        if m in ("sh", "sz") and len(p) == 6:
            return f"{m}{p}"
    return s


def get_latest_snapshot(
    history: dict[str, dict[str, Any]] | None = None,
    path: Path | str | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """返回最新交易日（YYYY-MM-DD）的实盘持仓快照。"""
    hist = history if history is not None else load_history(path)
    valid_dates = sorted(
        d for d in hist.keys()
        if isinstance(d, str) and len(d) == 10 and d[4] == "-" and d[7] == "-"
    )
    if not valid_dates:
        return None, None
    d = valid_dates[-1]
    snap = hist.get(d)
    return d, (snap if isinstance(snap, dict) else None)


def compute_weighted_costs(snap: dict[str, Any] | None) -> dict[str, float]:
    """按多账户持股股数加权计算每只标的的真实持仓成本（支持 accounts 与 positions）。"""
    if not isinstance(snap, dict):
        return {}
    acc_totals: dict[str, tuple[float, int]] = {}
    accounts = snap.get("accounts")
    if isinstance(accounts, dict):
        for acc in accounts.values():
            if not isinstance(acc, dict) or not isinstance(acc.get("positions"), dict):
                continue
            for sym, info in acc["positions"].items():
                if not isinstance(info, dict):
                    continue
                tx = _norm_tx(sym)
                sh = int(info.get("shares") or info.get("qty") or 0)
                co = float(info.get("cost") or 0.0)
                if sh > 0 and co > 0:
                    pa, ps = acc_totals.get(tx, (0.0, 0))
                    acc_totals[tx] = (pa + co * sh, ps + sh)
    out: dict[str, float] = {
        tx: round(amt / sh, 4) for tx, (amt, sh) in acc_totals.items() if sh > 0
    }
    pos_dict = snap.get("positions")
    if isinstance(pos_dict, dict):
        for sym, info in pos_dict.items():
            if not isinstance(info, dict):
                continue
            tx = _norm_tx(sym)
            if tx not in out:
                co = float(info.get("cost") or 0.0)
                if co > 0:
                    out[tx] = round(co, 4)
    return out


def load_effective_holdings(
    config_holdings: list[dict[str, Any]] | None = None,
    pos_shares: dict[str, int] | None = None,
    pos_weights: dict[str, float] | None = None,
    path: Path | str | None = None,
    *,
    warn: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, float], list[str]]:
    """
    跨设备持仓单一事实源加载器：
      1. 存在有效 position_history.json 最新快照时，强制以快照为准（实盘快照 > 过期本地 config.py）；
      2. 自动继承 config.py 中的个股个性化参数（us_pair / rev_t_gap / rev_t_vwap / pos_t_vwap / stop_pct）；
      3. 自动按多账户加权计算真实成本 cost 及 -8% 止损触发参考价 cost_stop_8；
      4. 本地 config.py 与最新实盘快照存在持仓差异时输出明确告警。
    """
    cfg_holds = [dict(h) for h in (config_holdings or []) if isinstance(h, dict)]
    cfg_shares = {_norm_tx(k): int(v) for k, v in (pos_shares or {}).items() if int(v or 0) > 0}
    cfg_weights = {_norm_tx(k): float(v) for k, v in (pos_weights or {}).items()}
    cfg_by_code = {_norm_tx(h.get("tx_code", "")): h for h in cfg_holds if h.get("tx_code")}

    warnings: list[str] = []
    hist, corrupted = _load_history_with_status(path)
    if corrupted:
        msg = f"[跨设备持仓告警] {Path(path) if path else DEFAULT_HISTORY_PATH} JSON 损坏，已回退使用 config.py！"
        warnings.append(msg)
        if warn:
            print(msg, flush=True)
        return cfg_holds, cfg_shares, cfg_weights, warnings

    latest_date, snap = get_latest_snapshot(history=hist)
    if not snap or not isinstance(snap.get("positions"), dict):
        return cfg_holds, cfg_shares, cfg_weights, warnings

    snap_pos = snap.get("positions") or {}
    costs = compute_weighted_costs(snap)

    eff_holdings: list[dict[str, Any]] = []
    eff_shares: dict[str, int] = {}
    eff_weights: dict[str, float] = {}
    snap_active: dict[str, int] = {}

    for raw_tx, info in snap_pos.items():
        if not isinstance(info, dict):
            continue
        tx = _norm_tx(raw_tx)
        sh = int(info.get("shares") or info.get("qty") or 0)
        if not tx or sh <= 0:
            continue
        snap_active[tx] = sh
        c_info = cfg_by_code.get(tx) or {}
        is_etf = tx.startswith(("sh5", "sz1"))
        cost_val = costs.get(tx)
        w_pct = float(info.get("weight_pct") or cfg_weights.get(tx) or 10.0)

        merged = dict(c_info)
        merged.update({
            "tx_code": tx,
            "name": str(info.get("name") or c_info.get("name") or tx),
            "shares": sh,
            "weight_pct": w_pct,
            "us_pair": tuple(c_info.get("us_pair") or ()),
            "rev_t_gap": float(c_info.get("rev_t_gap", 1.8 if is_etf else 3.0)),
            "rev_t_vwap": float(c_info.get("rev_t_vwap", 1.4 if is_etf else 2.0)),
            "pos_t_vwap": float(c_info.get("pos_t_vwap", -1.4 if is_etf else -2.0)),
            "stop_pct": float(c_info.get("stop_pct", -3.0 if is_etf else -5.0)),
            "snapshot_date": latest_date,
        })
        if info.get("opened_date") or c_info.get("opened_date"):
            merged["opened_date"] = str(info.get("opened_date") or c_info.get("opened_date")).strip()
        if cost_val and cost_val > 0:
            merged["cost"] = cost_val
            merged["cost_stop_8"] = round(cost_val * 0.92, 4)
        eff_holdings.append(merged)
        eff_shares[tx] = sh
        eff_weights[tx] = w_pct

    cfg_active = {tx: int(cfg_shares.get(tx) or h.get("shares") or 0) for tx, h in cfg_by_code.items()}
    diffs = []
    for tx in sorted(set(snap_active.keys()) | set(cfg_active.keys())):
        s_sh = snap_active.get(tx, 0)
        c_sh = cfg_active.get(tx, 0)
        if s_sh != c_sh:
            diffs.append(f"{tx}(快照={s_sh} vs config={c_sh})")
    if diffs:
        msg = (
            f"[跨设备持仓一致性告警] 本地 config.py 与最新实盘快照({latest_date})存在差异: "
            + ", ".join(diffs)
            + "；已自动以 position_history.json 为准。"
        )
        warnings.append(msg)
        if warn:
            print(msg, flush=True)

    return eff_holdings, eff_shares, eff_weights, warnings
