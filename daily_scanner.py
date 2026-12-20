#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import ssl
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import certifi

os.environ["SSL_CERT_FILE"] = certifi.where()
os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()

import tickflow
from config import LAST_DATE_PATH, SERVERCHAN_KEY, WATCHLIST_PATH

BJ_TZ = timezone(timedelta(hours=8))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
SSL_CTX = ssl.create_default_context(cafile=certifi.where())


def push_wechat(title: str, content: str) -> None:
    if not SERVERCHAN_KEY or "填入你" in SERVERCHAN_KEY:
        print(f"[未配置SendKey] {title}\n{content}\n", flush=True)
        return
    data = urllib.parse.urlencode({"title": title, "desp": content}).encode("utf-8")
    req = urllib.request.Request(f"https://sctapi.ftqq.com/{SERVERCHAN_KEY}.send", data=data, headers={"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=15, context=SSL_CTX) as r:
            res = json.loads(r.read().decode("utf-8"))
        print(f"[{datetime.now(BJ_TZ).strftime('%H:%M:%S')}] 微信推送: code={res.get('code')} | {title}", flush=True)
    except Exception as exc:
        print(f"[推送异常] {exc}", flush=True)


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


def main() -> None:
    force_run = "--force" in sys.argv
    t0 = time.time()
    print(f"[{datetime.now(BJ_TZ).strftime('%Y-%m-%d %H:%M:%S')}] 开始全市场盘后选股 V3...", flush=True)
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
    env_label = f"多头偏强（上证 {idx_close:.2f} >= MA60 {idx_ma60:.2f}）" if bull_env else f"弱市防守（上证 {idx_close:.2f} < MA60 {idx_ma60:.2f}）"
    univ = tf.universes.get("CN_Equity_A")
    raw_syms = getattr(univ, "symbols", None) or univ["symbols"]
    symbols = [s for s in raw_syms if s.endswith((".SH", ".SZ"))]

    opt_short2, opt_short1, opt_short4_raw, opt_v2b, seq_picks, uzi_picks = [], [], [], [], [], []
    hit_tags: dict[str, list[str]] = {}
    scanned_ok = 0

    for i in range(0, len(symbols), 600):
        batch = symbols[i : i + 600]
        try:
            data_map = tf.klines.batch(batch, period="1d", count=70, adjust="backward", as_dataframe=True, max_workers=8, batch_size=120)
        except Exception as exc:
            print(f"[批次 {i} 异常] {exc}", flush=True)
            continue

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
            rec = {"sym": sym, "tx": to_tx_code(sym), "name": name, "pct": pct, "vr": vr, "amt_yi": amt_yi, "close_pos": close_pos, "score": close_pos * 3.0 + min(vr, 4.0) * 0.6 + min(amt_yi / 10.0, 2.5)}
            tags = []

            if (pct >= zt_th) and (close_now >= high_now * 0.995) and (prev5_max_pct < zt_prev) and (pos_low60 <= 40.0) and (amt >= 4e8):
                opt_short2.append(rec); tags.append("Opt首板")
            if (prev_close > ma60) and ma60_up and (pct <= dt_th) and (amt >= 2e8):
                opt_short1.append(rec); tags.append("Opt严格错杀")
            if (not bull_env) and (pct_3d <= -12.0) and (pos_low60 <= 25.0) and (vr >= 1.5) and (amt >= 3e8):
                opt_short4_raw.append(rec)
            if (pos_low60 <= 18.0) and (3.0 <= pct <= 8.5) and (vr >= 2.2) and (close_pos >= 0.65) and (amt >= 4e8):
                opt_v2b.append(rec); tags.append("Opt低位点火")
            if (close_now > high20_prev) and (ma20 >= ma60 * 0.98) and (2.0 <= pct <= 8.5) and (vr >= 1.8) and (close_pos >= 0.65) and (amt >= 6e8):
                seq_picks.append(rec); tags.append("Sequoia突破")
            if (3.0 <= pct <= 7.0) and (close_now > ma20) and (close_now > ma5) and (vr >= 2.0) and (pct_5d <= 22.0) and (close_pos >= 0.75) and (amt >= 8e8):
                uzi_picks.append(rec); tags.append("UZI量价代理")
            if tags:
                hit_tags[rec["tx"]] = tags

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
    def add_wl(lst: list[dict], default_tag: str, limit: int) -> None:
        cnt = 0
        for r in lst:
            if r["tx"] in seen or len(new_wl) >= 7:
                continue
            seen.add(r["tx"])
            new_wl.append({"tx_code": r["tx"], "name": r["name"], "tag": "+".join(hit_tags.get(r["tx"], [default_tag]))})
            cnt += 1
            if cnt >= limit:
                break

    if panic_active:
        add_wl(opt_short4, "Opt恐慌超卖", 3); add_wl(opt_short1, "Opt严格错杀", 2); add_wl(opt_v2b, "Opt低位点火", 2)
    elif bull_env:
        add_wl(opt_short2, "Opt首板", 2); add_wl(opt_v2b, "Opt低位点火", 2); add_wl(opt_short1, "Opt严格错杀", 1); add_wl(uzi_picks, "UZI量价代理", 1); add_wl(seq_picks, "Sequoia突破", 1)
    else:
        add_wl(opt_short1, "Opt严格错杀", 2); add_wl(opt_v2b, "Opt低位点火", 2); add_wl(opt_short2, "Opt首板", 2); add_wl(uzi_picks, "UZI量价代理", 1)

    atomic_write_json(WATCHLIST_PATH, {"generated_date": latest_date, "bull_env": bull_env, "panic_active": panic_active, "scanned_count": scanned_ok, "items": new_wl})
    with open(LAST_DATE_PATH, "w", encoding="utf-8") as f:
        f.write(latest_date)

    def fmt(lst: list[dict], top_n: int = 4) -> str:
        return "\n".join(f"- **{x['name']}**（`{x['sym']}`）：{x['pct']:+.2f}%｜量比 {x['vr']:.1f}｜收盘位 {x['close_pos']*100:.0f}%｜成交 {x['amt_yi']:.1f}亿" for x in lst[:top_n]) if lst else "- 暂无符合条件标的"

    us = fetch_us_overnight()
    us_line = " / ".join(f"{k} {v:+.2f}%" for k, v in us.items()) or "暂无"
    panic_note = f"已激活（全市场达标 {len(opt_short4_raw)} 只 >= 25）" if panic_active else f"未激活（仅 {len(opt_short4_raw)} 只 < 25）"
    report = "\n".join([
        f"**数据日期**：{latest_date}（覆盖 {scanned_ok} 只｜耗时 {time.time()-t0:.0f}s）",
        f"**大盘环境**：{env_label}",
        f"**恐慌超卖开关**：{panic_note}",
        f"**美股科技参考**：{us_line}",
        "\n### 一、Opt 核心策略",
        "**1) 真首板（仅做次日高开 0%~6%）**", fmt(opt_short2, 4),
        "**2) 严格跌停错杀**", fmt(opt_short1, 4),
        "**3) 恐慌急跌超卖**", fmt(opt_short4, 4),
        "**4) 60日低位点火**", fmt(opt_v2b, 3),
        "\n### 二、量价观察池（仅盘中确认）",
        "**UZI 量价代理版**", fmt(uzi_picks, 3),
        "**Sequoia 突破版**", fmt(seq_picks, 3),
        f"\n### 三、明日 09:15 盯盘清单（{len(new_wl)} 只）",
        "、".join(f"**{x['name']}**({x['tag']})" for x in new_wl) or "今日空仓观望",
    ])
    push_wechat(f"收盘全市场选股 V3 ({latest_date})", report)
    print(f"完成！写入 {len(new_wl)} 只 -> {WATCHLIST_PATH}", flush=True)


if __name__ == "__main__":
    main()