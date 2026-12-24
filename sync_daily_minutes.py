#!/usr/bin/env python3
"""盘后拉取分钟行情并生成 reports/ 下的复盘报告。

默认保留 minute_cache/ 中的 csv.gz，重复运行时优先复用。
--refresh 强制重拉当日行情，--cleanup 在分析后清理对应缓存。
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

from aaa_core.paths import review_path, state_path
from aaa_core.market_close import close_history, cached_close, save_close
from aaa_core.symbols import tx_to_symbol
from aaa_core.push_layout import BROAD_NAMES, broad_lines, market_lines, dual_track_lines, mobile_markdown

try:
    from aaa_core.chi_pool import format_chi_badge, get_chi_map, get_chi_stocks
except Exception:
    get_chi_stocks = lambda: []
    get_chi_map = lambda: {}
    format_chi_badge = lambda code, chi_map=None: ''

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


def secid_to_tx(secid: str) -> str:
    """将东财 secid (1.688521 / 0.300502) 转为腾讯代码 (sh688521 / sz300502)。"""
    if "." in secid:
        mkt, num = secid.split(".", 1)
        return f"{'sh' if mkt == '1' else 'sz'}{num}"
    c = secid.strip().lower()
    if c.startswith(("sh", "sz")):
        return c
    return f"{'sh' if c.startswith(('5', '6')) else 'sz'}{c}"


def _parse_tencent_minute_query(payload: dict[str, Any], tx: str) -> tuple[str, list[str]]:
    """解析腾讯分时 1 分钟接口（含真实累计成交额，VWAP 精确），转为统一 kline 字符串列表。"""
    node = (payload.get("data") or {}).get(tx) or {}
    qt = (node.get("qt") or {}).get(tx) or []
    name = str(qt[1]).strip() if len(qt) > 1 and qt[1] else tx
    mdata = node.get("data") or {}
    date_raw = str(mdata.get("date") or "").replace("-", "")[:8]
    if len(date_raw) != 8:
        return name, []
    iso_date = f"{date_raw[:4]}-{date_raw[4:6]}-{date_raw[6:8]}"
    raw_rows = mdata.get("data") or []
    klines: list[str] = []
    prev_p: float | None = None
    prev_vol = 0.0
    prev_amt = 0.0
    for row in raw_rows:
        parts = str(row).strip().split()
        if len(parts) < 3 or len(parts[0]) != 4:
            continue
        hhmm = parts[0]
        price = float(parts[1])
        cum_vol = float(parts[2])
        cum_amt = float(parts[3]) if len(parts) >= 4 else 0.0
        d_vol = max(0.0, cum_vol - prev_vol)
        if cum_amt > 0.0 and cum_amt >= prev_amt:
            d_amt = cum_amt - prev_amt
        else:
            d_amt = d_vol * 100.0 * price
        op = prev_p if prev_p is not None else price
        hi = max(op, price)
        lo = min(op, price)
        ts = f"{iso_date} {hhmm[:2]}:{hhmm[2:4]}"
        klines.append(f"{ts},{op:.4f},{price:.4f},{hi:.4f},{lo:.4f},{d_vol:.2f},{d_amt:.2f},0.0")
        prev_p = price
        prev_vol = max(prev_vol, cum_vol)
        if cum_amt > 0.0:
            prev_amt = max(prev_amt, cum_amt)
    return name, klines


def _fetch_1m_tencent_query(tx: str) -> tuple[str, list[str]]:
    url = f"https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={tx}"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=10, context=SSL_CTX) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
    return _parse_tencent_minute_query(payload, tx)


def _fetch_1m_tencent_mkline(tx: str) -> tuple[str, list[str]]:
    url = f"https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={tx},m1,,240"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=10, context=SSL_CTX) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
    node = (payload.get("data") or {}).get(tx) or {}
    qt = (node.get("qt") or {}).get(tx) or []
    name = str(qt[1]).strip() if len(qt) > 1 and qt[1] else tx
    bars = node.get("m1") or []
    klines: list[str] = []
    for b in bars:
        if len(b) < 6 or len(str(b[0])) != 12:
            continue
        s = str(b[0])
        ts = f"{s[:4]}-{s[4:6]}-{s[6:8]} {s[8:10]}:{s[10:12]}"
        op, cl, hi, lo, vol = float(b[1]), float(b[2]), float(b[3]), float(b[4]), float(b[5])
        amt = vol * 100.0 * cl
        klines.append(f"{ts},{op:.4f},{cl:.4f},{hi:.4f},{lo:.4f},{vol:.2f},{amt:.2f},0.0")
    return name, klines


def fetch_1m_bars(secid: str, retries: int = 2, base_sleep: float = 0.5) -> tuple[str, list[str]]:
    """拉取单只标的当日 1 分钟 K 线：优先腾讯分时 -> 腾讯 mkline -> 东财兜底。"""
    tx = secid_to_tx(secid)
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            name, klines = _fetch_1m_tencent_query(tx)
            if klines:
                return name, klines
        except Exception as exc:
            last_err = exc
        try:
            name, klines = _fetch_1m_tencent_mkline(tx)
            if klines:
                return name, klines
        except Exception as exc:
            last_err = exc
        time.sleep(base_sleep * (attempt + 1))

    try:
        url = EM_1M_URL.format(secid=secid)
        req = urllib.request.Request(
            url,
            headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/", "Connection": "close"},
        )
        with urllib.request.urlopen(req, timeout=8, context=SSL_CTX) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        node = data.get("data") or {}
        name = str(node.get("name") or secid)
        klines = node.get("klines") or []
        if klines:
            return name, klines
    except Exception as exc:
        last_err = exc
    raise RuntimeError(f"拉取 {secid}({tx}) 失败: {last_err}")


def resample_ashare_60m(df: pd.DataFrame) -> pd.DataFrame:
    """按 A 股连续竞价时段合成标准 4 根 60m K 线（10:30 / 11:30 / 14:00 / 15:00），过滤盘前/盘后杂点。"""
    if df.empty or "dt" not in df.columns:
        return pd.DataFrame()
    tmp = df.copy()
    hm = tmp["dt"].dt.hour * 100 + tmp["dt"].dt.minute
    def _bucket(v: int) -> str:
        if 930 <= v <= 1030:
            return "10:30"
        if 1031 <= v <= 1130:
            return "11:30"
        if 1300 <= v <= 1400:
            return "14:00"
        if 1401 <= v <= 1500:
            return "15:00"
        return ""
    tmp["b60"] = [(_bucket(int(x))) for x in hm]
    tmp = tmp[tmp["b60"] != ""]
    if tmp.empty:
        return pd.DataFrame()
    tmp["bar_time"] = tmp["dt"].dt.strftime("%Y-%m-%d") + " " + tmp["b60"]
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "vol": "sum", "amt": "sum"}
    out = tmp.groupby("bar_time", sort=True).agg(agg)
    out.index = pd.to_datetime(out.index)
    return out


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
    vwap_hand = (df["cum_amt"] / (df["cum_vol"] * 100.0)).where(df["cum_vol"] > 0, df["close"])
    vwap_share = (df["cum_amt"] / df["cum_vol"]).where(df["cum_vol"] > 0, df["close"])
    last_c = float(df["close"].iloc[-1])
    use_share = (float(vwap_hand.iloc[-1]) < last_c * 0.05) and (last_c * 0.5 <= float(vwap_share.iloc[-1]) <= last_c * 1.5)
    df["vwap"] = vwap_share if use_share else vwap_hand
    df["vwap_dev"] = (df["close"] / df["vwap"] - 1.0) * 100.0

    # 合成 5m / 15m / 标准 A 股 4 根 60m 周期（10:30 / 11:30 / 14:00 / 15:00）
    idx = df.set_index("dt")
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "vol": "sum", "amt": "sum"}
    bars_5m = idx.resample("5min", label="right", closed="right").agg(agg).dropna()
    bars_15m = idx.resample("15min", label="right", closed="right").agg(agg).dropna()
    bars_60m = resample_ashare_60m(df)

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




def _plan_t_shares(
    tx_code: str,
    total_shares: int,
    target_ratio: float,
    holding_weight_pct: float,
    side: str = "sell",
    allow_full_light_t: bool = True,
) -> tuple[int, str]:
    """按单票持仓比例与 A 股手数规则折算做 T 股数；轻仓(<=10%)反 T 遇门槛自动升格为全仓反 T。"""
    if total_shares <= 0 or target_ratio <= 0:
        return 0, ""
    code6 = "".join(ch for ch in str(tx_code) if ch.isdigit())[-6:]
    is_star = code6.startswith("688")
    unit = "份" if code6.startswith(("5", "1")) else "股"
    raw_shares = total_shares * min(1.0, target_ratio)

    if is_star:
        if side == "buy":
            if raw_shares < 200:
                return 0, f"目标约{int(round(raw_shares))}股<科创板200股门槛，跳过"
            shares = int(round(raw_shares))
            return shares, f"{shares}股"
        # side == "sell"
        need_full = (total_shares < 200) or (raw_shares < 200)
        shares = min(total_shares, int(round(raw_shares)))
        if (not need_full) and (0 < total_shares - shares < 200):
            need_full = True
        if need_full:
            if allow_full_light_t and holding_weight_pct <= 10.0:
                return total_shares, f"全仓{total_shares}股(轻仓全T/防卖飞)"
            return 0, f"目标约{int(round(raw_shares))}股受科创板200股门槛限制，跳过"
        return shares, f"{shares}股"

    # 主板 / 创业板 / ETF：100 股（份）整数倍
    lots = int(round(raw_shares / 100.0))
    shares = lots * 100
    if side == "sell":
        shares = min(shares, (total_shares // 100) * 100)
    if shares < 100:
        if side == "sell" and allow_full_light_t and holding_weight_pct <= 10.0:
            return total_shares, f"全仓{total_shares}{unit}(轻仓全T/防卖飞)"
        return 0, f"目标约{int(round(raw_shares))}{unit}<100{unit}门槛，跳过"
    return shares, f"{shares}{unit}"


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
    tx_code: str = "",
    total_shares: int = 0,
) -> dict[str, Any]:
    """用当日 1 分钟 K 线按 V3.6 规则模拟持仓做 T（按单票比例 + 实盘手数 + 轻仓全T + 扣摩擦成本）。"""
    if df_1m.empty or prev_close <= 0:
        return {"bh_ret": 0.0, "t_alpha_acct": 0.0, "signals": []}

    closes = df_1m["close"].astype(float).tolist()
    vwaps = df_1m["vwap"].astype(float).tolist()
    ts_list = df_1m["ts"].astype(str).tolist()
    pcts = [(c / prev_close - 1.0) * 100.0 for c in closes]
    close_end = closes[-1]
    bh_ret = (close_end / prev_close - 1.0) * 100.0
    # 实盘往返摩擦成本：股票 0.10%（印花税0.05% + 双边佣金/过户约0.05%），ETF 0.02%（免印花税）
    cost_pct = 0.02 if is_etf else 0.10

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
            if total_shares > 0:
                # 弱势 B 反正 T 默认做该票持仓的 1/3（如新易盛 600 股 -> 200 股）
                sh, note = _plan_t_shares(tx_code, total_shares, 1.0 / 3.0, weight_pct, side="buy")
                if sh <= 0:
                    signals.append(f"{ts[11:16]} B反水下正T触发@{c:.3f}({note})")
                else:
                    eff_w = (sh / total_shares) * weight_pct
                    pos_t = {"entry": c, "peak": c, "seen_vwap": c >= vw, "done": False, "t": ts[11:16], "w": eff_w, "lbl": note}
                    signals.append(f"{ts[11:16]} B反水下正T买{note}@{c:.3f}({pct:+.2f}%)")
            else:
                eff_w = max(5.0, round(weight_pct / 3.0, 1))
                pos_t = {"entry": c, "peak": c, "seen_vwap": c >= vw, "done": False, "t": ts[11:16], "w": eff_w, "lbl": ""}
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
                net_gain = gain - cost_pct
                t_alpha_acct += (pos_t["w"] / 100.0) * net_gain
                sell_lbl = f"卖{pos_t['lbl']}" if pos_t["lbl"] else ""
                signals.append(f"{ts[11:16]} 正T兑现{sell_lbl}@{c:.3f}(净T盈{net_gain:+.2f}%)")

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
                rev_ratio = 0.5 if not allow_pos_t else (1.0 / 3.0)
                saved = (c - close_end) / prev_close * 100.0
                net_saved = saved - cost_pct
                if total_shares > 0:
                    sh, note = _plan_t_shares(tx_code, total_shares, rev_ratio, weight_pct, side="sell", allow_full_light_t=True)
                    if sh <= 0:
                        signals.append(f"{ts[11:16]} 反T触发@{c:.3f}({note})")
                    else:
                        eff_w = (sh / total_shares) * weight_pct
                        t_alpha_acct += (eff_w / 100.0) * net_saved
                        signals.append(f"{ts[11:16]} 反T卖{note}@{c:.3f}(扣费较收盘{net_saved:+.2f}%)")
                else:
                    sell_w = max(3.0, round(weight_pct * rev_ratio))
                    t_alpha_acct += (sell_w / 100.0) * net_saved
                    signals.append(f"{ts[11:16]} 反T卖{sell_w:.0f}%@{c:.3f}(扣费较收盘{net_saved:+.2f}%)")

    return {
        "bh_ret": round(bh_ret, 2),
        "t_alpha_acct": round(t_alpha_acct, 3),
        "signals": signals,
    }


def resolve_default_review_date(now_bj: datetime | None = None) -> str:
    """按北京时间判定默认复盘交易日：未到 09:30 开盘或非交易日时，自动回退上一交易日。"""
    from datetime import timedelta
    now = now_bj if now_bj is not None else datetime.now(BJ_TZ)
    if now.tzinfo is not None:
        now = now.astimezone(BJ_TZ)
    d = now.date()
    d_str = d.strftime("%Y-%m-%d")
    hm = now.hour * 100 + now.minute
    try:
        from aaa_core.trade_calendar import is_ashare_trading_day, prev_ashare_trading_day
        try:
            is_td = bool(is_ashare_trading_day(d))
        except Exception:
            is_td = bool(is_ashare_trading_day(d_str))
        if is_td and hm >= 930:
            return d_str
        try:
            prev_d = prev_ashare_trading_day(d)
        except Exception:
            prev_d = prev_ashare_trading_day(d_str)
        prev_s = prev_d.strftime("%Y-%m-%d") if hasattr(prev_d, "strftime") else str(prev_d)[:10]
        if prev_s >= d_str:
            d_prev = d - timedelta(days=1)
            try:
                prev_d = prev_ashare_trading_day(d_prev)
            except Exception:
                prev_d = prev_ashare_trading_day(d_prev.strftime("%Y-%m-%d"))
            prev_s = prev_d.strftime("%Y-%m-%d") if hasattr(prev_d, "strftime") else str(prev_d)[:10]
        return prev_s
    except Exception:
        if d.weekday() < 5 and hm >= 930:
            return d_str
        cur = d - timedelta(days=1)
        while cur.weekday() >= 5:
            cur -= timedelta(days=1)
        return cur.strftime("%Y-%m-%d")


def fetch_today_zt_codes(
    trade_date: str | None = None,
    max_count: int = 15,
    min_amt_yi: float = 3.0,
) -> list[tuple[str, str]]:
    """拉取当日沪深非 ST 涨停精锐（成交额 >= 3 亿，连板高度优先、成交额次之，最多 15 只）。"""
    date_ymd = (trade_date or resolve_default_review_date()).replace("-", "")[:8]
    try:
        from aaa_core.sentiment_pool import _fetch_em_pool
        pool = _fetch_em_pool("getTopicZTPool", date_ymd, pagesize=300)
    except Exception:
        return []
    rows = []
    for item in pool:
        code6 = str(item.get("c") or "").zfill(6)
        name = str(item.get("n") or code6).strip()
        if not code6.startswith(("00", "30", "60", "68")) or "ST" in name.upper():
            continue
        amt_yi = float(item.get("amount") or 0.0) / 1e8
        if amt_yi < min_amt_yi:
            continue
        lbc = int(item.get("lbc") or 1)
        rows.append((lbc, amt_yi, code6, name))
    rows.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [(c, n) for _, _, c, n in rows[:max_count]]


def fetch_hot_sector_board_details(
    top_boards: int = 5,
    per_board: int = 3,
    min_amt_yi: float = 3.0,
) -> list[dict[str, Any]]:
    """拉取当日领涨板块 Top N 及其选出的活跃龙头（每板块最多 3 只，成交额 >= 3 亿，非 ST）。"""
    try:
        from aaa_core.sector_radar import fetch_board_constituents, fetch_top_sectors
        boards = fetch_top_sectors(pz=30)
    except Exception:
        return []
    picked_boards = [b for b in boards if float(b.get("pct", 0.0)) >= 1.5][:top_boards] or boards[:top_boards]
    details: list[dict[str, Any]] = []
    for b in picked_boards:
        try:
            cons = fetch_board_constituents(b["code"], pz=25)
        except Exception:
            cons = []
        leaders: list[dict[str, Any]] = []
        for s in cons:
            nm = str(s.get("name") or s.get("code") or "")
            if "ST" in nm.upper() or float(s.get("amt_yi") or 0.0) < min_amt_yi:
                continue
            leaders.append({
                "code": str(s["code"]),
                "name": nm,
                "pct": float(s.get("pct") or 0.0),
                "amt_yi": float(s.get("amt_yi") or 0.0),
                "is_leader": len(leaders) == 0,
            })
            if len(leaders) >= per_board:
                break
        details.append({
            "code": str(b.get("code") or ""),
            "name": str(b.get("name") or ""),
            "type": str(b.get("type") or "板块"),
            "pct": float(b.get("pct") or 0.0),
            "amt_yi": float(b.get("amt_yi") or 0.0),
            "leaders": leaders,
        })
        time.sleep(0.25)
    return details


def fetch_hot_sector_leader_codes(
    top_boards: int = 5,
    per_board: int = 3,
    min_amt_yi: float = 3.0,
) -> list[tuple[str, str]]:
    """拉取当日涨幅前 N 强板块的活跃领涨龙（每板块最多 3 只，成交额 >= 3 亿，非 ST）。"""
    details = fetch_hot_sector_board_details(top_boards=top_boards, per_board=per_board, min_amt_yi=min_amt_yi)
    out: list[tuple[str, str]] = []
    for b in details:
        for ld in b.get("leaders") or []:
            out.append((ld["code"], ld["name"]))
    return out


INDEX_OVERVIEW_SPECS = (
    ("1.000001", "上证"),
    ("0.399001", "深成指"),
    ("0.399006", "创业板指"),
    ("1.000688", "科创50"),
)


def _fetch_index_pair_tencent(tx: str, day: str) -> tuple[float, float, float, float] | None:
    """腾讯日K主源拉取指数最新2日 + qt[37] 当日成交额，返回 (close, pct, amt_yuan, prev_amt_yuan)。"""
    from aaa_core.ohlc_guard import is_valid_ohlc
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={tx},day,,{day},5,qfq"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=8, context=SSL_CTX) as resp:
        payload = json.loads(resp.read().decode("utf-8", "ignore"))
    node = (payload.get("data") or {}).get(tx) or {}
    rows = node.get("day") or node.get("qfqday") or []
    valid = []
    for r in rows:
        if len(r) < 6:
            continue
        o, c, h, l = float(r[1]), float(r[2]), float(r[3]), float(r[4])
        if is_valid_ohlc(o, h, l, c):
            valid.append(r)
    valid = [r for r in valid if r[0] <= day]
    if len(valid) < 2 or valid[-1][0] != day:
        return None
    last = valid[-1]
    prev = valid[-2] if len(valid) >= 2 else None
    close_p = float(last[2])
    prev_c = float(prev[2]) if prev is not None else float(last[1])
    pct = ((close_p / prev_c) - 1.0) * 100.0 if prev_c > 0 else 0.0

    qt = (node.get("qt") or {}).get(tx) or []
    amt_yuan = 0.0
    prev_amt_yuan = 0.0
    if len(last) >= 9 and float(last[8] or 0) > 0:
        amt_yuan = float(last[8]) * 1e4
    elif len(qt) > 37 and str(qt[30])[:8] == day.replace("-", "") and float(qt[37] or 0) > 0:
        amt_yuan = float(qt[37]) * 1e4
    if prev is not None and len(prev) >= 9 and float(prev[8] or 0) > 0:
        prev_amt_yuan = float(prev[8]) * 1e4
    return close_p, pct, amt_yuan, prev_amt_yuan


def fetch_market_overview(today: str, *, db_path=None, cache_dir=None, refresh=False) -> dict[str, Any]:
    """按收盘日期读取指数和沪深京 A 股成交额。历史回放拒绝混入最新报价。"""
    from aaa_core.ohlc_guard import is_valid_ohlc
    cached = cached_close(cache_dir, today)
    if cached and not refresh:
        return cached
    try:
        out = close_history(db_path, today)
    except Exception as exc:
        print(f"[成交额待补] {type(exc).__name__}")
        out = {}
    if cached and not out.get("total_yi"):
        return cached
    quotes = out.pop("quotes", {})
    out.update(date=today, indices=[], turnover_wan_yi=None, turnover_delta_yi=None)
    sh_amt = sz_amt = sh_prev = sz_prev = 0.0
    for secid, name in INDEX_OVERVIEW_SPECS:
        close_p = pct = amt = prev_amt = 0.0
        got = False
        # 1) 腾讯日K主源
        try:
            tx = secid_to_tx(secid)
            tx_res = quotes.get(tx_to_symbol(tx)) or _fetch_index_pair_tencent(tx, today)
            if tx_res is not None:
                close_p, pct, amt, prev_amt = tx_res
                got = True
        except Exception:
            pass
        # 2) 东财 push2his 兜底（仅当腾讯失败，或上证/深成指缺当日/昨日成交额时补全）
        need_em = (not got) or (secid in ("1.000001", "0.399001") and (amt <= 0 or prev_amt <= 0))
        if need_em:
            url = (
                "https://push2his.eastmoney.com/api/qt/stock/kline/get"
                f"?secid={secid}&fields1=f1,f2,f3,f4,f5,f6"
                "&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59"
                f"&klt=101&fqt=0&end={today.replace('-', '')}&lmt=2"
            )
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=8, context=SSL_CTX) as resp:
                    payload = json.loads(resp.read().decode("utf-8", "ignore"))
                klines = ((payload.get("data") or {}).get("klines")) or []
                if klines and klines[-1].split(",", 1)[0] == today:
                    parts = klines[-1].split(",")
                    o_p, c_p, h_p, l_p = float(parts[1]), float(parts[2]), float(parts[3]), float(parts[4])
                    if is_valid_ohlc(o_p, h_p, l_p, c_p):
                        em_amt = float(parts[6])
                        em_prev = float(klines[-2].split(",")[6]) if len(klines) >= 2 else 0.0
                        if not got:
                            close_p = c_p
                            pct = float(parts[8]) if len(parts) > 8 else 0.0
                            got = True
                        if amt <= 0 and em_amt > 0:
                            amt = em_amt
                        if prev_amt <= 0 and em_prev > 0:
                            prev_amt = em_prev
            except Exception:
                pass
        if not got:
            continue
        out["indices"].append({"name": name, "close": close_p, "pct": pct, "amt_yi": amt / 1e8})
        if secid == "1.000001":
            sh_amt, sh_prev = amt, prev_amt
        elif secid == "0.399001":
            sz_amt, sz_prev = amt, prev_amt
    if out.get("total_yi"):
        out["turnover_wan_yi"] = round(out["total_yi"] / 10000, 2)
        out["turnover_delta_yi"] = out.get("delta_yi")
    elif sh_amt > 0 and sz_amt > 0:
        # 兼容旧调用者的两市指标，手机端仅展示三市 total_yi。
        tot_yi = (sh_amt + sz_amt) / 1e8
        out["turnover_wan_yi"] = round(tot_yi / 10000.0, 2)
        if sh_prev > 0 and sz_prev > 0:
            out["turnover_delta_yi"] = round(tot_yi - (sh_prev + sz_prev) / 1e8, 0)
    save_close(cache_dir, out)
    return out


def save_daily_watchlist_snapshot(
    today: str,
    wl_payload: dict[str, Any] | None,
    cache_dir: Path | None = None,
) -> Path | None:
    """将当日观察池落盘到 minute_cache/watchlist_{today}.json，供次日[三、昨日建议回检]自动复核。"""
    if not today or not isinstance(wl_payload, dict):
        return None
    cdir = cache_dir or (BASE_DIR / "minute_cache")
    try:
        cdir.mkdir(parents=True, exist_ok=True)
        p = cdir / f"watchlist_{today}.json"
        snap = {
            "date": today,
            "bull_env": bool(wl_payload.get("bull_env", False)),
            "relay_friendly": bool(wl_payload.get("relay_friendly", False)),
            "items": wl_payload.get("items") or [],
        }
        p.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
        return p
    except Exception:
        return None


def load_day_major_news(today: str, base_dir: Path | None = None) -> list[dict[str, Any]]:
    """读取当日 intraday_state_{today}.json 沉淀的重大利空/利好快讯日志。"""
    bdir = base_dir or BASE_DIR
    p = state_path(bdir, today)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8")) or {}
        log = data.get("major_news_log") or []
        return [x for x in log if isinstance(x, dict)]
    except Exception:
        return []


def _lookup_today_ret_from_db(tx_code: str, today: str, db_path: Path | None = None) -> float | None:
    """从本地 ashare_20y.db 查询标的当日涨跌幅(%)，用于昨日建议回检补齐不在核心池内的标的。"""
    dbp = db_path or (BASE_DIR / "ashare_20y.db")
    if not tx_code or len(tx_code) < 8 or not dbp.exists():
        return None
    sym = f"{tx_code[2:]}.{tx_code[:2].upper()}"
    try:
        with closing(sqlite3.connect(str(dbp), timeout=5)) as conn:
            rows = conn.execute(
                "SELECT trade_date, close FROM daily_bars WHERE symbol=? AND trade_date<=? ORDER BY trade_date DESC LIMIT 2",
                (sym, today),
            ).fetchall()
        if len(rows) == 2 and str(rows[0][0]) == today and float(rows[1][1]) > 0:
            return round((float(rows[0][1]) - float(rows[1][1])) / float(rows[1][1]) * 100.0, 2)
    except Exception:
        pass
    return None


def build_yesterday_review_block(
    today: str,
    summaries: list[dict[str, Any]],
    *,
    cache_dir: Path | None = None,
    db_path: Path | None = None,
) -> list[str]:
    """对比上一个交易日落盘的 watchlist_{prev_date}.json 与今日实际涨跌，输出判对/判错回检。"""
    cdir = cache_dir or (BASE_DIR / "minute_cache")
    prev_files = sorted(
        [p for p in cdir.glob("watchlist_*.json") if p.stem.replace("watchlist_", "") < today],
        key=lambda p: p.stem,
    ) if cdir.exists() else []
    if not prev_files:
        return [
            f"- 昨日观察池快照尚未归档（今日已自动保存 `minute_cache/watchlist_{today}.json`，明日起自动开启昨日建议回检与判对/判错归因）。"
        ]
    prev_path = prev_files[-1]
    prev_date = prev_path.stem.replace("watchlist_", "")
    try:
        prev_data = json.loads(prev_path.read_text(encoding="utf-8")) or {}
    except Exception:
        return [f"- 昨日观察池快照 `{prev_path.name}` 读取失败，跳过回检。"]
    prev_items = prev_data.get("items") or []
    if not prev_items:
        return [f"- 上一交易日（{prev_date}）观察池为空仓观望（0只候选），严守空仓纪律。"]

    day_ret_map: dict[str, float] = {}
    intra_ret_map: dict[str, float] = {}
    for s in summaries:
        tx = secid_to_tx(str(s.get("secid", "")))
        if tx:
            if s.get("day_ret") is not None:
                day_ret_map[tx] = float(s["day_ret"])
            if s.get("intraday_ret") is not None:
                intra_ret_map[tx] = float(s["intraday_ret"])

    right_hits: list[str] = []
    wrong_hits: list[str] = []
    neutral_hits: list[str] = []
    red_cnt = green_cnt = 0
    for it in prev_items:
        tx = str(it.get("tx_code", "")).lower()
        name = str(it.get("name", tx))
        # V3.9.1 统一口径：优先采用 昨收→今收全天涨跌幅（day_ret 或日线库），杜绝分钟/日线口径混用
        ret = day_ret_map.get(tx)
        if ret is None:
            ret = _lookup_today_ret_from_db(tx, today, db_path=db_path)
        if ret is None:
            ret = intra_ret_map.get(tx)
        if ret is None:
            neutral_hits.append(f"{name}(今日数据待补)")
            continue
        if ret >= 0:
            red_cnt += 1
        else:
            green_cnt += 1
        item_s = f"{name}({ret:+.2f}%)"
        if ret >= 2.0:
            right_hits.append(item_s)
        elif ret <= -2.0:
            wrong_hits.append(item_s)
        else:
            neutral_hits.append(item_s)

    total_eval = red_cnt + green_cnt
    out = [
        f"- {prev_date} 观察池　核验 {total_eval}/{len(prev_items)} 只",
        f"- 收红或持平 {red_cnt} 只　收绿 {green_cnt} 只",
    ]
    for label, hits in (("判对（命中强势 ≥+2%）", right_hits),
                        ("走弱 ≤-2%", wrong_hits), ("震荡或待补", neutral_hits)):
        out.extend(f"- **{label}**：{item}" for item in hits)
    return out


def build_daily_narrative_section(
    today: str,
    summaries: list[dict[str, Any]],
    holding_sims: list[tuple[str, dict[str, Any]]],
    hot_boards: list[dict[str, Any]],
    wl_payload: dict[str, Any] | None = None,
    day_snap: dict[str, Any] | None = None,
    chi_map: dict[str, dict[str, Any]] | None = None,
    market_overview: dict[str, Any] | None = None,
    major_news_log: list[dict[str, Any]] | None = None,
    cache_dir: Path | None = None,
    db_path: Path | None = None,
) -> list[str]:
    """V3.9 六段式当日综合复盘（速览 · 持仓 · 昨日回检 · 板块与池哥哥 · 明日操作总表 · 重大舆情）。"""
    wl = wl_payload or {}
    ov = market_overview or {}
    news_log = major_news_log if major_news_log is not None else load_day_major_news(today)
    lines: list[str] = [
        f"## 当日综合复盘（{today}｜V3.9 六段式实战版）",
        "",
        "### [一、今日速览]",
    ]

    lines.extend(market_lines(ov))
    tmap = wl.get("holding_trend_map") or {}
    broad_broken_cnt = sum(
        any(token in str((tmap.get(code) or {}).get("state", "")) for token in ("空仓", "结束"))
        for code, _ in BROAD_NAMES
    )
    lines.extend(["", "#### 市场环境", "",
                  "- 大盘　" + ("多头" if wl.get("bull_env") else "防守 / 震荡"),
                  "- 短线　" + ("接力友好" if wl.get("relay_friendly") else "接力偏弱")])
    if wl.get("seal_rate") is not None:
        lines.append(f"- 封板率　**{float(wl['seal_rate']):.1f}%**")
    lines.append("")
    lines.extend(broad_lines(tmap))

    lines.extend(["", "### [二、我的持仓昨→今复盘]"])
    acct_bits = []
    pos_p = None
    if isinstance(day_snap, dict):
        if day_snap.get("total_assets") is not None:
            acct_bits.append(f"总资产 **{float(day_snap['total_assets']):,.0f}**")
        if day_snap.get("position_pct") is not None:
            pos_p = float(day_snap["position_pct"])
            acct_bits.append(f"收盘仓位 **{pos_p:.1f}%**（现金约 **{100.0 - pos_p:.1f}%**）")
        if day_snap.get("day_pnl") is not None:
            acct_bits.append(f"当日盈亏 **{float(day_snap['day_pnl']):+,.0f} 元**")
    if acct_bits:
        lines.extend(["", *["- " + bit for bit in acct_bits]])
    if holding_sims:
        for h_name, sim in holding_sims:
            act = sim.get("action_tag", "持仓")
            signals = (sim.get("signals") or [])[:2] or ["无触发"]
            lines.extend(["", f"#### {h_name}　{sim['bh_ret']:+.2f}%", "",
                          f"- 持仓变化　{act.replace('｜', '，')}", "- 模拟信号"])
            for signal in signals:
                lines.extend("  - " + part for part in signal.split("｜") if part)
    elif not acct_bits:
        lines.append("- 暂无持仓变动记录。")

    lines.extend(["", "### [三、昨日建议回检]"])
    lines.extend(build_yesterday_review_block(today, summaries, cache_dir=cache_dir, db_path=db_path))

    lines.extend(["", "### [四、领涨板块龙头 + 池哥哥分化]"])
    if hot_boards:
        b_parts = []
        for b in hot_boards[:5]:
            lds = b.get("leaders") or []
            ld_txt = "、".join(
                f"{'★' if ld.get('is_leader') else ''}{ld['name']}({ld['pct']:+.1f}%)"
                for ld in lds[:3]
            ) or "无达标放量龙头"
            b_parts.append(f"**{b['name']}**({b['pct']:+.2f}%：{ld_txt})")
        lines.append(f"- **领涨板块与龙头**：{'；'.join(b_parts)}。")
    elif summaries:
        top_strong = [s for s in summaries if float(s.get("above_vwap_pct", 0)) >= 80.0 and float(s.get("intraday_ret", 0)) > 0][:5]
        if top_strong:
            strong_txt = "、".join(f"{s['name']}({s['intraday_ret']:+.2f}%/均价上{s['above_vwap_pct']:.0f}%)" for s in top_strong)
            lines.append(f"- **核心池强势前排**：{strong_txt}。")

    chi_strong, chi_weak = [], []
    if chi_map and summaries:
        for s in summaries:
            mkt, raw = s["secid"].split(".", 1)
            tx = ("sh" if mkt == "1" else "sz") + raw
            if tx in chi_map:
                if float(s.get("above_vwap_pct", 0)) >= 80.0:
                    chi_strong.append(f"{s['name']}({s['intraday_ret']:+.2f}%/均价上{s['above_vwap_pct']:.0f}%)")
                elif float(s.get("intraday_ret", 0)) <= -2.0:
                    chi_weak.append(f"{s['name']}({s['intraday_ret']:+.2f}%)")
        if chi_strong or chi_weak:
            lines.append(
                f"- **【池哥哥同观点】分时分化**：强承接(均价上≥80%)：{'、'.join(chi_strong) if chi_strong else '无'}；"
                f"弱势承压(≤-2%)：{'、'.join(chi_weak) if chi_weak else '无'}。"
            )

    lines.extend(["", "### [五、明日操作总表]"])
    has_major_bear = any(x.get("level") == "BEARISH" for x in news_log)
    cash_avail = (100.0 - pos_p) if pos_p is not None else 50.0
    if broad_broken_cnt >= 2 or (not wl.get("bull_env") and has_major_bear):
        cap_num = min(5.0, max(0.0, cash_avail))
        cap_lbl = f"防守 ≤{cap_num:g}%"
    elif not wl.get("bull_env") or not wl.get("relay_friendly"):
        cap_num = min(10.0, max(0.0, cash_avail))
        cap_lbl = f"≤{cap_num:.0f}%（谨慎轻仓参考，仅做前排承接）"
    else:
        cap_num = min(20.0, max(0.0, cash_avail))
        cap_lbl = f"≤{cap_num:.0f}%（多头分批，严守回踩买点）"
    lines.extend(["", f"**新开仓参考　{cap_lbl}**"])
    if cap_num <= 5:
        lines.append("- 优先处理现有持仓，盘中转强再评估加配或换仓。")
    remaining = [nm for nm, sim in holding_sims if "清仓" not in str(sim.get("action_tag", ""))]
    if remaining:
        lines.extend(["", "#### 持仓防守", "",
                      "- 失守 10 日低点或风控线时暂停低吸，高开观察反 T 机会。"])
    wl_items = wl.get("items") or []
    lines.extend(["", f"#### 次日观察 · {len(wl_items[:2])} 只", ""])
    for w in wl_items[:2]:
        tier = w.get("tier_label") or w.get("tag") or "观察"
        lines.append(f"- **{w.get('name')}**　{tier}")
        if cap_num > 5:
            lines.append("  - " + str(w.get("suggested_pos") or "首仓≤10%"))
    if wl_items:
        lines.append("- 确认竞价承接，观察能否站稳分时均价。")
    else:
        lines.append("- 暂无新增候选，保留现金。")

    anchors = []
    for b in hot_boards[:3]:
        for ld in (b.get("leaders") or [])[:1]:
            anchors.append(f"★{ld['name']}({b['name']})")
    anchors.extend(chi_strong[:2])
    lines.extend(["", "#### 观察与回避", ""])
    lines.append(f"- **只盯不买（情绪锚）**：{'、'.join(anchors) if anchors else '暂无明显强承接情绪锚'}。")
    lines.append("- **明确放弃**：一字买不进、竞价无量低开破位、以及高位接力分歧放量杀跌标的，一律放弃不追高。")

    lines.extend(["", "### [六、重大舆情汇总]"])
    if news_log:
        for item in news_log[-8:]:
            lvl = item.get("level", "")
            icon = "🔴" if lvl == "BEARISH" else ("🟢" if lvl == "BULLISH" else "⚪")
            tag = item.get("tag") or lvl
            adv = f" → {item['advice']}" if item.get("advice") else ""
            lines.append(f"- {icon} `{item.get('source', '快讯')} {item.get('time', '')}` **{tag}**：{item.get('text', '')}{adv}")
    else:
        lines.append("- 今日盘前/盘中暂未记录到重大利空或利好快讯（盘中 1 分钟轮询命中后自动沉淀至此）。")
    return lines


def collect_target_codes(
    full_market: bool = False,
    *,
    include_market_hot: bool = True,
    zt_fetcher: Callable[[], list[tuple[str, str]]] | None = None,
    sector_fetcher: Callable[[], list[tuple[str, str]]] | None = None,
) -> list[tuple[str, str]]:
    """收集待拉取标的清单：(secid, label)。默认精锐核心池=持仓+观察池+涨停精锐(<=15)+主线前排(<=9)。"""
    seen: set[str] = set()
    targets: list[tuple[str, str]] = []

    def add(code: str, label: str = "") -> bool:
        if not code:
            return False
        sid = to_em_secid(code)
        if sid not in seen:
            seen.add(sid)
            targets.append((sid, label or code))
            return True
        return False

    c_hold = c_wl = c_chi = c_zt = c_sec = 0
    if cfg is not None:
        _sdm_holds = getattr(cfg, "HOLDINGS", []) or []
        try:
            from aaa_core.position_history import load_effective_holdings as _sdm_load_eff
            _eff_holds, _, _, _ = _sdm_load_eff(
                _sdm_holds,
                getattr(cfg, "POSITION_SHARES", None),
                getattr(cfg, "POSITION_WEIGHTS", None),
                warn=False,
            )
            if _eff_holds:
                _sdm_holds = _eff_holds
        except Exception:
            pass
        for h in _sdm_holds:
            if add(h.get("tx_code", ""), h.get("name", h.get("tx_code", ""))):
                c_hold += 1
    try:
        from aaa_core.position_history import get_prev_snapshot, get_day_snapshot
        _today_d = resolve_default_review_date()
        _, _prev_s = get_prev_snapshot(_today_d)
        _cur_s = get_day_snapshot(_today_d)
        for _snap in (_prev_s, _cur_s):
            for _tx, _pinfo in ((_snap or {}).get("positions") or {}).items():
                if add(_tx, (_pinfo or {}).get("name", _tx)):
                    c_hold += 1
    except Exception:
        pass
        wl_path = getattr(cfg, "WATCHLIST_PATH", "")
        if wl_path and os.path.exists(wl_path):
            try:
                wl = json.loads(Path(wl_path).read_text(encoding="utf-8"))
                wl_items = wl.get("items") if isinstance(wl, dict) else None
                if not wl_items and isinstance(wl, dict):
                    wl_items = wl.get("watchlist", [])
                for w in wl_items or []:
                    code = w.get("tx_code") or w.get("code") or w.get("symbol") or ""
                    if add(code, w.get("name", code)):
                        c_wl += 1
            except Exception:
                pass

    for cs in get_chi_stocks():
        if add(cs['tx_code'], cs['name']):
            c_chi += 1

    if not full_market and include_market_hot:
        _zt_fn = zt_fetcher or fetch_today_zt_codes
        _sec_fn = sector_fetcher or fetch_hot_sector_leader_codes
        for code, name in _zt_fn() or []:
            if add(code, name):
                c_zt += 1
        for code, name in _sec_fn() or []:
            if add(code, name):
                c_sec += 1
        print(
            f"[分钟复盘] 精锐核心池：持仓 {c_hold} + 观察池 {c_wl} + 池哥哥池 {c_chi} + 涨停精锐 {c_zt} + 主线前排 {c_sec} = 共 {len(targets)} 只",
            flush=True,
        )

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
    keep_raw: bool = True,
    force_refresh: bool = False,
    sleep_sec: float = 0.35,
    target_date: str | None = None,
    push_fn: Callable[[str, str], bool] | None = None,
) -> Path:
    """执行盘后分钟 K 拉取/复盘分析，默认本地留存 csv.gz 缓存并在当日重复执行时零网络复用。"""
    today = target_date or resolve_default_review_date()
    cache_dir = BASE_DIR / "minute_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    mode_key = "full" if full_market else "core"
    mode_lbl = "全市场" if full_market else "核心池"
    cache_path = cache_dir / f"minutes_1m_{today}_{mode_key}.csv.gz"

    cached_df: pd.DataFrame | None = None
    if cache_path.exists() and not force_refresh:
        try:
            tmp_df = pd.read_csv(cache_path, dtype={"secid": str, "ts": str})
            if not tmp_df.empty and "secid" in tmp_df.columns:
                cached_df = tmp_df
        except Exception as exc:
            print(f"[分钟复盘] 本地缓存读取失败，将重新拉取: {exc}", flush=True)

    if cached_df is not None:
        n_cached = int(cached_df["secid"].nunique())
        print(
            f"[分钟复盘] 命中本地缓存 {cache_path.relative_to(BASE_DIR).as_posix()}（共 {n_cached} 只，零网络请求）",
            flush=True,
        )
        targets = []
        for sid, grp in cached_df.groupby("secid", sort=False):
            nm = str(grp["name"].iloc[0]) if "name" in grp.columns and pd.notna(grp["name"].iloc[0]) else str(sid)
            targets.append((str(sid), nm))
    else:
        targets = collect_target_codes(full_market=full_market)
        print(
            f"[分钟复盘] 开始拉取 {today} {mode_lbl}（共 {len(targets)} 只，礼貌间隔 {sleep_sec}s）...",
            flush=True,
        )

    sector_cache_path = cache_dir / f"sectors_{today}.json"
    hot_boards: list[dict[str, Any]] = []
    if sector_cache_path.exists() and not force_refresh:
        try:
            hot_boards = json.loads(sector_cache_path.read_text(encoding="utf-8")) or []
        except Exception:
            hot_boards = []
    if not hot_boards and not full_market and (cached_df is None or force_refresh):
        hot_boards = fetch_hot_sector_board_details(top_boards=5, per_board=3)
        if hot_boards:
            try:
                sector_cache_path.write_text(json.dumps(hot_boards, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
            if cached_df is None:
                _t_seen_sec = {sid for sid, _ in targets}
                for _b in hot_boards:
                    for _ld in _b.get("leaders") or []:
                        _sid = to_em_secid(_ld["code"])
                        if _sid not in _t_seen_sec:
                            targets.append((_sid, _ld["name"]))
                            _t_seen_sec.add(_sid)

    holdings_list = list(getattr(cfg, "HOLDINGS", []) or []) if cfg else []
    pos_weights_map = dict(getattr(cfg, "POSITION_WEIGHTS", None) or {}) if cfg else {}
    pos_shares_map = dict(getattr(cfg, "POSITION_SHARES", None) or {}) if cfg else {}
    prev_snap_date: str | None = None
    try:
        from aaa_core.position_history import (
            build_review_positions,
            ensure_today_snapshot_from_config,
            load_effective_holdings,
        )
        _eff_h, _eff_s, _eff_w, _ = load_effective_holdings(
            holdings_list, pos_shares_map, pos_weights_map, warn=True
        )
        if _eff_h:
            holdings_list, pos_shares_map, pos_weights_map = _eff_h, _eff_s, _eff_w
        ensure_today_snapshot_from_config(today, holdings_list, pos_shares_map, pos_weights_map)
        prev_snap_date, review_positions = build_review_positions(
            today, holdings_list, pos_shares_map, pos_weights_map
        )
    except Exception:
        review_positions = [
            {
                "tx_code": h["tx_code"],
                "name": h.get("name", h["tx_code"]),
                "start_shares": int(pos_shares_map.get(h["tx_code"]) or h.get("shares") or 0),
                "end_shares": int(pos_shares_map.get(h["tx_code"]) or h.get("shares") or 0),
                "delta_shares": 0,
                "weight_pct": float(pos_weights_map.get(h["tx_code"], 10.0)),
                "cost": None,
                "stop_pct": float(h.get("stop_pct", -5.0)),
                "rev_t_vwap": float(h.get("rev_t_vwap", 2.0)),
                "pos_t_vwap": float(h.get("pos_t_vwap", -2.0)),
                "t1_locked": False,
                "cleared_today": False,
                "action_tag": "持仓",
            }
            for h in holdings_list
        ]
    holdings_by_sid = {to_em_secid(p["tx_code"]): p for p in review_positions}
    if review_positions and not pos_shares_map and prev_snap_date is None:
        print("[分钟复盘] 提示：config.py 尚未配置 POSITION_SHARES，持仓回测暂按百分比估算。", flush=True)
    # 若当日命中缓存但缺少昨日清仓标的，仍保留缓存并按已有标的复盘；无缓存时确保昨日底仓全覆盖
    if cached_df is None:
        _t_seen = {sid for sid, _ in targets}
        for p in review_positions:
            _sid = to_em_secid(p["tx_code"])
            if _sid not in _t_seen:
                targets.insert(0, (_sid, p["name"]))
                _t_seen.add(_sid)

    # 读取严格 before_date=today 的盘前趋势基线；历史缓存回放时不拉今日实时行情，避免污染昨收
    baselines_by_sid: dict[str, dict[str, Any]] = {}
    is_hist_replay = (cached_df is not None) or (today != datetime.now(BJ_TZ).strftime("%Y-%m-%d"))
    try:
        from intraday_minute_monitor import load_intraday_trend_baselines, fetch_a_quotes

        raw_bl = load_intraday_trend_baselines(before_date=today) or {}
        quotes = {} if is_hist_replay else (fetch_a_quotes([h["tx_code"] for h in review_positions]) if review_positions else {})
        db_p = getattr(cfg, "DB_PATH", "") if cfg else ""
        raw_pc_map: dict[str, float] = {}
        if db_p and os.path.exists(db_p):
            with closing(sqlite3.connect(db_p)) as _conn:
                for h in review_positions:
                    tx = h["tx_code"]
                    sym = tx[2:] + (".SH" if tx.startswith("sh") else ".SZ")
                    row = _conn.execute(
                        "SELECT raw_close FROM minute_bars WHERE symbol=? AND trade_date<? AND raw_close>0 ORDER BY bar_time DESC LIMIT 1",
                        (sym, today),
                    ).fetchone()
                    if row and row[0]:
                        raw_pc_map[tx] = float(row[0])
        for h in review_positions:
            tx = h["tx_code"]
            sid = to_em_secid(tx)
            b = dict(raw_bl.get(tx) or {})
            struct = b.get("structure") if isinstance(b.get("structure"), dict) else {}
            phase_txt = str(struct.get("phase") or b.get("phase") or b.get("stage") or "")
            phase_rebound = ("B反" in phase_txt) and ("走弱" not in phase_txt) and ("失守" not in phase_txt)
            b["rebound"] = bool(struct.get("rebound") or b.get("rebound") or phase_rebound)
            b["allow_pos_t"] = bool(b.get("allow_pos_t"))
            q = quotes.get(tx) or {}
            real_pc = float(q.get("prev_close") or raw_pc_map.get(tx) or 0.0)
            hfq_c = float(b.get("close") or b.get("prev_close") or b.get("last_close") or 0.0)
            if real_pc > 0:
                scale = (real_pc / hfq_c) if hfq_c > 0 else 1.0
                b["prev_close"] = real_pc
                raw_m60 = float(b.get("m60_ma55_hfq") or b.get("ma55_60m") or 0.0)
                raw_md = float(b.get("d_ma55_hfq") or b.get("ma55_d") or 0.0)
                raw_hi10 = float(struct.get("upper") or b.get("hi10") or 0.0)
                if raw_m60 > 0:
                    b["ma55_60m"] = raw_m60 * scale
                if raw_md > 0:
                    b["ma55_d"] = raw_md * scale
                if raw_hi10 > 0:
                    b["hi10"] = raw_hi10 * scale
            if b:
                baselines_by_sid[sid] = b
    except Exception:
        pass

    holding_sims: list[tuple[str, dict[str, Any]]] = []
    summaries: list[dict[str, Any]] = []
    frames: list[pd.DataFrame] = []
    failed = 0

    for idx, (sid, label) in enumerate(targets, 1):
        try:
            if cached_df is not None:
                sub = cached_df[cached_df["secid"] == sid]
                name = str(sub["name"].iloc[0]) if "name" in sub.columns and not sub.empty else label
                klines = [
                    f"{r.ts},{r.open},{r.close},{r.high},{r.low},{r.vol},{r.amt}"
                    for r in sub.itertuples(index=False)
                ]
            else:
                name, klines = fetch_1m_bars(sid, base_sleep=sleep_sec)
            res = parse_and_analyze_1m(klines, target_date=today)
            if res:
                df_1m = res.pop("df_1m")
                res["secid"] = sid
                res["name"] = name or label
                _b_pc = float((baselines_by_sid.get(sid) or {}).get("prev_close") or 0.0)
                if _b_pc > 0:
                    res["day_ret"] = round((res["close"] / _b_pc - 1.0) * 100.0, 2)
                else:
                    _db_ret = _lookup_today_ret_from_db(secid_to_tx(sid), today)
                    if _db_ret is not None:
                        res["day_ret"] = _db_ret
                h_cfg = holdings_by_sid.get(sid)
                if h_cfg is not None:
                    b_info = baselines_by_sid.get(sid, {})
                    pc = float(b_info.get("prev_close") or res["open"])
                    tx = h_cfg["tx_code"]
                    if h_cfg.get("t1_locked"):
                        bh_ret = (res["close"] / pc - 1.0) * 100.0 if pc > 0 else res["intraday_ret"]
                        cost_val = h_cfg.get("cost")
                        cost_note = f"｜建仓成本 {float(cost_val):.3f} vs 收盘 {res['close']:.3f}" if cost_val else ""
                        sim = {
                            "bh_ret": bh_ret,
                            "t_alpha_acct": 0.0,
                            "signals": [f"当日新开仓（T+1锁定，不可卖出/禁做T与止损）{cost_note}"],
                            "action_tag": h_cfg.get("action_tag", "今日新开(T+1锁定)"),
                        }
                    else:
                        sh_cnt = int(h_cfg.get("start_shares") or 0)
                        sim = simulate_holding_v36(
                            df_1m,
                            prev_close=pc,
                            ma55_60m=float(b_info.get("ma55_60m") or 0.0),
                            ma55_d=float(b_info.get("ma55_d") or 0.0),
                            hi10=float(b_info.get("hi10") or 0.0),
                            is_etf=tx.startswith(("sh5", "sz1")),
                            allow_pos_t=bool(b_info.get("allow_pos_t", False)),
                            rebound=bool(b_info.get("rebound", False)),
                            stop_pct=float(h_cfg.get("stop_pct", -5.0)),
                            rev_t_vwap=float(h_cfg.get("rev_t_vwap", 2.0)),
                            pos_t_vwap=float(h_cfg.get("pos_t_vwap", -2.0)),
                            weight_pct=float(h_cfg.get("weight_pct", 10.0)),
                            tx_code=tx,
                            total_shares=sh_cnt,
                        )
                        sim["action_tag"] = h_cfg.get("action_tag", "持仓")
                    res["v36_sim"] = sim
                    holding_sims.append((res["name"], sim))
                summaries.append(res)
                if cached_df is None and keep_raw:
                    save_df = df_1m.copy()
                    save_df.insert(0, "name", res["name"])
                    save_df.insert(0, "secid", sid)
                    frames.append(save_df)
        except Exception as exc:
            failed += 1
            print(f"  [跳过] {label}({sid}): {exc}", flush=True)
        if cached_df is None and idx < len(targets):
            time.sleep(sleep_sec)

    if cached_df is None and keep_raw and frames:
        pd.concat(frames, ignore_index=True).to_csv(cache_path, index=False, compression="gzip")
        print(f"[分钟复盘] 已保存本地缓存: {cache_path.relative_to(BASE_DIR).as_posix()}", flush=True)
    elif not keep_raw and cache_path.exists():
        cache_path.unlink(missing_ok=True)
        print(f"[分钟复盘] 已按参数清理本地缓存: {cache_path.name}", flush=True)

    tmp_dir = BASE_DIR / "tmp_minutes" / today
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)

    summaries.sort(key=lambda x: x["intraday_ret"], reverse=True)
    wl_payload: dict[str, Any] = {}
    try:
        wl_p = getattr(cfg, "WATCHLIST_PATH", "") if cfg else ""
        if wl_p and os.path.exists(wl_p):
            wl_payload = json.loads(Path(wl_p).read_text(encoding="utf-8")) or {}
    except Exception:
        wl_payload = {}
    day_snap = None
    try:
        from aaa_core.position_history import get_day_snapshot
        day_snap = get_day_snapshot(today)
    except Exception:
        day_snap = None
    chi_map = get_chi_map()
    market_overview = fetch_market_overview(
        today, db_path=getattr(cfg, "DB_PATH", None), cache_dir=cache_dir, refresh=force_refresh,
    )
    major_news_log = load_day_major_news(today)
    save_daily_watchlist_snapshot(today, wl_payload)

    report_path = review_path(BASE_DIR, today)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    cache_rel = cache_path.relative_to(BASE_DIR).as_posix()
    cache_note = f"已保留本地缓存 `{cache_rel}`（复跑零网络复用）" if keep_raw else "已按 --cleanup 参数清理"
    lines = [
        f"# {today} 盘后分钟 K 线复盘报告（{mode_lbl}）",
        f"- 成功分析：**{len(summaries)}** 只｜失败跳过：{failed} 只",
        f"- 原始分钟数据：{cache_note}",
        "",
    ]
    narrative_lines = build_daily_narrative_section(
        today,
        summaries,
        holding_sims,
        hot_boards,
        wl_payload=wl_payload,
        day_snap=day_snap,
        chi_map=chi_map,
        market_overview=market_overview,
        major_news_log=major_news_log,
    )
    narrative_lines.extend(["", *dual_track_lines(today, BASE_DIR)])
    lines.extend(narrative_lines)
    if hot_boards:
        lines.extend([
            "",
            "## 当日领涨板块与选出龙头",
            "",
            "| 板块 | 类型 | 板块涨跌 | 成交额(亿) | 选出龙头与活跃前排（★主龙头） |",
            "| :--- | :--- | ---: | ---: | :--- |",
        ])
        for b in hot_boards:
            ld_txt = "；".join(
                f"{'★' if ld.get('is_leader') else ''}{ld['name']}({ld['pct']:+.2f}%/{ld['amt_yi']:.1f}亿)"
                for ld in (b.get("leaders") or [])
            ) or "无达标放量标的"
            lines.append(f"| {b['name']} | {b['type']} | {b['pct']:+.2f}% | {b['amt_yi']:.1f} | {ld_txt} |")
    lines.extend([
        "",
        "## 核心池全量分时明细",
        "",
        "| 标的 | 开 / 高(@时点) / 低(@时点) / 收 | 日内涨跌 | 均价上方占比 | 均价偏离区间 | 5m最大脉冲 | 成交额(亿) |",
        "| :--- | :--- | ---: | ---: | :--- | ---: | ---: |",
    ])
    for s in summaries[:40]:
        lines.append(
            f"| {s['name']} | {s['open']:.3f} / {s['high']:.3f}({s['high_time']}) / {s['low']:.3f}({s['low_time']}) / {s['close']:.3f} "
            f"| {s['intraday_ret']:+.2f}% | {s['above_vwap_pct']:.0f}% | {s['min_vwap_dev']:+.2f}% ~ {s['max_vwap_dev']:+.2f}% "
            f"| {s['max_5m_jump']:+.2f}% | {s['amt_yi']:.2f} |"
        )
    if holding_sims:
        total_alpha = sum(s["t_alpha_acct"] for _, s in holding_sims)
        lot_tag = f"对比昨日({prev_snap_date})底仓·T+1手数校验" if prev_snap_date else ("已按实盘手数校验" if pos_shares_map else "按百分比估算")
        lines.extend([
            "",
            f"## 持仓 V3.8 盘中分钟级策略回测（{lot_tag}｜模拟做 T 合计账户增厚：{total_alpha:+.3f}%）",
            "",
            "| 持仓 | 持仓变化(昨→今) | 不动收益 | 模拟做T账户贡献 | 触发信号流水 |",
            "| :--- | :--- | ---: | ---: | :--- |",
        ])
        for h_name, sim in holding_sims:
            sig_txt = "；".join(sim["signals"]) if sim["signals"] else "全天静默"
            act_txt = sim.get("action_tag", "持仓")
            lines.append(f"| {h_name} | {act_txt} | {sim['bh_ret']:+.2f}% | {sim['t_alpha_acct']:+.3f}% | {sig_txt} |")
    chi_map = get_chi_map()
    if chi_map:
        chi_rows = []
        for s in summaries:
            mkt, raw = s["secid"].split(".", 1)
            tx = ("sh" if mkt == "1" else "sz") + raw
            if tx in chi_map:
                chi_rows.append((s, chi_map[tx]))
        if chi_rows:
            lines.extend([
                "",
                "## 池哥哥核心池当日分时复盘（独立因子对照｜【池哥哥同观点】）",
                "",
                "| 标的 | 细分环节 | 开 / 高(@时点) / 低(@时点) / 收 | 日内涨跌 | 均价上方占比 | 5m脉冲 | 成交额(亿) | 池哥哥备注 |",
                "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | :--- |",
            ])
            for s, info in chi_rows:
                lines.append(
                    f"| {s['name']} | {info.get('role', '')} | {s['open']:.3f} / {s['high']:.3f}({s['high_time']}) / {s['low']:.3f}({s['low_time']}) / {s['close']:.3f} "
                    f"| {s['intraday_ret']:+.2f}% | {s['above_vwap_pct']:.0f}% | {s['max_5m_jump']:+.2f}% | {s['amt_yi']:.2f} | {info.get('chi_action', '')} |"
                )
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    if push_fn and summaries:
        wx_body = build_wechat_daily_summary(narrative_lines, summaries, today, report_path.relative_to(BASE_DIR).as_posix())
        push_fn(
            f"{today[5:]} 收盘复盘｜持仓、次日观察与双擎",
            wx_body,
        )
    return report_path


def build_wechat_daily_summary(
    narrative_lines: list[str],
    summaries: list[dict[str, Any]],
    today: str,
    report_name: str,
) -> str:
    """微信按阅读顺序排版，完整报告继续保留板块、舆情与明细。"""
    sections = {}
    current = None
    for ln in narrative_lines:
        if ln.startswith("### "):
            current = ln
            sections[current] = []
        elif current:
            sections[current].append(ln)
    output = [f"**{today} 收盘复盘**　{len(summaries)} 只"]
    for key in ("[一、", "[二、", "[三、", "[五、", "双擎跟踪"):
        for heading, body in sections.items():
            if not heading.startswith("### " + key):
                continue
            title = heading.split("、", 1)[-1].rstrip("]") if heading.startswith("### [") else heading[4:]
            output.extend(["", "### " + title, ""])
            if key == "[二、":
                output.extend(["> 涨跌为标的表现。持仓变化取自快照，模拟信号仅供回测。", ""])
            output.extend(body)
    if summaries:
        output.extend(["", "### 核心池前排", "", "按开盘至收盘涨幅排序", ""])
        for s in summaries[:4]:
            output.append(f"- **{s['name']}**　{s['intraday_ret']:+.2f}%")
            output.append(f"  - 均价线上方时间 {s['above_vwap_pct']:.0f}%")
    output.extend(["", "完整报告", f"`{report_name}`"])
    return mobile_markdown("\n".join(output))


def main() -> None:
    ap = argparse.ArgumentParser(description="盘后 17:00 / 手动分钟 K 拉取与复盘分析")
    ap.add_argument("--full", action="store_true", help="拉取全市场 5200+ 只（耗时约 2 小时）")
    ap.add_argument("--keep", action="store_true", help="兼容旧命令，默认已保留 csv.gz 缓存，--cleanup 优先")
    ap.add_argument("--sleep", type=float, default=0.35, help="单只请求礼貌间隔秒数（默认 0.35）")
    ap.add_argument("--cleanup", action="store_true", help="分析完成后删除当日原始分钟缓存（默认保留）")
    ap.add_argument("--refresh", action="store_true", help="忽略本地缓存，强制重新拉取当日分钟数据")
    ap.add_argument("--date", type=str, default=None, help="指定复盘交易日 YYYY-MM-DD（默认按北京时间，09:30 前回退上一交易日）")
    args = ap.parse_args()
    run_daily_minute_review(full_market=args.full, keep_raw=(not args.cleanup), force_refresh=args.refresh, sleep_sec=args.sleep, target_date=args.date)


if __name__ == "__main__":
    main()
