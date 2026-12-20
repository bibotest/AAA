#!/usr/bin/env python3
from __future__ import annotations

import os
import sqlite3
import sys
import time

import certifi

os.environ["SSL_CERT_FILE"] = certifi.where()
os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()

import tickflow
from config import DB_PATH

INDICES = ["000001.SH", "399006.SZ", "000688.SH", "000852.SH", "000300.SH"]


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS daily_bars (
            symbol TEXT NOT NULL, name TEXT, trade_date TEXT NOT NULL,
            open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL,
            PRIMARY KEY (symbol, trade_date)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_daily_date ON daily_bars(trade_date);")
    conn.commit()


def main() -> None:
    update_only = "--update" in sys.argv
    conn = sqlite3.connect(DB_PATH)
    init_db(conn)

    tf = tickflow.TickFlow.free()
    univ = tf.universes.get("CN_Equity_A")
    raw_syms = getattr(univ, "symbols", None) or univ["symbols"]
    all_symbols = INDICES + [s for s in raw_syms if s.endswith((".SH", ".SZ"))]

    if update_only:
        todo, bar_count, batch_n = all_symbols, 10, 400
        print(f"【增量更新】{len(todo)} 只标的最近 {bar_count} 个交易日...")
    else:
        done = {r[0] for r in conn.execute("SELECT symbol FROM daily_bars GROUP BY symbol HAVING COUNT(*) >= 200")}
        todo = [s for s in all_symbols if s not in done]
        bar_count, batch_n = 5500, 100
        print(f"【20年全量建库】总计 {len(all_symbols)} 只，已完成 {len(done)} 只，待拉取 {len(todo)} 只...")

    t0, total_rows = time.time(), 0
    for i in range(0, len(todo), batch_n):
        chunk = todo[i : i + batch_n]
        try:
            data_map = tf.klines.batch(chunk, period="1d", count=bar_count, adjust="backward", as_dataframe=True, max_workers=8, batch_size=50 if not update_only else 100)
        except Exception as exc:
            print(f"[批次 {i} 失败，重跑可续传] {exc}")
            continue
        rows = []
        for sym, df in data_map.items():
            if df is None or df.empty:
                continue
            for r in df.itertuples(index=False):
                rows.append((sym, getattr(r, "name", ""), str(r.trade_date), float(r.open), float(r.high), float(r.low), float(r.close), float(r.volume), float(getattr(r, "amount", 0.0) or 0.0)))
        conn.executemany("INSERT OR REPLACE INTO daily_bars VALUES (?,?,?,?,?,?,?,?,?)", rows)
        conn.commit()
        total_rows += len(rows)
        done_cnt = min(i + batch_n, len(todo))
        print(f"进度: {done_cnt}/{len(todo)} ({done_cnt/len(todo)*100:.1f}%) | 累计写入 {total_rows:,} 条 | 耗时 {time.time()-t0:.0f}s")

    final_cnt = conn.execute("SELECT COUNT(*) FROM daily_bars").fetchone()[0]
    min_d, max_d = conn.execute("SELECT MIN(trade_date), MAX(trade_date) FROM daily_bars").fetchone()
    conn.close()
    print(f"\n完成！{DB_PATH}\n总记录: {final_cnt:,} 条 | 跨度: {min_d} ~ {max_d}")


if __name__ == "__main__":
    main()