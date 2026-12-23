#!/usr/bin/env python3
"""
V4.0 热点轮动日历 & 多源发酵雷达核心引擎（纯标准库 + certifi，零额外依赖）。

功能：
  1) 东方财富概念板块每日综合排名抓取 + 近 20 日历史一键回补（写入 ashare_20y.db）
  2) 板块成分股与用户持仓/池哥哥池/观察池映射（自动高亮相关板块）
  3) 多源情报采集：财联社 + 海外半导体/AI 原生 RSS + 预留 X List RSS（支持本地代理与优雅降级，金十默认关闭）
  4) 事件聚类与升温计算：按主题/实体聚类，计算独立报道数、Δ1h 增量、综合热度与持仓关联
"""
from __future__ import annotations

import concurrent.futures
import email.utils
import hashlib
import html
import json
import os
import re
import sqlite3
import ssl
import time
import urllib.request
import xml.etree.ElementTree as ET
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any

import certifi

from aaa_core.paths import ROOT

try:
    from aaa_core.market_radars import _fetch_cls_raw, _fetch_jin10_raw, classify_news_impact
except Exception:
    _fetch_cls_raw = None
    _fetch_jin10_raw = None
    classify_news_impact = None

try:
    from aaa_core.sector_radar import NOISE_BOARD_KEYWORDS as _BASE_NOISE_KEYWORDS
except Exception:
    _BASE_NOISE_KEYWORDS = (
        "昨日", "连板", "涨停", "融资", "融券", "深股通", "沪股通", "富时", "标普",
        "MSCI", "机构重仓", "基金重仓", "证金", "汇金", "中证", "上证", "深证",
        "创业板综", "科创板", "百元股", "破净", "高股息", "低价股", "次新", "ST",
    )

try:
    import requests as _requests  # type: ignore
except Exception:
    _requests = None

BJ_TZ = timezone(timedelta(hours=8))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
SSL_CTX = ssl.create_default_context(cafile=certifi.where())

EM_CLIST_HOSTS = ("82.push2.eastmoney.com", "80.push2.eastmoney.com", "push2.eastmoney.com")
EM_HIS_HOSTS = ("push2his.eastmoney.com", "82.push2his.eastmoney.com")
EM_UT = "bd1d9ddb04089700cf9c27f6f7426281"

EM_CONCEPT_LIST_PATH = (
    "/api/qt/clist/get"
    "?pn={pn}&pz={pz}&po=1&np=1&ut=" + EM_UT + "&fltt=2&invt=2&fid=f3&fs={fs}"
    "&fields=f12,f14,f2,f3,f6,f8,f104,f105,f128,f136,f140"
)
EM_CONCEPT_KLINE_PATH = (
    "/api/qt/stock/kline/get"
    "?secid=90.{code}&fields1=f1,f2,f3,f4,f5,f6"
    "&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
    "&klt=101&fqt=1&end=20500101&lmt={lmt}"
)
EM_CONCEPT_CONS_PATH = (
    "/api/qt/clist/get"
    "?pn=1&pz={pz}&po=1&np=1&ut=" + EM_UT + "&fltt=2&invt=2&fid=f3&fs=b:{code}+f:!50"
    "&fields=f12,f14,f3"
)
EM_FAST_NEWS_URL = (
    "https://np-listapi.eastmoney.com/comm/web/getFastNewsList"
    "?client=web&biz=web_724&fastColumn=102&sortEnd=&pageSize={pz}&req_trace={trace}"
)
SINA_724_URL = (
    "https://zhibo.sina.com.cn/api/zhibo/feed"
    "?page=1&page_size={pz}&zhibo_id=152&tag_id=0&dire=f&dpc=1&pagesize={pz}"
)

BASE_DIR = str(ROOT)
DEFAULT_CONFIG_PATH = os.path.join(BASE_DIR, "radar_sources.json")


def load_radar_config(config_path: str = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    if not os.path.exists(config_path):
        return {
            "proxy": "",
            "eastmoney_sector": {"enabled": True, "top_n_backfill": 80, "display_rows": 25, "backfill_days": 20},
            "domestic_news": {"cls": True, "em_724": True, "sina_724": True, "jin10": False, "cls_limit": 40},
            "rss_feeds": [],
            "x_list_feeds": [],
            "topic_rules": [],
        }
    with open(config_path, "r", encoding="utf-8") as f:
        return json.load(f)


def _build_opener(proxy: str = "") -> urllib.request.OpenerDirector:
    handlers: list[Any] = [urllib.request.HTTPSHandler(context=SSL_CTX)]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    else:
        handlers.insert(0, urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def _http_get_bytes(
    url: str,
    *,
    timeout: int = 12,
    proxy: str = "",
    referer: str = "",
    retries: int = 2,
) -> bytes:
    headers = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Connection": "close",
    }
    if referer:
        headers["Referer"] = referer
    last_exc: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            if _requests is not None:
                with _requests.Session() as sess:
                    sess.trust_env = bool(proxy)
                    proxies = {"http": proxy, "https": proxy} if proxy else None
                    resp = sess.get(url, headers=headers, timeout=timeout, proxies=proxies, verify=certifi.where())
                    resp.raise_for_status()
                    return resp.content
            req = urllib.request.Request(url, headers=headers)
            opener = _build_opener(proxy)
            with opener.open(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < retries:
                time.sleep(0.35 * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def _fetch_em_json(path: str, hosts: tuple[str, ...], timeout: float = 4.0) -> dict[str, Any]:
    headers = {
        "User-Agent": UA,
        "Referer": "https://quote.eastmoney.com/",
        "Accept": "application/json, text/plain, */*",
        "Connection": "close",
    }
    last_exc: Exception | None = None
    for host in hosts:
        url = f"https://{host}{path}"
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
                raw = resp.read()
            text = raw.decode("utf-8", errors="ignore").strip()
            if not text:
                continue
            payload = json.loads(text)
            if isinstance(payload, dict) and payload.get("data") is not None:
                return payload
        except Exception as exc:
            last_exc = exc
            continue
    if last_exc is not None:
        raise last_exc
    return {}


def init_radar_tables(db_path: str) -> None:
    """在 ashare_20y.db 中初始化 V4.0 所需表（绝不修改既有行情表）。"""
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sector_rank_daily (
                trade_date TEXT NOT NULL,
                board_code TEXT NOT NULL,
                board_name TEXT NOT NULL,
                pct REAL NOT NULL DEFAULT 0.0,
                amt_yi REAL NOT NULL DEFAULT 0.0,
                up_count INTEGER NOT NULL DEFAULT 0,
                down_count INTEGER NOT NULL DEFAULT 0,
                score REAL NOT NULL DEFAULT 0.0,
                rank INTEGER NOT NULL DEFAULT 999,
                top_stock TEXT NOT NULL DEFAULT '',
                top_stock_pct REAL NOT NULL DEFAULT 0.0,
                updated_at TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (trade_date, board_code)
            );
            CREATE INDEX IF NOT EXISTS idx_sector_rank_date ON sector_rank_daily(trade_date, rank);

            CREATE TABLE IF NOT EXISTS sector_holdings_map (
                board_code TEXT PRIMARY KEY,
                board_name TEXT NOT NULL,
                matched_symbols TEXT NOT NULL DEFAULT '[]',
                updated_at TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS radar_news_items (
                item_hash TEXT PRIMARY KEY,
                source_name TEXT NOT NULL,
                source_type TEXT NOT NULL,
                category TEXT NOT NULL,
                title TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL DEFAULT '',
                pub_ts INTEGER NOT NULL,
                first_seen_ts INTEGER NOT NULL,
                topic_tag TEXT NOT NULL DEFAULT '',
                impact_level TEXT NOT NULL DEFAULT '',
                impact_tag TEXT NOT NULL DEFAULT '',
                matched_holdings TEXT NOT NULL DEFAULT '[]'
            );
            CREATE INDEX IF NOT EXISTS idx_radar_news_pub ON radar_news_items(pub_ts DESC);
            """
        )
        conn.commit()


# ==============================================================================
# 1. 东方财富概念板块排名 & 近 20 日历史回补
# ==============================================================================

def _is_noise_board(name: str, extra_keywords: list[str] | tuple[str, ...] = ()) -> bool:
    kws = set(_BASE_NOISE_KEYWORDS) | set(extra_keywords or ())
    return any(k in name for k in kws)


def compute_composite_ranks(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    综合排名口径（贴合主线轮动）：
      - 60% 当日涨幅百分位 + 30% 当日成交额百分位 + 10% 上涨家数占比
    返回按综合得分降序排列并写入 rank (1..N) 和 score 的列表。
    """
    if not rows:
        return []
    n = len(rows)
    by_pct = sorted(range(n), key=lambda i: float(rows[i].get("pct", 0.0)))
    by_amt = sorted(range(n), key=lambda i: float(rows[i].get("amt_yi", 0.0)))
    pct_pos = {idx: (pos + 1) / n for pos, idx in enumerate(by_pct)}
    amt_pos = {idx: (pos + 1) / n for pos, idx in enumerate(by_amt)}

    enriched: list[dict[str, Any]] = []
    for i, r in enumerate(rows):
        up = int(r.get("up_count", 0) or 0)
        dn = int(r.get("down_count", 0) or 0)
        breadth = (up / (up + dn)) if (up + dn) > 0 else 0.5
        score = round(0.60 * pct_pos[i] + 0.30 * amt_pos[i] + 0.10 * breadth, 6)
        item = dict(r)
        item["score"] = score
        enriched.append(item)

    enriched.sort(key=lambda x: (x["score"], float(x.get("pct", 0.0)), float(x.get("amt_yi", 0.0))), reverse=True)
    for rank, item in enumerate(enriched, start=1):
        item["rank"] = rank
    return enriched


def _parse_em_board_diff(diff: list[dict[str, Any]], noise_keywords: list[str] | None = None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for it in diff:
        code = str(it.get("f12") or "").strip()
        name = str(it.get("f14") or "").strip()
        pct = it.get("f3")
        amt = it.get("f6")
        if not code or not name or pct in (None, "-"):
            continue
        if _is_noise_board(name, noise_keywords or ()):
            continue
        top_pct_raw = it.get("f136")
        out.append({
            "board_code": code,
            "board_name": name,
            "pct": float(pct),
            "amt_yi": round(float(amt) / 1e8, 2) if amt not in (None, "-") else 0.0,
            "up_count": int(it.get("f104") or 0) if it.get("f104") not in (None, "-") else 0,
            "down_count": int(it.get("f105") or 0) if it.get("f105") not in (None, "-") else 0,
            "top_stock": str(it.get("f128") or "").strip(),
            "top_stock_pct": float(top_pct_raw) if top_pct_raw not in (None, "-") else 0.0,
        })
    return out


# 核心主线板块种子表（当板块列表接口不可用时，直接走历史日线接口拉取真实官方名称与近20日日线）
SEED_EM_BOARD_CODES: tuple[str, ...] = (
    "BK0896", "BK0917", "BK0884", "BK1128", "BK1184", "BK1136", "BK0963", "BK1166",
    "BK1131", "BK1025", "BK0816", "BK0910", "BK1173", "BK1158", "BK0891", "BK0981",
    "BK1090", "BK1036", "BK1037", "BK1038", "BK1039", "BK1031", "BK1032", "BK1033",
    "BK0448", "BK0457", "BK0459", "BK0447", "BK0737", "BK0480", "BK0545", "BK0481",
    "BK0428", "BK0475", "BK0473", "BK0478", "BK0988", "BK0437", "BK0464", "BK0479",
    "BK0486", "BK0994", "BK1040", "BK0465", "BK0425", "BK0729", "BK0451", "BK0477",
    "BK0433", "BK0485", "BK0482", "BK0438", "BK0728", "BK0733", "BK0738", "BK0424",
    "BK0456", "BK0800", "BK0815", "BK0867", "BK0895", "BK0900", "BK0912", "BK0968",
)


def fetch_em_concept_boards(pz: int = 300, noise_keywords: list[str] | None = None, timeout: int = 4) -> list[dict[str, Any]]:
    """直连东方财富分页拉取概念板块榜单（快速探测，避免被列表接口拦截时长时间卡顿）。"""
    page_size = min(100, max(20, pz))
    pages = max(1, (pz + page_size - 1) // page_size)
    for fs in ("m:90+t:3+f:!50", "m:90+t:2+f:!50"):
        seen: dict[str, dict[str, Any]] = {}
        for pn in range(1, pages + 1):
            try:
                data = _fetch_em_json(
                    EM_CONCEPT_LIST_PATH.format(pn=pn, pz=page_size, fs=fs),
                    EM_CLIST_HOSTS,
                    timeout=timeout,
                )
                diff = (data.get("data") or {}).get("diff") or []
                if not diff:
                    break
                for item in _parse_em_board_diff(diff, noise_keywords):
                    seen[item["board_code"]] = item
                if len(diff) < page_size:
                    break
            except Exception:
                break
        if seen:
            return compute_composite_ranks(list(seen.values()))
    return []


def fetch_em_board_kline_with_meta(board_code: str, lmt: int = 25, timeout: int = 10) -> tuple[str, list[dict[str, Any]]]:
    """拉取单个东财板块的官方名称与近 lmt 个交易日日线（直连历史日线接口）。"""
    payload = _fetch_em_json(
        EM_CONCEPT_KLINE_PATH.format(code=board_code, lmt=lmt),
        EM_HIS_HOSTS,
        timeout=timeout,
    )
    dnode = payload.get("data") or {}
    bname = str(dnode.get("name") or "").strip()
    klines = dnode.get("klines") or []
    rows: list[dict[str, Any]] = []
    for line in klines:
        parts = str(line).split(",")
        if len(parts) < 9:
            continue
        try:
            rows.append({
                "trade_date": parts[0][:10],
                "amt_yi": round(float(parts[6]) / 1e8, 2),
                "pct": float(parts[8]),
            })
        except ValueError:
            continue
    return bname, rows


def fetch_em_board_kline(board_code: str, lmt: int = 25, timeout: int = 10) -> list[dict[str, Any]]:
    """拉取单个东财概念板块近 lmt 个交易日日线（date, pct, amt_yi）。"""
    _, rows = fetch_em_board_kline_with_meta(board_code, lmt=lmt, timeout=timeout)
    return rows


def fetch_em_board_constituents(board_code: str, pz: int = 80, timeout: int = 8) -> list[tuple[str, str]]:
    """拉取单个东财概念板块的成分股 [(6位代码, 名称), ...]。"""
    payload = _fetch_em_json(
        EM_CONCEPT_CONS_PATH.format(code=board_code, pz=pz),
        EM_CLIST_HOSTS,
        timeout=timeout,
    )
    diff = (payload.get("data") or {}).get("diff") or []
    res: list[tuple[str, str]] = []
    for it in diff:
        c = str(it.get("f12") or "").strip()
        n = str(it.get("f14") or "").strip()
        if c and n:
            res.append((c[:6], n))
    return res


def get_calendar_health(db_path: str) -> dict[str, Any]:
    """检查 SQLite 中板块日历天数、最新日期及近 24 小时新闻条数，用于自动补全。"""
    init_radar_tables(db_path)
    since_ts = int(time.time()) - 86400
    with closing(sqlite3.connect(db_path)) as conn:
        d_cnt, latest = conn.execute(
            "SELECT COUNT(DISTINCT trade_date), COALESCE(MAX(trade_date), '') FROM sector_rank_daily"
        ).fetchone()
        n_cnt = conn.execute(
            "SELECT COUNT(*) FROM radar_news_items WHERE pub_ts >= ?",
            (since_ts,),
        ).fetchone()[0]
    return {
        "distinct_dates": int(d_cnt or 0),
        "latest_date": str(latest or ""),
        "news_count_24h": int(n_cnt or 0),
    }


def save_sector_ranks(db_path: str, trade_date: str, ranked_rows: list[dict[str, Any]]) -> int:
    init_radar_tables(db_path)
    now_str = datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executemany(
            """
            INSERT INTO sector_rank_daily
                (trade_date, board_code, board_name, pct, amt_yi, up_count, down_count, score, rank, top_stock, top_stock_pct, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(trade_date, board_code) DO UPDATE SET
                board_name=excluded.board_name,
                pct=excluded.pct,
                amt_yi=excluded.amt_yi,
                up_count=excluded.up_count,
                down_count=excluded.down_count,
                score=excluded.score,
                rank=excluded.rank,
                top_stock=CASE WHEN excluded.top_stock != '' THEN excluded.top_stock ELSE sector_rank_daily.top_stock END,
                top_stock_pct=CASE WHEN excluded.top_stock != '' THEN excluded.top_stock_pct ELSE sector_rank_daily.top_stock_pct END,
                updated_at=excluded.updated_at
            """,
            [
                (
                    trade_date,
                    r["board_code"],
                    r["board_name"],
                    float(r.get("pct", 0.0)),
                    float(r.get("amt_yi", 0.0)),
                    int(r.get("up_count", 0) or 0),
                    int(r.get("down_count", 0) or 0),
                    float(r.get("score", 0.0)),
                    int(r.get("rank", 999)),
                    str(r.get("top_stock", "") or ""),
                    float(r.get("top_stock_pct", 0.0) or 0.0),
                    now_str,
                )
                for r in ranked_rows
            ],
        )
        conn.commit()
    return len(ranked_rows)


# 24 大 A 股核心主线代表成分股（当东财板块接口受办公网络限制时，直接基于本地 ashare_20y.db 日线库实时合成 20 日轮动日历）
LOCAL_THEME_BASKETS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("TH01", "半导体设备", ("002371", "688012", "688072", "688037", "300604", "688082", "002156")),
    ("TH02", "存储芯片", ("603986", "688525", "301308", "001309", "688008", "300223", "688766")),
    ("TH03", "AI算力/光模块", ("300308", "300502", "300394", "002463", "601138", "000977", "603019")),
    ("TH04", "人形机器人", ("002050", "601689", "688017", "002472", "300124", "603728", "002896")),
    ("TH05", "工业母机/数控", ("300508", "688305", "300161", "601882", "000837", "300083", "688686")),
    ("TH06", "消费电子/精密设备", ("300461", "002475", "300433", "002241", "002600", "300115", "002384")),
    ("TH07", "算力芯片/GPU", ("688256", "688041", "688981", "603501", "002049", "300474", "688111")),
    ("TH08", "AI软件/应用", ("002230", "300033", "688111", "300418", "002410", "600588", "300624")),
    ("TH09", "商业航天/卫星", ("600118", "600879", "002465", "300456", "000547", "301005", "688568")),
    ("TH10", "低空经济", ("002085", "600038", "000099", "301091", "688239", "002338", "300699")),
    ("TH11", "固态电池/锂电", ("300750", "002460", "002466", "002709", "300014", "300450", "603659")),
    ("TH12", "光伏/风电", ("601012", "300274", "600438", "002459", "002202", "601615", "300763")),
    ("TH13", "电网/特高压", ("600406", "002028", "600089", "601179", "600312", "000400", "601877")),
    ("TH14", "国防军工", ("600760", "600893", "000768", "002179", "600372", "002013", "600150")),
    ("TH15", "创新药", ("600276", "603259", "688235", "000963", "002422", "688180", "300347")),
    ("TH16", "医疗器械", ("300760", "688271", "300015", "002223", "300529", "603882", "688617")),
    ("TH17", "有色/贵金属", ("601899", "600547", "603993", "601600", "000975", "600489", "002460")),
    ("TH18", "券商/金融科技", ("300059", "600030", "601688", "601211", "600837", "002673", "300033")),
    ("TH19", "银行/高股息", ("600036", "601398", "601288", "601166", "000001", "601658", "601939")),
    ("TH20", "煤炭/石油", ("601088", "600938", "601857", "601225", "600188", "601898", "600028")),
    ("TH21", "智能驾驶/汽车", ("002594", "601127", "002920", "600660", "601633", "000625", "603596")),
    ("TH22", "通信/运营商", ("600941", "601728", "600050", "000063", "600498", "300628", "603236")),
    ("TH23", "化工/新材料", ("600309", "600426", "002648", "002064", "600989", "002493", "600346")),
    ("TH24", "消费/家电", ("000333", "000651", "600690", "600519", "000858", "600887", "601888")),
)
_LOCAL_THEME_CODE_MAP: dict[str, tuple[str, tuple[str, ...]]] = {
    code: (name, syms) for code, name, syms in LOCAL_THEME_BASKETS
}


def _build_local_theme_calendar_from_db(db_path: str, days: int = 20) -> dict[str, Any]:
    """零网络依赖兜底：直接基于本地 ashare_20y.db 的 daily_bars 计算 24 大核心主线近 N 日轮动排名。"""
    init_radar_tables(db_path)
    if not db_path or not os.path.exists(db_path):
        return {"ok": False, "error": "本地日线库不存在", "dates": 0, "boards_fetched": 0}

    all_codes = sorted({c for _, _, syms in LOCAL_THEME_BASKETS for c in syms})
    with closing(sqlite3.connect(db_path)) as conn:
        tbl = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='daily_bars'"
        ).fetchone()
        if not tbl:
            return {"ok": False, "error": "本地库缺少 daily_bars 表", "dates": 0, "boards_fetched": 0}

        date_rows = conn.execute(
            "SELECT DISTINCT trade_date FROM daily_bars ORDER BY trade_date DESC LIMIT ?",
            (days + 2,),
        ).fetchall()
        dates_asc = sorted(str(r[0]) for r in date_rows if r and r[0])
        if len(dates_asc) < 2:
            return {"ok": False, "error": "本地日线库交易日不足", "dates": 0, "boards_fetched": 0}

        min_date = dates_asc[0]
        placeholders = ",".join("?" for _ in all_codes)
        cur = conn.execute(
            f"SELECT SUBSTR(symbol, 1, 6), COALESCE(name, ''), trade_date, close, COALESCE(amount, 0) "
            f"FROM daily_bars WHERE trade_date >= ? AND SUBSTR(symbol, 1, 6) IN ({placeholders}) "
            f"ORDER BY SUBSTR(symbol, 1, 6), trade_date",
            [min_date, *all_codes],
        )
        # code -> {trade_date: (pct, amt_yi, name)}
        stock_daily: dict[str, dict[str, tuple[float, float, str]]] = {}
        prev_close_map: dict[str, float] = {}
        for code6, sname, dt, cl, amt in cur:
            if cl is None or float(cl) <= 0:
                continue
            cl_f = float(cl)
            amt_f = float(amt or 0.0)
            amt_yi = round(amt_f / 1e8, 2) if amt_f > 1e5 else round(amt_f / 1e4, 2)
            prev_c = prev_close_map.get(code6)
            if prev_c and prev_c > 0:
                pct = round((cl_f / prev_c - 1.0) * 100.0, 2)
                stock_daily.setdefault(code6, {})[str(dt)] = (pct, amt_yi, str(sname or code6))
            prev_close_map[code6] = cl_f

    target_dates = dates_asc[1:][-days:]
    if not target_dates:
        return {"ok": False, "error": "无法计算主线日涨幅", "dates": 0, "boards_fetched": 0}

    ok_boards = 0
    for dt in target_dates:
        day_rows: list[dict[str, Any]] = []
        for bcode, bname, syms in LOCAL_THEME_BASKETS:
            pcts: list[float] = []
            amt_sum = 0.0
            up_cnt = 0
            dn_cnt = 0
            best_name, best_pct = "", -999.0
            for c in syms:
                rec = (stock_daily.get(c) or {}).get(dt)
                if not rec:
                    continue
                p, a_yi, sname = rec
                pcts.append(p)
                amt_sum += a_yi
                if p > 0:
                    up_cnt += 1
                elif p < 0:
                    dn_cnt += 1
                if p > best_pct:
                    best_pct = p
                    best_name = sname
            if not pcts:
                continue
            day_rows.append({
                "board_code": bcode,
                "board_name": bname,
                "pct": round(sum(pcts) / len(pcts), 2),
                "amt_yi": round(amt_sum, 2),
                "up_count": up_cnt,
                "down_count": dn_cnt,
                "top_stock": best_name,
                "top_stock_pct": round(best_pct, 2) if best_pct > -900 else 0.0,
            })
        if day_rows:
            ok_boards = max(ok_boards, len(day_rows))
            ranked = compute_composite_ranks(day_rows)
            save_sector_ranks(db_path, dt, ranked)

    return {
        "ok": ok_boards > 0,
        "dates": len(target_dates),
        "latest_date": target_dates[-1],
        "boards_fetched": ok_boards,
        "total_today_boards": ok_boards,
        "source_note": "本地日线库24大主线合成",
    }


def backfill_sector_calendar(
    db_path: str,
    cfg: dict[str, Any],
    *,
    days: int | None = None,
    top_n: int | None = None,
    max_workers: int = 4,
) -> dict[str, Any]:
    """
    拉取东财全市场概念板块，并发回补近 N 个交易日历史，并按每个交易日重算综合排名存入 SQLite。
    若办公网络限制东财板块接口，快速降级为本地日线库 24 大核心主线合成（< 1 秒完成）。
    """
    init_radar_tables(db_path)
    em_cfg = cfg.get("eastmoney_sector") or {}
    noise_kws = em_cfg.get("extra_noise_keywords") or []
    backfill_days = int(days or em_cfg.get("backfill_days", 20))
    n_boards = int(top_n or em_cfg.get("top_n_backfill", 80))

    boards = fetch_em_concept_boards(pz=300, noise_keywords=noise_kws, timeout=3)
    selected: list[dict[str, Any]] = []
    if boards:
        by_amt = sorted(boards, key=lambda x: x["amt_yi"], reverse=True)
        selected_map: dict[str, dict[str, Any]] = {}
        for b in boards[: max(30, n_boards // 2)] + by_amt[:n_boards]:
            if len(selected_map) >= n_boards:
                break
            selected_map[b["board_code"]] = b
        selected = list(selected_map.values())
    else:
        # 列表接口不可用时，先快速探测前 2 个种子板块，若仍不可达则立刻降级本地库，避免长达 40+ 秒超时
        probe_ok = False
        for c in SEED_EM_BOARD_CODES[:2]:
            try:
                _, kl = fetch_em_board_kline_with_meta(c, lmt=5, timeout=3)
                if kl:
                    probe_ok = True
                    break
            except Exception:
                continue
        if not probe_ok:
            return _build_local_theme_calendar_from_db(db_path, days=backfill_days)
        selected = [{"board_code": c, "board_name": ""} for c in SEED_EM_BOARD_CODES[:n_boards]]

    by_date: dict[str, list[dict[str, Any]]] = {}
    ok_boards = 0

    def _worker(b: dict[str, Any]) -> tuple[dict[str, Any], str, list[dict[str, Any]]]:
        try:
            real_name, kl = fetch_em_board_kline_with_meta(b["board_code"], lmt=backfill_days + 5, timeout=4)
            return b, real_name, kl
        except Exception:
            return b, "", []

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        for b, real_name, klines in pool.map(_worker, selected):
            bname = b.get("board_name") or real_name
            if not klines or not bname or _is_noise_board(bname, noise_kws):
                continue
            ok_boards += 1
            for k in klines[-backfill_days:]:
                by_date.setdefault(k["trade_date"], []).append({
                    "board_code": b["board_code"],
                    "board_name": bname,
                    "pct": k["pct"],
                    "amt_yi": k["amt_yi"],
                    "up_count": 0,
                    "down_count": 0,
                    "top_stock": "",
                    "top_stock_pct": 0.0,
                })

    dates_sorted = sorted(by_date.keys())[-backfill_days:]
    if len(dates_sorted) < 5:
        local_res = _build_local_theme_calendar_from_db(db_path, days=backfill_days)
        if local_res.get("ok"):
            return local_res
        return {"ok": False, "error": "东财板块与本地日线兜底均返回为空", "dates": 0, "boards_fetched": 0}

    for dt in dates_sorted:
        ranked = compute_composite_ranks(by_date[dt])
        save_sector_ranks(db_path, dt, ranked)

    if dates_sorted and boards:
        latest_dt = dates_sorted[-1]
        save_sector_ranks(db_path, latest_dt, boards)

    return {
        "ok": True,
        "dates": len(dates_sorted),
        "latest_date": dates_sorted[-1] if dates_sorted else "",
        "boards_fetched": ok_boards,
        "total_today_boards": len(boards),
    }


def update_sector_holdings_map(
    db_path: str,
    target_symbols: dict[str, str],
    *,
    top_boards: int = 35,
    max_workers: int = 6,
) -> int:
    """
    将用户持仓/观察池/池哥哥池代码映射到概念/主线板块，便于日历自动高亮。
    target_symbols: {"300461": "田中精机", ...}
    """
    init_radar_tables(db_path)
    if not target_symbols:
        return 0
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute("SELECT MAX(trade_date) FROM sector_rank_daily").fetchone()
        if not row or not row[0]:
            return 0
        latest_dt = row[0]
        boards = conn.execute(
            "SELECT board_code, board_name FROM sector_rank_daily WHERE trade_date=? ORDER BY rank ASC LIMIT ?",
            (latest_dt, top_boards),
        ).fetchall()

    now_str = datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
    matched_rows: list[tuple[str, str, str, str]] = []
    remote_boards: list[tuple[str, str]] = []

    for code, name in boards:
        if code in _LOCAL_THEME_CODE_MAP:
            _, syms = _LOCAL_THEME_CODE_MAP[code]
            hits = [f"{target_symbols[c]}({c})" for c in syms if c in target_symbols]
            if hits:
                matched_rows.append((code, name, json.dumps(hits, ensure_ascii=False), now_str))
        else:
            remote_boards.append((code, name))

    def _check(item: tuple[str, str]) -> tuple[str, str, list[str]]:
        code, name = item
        try:
            cons = fetch_em_board_constituents(code, pz=100, timeout=3)
        except Exception:
            return code, name, []
        hits = [f"{target_symbols[c]}({c})" for c, _ in cons if c in target_symbols]
        return code, name, hits

    if remote_boards:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            for code, name, hits in pool.map(_check, remote_boards):
                if hits:
                    matched_rows.append((code, name, json.dumps(hits, ensure_ascii=False), now_str))

    with closing(sqlite3.connect(db_path)) as conn:
        conn.executemany(
            """
            INSERT INTO sector_holdings_map(board_code, board_name, matched_symbols, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(board_code) DO UPDATE SET
                board_name=excluded.board_name,
                matched_symbols=excluded.matched_symbols,
                updated_at=excluded.updated_at
            """,
            matched_rows,
        )
        conn.commit()
    return len(matched_rows)


def build_calendar_matrix(db_path: str, days: int = 20, max_rows: int = 25) -> dict[str, Any]:
    """从 SQLite 组装前端 20 日热度日历矩阵数据（按近 20 日实际平均排名升序排列）。"""
    init_radar_tables(db_path)
    with closing(sqlite3.connect(db_path)) as conn:
        date_rows = conn.execute(
            "SELECT DISTINCT trade_date FROM sector_rank_daily ORDER BY trade_date DESC LIMIT ?",
            (days,),
        ).fetchall()
        dates = sorted(r[0] for r in date_rows)
        if not dates:
            return {"dates": [], "rows": [], "latest_date": ""}

        placeholders = ",".join("?" for _ in dates)
        data_rows = conn.execute(
            f"""
            SELECT trade_date, board_code, board_name, pct, amt_yi, rank, top_stock, top_stock_pct
            FROM sector_rank_daily
            WHERE trade_date IN ({placeholders})
            """,
            dates,
        ).fetchall()

        hmap_rows = conn.execute("SELECT board_code, matched_symbols FROM sector_holdings_map").fetchall()
        holdings_map = {code: json.loads(syms) for code, syms in hmap_rows}

    boards_data: dict[str, dict[str, Any]] = {}
    for dt, code, name, pct, amt_yi, rank, top_stock, top_stock_pct in data_rows:
        b = boards_data.setdefault(code, {
            "board_code": code,
            "board_name": name,
            "cells": {},
            "matched_holdings": holdings_map.get(code, []),
        })
        b["board_name"] = name
        b["cells"][dt] = {
            "rank": int(rank),
            "pct": round(float(pct), 2),
            "amt_yi": round(float(amt_yi), 1),
            "top_stock": top_stock or "",
            "top_stock_pct": round(float(top_stock_pct or 0.0), 2),
        }

    latest_dt = dates[-1]
    ranked_boards: list[dict[str, Any]] = []
    for b in boards_data.values():
        ranks = [c["rank"] for c in b["cells"].values()]
        if not ranks:
            continue
        avg_rank = sum(ranks) / len(ranks)
        latest_rank = b["cells"].get(latest_dt, {}).get("rank", 999)
        b["avg_rank"] = round(avg_rank, 1)
        b["latest_rank"] = latest_rank
        b["top15_days"] = sum(1 for r in ranks if r <= 15)
        ranked_boards.append(b)

    min_days = 1 if len(dates) < 3 else 3
    filtered = [b for b in ranked_boards if len(b["cells"]) >= min_days]
    filtered.sort(key=lambda x: (x["avg_rank"], x["latest_rank"]))

    top_slice = filtered[:max_rows]
    seen_codes = {b["board_code"] for b in top_slice}
    for b in filtered[max_rows:]:
        if b["matched_holdings"] or b["latest_rank"] <= 10:
            if b["board_code"] not in seen_codes:
                top_slice.append(b)
                seen_codes.add(b["board_code"])

    return {
        "dates": dates,
        "latest_date": latest_dt,
        "rows": top_slice,
    }


# ==============================================================================
# 2. 多源 RSS / Atom / X List / 财联社采集 + 发酵事件聚类
# ==============================================================================

def _strip_html(raw: str) -> str:
    txt = html.unescape(str(raw or ""))
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt


def _parse_datetime_ts(raw: str) -> int:
    s = str(raw or "").strip()
    if not s:
        return int(time.time())
    # 先按国内常见的无时区北京时间格式解析，避免被 fromisoformat 当作 UTC 偏移 +8 小时
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S"):
        if len(s) in (16, 19) and "T" not in s and "Z" not in s and "+" not in s:
            try:
                dt = datetime.strptime(s, fmt).replace(tzinfo=BJ_TZ)
                return int(dt.timestamp())
            except Exception:
                pass
    try:
        dt = email.utils.parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        pass
    try:
        iso = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=BJ_TZ)
        return int(dt.timestamp())
    except Exception:
        pass
    return int(time.time())


def parse_rss_or_atom(xml_bytes: bytes, *, source_name: str, source_type: str, category: str, limit: int = 25) -> list[dict[str, Any]]:
    """纯标准库解析 RSS 2.0 与 Atom Feed，容错命名空间与常见转义问题。"""
    text = xml_bytes.decode("utf-8", errors="ignore").strip()
    if not text:
        return []
    root = ET.fromstring(text)

    def _local(tag: str) -> str:
        return tag.split("}", 1)[-1].lower() if "}" in tag else tag.lower()

    items: list[dict[str, Any]] = []
    root_tag = _local(root.tag)

    if root_tag == "feed":
        for entry in root:
            if _local(entry.tag) != "entry":
                continue
            title, summary, link, pub = "", "", "", ""
            for ch in entry:
                lt = _local(ch.tag)
                if lt == "title" and ch.text:
                    title = _strip_html(ch.text)
                elif lt in ("summary", "content") and ch.text and not summary:
                    summary = _strip_html(ch.text)
                elif lt == "link":
                    href = ch.attrib.get("href") or (ch.text or "").strip()
                    if href and (not link or ch.attrib.get("rel", "alternate") == "alternate"):
                        link = href
                elif lt in ("published", "updated") and ch.text and not pub:
                    pub = ch.text.strip()
            if title:
                items.append({
                    "source_name": source_name,
                    "source_type": source_type,
                    "category": category,
                    "title": title[:260],
                    "summary": summary[:360],
                    "url": link,
                    "pub_ts": _parse_datetime_ts(pub),
                })
            if len(items) >= limit:
                break
    else:
        for elem in root.iter():
            if _local(elem.tag) != "item":
                continue
            title, summary, link, pub = "", "", "", ""
            for ch in elem:
                lt = _local(ch.tag)
                if lt == "title" and ch.text:
                    title = _strip_html(ch.text)
                elif lt in ("description", "encoded") and ch.text and not summary:
                    summary = _strip_html(ch.text)
                elif lt == "link" and ch.text and not link:
                    link = ch.text.strip()
                elif lt in ("pubdate", "date", "updated") and ch.text and not pub:
                    pub = ch.text.strip()
            if title:
                items.append({
                    "source_name": source_name,
                    "source_type": source_type,
                    "category": category,
                    "title": title[:260],
                    "summary": summary[:360],
                    "url": link,
                    "pub_ts": _parse_datetime_ts(pub),
                })
            if len(items) >= limit:
                break
    return items


def _match_topic_and_holdings(
    text: str,
    topic_rules: list[dict[str, Any]],
    holdings_names: list[str],
) -> tuple[str, list[str]]:
    sl = text.lower()
    topic = ""
    for rule in topic_rules:
        kws = rule.get("keywords") or []
        if any(str(k).lower() in sl for k in kws):
            topic = str(rule.get("topic") or "")
            break
    matched_h = [name for name in holdings_names if name and name.lower() in sl]
    if topic in ("半导体设备/光刻", "存储/HBM") and any("科创半导" in h for h in holdings_names):
        for h in holdings_names:
            if "科创半导" in h and h not in matched_h:
                matched_h.append(h)
    return topic, matched_h[:4]


def _make_item_hash(source_name: str, title: str, url: str) -> str:
    key = f"{source_name}|{title.strip().lower()[:120]}|{url.strip()[:120]}"
    return hashlib.sha1(key.encode("utf-8", errors="ignore")).hexdigest()[:20]


def _fetch_cls_signed(rn: int = 40, timeout: int = 10) -> list[dict[str, Any]]:
    """带官方参数签名的财联社电报抓取，失败时回退 market_radars._fetch_cls_raw。"""
    now_ts = int(time.time())
    params = f"app=CailianpressWeb&last_time={now_ts}&os=web&rn={rn}&sv=7.7.5"
    sha1_hex = hashlib.sha1(params.encode("utf-8")).hexdigest()
    sign = hashlib.md5(sha1_hex.encode("utf-8")).hexdigest()
    urls = (
        f"https://www.cls.cn/nodeapi/telegraphList?{params}&sign={sign}",
        f"https://www.cls.cn/v1/roll/get_roll_list?{params}&sign={sign}",
    )
    for url in urls:
        try:
            raw = _http_get_bytes(url, timeout=timeout, proxy="", referer="https://www.cls.cn/telegraph", retries=2)
            payload = json.loads(raw.decode("utf-8", errors="ignore"))
            rows = (payload.get("data") or {}).get("roll_data") or []
            if rows:
                return rows
        except Exception:
            continue
    if _fetch_cls_raw is not None:
        return _fetch_cls_raw(rn=rn)
    return []


def _fetch_em_fast_news(pz: int = 45, timeout: int = 10) -> list[dict[str, Any]]:
    """东方财富 7x24 全球财经快讯（直连免代理，高稳定）。"""
    trace = str(int(time.time() * 1000))
    raw = _http_get_bytes(
        EM_FAST_NEWS_URL.format(pz=pz, trace=trace),
        timeout=timeout,
        proxy="",
        referer="https://kuaixun.eastmoney.com/",
        retries=2,
    )
    payload = json.loads(raw.decode("utf-8", errors="ignore"))
    items = (payload.get("data") or {}).get("fastNewsList") or []
    out: list[dict[str, Any]] = []
    for it in items:
        title = _strip_html(it.get("title") or "")
        summary = _strip_html(it.get("summary") or "")
        display_title = title or summary[:140]
        if not display_title:
            continue
        code = str(it.get("code") or "").strip()
        url = f"https://finance.eastmoney.com/a/{code}.html" if code else ""
        out.append({
            "source_name": "东方财富快讯",
            "source_type": "domestic",
            "category": "A股快讯",
            "title": display_title[:240],
            "summary": summary[:360] if summary != display_title else "",
            "url": url,
            "pub_ts": _parse_datetime_ts(str(it.get("showTime") or "")),
        })
    return out


def _fetch_sina_724_news(pz: int = 40, timeout: int = 10) -> list[dict[str, Any]]:
    """新浪财经 7x24 直播快讯（直连免代理，独立信源用于跨源交叉验证）。"""
    raw = _http_get_bytes(
        SINA_724_URL.format(pz=pz),
        timeout=timeout,
        proxy="",
        referer="https://finance.sina.com.cn/7x24/",
        retries=2,
    )
    payload = json.loads(raw.decode("utf-8", errors="ignore"))
    items = (((payload.get("result") or {}).get("data") or {}).get("feed") or {}).get("list") or []
    out: list[dict[str, Any]] = []
    for it in items:
        txt = _strip_html(it.get("rich_text") or "")
        if not txt:
            continue
        out.append({
            "source_name": "新浪财经7x24",
            "source_type": "domestic",
            "category": "A股快讯",
            "title": txt[:200],
            "summary": txt[200:460],
            "url": str(it.get("docurl") or ""),
            "pub_ts": _parse_datetime_ts(str(it.get("create_time") or "")),
        })
    return out


def fetch_all_news_sources(
    db_path: str,
    cfg: dict[str, Any],
    *,
    holdings_names: list[str] | None = None,
    timeout: int = 12,
) -> dict[str, Any]:
    """
    拉取所有已启用的国内外新闻源（财联社 + 东财7x24 + 新浪7x24 + 海外 RSS + X List），落库去重并返回各源健康状态。
    """
    init_radar_tables(db_path)
    proxy_default = str(cfg.get("proxy") or "").strip()
    topic_rules = cfg.get("topic_rules") or []
    h_names = holdings_names or []
    dom_cfg = cfg.get("domestic_news") or {}

    raw_items: list[dict[str, Any]] = []
    source_status: list[dict[str, Any]] = []

    # 1) 财联社（带签名直连）
    if dom_cfg.get("cls", True):
        t0 = time.time()
        try:
            rows = _fetch_cls_signed(rn=int(dom_cfg.get("cls_limit", 40)), timeout=timeout)
            cnt = 0
            for it in rows:
                title = _strip_html(it.get("title") or "")
                content = _strip_html(it.get("content") or "")
                display_title = title if title else content[:120]
                if not display_title:
                    continue
                raw_items.append({
                    "source_name": "财联社",
                    "source_type": "domestic",
                    "category": "A股快讯",
                    "title": display_title[:240],
                    "summary": content[:360] if content != display_title else "",
                    "url": str(it.get("shareurl") or ""),
                    "pub_ts": int(it.get("ctime") or time.time()),
                })
                cnt += 1
            source_status.append({"name": "财联社电报", "type": "domestic", "ok": cnt > 0, "count": cnt, "ms": int((time.time() - t0) * 1000), "error": "" if cnt > 0 else "返回为空"})
        except Exception as exc:
            source_status.append({"name": "财联社电报", "type": "domestic", "ok": False, "count": 0, "ms": int((time.time() - t0) * 1000), "error": str(exc)[:120]})

    # 1b) 东方财富 7x24 快讯（默认开启，高稳定主源）
    if dom_cfg.get("em_724", True):
        t0 = time.time()
        try:
            em_news = _fetch_em_fast_news(pz=45, timeout=timeout)
            raw_items.extend(em_news)
            cnt = len(em_news)
            source_status.append({"name": "东方财富7x24快讯", "type": "domestic", "ok": cnt > 0, "count": cnt, "ms": int((time.time() - t0) * 1000), "error": "" if cnt > 0 else "返回为空"})
        except Exception as exc:
            source_status.append({"name": "东方财富7x24快讯", "type": "domestic", "ok": False, "count": 0, "ms": int((time.time() - t0) * 1000), "error": str(exc)[:120]})

    # 1c) 新浪财经 7x24 直播（默认开启，多源交叉验证）
    if dom_cfg.get("sina_724", True):
        t0 = time.time()
        try:
            sina_news = _fetch_sina_724_news(pz=40, timeout=timeout)
            raw_items.extend(sina_news)
            cnt = len(sina_news)
            source_status.append({"name": "新浪财经7x24", "type": "domestic", "ok": cnt > 0, "count": cnt, "ms": int((time.time() - t0) * 1000), "error": "" if cnt > 0 else "返回为空"})
        except Exception as exc:
            source_status.append({"name": "新浪财经7x24", "type": "domestic", "ok": False, "count": 0, "ms": int((time.time() - t0) * 1000), "error": str(exc)[:120]})

    # 2) 金十数据（默认关闭，可通过 radar_sources.json 手动开启）
    if dom_cfg.get("jin10", False) and _fetch_jin10_raw is not None:
        t0 = time.time()
        try:
            rows = _fetch_jin10_raw()
            cnt = 0
            for it in rows[:40]:
                data_node = it.get("data") or {}
                txt = _strip_html(data_node.get("content") or data_node.get("title") or "")
                if not txt:
                    continue
                raw_items.append({
                    "source_name": "金十数据",
                    "source_type": "domestic",
                    "category": "A股快讯",
                    "title": txt[:200],
                    "summary": txt[200:460],
                    "url": "",
                    "pub_ts": _parse_datetime_ts(str(it.get("time") or "")),
                })
                cnt += 1
            source_status.append({"name": "金十数据", "type": "domestic", "ok": cnt > 0, "count": cnt, "ms": int((time.time() - t0) * 1000), "error": "" if cnt > 0 else "返回为空"})
        except Exception as exc:
            source_status.append({"name": "金十数据", "type": "domestic", "ok": False, "count": 0, "ms": int((time.time() - t0) * 1000), "error": str(exc)[:120]})

    # 3) 海外原生 RSS + X List RSS（并发拉取）
    feed_tasks: list[tuple[str, dict[str, Any]]] = []
    for f in cfg.get("rss_feeds") or []:
        if f.get("enabled", True):
            feed_tasks.append(("rss", f))
    for f in cfg.get("x_list_feeds") or []:
        if f.get("enabled", False):
            feed_tasks.append(("x_list", f))
        else:
            source_status.append({
                "name": f.get("name", "X精选List"),
                "type": "x_list",
                "ok": None,
                "count": 0,
                "ms": 0,
                "error": "未启用（待配置 X List URL）",
            })

    def _fetch_one_feed(pair: tuple[str, dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        stype, fcfg = pair
        name = str(fcfg.get("name") or fcfg.get("url"))
        url = str(fcfg.get("url") or "").strip()
        cat = str(fcfg.get("category") or "全球科技")
        use_proxy = bool(fcfg.get("use_proxy", True))
        proxy = proxy_default if use_proxy else ""
        t0 = time.time()
        try:
            body = _http_get_bytes(url, timeout=timeout, proxy=proxy)
            parsed = parse_rss_or_atom(body, source_name=name, source_type=stype, category=cat, limit=25)
            return {
                "name": name,
                "type": stype,
                "ok": len(parsed) > 0,
                "count": len(parsed),
                "ms": int((time.time() - t0) * 1000),
                "error": "" if parsed else "解析为空",
            }, parsed
        except Exception as exc:
            return {
                "name": name,
                "type": stype,
                "ok": False,
                "count": 0,
                "ms": int((time.time() - t0) * 1000),
                "error": str(exc)[:120],
            }, []

    if feed_tasks:
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            for st, parsed_list in pool.map(_fetch_one_feed, feed_tasks):
                source_status.append(st)
                raw_items.extend(parsed_list)

    # 4) 落库去重（保留首次发现时间 first_seen_ts）
    now_ts = int(time.time())
    inserted = 0
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DELETE FROM radar_news_items WHERE pub_ts > ?", (now_ts + 3600,))
        for it in raw_items:
            full_txt = f"{it['title']} {it.get('summary', '')}"
            topic, matched_h = _match_topic_and_holdings(full_txt, topic_rules, h_names)
            impact = classify_news_impact(full_txt) if classify_news_impact else None
            ihash = _make_item_hash(it["source_name"], it["title"], it.get("url", ""))
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO radar_news_items
                    (item_hash, source_name, source_type, category, title, summary, url,
                     pub_ts, first_seen_ts, topic_tag, impact_level, impact_tag, matched_holdings)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ihash,
                    it["source_name"],
                    it["source_type"],
                    it["category"],
                    it["title"],
                    it.get("summary", ""),
                    it.get("url", ""),
                    int(it.get("pub_ts", now_ts)),
                    now_ts,
                    topic,
                    str((impact or {}).get("level") or ""),
                    str((impact or {}).get("tag") or ""),
                    json.dumps(matched_h, ensure_ascii=False),
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
        conn.execute("DELETE FROM radar_news_items WHERE pub_ts < ?", (now_ts - 7 * 86400,))
        conn.commit()

    return {
        "fetched_total": len(raw_items),
        "inserted_new": inserted,
        "source_status": source_status,
    }


def _extract_tokens(text: str) -> set[str]:
    """提取用于事件聚类的中英文实体/关键词 token。"""
    s = text.lower()
    en = set(re.findall(r"[a-z0-9][a-z0-9\.\-\+]{1,18}", s))
    en_stop = {"the", "and", "for", "with", "from", "that", "this", "will", "into", "over", "about", "after", "more", "new", "says", "said", "2026", "2025", "2027", "http", "https", "www", "com"}
    en -= en_stop
    zh_chunks = re.findall(r"[\u4e00-\u9fff]{2,}", s)
    zh_tokens: set[str] = set()
    for ch in zh_chunks:
        if len(ch) <= 4:
            zh_tokens.add(ch)
        else:
            for i in range(0, min(len(ch) - 1, 10), 2):
                zh_tokens.add(ch[i : i + 2])
    return en | zh_tokens


def build_fermenting_clusters(
    db_path: str,
    *,
    hours: int = 24,
    now_ts: int | None = None,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """
    将近 N 小时新闻按主题 + 关键词重叠度聚类，计算：
      - 独立报道数 independent_sources
      - 近 1 小时新增 delta_1h（正在升温 Δ1h +N）
      - 综合热度 heat_score
      - 命中持仓/观察池与利好/利空标签
    """
    init_radar_tables(db_path)
    cur_ts = int(now_ts or time.time())
    since_ts = cur_ts - hours * 3600
    one_hour_ago = cur_ts - 3600

    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT item_hash, source_name, source_type, category, title, summary, url,
                   pub_ts, first_seen_ts, topic_tag, impact_level, impact_tag, matched_holdings
            FROM radar_news_items
            WHERE pub_ts >= ?
            ORDER BY pub_ts DESC
            LIMIT 400
            """,
            (since_ts,),
        ).fetchall()

    clusters: list[dict[str, Any]] = []
    for r in rows:
        item = {
            "item_hash": r[0],
            "source_name": r[1],
            "source_type": r[2],
            "category": r[3],
            "title": r[4],
            "summary": r[5],
            "url": r[6],
            "pub_ts": int(r[7]),
            "first_seen_ts": int(r[8]),
            "topic_tag": r[9] or "",
            "impact_level": r[10] or "",
            "impact_tag": r[11] or "",
            "matched_holdings": json.loads(r[12] or "[]"),
        }
        tokens = _extract_tokens(f"{item['title']} {item['topic_tag']}")

        best_cluster = None
        best_sim = 0.0
        for cl in clusters:
            inter = tokens & cl["_tokens"]
            if not inter:
                continue
            union_sz = max(1, len(tokens | cl["_tokens"]))
            sim = len(inter) / union_sz
            same_topic_bonus = 0.12 if (item["topic_tag"] and item["topic_tag"] == cl["topic_tag"] and len(inter) >= 2) else 0.0
            score = sim + same_topic_bonus
            if score >= 0.24 and score > best_sim:
                best_sim = score
                best_cluster = cl

        if best_cluster is None:
            clusters.append({
                "lead": item,
                "items": [item],
                "topic_tag": item["topic_tag"],
                "_tokens": set(tokens),
            })
        else:
            best_cluster["items"].append(item)
            best_cluster["_tokens"] |= tokens
            if not best_cluster["topic_tag"] and item["topic_tag"]:
                best_cluster["topic_tag"] = item["topic_tag"]

    results: list[dict[str, Any]] = []
    for cl in clusters:
        its = cl["items"]
        lead = cl["lead"]
        sources = sorted({x["source_name"] for x in its})
        indep = len(sources)
        total_cnt = len(its)
        delta_1h = sum(1 for x in its if x["pub_ts"] >= one_hour_ago or x["first_seen_ts"] >= one_hour_ago)
        first_seen = min(x["first_seen_ts"] for x in its)
        latest_pub = max(x["pub_ts"] for x in its)
        holdings = sorted({h for x in its for h in x["matched_holdings"]})
        impact_level = next((x["impact_level"] for x in its if x["impact_level"]), "")
        impact_tag = next((x["impact_tag"] for x in its if x["impact_tag"]), "")

        heat = 1.0 + indep * 1.1 + min(total_cnt - 1, 5) * 0.35 + delta_1h * 0.8
        if impact_level:
            heat += 1.2
        if holdings:
            heat += 1.0
        if cl["topic_tag"]:
            heat += 0.5
        heat = round(min(9.9, heat), 1)

        if delta_1h >= 2 or (indep >= 2 and delta_1h >= 1):
            heat_badge = f"正在升温 Δ1h +{delta_1h}"
            is_heating = True
        elif indep >= 3:
            heat_badge = f"全网热点 Δ1h +{delta_1h}"
            is_heating = True
        else:
            heat_badge = f"最新动态 Δ1h +{delta_1h}" if delta_1h > 0 else "24h 追踪"
            is_heating = False

        results.append({
            "title": lead["title"],
            "summary": lead["summary"],
            "url": lead["url"],
            "category": lead["category"],
            "topic_tag": cl["topic_tag"] or lead["category"],
            "impact_level": impact_level,
            "impact_tag": impact_tag,
            "matched_holdings": holdings,
            "independent_sources": indep,
            "report_count": total_cnt,
            "delta_1h": delta_1h,
            "heat_score": heat,
            "heat_badge": heat_badge,
            "is_heating": is_heating,
            "sources": sources,
            "lead_source": lead["source_name"],
            "pub_str": datetime.fromtimestamp(latest_pub, BJ_TZ).strftime("%m-%d %H:%M"),
            "first_seen_str": datetime.fromtimestamp(first_seen, BJ_TZ).strftime("%m-%d %H:%M"),
            "latest_pub_ts": latest_pub,
        })

    results.sort(key=lambda x: (x["heat_score"], x["delta_1h"], x["latest_pub_ts"]), reverse=True)
    return results[:limit]
