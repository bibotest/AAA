"""每日盘后账户与持仓快照管理（严格 T+1 可卖底仓校验 + 昨日/今日调仓对比）。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_HISTORY_PATH = BASE_DIR / "position_history.json"


def load_history(path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    p = Path(path) if path else DEFAULT_HISTORY_PATH
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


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
) -> bool:
    """若本地缺少 position_history.json 或缺少当日快照，自动基于 config.py 持仓生成兜底快照（不覆盖已有记录）。"""
    if not target_date or not config_holdings:
        return False
    p = Path(path) if path else DEFAULT_HISTORY_PATH
    hist = load_history(p)
    if target_date in hist:
        return False
    pos_shares = pos_shares or {}
    pos_weights = pos_weights or {}
    positions: dict[str, dict[str, Any]] = {}
    for h in config_holdings:
        tx = str(h.get("tx_code") or "").strip().lower()
        if not tx:
            continue
        sh = int(pos_shares.get(tx) or h.get("shares") or 0)
        if sh <= 0:
            continue
        entry: dict[str, Any] = {
            "name": h.get("name", tx),
            "shares": sh,
            "weight_pct": float(pos_weights.get(tx, h.get("weight_pct", 10.0))),
        }
        if h.get("opened_date"):
            entry["opened_date"] = str(h["opened_date"]).strip()
        positions[tx] = entry
    if not positions:
        return False
    hist[target_date] = {
        "source": "auto_config_init",
        "position_pct": round(sum(v["weight_pct"] for v in positions.values()), 2),
        "positions": positions,
    }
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
      - 昨日持有 & 今日清仓：保留在复盘里，按开盘底仓回测信号并标记 cleared_today=True
      - 昨日未持有 & 今日新开仓：标记 t1_locked=True，start_shares=0（禁止做T和止损卖出）
      - 昨日持有 & 今日继续持有：按 start_shares 作为 T+1 可卖底仓，并记录增减仓变化
    """
    pos_shares = pos_shares or {}
    pos_weights = pos_weights or {}
    cfg_by_code = {str(h["tx_code"]).strip().lower(): h for h in (config_holdings or []) if h.get("tx_code")}

    prev_date, prev_snap = get_prev_snapshot(target_date, history=history, path=path)
    today_snap = get_day_snapshot(target_date, history=history, path=path)

    prev_pos = (prev_snap or {}).get("positions") or {}
    today_pos = (today_snap or {}).get("positions") or {}

    if not prev_pos and not today_pos:
        # 兼容无历史快照文件时的回退行为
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
                "action_tag": "今日新开(T+1锁定)" if is_new else "持仓",
            })
        return None, out

    all_codes: list[str] = []
    for c in list(prev_pos.keys()) + list(today_pos.keys()) + list(cfg_by_code.keys()):
        cc = str(c).strip().lower()
        if cc and cc not in all_codes:
            all_codes.append(cc)

    rows: list[dict[str, Any]] = []
    for tx in all_codes:
        p_info = prev_pos.get(tx) or {}
        t_info = today_pos.get(tx) or {}
        c_info = cfg_by_code.get(tx) or {}

        start_sh = int(p_info.get("shares") or 0)
        if today_snap is not None:
            end_sh = int(t_info.get("shares") or 0)
        else:
            end_sh = int(pos_shares.get(tx) or c_info.get("shares") or 0)

        if start_sh <= 0 and end_sh <= 0:
            continue

        t1_locked = (start_sh <= 0 and end_sh > 0) or (
            str(t_info.get("opened_date") or c_info.get("opened_date") or "").strip() == target_date and start_sh <= 0
        )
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
            "cost": t_info.get("cost"),
            "stop_pct": float(c_info.get("stop_pct", p_info.get("stop_pct", default_stop))),
            "rev_t_vwap": float(c_info.get("rev_t_vwap", default_rev)),
            "pos_t_vwap": float(c_info.get("pos_t_vwap", default_pos)),
            "t1_locked": t1_locked,
            "cleared_today": cleared_today,
            "action_tag": action_tag,
        })

    return prev_date, rows
