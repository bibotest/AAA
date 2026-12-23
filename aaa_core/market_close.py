"""按交易日对齐沪深 A 股和北交所成交额。只缓存已核验的完整收盘数据。"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path
from statistics import fmean

WINDOW = 250


def volume_stats(amounts):
    """单位为亿元，按从新到旧的连续交易日输入。均值基准不含当天。"""
    if not amounts:
        return {}
    today, *prior = amounts[:WINDOW]
    stats = {"total_yi": today, "window": len(prior) + 1}
    if not prior:
        return stats
    diff = today - prior[0]
    if prior[0] > 0:
        stats.update(delta_yi=diff, delta_pct=100 * diff / prior[0])
    streak = 0
    for a, b in zip(amounts[:WINDOW], prior):
        if (a - b) * diff <= 0:
            break
        streak += 1
    stats["streak"] = streak
    for n in (5, 20):
        if len(prior) >= n:
            stats[f"avg{n}_yi"] = fmean(prior[:n])
    for label, direction in (("low", -1), ("high", 1)):
        days = 1
        for value in prior:
            if (today - value) * direction <= 0:
                break
            days += 1
        if days >= 5:
            stats[label] = days
    return stats


def _feed(tf, symbol, day):
    end = datetime.fromisoformat(day + "T23:59:59+08:00")
    bars = tf.klines.get(symbol, period="1d", end_time=int(end.timestamp() * 1000),
                         count=WINDOW, as_dataframe=True)
    return {str(r.trade_date)[:10]: (float(r.close), float(r.amount))
            for r in bars.itertuples() if str(r.trade_date)[:10] <= day}


def _mainland(db, since, day):
    # 排除指数、基金和 B 股，按市场拆分以核对覆盖度。
    rows = db.execute("""
        SELECT trade_date, substr(symbol,-2), sum(amount)
        FROM daily_bars WHERE trade_date BETWEEN ? AND ? AND (
            symbol GLOB '6[0-9][0-9][0-9][0-9][0-9].SH'
            OR (symbol GLOB '[03][0-9][0-9][0-9][0-9][0-9].SZ' AND symbol NOT LIKE '399%')
        ) GROUP BY trade_date, substr(symbol,-2)
        HAVING count(amount)=count(*) AND min(amount)>=0
    """, (since, day))
    return {(d, exchange): amount for d, exchange, amount in rows}


def aligned_amounts(dates, stocks, sh, sz, bj):
    amounts = []
    for d in dates:
        a, b = stocks.get((d, "SH")), stocks.get((d, "SZ"))
        if not a or not b or any(d not in src for src in (sh, sz, bj)):
            break
        ref_sh, ref_sz, north = sh[d][1], sz[d][1], bj[d][1]
        if not all(math.isfinite(x) and x > 0 for x in (a, b, ref_sh, ref_sz, north)):
            break
        # 综合指数口径略宽，仅校验覆盖。明显缺数时停止，避免制造假低点。
        if not (0.99 <= a / ref_sh <= 1.01 and 0.99 <= b / ref_sz <= 1.01):
            break
        amounts.append((a + b + north) / 1e8)
    return amounts


def close_history(db_path, day):
    """不改写主库。成交额不完整时仍返回可核验的指数涨跌。"""
    if not db_path or not Path(db_path).is_file():
        return {}
    import tickflow

    with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        local = {}
        for symbol in ("000001.SH", "399006.SZ", "000688.SH"):
            rows = db.execute("SELECT trade_date,close,amount FROM daily_bars WHERE symbol=? "
                              "AND trade_date<=? ORDER BY trade_date DESC LIMIT ?", (symbol, day, WINDOW))
            local[symbol] = {d: (c, a) for d, c, a in rows}
        sh = local["000001.SH"]
        if day not in sh:
            return {}
        tf = tickflow.TickFlow.free()
        for symbol in ("399001.SZ", "899050.BJ"):
            try:
                local[symbol] = _feed(tf, symbol, day)
            except Exception as exc:
                print(f"[收盘行情] {symbol} 暂缺 ({type(exc).__name__})")
                local[symbol] = {}
        sz, bj = local["399001.SZ"], local["899050.BJ"]
        dates = sorted(set(sh) | set(sz) | set(bj), reverse=True)[:WINDOW]
        stocks = _mainland(db, dates[-1], day) if day in sz and day in bj else {}
    result = volume_stats(aligned_amounts(dates, stocks, sh, sz, bj))
    result["quotes"] = {}
    if len(dates) > 1:
        prev = dates[1]
        for symbol, bars in local.items():
            if day in bars and prev in bars and bars[prev][0] > 0:
                c, amt = bars[day]
                if c > 0 and math.isfinite(c):
                    result["quotes"][symbol] = (c, (c / bars[prev][0] - 1) * 100, amt, bars[prev][1])
    return result


def cached_close(folder, day):
    if folder:
        try:
            obj = json.loads((Path(folder) / f"market_close_{day}.json").read_text("utf8"))
            if (isinstance(obj, dict) and obj.get("date") == day
                    and 0 < obj["total_yi"] < math.inf and len(obj["indices"]) == 4
                    and all(isinstance(x["name"], str) and math.isfinite(x["pct"]) for x in obj["indices"])):
                return obj
        except (OSError, ValueError, TypeError, KeyError):
            pass
    return {}


def save_close(folder, data):
    if not folder or not data.get("total_yi") or len(data.get("indices", [])) != 4:
        return
    path = Path(folder) / ("market_close_" + data["date"] + ".json")
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False, mode="w", encoding="utf8") as f:
            tmp = Path(f.name)
            json.dump(data, f, ensure_ascii=False, allow_nan=False, indent=2)
        os.replace(tmp, path)
    except (OSError, ValueError) as exc:
        print(f"[收盘缓存写入失败] {exc}")
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)
