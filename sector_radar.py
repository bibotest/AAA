#!/usr/bin/env python3
"""V3.6 全市场行业+概念板块异动雷达（两层输出：板块风向标 + 非追高领涨龙）。"""
from __future__ import annotations

import json
import os
import sqlite3
import ssl
import urllib.request
from contextlib import closing
from typing import Any

import certifi

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
SSL_CTX = ssl.create_default_context(cafile=certifi.where())

# 过滤大杂烩/宽泛概念，减少噪音推送
NOISE_BOARD_KEYWORDS = (
    "昨日", "连板", "涨停", "融资", "融券", "深股通", "沪股通", "富时", "标普",
    "MSCI", "机构重仓", "基金重仓", "证金", "汇金", "中证", "上证", "深证",
    "创业板综", "科创板", "百元股", "破净", "高股息", "低价股", "次新", "ST",
    "转债", "标准普尔", "HS300", "QFII", "社保", "养老金", "预盈", "预增",
    "股权转让", "参股", "回购", "摘帽", "送转", "举牌",
)

EM_CLIST_URL = (
    "https://push2.eastmoney.com/api/qt/clist/get"
    "?pn=1&pz={pz}&po=1&np=1&fltt=2&invt=2&fid=f3&fs={fs}"
    "&fields=f12,f14,f2,f3,f6,f15,f16,f17,f18"
)


def _fetch_json(url: str, timeout: int = 8) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"})
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def load_low_pos_ma55_map(db_path: str, max_dist_pct: float = 12.0) -> dict[str, float]:
    """从本地日线库一次性加载全市场最新收盘价相对 MA55 的偏离度（仅保留 <= max_dist_pct 的非高位标的）。"""
    out: dict[str, float] = {}
    if not db_path or not os.path.exists(db_path):
        return out
    try:
        with closing(sqlite3.connect(db_path)) as conn:
            row = conn.execute("SELECT MAX(trade_date) FROM daily_bars").fetchone()
            if not row or not row[0]:
                return out
            # 取最近 60 个交易日算 MA55，内存极小、速度 < 1 秒
            dates = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT trade_date FROM daily_bars ORDER BY trade_date DESC LIMIT 60"
                ).fetchall()
            ]
            if len(dates) < 55:
                return out
            min_date = dates[-1]
            cur = conn.execute(
                "SELECT symbol, close FROM daily_bars WHERE trade_date >= ? ORDER BY symbol, trade_date",
                (min_date,),
            )
            cur_sym, closes = None, []
            for sym, cl in cur:
                if sym != cur_sym:
                    if cur_sym and len(closes) >= 55:
                        ma55 = sum(closes[-55:]) / 55.0
                        if ma55 > 0:
                            dist = (closes[-1] / ma55 - 1.0) * 100.0
                            if dist <= max_dist_pct:
                                out[cur_sym[:6]] = round(dist, 2)
                    cur_sym, closes = sym, []
                if cl is not None:
                    closes.append(float(cl))
            if cur_sym and len(closes) >= 55:
                ma55 = sum(closes[-55:]) / 55.0
                if ma55 > 0:
                    dist = (closes[-1] / ma55 - 1.0) * 100.0
                    if dist <= max_dist_pct:
                        out[cur_sym[:6]] = round(dist, 2)
    except Exception:
        return out
    return out


def fetch_top_sectors(pz: int = 25) -> list[dict[str, Any]]:
    """拉取行业板块 + 概念板块涨幅前排，自动剔除大杂烩指数概念。"""
    boards: list[dict[str, Any]] = []
    for btype, fs in (("行业", "m:90+t:2+f:!50"), ("概念", "m:90+t:3+f:!50")):
        try:
            data = _fetch_json(EM_CLIST_URL.format(pz=pz, fs=fs))
            diff = (data.get("data") or {}).get("diff") or []
            for item in diff:
                code = str(item.get("f12") or "")
                name = str(item.get("f14") or "")
                pct = item.get("f3")
                amt = item.get("f6")
                if not code or not name or pct in (None, "-"):
                    continue
                if any(k in name for k in NOISE_BOARD_KEYWORDS):
                    continue
                boards.append({
                    "code": code,
                    "name": name,
                    "type": btype,
                    "pct": float(pct),
                    "amt_yi": float(amt) / 1e8 if amt not in (None, "-") else 0.0,
                })
        except Exception:
            continue
    boards.sort(key=lambda x: x["pct"], reverse=True)
    return boards


def fetch_board_constituents(bk_code: str, pz: int = 30) -> list[dict[str, Any]]:
    """拉取异动板块内部涨幅前排成分股。"""
    try:
        data = _fetch_json(EM_CLIST_URL.format(pz=pz, fs=f"b:{bk_code}+f:!50"))
        diff = (data.get("data") or {}).get("diff") or []
    except Exception:
        return []
    stocks = []
    for item in diff:
        code = str(item.get("f12") or "")
        name = str(item.get("f14") or "")
        if not code or not name or "ST" in name.upper():
            continue
        # 仅保留沪深 A 股（过滤北交所 8/4/9 开头）
        if not code.startswith(("00", "30", "60", "68")):
            continue
        price, pct, amt = item.get("f2"), item.get("f3"), item.get("f6")
        if any(v in (None, "-") for v in (price, pct, amt)):
            continue
        hi, lo, op = item.get("f15"), item.get("f16"), item.get("f17")
        p_f = float(price)
        hi_f = float(hi) if hi not in (None, "-") else p_f
        lo_f = float(lo) if lo not in (None, "-") else p_f
        op_f = float(op) if op not in (None, "-") else p_f
        # 用 (开+高+低+现)/4 近似日内重心，检验现价是否承接在重心上方
        mid_proxy = (op_f + hi_f + lo_f + p_f) / 4.0
        stocks.append({
            "code": code,
            "name": name,
            "price": p_f,
            "pct": float(pct),
            "amt_yi": float(amt) / 1e8,
            "above_mid": p_f >= mid_proxy * 0.998,
        })
    stocks.sort(key=lambda x: x["pct"], reverse=True)
    return stocks


def detect_sector_anomalies(
    boards: list[dict[str, Any]],
    prev_pct_map: dict[str, float],
    min_pct: float = 2.2,
    min_delta: float = 0.8,
    strong_pct: float = 3.2,
) -> list[dict[str, Any]]:
    """纯函数：识别急拉或强势突破的异动板块（便于离线单测）。"""
    hits = []
    for b in boards:
        code = b["code"]
        pct = float(b["pct"])
        prev = prev_pct_map.get(code)
        delta = (pct - prev) if prev is not None else 0.0
        if (pct >= min_pct and delta >= min_delta) or (prev is not None and prev < strong_pct and pct >= strong_pct):
            item = dict(b)
            item["delta"] = round(delta, 2)
            hits.append(item)
    hits.sort(key=lambda x: (x["delta"], x["pct"]), reverse=True)
    return hits


def pick_board_leaders(
    constituents: list[dict[str, Any]],
    low_pos_map: dict[str, float],
    max_picks: int = 2,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """两层选股：1 只板块风向标（防追高定锚）+ 最多 2 只低位非追高领涨龙。"""
    if not constituents:
        return None, []
    benchmark = constituents[0]
    candidates = []
    for s in constituents:
        if s["code"] == benchmark["code"] and s["pct"] > 5.5:
            continue
        if not (1.5 <= s["pct"] <= 5.5):
            continue
        if s["amt_yi"] < 1.5 or not s.get("above_mid", True):
            continue
        # 若本地有 MA55 低位白名单则严格卡 dist_ma55 <= +12%
        if low_pos_map and s["code"] not in low_pos_map:
            continue
        item = dict(s)
        item["dist_ma55"] = low_pos_map.get(s["code"])
        candidates.append(item)
    candidates.sort(key=lambda x: (x["amt_yi"] >= 3.0, x["pct"]), reverse=True)
    return benchmark, candidates[:max_picks]


def format_sector_alert(
    board: dict[str, Any],
    benchmark: dict[str, Any] | None,
    picks: list[dict[str, Any]],
    sent_note: str = "",
) -> tuple[str, str]:
    """生成一眼看清的板块异动微信卡片。"""
    delta_txt = f"（短线急拉 {board['delta']:+.2f}%）" if board.get("delta", 0) > 0 else ""
    title = f"【板块异动】{board['name']} {board['pct']:+.2f}%"
    lines = [
        f"**{board['type']}板块**：**{board['name']}** {board['pct']:+.2f}%{delta_txt}｜成交 {board['amt_yi']:.1f}亿",
    ]
    if benchmark:
        lines.append(
            f"\n**板块风向标（仅作情绪定锚，勿追高）**\n"
            f"- {benchmark['name']}（{benchmark['code']}）：{benchmark['pct']:+.2f}%｜额 {benchmark['amt_yi']:.1f}亿"
        )
    if picks:
        lines.append("\n**板块内非追高领涨龙（MA55低位 + 均价上方 + 额>=1.5亿）**")
        for s in picks:
            d_txt = f"｜距MA55 {s['dist_ma55']:+.1f}%" if s.get("dist_ma55") is not None else ""
            lines.append(
                f"- **{s['name']}**（{s['code']}）：现价 {s['price']:.2f}（{s['pct']:+.2f}%）｜额 {s['amt_yi']:.1f}亿{d_txt}"
            )
    else:
        lines.append("\n**板块内非追高领涨龙**：暂无同时满足低位与承接条件的标的，建议观望不追高。")
    if sent_note:
        lines.append(sent_note.strip())
    return title, "\n".join(lines)
