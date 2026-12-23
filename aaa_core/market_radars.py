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
    "降准", "中国人民银行", "中国央行", "中央政治局", "对华关税", "特别国债",
    "光模块", "CPO", "算力", "英伟达", "NVDA", "OpenAI", "大模型", "砍单",
    "半导体", "光刻机", "ASML", "流片", "出口管制", "实体清单",
    "机器人", "具身智能", "工业母机", "绕线机", "特斯拉", "科创50",
)

_AI_HW_TERMS = ("英伟达", "NVDA", "光模块", "CPO", "算力", "OpenAI", "大模型", "GPU", "AI芯片", "推理")
_AI_BEAR_TERMS = ("砍单", "削减资本开支", "下调指引", "推迟交付", "减少硬件投入", "需求放缓", "禁售", "出口管制", "反垄断调查")
_SEMI_TERMS = ("光刻机", "ASML", "半导体", "晶圆", "流片", "EDA", "刻蚀")
_SEMI_BEAR_TERMS = ("禁令", "制裁", "断供", "实体清单", "出口管制", "出口限制", "加征关税", "全面封锁")
_MACRO_BEAR_TERMS = ("对华加征关税", "提高对华关税", "全面制裁", "黑天鹅")
_POLICY_BULL_TERMS = ("中央汇金", "汇金", "平准基金", "国家队", "降准", "中央政治局", "证监会", "中国人民银行")
_POLICY_BULL_ACT = ("增持", "降准", "宽松", "稳市", "提振股市", "入市", "流动性支持", "平准")
_IND_TERMS = ("英伟达", "光模块", "算力", "半导体", "机器人", "具身智能", "工业母机", "绕线机", "丝杠", "特斯拉")
_IND_BULL_ACT = ("大单", "订单超预期", "上调指引", "超预期", "量产", "扩产", "涨价", "业绩预增")
_NEGATION_PATTERNS = (
    r"澄清", r"辟谣", r"不实", r"假消息", r"谣言",
    r"未收到", r"未接到", r"否认", r"并非", r"不存在",
    r"取消.{0,8}(限制|禁令|管制|关税|制裁|法案)",
    r"(解除|放宽|豁免).{0,8}(限制|禁令|管制|关税|制裁)",
    r"(没有|暂无|暂不|无|推迟|否认).{0,8}(降息|降准|增持|回购|宽松|计划|打算)",
)


def classify_news_impact(text: str) -> dict | None:
    """识别财经快讯对持仓/核心赛道的重大利空或利好，返回结构化影响分级与解读。"""
    s = str(text or "").strip()
    if not s:
        return None
    if any(re.search(pat, s) for pat in _NEGATION_PATTERNS):
        return None
    sl = s.lower()
    has_any = lambda terms: any(t.lower() in sl for t in terms)

    ai_bear_regex = bool(re.search(r"(降低|减少|削减|压缩|节省).{0,10}(硬件投入|算力投入|算力需求|资本开支|capex)", sl))
    if has_any(_AI_HW_TERMS) and (has_any(_AI_BEAR_TERMS) or ai_bear_regex):
        return {
            "level": "BEARISH",
            "tag": "【重大利空·海外算力】",
            "advice": "警惕高位算力/光模块 CapEx 或砍单冲击，优先防守，禁止盘中盲目抄底。",
        }
    if has_any(_SEMI_TERMS) and has_any(_SEMI_BEAR_TERMS):
        return {
            "level": "BEARISH",
            "tag": "【重大利空·半导体产能】",
            "advice": "设备/光刻机受限短期压制流片与扩产需求，先按利空防守，不盲目当国产替代利好追买。",
        }
    if has_any(_MACRO_BEAR_TERMS):
        return {
            "level": "BEARISH",
            "tag": "【宏观利空】",
            "advice": "外部宏观/关税冲击，注意控制仓位与回撤。",
        }
    if has_any(_POLICY_BULL_TERMS) and has_any(_POLICY_BULL_ACT):
        return {
            "level": "BULLISH",
            "tag": "【重大利好·政策稳市】",
            "advice": "关注宽基 ETF 放量与情绪修复强度，确认承接再择机跟随。",
        }
    if has_any(_IND_TERMS) and has_any(_IND_BULL_ACT):
        return {
            "level": "BULLISH",
            "tag": "【产业利好】",
            "advice": "关注对应主线及池哥哥核心池开盘/盘中分时承接，防高开替先手接盘。",
        }
    return None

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
    triggered = (pool_mult >= 1.5 and total_amt >= 50.0)
    summary = f"大资金进场托底：几大宽基合计成交 {total_amt:.1f}亿（相当于平时同时点的 **{pool_mult:.2f}倍**）"
    if surges:
        top_txt = "、".join(f"{n}({m:.1f}倍/{p:+.2f}%)" for m, n, _, p in surges[:3])
        summary += f"｜领衔放量：{top_txt}"
    return {
        "ready": total_expected > 0,
        "triggered": triggered,
        "pool_mult": round(pool_mult, 2),
        "pool_amt_yi": round(total_amt, 1),
        "surges": surges[:4],
        "summary": summary,
    }


_CLS_LAST_ERR_TS = 0.0


def _fetch_cls_raw(rn: int = 20) -> list[dict]:
    global _CLS_LAST_ERR_TS
    urls = (
        f"https://www.cls.cn/nodeapi/telegraphList?app=CailianpressWeb&os=web&rn={rn}&sv=7.7.5",
        f"https://www.cls.cn/v1/roll/get_roll_list?app=CailianpressWeb&os=web&rn={rn}&sv=7.7.5",
        f"https://www.cls.cn/nodeapi/updateTelegraphList?app=CailianpressWeb&os=web&rn={rn}&sv=7.7.5",
    )
    last_exc: Exception | None = None
    for url in urls:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://www.cls.cn/telegraph"})
        try:
            with urllib.request.urlopen(req, timeout=8, context=SSL_CTX) as r:
                payload = json.loads(r.read().decode("utf-8", errors="ignore"))
            rows = (payload.get("data") or {}).get("roll_data") or []
            if rows:
                return rows
        except Exception as exc:
            last_exc = exc
            continue
    now_ts = time.time()
    if last_exc is not None and now_ts - _CLS_LAST_ERR_TS >= 600:
        _CLS_LAST_ERR_TS = now_ts
        print(f"[财联社快讯异常，已降级金十主源] {last_exc}", flush=True)
    return []


def _fetch_jin10_raw() -> list[dict]:
    url = "https://flash-api.jin10.com/get_flash_list?channel=-8200&vip=1"
    headers = {
        "User-Agent": UA,
        "Referer": "https://www.jin10.com/",
        "x-app-id": "bVBF4FyRTn5NJF5n",
        "x-version": "1.0.0",
    }
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=8, context=SSL_CTX) as r:
            payload = json.loads(r.read().decode("utf-8", errors="ignore"))
        return payload.get("data") or []
    except Exception:
        return []


def fetch_cls_keyword_news(last_id: int) -> tuple[int, list[dict]]:
    """拉取财联社最新电报并按关键词与利空/利好规则过滤，返回 (最新id, 命中新消息列表)。"""
    roll = _fetch_cls_raw(rn=20)
    if not roll:
        return last_id, []

    max_id = max(int(item.get("id") or 0) for item in roll)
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
        matched = [kw for kw in CLS_KEYWORDS if kw.lower() in full_txt.lower()]
        impact = classify_news_impact(full_txt)
        if matched or impact:
            ctime = int(item.get("ctime") or time.time())
            t_str = datetime.fromtimestamp(ctime, BJ_TZ).strftime("%H:%M")
            hits.append({
                "id": iid,
                "source": "财联社",
                "time": t_str,
                "keywords": matched[:3],
                "impact": impact,
                "text": (title + "：" + content if title and title not in content else content)[:220],
            })
    return max(max_id, last_id), hits


def fetch_jin10_keyword_news(last_id: str) -> tuple[str, list[dict]]:
    """拉取金十数据实时快讯并按关键词与利空/利好规则过滤，返回 (最新id, 命中新消息列表)。"""
    items = _fetch_jin10_raw()
    if not items:
        return last_id, []

    valid = [it for it in items if str(it.get("id") or "")]
    if not valid:
        return last_id, []
    newest_id = max(str(it["id"]) for it in valid)
    if not last_id:
        return newest_id, []

    hits = []
    for it in sorted(valid, key=lambda x: str(x["id"])):  # 金十 ID 按时间戳前缀递增
        iid = str(it["id"])
        if iid <= last_id:
            continue
        data_node = it.get("data") or {}
        raw_txt = str(data_node.get("content") or data_node.get("title") or "")
        clean = re.sub(r"<[^>]+>", "", raw_txt).strip()
        if not clean:
            continue
        matched = [kw for kw in CLS_KEYWORDS if kw.lower() in clean.lower()]
        impact = classify_news_impact(clean)
        if matched or impact:
            t_raw = str(it.get("time") or "")
            t_str = t_raw[11:16] if len(t_raw) >= 16 else datetime.now(BJ_TZ).strftime("%H:%M")
            hits.append({
                "id": iid,
                "source": "金十数据",
                "time": t_str,
                "keywords": matched[:3],
                "impact": impact,
                "text": clean[:220],
            })
    return max(newest_id, last_id), hits


def scan_overnight_major_news(now_bj: datetime | None = None, lookback_hours: float = 18.5) -> dict:
    """扫描昨日盘后(15:00)至今(09:00-09:15)的财联社 + 金十数据重大利空/利好快讯。"""
    now = now_bj or datetime.now(BJ_TZ)
    cutoff_ts = (now - timedelta(hours=lookback_hours)).timestamp()
    bearish: list[dict] = []
    bullish: list[dict] = []
    seen_sigs: set[str] = set()

    def _ingest(src: str, t_str: str, text: str, ts_val: float) -> None:
        if ts_val > 0 and ts_val < cutoff_ts:
            return
        imp = classify_news_impact(text)
        if not imp:
            return
        sig = re.sub(r"\s+", "", text)[:28]
        if sig in seen_sigs:
            return
        seen_sigs.add(sig)
        rec = {"source": src, "time": t_str, "text": text[:180], "impact": imp}
        if imp["level"] == "BEARISH":
            bearish.append(rec)
        elif imp["level"] == "BULLISH":
            bullish.append(rec)

    for item in _fetch_cls_raw(rn=60):
        ctime = float(item.get("ctime") or 0)
        title = str(item.get("title") or "").strip()
        content = re.sub(r"<[^>]+>", "", str(item.get("content") or "")).strip()
        txt = (title + "：" + content) if (title and title not in content) else content
        t_str = datetime.fromtimestamp(ctime, BJ_TZ).strftime("%m-%d %H:%M") if ctime > 0 else ""
        _ingest("财联社", t_str, txt, ctime)

    # 已下线金十隔夜扫描（外汇/贵金属噪音过多且多空易误判），仅保留财联社主源
    return {"bearish": bearish[:6], "bullish": bullish[:6]}


def format_overnight_news_block(digest: dict | None = None) -> str:
    """将隔夜重大利空/利好扫描结果格式化为盘前播报 Markdown 段落。"""
    d = digest if digest is not None else scan_overnight_major_news()
    bearish = d.get("bearish") or []
    bullish = d.get("bullish") or []
    if not bearish and not bullish:
        return "### 隔夜舆情雷达（财联社 + 金十）\n- 昨日盘后至今未监测到针对核心赛道的重大利空或利好快讯。"
    lines = ["### 隔夜舆情雷达（财联社 + 金十｜昨日盘后至今）"]
    if bearish:
        lines.append("- **⚠️ 重大利空预警**：")
        for r in bearish[:4]:
            imp = r["impact"]
            lines.append(f"  - {imp['tag']} [{r['source']} {r['time']}] {r['text']}（{imp['advice']}）")
    if bullish:
        lines.append("- **🔥 重大利好催化**：")
        for r in bullish[:4]:
            imp = r["impact"]
            lines.append(f"  - {imp['tag']} [{r['source']} {r['time']}] {r['text']}（{imp['advice']}）")
    return "\n".join(lines)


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


def fetch_us_overnight() -> dict[str, float]:
    us_map = {"NVDA": "usNVDA", "COHR": "usCOHR", "SOXX": "usSOXX", "QQQ": "usQQQ"}
    res: dict[str, float] = {}
    try:
        req = urllib.request.Request(f"https://qt.gtimg.cn/q={','.join(us_map.values())}", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=8, context=SSL_CTX) as r:
            raw = r.read().decode("gbk", errors="ignore")
        for line in raw.strip().splitlines():
            if "=" in line and "~" in line:
                parts = line.split('"')[1].split("~")
                if len(parts) > 32:
                    res[parts[2].split(".")[0].upper()] = float(parts[32] or 0.0)
    except Exception:
        pass
    missing = [k for k in us_map if k not in res]
    if missing:
        try:
            sina_codes = [f"gb_{k.lower()}" for k in missing]
            req = urllib.request.Request(
                f"https://hq.sinajs.cn/list={','.join(sina_codes)}",
                headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"},
            )
            with urllib.request.urlopen(req, timeout=8, context=SSL_CTX) as r:
                raw = r.read().decode("gbk", errors="ignore")
            for line in raw.strip().splitlines():
                if "=" not in line or '"' not in line:
                    continue
                key = line.split("=", 1)[0].replace("var hq_str_gb_", "").strip().upper()
                body = line.split('"', 2)[1]
                parts = body.split(",") if body else []
                if len(parts) > 2:
                    res[key] = float(parts[2] or 0.0)
        except Exception:
            pass
    return res
