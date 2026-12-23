#!/usr/bin/env python3
"""
V4.0 个股/ETF 全周期 K 线 & 分时红买绿卖金额拆解引擎（纯标准库 + certifi）。

支持周期：
  - 分时逐笔/秒级：15s / 60s / 300s（优先东方财富当日逐笔实测，含真实主买/主卖金额与笔数；无逐笔自动降级 1m K线估算）
  - 多周期 K 线：1m / 5m / 15m / 30m / 60m / day(日K) / week(周K) / month(月K)
  - 统一输出：OHLC、成交量、成交额、红买金额/绿卖金额/红买占比、分时 VWAP、以及 AAA 核心均线 MA55。
"""
from __future__ import annotations

import json
import ssl
import urllib.request
from typing import Any

import certifi

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
SSL_CTX = ssl.create_default_context(cafile=certifi.where())

EM_DETAILS_URL = (
    "https://push2.eastmoney.com/api/qt/stock/details/get"
    "?fields1=f1,f2,f3,f4&fields2=f51,f52,f53,f54,f55&pos=-10000&secid={secid}"
)
EM_KLINE_URL = (
    "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    "?secid={secid}&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59"
    "&klt={klt}&fqt=1&end=20500101&lmt={lmt}"
)

PERIOD_TO_KLT = {
    "1m": 1,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "60m": 60,
    "day": 101,
    "week": 102,
    "month": 103,
}

TX_MKLINE_URL = "https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={tx},{scale},,{lmt}"
TX_FQKLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={tx},{scale},,,{lmt},qfq"
PERIOD_TO_TX = {
    "1m": ("mkline", "m1"),
    "5m": ("mkline", "m5"),
    "15m": ("mkline", "m15"),
    "30m": ("mkline", "m30"),
    "60m": ("mkline", "m60"),
    "day": ("fqkline", "day"),
    "week": ("fqkline", "week"),
    "month": ("fqkline", "month"),
}


def to_tx_code(symbol: str) -> str:
    """将 588170 / sh588170 / 300461.SZ 转为腾讯代码 (sh588170 / sz300461)。"""
    s = str(symbol or "").strip().lower()
    secid = to_em_secid(symbol)
    mkt, digits = secid.split(".", 1)
    if s.startswith("bj") or s.endswith(".bj"):
        return f"bj{digits}"
    return f"{'sh' if mkt == '1' else 'sz'}{digits}"


def _fetch_tencent_klines(
    symbol: str,
    period: str,
    *,
    limit: int = 240,
    timeout: int = 10,
) -> tuple[str, float, list[str]]:
    """
    腾讯多周期 K 线主源：返回 (stock_name, prev_close, 统一格式 klines 列表)。
    格式与东财一致：'ts,open,close,high,low,vol_hand,amt_yuan,0.0'，便于直接复用 parse_em_klines_to_bars。
    """
    from aaa_core.ohlc_guard import is_valid_ohlc

    spec = PERIOD_TO_TX.get(period)
    if not spec:
        return "", 0.0, []
    kind, scale = spec
    tx = to_tx_code(symbol)
    lmt = max(10, min(int(limit or 240), 640))
    url = (
        TX_MKLINE_URL.format(tx=tx, scale=scale, lmt=lmt)
        if kind == "mkline"
        else TX_FQKLINE_URL.format(tx=tx, scale=scale, lmt=lmt)
    )
    payload = _fetch_json(url, timeout=timeout, retries=2)
    node = (payload.get("data") or {}).get(tx) or {}
    if not isinstance(node, dict) or not node:
        return "", 0.0, []

    qt = (node.get("qt") or {}).get(tx) or []
    stock_name = str(qt[1]).strip() if len(qt) > 1 and qt[1] else ""
    try:
        prev_close = float(qt[4] or 0.0) if len(qt) > 4 else 0.0
    except Exception:
        prev_close = 0.0

    raw_rows = (
        node.get(scale) or []
        if kind == "mkline"
        else (node.get(f"qfq{scale}") or node.get(scale) or [])
    )
    klines: list[str] = []
    for b in raw_rows:
        if not isinstance(b, (list, tuple)) or len(b) < 6:
            continue
        t_raw = str(b[0]).strip()
        if kind == "mkline":
            if len(t_raw) != 12 or not t_raw.isdigit():
                continue
            ts = f"{t_raw[:4]}-{t_raw[4:6]}-{t_raw[6:8]} {t_raw[8:10]}:{t_raw[10:12]}"
        else:
            ts = t_raw[:10]
        try:
            o, c, h, l = float(b[1]), float(b[2]), float(b[3]), float(b[4])
            vol = float(b[5])
        except Exception:
            continue
        if not is_valid_ohlc(o, h, l, c):
            continue
        amt = 0.0
        if kind == "fqkline" and len(b) >= 9:
            try:
                if float(b[8] or 0) > 0:
                    amt = float(b[8]) * 1e4
            except Exception:
                amt = 0.0
        if amt <= 0.0:
            amt = max(0.0, vol) * 100.0 * ((o + h + l + c) / 4.0)
        klines.append(f"{ts},{o:.4f},{c:.4f},{h:.4f},{l:.4f},{vol:.2f},{amt:.2f},0.0")
    return stock_name, prev_close, klines


def to_em_secid(symbol: str) -> str:
    """将 588170 / sh588170 / 300461.SZ 转为东方财富 secid (1.588170 / 0.300461)。"""
    s = str(symbol or "").strip().lower()
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) != 6:
        raise ValueError(f"无效的 A 股/ETF 代码: {symbol}")
    if s.startswith("sh") or s.endswith(".sh"):
        return f"1.{digits}"
    if s.startswith("sz") or s.endswith(".sz") or s.startswith("bj") or s.endswith(".bj"):
        return f"0.{digits}"
    if digits.startswith(("5", "6", "9")):
        return f"1.{digits}"
    return f"0.{digits}"


def _fetch_json(url: str, timeout: int = 10, retries: int = 2) -> dict[str, Any]:
    headers = {
        "User-Agent": UA,
        "Referer": "https://quote.eastmoney.com/",
        "Accept": "application/json, text/plain, */*",
        "Connection": "close",
    }
    last_exc: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
                return json.loads(resp.read().decode("utf-8", errors="ignore"))
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < retries:
                import time
                time.sleep(0.35 * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def estimate_buy_ratio_ohlc(
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    prev_close: float | None = None,
) -> float:
    """
    无逐笔时的红买比例估算（CLV 收盘位置 + K 线实体方向加权），返回值严格在 [0.05, 0.95]。
    """
    if high_p > low_p:
        clv = (close_p - low_p) / (high_p - low_p)
        dir_bias = 1.0 if close_p > open_p else (0.0 if close_p < open_p else 0.5)
        ratio = 0.75 * clv + 0.25 * dir_bias
    else:
        ref = prev_close if (prev_close is not None and prev_close > 0) else open_p
        if close_p > ref:
            ratio = 0.90
        elif close_p < ref:
            ratio = 0.10
        else:
            ratio = 0.50
    return round(max(0.05, min(0.95, ratio)), 4)


def attach_ma(bars: list[dict[str, Any]], window: int = 55, field: str = "ma55") -> list[dict[str, Any]]:
    """为任意周期 K 线序列补充移动平均线（默认 MA55 生命线）。"""
    running = 0.0
    closes: list[float] = []
    for b in bars:
        c = float(b["c"])
        closes.append(c)
        running += c
        if len(closes) > window:
            running -= closes[-window - 1]
        if len(closes) >= window:
            b[field] = round(running / window, 4)
        else:
            b[field] = None
    return bars


def _bucket_key(hhmmss: str, step_sec: int) -> str:
    parts = hhmmss.split(":")
    if len(parts) < 2:
        return hhmmss
    hh = int(parts[0])
    mm = int(parts[1])
    ss = int(parts[2]) if len(parts) >= 3 else 0
    total = hh * 3600 + mm * 60 + ss
    if total < 9 * 3600 + 30 * 60:
        return "09:25" if step_sec >= 60 else "09:25:00"
    b = (total // step_sec) * step_sec
    bh = b // 3600
    bm = (b % 3600) // 60
    bs = b % 60
    return f"{bh:02d}:{bm:02d}" if step_sec >= 60 else f"{bh:02d}:{bm:02d}:{bs:02d}"


def aggregate_ticks_to_bars(
    details: list[str],
    *,
    step_sec: int = 60,
    prev_close: float = 0.0,
) -> list[dict[str, Any]]:
    """
    将东财逐笔明细 ["09:30:03,9.12,450,12,2", ...] 聚合为带真实红买/绿卖金额与笔数的 K 线。
    f51=时间, f52=价格, f53=手数, f54=笔数, f55=方向(2=主买, 1=主卖, 4=中性)
    """
    buckets: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    for row in details:
        parts = str(row).split(",")
        if len(parts) < 5:
            continue
        t_str = parts[0].strip()
        try:
            price = float(parts[1])
            vol_lots = float(parts[2])
            trades = int(float(parts[3]))
            direction = int(float(parts[4]))
        except ValueError:
            continue
        if price <= 0 or vol_lots < 0:
            continue

        amt = price * vol_lots * 100.0
        key = _bucket_key(t_str, step_sec)
        b = buckets.get(key)
        if b is None:
            b = {
                "t": key,
                "o": price,
                "h": price,
                "l": price,
                "c": price,
                "vol": 0.0,
                "amt": 0.0,
                "buy_amt": 0.0,
                "sell_amt": 0.0,
                "trades": 0,
            }
            buckets[key] = b
            order.append(key)

        b["h"] = max(b["h"], price)
        b["l"] = min(b["l"], price)
        b["c"] = price
        b["vol"] += vol_lots
        b["amt"] += amt
        b["trades"] += max(trades, 1)

        if direction == 2:
            b["buy_amt"] += amt
        elif direction == 1:
            b["sell_amt"] += amt
        else:
            b["buy_amt"] += amt * 0.5
            b["sell_amt"] += amt * 0.5

    cum_amt = 0.0
    cum_shares = 0.0
    out: list[dict[str, Any]] = []
    for key in order:
        b = buckets[key]
        cum_amt += b["amt"]
        cum_shares += b["vol"] * 100.0
        vwap = (cum_amt / cum_shares) if cum_shares > 0 else b["c"]
        tot = b["amt"]
        br = (b["buy_amt"] / tot) if tot > 0 else 0.5
        pct = ((b["c"] / prev_close - 1.0) * 100.0) if prev_close > 0 else 0.0
        out.append({
            "t": b["t"],
            "o": round(b["o"], 4),
            "h": round(b["h"], 4),
            "l": round(b["l"], 4),
            "c": round(b["c"], 4),
            "vwap": round(vwap, 4),
            "ma55": None,
            "pct": round(pct, 2),
            "vol": round(b["vol"], 1),
            "amt": round(tot, 2),
            "buy_amt": round(b["buy_amt"], 2),
            "sell_amt": round(b["sell_amt"], 2),
            "buy_ratio": round(br, 4),
            "trades": b["trades"],
        })
    return attach_ma(out, window=55, field="ma55")


def parse_em_klines_to_bars(
    klines: list[str],
    *,
    is_intraday_only_latest: bool = False,
    step_sec: int | None = None,
    prev_close: float = 0.0,
) -> list[dict[str, Any]]:
    """
    将东财任意周期 K 线列表转为统一格式，估算每根 K 线的红买/绿卖金额并计算 MA55。
    支持 1m / 5m / 15m / 30m / 60m / day / week / month。
    """
    parsed: list[tuple[str, float, float, float, float, float, float, float | None]] = []
    for line in klines:
        parts = str(line).split(",")
        if len(parts) < 7:
            continue
        t_raw = parts[0].strip()
        try:
            o, c, h, l = float(parts[1]), float(parts[2]), float(parts[3]), float(parts[4])
            vol, amt = float(parts[5]), float(parts[6])
            pct_val = float(parts[8]) if len(parts) >= 9 and parts[8] not in ("", "-") else None
        except ValueError:
            continue
        from aaa_core.ohlc_guard import is_valid_ohlc
        if not is_valid_ohlc(o, h, l, c):
            continue
        parsed.append((t_raw, o, h, l, c, vol, amt, pct_val))

    if not parsed:
        return []

    if is_intraday_only_latest and " " in parsed[-1][0]:
        latest_day = parsed[-1][0].split(" ", 1)[0]
        parsed = [r for r in parsed if r[0].startswith(latest_day)]

    # 若指定 step_sec（如 300s 聚合），则按时间桶聚合
    if step_sec is not None and step_sec > 60 and " " in parsed[0][0]:
        buckets: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        prev_c = prev_close if prev_close > 0 else parsed[0][1]
        for t_raw, o, h, l, c, vol, amt, _ in parsed:
            hm = t_raw.split(" ", 1)[1][:5]
            ratio = estimate_buy_ratio_ohlc(o, h, l, c, prev_c)
            prev_c = c
            key = _bucket_key(hm + ":00", step_sec)
            b = buckets.get(key)
            if b is None:
                b = {"t": key, "o": o, "h": h, "l": l, "c": c, "vol": 0.0, "amt": 0.0, "buy_amt": 0.0, "sell_amt": 0.0}
                buckets[key] = b
                order.append(key)
            b["h"] = max(b["h"], h)
            b["l"] = min(b["l"], l)
            b["c"] = c
            b["vol"] += vol
            b["amt"] += amt
            b["buy_amt"] += amt * ratio
            b["sell_amt"] += amt * (1.0 - ratio)

        out: list[dict[str, Any]] = []
        cum_amt, cum_shares = 0.0, 0.0
        ref = prev_close if prev_close > 0 else parsed[0][1]
        for key in order:
            b = buckets[key]
            cum_amt += b["amt"]
            cum_shares += b["vol"] * 100.0
            vwap = (cum_amt / cum_shares) if cum_shares > 0 else b["c"]
            tot = b["amt"]
            br = (b["buy_amt"] / tot) if tot > 0 else 0.5
            pct = ((b["c"] / ref - 1.0) * 100.0) if ref > 0 else 0.0
            out.append({
                "t": b["t"], "o": round(b["o"], 4), "h": round(b["h"], 4), "l": round(b["l"], 4), "c": round(b["c"], 4),
                "vwap": round(vwap, 4), "ma55": None, "pct": round(pct, 2),
                "vol": round(b["vol"], 1), "amt": round(tot, 2),
                "buy_amt": round(b["buy_amt"], 2), "sell_amt": round(b["sell_amt"], 2),
                "buy_ratio": round(br, 4), "trades": 0,
            })
        return attach_ma(out, window=55, field="ma55")

    out = []
    prev_c = prev_close if prev_close > 0 else parsed[0][1]
    cum_amt, cum_shares = 0.0, 0.0
    for t_raw, o, h, l, c, vol, amt, pct_val in parsed:
        ratio = estimate_buy_ratio_ohlc(o, h, l, c, prev_c)
        if pct_val is None:
            pct = ((c / prev_c - 1.0) * 100.0) if prev_c > 0 else 0.0
        else:
            pct = pct_val
        prev_c = c
        buy_amt = amt * ratio
        sell_amt = amt - buy_amt
        cum_amt += amt
        cum_shares += vol * 100.0
        vwap = (cum_amt / cum_shares) if (is_intraday_only_latest and cum_shares > 0) else None
        t_label = t_raw.split(" ", 1)[1][:5] if (is_intraday_only_latest and " " in t_raw) else t_raw
        out.append({
            "t": t_label,
            "o": round(o, 4),
            "h": round(h, 4),
            "l": round(l, 4),
            "c": round(c, 4),
            "vwap": round(vwap, 4) if vwap is not None else None,
            "ma55": None,
            "pct": round(pct, 2),
            "vol": round(vol, 1),
            "amt": round(amt, 2),
            "buy_amt": round(buy_amt, 2),
            "sell_amt": round(sell_amt, 2),
            "buy_ratio": round(ratio, 4),
            "trades": 0,
        })
    return attach_ma(out, window=55, field="ma55")


def _summarize_bars(
    *,
    symbol: str,
    name: str,
    period: str,
    mode: str,
    mode_label: str,
    prev_close: float,
    bars: list[dict[str, Any]],
) -> dict[str, Any]:
    tot_buy = sum(x["buy_amt"] for x in bars)
    tot_sell = sum(x["sell_amt"] for x in bars)
    tot_amt = tot_buy + tot_sell
    return {
        "ok": True,
        "symbol": symbol,
        "name": name,
        "period": period,
        "mode": mode,
        "mode_label": mode_label,
        "prev_close": prev_close,
        "total_amt": round(tot_amt, 2),
        "total_buy_amt": round(tot_buy, 2),
        "total_sell_amt": round(tot_sell, 2),
        "net_buy_amt": round(tot_buy - tot_sell, 2),
        "buy_ratio": round((tot_buy / tot_amt), 4) if tot_amt > 0 else 0.5,
        "bars": bars,
    }


def fetch_kline_orderflow(
    symbol: str,
    period: str = "60s",
    *,
    name_hint: str = "",
    limit: int = 240,
    timeout: int = 10,
) -> dict[str, Any]:
    """
    统一查询接口：支持 period in {'15s','60s','300s','1m','5m','15m','30m','60m','day','week','month'}。
    """
    secid = to_em_secid(symbol)
    digits = secid.split(".", 1)[1]
    p = str(period or "60s").strip().lower()

    # 1) 分时逐笔/秒级模式（15s / 60s / 300s）
    if p in ("15s", "60s", "300s"):
        step = int(p[:-1])
        try:
            payload = _fetch_json(EM_DETAILS_URL.format(secid=secid), timeout=timeout)
            d = payload.get("data") or {}
            details = d.get("details") or []
            if details:
                prev_close = float(d.get("prePrice") or 0.0)
                stock_name = str(d.get("name") or name_hint or digits)
                bars = aggregate_ticks_to_bars(details, step_sec=step, prev_close=prev_close)
                return _summarize_bars(
                    symbol=digits,
                    name=stock_name,
                    period=p,
                    mode="tick_real",
                    mode_label=f"逐笔实测 · {p}（真实主买/主卖/笔数）",
                    prev_close=prev_close,
                    bars=bars,
                )
        except Exception:
            pass

        # 逐笔为空则降级 1m K 线估算（腾讯主源 + 东财 push2his 兜底）
        last_err = ""
        try:
            tx_name, tx_pc, tx_kl = _fetch_tencent_klines(symbol, "1m", limit=250, timeout=timeout)
            if tx_kl:
                bars = parse_em_klines_to_bars(
                    tx_kl,
                    is_intraday_only_latest=True,
                    step_sec=step if step >= 60 else 60,
                    prev_close=tx_pc,
                )
                if bars:
                    return _summarize_bars(
                        symbol=digits,
                        name=tx_name or name_hint or digits,
                        period=p,
                        mode="ohlc_est",
                        mode_label=f"1m K线估算 · {p}（腾讯主源·CLV+实体方向）",
                        prev_close=tx_pc,
                        bars=bars,
                    )
        except Exception as exc:
            last_err = str(exc)[:120]

        try:
            payload = _fetch_json(EM_KLINE_URL.format(secid=secid, klt=1, lmt=250), timeout=timeout)
            d = payload.get("data") or {}
            klines = d.get("klines") or []
            if klines:
                prev_close = float(d.get("preKPrice") or d.get("prePrice") or 0.0)
                stock_name = str(d.get("name") or name_hint or digits)
                bars = parse_em_klines_to_bars(
                    klines,
                    is_intraday_only_latest=True,
                    step_sec=step if step >= 60 else 60,
                    prev_close=prev_close,
                )
                return _summarize_bars(
                    symbol=digits,
                    name=stock_name,
                    period=p,
                    mode="ohlc_est",
                    mode_label=f"1m K线估算 · {p}（CLV+实体方向）",
                    prev_close=prev_close,
                    bars=bars,
                )
        except Exception as exc:
            last_err = str(exc)[:120]
        return {"ok": False, "symbol": digits, "name": name_hint or digits, "period": p, "error": last_err or "未获取到分时数据"}

    # 2) 多周期 K 线模式（1m / 5m / 15m / 30m / 60m / day / week / month）
    klt = PERIOD_TO_KLT.get(p)
    if klt is None:
        return {"ok": False, "symbol": digits, "name": name_hint or digits, "period": p, "error": f"不支持的周期: {p}"}

    last_err = ""
    # 1) 腾讯 K 线主源（1m/5m/15m/30m/60m/day/week/month）
    try:
        tx_name, tx_pc, tx_kl = _fetch_tencent_klines(symbol, p, limit=limit, timeout=timeout)
        if tx_kl:
            bars = parse_em_klines_to_bars(tx_kl, is_intraday_only_latest=False, prev_close=tx_pc)
            if bars:
                return _summarize_bars(
                    symbol=digits,
                    name=tx_name or name_hint or digits,
                    period=p,
                    mode="ohlc_est",
                    mode_label=f"{p} K线 · 腾讯主源 · 红买绿卖金额估算 + MA55",
                    prev_close=tx_pc,
                    bars=bars,
                )
    except Exception as exc:
        last_err = str(exc)[:120]

    # 2) 东财 push2his 兜底
    try:
        payload = _fetch_json(EM_KLINE_URL.format(secid=secid, klt=klt, lmt=limit), timeout=timeout)
        d = payload.get("data") or {}
        klines = d.get("klines") or []
        if not klines:
            return {"ok": False, "symbol": digits, "name": name_hint or digits, "period": p, "error": last_err or "K线返回为空"}
        prev_close = float(d.get("preKPrice") or d.get("prePrice") or 0.0)
        stock_name = str(d.get("name") or name_hint or digits)
        bars = parse_em_klines_to_bars(klines, is_intraday_only_latest=False, prev_close=prev_close)
        return _summarize_bars(
            symbol=digits,
            name=stock_name,
            period=p,
            mode="ohlc_est",
            mode_label=f"{p} K线 · 红买绿卖金额估算 + MA55",
            prev_close=prev_close,
            bars=bars,
        )
    except Exception as exc:
        return {"ok": False, "symbol": digits, "name": name_hint or digits, "period": p, "error": str(exc)[:120]}


def prefetch_static_charts(
    symbols: list[tuple[str, str]],
    *,
    periods: tuple[str, ...] = ("60s", "15m", "60m", "day"),
) -> dict[str, dict[str, Any]]:
    """
    静态 HTML 模式下预抓核心持仓的常用周期，返回 {code: {name, periods: {period: payload}}}。
    """
    result: dict[str, dict[str, Any]] = {}
    for sym, name in symbols[:8]:
        try:
            digits = to_em_secid(sym).split(".", 1)[1]
        except Exception:
            continue
        p_map: dict[str, Any] = {}
        resolved_name = name or digits
        for per in periods:
            res = fetch_kline_orderflow(digits, per, name_hint=resolved_name, limit=200)
            if res.get("ok"):
                resolved_name = res.get("name") or resolved_name
                p_map[per] = res
        if p_map:
            result[digits] = {"symbol": digits, "name": resolved_name, "periods": p_map}
    return result
