#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sqlite3
import ssl
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import certifi
import pandas as pd

os.environ["SSL_CERT_FILE"] = certifi.where()
os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()

import tickflow
from config import DB_PATH, LAST_DATE_PATH, SERVERCHAN_KEY, WATCHLIST_PATH
from sentiment_pool import fetch_market_sentiment

BJ_TZ = timezone(timedelta(hours=8))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
SSL_CTX = ssl.create_default_context(cafile=certifi.where())
MIN_SCANNED_COUNT = 4500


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
        print(f"[{datetime.now(BJ_TZ).strftime('%H:%M:%S')}] 微信推送: code={res.get('code')} | {title}", flush=True)
        return ok
    except Exception as exc:
        print(f"[推送异常] {exc}", flush=True)
        return False


def fetch_us_overnight() -> dict[str, float]:
    us_map = {"NVDA": "usNVDA", "COHR": "usCOHR", "SOXX": "usSOXX", "QQQ": "usQQQ"}
    req = urllib.request.Request(f"https://qt.gtimg.cn/q={','.join(us_map.values())}", headers={"User-Agent": UA})
    res = {}
    try:
        with urllib.request.urlopen(req, timeout=8, context=SSL_CTX) as r:
            raw = r.read().decode("gbk", errors="ignore")
        for line in raw.strip().splitlines():
            if "=" in line and "~" in line:
                parts = line.split('"')[1].split("~")
                if len(parts) > 32:
                    res[parts[2].split(".")[0].upper()] = float(parts[32] or 0.0)
    except Exception:
        pass
    return res


def to_tx_code(symbol: str) -> str:
    code, exch = symbol.split(".")
    return exch.lower() + code


def atomic_write_json(path: str, obj: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def ensure_local_db_updated(latest_date: str) -> bool:
    if not os.path.exists(DB_PATH):
        return False
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute("SELECT MAX(trade_date) FROM daily_bars WHERE symbol='000001.SH'").fetchone()
        db_max = str(row[0] or "") if row else ""
    finally:
        conn.close()
    if db_max >= latest_date:
        return True
    builder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "build_local_db.py")
    if os.path.exists(builder):
        print(f"[本地库落后 {db_max} < {latest_date}] 自动触发 build_local_db.py --update ...", flush=True)
        subprocess.run([sys.executable, builder, "--update"], check=False)
        conn = sqlite3.connect(DB_PATH)
        try:
            row = conn.execute("SELECT MAX(trade_date) FROM daily_bars WHERE symbol='000001.SH'").fetchone()
            return bool(row and str(row[0] or "") >= latest_date)
        finally:
            conn.close()
    return False


def load_bars_from_local_db(latest_date: str) -> dict[str, pd.DataFrame]:
    conn = sqlite3.connect(DB_PATH)
    try:
        dates = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT trade_date FROM daily_bars WHERE symbol='000001.SH' AND trade_date <= ? "
                "ORDER BY trade_date DESC LIMIT 75",
                (latest_date,),
            ).fetchall()
        ]
        if not dates:
            return {}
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
    return {sym: grp for sym, grp in df_all.groupby("symbol", sort=False)}


def load_bars_from_network(tf: tickflow.TickFlow) -> dict[str, pd.DataFrame]:
    univ = tf.universes.get("CN_Equity_A")
    raw_syms = getattr(univ, "symbols", None) or univ["symbols"]
    symbols = [s for s in raw_syms if s.endswith((".SH", ".SZ"))]
    all_map: dict[str, pd.DataFrame] = {}
    for i in range(0, len(symbols), 400):
        batch = symbols[i : i + 400]
        try:
            # 严格遵守 TickFlow MAX_SYMBOLS_PER_BATCH <= 100，设为 50 避免静默丢批
            part = tf.klines.batch(
                batch, period="1d", count=70, adjust="backward", as_dataframe=True, max_workers=8, batch_size=50
            )
            all_map.update(part)
        except Exception as exc:
            print(f"[网络批次 {i} 异常] {exc}", flush=True)
    return all_map


def main() -> None:
    force_run = "--force" in sys.argv
    t0 = time.time()
    print(f"[{datetime.now(BJ_TZ).strftime('%Y-%m-%d %H:%M:%S')}] 开始全市场盘后选股 V3.1...", flush=True)
    tf = tickflow.TickFlow.free()

    idx_df = tf.klines.get("000001.SH", period="1d", count=70, as_dataframe=True)
    idx_close = float(idx_df["close"].iloc[-1])
    idx_ma60 = float(idx_df["close"].tail(60).mean())
    latest_date = str(idx_df["trade_date"].iloc[-1])

    if not force_run and os.path.exists(LAST_DATE_PATH):
        with open(LAST_DATE_PATH, "r", encoding="utf-8") as f:
            if f.read().strip() == latest_date:
                print(f"[休市/已推送] 最新交易日仍为 {latest_date}，跳过。", flush=True)
                return

    bull_env = idx_close >= idx_ma60
    env_label = (
        f"多头偏强（上证 {idx_close:.2f} >= MA60 {idx_ma60:.2f}）"
        if bull_env
        else f"弱市防守（上证 {idx_close:.2f} < MA60 {idx_ma60:.2f}）"
    )

    if ensure_local_db_updated(latest_date):
        data_source = "本地SQLite库"
        data_map = load_bars_from_local_db(latest_date)
    else:
        data_source = "TickFlow网络直连"
        data_map = load_bars_from_network(tf)

    sentiment = fetch_market_sentiment(latest_date, cache_ttl=60)
    zt_map = sentiment.get("zt_map", {})
    hot_inds = set(sentiment.get("hot_industries", []))
    relay_friendly = sentiment.get("relay_friendly", True)

    opt_short2, opt_short1, opt_short4_raw, opt_v2b, seq_picks, uzi_picks = [], [], [], [], [], []
    hit_tags: dict[str, list[str]] = {}
    scanned_ok = 0

    for sym, df in data_map.items():
        if df is None or len(df) < 62:
            continue
        name = str(df["name"].iloc[-1]) if "name" in df.columns else ""
        if not name or "ST" in name.upper() or "退" in name or str(df["trade_date"].iloc[-1]) != latest_date:
            continue
        scanned_ok += 1

        c, h, l, v = df["close"].astype(float), df["high"].astype(float), df["low"].astype(float), df["volume"].astype(float)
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
        code6 = sym.split(".")[0]
        zt_info = zt_map.get(code6)

        rec = {
            "sym": sym,
            "tx": to_tx_code(sym),
            "name": name,
            "pct": pct,
            "vr": vr,
            "amt_yi": amt_yi,
            "close_pos": close_pos,
            "zt_info": zt_info,
            "score": close_pos * 3.0 + min(vr, 4.0) * 0.6 + min(amt_yi / 10.0, 2.5),
        }
        tags = []

        if (pct >= zt_th) and (close_now >= high_now * 0.995) and (prev5_max_pct < zt_prev) and (pos_low60 <= 40.0) and (amt >= 4e8):
            # 东财涨停盘口质量加减分（注意：est_inflow_yi 仅作展示，不参与打分）
            if zt_info:
                if zt_info["fbt_raw"] <= 103000:
                    rec["score"] += 1.0
                if zt_info["zbc"] <= 1:
                    rec["score"] += 0.6
                elif zt_info["zbc"] >= 3:
                    rec["score"] -= 1.2
                if zt_info["hybk"] in hot_inds:
                    rec["score"] += 0.8
            opt_short2.append(rec)
            tags.append("Opt首板")
        if (prev_close > ma60) and ma60_up and (pct <= dt_th) and (amt >= 2e8):
            opt_short1.append(rec)
            tags.append("Opt严格错杀")
        if (not bull_env) and (pct_3d <= -12.0) and (pos_low60 <= 25.0) and (vr >= 1.5) and (amt >= 3e8):
            opt_short4_raw.append(rec)
        if (pos_low60 <= 18.0) and (3.0 <= pct <= 8.5) and (vr >= 2.2) and (close_pos >= 0.65) and (amt >= 4e8):
            opt_v2b.append(rec)
            tags.append("Opt低位点火")
        if (close_now > high20_prev) and (ma20 >= ma60 * 0.98) and (2.0 <= pct <= 8.5) and (vr >= 1.8) and (close_pos >= 0.65) and (amt >= 6e8):
            seq_picks.append(rec)
            tags.append("Sequoia突破")
        if (3.0 <= pct <= 7.0) and (close_now > ma20) and (close_now > ma5) and (vr >= 2.0) and (pct_5d <= 22.0) and (close_pos >= 0.75) and (amt >= 8e8):
            uzi_picks.append(rec)
            tags.append("UZI量价代理")
        if tags:
            hit_tags[rec["tx"]] = tags

    # P0 完整性强校验：覆盖不足则中止，不覆盖 watchlist.json 也不写 last_pushed_date.txt
    if scanned_ok < MIN_SCANNED_COUNT:
        err_msg = (
            f"有效扫描仅 **{scanned_ok}** 只（低于安全阈值 {MIN_SCANNED_COUNT} 只），"
            f"数据源：{data_source}。已中止写入观察池，请检查网络或先运行 `python build_local_db.py --update`。"
        )
        print(f"[完整性校验失败] {err_msg}", flush=True)
        push_wechat(f"【选股异常】覆盖不足仅 {scanned_ok} 只 ({latest_date})", err_msg)
        return

    panic_active = len(opt_short4_raw) >= 25
    opt_short4 = opt_short4_raw if panic_active else []
    if panic_active:
        for r in opt_short4:
            hit_tags.setdefault(r["tx"], []).append("Opt恐慌超卖")

    for lst in (opt_short2, opt_short1, opt_short4, opt_v2b, seq_picks, uzi_picks):
        for r in lst:
            r["final_score"] = r["score"] + (len(hit_tags.get(r["tx"], [])) - 1) * 1.5
        lst.sort(key=lambda x: x["final_score"], reverse=True)

    new_wl, seen = [], set()

    def add_wl(lst: list[dict], default_tag: str, limit: int, force_watch_only: bool = False) -> None:
        cnt = 0
        for r in lst:
            if r["tx"] in seen or len(new_wl) >= 7:
                continue
            seen.add(r["tx"])
            item = {
                "tx_code": r["tx"],
                "name": r["name"],
                "tag": "+".join(hit_tags.get(r["tx"], [default_tag])),
            }
            if force_watch_only:
                item["relay_gate"] = "WATCH_ONLY"
            new_wl.append(item)
            cnt += 1
            if cnt >= limit:
                break

    # 情绪封板率 < 60% 时，Opt首板降权并标记为 WATCH_ONLY（仅观察不追接力）
    s2_watch_only = sentiment.get("available", False) and (not relay_friendly)
    if panic_active:
        add_wl(opt_short4, "Opt恐慌超卖", 3)
        add_wl(opt_short1, "Opt严格错杀", 2)
        add_wl(opt_v2b, "Opt低位点火", 2)
    elif bull_env:
        add_wl(opt_short2, "Opt首板", 1 if s2_watch_only else 2, force_watch_only=s2_watch_only)
        add_wl(opt_v2b, "Opt低位点火", 2)
        add_wl(opt_short1, "Opt严格错杀", 1)
        add_wl(uzi_picks, "UZI量价代理", 1)
        add_wl(seq_picks, "Sequoia突破", 1)
    else:
        add_wl(opt_short1, "Opt严格错杀", 2)
        add_wl(opt_v2b, "Opt低位点火", 2)
        add_wl(opt_short2, "Opt首板", 1 if s2_watch_only else 2, force_watch_only=s2_watch_only)
        add_wl(uzi_picks, "UZI量价代理", 1)

    atomic_write_json(
        WATCHLIST_PATH,
        {
            "generated_date": latest_date,
            "data_source": data_source,
            "bull_env": bull_env,
            "panic_active": panic_active,
            "relay_friendly": relay_friendly,
            "seal_rate": sentiment.get("seal_rate", 0.0),
            "scanned_count": scanned_ok,
            "items": new_wl,
        },
    )

    def fmt(lst: list[dict], top_n: int = 4, show_zt: bool = False) -> str:
        if not lst:
            return "- 暂无符合条件标的"
        out = []
        for x in lst[:top_n]:
            base = f"- **{x['name']}**（`{x['sym']}`）：{x['pct']:+.2f}%｜量比 {x['vr']:.1f}｜收盘位 {x['close_pos']*100:.0f}%｜成交 {x['amt_yi']:.1f}亿"
            z = x.get("zt_info")
            if show_zt and z:
                base += f"｜首封 {z['fbt']}｜炸 {z['zbc']}次｜封单 {z['fund_yi']:.2f}亿｜{z['hybk'] or '-'}（净流入估 {z['est_inflow_yi']:+.2f}亿，仅供参考）"
            out.append(base)
        return "\n".join(out)

    us = fetch_us_overnight()
    us_line = " / ".join(f"{k} {v:+.2f}%" for k, v in us.items()) or "暂无"
    panic_note = f"已激活（全市场达标 {len(opt_short4_raw)} 只 >= 25）" if panic_active else f"未激活（仅 {len(opt_short4_raw)} 只 < 25）"
    s2_title = "**1) 真首板（封板率<60%，明日仅观察 WATCH_ONLY）**" if s2_watch_only else "**1) 真首板（仅做次日高开 0%~6%）**"

    report = "\n".join(
        [
            f"**数据日期**：{latest_date}（{data_source}｜覆盖 {scanned_ok} 只｜耗时 {time.time()-t0:.0f}s）",
            f"**大盘环境**：{env_label}",
            f"**短线情绪**：{sentiment['summary_line']}",
            f"**恐慌超卖开关**：{panic_note}",
            f"**美股科技参考**：{us_line}",
            "\n### 一、Opt 核心策略",
            s2_title,
            fmt(opt_short2, 4, show_zt=True),
            "**2) 严格跌停错杀**",
            fmt(opt_short1, 4),
            "**3) 恐慌急跌超卖**",
            fmt(opt_short4, 4),
            "**4) 60日低位点火**",
            fmt(opt_v2b, 3),
            "\n### 二、量价观察池（仅盘中确认）",
            "**UZI 量价代理版**",
            fmt(uzi_picks, 3),
            "**Sequoia 突破版**",
            fmt(seq_picks, 3),
            f"\n### 三、明日 09:15 盯盘清单（{len(new_wl)} 只）",
            "、".join(
                f"**{x['name']}**({x['tag']}{'/仅观察' if x.get('relay_gate') == 'WATCH_ONLY' else ''})"
                for x in new_wl
            )
            or "今日空仓观望",
        ]
    )

    # P0 修复：仅在推送确认成功后才记录 last_pushed_date.txt
    if push_wechat(f"收盘全市场选股 V3.1 ({latest_date})", report):
        with open(LAST_DATE_PATH, "w", encoding="utf-8") as f:
            f.write(latest_date)
    else:
        print("[警告] 微信推送失败，未写入 last_pushed_date.txt，稍后可重试。", flush=True)

    print(f"完成！覆盖 {scanned_ok} 只，写入 {len(new_wl)} 只 -> {WATCHLIST_PATH}", flush=True)


if __name__ == "__main__":
    main()