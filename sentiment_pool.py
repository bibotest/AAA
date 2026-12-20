#!/usr/bin/env python3
from __future__ import annotations

import json
import ssl
import time
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone

import certifi

BJ_TZ = timezone(timedelta(hours=8))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
SSL_CTX = ssl.create_default_context(cafile=certifi.where())
EM_UT = "7eea3edcaed734bea9cbfc24409ed989"

_CACHE: dict[str, tuple[float, dict]] = {}


def _fmt_hhmm(raw: int | str | None) -> str:
    if raw is None:
        return "--:--"
    s = str(raw).zfill(6)
    return f"{s[:2]}:{s[2:4]}" if len(s) >= 4 else "--:--"


def _fetch_em_pool(endpoint: str, date_ymd: str, pagesize: int = 300) -> list[dict]:
    url = (
        f"https://push2ex.eastmoney.com/{endpoint}"
        f"?ut={EM_UT}&dpt=wz.ztzt&Pageindex=0&pagesize={pagesize}&sort=fbt:asc&date={date_ymd}"
    )
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"})
    with urllib.request.urlopen(req, timeout=8, context=SSL_CTX) as r:
        payload = json.loads(r.read().decode("utf-8"))
    data = payload.get("data") or {}
    return list(data.get("pool") or [])


def _estimate_inflow_yi(amount_yi: float, pct: float) -> float:
    """保留追踪墙的净流入(估)口径，仅用于展示，不参与任何策略打分或过滤。"""
    ratio = max(-0.35, min(0.35, (pct / 10.0) * 0.22))
    return round(amount_yi * ratio, 2)


def fetch_market_sentiment(trade_date: str | None = None, cache_ttl: int = 180) -> dict:
    """
    拉取东方财富涨停池/炸板池/跌停池，返回全市场短线情绪与涨停盘口明细。
    trade_date: 'YYYY-MM-DD' 或 'YYYYMMDD'，为空时默认当日北京时间。
    """
    if trade_date:
        date_ymd = trade_date.replace("-", "")[:8]
    else:
        date_ymd = datetime.now(BJ_TZ).strftime("%Y%m%d")

    now_ts = time.time()
    cached = _CACHE.get(date_ymd)
    if cached and (now_ts - cached[0]) < cache_ttl:
        return cached[1]

    empty = {
        "available": False,
        "date": date_ymd,
        "zt_count": 0,
        "zb_count": 0,
        "dt_count": 0,
        "seal_rate": 0.0,
        "max_lbc": 0,
        "hot_industries": [],
        "relay_friendly": True,
        "zt_map": {},
        "summary_line": "短线情绪数据暂不可用",
    }

    try:
        zt_pool = _fetch_em_pool("getTopicZTPool", date_ymd)
        zb_pool = _fetch_em_pool("getTopicZBPool", date_ymd)
        dt_pool = _fetch_em_pool("getTopicDTPool", date_ymd)
    except Exception as exc:
        print(f"[情绪池拉取跳过] {exc}", flush=True)
        return empty

    zt_count, zb_count, dt_count = len(zt_pool), len(zb_pool), len(dt_pool)
    if zt_count == 0 and zb_count == 0 and dt_count == 0:
        return empty

    denom = zt_count + zb_count
    seal_rate = (zt_count / denom * 100.0) if denom > 0 else 0.0
    max_lbc = 0
    ind_counter: Counter[str] = Counter()
    zt_map: dict[str, dict] = {}

    for item in zt_pool:
        code6 = str(item.get("c") or "").zfill(6)
        if not code6:
            continue
        lbc = int(item.get("lbc") or 1)
        fbt_raw = int(item.get("fbt") or 150000)
        zbc = int(item.get("zbc") or 0)
        fund_yi = float(item.get("fund") or 0.0) / 1e8
        amt_yi = float(item.get("amount") or 0.0) / 1e8
        pct = float(item.get("zdp") or 0.0)
        hybk = str(item.get("hybk") or "").strip()

        max_lbc = max(max_lbc, lbc)
        if hybk:
            ind_counter[hybk] += 1

        zt_map[code6] = {
            "fbt_raw": fbt_raw,
            "fbt": _fmt_hhmm(fbt_raw),
            "zbc": zbc,
            "fund_yi": round(fund_yi, 2),
            "lbc": lbc,
            "hybk": hybk,
            "est_inflow_yi": _estimate_inflow_yi(amt_yi, pct),  # 仅展示，不参与打分
        }

    hot_industries = [ind for ind, _ in ind_counter.most_common(3)]
    relay_friendly = seal_rate >= 60.0
    hot_txt = "、".join(f"{ind}({cnt})" for ind, cnt in ind_counter.most_common(3)) or "分散"
    summary_line = (
        f"涨停 {zt_count} / 炸板 {zb_count} / 跌停 {dt_count}｜"
        f"封板率 {seal_rate:.1f}%｜最高 {max_lbc} 板｜主攻：{hot_txt}"
    )

    result = {
        "available": True,
        "date": date_ymd,
        "zt_count": zt_count,
        "zb_count": zb_count,
        "dt_count": dt_count,
        "seal_rate": round(seal_rate, 1),
        "max_lbc": max_lbc,
        "hot_industries": hot_industries,
        "relay_friendly": relay_friendly,
        "zt_map": zt_map,
        "summary_line": summary_line,
    }
    _CACHE[date_ymd] = (now_ts, result)
    return result
