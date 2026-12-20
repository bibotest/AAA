#!/usr/bin/env python3
"""
盘中三大实战雷达模块（供 intraday_minute_monitor.py 调用）：
  1) 国家队宽基 ETF 盘中同时点放量雷达（基于 20 日均额与当日已走完交易分钟占比对齐）
  2) 财联社政策/主线关键词快讯雷达（去重、低频）
  3) 狼大 NGA 盘中发言监控（仅从本地 config.py 读取 NGA_COOKIE，永不上传云端）
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import ssl
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import certifi

BJ_TZ = timezone(timedelta(hours=8))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
SSL_CTX = ssl.create_default_context(cafile=certifi.where())

# 汇金历史重仓 + 核心宽基观察池
NATIONAL_TEAM_ETFS = [
    ("sh510300", "510300.SH", "沪深300ETF华泰"),
    ("sh510310", "510310.SH", "沪深300ETF易方达"),
    ("sh510050", "510050.SH", "上证50ETF"),
    ("sh510500", "510500.SH", "中证500ETF"),
    ("sh512100", "512100.SH", "中证1000ETF"),
    ("sh588080", "588080.SH", "科创50ETF易方达"),
    ("sh588000", "588000.SH", "科创50ETF华夏"),
    ("sz159915", "159915.SZ", "创业板ETF易方达"),
    ("sz159952", "159952.SZ", "创业板ETF广发"),
    ("sz159919", "159919.SZ", "沪深300ETF嘉实"),
]

CLS_KEYWORDS = (
    "证监会", "中央汇金", "汇金", "稳市", "平准", "国家队",
    "降准", "降息", "政治局", "央行", "关税",
    "光模块", "CPO", "算力", "英伟达", "半导体", "科创50", "创业板",
)

NGA_TID = "47288722"
NGA_AUTHOR_ID = "150058"


def elapsed_trading_ratio(now_bj: datetime) -> float:
    """估算当前时刻已走完的 A 股全天交易进度（240 分钟，含早盘放量微调，下限 0.08）。"""
    hm = now_bj.hour * 60 + now_bj.minute
    m_open1, m_close1 = 9 * 60 + 30, 11 * 60 + 30
    m_open2, m_close2 = 13 * 60, 15 * 60
    if hm <= m_open1:
        mins = 0
    elif hm <= m_close1:
        mins = hm - m_open1
    elif hm < m_open2:
        mins = 120
    elif hm <= m_close2:
        mins = 120 + (hm - m_open2)
    else:
        mins = 240
    # A股早盘成交密度略高于午盘，用轻微凹曲线修正
    raw_ratio = mins / 240.0
    if raw_ratio <= 0:
        return 0.0
    adjusted = min(1.0, raw_ratio ** 0.85)
    return max(0.08, adjusted)


def load_etf_20d_avg_amount_yi(db_path: str) -> dict[str, float]:
    """加载核心宽基 ETF 过去 20 日均成交额（亿元），优先本地 etf_daily_bars，缺失时自动用腾讯日线补齐。"""
    avg_map: dict[str, float] = {}
    if db_path and os.path.exists(db_path):
        try:
            conn = sqlite3.connect(db_path)
            try:
                exists = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='etf_daily_bars'"
                ).fetchone()
                if exists:
                    for tx, sym, _ in NATIONAL_TEAM_ETFS:
                        rows = conn.execute(
                            "SELECT close, volume, amount FROM etf_daily_bars WHERE symbol=? ORDER BY trade_date DESC LIMIT 20",
                            (sym,),
                        ).fetchall()
                        if len(rows) >= 10:
                            amts = []
                            for cl, vol, amt in rows:
                                if amt and amt > 0:
                                    amts.append(float(amt) / 1e8)
                                elif cl and vol:
                                    amts.append(float(cl) * float(vol) * 100.0 / 1e8)
                            if amts:
                                avg_map[tx] = sum(amts) / len(amts)
            finally:
                conn.close()
        except Exception:
            pass

    # 对本地库里未收录的宽基 ETF（如 510050 / 588080 / 159915），从腾讯轻量接口补拉 25 日均额
    for tx, _, _ in NATIONAL_TEAM_ETFS:
        if tx in avg_map:
            continue
        try:
            url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={tx},day,,,25,hfq"
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=8, context=SSL_CTX) as r:
                data = json.loads(r.read().decode("utf-8", errors="ignore"))
            node = (data.get("data") or {}).get(tx) or {}
            bars = node.get("hfqday") or node.get("day") or []
            amts = []
            for b in bars[-20:]:
                if len(b) >= 6:
                    cl, vol = float(b[2]), float(b[5])
                    amts.append(cl * vol * 100.0 / 1e8)
            if amts:
                avg_map[tx] = sum(amts) / len(amts)
        except Exception:
            pass
    return avg_map


def evaluate_national_team_radar(
    quotes: dict[str, dict], avg20_map: dict[str, float], now_bj: datetime
) -> dict:
    """计算国家队核心宽基池的盘中同时点放量倍数与单只放量异动。"""
    ratio = elapsed_trading_ratio(now_bj)
    if ratio <= 0:
        return {"ready": False, "pool_mult": 0.0, "pool_amt_yi": 0.0, "surges": [], "summary": "未开盘"}

    total_amt, total_expected = 0.0, 0.0
    surges = []
    for tx, _, name in NATIONAL_TEAM_ETFS:
        q = quotes.get(tx)
        avg20 = avg20_map.get(tx, 0.0)
        if not q or avg20 <= 0.1:
            continue
        amt = float(q.get("amt_yi", 0.0))
        exp_amt = avg20 * ratio
        mult = amt / exp_amt if exp_amt > 0 else 0.0
        total_amt += amt
        total_expected += exp_amt
        if mult >= 2.0 and amt >= 5.0:
            surges.append((mult, name, amt, float(q.get("pct", 0.0))))

    pool_mult = (total_amt / total_expected) if total_expected > 0 else 0.0
    surges.sort(reverse=True)
    triggered = (pool_mult >= 1.8 and total_amt >= 60.0) or any(m >= 2.3 and a >= 15.0 for m, _, a, _ in surges)
    summary = f"核心宽基成交 {total_amt:.1f}亿（同时点 **{pool_mult:.2f}x** 20日均额）"
    if surges:
        top_txt = "、".join(f"{n}({m:.1f}x/{p:+.2f}%)" for m, n, _, p in surges[:3])
        summary += f"｜放量：{top_txt}"
    return {
        "ready": total_expected > 0,
        "triggered": triggered,
        "pool_mult": round(pool_mult, 2),
        "pool_amt_yi": round(total_amt, 1),
        "surges": surges[:4],
        "summary": summary,
    }


def fetch_cls_keyword_news(last_id: int) -> tuple[int, list[dict]]:
    """拉取财联社最新电报并按关键词过滤，返回 (最新id, 命中新消息列表)。"""
    url = "https://www.cls.cn/nodeapi/updateTelegraphList?app=CailianpressWeb&os=web&rn=20&sv=7.7.5"
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://www.cls.cn/telegraph"})
    try:
        with urllib.request.urlopen(req, timeout=8, context=SSL_CTX) as r:
            payload = json.loads(r.read().decode("utf-8", errors="ignore"))
        roll = ((payload.get("data") or {}).get("roll_data") or [])
    except Exception:
        return last_id, []

    if not roll:
        return last_id, []

    max_id = max(int(item.get("id") or 0) for item in roll)
    # 首次启动只记录基准 ID，不回溯推送历史旧闻
    if last_id <= 0:
        return max_id, []

    hits = []
    for item in sorted(roll, key=lambda x: int(x.get("id") or 0)):
        iid = int(item.get("id") or 0)
        if iid <= last_id:
            continue
        title = str(item.get("title") or "").strip()
        content = re.sub(r"<[^>]+>", "", str(item.get("content") or "")).strip()
        full_txt = f"{title} {content}"
        matched = [kw for kw in CLS_KEYWORDS if kw in full_txt]
        if matched:
            ctime = int(item.get("ctime") or time.time())
            t_str = datetime.fromtimestamp(ctime, BJ_TZ).strftime("%H:%M")
            hits.append({
                "id": iid,
                "time": t_str,
                "keywords": matched[:3],
                "text": (title + "：" + content if title and title not in content else content)[:220],
            })
    return max(max_id, last_id), hits


def fetch_nga_author_updates(nga_cookie: str, last_pid: int) -> tuple[int, list[dict], str]:
    """
    轮询 NGA 狼大只看楼主最新页（tid=47288722, authorid=150058）。
    返回 (最新pid, 新发言列表, 状态码: OK / NO_COOKIE / AUTH_EXPIRED / ERROR)
    """
    if not nga_cookie or "ngaPassportCid" not in nga_cookie:
        return last_pid, [], "NO_COOKIE"

    def _get(page: int) -> dict:
        url = f"https://bbs.nga.cn/read.php?tid={NGA_TID}&authorid={NGA_AUTHOR_ID}&page={page}&__output=11"
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Cookie": nga_cookie})
        with urllib.request.urlopen(req, timeout=12, context=SSL_CTX) as r:
            raw = r.read().decode("utf-8", errors="ignore")
        return json.loads(raw)

    try:
        d1 = _get(1)
        if d1.get("error"):
            err_txt = str(d1.get("error"))
            if "登录" in err_txt or "访客" in err_txt or "权限" in err_txt:
                return last_pid, [], "AUTH_EXPIRED"
            return last_pid, [], "ERROR"
        data1 = d1.get("data") or {}
        rows = int(data1.get("__ROWS") or 0)
        per_page = int(data1.get("__R__ROWS_PAGE") or 20) or 20
        total_pages = max(1, (rows + per_page - 1) // per_page)
        last_data = (_get(total_pages).get("data") or {}) if total_pages > 1 else data1
        r_raw = last_data.get("__R") or []
        posts = list(r_raw.values()) if isinstance(r_raw, dict) else list(r_raw)
    except Exception:
        return last_pid, [], "ERROR"

    if not posts:
        return last_pid, [], "OK"

    valid_posts = [p for p in posts if int(p.get("pid") or 0) > 0]
    if not valid_posts:
        return last_pid, [], "OK"

    max_pid = max(int(p["pid"]) for p in valid_posts)
    # 首次启动仅记录最新 pid，不刷历史旧帖
    if last_pid <= 0:
        return max_pid, [], "OK"

    new_posts = []
    for p in sorted(valid_posts, key=lambda x: int(x["pid"])):
        pid = int(p["pid"])
        if pid <= last_pid:
            continue
        raw_c = str(p.get("content") or "")
        clean = re.sub(r"\[/?[^\]]+\]", " ", raw_c)
        clean = re.sub(r"<br\s*/?>", "\n", clean)
        clean = re.sub(r"<[^>]+>", "", clean)
        clean = re.sub(r"\s+", " ", clean).strip()
        new_posts.append({
            "pid": pid,
            "postdate": str(p.get("postdate") or ""),
            "content": clean[:350],
            "url": f"https://bbs.nga.cn/read.php?tid={NGA_TID}&authorid={NGA_AUTHOR_ID}&page={total_pages}#pid{pid}",
        })
    return max(max_pid, last_pid), new_posts, "OK"
