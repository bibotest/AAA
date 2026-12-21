#!/usr/bin/env python3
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
    from chi_pool import format_chi_badge, get_chi_map, get_chi_stocks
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


def fetch_today_zt_codes(
    trade_date: str | None = None,
    max_count: int = 15,
    min_amt_yi: float = 3.0,
) -> list[tuple[str, str]]:
    """拉取当日沪深非 ST 涨停精锐（成交额 >= 3 亿，连板高度优先、成交额次之，最多 15 只）。"""
    date_ymd = (trade_date or datetime.now(BJ_TZ).strftime("%Y%m%d")).replace("-", "")[:8]
    try:
        from sentiment_pool import _fetch_em_pool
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


def fetch_hot_sector_leader_codes(
    top_boards: int = 3,
    per_board: int = 3,
    min_amt_yi: float = 3.0,
) -> list[tuple[str, str]]:
    """拉取当日涨幅前 3 强板块的活跃领涨龙（每板块最多 3 只，成交额 >= 3 亿，非 ST）。"""
    try:
        from sector_radar import fetch_board_constituents, fetch_top_sectors
        boards = fetch_top_sectors(pz=25)
    except Exception:
        return []
    picked_boards = [b for b in boards if b.get("pct", 0.0) >= 1.5][:top_boards] or boards[:top_boards]
    out: list[tuple[str, str]] = []
    for b in picked_boards:
        try:
            cons = fetch_board_constituents(b["code"], pz=25)
        except Exception:
            continue
        added = 0
        for s in cons:
            if float(s.get("amt_yi") or 0.0) < min_amt_yi:
                continue
            out.append((s["code"], s.get("name") or s["code"]))
            added += 1
            if added >= per_board:
                break
        time.sleep(0.25)
    return out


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
        for h in getattr(cfg, "HOLDINGS", []) or []:
            if add(h.get("tx_code", ""), h.get("name", h.get("tx_code", ""))):
                c_hold += 1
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
    today = target_date or datetime.now(BJ_TZ).strftime("%Y-%m-%d")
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

    holdings_list = list(getattr(cfg, "HOLDINGS", []) or []) if cfg else []
    holdings_by_sid = {to_em_secid(h["tx_code"]): h for h in holdings_list}
    pos_weights_map = (getattr(cfg, "POSITION_WEIGHTS", None) or {}) if cfg else {}
    pos_shares_map = (getattr(cfg, "POSITION_SHARES", None) or {}) if cfg else {}
    if holdings_list and not pos_shares_map:
        print("[分钟复盘] 提示：config.py 尚未配置 POSITION_SHARES，持仓回测暂按百分比估算。", flush=True)

    # 读取严格 before_date=today 的盘前趋势基线；历史缓存回放时不拉今日实时行情，避免污染昨收
    baselines_by_sid: dict[str, dict[str, Any]] = {}
    is_hist_replay = (cached_df is not None) or (today != datetime.now(BJ_TZ).strftime("%Y-%m-%d"))
    try:
        from intraday_minute_monitor import load_intraday_trend_baselines, fetch_a_quotes

        raw_bl = load_intraday_trend_baselines(before_date=today) or {}
        quotes = {} if is_hist_replay else (fetch_a_quotes([h["tx_code"] for h in holdings_list]) if holdings_list else {})
        db_p = getattr(cfg, "DB_PATH", "") if cfg else ""
        raw_pc_map: dict[str, float] = {}
        if db_p and os.path.exists(db_p):
            with closing(sqlite3.connect(db_p)) as _conn:
                for h in holdings_list:
                    tx = h["tx_code"]
                    sym = tx[2:] + (".SH" if tx.startswith("sh") else ".SZ")
                    row = _conn.execute(
                        "SELECT raw_close FROM minute_bars WHERE symbol=? AND trade_date<? AND raw_close>0 ORDER BY bar_time DESC LIMIT 1",
                        (sym, today),
                    ).fetchone()
                    if row and row[0]:
                        raw_pc_map[tx] = float(row[0])
        for h in holdings_list:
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
                h_cfg = holdings_by_sid.get(sid)
                if h_cfg is not None:
                    b_info = baselines_by_sid.get(sid, {})
                    pc = float(b_info.get("prev_close") or res["open"])
                    tx = h_cfg["tx_code"]
                    sh_cnt = int(pos_shares_map.get(tx) or h_cfg.get("shares") or 0)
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
                        weight_pct=float(pos_weights_map.get(tx, 10.0)),
                        tx_code=tx,
                        total_shares=sh_cnt,
                    )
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
    report_path = BASE_DIR / f"daily_minute_review_{today}.md"
    cache_rel = cache_path.relative_to(BASE_DIR).as_posix()
    cache_note = f"已保留本地缓存 `{cache_rel}`（复跑零网络复用）" if keep_raw else "已按 --cleanup 参数清理"
    lines = [
        f"# {today} 盘后分钟 K 线复盘报告（{mode_lbl}）",
        f"- 成功分析：**{len(summaries)}** 只｜失败跳过：{failed} 只",
        f"- 原始分钟数据：{cache_note}",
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
        lot_tag = "已按实盘手数校验" if pos_shares_map else "按百分比估算"
        lines.extend([
            "",
            f"## 持仓 V3.6 盘中分钟级策略回测（{lot_tag}｜模拟做 T 合计账户增厚：{total_alpha:+.3f}%）",
            "",
            "| 持仓 | 不动收益 | 模拟做T账户贡献 | 触发信号流水 |",
            "| :--- | ---: | ---: | :--- |",
        ])
        for h_name, sim in holding_sims:
            sig_txt = "；".join(sim["signals"]) if sim["signals"] else "全天静默"
            lines.append(f"| {h_name} | {sim['bh_ret']:+.2f}% | {sim['t_alpha_acct']:+.3f}% | {sig_txt} |")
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
        top_lines = "\n".join(
            f"- **{s['name']}**：日内 {s['intraday_ret']:+.2f}%｜均价上方 {s['above_vwap_pct']:.0f}%｜5m脉冲 {s['max_5m_jump']:+.2f}%"
            for s in summaries[:6]
        )
        push_fn(
            f"【17:00盘后分钟复盘】已分析 {len(summaries)} 只（{mode_lbl}）",
            f"已完成 {today} 1m/5m/15m/60m 分钟级统计，报告已保存至 `{report_path.name}`。\n\n{top_lines}",
        )
    return report_path


def main() -> None:
    ap = argparse.ArgumentParser(description="盘后 17:00 / 手动分钟 K 拉取与复盘分析")
    ap.add_argument("--full", action="store_true", help="拉取全市场 5200+ 只（耗时约 2 小时）")
    ap.add_argument("--keep", action="store_true", help="保留压缩后的 Parquet 文件（默认分析完自动清理）")
    ap.add_argument("--sleep", type=float, default=0.35, help="单只请求礼貌间隔秒数（默认 0.35）")
    ap.add_argument("--cleanup", action="store_true", help="分析完成后删除当日原始分钟缓存（默认保留）")
    ap.add_argument("--refresh", action="store_true", help="忽略本地缓存，强制重新拉取当日分钟数据")
    args = ap.parse_args()
    run_daily_minute_review(full_market=args.full, keep_raw=(not args.cleanup), force_refresh=args.refresh, sleep_sec=args.sleep)


if __name__ == "__main__":
    main()
