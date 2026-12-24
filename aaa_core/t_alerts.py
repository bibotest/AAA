"""持仓做 T 的提醒条件。价格均为提醒参考，不推断成交。"""
from __future__ import annotations

COOLDOWN = 15 * 60
EPS = 1e-9


def active_buy(state: dict, code: str) -> dict | None:
    rec = state.get("open_pos_t", {}).get(code)
    return rec if rec and not rec.get("sent_exit") and rec.get("price", 0) > 0 else None


def active_sell(state: dict, code: str) -> dict | None:
    rec = state.get("open_rev_t", {}).get(code)
    return rec if rec and not rec.get("sent_reentry") and rec.get("sell_price", 0) > 0 else None


def start_buy(state: dict, code: str, price: float, now: float, budget: float) -> None:
    """普通正 T 和结构 DIP 在推送成功后共同调用，同轮只记一次。"""
    if active_buy(state, code):
        return
    state.setdefault("open_pos_t", {})[code] = {
        "price": price, "peak": price, "low": price, "entry_ts": now,
        "seen_above_vwap": False, "sent_exit": False, "sent_second": False,
    }
    state.setdefault("last_alert", {})[f"hold_{code}_pos_t"] = now
    state["allocated_cash_pct"] = float(state.get("allocated_cash_pct", 0)) + budget


def mark_sell(state: dict, code: str, price: float, hm: int, now: float) -> None:
    """新高只更新本轮最后一次提醒价，不改变首卖价、低点和接回进度。"""
    if not active_sell(state, code):
        state.setdefault("open_rev_t", {})[code] = {
            "sell_price": price, "sell_hm": hm, "low": price,
            "sent_watch": False, "sent_reentry": False,
        }
    key = f"hold_{code}_rev_t"
    state.setdefault("last_alert", {})[key] = now
    state.setdefault("last_alert_price", {})[key] = price


def higher_sell(state: dict, code: str, price: float, etf: bool) -> bool:
    rec = active_sell(state, code)
    if not rec:
        return True
    last = state.get("last_alert_price", {}).get(f"hold_{code}_rev_t", 0)
    anchor = max(last, rec["sell_price"])
    return (price / anchor - 1) * 100 + EPS >= (1.2 if etf else 1.5)


def second_buy(rec: dict, price: float, d5: float, etf: bool, elapsed: float) -> bool:
    """仅比较首次提醒后采样的低点，不能沿用入场前日低。"""
    if rec.get("sent_second") or elapsed < COOLDOWN:
        return False
    first, low = rec["price"], rec.get("low", rec["price"])
    return (0 < low < price < first
            and (1 - low / first) * 100 + EPS >= (0.5 if etf else 1.2)
            and ((price / low - 1) * 100 + EPS >= 0.4 or d5 + EPS >= 0.15))


def reentry(rec: dict, price: float, vwap: float, hm: int, d5: float, etf: bool) -> str:
    """同一轮 3.5% 正式提示优先，1% ETF 观察不结束本轮。"""
    if rec.get("sent_reentry"):
        return ""
    first = rec["sell_price"]
    low = rec.get("low", first)
    if not (0 < low <= price < first):
        return ""
    bounce = (price / low - 1) * 100
    stable = hm >= 1330 and (bounce + EPS >= 0.4 or d5 + EPS >= 0.15)
    turn = hm >= 1100 and price < vwap and bounce + EPS >= 0.8 and d5 + EPS >= 0.35
    if not (stable or turn):
        return ""
    gap = (1 - price / first) * 100
    if gap + EPS >= 3.5:
        return "REV_T_REENTRY"
    if etf and gap + EPS >= 1 and not rec.get("sent_watch"):
        return "REV_T_REENTRY_WATCH"
    return ""
