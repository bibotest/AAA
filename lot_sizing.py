#!/usr/bin/env python3
"""A 股实盘交易手数折算模块（科创板 200 股起步 / 主板、创业板、ETF 100 股整数倍）。"""
from __future__ import annotations


def is_star_stock(tx_code: str) -> bool:
    c = tx_code.strip().lower()
    return c.startswith("sh688") or c.startswith("688")


def _unit_label(tx_code: str) -> str:
    c = tx_code.strip().lower()
    code6 = "".join(ch for ch in c if ch.isdigit())[-6:]
    return "份" if code6.startswith(("5", "1")) else "股"


def estimate_account_yuan(
    pos_shares: dict[str, int],
    pos_weights: dict[str, float],
    price_map: dict[str, float],
) -> float:
    """根据当前持股数、配置仓位权重与现价反推账户总资产（元）。"""
    ests = []
    for code, sh in pos_shares.items():
        w = float(pos_weights.get(code, 0.0))
        px = float(price_map.get(code, 0.0))
        if sh > 0 and w >= 5.0 and px > 0:
            ests.append((sh * px) / (w / 100.0))
    return (sum(ests) / len(ests)) if ests else 0.0


def calc_sell_plan(tx_code: str, held_shares: int, target_ratio: float) -> tuple[int, str]:
    """按 A 股卖出规则计算实盘可卖股数与中文说明（轻仓科创板卡门槛时自动提示全仓反 T）。"""
    if held_shares <= 0:
        return 0, ""
    unit = _unit_label(tx_code)

    if is_star_stock(tx_code):
        if held_shares < 200:
            return held_shares, f"科创板零股全仓反T：一次卖 **{held_shares}股**（不足200股须全清，注意防卖飞）"
        raw = int(round(held_shares * target_ratio))
        if raw < 200:
            if held_shares <= 260:
                return held_shares, f"轻仓全仓反T：一次卖 **{held_shares}股**（科创板200股起步，卖200仅余{held_shares - 200}股，注意防卖飞）"
            return 200, f"建议卖 **200股**（科创板200股起步，余 {held_shares - 200}股）"
        sell = min(held_shares, raw)
        rem = held_shares - sell
        if 0 < rem < 200:
            return held_shares, f"轻仓全仓反T：一次卖 **{held_shares}股**（卖{sell}股仅余{rem}股<200，注意防卖飞）"
        return sell, f"建议卖 **{sell}股**（余 {rem}股）"

    # 主板 / 创业板 / ETF：100 股（份）整数倍
    if held_shares < 100:
        return held_shares, f"零股一次全卖 **{held_shares}{unit}**（不足1手）"
    raw_lots = max(1, int(round(held_shares * target_ratio / 100.0)))
    sell = min((held_shares // 100) * 100, raw_lots * 100)
    rem = held_shares - sell
    return sell, f"建议卖 **{sell}{unit}**（{sell // 100}手，余 {rem}{unit}）"


def calc_buy_plan(tx_code: str, price: float, target_yuan: float) -> tuple[int, str]:
    """按 A 股买入规则计算实盘可买股数与中文说明（科创板 200 股起步 / 其余 100 股整数倍）。"""
    if price <= 0 or target_yuan <= 0:
        return 0, ""
    unit = _unit_label(tx_code)

    if is_star_stock(tx_code):
        min_yuan = 200 * price
        raw = int(target_yuan // price)
        if raw < 200:
            if min_yuan <= target_yuan * 1.4:
                return 200, f"买 **200股**（科创板200股起步，约 {min_yuan / 10000:.2f}万）"
            return 0, f"跳过：科创板买200股需 {min_yuan / 10000:.2f}万，超目标预算 {target_yuan / 10000:.2f}万"
        return raw, f"买 **{raw}股**（科创板，约 {raw * price / 10000:.2f}万）"

    lots = int(target_yuan // (price * 100.0))
    if lots < 1:
        min_yuan = 100 * price
        if min_yuan <= target_yuan * 1.3:
            return 100, f"买 **100{unit}**（1手，约 {min_yuan / 10000:.2f}万）"
        return 0, f"跳过：买1手(100{unit})需 {min_yuan / 10000:.2f}万，超目标预算 {target_yuan / 10000:.2f}万"
    shares = lots * 100
    return shares, f"买 **{shares}{unit}**（{lots}手，约 {shares * price / 10000:.2f}万）"
