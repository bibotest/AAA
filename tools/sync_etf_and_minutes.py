#!/usr/bin/env python3
"""
补充并同步 ETF 日线（含修复 159952.SZ）以及 15 分钟 / 60 分钟复权历史 K 线至本地 ashare_20y.db。

数据表结构（独立于 daily_bars，绝不污染 A 股全市场选股表）：
  1. etf_daily_bars(symbol, name, trade_date, open, high, low, close, volume)
  2. minute_bars(symbol, period, bar_time, trade_date, open, high, low, close, volume, raw_close, adj_factor)

用法：
  python sync_etf_and_minutes.py
"""
from __future__ import annotations

import json
import sqlite3
import ssl
import time
import urllib.request
from datetime import datetime

import certifi

import sys
from pathlib import Path
_ROOT_DIR = str(Path(__file__).resolve().parent.parent)
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)

try:
    from config import DB_PATH
except Exception:
    from pathlib import Path as _P; DB_PATH = str(_P(__file__).resolve().parent.parent / 'ashare_20y.db')

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
SSL_CTX = ssl.create_default_context(cafile=certifi.where())

ETFS = [
    ("sz159952", "159952.SZ", "创业板ETF"),
    ("sh588170", "588170.SH", "科创半导ETF"),
    ("sh588000", "588000.SH", "科创50ETF"),
    ("sh510300", "510300.SH", "沪深300ETF"),
    ("sh512100", "512100.SH", "中证1000ETF"),
]

MINUTE_TARGETS = [
    ("sz300502", "300502.SZ", "新易盛", False),
    ("sh688521", "688521.SH", "芯原股份", False),
    ("sz159952", "159952.SZ", "创业板ETF", True),
    ("sh588170", "588170.SH", "科创半导ETF", True),
    ("sh588000", "588000.SH", "科创50ETF", True),
    ("sh510300", "510300.SH", "沪深300ETF", True),
    ("sh512100", "512100.SH", "中证1000ETF", True),
]


def _tx_to_symbol(tx: str) -> str:
    s = str(tx or "").strip().lower()
    if s.startswith("sh") and len(s) == 8:
        return f"{s[2:]}.SH"
    if s.startswith("sz") and len(s) == 8:
        return f"{s[2:]}.SZ"
    return s.upper()


def build_minute_targets(holdings: list[dict] | None = None) -> list[tuple[str, str, str, bool]]:
    """合并基础分钟标的与 config.HOLDINGS 中的最新持仓（自动纳入新买标的如田中精机）。"""
    out: list[tuple[str, str, str, bool]] = list(MINUTE_TARGETS)
    seen = {t[0] for t in out}
    if holdings is None:
        try:
            import config as _cfg
            holdings = getattr(_cfg, "HOLDINGS", []) or []
        except Exception:
            holdings = []
    for h in holdings:
        tx = str(h.get("tx_code") or "").strip().lower()
        if not tx or tx in seen:
            continue
        seen.add(tx)
        out.append((tx, _tx_to_symbol(tx), str(h.get("name") or tx), tx.startswith(("sh5", "sz1"))))
    return out

VALID_60M_TIMES = {"10:30:00", "11:30:00", "14:00:00", "15:00:00"}
VALID_15M_TIMES = {
    "09:45:00", "10:00:00", "10:15:00", "10:30:00",
    "10:45:00", "11:00:00", "11:15:00", "11:30:00",
    "13:15:00", "13:30:00", "13:45:00", "14:00:00",
    "14:15:00", "14:30:00", "14:45:00", "15:00:00",
}


def init_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS etf_daily_bars (
            symbol TEXT NOT NULL,
            name TEXT,
            trade_date TEXT NOT NULL,
            open REAL,
            high REAL,
            low REAL,
            close REAL,
            volume REAL,
            PRIMARY KEY (symbol, trade_date)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS minute_bars (
            symbol TEXT NOT NULL,
            period TEXT NOT NULL,
            bar_time TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            open REAL,
            high REAL,
            low REAL,
            close REAL,
            volume REAL,
            raw_close REAL,
            adj_factor REAL,
            PRIMARY KEY (symbol, period, bar_time)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_min_sym_p_dt ON minute_bars(symbol, period, trade_date);")
    conn.commit()


def sync_etf_daily(conn: sqlite3.Connection) -> None:
    print("[1/2] 同步 5 只核心 ETF 后复权日线（修复 159952.SZ day/hfqday 兼容）...", flush=True)
    ranges = [
        ("2019-01-01", "2020-12-31"),
        ("2021-01-01", "2022-12-31"),
        ("2023-01-01", "2024-12-31"),
        ("2025-01-01", "2026-12-31"),
    ]
    for tx, sym, name in ETFS:
        rows = []
        for s, e in ranges:
            url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={tx},day,{s},{e},640,hfq"
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            try:
                with urllib.request.urlopen(req, timeout=10, context=SSL_CTX) as r:
                    payload = json.loads(r.read().decode("utf-8"))
                node = (payload.get("data") or {}).get(tx) or {}
                # 关键修复：无分红 ETF（如 159952）腾讯返回 key 为 'day' 而非 'hfqday'
                bars = node.get("hfqday") or node.get("day") or []
                for b in bars:
                    if len(b) >= 6:
                        rows.append((sym, name, str(b[0]), float(b[1]), float(b[3]), float(b[4]), float(b[2]), float(b[5])))
            except Exception as exc:
                print(f"  [跳过] {sym} {s}~{e}: {exc}", flush=True)
        if rows:
            conn.executemany("INSERT OR REPLACE INTO etf_daily_bars VALUES (?,?,?,?,?,?,?,?)", rows)
            conn.commit()

    # 若单只 ETF 在腾讯 hfqday 滞后于全市场日线或其他 ETF，自动用新浪日线(scale=240)按最近重叠日复权系数兜底补齐
    ref_dt = ""
    try:
        has_d = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='daily_bars'").fetchone()
        if has_d:
            ref_dt = str(conn.execute("SELECT MAX(trade_date) FROM daily_bars").fetchone()[0] or "")
    except Exception:
        ref_dt = ""
    etf_max = str(conn.execute("SELECT MAX(trade_date) FROM etf_daily_bars").fetchone()[0] or "")
    target_dt = max(ref_dt, etf_max)
    if target_dt:
        for tx, sym, name in ETFS:
            backfill_lagging_etf_from_sina(conn, tx, sym, name, target_dt)

    summary = conn.execute(
        "SELECT symbol, name, COUNT(*), MIN(trade_date), MAX(trade_date) FROM etf_daily_bars GROUP BY symbol ORDER BY symbol"
    ).fetchall()
    for row in summary:
        print(f"  [OK] {row[0]} {row[1]}: {row[2]} 根 ({row[3]} ~ {row[4]})", flush=True)



def _fetch_sina_daily(tx: str, datalen: int = 15) -> list[dict]:
    url = (
        "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
        f"CN_MarketData.getKLineData?symbol={tx}&scale=240&ma=no&datalen={int(datalen)}"
    )
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"})
    with urllib.request.urlopen(req, timeout=12, context=SSL_CTX) as r:
        data = json.loads(r.read().decode("utf-8"))
    out = []
    for item in data or []:
        dt_str = str(item.get("day") or "").strip()[:10]
        if len(dt_str) != 10:
            continue
        out.append({
            "trade_date": dt_str,
            "open": float(item["open"]),
            "high": float(item["high"]),
            "low": float(item["low"]),
            "close": float(item["close"]),
            "volume": float(item["volume"]),
        })
    return out


def backfill_lagging_etf_from_sina(
    conn: sqlite3.Connection,
    tx: str,
    sym: str,
    name: str,
    target_date: str,
    *,
    sina_fetcher=None,
) -> int:
    """当某只 ETF 在腾讯 hfqday 落后于 target_date 时，用新浪日线按前一日复权系数对齐补齐。"""
    cur_max = str(
        conn.execute("SELECT MAX(trade_date) FROM etf_daily_bars WHERE symbol=?", (sym,)).fetchone()[0] or ""
    )
    if not target_date or (cur_max and cur_max >= target_date):
        return 0
    fetcher = sina_fetcher or _fetch_sina_daily
    try:
        sina_bars = fetcher(tx, 15)
    except Exception as exc:
        print(f"  [新浪日线兜底跳过] {sym} {name}: {exc}", flush=True)
        return 0
    if not sina_bars:
        return 0

    existing = {
        str(r[0]): (float(r[1]), float(r[2] or 0.0))
        for r in conn.execute("SELECT trade_date, close, volume FROM etf_daily_bars WHERE symbol=?", (sym,)).fetchall()
        if r[1] and float(r[1]) > 0
    }
    adj_factor = 1.0
    vol_scale = 1.0
    for b in reversed(sina_bars):
        d = b["trade_date"]
        if d in existing and b["close"] > 0:
            ex_c, ex_v = existing[d]
            adj_factor = ex_c / b["close"]
            # 关键修复：腾讯 ETF 日线成交量单位为“手”，新浪日线为“份/股”(差 100 倍)
            if ex_v > 0 and b["volume"] > 0:
                v_ratio = b["volume"] / ex_v
                if 50.0 <= v_ratio <= 200.0:
                    vol_scale = 0.01
            break

    to_insert = []
    for b in sina_bars:
        d = b["trade_date"]
        if cur_max and d <= cur_max:
            continue
        to_insert.append((
            sym,
            name,
            d,
            round(b["open"] * adj_factor, 4),
            round(b["high"] * adj_factor, 4),
            round(b["low"] * adj_factor, 4),
            round(b["close"] * adj_factor, 4),
            round(b["volume"] * vol_scale, 2),
        ))
    if not to_insert:
        return 0
    conn.executemany("INSERT OR REPLACE INTO etf_daily_bars VALUES (?,?,?,?,?,?,?,?)", to_insert)
    conn.commit()
    print(
        f"  [新浪兜底补齐] {sym} {name}: +{len(to_insert)} 根 (至 {to_insert[-1][2]}, 复权系数={adj_factor:.4f})",
        flush=True,
    )
    return len(to_insert)

def _fetch_sina_minutes(tx: str, scale: int) -> list[dict]:
    url = (
        "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
        f"CN_MarketData.getKLineData?symbol={tx}&scale={scale}&ma=no&datalen=1023"
    )
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"})
    with urllib.request.urlopen(req, timeout=12, context=SSL_CTX) as r:
        data = json.loads(r.read().decode("utf-8"))
    out = []
    valid_set = VALID_60M_TIMES if scale == 60 else VALID_15M_TIMES
    for item in data or []:
        dt_str = str(item.get("day") or "").strip()
        if len(dt_str) != 19:
            continue
        t_part = dt_str[11:]
        if t_part not in valid_set:
            continue
        out.append({
            "bar_time": dt_str,
            "trade_date": dt_str[:10],
            "open": float(item["open"]),
            "high": float(item["high"]),
            "low": float(item["low"]),
            "close": float(item["close"]),
            "volume": float(item["volume"]),
        })
    return out


def _fetch_tencent_minutes(tx: str, scale: int) -> list[dict]:
    sc = f"m{scale}"
    url = f"https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={tx},{sc},,320"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=10, context=SSL_CTX) as r:
        payload = json.loads(r.read().decode("utf-8"))
    bars = ((payload.get("data") or {}).get(tx) or {}).get(sc) or []
    valid_set = VALID_60M_TIMES if scale == 60 else VALID_15M_TIMES
    out = []
    for b in bars:
        if len(b) < 6 or len(str(b[0])) != 12:
            continue
        s = str(b[0])
        dt_str = f"{s[:4]}-{s[4:6]}-{s[6:8]} {s[8:10]}:{s[10:12]}:00"
        if dt_str[11:] not in valid_set:
            continue
        out.append({
            "bar_time": dt_str,
            "trade_date": dt_str[:10],
            "open": float(b[1]),
            "high": float(b[3]),
            "low": float(b[4]),
            "close": float(b[2]),
            "volume": float(b[5]),
        })
    return out


def _load_daily_hfq_close_map(conn: sqlite3.Connection, sym: str, is_etf: bool) -> dict[str, float]:
    table = "etf_daily_bars" if is_etf else "daily_bars"
    # 兼容本地 daily_bars(symbol='300502.SZ') 或沙箱 stock_daily(symbol='300502')
    exists = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    if exists:
        rows = conn.execute(f"SELECT trade_date, close FROM {table} WHERE symbol=?", (sym,)).fetchall()
        return {str(r[0]): float(r[1]) for r in rows if r[1] and float(r[1]) > 0}
    return {}


def _get_minute_targets() -> list[tuple[str, str, str, bool]]:
    targets = list(MINUTE_TARGETS)
    seen = {t[0] for t in targets}
    try:
        import config as _cfg
        for h in getattr(_cfg, 'HOLDINGS', []) or []:
            tx = str(h.get('tx_code') or '').strip().lower()
            if not tx or tx in seen or len(tx) < 8:
                continue
            mkt = 'SH' if tx.startswith('sh') else 'SZ'
            sym = f'{tx[2:]}.{mkt}'
            name = str(h.get('name') or sym)
            is_etf = tx.startswith(('sh5', 'sz1'))
            targets.append((tx, sym, name, is_etf))
            seen.add(tx)
    except Exception:
        pass
    return targets


def sync_minute_bars(conn: sqlite3.Connection) -> None:
    targets = build_minute_targets()
    print(f"\n[2/2] 同步 {len(targets)} 只核心标的 60 分钟与 15 分钟 K 线（自动按日线后复权对齐）...", flush=True)
    for tx, sym, name, is_etf in targets:
        hfq_map = _load_daily_hfq_close_map(conn, sym, is_etf)
        for scale in (60, 15):
            period = f"{scale}m"
            raw_bars = []
            src = ""
            for _attempt in range(2):
                try:
                    time.sleep(0.35)
                    raw_bars = _fetch_sina_minutes(tx, scale)
                    if raw_bars:
                        src = "新浪"
                        break
                except Exception:
                    time.sleep(0.8)
            if not raw_bars:
                try:
                    raw_bars = _fetch_tencent_minutes(tx, scale)
                    src = "腾讯"
                except Exception as exc:
                    print(f"  [失败] {sym} {period}: {exc}", flush=True)
                    continue

            if not raw_bars:
                continue

            # 用每日 15:00 收盘价与后复权日线收盘价计算当日精确复权因子，消除除权跳空
            day_close_raw = {b["trade_date"]: b["close"] for b in raw_bars if b["bar_time"].endswith("15:00:00") and b["close"] > 0}
            adj_by_day: dict[str, float] = {}
            last_factor = 1.0
            for dt in sorted({b["trade_date"] for b in raw_bars}):
                rc = day_close_raw.get(dt)
                hc = hfq_map.get(dt)
                if rc and hc and rc > 0:
                    last_factor = hc / rc
                adj_by_day[dt] = last_factor

            to_insert = []
            for b in raw_bars:
                f = adj_by_day.get(b["trade_date"], 1.0)
                to_insert.append((
                    sym, period, b["bar_time"], b["trade_date"],
                    round(b["open"] * f, 4),
                    round(b["high"] * f, 4),
                    round(b["low"] * f, 4),
                    round(b["close"] * f, 4),
                    b["volume"],
                    b["close"],
                    round(f, 6),
                ))
            conn.executemany(
                "INSERT OR REPLACE INTO minute_bars VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                to_insert,
            )
            conn.commit()
            print(
                f"  [OK] {sym} {name:6s} {period} ({src}): {len(to_insert):4d} 根 "
                f"({to_insert[0][2][:10]} ~ {to_insert[-1][2][:10]})",
                flush=True,
            )


def main() -> None:
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 数据库路径: {DB_PATH}", flush=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    try:
        init_tables(conn)
        sync_etf_daily(conn)
        sync_minute_bars(conn)
    finally:
        conn.close()
    print("\n全部同步完成！建议每个交易日收盘后运行一次以持续沉淀本地分钟历史库。", flush=True)


if __name__ == "__main__":
    main()
