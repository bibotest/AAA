#!/usr/bin/env python3
"""V3.6 实战升级脚本（修复 V3.5.2 细节 + 全板块异动雷达 + 17:00/手动分钟K分析 + BaoStock历史5m抓取）
严禁触碰本地 config.py，不创建任何 Windows 计划任务。
"""
from __future__ import annotations

import py_compile
from pathlib import Path

BASE = Path(__file__).resolve().parent


def patch_file(rel: str, replacements: list[tuple[str, str]], label: str) -> None:
    p = BASE / rel
    text = p.read_text(encoding="utf-8")
    changed = 0
    for old, new in replacements:
        if new in text:
            continue
        if old not in text:
            raise RuntimeError(f"{rel} 未找到待替换片段: {old[:70]!r}")
        text = text.replace(old, new, 1)
        changed += 1
    p.write_text(text, encoding="utf-8", newline="\n")
    py_compile.compile(str(p), doraise=True)
    print(f"  [OK] {rel} ({label}, {changed}处更新)")


def write_new_file(rel: str, content: str, label: str, compile_py: bool = True) -> None:
    p = BASE / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8", newline="\n")
    if compile_py:
        py_compile.compile(str(p), doraise=True)
    print(f"  [OK] {rel} ({label})")


SECTOR_RADAR_CODE = r'''#!/usr/bin/env python3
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
'''

SYNC_MINUTES_CODE = r'''#!/usr/bin/env python3
"""盘后 17:00 或手动运行：拉取当日 1 分钟 K 线，自动合成 5/15/60m 并输出复盘报告，分析完自动清理原始分钟数据。

用法：
  python sync_daily_minutes.py            # 默认核心池（持仓+观察池+当日涨停/异动前排，约2~3分钟），分析完删除临时数据
  python sync_daily_minutes.py --full     # 拉取全市场 5200+ 只当日 1 分钟 K（安全防503限流，约1.8~2.5小时），分析完删除临时数据
  python sync_daily_minutes.py --keep     # 保留压缩后的 Parquet 归档文件不删除
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import ssl
import time
import urllib.request
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import certifi
import pandas as pd

try:
    import config as cfg
except Exception:
    cfg = None

BJ_TZ = timezone(timedelta(hours=8))
BASE_DIR = Path(__file__).resolve().parent
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
SSL_CTX = ssl.create_default_context(cafile=certifi.where())

EM_1M_URL = (
    "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    "?secid={secid}&fields1=f1,f2,f3,f4,f5,f6"
    "&fields2=f51,f52,f53,f54,f55,f56,f57,f58"
    "&klt=1&fqt=1&end=20500101&lmt=240"
)


def to_em_secid(code: str) -> str:
    """支持 sh600000 / sz000001 / 600000.SH / 600000 四种格式转为东财 secid。"""
    c = code.strip().lower()
    if c.startswith("sh"):
        return f"1.{c[2:]}"
    if c.startswith("sz"):
        return f"0.{c[2:]}"
    if "." in c:
        num, mkt = c.split(".", 1)
        return f"{'1' if mkt == 'sh' else '0'}.{num}"
    return f"{'1' if c.startswith(('5', '6')) else '0'}.{c}"


def fetch_1m_bars(secid: str, retries: int = 3, base_sleep: float = 1.25) -> tuple[str, list[str]]:
    """礼貌拉取单只标的当日 240 根 1 分钟 K 线，遇 503 自动指数退避。"""
    url = EM_1M_URL.format(secid=secid)
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"})
            with urllib.request.urlopen(req, timeout=10, context=SSL_CTX) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            node = data.get("data") or {}
            name = str(node.get("name") or secid)
            klines = node.get("klines") or []
            return name, klines
        except Exception as exc:
            last_err = exc
            time.sleep(base_sleep * (2 ** attempt) + 1.0)
    raise RuntimeError(f"拉取 {secid} 失败: {last_err}")


def parse_and_analyze_1m(klines: list[str], target_date: str | None = None) -> dict[str, Any] | None:
    """解析 1 分钟 K 线并合成 5m/15m/60m 统计指标（VWAP、均价上方占比、5m最大脉冲、日内高低时点）。"""
    rows = []
    for line in klines:
        parts = line.split(",")
        if len(parts) < 7:
            continue
        ts = parts[0]
        if target_date and not ts.startswith(target_date):
            continue
        rows.append((ts, float(parts[1]), float(parts[2]), float(parts[3]), float(parts[4]), float(parts[5]), float(parts[6])))
    if not rows:
        return None

    df = pd.DataFrame(rows, columns=["ts", "open", "close", "high", "low", "vol", "amt"])
    df["dt"] = pd.to_datetime(df["ts"])
    df["cum_vol"] = df["vol"].cumsum()
    df["cum_amt"] = df["amt"].cumsum()
    df["vwap"] = (df["cum_amt"] / (df["cum_vol"] * 100.0)).where(df["cum_vol"] > 0, df["close"])
    df["vwap_dev"] = (df["close"] / df["vwap"] - 1.0) * 100.0

    # 合成 5m / 15m / 60m 周期（纯内存重采样，零额外网络请求）
    idx = df.set_index("dt")
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "vol": "sum", "amt": "sum"}
    bars_5m = idx.resample("5min", label="right", closed="right").agg(agg).dropna()
    bars_15m = idx.resample("15min", label="right", closed="right").agg(agg).dropna()
    bars_60m = idx.resample("60min", label="right", closed="right").agg(agg).dropna()

    open_p = float(df["open"].iloc[0])
    close_p = float(df["close"].iloc[-1])
    hi_idx = int(df["high"].idxmax())
    lo_idx = int(df["low"].idxmin())
    max_5m_jump = float(((bars_5m["close"] / bars_5m["open"] - 1.0) * 100.0).max()) if not bars_5m.empty else 0.0

    return {
        "date": df["ts"].iloc[-1][:10],
        "bars_1m": len(df),
        "bars_5m": len(bars_5m),
        "bars_15m": len(bars_15m),
        "bars_60m": len(bars_60m),
        "open": open_p,
        "close": close_p,
        "high": float(df["high"].iloc[hi_idx]),
        "high_time": df["ts"].iloc[hi_idx][11:16],
        "low": float(df["low"].iloc[lo_idx]),
        "low_time": df["ts"].iloc[lo_idx][11:16],
        "vwap": round(float(df["vwap"].iloc[-1]), 3),
        "amt_yi": round(float(df["cum_amt"].iloc[-1]) / 1e8, 2),
        "above_vwap_pct": round(float((df["close"] >= df["vwap"]).mean() * 100.0), 1),
        "max_vwap_dev": round(float(df["vwap_dev"].max()), 2),
        "min_vwap_dev": round(float(df["vwap_dev"].min()), 2),
        "max_5m_jump": round(max_5m_jump, 2),
        "intraday_ret": round((close_p / open_p - 1.0) * 100.0, 2) if open_p > 0 else 0.0,
        "df_1m": df[["ts", "open", "close", "high", "low", "vol", "amt", "vwap"]],
    }




def simulate_holding_v36(
    df_1m: pd.DataFrame,
    *,
    prev_close: float,
    ma55_60m: float = 0.0,
    ma55_d: float = 0.0,
    hi10: float = 0.0,
    is_etf: bool = False,
    allow_pos_t: bool = False,
    rebound: bool = False,
    stop_pct: float = -5.0,
    rev_t_vwap: float = 2.0,
    pos_t_vwap: float = -2.0,
    weight_pct: float = 10.0,
) -> dict[str, Any]:
    """用当日 1 分钟 K 线按 V3.6 规则逐分钟模拟持仓做 T，返回触发信号与模拟增厚收益。"""
    if df_1m.empty or prev_close <= 0:
        return {"bh_ret": 0.0, "t_alpha_acct": 0.0, "signals": []}

    closes = df_1m["close"].astype(float).tolist()
    vwaps = df_1m["vwap"].astype(float).tolist()
    ts_list = df_1m["ts"].astype(str).tolist()
    pcts = [(c / prev_close - 1.0) * 100.0 for c in closes]
    close_end = closes[-1]
    bh_ret = (close_end / prev_close - 1.0) * 100.0

    signals: list[str] = []
    t_alpha_acct = 0.0
    dip_sent = False
    pos_t: dict[str, Any] | None = None
    last_rev_idx, last_rev_p = -999, None

    for i, (ts, c, vw, pct) in enumerate(zip(ts_list, closes, vwaps, pcts)):
        hm = int(ts[11:13]) * 100 + int(ts[14:16])
        vdev = (c / vw - 1.0) * 100.0 if vw > 0 else 0.0
        d5 = pct - pcts[max(0, i - 5)]

        if pct <= stop_pct:
            signals.append(f"{ts[11:16]} 风控止损@{c:.3f}({pct:+.2f}%)")
            break

        if (not dip_sent) and rebound and (930 <= hm <= 1030) and (pct <= -1.0):
            dip_sent = True
            pos_t = {"entry": c, "peak": c, "seen_vwap": c >= vw, "done": False, "t": ts[11:16]}
            signals.append(f"{ts[11:16]} B反水下正T@{c:.3f}({pct:+.2f}%)")

        if pos_t and not pos_t["done"]:
            pos_t["peak"] = max(pos_t["peak"], c)
            if c >= vw:
                pos_t["seen_vwap"] = True
            gain = (c / pos_t["entry"] - 1.0) * 100.0
            pb = (1.0 - c / pos_t["peak"]) * 100.0 if pos_t["peak"] > 0 else 0.0
            res_hit = any(v > pos_t["entry"] and pos_t["peak"] >= v * 0.994 for v in (ma55_60m, ma55_d, hi10) if v > 0)
            exit_ok = False
            if gain > 0.3:
                if res_hit and (d5 <= -0.25 or pb >= (0.35 if is_etf else 0.55)):
                    exit_ok = True
                elif pos_t["seen_vwap"] and c < vw and d5 <= -0.20:
                    exit_ok = True
                elif pb >= (0.45 if is_etf else 0.70) and d5 <= -0.35:
                    exit_ok = True
                elif hm >= 1445:
                    exit_ok = True
            if exit_ok:
                pos_t["done"] = True
                t_alpha_acct += 0.05 * gain
                signals.append(f"{ts[11:16]} 正T兑现@{c:.3f}(T盈{gain:+.2f}%)")

        eff_rev = min(rev_t_vwap, 1.6) if (not allow_pos_t and not is_etf) else rev_t_vwap
        hit_vwap = ((vdev >= eff_rev) and (pct >= (1.2 if is_etf else 2.0))) or (
            (not allow_pos_t) and (not is_etf) and (pct >= 3.0) and (d5 <= -0.25)
        )
        hit_m60 = (
            (not allow_pos_t) and (hm >= 940) and (ma55_60m > 0)
            and (prev_close < ma55_60m * 0.998)
            and (c >= ma55_60m * 0.995)
            and (pct >= (0.8 if is_etf else 1.5))
        )
        if hit_vwap or hit_m60:
            moved = (last_rev_p is None) or (abs(c / last_rev_p - 1.0) * 100.0 >= 1.2)
            if moved and (i - last_rev_idx >= 15):
                last_rev_idx, last_rev_p = i, c
                sell_w = max(3.0, round(weight_pct / (2.0 if not allow_pos_t else 3.0)))
                saved = (c - close_end) / prev_close * 100.0
                t_alpha_acct += (sell_w / 100.0) * saved
                signals.append(f"{ts[11:16]} 反T卖{sell_w:.0f}%@{c:.3f}(较收盘{saved:+.2f}%)")

    return {
        "bh_ret": round(bh_ret, 2),
        "t_alpha_acct": round(t_alpha_acct, 3),
        "signals": signals,
    }


def collect_target_codes(full_market: bool = False) -> list[tuple[str, str]]:
    """收集待拉取标的清单：(secid, label)。"""
    seen: set[str] = set()
    targets: list[tuple[str, str]] = []

    def add(code: str, label: str = "") -> None:
        sid = to_em_secid(code)
        if sid not in seen:
            seen.add(sid)
            targets.append((sid, label or code))

    if cfg is not None:
        for h in getattr(cfg, "HOLDINGS", []) or []:
            add(h["tx_code"], h.get("name", h["tx_code"]))
        wl_path = getattr(cfg, "WATCHLIST_PATH", "")
        if wl_path and os.path.exists(wl_path):
            try:
                wl = json.loads(Path(wl_path).read_text(encoding="utf-8"))
                for w in wl.get("watchlist", []):
                    add(w["tx_code"], w.get("name", w["tx_code"]))
            except Exception:
                pass

    if full_market and cfg is not None:
        db_path = getattr(cfg, "DB_PATH", "")
        if db_path and os.path.exists(db_path):
            with closing(sqlite3.connect(db_path)) as conn:
                latest = conn.execute("SELECT MAX(trade_date) FROM daily_bars").fetchone()
                if latest and latest[0]:
                    rows = conn.execute(
                        "SELECT DISTINCT symbol FROM daily_bars WHERE trade_date = ?", (latest[0],)
                    ).fetchall()
                    for (sym,) in rows:
                        if sym[:2] in ("00", "30", "60", "68"):
                            add(sym, sym)
    return targets


def run_daily_minute_review(
    *,
    full_market: bool = False,
    keep_raw: bool = False,
    sleep_sec: float = 1.25,
    push_fn: Callable[[str, str], bool] | None = None,
) -> Path:
    """执行盘后分钟 K 拉取、分析、生成简报，并在默认模式下自动删除原始临时数据。"""
    today = datetime.now(BJ_TZ).strftime("%Y-%m-%d")
    tmp_dir = BASE_DIR / "tmp_minutes" / today
    tmp_dir.mkdir(parents=True, exist_ok=True)
    targets = collect_target_codes(full_market=full_market)
    mode_lbl = "全市场" if full_market else "核心池"
    print(f"[分钟复盘] 开始拉取 {today} {mode_lbl}（共 {len(targets)} 只，礼貌间隔 {sleep_sec}s）...", flush=True)

    holdings_by_sid = {to_em_secid(h["tx_code"]): h for h in (getattr(cfg, "HOLDINGS", []) or [])} if cfg else {}
    pos_weights_map = (getattr(cfg, "POSITION_WEIGHTS", None) or {}) if cfg else {}
    baselines_by_sid: dict[str, dict[str, Any]] = {}
    try:
        from trend_model_lab import get_core_trend_snapshot
        db_p = getattr(cfg, "DB_PATH", "") if cfg else ""
        if db_p and os.path.exists(db_p):
            for h in (getattr(cfg, "HOLDINGS", []) or []):
                snap = get_core_trend_snapshot(db_p, h["tx_code"])
                if isinstance(snap, dict):
                    baselines_by_sid[to_em_secid(h["tx_code"])] = snap
    except Exception:
        pass
    holding_sims: list[tuple[str, dict[str, Any]]] = []
    summaries: list[dict[str, Any]] = []
    frames: list[pd.DataFrame] = []
    failed = 0
    for idx, (sid, label) in enumerate(targets, 1):
        try:
            name, klines = fetch_1m_bars(sid, base_sleep=sleep_sec)
            res = parse_and_analyze_1m(klines, target_date=today)
            if res:
                df_1m = res.pop("df_1m")
                res["secid"] = sid
                res["name"] = name or label
                # 若属于当前持仓，自动用当日 1 分钟 K 跑 V3.6 盘中做 T 回测
                h_cfg = holdings_by_sid.get(sid)
                if h_cfg is not None:
                    b_info = baselines_by_sid.get(sid, {})
                    pc = float(b_info.get("prev_close") or res["open"])
                    sim = simulate_holding_v36(
                        df_1m,
                        prev_close=pc,
                        ma55_60m=float(b_info.get("ma55_60m") or 0.0),
                        ma55_d=float(b_info.get("ma55_d") or 0.0),
                        hi10=float(b_info.get("hi10") or 0.0),
                        is_etf=h_cfg["tx_code"].startswith(("sh5", "sz1")),
                        allow_pos_t=bool(b_info.get("allow_pos_t", False)),
                        rebound=bool(b_info.get("rebound", False)),
                        stop_pct=float(h_cfg.get("stop_pct", -5.0)),
                        rev_t_vwap=float(h_cfg.get("rev_t_vwap", 2.0)),
                        pos_t_vwap=float(h_cfg.get("pos_t_vwap", -2.0)),
                        weight_pct=float(pos_weights_map.get(h_cfg["tx_code"], 10.0)),
                    )
                    res["v36_sim"] = sim
                    holding_sims.append((res["name"], sim))
                summaries.append(res)
                if keep_raw:
                    df_1m.insert(0, "secid", sid)
                    frames.append(df_1m)
        except Exception as exc:
            failed += 1
            print(f"  [跳过] {label}({sid}): {exc}", flush=True)
        if idx < len(targets):
            time.sleep(sleep_sec)

    # 生成精简复盘报告（永久留存纯文本摘要，体积仅几 KB）
    summaries.sort(key=lambda x: x["intraday_ret"], reverse=True)
    report_path = BASE_DIR / f"daily_minute_review_{today}.md"
    lines = [
        f"# {today} 盘后分钟 K 线复盘报告（{mode_lbl}）",
        f"- 成功分析：**{len(summaries)}** 只｜失败跳过：{failed} 只",
        f"- 原始分钟数据：{'已保留为 Parquet' if keep_raw else '分析完成后已自动清理'}",
        "",
        "| 标的 | 开 / 高(@时点) / 低(@时点) / 收 | 日内涨跌 | 均价上方占比 | 均价偏离区间 | 5m最大脉冲 | 成交额(亿) |",
        "| :--- | :--- | ---: | ---: | :--- | ---: | ---: |",
    ]
    for s in summaries[:40]:
        lines.append(
            f"| {s['name']} | {s['open']:.3f} / {s['high']:.3f}({s['high_time']}) / {s['low']:.3f}({s['low_time']}) / {s['close']:.3f} "
            f"| {s['intraday_ret']:+.2f}% | {s['above_vwap_pct']:.0f}% | {s['min_vwap_dev']:+.2f}% ~ {s['max_vwap_dev']:+.2f}% "
            f"| {s['max_5m_jump']:+.2f}% | {s['amt_yi']:.2f} |"
        )
    if holding_sims:
        total_alpha = sum(s["t_alpha_acct"] for _, s in holding_sims)
        lines.extend([
            "",
            f"## 持仓 V3.6 盘中分钟级策略回测（模拟做 T 合计账户增厚：{total_alpha:+.3f}%）",
            "",
            "| 持仓 | 不动收益 | 模拟做T账户贡献 | 触发信号流水 |",
            "| :--- | ---: | ---: | :--- |",
        ])
        for h_name, sim in holding_sims:
            sig_txt = "；".join(sim["signals"]) if sim["signals"] else "全天静默"
            lines.append(f"| {h_name} | {sim['bh_ret']:+.2f}% | {sim['t_alpha_acct']:+.3f}% | {sig_txt} |")
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    if keep_raw and frames:
        pq_path = BASE_DIR / f"minutes_1m_{today}_{'full' if full_market else 'core'}.parquet"
        pd.concat(frames, ignore_index=True).to_parquet(pq_path, index=False)
        print(f"[分钟复盘] 已保存归档: {pq_path.name}", flush=True)

    # 按用户要求：分析完后删除临时目录
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)
        print(f"[分钟复盘] 已自动清理临时分钟数据目录。", flush=True)

    if push_fn and summaries:
        top_lines = "\n".join(
            f"- **{s['name']}**：日内 {s['intraday_ret']:+.2f}%｜均价上方 {s['above_vwap_pct']:.0f}%｜5m脉冲 {s['max_5m_jump']:+.2f}%"
            for s in summaries[:6]
        )
        push_fn(
            f"【17:00盘后分钟复盘】已分析 {len(summaries)} 只（{mode_lbl}）",
            f"已完成 {today} 1m/5m/15m/60m 分钟级统计，原始临时数据已自动清理，报告已保存至 `{report_path.name}`。\n\n{top_lines}",
        )
    return report_path


def main() -> None:
    ap = argparse.ArgumentParser(description="盘后 17:00 / 手动分钟 K 拉取与复盘分析")
    ap.add_argument("--full", action="store_true", help="拉取全市场 5200+ 只（耗时约 2 小时）")
    ap.add_argument("--keep", action="store_true", help="保留压缩后的 Parquet 文件（默认分析完自动清理）")
    ap.add_argument("--sleep", type=float, default=1.25, help="单只请求礼貌间隔秒数（默认 1.25）")
    args = ap.parse_args()
    run_daily_minute_review(full_market=args.full, keep_raw=args.keep, sleep_sec=args.sleep)


if __name__ == "__main__":
    main()
'''

HIST_BAOSTOCK_CODE = r'''#!/usr/bin/env python3
"""使用免费 BaoStock 拉取核心池近 1~2 年 5 分钟历史 K 线，存为单个精简 Parquet（~20-40MB，不进 Git）供深度回测。

首次运行前请安装：pip install baostock pyarrow
用法：
  python fetch_hist_5m_baostock.py --years 1
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

try:
    import config as cfg
except Exception:
    cfg = None

BASE_DIR = Path(__file__).resolve().parent

DEFAULT_CORE_EXTRA = [
    "sh.510300", "sh.588000", "sz.159915",  # 核心宽基参考
]


def to_bs_code(tx_code: str) -> str:
    c = tx_code.strip().lower()
    if c.startswith(("sh", "sz")):
        return f"{c[:2]}.{c[2:]}"
    if "." in c:
        num, mkt = c.split(".", 1)
        return f"{mkt}.{num}"
    return f"{'sh' if c.startswith(('5', '6')) else 'sz'}.{c}"


def main() -> None:
    ap = argparse.ArgumentParser(description="BaoStock 免费拉取核心池 5 分钟历史 K 线")
    ap.add_argument("--years", type=int, default=1, help="回溯年数（建议 1~2 年，默认 1）")
    ap.add_argument("--freq", default="5", choices=("5", "15", "30", "60"), help="分钟周期（默认 5）")
    args = ap.parse_args()

    try:
        import baostock as bs
    except ImportError as exc:
        raise SystemExit("请先安装 baostock：pip install baostock pyarrow") from exc

    codes: list[str] = []
    if cfg is not None:
        for h in getattr(cfg, "HOLDINGS", []) or []:
            bc = to_bs_code(h["tx_code"])
            if bc not in codes:
                codes.append(bc)
    for extra in DEFAULT_CORE_EXTRA:
        if extra not in codes:
            codes.append(extra)

    end_dt = datetime.now().strftime("%Y-%m-%d")
    start_dt = (datetime.now() - timedelta(days=365 * args.years)).strftime("%Y-%m-%d")
    print(f"[BaoStock] 登录并拉取 {len(codes)} 只标的 {start_dt} ~ {end_dt} 的 {args.freq} 分钟 K 线...", flush=True)

    lg = bs.login()
    if lg.error_code != "0":
        raise SystemExit(f"BaoStock 登录失败: {lg.error_msg}")

    frames: list[pd.DataFrame] = []
    try:
        for idx, code in enumerate(codes, 1):
            rs = bs.query_history_k_data_plus(
                code,
                "date,time,code,open,high,low,close,volume,amount",
                start_date=start_dt,
                end_date=end_dt,
                frequency=args.freq,
                adjustflag="2",  # 前复权
            )
            rows = []
            while rs.error_code == "0" and rs.next():
                rows.append(rs.get_row_data())
            if rows:
                df = pd.DataFrame(rows, columns=rs.fields)
                for col in ("open", "high", "low", "close", "volume", "amount"):
                    df[col] = pd.to_numeric(df[col], errors="coerce")
                frames.append(df)
                print(f"  [{idx}/{len(codes)}] {code}: {len(df)} 根", flush=True)
            else:
                print(f"  [{idx}/{len(codes)}] {code}: 无数据（ETF 若无分钟线将跳过）", flush=True)
    finally:
        bs.logout()

    if not frames:
        raise SystemExit("未拉取到任何历史分钟数据。")

    out_path = BASE_DIR / f"hist_{args.freq}m_core_{args.years}y.parquet"
    full_df = pd.concat(frames, ignore_index=True)
    full_df.to_parquet(out_path, index=False)
    size_mb = out_path.stat().st_size / (1024 * 1024)
    print(f"[完成] 共 {len(full_df):,} 行，已保存至 {out_path.name}（{size_mb:.2f} MB，已自动 .gitignore 不进 Git）", flush=True)


if __name__ == "__main__":
    main()
'''

TEST_V36_CODE = r'''"""V3.6 离线单元测试：覆盖 DIP 状态修复、60m MA55 压力方向、板块异动雷达、分钟K重采样分析。"""
import unittest

import sector_radar as sr
import sync_daily_minutes as sm


class V36UnitTest(unittest.TestCase):
    def test_detect_sector_anomalies(self):
        boards = [
            {"code": "BK01", "name": "网络安全", "type": "概念", "pct": 3.5, "amt_yi": 180.0},
            {"code": "BK02", "name": "银行", "type": "行业", "pct": 0.4, "amt_yi": 200.0},
        ]
        hits = sr.detect_sector_anomalies(boards, {"BK01": 2.4, "BK02": 0.2})
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["code"], "BK01")
        self.assertAlmostEqual(hits[0]["delta"], 1.1)

    def test_pick_board_leaders_anti_chase(self):
        constituents = [
            {"code": "688489", "name": "三未信安", "price": 55.8, "pct": 20.0, "amt_yi": 4.7, "above_mid": True},
            {"code": "002268", "name": "电科网安", "price": 28.5, "pct": 3.4, "amt_yi": 12.0, "above_mid": True},
            {"code": "300999", "name": "高位追涨", "price": 50.0, "pct": 4.2, "amt_yi": 8.0, "above_mid": True},
            {"code": "000001", "name": "缩量小票", "price": 10.0, "pct": 2.5, "amt_yi": 0.6, "above_mid": True},
        ]
        low_pos = {"002268": 4.5, "000001": 1.2}
        bench, picks = sr.pick_board_leaders(constituents, low_pos, max_picks=2)
        self.assertEqual(bench["code"], "688489")
        self.assertEqual([p["code"] for p in picks], ["002268"])

    def test_parse_and_analyze_1m(self):
        klines = [
            "2026-12-21 09:31,10.00,10.10,10.15,9.95,1000,1005000.0,2.0",
            "2026-12-21 09:32,10.10,10.20,10.25,10.08,1200,1220000.0,1.7",
            "2026-12-21 09:36,10.20,10.30,10.32,10.18,1500,1540000.0,1.4",
        ]
        res = sm.parse_and_analyze_1m(klines, target_date="2026-12-21")
        self.assertIsNotNone(res)
        self.assertEqual(res["bars_1m"], 3)
        self.assertEqual(res["bars_5m"], 2)
        self.assertAlmostEqual(res["intraday_ret"], 3.0)
        self.assertEqual(res["high_time"], "09:36")

    def test_simulate_holding_v36_dip_and_exit(self):
        klines = [
            "2026-12-21 09:31,100.0,100.0,100.5,99.5,1000,10000000.0,1.0",
            "2026-12-21 10:15,99.0,98.9,99.2,98.8,1000,9890000.0,0.4",
            "2026-12-21 11:00,100.5,101.2,101.5,100.2,1000,10120000.0,1.3",
            "2026-12-21 11:05,100.0,99.8,100.1,99.7,1000,9980000.0,0.4",
            "2026-12-21 15:00,99.0,98.5,99.1,98.4,1000,9850000.0,0.7",
        ]
        res = sm.parse_and_analyze_1m(klines, target_date="2026-12-21")
        sim = sm.simulate_holding_v36(
            res["df_1m"], prev_close=100.0, rebound=True, allow_pos_t=False, weight_pct=30.0
        )
        self.assertGreater(sim["t_alpha_acct"], 0.0)
        self.assertTrue(any("B反水下正T" in s for s in sim["signals"]))
        self.assertTrue(any("正T兑现" in s for s in sim["signals"]))

    def test_secid_mapping(self):
        self.assertEqual(sm.to_em_secid("sh588170"), "1.588170")
        self.assertEqual(sm.to_em_secid("sz300502"), "0.300502")
        self.assertEqual(sm.to_em_secid("688521.SH"), "1.688521")


if __name__ == "__main__":
    unittest.main()
'''


def main() -> None:
    print("=== 1. 写入 V3.6 新增模块（不动本地 config.py）===")
    write_new_file("sector_radar.py", SECTOR_RADAR_CODE, "V3.6 全板块异动雷达")
    write_new_file("sync_daily_minutes.py", SYNC_MINUTES_CODE, "17:00/手动分钟K拉取与自动清理复盘")
    write_new_file("fetch_hist_5m_baostock.py", HIST_BAOSTOCK_CODE, "BaoStock 1~2年核心池5m历史拉取")
    write_new_file("tests/test_v36.py", TEST_V36_CODE, "V3.6 离线单元测试")

    print("\n=== 2. 升级 intraday_minute_monitor.py（V3.5.2修复 + 雷达4 + 17:00盘后自动复盘）===")
    patch_file(
        "intraday_minute_monitor.py",
        [
            (
                "import sys\nimport time",
                "import sys\nimport threading\nimport time",
            ),
            (
                "from nga_wolf_monitor import poll_wolf_updates",
                "from nga_wolf_monitor import poll_wolf_updates\n"
                "from sector_radar import (\n"
                "    detect_sector_anomalies,\n"
                "    fetch_board_constituents,\n"
                "    fetch_top_sectors,\n"
                "    format_sector_alert,\n"
                "    load_low_pos_ma55_map,\n"
                "    pick_board_leaders,\n"
                ")\n"
                "from sync_daily_minutes import run_daily_minute_review",
            ),
            (
                '        "preclose_sent": False,',
                '        "preclose_sent": False,\n        "postclose_min_done": False,',
            ),
            # 修复 V3.5.2 真实 Bug：rebound.py 返回 'DIP' 而非 'OPEN_DIP'
            (
                "        if event == 'OPEN_DIP':",
                "        if event == 'DIP':",
            ),
            # 初始化雷达4计时器与低位MA55白名单缓存
            (
                "    last_news_poll, last_nga_poll = 0.0, 0.0",
                "    last_news_poll, last_nga_poll, last_sec_poll = 0.0, 0.0, 0.0\n"
                "    sec_prev_pct: dict[str, float] = {}\n"
                "    low_pos_ma55_map: dict[str, float] = {}",
            ),
            (
                "            etf_avg20 = None",
                "            etf_avg20 = None\n"
                "            sec_prev_pct = {}\n"
                "            low_pos_ma55_map = load_low_pos_ma55_map(DB_PATH, max_dist_pct=12.0)",
            ),
            # 17:00 盘后后台自动拉取核心池分钟K并清理临时数据（不弹窗、不阻塞）
            (
                "        if now.weekday() >= 5 or not ((915 <= hm <= 1131) or (1300 <= hm <= 1501)):",
                "        if now.weekday() < 5 and 1700 <= hm <= 1715 and not daily_state.get('postclose_min_done'):\n"
                "            daily_state['postclose_min_done'] = True\n"
                "            save_daily_state(daily_state)\n"
                "            threading.Thread(\n"
                "                target=run_daily_minute_review,\n"
                "                kwargs={'full_market': False, 'keep_raw': False, 'push_fn': push_wechat},\n"
                "                daemon=True,\n"
                "            ).start()\n\n"
                "        if now.weekday() >= 5 or not ((915 <= hm <= 1131) or (1300 <= hm <= 1501)):",
            ),
            # 雷达 4：全市场行业+概念板块异动雷达（每 3 分钟轮询，09:35-14:55）
            (
                "        # 盘中 60m / 15m MA55 节点推演与趋势切换预警",
                "        # 雷达 4：全市场行业+概念板块异动雷达（每 3 分钟轮询，两层输出防追高）\n"
                "        if 935 <= hm <= 1455 and (now_ts - last_sec_poll >= 180):\n"
                "            last_sec_poll = now_ts\n"
                "            try:\n"
                "                top_boards = fetch_top_sectors(pz=25)\n"
                "                sec_hits = detect_sector_anomalies(top_boards, sec_prev_pct)\n"
                "                for b in top_boards:\n"
                "                    sec_prev_pct[b['code']] = b['pct']\n"
                "                for b in sec_hits[:2]:\n"
                "                    s_key = f\"sector_radar_{b['code']}\"\n"
                "                    if not is_cooldown_ready(daily_state, s_key, cooldown=2700):\n"
                "                        continue\n"
                "                    cons = fetch_board_constituents(b['code'], pz=30)\n"
                "                    bench, picks = pick_board_leaders(cons, low_pos_ma55_map, max_picks=2)\n"
                "                    s_title, s_body = format_sector_alert(b, bench, picks, sent_note)\n"
                "                    if push_with_cooldown(daily_state, s_key, s_title, s_body, cooldown=2700):\n"
                "                        log_signal('SECTOR_ANOMALY', b['code'], b['name'], b['pct'], 0.0, b['pct'], f\"急拉{b['delta']:+.2f}%\")\n"
                "            except Exception as _sec_exc:\n"
                "                print(f\"[{now.strftime('%H:%M:%S')}] 板块异动雷达异常（已忽略）: {_sec_exc}\", flush=True)\n\n"
                "        # 盘中 60m / 15m MA55 节点推演与趋势切换预警",
            ),
            # V3.5.2 反T精确化：
            # 1) 60m MA55 压力必须是昨收在其下方（自下而上反抽遇阻）且在 09:40 之后
            # 2) 弱势个股反T均价偏离门槛微调至 <= 1.6%（或涨幅>=3.0%且5m转弱）
            (
                '            hit_vwap_rev = (q["vwap_dev"] >= h["rev_t_vwap"]) and (q["pct"] >= (1.2 if is_etf_h else 2.0))\n'
                '            hit_m60_resist = (not allow_pos_t) and (m60_ma55 > 0) and (q["price"] >= m60_ma55 * 0.995) and (q["pct"] >= (0.8 if is_etf_h else 1.5))',
                '            eff_rev_vwap = min(h["rev_t_vwap"], 1.6) if (not allow_pos_t and not is_etf_h) else h["rev_t_vwap"]\n'
                '            hit_vwap_rev = ((q["vwap_dev"] >= eff_rev_vwap) and (q["pct"] >= (1.2 if is_etf_h else 2.0))) or (\n'
                '                (not allow_pos_t) and (not is_etf_h) and (q["pct"] >= 3.0) and (d5_h <= -0.25)\n'
                '            )\n'
                '            hit_m60_resist = (\n'
                '                (not allow_pos_t) and (hm >= 940) and (m60_ma55 > 0)\n'
                '                and (q["prev_close"] < m60_ma55 * 0.998)\n'
                '                and (q["price"] >= m60_ma55 * 0.995)\n'
                '                and (q["pct"] >= (0.8 if is_etf_h else 1.5))\n'
                '            )',
            ),
        ],
        "V3.6 全面升级",
    )

    print("\n=== 3. 更新 .gitignore（避免临时分钟复盘产物进入 Git）===")
    gi = BASE / ".gitignore"
    gi_txt = gi.read_text(encoding="utf-8")
    additions = ["daily_minute_review_*.md", "tmp_minutes/"]
    new_lines = [a for a in additions if a not in gi_txt]
    if new_lines:
        gi.write_text(gi_txt.rstrip() + "\n" + "\n".join(new_lines) + "\n", encoding="utf-8", newline="\n")
        print(f"  [OK] .gitignore 新增 {len(new_lines)} 条忽略规则")
    else:
        print("  [OK] .gitignore 无需重复添加")

    print("\n=== V3.6 升级完成！请运行单元测试并推送 dev 分支 ===")


if __name__ == "__main__":
    main()