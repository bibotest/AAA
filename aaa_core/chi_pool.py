#!/usr/bin/env python3
"""东财池哥哥策略池加载与独立因子标注工具。

设计原则：
1. 仅作为独立外部观察因子，不覆盖本系统 MA55/V3.6/防追高/仓位风控判断。
2. 当本系统选股、竞价、盘中预警或盘后复盘命中池中标的时，显式标注【池哥哥同观点】。
3. 池中全部标的自动并入开盘竞价、盘中监控与盘后分钟复盘核心池；满足高确定性承接/启动条件时，明确提醒买入并允许卖弱换强。
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from aaa_core.paths import ROOT

DEFAULT_POOL_PATH = ROOT / "chi_pool.json"


def load_chi_pool(path: Path | str | None = None) -> dict:
    p = Path(path) if path else DEFAULT_POOL_PATH
    if not p.exists():
        return {"source": "东财池哥哥策略池", "updated_date": "", "core_thesis": {}, "stocks": []}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("stocks"), list):
            return data
    except Exception:
        pass
    return {"source": "东财池哥哥策略池", "updated_date": "", "core_thesis": {}, "stocks": []}


def get_chi_stocks(path: Path | str | None = None, *, data: dict | None = None) -> list[dict]:
    if data is None:
        data = load_chi_pool(path)
    out: list[dict] = []
    seen: set[str] = set()
    for item in data.get("stocks", []):
        if not isinstance(item, dict):
            continue
        code = str(item.get("tx_code", "")).strip().lower()
        if not code or code in seen:
            continue
        seen.add(code)
        norm = dict(item)
        norm["tx_code"] = code
        out.append(norm)
    return out


def get_chi_map(path: Path | str | None = None) -> dict[str, dict]:
    return {s["tx_code"]: s for s in get_chi_stocks(path)}


def format_chi_badge(tx_code: str, chi_map: dict[str, dict] | None = None) -> str:
    cmap = chi_map if chi_map is not None else get_chi_map()
    code = str(tx_code or "").strip().lower()
    return "【池哥哥同观点】" if code in cmap else ""


def format_chi_detail(tx_code: str, chi_map: dict[str, dict] | None = None) -> str:
    cmap = chi_map if chi_map is not None else get_chi_map()
    item = cmap.get(str(tx_code or "").strip().lower())
    if not item:
        return ""
    parts = [item.get("theme", ""), item.get("role", ""), item.get("chi_action", "")]
    desc = "｜".join(p for p in parts if p)
    return f"【池哥哥同观点】{desc}"


def format_chi_auction_block(
    quotes: dict,
    auction_snap: dict | None = None,
    describe_auction_fn: Callable[[dict, float], str] | None = None,
    path: Path | str | None = None,
    *,
    cash_pct: float | None = None,
    swap_hint: str = "",
    today_str: str = "",
    data: dict | None = None,
) -> str:
    if data is None:
        data = load_chi_pool(path)
    stocks = get_chi_stocks(data=data)
    if not stocks:
        return ""
    plan = rotation_plan(data, today_str)
    upd = data.get("updated_date", "")
    active_date = (data.get("session") or {}).get("date", upd)
    show_action = not today_str or not active_date or today_str == active_date
    rows: list[tuple[float, str]] = []
    certain_names: list[str] = []
    snap = auction_snap or {}
    for s in stocks:
        code, nm = s["tx_code"], s["name"]
        q = quotes.get(code)
        if not q or float(q.get("open", 0.0)) <= 0:
            continue
        gap = float(q.get("gap_pct", 0.0))
        traj = describe_auction_fn(snap.get(code, {}), gap) if describe_auction_fn else ""
        traj_weak = ("回落" in traj) or ("走弱" in traj)
        style = s.get("style", "")
        if style == "observe_only":
            guard = "[专项观察·不发通用买点]" if show_action else "[计划已到期·仅观察]"
        elif plan and code == plan.source:
            guard = "[轮动来源·只观察冲高与回落]"
        elif plan and code == plan.target:
            guard = "[轮动目标·等盘中承接确认]"
        elif style == "bottom_build" and (-1.5 <= gap <= 2.5) and (not traj_weak):
            guard = "[★底部承接·可买/可换仓]"
            certain_names.append(nm)
        elif (0.5 <= gap <= 3.5) and (not traj_weak):
            guard = "[★高确定性·可买/可换仓]"
            certain_names.append(nm)
        elif 3.5 < gap < 6.0:
            guard = "[偏高开·等回踩均价确认]"
        elif gap >= 6.0:
            guard = "[高开防追·仅观察]"
        elif gap < -2.0:
            guard = "[低开观察·等企稳]"
        else:
            guard = "[观望]"
        line = "\n".join([
            f"\n#### {nm}　{gap:+.2f}%",
            f"- {s.get('role', s.get('theme', ''))}　开盘 {q['open']:.2f}",
            f"- {guard}",
            *(["- " + traj] if traj else []),
            *(["- " + str(s['chi_action'])] if show_action and s.get("chi_action") else []),
        ])
        rows.append((gap, line))
    if not rows:
        return ""
    rows.sort(key=lambda x: x[0], reverse=True)
    header = f"\n### 四、池哥哥竞价观察\n\n独立对照 · 更新 {upd}"
    body = [header]
    if plan:
        body.append(plan.overview())
    body.extend(line for _, line in rows)
    if certain_names:
        names_str = "、".join(certain_names[:4])
        if cash_pct is not None and cash_pct < 10.0:
            fund_txt = f"当前可用现金约 {cash_pct:.0f}%，**允许直接卖出/减仓弱势旧仓置换买入**"
        else:
            fund_txt = "优先用可用现金首仓 ≤10%，**现金不足或强弱分明时允许卖弱换强**"
        swap_part = f"（{swap_hint}）" if swap_hint else ""
        body.append(
            f"- **★ 确定性买入/换仓提醒**：**{names_str}** 竞价承接达标，开盘确认不破分时均价可介入；{fund_txt}{swap_part}。"
        )
    return "\n".join(body)


@dataclass(frozen=True)
class RotationPlan:
    day: str
    source: str
    target: str
    source_name: str
    target_name: str
    threshold: float

    @property
    def key(self) -> str:
        return f"chi_rot_{self.day}_{self.source}_{self.target}"

    def overview(self) -> str:
        return (
            "### 池哥哥 · 当日轮动观察\n\n"
            f"- {self.source_name}　较昨收 +{self.threshold:g}% 到价提醒\n"
            "- 达标后从日高回落 ≥1.2% 或跌破有效分时均价，单独预警\n"
            f"- {self.target_name}　达标后另看均价附近是否企稳\n\n"
            "> 仅作观察，成交与可用资金以券商为准。"
        )


def _number(value) -> float:
    try:
        v = float(value)
        return v if math.isfinite(v) else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def rotation_plan(data: dict, day: str) -> RotationPlan | None:
    plan = data.get("rotation_plan")
    if not day or not isinstance(plan, dict) or plan.get("date") != day:
        return None
    codes = {str(s.get("tx_code", "")).strip().lower(): s.get("name")
             for s in data.get("stocks", []) if isinstance(s, dict)}
    a, b = (str(plan.get(k, "")).strip().lower() for k in ("from_tx_code", "to_tx_code"))
    pct = _number(plan.get("expected_upside_pct"))
    if not a or not b or not codes.get(a) or not codes.get(b) or a == b or pct <= 0:
        return None
    return RotationPlan(day, a, b, codes[a], codes[b], pct)


def _target_support(q: dict, tick: int, memory: dict) -> str:
    """连续两个不同分钟靠近有效均价，后一个样本站回均价且不创新低。"""
    price, vwap, low, prev = (_number(q.get(k)) for k in ("price", "vwap", "low", "prev_close"))
    if not q.get("vwap_valid") or not tick or not (price >= low > 0 and vwap > 0 and prev > 0):
        memory.pop("sample", None)
        return ""
    pct = (price / prev - 1) * 100
    dev = (price / vwap - 1) * 100
    if not (-2 <= round(pct, 6) <= 2.5 and -0.4 <= round(dev, 6) <= 0.6 and price >= low * 1.008):
        memory.pop("sample", None)
        return ""
    last = memory.get("sample")
    if last and tick <= last["tick"]:
        return ""
    memory["sample"] = {"tick": tick, "price": price, "low": low}
    if (not last or not 45 <= tick - last["tick"] <= 120 or tick // 60 == last["tick"] // 60
            or price < last["price"] or low < last["low"] or price < vwap):
        return ""
    return (f"- 现价 **{price:.2f}**（{pct:+.2f}%）\n"
            f"- 分时均价 {vwap:.2f}　偏离 {dev:+.2f}%\n"
            f"- 日低 {low:.2f}　连续两次采样未走低")


def rotation_alerts(plan: RotationPlan, source: dict, target: dict, target_tick: int,
                    memory: dict, sent: dict) -> list[dict]:
    """行情状态与发送结果分离。每种事件使用独立的当日成功标记。"""
    alerts = []

    def add(kind, code, title, body):
        key = f"{plan.key}_{kind}"
        if key not in sent:
            alerts.append(dict(key=key, kind=kind, code=code, title=title, body=body))

    px, high, prev = (_number(source.get(k)) for k in ("price", "high", "prev_close"))
    if px > 0 and prev > 0:
        pct = (px / prev - 1) * 100
        high = max(high, px)
        peak_pct = (high / prev - 1) * 100
        if round(peak_pct, 6) >= plan.threshold:
            memory["reached"] = True
            name = plan.source_name
            vwap = _number(source.get("vwap"))
            drawdown = (1 - px / high) * 100
            below = source.get("vwap_valid") and vwap > 0 and px < vwap
            detail = f"- 现价 **{px:.2f}**（{pct:+.2f}%）\n- 日高 {high:.2f}（{peak_pct:+.2f}%）"
            pulled_back = round(drawdown, 6) >= 1.2 or below
            # 分钟轮询之间可能短暂触价。若首次发现已明显回落，只推回落风险。
            if round(pct, 6) >= plan.threshold or not pulled_back:
                add("reach", plan.source, f"【轮动·到价】{name} {pct:+.2f}%",
                    f"{detail}\n- 日内已触及 +{plan.threshold:g}% 观察线\n\n> 到价不代表见顶，回落另行提醒。")
            if pulled_back:
                reason = f"- 自日高回落 **{drawdown:.2f}%**"
                if below:
                    reason += f"\n- 跌破分时均价 {vwap:.2f}"
                add("pullback", plan.source, f"【轮动·冲高回落】{name} {pct:+.2f}%",
                    f"{detail}\n{reason}\n\n> 关注回撤风险，核对实际仓位。")

    if memory.get("reached") and f"{plan.key}_support" not in sent:
        detail = _target_support(target, target_tick, memory)
        if detail:
            add("support", plan.target, f"【轮动·承接观察】{plan.target_name}",
                f"{detail}\n\n> 请先核对{plan.source_name}是否已兑现及可用资金，系统不确认成交。")
    return alerts
