#!/usr/bin/env python3
from __future__ import annotations

import csv
import json
import os
import ssl
import time
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone

import certifi
from config import HOLDINGS, JOURNAL_PATH, SECTORS, SERVERCHAN_KEY, WATCHLIST_PATH
from sentiment_pool import fetch_market_sentiment

BJ_TZ = timezone(timedelta(hours=8))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
SSL_CTX = ssl.create_default_context(cafile=certifi.where())
POLL_SECONDS = 60
COOLDOWN_SECONDS = 900

_last_alert: dict[str, float] = {}
_ts_history: dict[str, deque] = {}


def log_signal(sig_type: str, code: str, name: str, price: float, vwap: float, pct: float, note: str) -> None:
    new_file = not os.path.exists(JOURNAL_PATH)
    now = datetime.now(BJ_TZ)
    with open(JOURNAL_PATH, "a", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["date", "time", "signal_type", "code", "name", "price", "vwap", "pct", "note"])
        w.writerow([now.strftime("%Y-%m-%d"), now.strftime("%H:%M:%S"), sig_type, code, name, f"{price:.3f}", f"{vwap:.3f}", f"{pct:+.2f}%", note])


def load_watchlist() -> tuple[str, list[dict]]:
    try:
        with open(WATCHLIST_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return str(data.get("generated_date", "")), list(data.get("items", []))
        if isinstance(data, list):
            return "", data
    except Exception:
        pass
    return "", []


def push_wechat(title: str, content: str) -> None:
    if not SERVERCHAN_KEY or "填入你" in SERVERCHAN_KEY:
        print(f"[未配置SendKey] {title}\n{content}\n", flush=True)
        return
    data = urllib.parse.urlencode({"title": title, "desp": content}).encode("utf-8")
    req = urllib.request.Request(f"https://sctapi.ftqq.com/{SERVERCHAN_KEY}.send", data=data, headers={"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=10, context=SSL_CTX) as r:
            res = json.loads(r.read().decode("utf-8"))
        print(f"[{datetime.now(BJ_TZ).strftime('%H:%M:%S')}] 推送: code={res.get('code')} | {title}", flush=True)
    except Exception as exc:
        print(f"[推送异常] {exc}", flush=True)


def can_alert(key: str, cooldown: int = COOLDOWN_SECONDS) -> bool:
    now = time.time()
    if now - _last_alert.get(key, 0.0) >= cooldown:
        _last_alert[key] = now
        return True
    return False


def fetch_a_quotes(tx_codes: list[str]) -> dict[str, dict]:
    uniq = list(dict.fromkeys(tx_codes))
    if not uniq:
        return {}
    req = urllib.request.Request(f"https://qt.gtimg.cn/q={','.join(uniq)}", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=8, context=SSL_CTX) as r:
        raw = r.read().decode("gbk", errors="ignore")
    out = {}
    for line in raw.strip().splitlines():
        if "=" not in line or "~" not in line:
            continue
        code = line.split("=")[0].replace("v_", "").strip()
        parts = line.split('"')[1].split("~")
        if len(parts) < 38:
            continue
        prev_close = float(parts[4] or 0)
        if prev_close <= 0:
            continue
        price = float(parts[3] or 0) or float(parts[9] or 0)
        if price <= 0:
            continue
        open_p, vol_hand, amt_wan = float(parts[5] or 0), float(parts[6] or 0), float(parts[37] or 0)
        high_p, low_p = float(parts[33] or price), float(parts[34] or price)
        vwap = (amt_wan * 10000.0) / (vol_hand * 100.0) if vol_hand > 0 else 0.0
        vwap_valid = (vwap > 0) and (low_p * 0.95 <= vwap <= high_p * 1.05)
        out[code] = {
            "price": price, "prev_close": prev_close, "open": open_p, "high": high_p, "low": low_p,
            "vwap": vwap if vwap_valid else price, "vwap_valid": vwap_valid, "amt_yi": amt_wan / 10000.0,
            "pct": (price / prev_close - 1.0) * 100.0,
            "gap_pct": (open_p / prev_close - 1.0) * 100.0 if open_p > 0 else (price / prev_close - 1.0) * 100.0,
            "vwap_dev": (price / vwap - 1.0) * 100.0 if vwap_valid else 0.0,
        }
    return out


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


def update_5m_momentum(code: str, pct: float, now_ts: float) -> float:
    dq = _ts_history.setdefault(code, deque(maxlen=15))
    dq.append((now_ts, pct))
    while dq and (now_ts - dq[0][0]) > 360:
        dq.popleft()
    return (pct - dq[0][1]) if (len(dq) >= 2 and (now_ts - dq[0][0]) >= 240) else 0.0


def evaluate_watch_gate(w: dict, q: dict | None) -> str:
    """P0 修复：统一开盘准入判定（含盘中晚启动补评，默认禁止放行）。"""
    if w.get("relay_gate") == "WATCH_ONLY":
        return "WATCH_ONLY"
    if not q or q["open"] <= 0:
        return "PENDING"
    gap, tag = q["gap_pct"], w.get("tag", "")
    if "首板" in tag:
        return "ALLOW_BUY" if (0.0 <= gap < 6.0) else "WATCH_ONLY"
    return "ALLOW_BUY" if (-2.0 <= gap < 5.5) else "WATCH_ONLY"


def describe_auction(snap: dict, final_gap: float) -> str:
    p915, p919, p920 = snap.get("p915"), snap.get("p919"), snap.get("p920")
    if p915 is None or p920 is None:
        return "竞价数据不足"
    drop920 = (p920 - p919) if p919 is not None else (p920 - p915)
    rush = final_gap - p920
    traj = f"9:15({p915:+.1f}%)->9:20({p920:+.1f}%)->9:25({final_gap:+.1f}%)"
    if drop920 <= -1.8 and rush < 0.8:
        tag = "09:20后竞价回落"
    elif rush >= 1.2:
        tag = "09:20后竞价走高"
    elif final_gap - p915 >= 1.5:
        tag = "竞价持续上行"
    elif final_gap - p915 <= -1.5:
        tag = "竞价持续走弱"
    else:
        tag = "竞价平稳"
    return f"{traj}【{tag}】"


def main() -> None:
    gen_dt, wl = load_watchlist()
    print(f"[{datetime.now(BJ_TZ).strftime('%Y-%m-%d %H:%M:%S')}] 分钟级盯盘 V3.1 已启动（清单日期 {gen_dt or '待更新'}，{len(wl)} 只）", flush=True)
    push_wechat("PyCharm 分钟级盯盘 V3.1 已启动", f"- **固定持仓**：{', '.join(h['name'] for h in HOLDINGS)}\n- **推荐股（{gen_dt or '待更新'}）**：{', '.join(x['name'] for x in wl) or '空仓观望'}")

    cur_date, lunch_cleared_date, opening_sent_date = "", "", ""
    auction_snap, holding_state, watch_state = {}, {}, {}

    while True:
        now = datetime.now(BJ_TZ)
        today_str, hm = now.strftime("%Y-%m-%d"), now.hour * 100 + now.minute

        if cur_date != today_str:
            cur_date, auction_snap = today_str, {}
            holding_state = {h["tx_code"]: "NORMAL" for h in HOLDINGS}
            watch_state = {}
            _ts_history.clear()

        if 1132 <= hm <= 1259:
            if lunch_cleared_date != today_str:
                _ts_history.clear()
                lunch_cleared_date = today_str
            time.sleep(30); continue

        if now.weekday() >= 5 or not ((915 <= hm <= 1131) or (1300 <= hm <= 1501)):
            time.sleep(30); continue

        _, watchlist = load_watchlist()
        name_map = {h["tx_code"]: h["name"] for h in HOLDINGS}
        for w in watchlist:
            name_map[w["tx_code"]] = w["name"]
        all_codes = [h["tx_code"] for h in HOLDINGS] + [w["tx_code"] for w in watchlist] + [s[0] for s in SECTORS]

        try:
            quotes = fetch_a_quotes(all_codes)
        except Exception as exc:
            print(f"[{now.strftime('%H:%M:%S')}] 行情失败: {exc}", flush=True)
            time.sleep(15 if hm < 930 else POLL_SECONDS); continue

        if 915 <= hm <= 924:
            alerts = []
            for code, nm in name_map.items():
                q = quotes.get(code)
                if not q:
                    continue
                s, pct = auction_snap.setdefault(code, {}), q["pct"]
                if hm <= 916 and "p915" not in s: s["p915"] = pct
                if hm == 919: s["p919"] = pct
                if hm >= 920 and "p920" not in s:
                    s["p920"] = pct
                    base = s.get("p919", s.get("p915", pct))
                    if pct - base <= -2.0 and can_alert(f"auc_dump_{today_str}_{code}", 3600):
                        alerts.append(f"- **{nm}**：09:20 竞价回落（{base:+.2f}% -> {pct:+.2f}%）")
                if 921 <= hm <= 924 and "p920" in s and pct - s["p920"] >= 2.0 and can_alert(f"auc_rush_{today_str}_{code}", 3600):
                    alerts.append(f"- **{nm}**：09:20 后竞价走高（{s['p920']:+.2f}% -> {pct:+.2f}%）")
            if alerts:
                push_wechat(f"【竞价异动】({now.strftime('%H:%M:%S')})", "\n".join(alerts))
            time.sleep(15); continue

        ready_holds = sum(1 for h in HOLDINGS if quotes.get(h["tx_code"], {}).get("open", 0) > 0)
        if 925 <= hm <= 935 and opening_sent_date != today_str and ready_holds >= max(1, len(HOLDINGS) - 1):
            us_cache = fetch_us_overnight()
            lines = [f"**隔夜美股**：" + (" / ".join(f"{k} {v:+.2f}%" for k, v in us_cache.items()) or "暂无"), "\n### 一、固定持仓 09:30 开盘策略"]
            for h in HOLDINGS:
                q = quotes.get(h["tx_code"])
                if not q or q["open"] <= 0: continue
                us_vals = [us_cache[u] for u in h["us_pair"] if u in us_cache]
                us_avg = sum(us_vals) / len(us_vals) if us_vals else 0.0
                gap, traj = q["gap_pct"], describe_auction(auction_snap.get(h["tx_code"], {}), q["gap_pct"])
                if gap >= h["rev_t_gap"]: adv = "**高开较多 -> 开盘冲高反T（先高抛后低接）**"
                elif us_avg >= 2.0 and 1.0 <= gap < h["rev_t_gap"]: adv = "**美股催化温和跳空 -> 持股观察**"
                elif gap <= -1.5: adv = "**大幅低开 -> 历史有反弹倾向，看承接做正T（须服从风控）**"
                else: adv = "平开/小波动 -> 沿分时均价观察"
                lines.append(f"- **{h['name']}**：开盘 {q['open']:.3f}（{gap:+.2f}%）｜{traj}\n  操作：{adv}")

            lines.append("\n### 二、推荐股 09:30 准入判定")
            for w in watchlist:
                code, tag, q = w["tx_code"], w.get("tag", ""), quotes.get(w["tx_code"])
                state = evaluate_watch_gate(w, q)
                watch_state[code] = "WATCH_ONLY" if state == "PENDING" else state
                if not q or q["open"] <= 0:
                    lines.append(f"- **{w['name']}**（{tag}）：未开盘｜判定：**WATCH_ONLY**")
                    continue
                gap, traj = q["gap_pct"], describe_auction(auction_snap.get(code, {}), q["gap_pct"])
                lines.append(f"- **{w['name']}**（{tag}）：开盘 {q['open']:.2f}（{gap:+.2f}%）｜{traj}\n  判定：**{watch_state[code]}**")

            sec_rank = sorted([(quotes[sc]["gap_pct"], nm) for sc, nm in SECTORS if sc in quotes and quotes[sc]["open"] > 0], reverse=True)
            if sec_rank:
                lines.append("\n### 三、竞价领跑板块\n- " + "、".join(f"{n}({g:+.2f}%)" for g, n in sec_rank[:3]))
            push_wechat(f"09:25竞价落定｜09:30开盘策略 ({today_str})", "\n".join(lines))
            opening_sent_date = today_str

        if hm < 930:
            time.sleep(10); continue

        # 每 3 分钟自动缓存刷新一次东财全市场短线情绪体温
        sentiment = fetch_market_sentiment(today_str, cache_ttl=180)
        sent_note = f"\n\n> 短线情绪：{sentiment['summary_line']}" if sentiment.get("available") else ""

        now_ts = time.time()
        delta5_map = {code: update_5m_momentum(code, q["pct"], now_ts) for code, q in quotes.items()}

        sec_status, hot_moves = [], []
        for sc, nm in SECTORS:
            sq = quotes.get(sc)
            if not sq: continue
            d5 = delta5_map.get(sc, 0.0)
            sec_status.append((sq["pct"], d5, nm))
            if d5 >= 0.85 and sq["vwap_valid"] and sq["vwap_dev"] >= 0.45 and sq["pct"] >= 0.8:
                hot_moves.append((d5, nm, sq["pct"]))
        if hot_moves and can_alert("sector_pulse", 1200):
            sec_status.sort(reverse=True); hot_moves.sort(reverse=True)
            push_wechat(f"【板块脉冲】{hot_moves[0][1]} {hot_moves[0][2]:+.2f}%", f"5分钟急拉：{'；'.join(f'**{n}**({d:+.2f}%)' for d, n, _ in hot_moves[:3])}\n\n领涨：{'、'.join(f'{n}({p:+.2f}%)' for p, _, n in sec_status[:3])}{sent_note}")

        for h in HOLDINGS:
            code, name, q = h["tx_code"], h["name"], quotes.get(h["tx_code"])
            if not q: continue
            if q["pct"] <= h["stop_pct"]:
                holding_state[code] = "RISK_BLOCK"
                if can_alert(f"hold_{code}_stop"):
                    log_signal("RISK_STOP", code, name, q["price"], q["vwap"], q["pct"], f"跌破{h['stop_pct']}%")
                    push_wechat(f"【持仓风控】{name} {q['pct']:+.2f}%", f"现价 **{q['price']:.3f}**，已锁定当日 **RISK_BLOCK**（暂停普通做T低吸提醒）。{sent_note}")
                continue
            if holding_state.get(code) == "RISK_BLOCK" or not q["vwap_valid"]: continue
            if q["vwap_dev"] >= h["rev_t_vwap"] and q["pct"] >= 2.0 and can_alert(f"hold_{code}_rev_t"):
                weak_hint = "（当前市场封板率偏低，冲高更宜果断高抛）" if (sentiment.get("available") and not sentiment.get("relay_friendly")) else ""
                log_signal("REV_T_SELL", code, name, q["price"], q["vwap"], q["pct"], f"VWAP偏离{q['vwap_dev']:+.2f}%")
                push_wechat(f"【反T高抛】{name} {q['pct']:+.2f}%", f"现价 **{q['price']:.3f}**，高于均价 {q['vwap']:.3f} 达 **{q['vwap_dev']:+.2f}%**（先卖后买）。{weak_hint}{sent_note}")
            elif q["vwap_dev"] <= h["pos_t_vwap"] and q["pct"] <= -1.5 and can_alert(f"hold_{code}_pos_t"):
                log_signal("POS_T_BUY", code, name, q["price"], q["vwap"], q["pct"], f"VWAP偏离{q['vwap_dev']:+.2f}%")
                push_wechat(f"【正T低吸】{name} {q['pct']:+.2f}%", f"现价 **{q['price']:.3f}**，低于均价 {q['vwap']:.3f} 达 **{q['vwap_dev']:+.2f}%**（先买后卖）。{sent_note}")

        if hm <= 1445:
            for w in watchlist:
                code, name, tag = w["tx_code"], w["name"], w.get("tag", "")
                q = quotes.get(code)
                # P0 修复：默认禁止放行；若盘中晚启动错过 09:25，自动用当日真实开盘价补评准入
                if code not in watch_state:
                    state = evaluate_watch_gate(w, q)
                    if state != "PENDING":
                        watch_state[code] = state
                        print(f"[{now.strftime('%H:%M:%S')}] 补评准入 {name}({tag}): open_gap={q['gap_pct']:+.2f}% -> {state}", flush=True)
                if watch_state.get(code, "PENDING") != "ALLOW_BUY":
                    continue
                if not q or not q["vwap_valid"]: continue
                d5 = delta5_map.get(code, 0.0)
                if (-1.5 <= q["pct"] <= 3.8) and (-0.5 <= q["vwap_dev"] <= 0.6) and (q["price"] > q["low"] * 1.005) and (hm >= 940):
                    if can_alert(f"buy_{code}_pullback", 1800):
                        log_signal("OPEN_PULLBACK", code, name, q["price"], q["vwap"], q["pct"], tag)
                        push_wechat(f"【可开仓·低吸】{name} {q['pct']:+.2f}%", f"{tag}｜现价 **{q['price']:.2f}**，回踩均价 {q['vwap']:.2f} 企稳，低点 {q['low']:.2f} 防守。{sent_note}")
                elif (2.0 <= q["pct"] <= 5.8) and (0.8 <= q["vwap_dev"] <= 2.8) and (d5 >= 1.2):
                    if can_alert(f"buy_{code}_breakout", 1800):
                        log_signal("OPEN_BREAKOUT", code, name, q["price"], q["vwap"], q["pct"], f"{tag}|5m{d5:+.2f}%")
                        push_wechat(f"【可开仓·点火】{name} {q['pct']:+.2f}%", f"{tag}｜5分钟急拉 **{d5:+.2f}%**，站稳均价 {q['vwap']:.2f}，防守看均价。{sent_note}")

        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()