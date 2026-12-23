#!/usr/bin/env python3
"""
main (V3.0.0) vs dev (V3.1) 盘后策略 A/B 对比与 T+1/T+3/T+5 实盘准确度追踪器。

使用方法：
  1. 确保本地已运行 `python daily_scanner.py`（以 dev 分支策略推送当日选股并更新本地库）。
  2. 运行 `python branch_ab_compare.py`：
     - 从本地 `ashare_20y.db` 读取同一份全市场数据（保证公平对比，排除网络丢包差异）；
     - 分别按 `main`（纯日线打分）和 `dev`（叠加东财盘口质量分 + 封板率<60%降级门控）生成观察池；
     - 将当日两边选股追加写入 `ab_picks_history.csv`；
     - 自动回填历史交易日已走出的严格 T+1（D+1 开盘买入 → D+1/D+3/D+5 收盘卖出，扣 0.30% 双边成本）收益；
     - 通过 Server酱 推送当日差异与累计胜率计分卡。
  可选参数：
    --no-push   仅终端打印并更新 CSV，不发送微信推送
    --backfill-only  仅回填历史收益并输出统计，不记录今日新信号
"""
from __future__ import annotations

import csv
import json
import os
import sqlite3
import ssl
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import certifi
import pandas as pd

from config import DB_PATH, SERVERCHAN_KEY
from aaa_core.sentiment_pool import fetch_market_sentiment

BJ_TZ = timezone(timedelta(hours=8))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
SSL_CTX = ssl.create_default_context(cafile=certifi.where())
COST_PCT = 0.30  # 双边交易成本假设：0.30%

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
AB_CSV_PATH = os.path.join(BASE_DIR, "ab_picks_history.csv")
CSV_FIELDS = [
    "signal_date", "branch", "tag", "symbol", "name", "pct_d0",
    "score", "relay_gate", "d1_date", "d1_open", "one_word_blocked",
    "ret_d1_t1", "ret_d3_t1", "ret_d5_t1",
]


def push_wechat(title: str, content: str) -> bool:
    if not SERVERCHAN_KEY or "填入你" in SERVERCHAN_KEY:
        print(f"[未配置SendKey] {title}\n{content}\n", flush=True)
        return True
    data = urllib.parse.urlencode({"title": title, "desp": content}).encode("utf-8")
    req = urllib.request.Request(
        f"https://sctapi.ftqq.com/{SERVERCHAN_KEY}.send",
        data=data,
        headers={"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15, context=SSL_CTX) as r:
            res = json.loads(r.read().decode("utf-8"))
        ok = res.get("code") == 0
        print(f"[{datetime.now(BJ_TZ).strftime('%H:%M:%S')}] A/B对比推送: code={res.get('code')} | {title}", flush=True)
        return ok
    except Exception as exc:
        print(f"[推送异常] {exc}", flush=True)
        return False


def _select_watchlist(
    pools: dict[str, list[dict]],
    bull_env: bool,
    panic_active: bool,
    relay_friendly: bool,
    is_dev: bool,
) -> list[dict]:
    new_wl, seen = [], set()

    def add_wl(lst: list[dict], limit: int, force_watch_only: bool = False) -> None:
        cnt = 0
        for r in lst:
            if r["sym"] in seen or len(new_wl) >= 7:
                continue
            seen.add(r["sym"])
            new_wl.append({
                "symbol": r["sym"],
                "name": r["name"],
                "tag": r["tag"],
                "pct_d0": r["pct"],
                "score": round(r["final_score"], 3),
                "relay_gate": "WATCH_ONLY" if force_watch_only else "NORMAL",
            })
            cnt += 1
            if cnt >= limit:
                break

    s2_watch = is_dev and (not relay_friendly)
    if panic_active:
        add_wl(pools["s4"], 3)
        add_wl(pools["s1"], 2)
        add_wl(pools["v2b"], 2)
    elif bull_env:
        add_wl(pools["s2"], 1 if s2_watch else 2, force_watch_only=s2_watch)
        add_wl(pools["v2b"], 2)
        add_wl(pools["s1"], 1)
        add_wl(pools["uzi"], 1)
        add_wl(pools["seq"], 1)
    else:
        add_wl(pools["s1"], 2)
        add_wl(pools["v2b"], 2)
        add_wl(pools["s2"], 1 if s2_watch else 2, force_watch_only=s2_watch)
        add_wl(pools["uzi"], 1)
    return new_wl


def run_ab_on_latest_date() -> tuple[str, dict, list[dict], list[dict]]:
    if not os.path.exists(DB_PATH):
        raise FileNotFoundError(f"未找到本地数据库: {DB_PATH}")

    conn = sqlite3.connect(DB_PATH)
    try:
        idx_df = pd.read_sql_query(
            "SELECT trade_date, close FROM daily_bars WHERE symbol='000001.SH' ORDER BY trade_date DESC LIMIT 70",
            conn,
        ).sort_values("trade_date")
        if len(idx_df) < 60:
            raise RuntimeError("上证指数历史数据不足 60 根")
        latest_date = str(idx_df["trade_date"].iloc[-1])
        idx_close = float(idx_df["close"].iloc[-1])
        idx_ma60 = float(idx_df["close"].tail(60).mean())
        bull_env = idx_close >= idx_ma60

        dates = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT trade_date FROM daily_bars WHERE symbol='000001.SH' AND trade_date <= ? "
                "ORDER BY trade_date DESC LIMIT 75",
                (latest_date,),
            ).fetchall()
        ]
        start_date = dates[-1]
        df_all = pd.read_sql_query(
            """
            SELECT symbol, name, trade_date, open, high, low, close, volume, amount
            FROM daily_bars
            WHERE trade_date >= ? AND trade_date <= ?
              AND symbol NOT IN ('000001.SH','399006.SZ','000688.SH','000852.SH','000300.SH')
            ORDER BY symbol, trade_date
            """,
            conn,
            params=(start_date, latest_date),
        )
    finally:
        conn.close()

    sentiment = fetch_market_sentiment(latest_date, cache_ttl=60)
    zt_map = sentiment.get("zt_map", {})
    hot_inds = set(sentiment.get("hot_industries", []))
    sent_avail = bool(sentiment.get("available", False))
    relay_friendly = bool(sentiment.get("relay_friendly", True)) if sent_avail else True

    main_raw = {k: [] for k in ("s2", "s1", "s4", "v2b", "seq", "uzi")}
    dev_raw = {k: [] for k in ("s2", "s1", "s4", "v2b", "seq", "uzi")}
    hit_tags: dict[str, list[str]] = {}
    scanned = 0

    for sym, df in df_all.groupby("symbol", sort=False):
        if len(df) < 62:
            continue
        name = str(df["name"].iloc[-1]) if "name" in df.columns else ""
        if not name or "ST" in name.upper() or "退" in name or str(df["trade_date"].iloc[-1]) != latest_date:
            continue
        scanned += 1

        c = df["close"].astype(float)
        h = df["high"].astype(float)
        l = df["low"].astype(float)
        v = df["volume"].astype(float)
        amt = float(df["amount"].iloc[-1]) if "amount" in df.columns else 0.0
        close_now, high_now, low_now, prev_close = float(c.iloc[-1]), float(h.iloc[-1]), float(l.iloc[-1]), float(c.iloc[-2])
        if prev_close <= 0 or close_now <= 0:
            continue

        pct_s = c.pct_change() * 100.0
        pct = float(pct_s.iloc[-1])
        if (low_now == high_now) and (pct >= 9.5):
            continue

        prev5_max_pct = float(pct_s.iloc[-6:-1].max())
        pct_3d = (close_now / float(c.iloc[-4]) - 1.0) * 100.0
        pct_5d = (close_now / float(c.iloc[-6]) - 1.0) * 100.0
        amp = high_now - low_now
        close_pos = ((close_now - low_now) / amp) if amp > 0 else 1.0

        ma5, ma20, ma60 = float(c.tail(5).mean()), float(c.tail(20).mean()), float(c.tail(60).mean())
        ma60_prev5 = float(c.iloc[-65:-5].mean()) if len(c) >= 65 else ma60
        ma60_up = ma60 >= ma60_prev5 * 0.995
        low60 = float(l.tail(60).min())
        high20_prev = float(h.iloc[-21:-1].max())
        vol_ma5 = float(v.iloc[-6:-1].mean())
        vr = (float(v.iloc[-1]) / vol_ma5) if vol_ma5 > 0 else 1.0
        pos_low60 = (close_now / low60 - 1.0) * 100.0 if low60 > 0 else 999.0

        is_20cm = sym.startswith(("30", "68"))
        zt_th, dt_th, zt_prev = (19.3, -19.5, 18.5) if is_20cm else (9.5, -9.5, 9.3)
        amt_yi = amt / 1e8
        base_score = close_pos * 3.0 + min(vr, 4.0) * 0.6 + min(amt_yi / 10.0, 2.5)
        zt_info = zt_map.get(sym.split(".")[0])

        tags = []

        def push_item(key: str, label: str, dev_bonus: float = 0.0) -> None:
            main_raw[key].append({"sym": sym, "name": name, "pct": pct, "score": base_score})
            dev_raw[key].append({"sym": sym, "name": name, "pct": pct, "score": base_score + dev_bonus})
            tags.append(label)

        if (pct >= zt_th) and (close_now >= high_now * 0.995) and (prev5_max_pct < zt_prev) and (pos_low60 <= 40.0) and (amt >= 4e8):
            bonus = 0.0
            if zt_info:
                if zt_info["fbt_raw"] <= 103000:
                    bonus += 1.0
                if zt_info["zbc"] <= 1:
                    bonus += 0.6
                elif zt_info["zbc"] >= 3:
                    bonus -= 1.2
                if zt_info["hybk"] in hot_inds:
                    bonus += 0.8
            push_item("s2", "Opt首板", dev_bonus=bonus)
        if (prev_close > ma60) and ma60_up and (pct <= dt_th) and (amt >= 2e8):
            push_item("s1", "Opt严格错杀")
        if (not bull_env) and (pct_3d <= -12.0) and (pos_low60 <= 25.0) and (vr >= 1.5) and (amt >= 3e8):
            main_raw["s4"].append({"sym": sym, "name": name, "pct": pct, "score": base_score})
            dev_raw["s4"].append({"sym": sym, "name": name, "pct": pct, "score": base_score})
        if (pos_low60 <= 18.0) and (3.0 <= pct <= 8.5) and (vr >= 2.2) and (close_pos >= 0.65) and (amt >= 4e8):
            push_item("v2b", "Opt低位点火")
        if (close_now > high20_prev) and (ma20 >= ma60 * 0.98) and (2.0 <= pct <= 8.5) and (vr >= 1.8) and (close_pos >= 0.65) and (amt >= 6e8):
            push_item("seq", "Sequoia突破")
        if (3.0 <= pct <= 7.0) and (close_now > ma20) and (close_now > ma5) and (vr >= 2.0) and (pct_5d <= 22.0) and (close_pos >= 0.75) and (amt >= 8e8):
            push_item("uzi", "UZI量价代理")
        if tags:
            hit_tags[sym] = tags

    panic_active = len(main_raw["s4"]) >= 25
    if not panic_active:
        main_raw["s4"] = []
        dev_raw["s4"] = []
    else:
        for r in main_raw["s4"]:
            hit_tags.setdefault(r["sym"], []).append("Opt恐慌超卖")

    for pools in (main_raw, dev_raw):
        for lst in pools.values():
            for r in lst:
                r_tags = hit_tags.get(r["sym"], [])
                r["tag"] = "+".join(r_tags)
                r["final_score"] = r["score"] + max(0, len(r_tags) - 1) * 1.5
            lst.sort(key=lambda x: x["final_score"], reverse=True)

    main_wl = _select_watchlist(main_raw, bull_env, panic_active, relay_friendly, is_dev=False)
    dev_wl = _select_watchlist(dev_raw, bull_env, panic_active, relay_friendly, is_dev=True)
    meta = {
        "scanned": scanned,
        "bull_env": bull_env,
        "panic_active": panic_active,
        "sentiment": sentiment,
        "s2_pool_size": len(main_raw["s2"]),
    }
    return latest_date, meta, main_wl, dev_wl


def load_csv_rows() -> list[dict]:
    if not os.path.exists(AB_CSV_PATH):
        return []
    with open(AB_CSV_PATH, "r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def save_csv_rows(rows: list[dict]) -> None:
    tmp = AB_CSV_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in CSV_FIELDS})
    os.replace(tmp, AB_CSV_PATH)


def append_today_picks(rows: list[dict], signal_date: str, main_wl: list[dict], dev_wl: list[dict]) -> list[dict]:
    existing = {(r["signal_date"], r["branch"], r["symbol"]) for r in rows}
    for branch, wl in (("main", main_wl), ("dev", dev_wl)):
        for x in wl:
            key = (signal_date, branch, x["symbol"])
            if key in existing:
                continue
            rows.append({
                "signal_date": signal_date,
                "branch": branch,
                "tag": x["tag"],
                "symbol": x["symbol"],
                "name": x["name"],
                "pct_d0": f"{x['pct_d0']:+.2f}",
                "score": f"{x['score']:.3f}",
                "relay_gate": x["relay_gate"],
                "d1_date": "",
                "d1_open": "",
                "one_word_blocked": "",
                "ret_d1_t1": "",
                "ret_d3_t1": "",
                "ret_d5_t1": "",
            })
            existing.add(key)
    return rows


def backfill_forward_returns(rows: list[dict]) -> int:
    if not rows or not os.path.exists(DB_PATH):
        return 0
    need = [r for r in rows if not r.get("ret_d5_t1")]
    if not need:
        return 0

    conn = sqlite3.connect(DB_PATH)
    updated = 0
    try:
        cache: dict[str, list[tuple[str, float, float, float, float]]] = {}
        for r in need:
            sym, sig_dt = r["symbol"], r["signal_date"]
            if sym not in cache:
                cache[sym] = conn.execute(
                    "SELECT trade_date, open, high, low, close FROM daily_bars WHERE symbol=? AND trade_date>=? ORDER BY trade_date",
                    (sym, sig_dt),
                ).fetchall()
            bars = cache[sym]
            if len(bars) < 2 or bars[0][0] != sig_dt:
                continue
            d0_close = float(bars[0][4])
            d1_dt, d1_open, d1_high, d1_low, d1_close = bars[1]
            is_20cm = sym.startswith(("30", "68"))
            zt_th = 1.193 if is_20cm else 1.095
            one_word = (d1_low == d1_high) and (d1_open >= d0_close * zt_th)

            r["d1_date"] = d1_dt
            r["d1_open"] = f"{d1_open:.3f}"
            r["one_word_blocked"] = "1" if one_word else "0"
            if one_word or d1_open <= 0:
                continue

            changed = False
            # 严格 T+1：D+1 开盘买入，D+1(不计，仅记D+2收盘为ret_d1_t1) / D+3 / D+5 收盘卖出
            for idx_k, field in ((2, "ret_d1_t1"), (4, "ret_d3_t1"), (6, "ret_d5_t1")):
                if len(bars) > idx_k and not r.get(field):
                    sell_close = float(bars[idx_k][4])
                    net_ret = (sell_close / float(d1_open) - 1.0) * 100.0 - COST_PCT
                    r[field] = f"{net_ret:.2f}"
                    changed = True
            if changed:
                updated += 1
    finally:
        conn.close()
    return updated


def _stats_line(rows: list[dict], branch: str, field: str, only_tradable: bool = False) -> str:
    vals = []
    for r in rows:
        if r.get("branch") != branch or r.get("one_word_blocked") == "1":
            continue
        if only_tradable and r.get("relay_gate") == "WATCH_ONLY":
            continue
        v = r.get(field, "")
        if v != "":
            vals.append(float(v))
    if not vals:
        return "暂无已结算样本"
    win = sum(1 for v in vals if v > 0) / len(vals) * 100.0
    avg = sum(vals) / len(vals)
    return f"n={len(vals)}｜胜率 **{win:.1f}%**｜均值 **{avg:+.2f}%**"


def main() -> None:
    no_push = "--no-push" in sys.argv
    backfill_only = "--backfill-only" in sys.argv

    rows = load_csv_rows()
    lines = []

    if not backfill_only:
        latest_date, meta, main_wl, dev_wl = run_ab_on_latest_date()
        rows = append_today_picks(rows, latest_date, main_wl, dev_wl)

        m_set = {x["symbol"] for x in main_wl}
        d_set = {x["symbol"] for x in dev_wl}
        only_dev = [x for x in dev_wl if x["symbol"] not in m_set]
        only_main = [x for x in main_wl if x["symbol"] not in d_set]
        shared = [x for x in dev_wl if x["symbol"] in m_set]

        def fmt_wl(lst: list[dict]) -> str:
            return "、".join(
                f"**{x['name']}**({x['tag']}{'/仅观察' if x['relay_gate']=='WATCH_ONLY' else ''})"
                for x in lst
            ) or "无"

        s = meta["sentiment"]
        lines.extend([
            f"**对比日期**：{latest_date}（同库公平对比，覆盖 {meta['scanned']} 只）",
            f"**短线情绪**：{s.get('summary_line', '暂不可用')}",
            "\n### 一、今日 main vs dev 观察池差异",
            f"- **共同入选（{len(shared)} 只）**：{fmt_wl(shared)}",
            f"- **仅 dev 新增（{len(only_dev)} 只）**：{fmt_wl(only_dev)}",
            f"- **仅 main 保留（{len(only_main)} 只）**：{fmt_wl(only_main)}",
        ])
        title = f"main vs dev 策略A/B对比 ({latest_date})"
    else:
        latest_date = datetime.now(BJ_TZ).strftime("%Y-%m-%d")
        title = f"main vs dev 累计准确度复盘 ({latest_date})"

    updated_cnt = backfill_forward_returns(rows)
    save_csv_rows(rows)

    lines.extend([
        f"\n### 二、累计严格 T+1 准确度（扣 0.30% 成本｜本次回填 {updated_cnt} 条）",
        "| 维度 | main (V3.0.0) | dev (V3.1 全部) | dev (剔除仅观察) |",
        "|---|---|---|---|",
        f"| 次日→D+2 | {_stats_line(rows, 'main', 'ret_d1_t1')} | {_stats_line(rows, 'dev', 'ret_d1_t1')} | {_stats_line(rows, 'dev', 'ret_d1_t1', True)} |",
        f"| 次日→D+4 | {_stats_line(rows, 'main', 'ret_d3_t1')} | {_stats_line(rows, 'dev', 'ret_d3_t1')} | {_stats_line(rows, 'dev', 'ret_d3_t1', True)} |",
        f"| 次日→D+6 | {_stats_line(rows, 'main', 'ret_d5_t1')} | {_stats_line(rows, 'dev', 'ret_d5_t1')} | {_stats_line(rows, 'dev', 'ret_d5_t1', True)} |",
        "\n> 注：新入池标的需等后续 2/4/6 个交易日行情入库后自动结算。",
    ])

    report = "\n".join(lines)
    print(report, flush=True)
    if not no_push:
        push_wechat(title, report)


if __name__ == "__main__":
    main()
