"""微信 Markdown 共用布局。使用短列表和独立段落，窄屏无需横向滚动。"""
from __future__ import annotations

import json
import math
from pathlib import Path


def mobile_markdown(text: str) -> str:
    """保留标题、引用、链接与代码。按现有字段边界换行，不截断数字和信号。"""
    out = []
    fenced = False
    for line in text.strip().splitlines():
        if line.strip().startswith("~~~") or line.strip().startswith("```"):
            fenced = not fenced
            out.append(line)
            continue
        if fenced:
            out.append(line)
            continue
        line = line.rstrip()
        if not line:
            if out and out[-1]:
                out.append("")
            continue
        if line.startswith("#"):
            if out and out[-1]:
                out.append("")
            out.extend([line, ""])
            continue
        if line.startswith((">", "|", "    ")) or "](" in line:
            out.append(line)
            continue
        if line.startswith("**") and out and out[-1]:
            out.append("")
        # 只拆分完整的字段，避免在括号、行内代码或粗体内折断 Markdown。
        parts = []
        buf = ""
        for piece in line.split("｜"):
            buf = buf + "｜" + piece if buf else piece
            if (buf.count("**") % 2 or buf.count("`") % 2
                    or buf.count("（") != buf.count("）") or buf.count("(") != buf.count(")")):
                continue
            parts.append(buf)
            buf = ""
        if buf:
            parts.append(buf)
        indent = "  " if line.startswith("- ") else ""
        if len(parts) > 1 and len(line) > 28:
            line = ("  \n" + indent).join(parts)
        if out and out[-1] and not line.startswith(("- ", "  - ")) and not out[-1].startswith((">", "|")):
            out[-1] = out[-1].rstrip() + "  "
        out.append(line)
    return "\n".join(out).strip()


def market_lines(ov):
    rows = ["#### 指数涨跌", ""]
    for idx in ov.get("indices") or []:
        rows.append(f"- {idx['name']}　**{idx['pct']:+.2f}%**")
    if len(rows) == 2:
        rows.append("- 指数行情待补")
    total = ov.get("total_yi")
    value = f"{total:,.0f} 亿元" if total else "数据待补"
    rows.extend(["", "#### 成交额", "", f"- 沪深京合计　**{value}**"])
    if not total:
        return rows
    delta = ov.get("delta_yi")
    if delta is None:
        rows.append("- 前一交易日数据待补")
        return rows
    if abs(delta) < 0.5:
        direction = "持平"
        rows.append("- 较前日基本持平")
    else:
        direction = "放量" if delta > 0 else "缩量"
        rows.append(f"- 较前日**{direction} {abs(delta):,.0f} 亿**（{ov['delta_pct']:+.1f}%）")
    for n in (5, 20):
        avg = ov.get(f"avg{n}_yi")
        if avg:
            rows.append(f"- 较前 {n} 日均额　{(total / avg - 1) * 100:+.1f}%")
    for key, label in (("low", "新低"), ("high", "新高")):
        if ov.get(key):
            rows.append(f"- **创近 {ov[key]} 个交易日成交额{label}**")
    if ov.get("streak", 0) >= 2:
        rows.append(f"- **连续 {ov['streak']} 个交易日{direction}**")
    if 0 < ov.get("window", 0) < 20:
        rows.append(f"- 连续可核验 {ov['window']} 个交易日")
    return rows


BROAD_NAMES = (("sh588000", "科创50"), ("sz159952", "创业板"),
               ("sh512100", "中证1000"), ("sh510300", "沪深300"))


def broad_lines(trends):
    rows = ["#### 宽基 MA55", ""]
    for code, name in BROAD_NAMES:
        state = (trends.get(code) or {}).get("state") or "待同步"
        rows.append(f"- **{name}**　{state}")
    return rows


def _state(root, name):
    try:
        obj = json.loads((Path(root) / name).read_text(encoding="utf-8-sig"))
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def _picks(items, n):
    return [f"- {i['name']}　{i.get('symbol', '')}".rstrip() for i in items[:n]]


def dual_track_lines(day, root):
    """只读已结算的同日双轨状态。缺档和空池要明确区分。"""
    f = _state(root, "f8a_forward_state.json")
    d = _state(root, "d_strong_trend_pool.json")
    rows = [f"### 双擎跟踪 · {day}", "", "#### F8-A 波段模拟（参数冻结）", ""]
    try:
        if f.get("last_date") != day:
            raise ValueError
        picks, held = f["pending_candidates"], f["positions"]
        gate = f["csi1000_above_ma20"]
        nav, dd = float(f["nav"]), float(f["drawdown_pct"])
        if not (isinstance(gate, bool) and isinstance(held, dict) and isinstance(picks, list)
                and math.isfinite(nav) and math.isfinite(dd)):
            raise ValueError
        rows += [
            "- 中证1000 " + ("站上 MA20，允许模拟开仓" if gate else "未站上 MA20，暂停模拟开仓"),
            f"- 模拟净值 {nav:.4f}　回撤 {dd:.2f}%",
            f"- 模拟持仓 {len(held)} 只　名额 {f['active_slots']} 只",
            f"- 下个交易日候选 **{len(picks)} 只**",
            *_picks(picks, 2),
        ]
    except (KeyError, TypeError, ValueError):
        rows.append("- 当日模拟账户待同步")
    rows.extend(["", "#### D 强趋势（独立观察）", ""])
    try:
        picks = d.get("latest_picks") if d.get("latest_date") == day else (d.get("history") or {}).get(day)
        if not isinstance(picks, list):
            raise ValueError
        prefix = f"- 入池 **{len(picks)} 只**" + ("，列前 5 只" if len(picks) > 5 else "")
        rows += [prefix, *_picks(picks, 5)]
    except (AttributeError, KeyError, TypeError, ValueError):
        rows.append("- 当日观察池待同步")
    rows.extend(["", "> 双擎数据单独跟踪，不计入实盘仓位。"])
    return rows
