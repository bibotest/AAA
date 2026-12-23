#!/usr/bin/env python3
"""V3.9.4 全市场动态强势股雷达（雷达 5：不写死固定票池，实时扫描全 A 股三类强势信号）。

三类高价值通道：
  1) 弱市逆势核心（COUNTER_TREND）：大盘偏弱/绿盘时，成交额 >= 8 亿、稳站分时均线上方的逆势领涨活口；
  2) 盘中放量急拉点火（IGNITION）：5 分钟涨速 >= +3.0%、成交额 >= 3 亿且未封死的放量点火标的；
  3) 连板/主线风向标（LBC_BENCHMARK）：基于全市场实时涨停池提取 2 板及以上高辨识度龙头（聚合播报，不逐条刷屏）。
"""
from __future__ import annotations

import json
import ssl
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

import certifi

BJ_TZ = timezone(timedelta(hours=8))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
SSL_CTX = ssl.create_default_context(cafile=certifi.where())

# 全沪深 A 股（主板 + 创业板 + 科创板，天然不含北交所）
ALL_A_FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23"
EM_RANK_URL = (
    "https://push2.eastmoney.com/api/qt/clist/get"
    "?pn=1&pz={pz}&po=1&np=1&fltt=2&invt=2&fid={fid}&fs=" + ALL_A_FS
    + "&fields=f12,f14,f2,f3,f5,f6,f8,f11,f15,f16,f17,f18,f100"
)


def _fetch_json(url: str, timeout: int = 8) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"},
    )
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val in (None, "", "-"):
        return default
    try:
        return float(val)
    except Exception:
        return default


def _parse_em_stock(item: dict[str, Any]) -> dict[str, Any] | None:
    code = str(item.get("f12") or "").strip()
    name = str(item.get("f14") or "").strip()
    if not code or not name:
        return None
    up_name = name.upper()
    if "ST" in up_name or up_name.startswith(("N", "C")) or "退" in name:
        return None
    if not code.startswith(("00", "30", "60", "68")):
        return None

    price = _safe_float(item.get("f2"))
    pct = _safe_float(item.get("f3"), -999.0)
    vol_hand = _safe_float(item.get("f5"))
    amt = _safe_float(item.get("f6"))
    turnover = _safe_float(item.get("f8"))
    speed_5m = _safe_float(item.get("f11"))
    hi = _safe_float(item.get("f15"), price)
    lo = _safe_float(item.get("f16"), price)
    op = _safe_float(item.get("f17"), price)
    prev_c = _safe_float(item.get("f18"))
    industry = str(item.get("f100") or "").strip()
    if price <= 0 or pct <= -900:
        return None

    # 过滤一字无量涨停（最高 == 最低 且开盘即封死）
    is_one_word = (hi > 0 and lo > 0 and abs(hi - lo) <= 1e-4 and pct >= 9.5)
    # 估算分时均价：优先用成交额/(成交量*100)，异常时退化为 (开+高+低+现)/4
    vwap = (amt / (vol_hand * 100.0)) if (vol_hand > 0 and amt > 0) else 0.0
    if vwap <= 0 or not (lo * 0.95 <= vwap <= hi * 1.05):
        vwap = (op + hi + lo + price) / 4.0
    vwap_dev = ((price / vwap - 1.0) * 100.0) if vwap > 0 else 0.0
    is_20cm = code.startswith(("30", "68"))
    tx_code = ("sh" if code.startswith(("6", "5")) else "sz") + code

    return {
        "code": code,
        "tx_code": tx_code,
        "name": name,
        "price": price,
        "pct": pct,
        "amt_yi": amt / 1e8,
        "turnover": turnover,
        "speed_5m": speed_5m,
        "high": hi,
        "low": lo,
        "open": op,
        "prev_close": prev_c,
        "vwap": vwap,
        "vwap_dev": vwap_dev,
        "above_vwap": price >= vwap * 0.998,
        "is_one_word": is_one_word,
        "is_20cm": is_20cm,
        "industry": industry or "其他",
    }


def fetch_market_rank_snapshot(pz_gain: int = 80, pz_speed: int = 50) -> dict[str, list[dict[str, Any]]]:
    """实时拉取全 A 股涨幅前排与 5 分钟涨速前排，返回 {'gainers': [...], 'speeders': [...]}。"""
    gainers: list[dict[str, Any]] = []
    speeders: list[dict[str, Any]] = []
    for key, fid, pz in (("gainers", "f3", pz_gain), ("speeders", "f11", pz_speed)):
        try:
            payload = _fetch_json(EM_RANK_URL.format(pz=pz, fid=fid))
            diff = (payload.get("data") or {}).get("diff") or []
            parsed = [s for it in diff if (s := _parse_em_stock(it)) is not None]
            if key == "gainers":
                gainers = parsed
            else:
                speeders = parsed
        except Exception:
            continue
    return {"gainers": gainers, "speeders": speeders}


def detect_global_strong_signals(
    rank_snap: dict[str, list[dict[str, Any]]],
    *,
    market_weak: bool = False,
    seen_codes: set[str] | None = None,
    exclude_codes: set[str] | None = None,
    max_counter: int = 3,
    max_ignition: int = 3,
) -> dict[str, list[dict[str, Any]]]:
    """从全市场快照中动态筛选：
    1) counter_trend: 弱市逆势核心 / 大成交容量活口
    2) ignition: 5 分钟放量急拉点火（未封死）
    """
    seen = seen_codes or set()
    excluded = exclude_codes or set()
    counter_hits: list[dict[str, Any]] = []
    ignition_hits: list[dict[str, Any]] = []

    # 1. 弱市逆势核心（若大盘偏弱，门槛成交额 >= 8 亿；若大盘不弱，仅报 >= 18 亿的大容量主线核心）
    min_amt_ct = 8.0 if market_weak else 18.0
    for s in rank_snap.get("gainers") or []:
        if s["is_one_word"] or s["code"] in seen or s["tx_code"] in excluded:
            continue
        max_pct = 13.5 if s["is_20cm"] else 8.8
        if (
            s["amt_yi"] >= min_amt_ct
            and (4.0 <= s["pct"] <= max_pct)
            and (5.0 <= s["turnover"] <= 28.0)
            and s["above_vwap"]
            and (s["price"] >= s["high"] * 0.975)
        ):
            counter_hits.append(s)
    counter_hits.sort(key=lambda x: (x["amt_yi"], x["pct"]), reverse=True)

    # 2. 盘中 5 分钟放量急拉点火（未封死、留有观察窗口）
    picked_ct = {s["code"] for s in counter_hits[:max_counter]}
    for s in rank_snap.get("speeders") or []:
        if s["is_one_word"] or s["code"] in seen or s["code"] in picked_ct or s["tx_code"] in excluded:
            continue
        max_pct = 12.5 if s["is_20cm"] else 7.8
        if (
            s["speed_5m"] >= 3.0
            and (3.0 <= s["pct"] <= max_pct)
            and s["amt_yi"] >= 3.0
            and s["above_vwap"]
            and (s["turnover"] <= 30.0)
        ):
            ignition_hits.append(s)
    ignition_hits.sort(key=lambda x: (x["speed_5m"], x["amt_yi"]), reverse=True)

    return {
        "counter_trend": counter_hits[:max_counter],
        "ignition": ignition_hits[:max_ignition],
    }


def fetch_lbc_benchmark_leaders(date_ymd: str | None = None, min_lbc: int = 2, max_items: int = 5) -> list[dict[str, Any]]:
    """拉取全市场当日连板风向标（>= min_lbc 板的涨停核心，按连板高度 + 封单额排序）。"""
    try:
        from aaa_core.sentiment_pool import _fetch_em_pool, _fmt_hhmm
    except Exception:
        return []
    ymd = date_ymd or datetime.now(BJ_TZ).strftime("%Y%m%d")
    try:
        pool = _fetch_em_pool("getTopicZTPool", ymd, pagesize=200)
    except Exception:
        return []

    leaders: list[dict[str, Any]] = []
    for item in pool:
        code = str(item.get("c") or "").strip()
        name = str(item.get("n") or "").strip()
        if not code or not name or "ST" in name.upper():
            continue
        lbc = int(item.get("lbc") or 1)
        if lbc < min_lbc:
            continue
        amt_yi = _safe_float(item.get("amount")) / 1e8
        fund_yi = _safe_float(item.get("fund")) / 1e8
        leaders.append({
            "code": code,
            "name": name,
            "lbc": lbc,
            "industry": str(item.get("hybk") or "其他"),
            "amt_yi": amt_yi,
            "fund_yi": fund_yi,
            "first_zt": _fmt_hhmm(item.get("fbt")),
            "zbc": int(item.get("zbc") or 0),
        })
    leaders.sort(key=lambda x: (x["lbc"], x["fund_yi"], x["amt_yi"]), reverse=True)
    return leaders[:max_items]


def format_global_strong_alert(
    signals: dict[str, list[dict[str, Any]]],
    *,
    market_weak: bool = False,
    sent_note: str = "",
) -> tuple[str, str] | None:
    """将全市场强势股命中结果格式化为紧凑微信 Markdown。"""
    ct = signals.get("counter_trend") or []
    ig = signals.get("ignition") or []
    if not ct and not ig:
        return None

    head_names = "、".join(s["name"] for s in (ct + ig)[:3])
    tag = "弱市活口" if (market_weak and ct) else "全市场异动"
    title = f"【全局强势股·{tag}】{head_names}"
    lines: list[str] = []
    if ct:
        lbl = "弱市逆势核心（大成交活口）" if market_weak else "大容量主线核心"
        lines.append(f"**{lbl}**")
        for s in ct:
            lines.append(
                f"- **{s['name']}**（{s['code']}｜{s['industry']}）：现价 **{s['price']:.2f}**（**{s['pct']:+.2f}%**）"
                f"｜额 {s['amt_yi']:.1f}亿｜换手 {s['turnover']:.1f}%｜均价偏离 {s['vwap_dev']:+.2f}%"
            )
    if ig:
        lines.append("**盘中放量急拉点火（5m 涨速前排）**")
        for s in ig:
            lines.append(
                f"- **{s['name']}**（{s['code']}｜{s['industry']}）：现价 **{s['price']:.2f}**（**{s['pct']:+.2f}%**｜5m **{s['speed_5m']:+.2f}%**）"
                f"｜额 {s['amt_yi']:.1f}亿｜换手 {s['turnover']:.1f}%"
            )
    lines.append("\n> 纪律提示：全局雷达仅作主线强弱观察与低吸映射参考，高位直线拉升勿盲目追高。" + (f"{sent_note}" if sent_note else ""))
    return title, "\n".join(lines)


def format_lbc_benchmark_alert(leaders: list[dict[str, Any]], sent_note: str = "") -> tuple[str, str] | None:
    """格式化全市场连板风向标聚合播报。"""
    if not leaders:
        return None
    top = leaders[0]
    title = f"【连板风向标】最高{top['lbc']}板·{top['name']}等{len(leaders)}只"
    lines = ["**全市场高辨识度连板梯队（仅作主线情绪定锚，勿无脑接力）**"]
    for it in leaders:
        zb_txt = f"炸{it['zbc']}次" if it["zbc"] > 0 else "回封稳/零炸"
        lines.append(
            f"- **{it['lbc']}板 · {it['name']}**（{it['code']}｜{it['industry']}）：首封 {it['first_zt']}｜封单 {it['fund_yi']:.2f}亿｜额 {it['amt_yi']:.1f}亿（{zb_txt}）"
        )
    if sent_note:
        lines.append(f"\n> {sent_note.strip()}")
    return title, "\n".join(lines)
