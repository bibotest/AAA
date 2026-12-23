#!/usr/bin/env python3
"""东财池哥哥策略池加载与独立因子标注工具。

设计原则：
1. 仅作为独立外部观察因子，不覆盖本系统 MA55/V3.6/防追高/仓位风控判断。
2. 当本系统选股、竞价、盘中预警或盘后复盘命中池中标的时，显式标注【池哥哥同观点】。
3. 池中全部标的自动并入开盘竞价、盘中监控与盘后分钟复盘核心池；满足高确定性承接/启动条件时，明确提醒买入并允许卖弱换强。
"""
from __future__ import annotations

import json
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


def get_chi_stocks(path: Path | str | None = None) -> list[dict]:
    data = load_chi_pool(path)
    out: list[dict] = []
    seen: set[str] = set()
    for item in data.get("stocks", []):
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
) -> str:
    stocks = get_chi_stocks(path)
    if not stocks:
        return ""
    data = load_chi_pool(path)
    upd = data.get("updated_date", "")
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
        if style == "bottom_build" and (-1.5 <= gap <= 2.5) and (not traj_weak):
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
            *(["- " + str(s['chi_action'])] if s.get("chi_action") else []),
        ])
        rows.append((gap, line))
    if not rows:
        return ""
    rows.sort(key=lambda x: x[0], reverse=True)
    header = f"\n### 四、池哥哥竞价观察\n\n独立对照 · 更新 {upd}"
    body = [header] + [line for _, line in rows]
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
