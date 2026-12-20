#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sqlite3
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


def _fmt_iso_date(date_ymd: str) -> str:
    s = date_ymd.replace("-", "")[:8]
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if len(s) == 8 else date_ymd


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


def _infer_snapshot_type(date_ymd: str, now_bj: datetime) -> str:
    today_ymd = now_bj.strftime("%Y%m%d")
    if date_ymd < today_ymd:
        return "POST_CLOSE"
    if date_ymd == today_ymd and (now_bj.hour * 100 + now_bj.minute) >= 1500:
        return "POST_CLOSE"
    return "INTRADAY"


def _ensure_sentiment_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS market_sentiment_daily (
            trade_date TEXT NOT NULL,
            snapshot_type TEXT NOT NULL,
            collected_at TEXT NOT NULL,
            zt_count INTEGER NOT NULL,
            zb_count INTEGER NOT NULL,
            dt_count INTEGER NOT NULL,
            seal_rate REAL NOT NULL,
            max_lbc INTEGER NOT NULL,
            hot_industries TEXT NOT NULL,
            relay_status TEXT NOT NULL,
            summary_line TEXT NOT NULL,
            PRIMARY KEY (trade_date, snapshot_type)
        )
        """
    )


def save_sentiment_snapshot(result: dict, db_path: str | None = None, snapshot_type: str | None = None) -> bool:
    """将有效短线情绪快照落盘到 SQLite（按 trade_date + snapshot_type 区分盘中与盘后）。"""
    if not db_path or not result.get("available"):
        return False
    snap_type = snapshot_type or result.get("snapshot_type") or "POST_CLOSE"
    trade_date = _fmt_iso_date(str(result.get("date") or ""))
    collected_at = str(result.get("collected_at") or datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"))
    hot_json = json.dumps(result.get("hot_industries") or [], ensure_ascii=False)
    try:
        conn = sqlite3.connect(db_path)
        try:
            _ensure_sentiment_table(conn)
            conn.execute(
                """
                INSERT OR REPLACE INTO market_sentiment_daily (
                    trade_date, snapshot_type, collected_at,
                    zt_count, zb_count, dt_count, seal_rate, max_lbc,
                    hot_industries, relay_status, summary_line
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trade_date,
                    snap_type,
                    collected_at,
                    int(result.get("zt_count", 0)),
                    int(result.get("zb_count", 0)),
                    int(result.get("dt_count", 0)),
                    float(result.get("seal_rate", 0.0)),
                    int(result.get("max_lbc", 0)),
                    hot_json,
                    str(result.get("relay_status", "UNKNOWN")),
                    str(result.get("summary_line", "")),
                ),
            )
            conn.commit()
            return True
        finally:
            conn.close()
    except Exception as exc:
        print(f"[情绪落盘跳过] {exc}", flush=True)
        return False


def load_saved_sentiment(db_path: str | None, trade_date: str | None = None) -> dict | None:
    """从 SQLite 读取已落盘的收盘情绪快照（优先指定日期，否则取最近一条 POST_CLOSE）。"""
    if not db_path or not os.path.exists(db_path):
        return None
    try:
        conn = sqlite3.connect(db_path)
        try:
            exists = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='market_sentiment_daily'"
            ).fetchone()
            if not exists:
                return None
            if trade_date:
                iso = _fmt_iso_date(trade_date)
                row = conn.execute(
                    """
                    SELECT trade_date, snapshot_type, collected_at, zt_count, zb_count, dt_count,
                           seal_rate, max_lbc, hot_industries, relay_status, summary_line
                    FROM market_sentiment_daily
                    WHERE trade_date = ?
                    ORDER BY CASE snapshot_type WHEN 'POST_CLOSE' THEN 0 ELSE 1 END, collected_at DESC
                    LIMIT 1
                    """,
                    (iso,),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT trade_date, snapshot_type, collected_at, zt_count, zb_count, dt_count,
                           seal_rate, max_lbc, hot_industries, relay_status, summary_line
                    FROM market_sentiment_daily
                    ORDER BY trade_date DESC, CASE snapshot_type WHEN 'POST_CLOSE' THEN 0 ELSE 1 END, collected_at DESC
                    LIMIT 1
                    """
                ).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        try:
            hot_inds = json.loads(row[8]) if row[8] else []
        except Exception:
            hot_inds = []
        relay_status = str(row[9] or "UNKNOWN")
        return {
            "available": True,
            "from_db": True,
            "date": str(row[0]).replace("-", ""),
            "trade_date": str(row[0]),
            "snapshot_type": str(row[1]),
            "collected_at": str(row[2]),
            "zt_count": int(row[3]),
            "zb_count": int(row[4]),
            "dt_count": int(row[5]),
            "seal_rate": round(float(row[6]), 1),
            "max_lbc": int(row[7]),
            "hot_industries": hot_inds,
            "relay_status": relay_status,
            "relay_friendly": relay_status == "FRIENDLY",
            "zt_map": {},
            "summary_line": str(row[10]),
        }
    except Exception:
        return None


def fetch_market_sentiment(
    trade_date: str | None = None,
    cache_ttl: int = 180,
    persist: bool = False,
    db_path: str | None = None,
    fallback_db: bool = False,
) -> dict:
    """
    拉取东方财富涨停池/炸板池/跌停池，返回全市场短线情绪与涨停盘口明细。
    三态门控：relay_status ∈ {'FRIENDLY', 'UNFRIENDLY', 'UNKNOWN'}。
    """
    now_bj = datetime.now(BJ_TZ)
    if trade_date:
        date_ymd = trade_date.replace("-", "")[:8]
    else:
        date_ymd = now_bj.strftime("%Y%m%d")

    now_ts = time.time()
    cached = _CACHE.get(date_ymd)
    if cached and (now_ts - cached[0]) < cache_ttl:
        res = cached[1]
        if persist and db_path and res.get("available"):
            save_sentiment_snapshot(res, db_path=db_path)
        return res

    empty = {
        "available": False,
        "from_db": False,
        "date": date_ymd,
        "trade_date": _fmt_iso_date(date_ymd),
        "snapshot_type": _infer_snapshot_type(date_ymd, now_bj),
        "collected_at": now_bj.strftime("%Y-%m-%d %H:%M:%S"),
        "zt_count": 0,
        "zb_count": 0,
        "dt_count": 0,
        "seal_rate": 0.0,
        "max_lbc": 0,
        "hot_industries": [],
        "relay_status": "UNKNOWN",
        "relay_friendly": False,
        "zt_map": {},
        "summary_line": "短线情绪数据暂不可用（UNKNOWN）",
    }

    try:
        zt_pool = _fetch_em_pool("getTopicZTPool", date_ymd)
        zb_pool = _fetch_em_pool("getTopicZBPool", date_ymd)
        dt_pool = _fetch_em_pool("getTopicDTPool", date_ymd)
    except Exception as exc:
        print(f"[情绪池拉取跳过] {exc}", flush=True)
        if fallback_db and db_path:
            saved = load_saved_sentiment(db_path, trade_date=date_ymd) or load_saved_sentiment(db_path)
            if saved:
                return saved
        return empty

    zt_count, zb_count, dt_count = len(zt_pool), len(zb_pool), len(dt_pool)
    if zt_count == 0 and zb_count == 0 and dt_count == 0:
        if fallback_db and db_path:
            saved = load_saved_sentiment(db_path, trade_date=date_ymd) or load_saved_sentiment(db_path)
            if saved:
                return saved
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
    relay_status = "FRIENDLY" if seal_rate >= 60.0 else "UNFRIENDLY"
    hot_txt = "、".join(f"{ind}({cnt})" for ind, cnt in ind_counter.most_common(3)) or "分散"
    summary_line = (
        f"涨停 {zt_count} / 炸板 {zb_count} / 跌停 {dt_count}｜"
        f"封板率 {seal_rate:.1f}%（{relay_status}）｜最高 {max_lbc} 板｜主攻：{hot_txt}"
    )

    result = {
        "available": True,
        "from_db": False,
        "date": date_ymd,
        "trade_date": _fmt_iso_date(date_ymd),
        "snapshot_type": _infer_snapshot_type(date_ymd, now_bj),
        "collected_at": now_bj.strftime("%Y-%m-%d %H:%M:%S"),
        "zt_count": zt_count,
        "zb_count": zb_count,
        "dt_count": dt_count,
        "seal_rate": round(seal_rate, 1),
        "max_lbc": max_lbc,
        "hot_industries": hot_industries,
        "relay_status": relay_status,
        "relay_friendly": relay_status == "FRIENDLY",
        "zt_map": zt_map,
        "summary_line": summary_line,
    }
    _CACHE[date_ymd] = (now_ts, result)
    if persist and db_path:
        save_sentiment_snapshot(result, db_path=db_path)
    return result
