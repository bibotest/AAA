#!/usr/bin/env python3
"""
个人交易盘后选股与风控引擎 V3.4（四模块全链路实战版：每日 0~2 只 + 仓位建议 + 推送重试加固）

核心模块：
  1) 核心持仓与宽基 MA55 多周期风控面板：自动同步 ETF 日线 + 60m/15m 分钟线并落盘 model_forward_log.csv，
     结合当前持仓占比给出明确的防守/减仓/持有动作建议。
  2) 产业主线波段趋势（主策略，0~2 只）：收盘 > 日线 MA55 且走平/向上，合并唐奇安 20 日突破 + 60 日低位点火 + UZI 量价确认。
  3) 短线擒龙（辅助策略，0~1 只）：仅情绪 FRIENDLY 且封板率 >= 65% 开启，优先真二板确认（2B），次选干净早首板（1B）。
  4) 系统性恐慌雷达（独立低频预警）：暂停日常孤立 20cm 跌停错杀入池；仅群体性恐慌触发全局警报。
"""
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

import config as cfg
import tickflow
from config import DB_PATH, LAST_DATE_PATH, SERVERCHAN_KEY, WATCHLIST_PATH
from aaa_core.market_radars import fetch_us_overnight
from aaa_core.paths import ROOT
from aaa_core.push_layout import dual_track_lines, market_lines, mobile_markdown
from sync_daily_minutes import fetch_market_overview
from aaa_core.sentiment_pool import fetch_market_sentiment
try:
    from aaa_core.chi_pool import format_chi_badge, get_chi_map, get_chi_stocks
except Exception:
    get_chi_stocks = lambda: []
    get_chi_map = lambda: {}
    format_chi_badge = lambda code, chi_map=None: ''
from aaa_core.symbols import to_tx_code
from trend_model_lab import run_forward_log

BJ_TZ = timezone(timedelta(hours=8))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
SSL_CTX = ssl.create_default_context(cafile=certifi.where())
MIN_SCANNED_COUNT = 4500
MAX_DAILY_PICKS = 2

# 默认登记仓位占比（百分比），可在本地 config.py 中定义 POSITION_WEIGHTS 随时覆盖
DEFAULT_POS_WEIGHTS = {
    "sz300502": 30.0,  # 新易盛
    "sh588170": 30.0,  # 科创半导ETF
    "sz159952": 10.0,  # 创业板ETF
    "sh688521": 7.0,   # 芯原股份
}


def get_pos_weights() -> dict[str, float]:
    try:
        if DB_PATH and str(DB_PATH) != ":memory:":
            hist_p = os.path.join(os.path.dirname(os.path.abspath(str(DB_PATH))), "position_history.json")
            if os.path.exists(hist_p):
                from aaa_core.position_history import _load_history_with_status, get_latest_snapshot, load_effective_holdings
                _h, _bad = _load_history_with_status(hist_p)
                _, _snap = (None, None) if _bad else get_latest_snapshot(history=_h)
                if _snap is not None and isinstance(_snap.get("positions"), dict):
                    _, _, _eff_wt, _ = load_effective_holdings(
                        getattr(cfg, "HOLDINGS", None),
                        getattr(cfg, "POSITION_SHARES", None),
                        getattr(cfg, "POSITION_WEIGHTS", None),
                        path=hist_p,
                        warn=False,
                    )
                    return {str(k): float(v) for k, v in _eff_wt.items()}
    except Exception:
        pass
    custom = getattr(cfg, "POSITION_WEIGHTS", None)
    if isinstance(custom, dict) and custom:
        return {str(k): float(v) for k, v in custom.items()}
    return dict(DEFAULT_POS_WEIGHTS)


def push_wechat(title: str, content: str, retries: int = 2) -> bool:
    content = mobile_markdown(content)
    if not SERVERCHAN_KEY or "填入你" in SERVERCHAN_KEY:
        print(f"[未配置SendKey] {title}\n{content}\n", flush=True)
        return True
    data = urllib.parse.urlencode({"title": title, "desp": content}).encode("utf-8")
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            f"https://sctapi.ftqq.com/{SERVERCHAN_KEY}.send",
            data=data,
            headers={"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15, context=SSL_CTX) as r:
                res = json.loads(r.read().decode("utf-8"))
            ok = res.get("code") == 0
            print(f"[{datetime.now(BJ_TZ).strftime('%H:%M:%S')}] 微信推送(尝试{attempt+1}): code={res.get('code')} | {title}", flush=True)
            if ok:
                return True
        except Exception as exc:
            print(f"[推送异常 尝试{attempt+1}] {exc}", flush=True)
        if attempt < retries:
            time.sleep(3)
    return False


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


def sync_and_evaluate_core_trends() -> list[dict]:
    base_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(base_dir, "tools", "sync_etf_and_minutes.py"),
        os.path.join(base_dir, "sync_etf_and_minutes.py"),
    ]
    sync_script = next((p for p in candidates if os.path.exists(p)), None)
    if sync_script:
        print(f"[MA55多周期联动] 正在同步 ETF 日线与 60m/15m 分钟线 ({os.path.relpath(sync_script, base_dir)})...", flush=True)
        try:
            res = subprocess.run([sys.executable, sync_script], check=False, timeout=120)
            if res.returncode != 0:
                print(f"[分钟线同步告警] 脚本返回非零退出码: {res.returncode}", flush=True)
        except Exception as exc:
            print(f"[分钟线同步跳过] {exc}", flush=True)
    else:
        print("[分钟线同步告警] 未找到 sync_etf_and_minutes.py（已检查 tools/ 与根目录）", flush=True)
    if not os.path.exists(DB_PATH):
        return []
    conn = sqlite3.connect(DB_PATH)
    try:
        return run_forward_log(conn, quiet=True)
    except Exception as exc:
        print(f"[MA55状态计算异常] {exc}", flush=True)
        return []
    finally:
        conn.close()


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
            part = tf.klines.batch(
                batch, period="1d", count=70, adjust="backward", as_dataframe=True, max_workers=8, batch_size=50
            )
            all_map.update(part)
        except Exception as exc:
            print(f"[网络批次 {i} 异常] {exc}", flush=True)
    return all_map


def _is_dragon_2b(rec: dict, hot_inds: set[str]) -> bool:
    z = rec.get("zt_info")
    if not z or z.get("lbc", 0) != 2:
        return False
    early_clean = (z.get("fbt_raw", 150000) <= 103000) and (z.get("zbc", 9) <= 1)
    liquid = (rec.get("amt_yi", 0.0) >= 5.0) or (z.get("hybk") in hot_inds and rec.get("amt_yi", 0.0) >= 3.5)
    return early_clean and liquid


def _is_clean_early_first_board(rec: dict, hot_inds: set[str]) -> bool:
    z = rec.get("zt_info")
    if not z or z.get("lbc", 1) != 1:
        return False
    early_and_clean = (z.get("fbt_raw", 150000) <= 103000) and (z.get("zbc", 9) <= 1)
    strong_backing = (z.get("hybk") in hot_inds) or (rec.get("amt_yi", 0.0) >= 8.0)
    return early_and_clean and strong_backing


def _format_trend_item(s: dict, pos_pct: float) -> str:
    state = s["state"]
    cl = float(s.get("close", 0.0) or 0.0)
    d_ma55 = float(s.get("d_ma55_hfq", 0.0) or 0.0)
    m60_ma55 = float(s.get("m60_ma55_hfq", 0.0) or 0.0)
    d_gap = ((cl / d_ma55) - 1.0) * 100.0 if (cl > 0 and d_ma55 > 0) else 0.0
    m60_gap = ((cl / m60_ma55) - 1.0) * 100.0 if (cl > 0 and m60_ma55 > 0) else 0.0
    gap_txt = f"距60mMA55 `{m60_gap:+.1f}%`｜距日MA55 `{d_gap:+.1f}%`"
    pos_txt = f"约{pos_pct:.0f}%仓" if pos_pct > 0 else "宽基参考"

    box = s.get('structure', {})
    if box:
        volume = f"{box['volume_ratio']:.2f}×" if box['volume_ratio'] is not None else '未知'
        gap_txt += f"｜{box['phase']}｜日量/此前5日均量 {volume}"
    cut_half = max(5.0, round(pos_pct / 2.0)) if pos_pct > 0 else 0
    cut_third = max(5.0, round(pos_pct / 3.0)) if pos_pct > 0 else 0
    if not box:
        tag, hint = '结构数据不足', '等待数据补齐，不作低吸判断'
    elif box['broken']:
        tag = '结构破位'
        hint = (
            f"收盘已破前10日低点，暂停低吸；反抽无力建议防守减仓 {cut_third:.0f}%~{cut_half:.0f}% 防C杀"
            if pos_pct > 0 else '收盘已破前10日低点，不等放量，暂停低吸观察'
        )
    elif box['rebound']:
        tag = 'B反观察'
        hint = (
            f"未确认反转；09:30–10:30 水下仅模拟观察（单次≤5%），反抽遇60m/日MA55可分批兑现 {cut_third:.0f}%"
            if pos_pct > 0 else '未确认反转；次日早盘仅模拟观察，不放开常规正T'
        )
    elif state == "趋势持有/共振":
        tag = "多周期共振"
        hint = "顺势持有，盘中可做T（单次5%~8%）" if pos_pct > 0 else "趋势走强，可择机回踩关注"
    elif state == "趋势持有(短调)":
        tag = "趋势短调"
        hint = "持股观望，等15m企稳再做T" if pos_pct > 0 else "短线休整观察"
    elif state == "趋势减弱(防守)":
        tag = "趋势减弱·防守"
        cut = max(5.0, round(pos_pct / 3.0)) if pos_pct > 0 else 0
        hint = f"反抽遇60mMA55逢高减{cut:.0f}%，禁重仓抄底" if pos_pct > 0 else "防守观察"
    elif state == "趋势启动候选":
        tag = "B反转强候选"
        hint = "观察能否放量站稳日线MA55"
    else:
        tag = "中期趋势偏弱"
        hint = (
            f"反弹未确认，反抽遇60m/日MA55可减仓 {cut_third:.0f}%；深跌企稳模拟观察限≤5%，破前低防C杀"
            if pos_pct > 0 else "反弹未确认，观察区间方向；跌破前低无需等待放量"
        )

    return "\n".join([
        f"#### {s['name']}　{pos_txt}",
        f"- MA55　{state}",
        f"- 结构　{tag}",
        *["- " + x for x in gap_txt.split("｜")],
        f"- 节奏　{hint}",
    ])



def main() -> None:
    force_run = "--force" in sys.argv
    t0 = time.time()
    print(f"[{datetime.now(BJ_TZ).strftime('%Y-%m-%d %H:%M:%S')}] 开始全市场盘后选股 V3.4（MA55多周期 + 仓位管理 + 波段 + 擒龙）...", flush=True)
    tf = tickflow.TickFlow.free()

    idx_df = tf.klines.get("000001.SH", period="1d", count=70, as_dataframe=True)
    idx_close = float(idx_df["close"].iloc[-1])
    idx_ma55 = float(idx_df["close"].tail(55).mean())
    idx_ma60 = float(idx_df["close"].tail(60).mean())
    latest_date = str(idx_df["trade_date"].iloc[-1])

    if not force_run and os.path.exists(LAST_DATE_PATH):
        with open(LAST_DATE_PATH, "r", encoding="utf-8") as f:
            if f.read().strip() == latest_date:
                print(f"[休市/已推送] 最新交易日仍为 {latest_date}，跳过。", flush=True)
                return

    bull_env = idx_close >= idx_ma55
    env_label = (
        f"多头偏强（上证 {idx_close:.2f} >= MA55 {idx_ma55:.2f} / MA60 {idx_ma60:.2f}）"
        if bull_env
        else f"弱市防守（上证 {idx_close:.2f} < MA55 {idx_ma55:.2f} / MA60 {idx_ma60:.2f}）"
    )

    if ensure_local_db_updated(latest_date):
        data_source = "本地SQLite库"
        data_map = load_bars_from_local_db(latest_date)
    else:
        data_source = "TickFlow网络直连"
        data_map = load_bars_from_network(tf)

    pos_weights = get_pos_weights()
    total_pos_pct = sum(pos_weights.values())
    cash_pct = max(0.0, 100.0 - total_pos_pct)

    core_trends = sync_and_evaluate_core_trends()
    holding_trend_map = {s["tx_code"]: s for s in core_trends}
    growth_etf_bull = any(
        s["d_above_ma55"] for s in core_trends if s["symbol"] in ("159952.SZ", "588000.SH", "588170.SH")
    )

    sentiment = fetch_market_sentiment(latest_date, cache_ttl=60, persist=True, db_path=DB_PATH, fallback_db=True)
    zt_map = sentiment.get("zt_map", {})
    hot_inds = set(sentiment.get("hot_industries", []))
    relay_status = str(sentiment.get("relay_status", "UNKNOWN"))
    seal_rate = float(sentiment.get("seal_rate", 0.0))

    opt_short2, opt_dragon2b, opt_short1_20cm, opt_short4_raw = [], [], [], []
    swing_candidates, uzi_picks = [], []
    apron_picks, uzi_low_picks, dragon_pullback_picks, b_rebound_picks = [], [], [], []
    chi_map = get_chi_map()
    chi_recs: dict[str, dict] = {}
    all_recs: dict[str, dict] = {}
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

        ma5 = float(c.tail(5).mean())
        ma20 = float(c.tail(20).mean())
        ma55 = float(c.tail(55).mean())
        ma55_prev5 = float(c.iloc[-60:-5].mean()) if len(c) >= 60 else ma55
        ma55_up = ma55 >= ma55_prev5 * 0.997
        ma60 = float(c.tail(60).mean())
        ma60_prev5 = float(c.iloc[-65:-5].mean()) if len(c) >= 65 else ma60
        ma60_up = ma60 >= ma60_prev5 * 0.995
        low60 = float(l.tail(60).min())
        high20_prev = float(h.iloc[-21:-1].max())
        vol_ma5 = float(v.iloc[-6:-1].mean())
        vr = (float(v.iloc[-1]) / vol_ma5) if vol_ma5 > 0 else 1.0
        pos_low60 = (close_now / low60 - 1.0) * 100.0 if low60 > 0 else 999.0

        if sym.startswith(("8", "4", "92")):
            continue
        is_20cm = sym.startswith(("30", "68"))
        zt_th, dt_th, zt_prev = (19.3, -19.5, 18.5) if is_20cm else (9.5, -9.5, 9.3)
        amt_yi = amt / 1e8
        code6 = sym.split(".")[0]
        zt_info = zt_map.get(code6)
        ma55_dist = (close_now / ma55 - 1.0) * 100.0 if ma55 > 0 else 0.0
        ma10 = float(c.tail(10).mean())
        dist_ma10 = (close_now / ma10 - 1.0) * 100.0 if ma10 > 0 else 0.0
        dist_ma20 = (close_now / ma20 - 1.0) * 100.0 if ma20 > 0 else 0.0

        rec = {
            "sym": sym,
            "tx": to_tx_code(sym),
            "name": name,
            "is_20cm": is_20cm,
            "pct": pct,
            "vr": vr,
            "amt_yi": amt_yi,
            "close_pos": close_pos,
            "ma55_dist": ma55_dist,
            "zt_info": zt_info,
            "score": close_pos * 3.0 + min(vr, 4.0) * 0.6 + min(amt_yi / 10.0, 2.5),
        }
        if rec["tx"] in chi_map:
            chi_recs[rec["tx"]] = rec
        tags = []

        if is_20cm and (prev_close > ma60) and ma60_up and (pct <= dt_th) and (amt >= 2e8):
            opt_short1_20cm.append(rec)
        if (not bull_env) and (pct_3d <= -12.0) and (pos_low60 <= 25.0) and (vr >= 1.5) and (amt >= 3e8):
            opt_short4_raw.append(rec)

        is_donchian_break = (close_now > high20_prev) and (close_now > ma55) and ma55_up and (2.0 <= pct <= 9.0) and (vr >= 1.6) and (close_pos >= 0.65) and (amt >= 6e8) and (pct_5d <= 25.0)
        is_low_ignite = (close_now > ma55) and ma55_up and (pos_low60 <= 22.0) and (3.0 <= pct <= 9.0) and (vr >= 2.0) and (close_pos >= 0.65) and (amt >= 5e8)
        is_uzi_confirm = (3.0 <= pct <= 7.5) and (close_now > ma20) and (close_now > ma5) and (vr >= 2.0) and (pct_5d <= 22.0) and (close_pos >= 0.75) and (amt >= 8e8)

        if is_donchian_break:
            tags.append("MA55+唐奇安突破")
        if is_low_ignite:
            tags.append("MA55+低位点火")
        if is_uzi_confirm:
            uzi_picks.append(rec)
            tags.append("UZI量价确认")

        if (is_donchian_break or is_low_ignite) and (ma55_dist <= 12.0):
            if is_uzi_confirm:
                rec["score"] += 1.5
            if zt_info and zt_info.get("hybk") in hot_inds:
                rec["score"] += 1.0
            swing_candidates.append(rec)
        if (0.0 <= ma55_dist <= 8.0) and ma55_up and (2.5 <= pct <= 7.5) and (vr >= 2.0) and (close_pos >= 0.65) and (amt >= 5e8):
            uzi_low_picks.append(rec)
            tags.append("UZI低位倍量")
        daily_pcts = c.pct_change() * 100.0
        lu_2_4 = (daily_pcts.iloc[-5:-1] >= zt_th).any() if len(daily_pcts) >= 6 else False
        if lu_2_4 and (-3.5 <= pct <= 3.5) and (vr <= 0.85) and (ma55_dist <= 12.0) and (close_now > ma10) and (amt >= 4e8):
            apron_picks.append(rec)
            tags.append("Sequoia停机坪")
        lu_5_18 = (daily_pcts.iloc[-19:-4] >= zt_th).any() if len(daily_pcts) >= 20 else False
        near_ma10_20 = (-2.0 <= dist_ma10 <= 3.0) or (-2.0 <= dist_ma20 <= 3.0)
        if lu_5_18 and near_ma10_20 and (-4.0 <= pct <= 3.0) and (vr <= 0.85) and (ma55_dist <= 12.0) and (amt >= 4e8):
            dragon_pullback_picks.append(rec)
            tags.append("龙回头缩量踩线")
        if ((pct_3d <= -8.0) or (pct_5d <= -12.0)) and (close_pos >= 0.50 or pct >= -1.5) and (amt >= 5e8) and (ma55_dist <= 5.0):
            b_rebound_picks.append(rec)
            tags.append("核心急跌B反")

        if (pct >= zt_th) and (close_now >= high_now * 0.995) and (amt >= 4e8):
            if zt_info:
                if zt_info["fbt_raw"] <= 103000:
                    rec["score"] += 1.0
                if zt_info["zbc"] <= 1:
                    rec["score"] += 0.6
                elif zt_info["zbc"] >= 3:
                    rec["score"] -= 1.2
                if zt_info["hybk"] in hot_inds:
                    rec["score"] += 0.8
            if _is_dragon_2b(rec, hot_inds):
                opt_dragon2b.append(rec)
                tags.append("擒龙二板确认")
            elif (prev5_max_pct < zt_prev) and (pos_low60 <= 40.0):
                opt_short2.append(rec)
                tags.append("干净早首板")

        if tags:
            hit_tags[rec["tx"]] = tags
            all_recs[rec["tx"]] = rec

    if scanned_ok < MIN_SCANNED_COUNT:
        err_msg = (
            f"有效扫描仅 **{scanned_ok}** 只（低于安全阈值 {MIN_SCANNED_COUNT} 只），"
            f"数据源：{data_source}。已中止写入观察池，请检查网络或先运行 `python build_local_db.py --update`。"
        )
        print(f"[完整性校验失败] {err_msg}", flush=True)
        push_wechat(f"【选股异常】覆盖不足仅 {scanned_ok} 只 ({latest_date})", err_msg)
        return

    panic_oversold_active = len(opt_short4_raw) >= 25
    panic_20cm_active = len(opt_short1_20cm) >= 3
    panic_active = panic_oversold_active or panic_20cm_active
    panic_radar_status = "TRIGGERED" if panic_active else "NORMAL"

    for lst in (swing_candidates, opt_dragon2b, opt_short2, uzi_picks, apron_picks, uzi_low_picks, dragon_pullback_picks, b_rebound_picks):
        for r in lst:
            r["final_score"] = r["score"] + max(0, len(hit_tags.get(r["tx"], [])) - 1) * 1.5
        lst.sort(key=lambda x: x["final_score"], reverse=True)

    resonance3_picks = [r for r in swing_candidates if len(hit_tags.get(r["tx"], [])) >= 2]
    resonance3_picks.sort(key=lambda x: x["final_score"], reverse=True)

    swing_env_allow = bull_env or growth_etf_bull or (seal_rate >= 65.0)
    dragon_env_allow = (relay_status == "FRIENDLY") and (seal_rate >= 65.0)
    clean_first_boards = [r for r in opt_short2 if _is_clean_early_first_board(r, hot_inds)] if dragon_env_allow else []

    new_wl, seen = [], set()

    def add_wl(lst: list[dict], tier: str, tier_label: str, limit: int, pos_suggest: str) -> int:
        cnt = 0
        for r in lst:
            if r["tx"] in seen or len(new_wl) >= MAX_DAILY_PICKS:
                continue
            seen.add(r["tx"])
            new_wl.append({
                "tx_code": r["tx"],
                "name": r["name"],
                "tag": "+".join(hit_tags.get(r["tx"], [tier_label])) + format_chi_badge(r["tx"], chi_map),
                "tier": tier,
                "tier_label": tier_label,
                "ma55_dist": round(r.get("ma55_dist", 0.0), 2),
                "suggested_pos": pos_suggest,
                "relay_gate": "NORMAL",
            })
            cnt += 1
            if cnt >= limit:
                break
        return cnt

    swing_pos_hint = f"建议首仓 {min(10, int(cash_pct))}%" if cash_pct >= 5 else "当前总仓偏高，须先减旧仓再开≤10%"
    dragon_pos_hint = f"严格轻仓 ≤{min(5, int(cash_pct))}%" if cash_pct >= 5 else "须先腾出5%现金再试探"

    swing_added, dragon_added = 0, 0
    if bull_env or growth_etf_bull:
        swing_added += add_wl(uzi_low_picks, "UZI_LOW_VOL", "V3.5·UZI低位倍量", 1, swing_pos_hint)
        if len(new_wl) < MAX_DAILY_PICKS:
            dragon_added += add_wl(apron_picks, "SEQUOIA_APRON", "V3.5·Sequoia停机坪", 1, dragon_pos_hint)
        if len(new_wl) < MAX_DAILY_PICKS:
            swing_added += add_wl(resonance3_picks or swing_candidates, "SWING_TREND", "V3.5·低位波段趋势", MAX_DAILY_PICKS - len(new_wl), swing_pos_hint)
    else:
        weak_pos = f"弱市轻仓 ≤{min(8, max(5, int(cash_pct)))}%（可优先由弱势旧仓置换）"
        swing_added += add_wl(b_rebound_picks, "CORE_B_REBOUND", "V3.5·核心急跌B反", 1, weak_pos)
        if len(new_wl) < MAX_DAILY_PICKS:
            dragon_added += add_wl(dragon_pullback_picks, "DRAGON_PULLBACK", "V3.5·龙回头缩量踩线", 1, weak_pos)
        if len(new_wl) < MAX_DAILY_PICKS and uzi_low_picks:
            swing_added += add_wl(uzi_low_picks, "UZI_LOW_VOL", "V3.5·UZI低位倍量", 1, weak_pos)

    cash_day = len(new_wl) == 0

    atomic_write_json(
        WATCHLIST_PATH,
        {
            "version": "V3.5.2",
            "mode": "MA55_SWING_DRAGON",
            "generated_date": latest_date,
            "data_source": data_source,
            "bull_env": bull_env,
            "growth_etf_bull": growth_etf_bull,
            "panic_active": panic_active,
            "panic_radar_status": panic_radar_status,
            "panic_oversold_count": len(opt_short4_raw),
            "panic_20cm_count": len(opt_short1_20cm),
            "swing_count": len(swing_candidates),
            "resonance3_count": len(resonance3_picks),
            "dragon_2b_count": len(opt_dragon2b),
            "clean_first_board_count": len(clean_first_boards),
            "relay_status": relay_status,
            "relay_friendly": relay_status == "FRIENDLY",
            "seal_rate": seal_rate,
            "scanned_count": scanned_ok,
            "cash_day": cash_day,
            "total_pos_pct": round(total_pos_pct, 1),
            "cash_pct": round(cash_pct, 1),
            "core_trend_states": core_trends,
            "holding_trend_map": holding_trend_map,
            "items": new_wl,
        },
    )

    def fmt(lst: list[dict], top_n: int = 3, show_zt: bool = False) -> str:
        if not lst:
            return "- 暂无符合条件标的"
        out = []
        for x in lst[:top_n]:
            chi_b = format_chi_badge(x.get("tx", ""), chi_map)
            base = (
                f"- **{x['name']}**{chi_b}（`{x['sym']}`）：{x['pct']:+.2f}%｜量比 {x['vr']:.1f}｜"
                f"距MA55 {x.get('ma55_dist', 0.0):+.1f}%｜成交 {x['amt_yi']:.1f}亿"
            )
            z = x.get("zt_info")
            if show_zt and z:
                base += f"｜{z['lbc']}板｜首封 {z['fbt']}｜炸 {z['zbc']}次｜{z['hybk'] or '-'}"
            out.append(base)
        return "\n".join(out)

    us = fetch_us_overnight()
    us_line = " / ".join(f"{k} {v:+.2f}%" for k, v in us.items()) or "暂无"

    if core_trends:
        hold_trends = [s for s in core_trends if pos_weights.get(s["tx_code"], 0.0) > 0]
        etf_trends = [s for s in core_trends if pos_weights.get(s["tx_code"], 0.0) <= 0]
        parts = []
        if hold_trends:
            parts.append("#### 核心持仓（B反压力位 & 仓位节奏）\n\n" + "\n\n".join(
                _format_trend_item(s, pos_weights.get(s["tx_code"], 0.0)) for s in hold_trends
            ))
        if etf_trends:
            parts.append("#### 宽基温度计\n\n" + "\n\n".join(
                _format_trend_item(s, 0.0) for s in etf_trends
            ))
        trend_block = "\n\n".join(parts)
    else:
        trend_block = "- 暂未读取到分钟库，请运行 `python tools/sync_etf_and_minutes.py`"

    panic_banner = (
        f"🚨 **系统性恐慌触发**（3日超卖 {len(opt_short4_raw)}/25｜20cm错杀 {len(opt_short1_20cm)}/3）-> 关注宽基/科技ETF分批左侧博弈"
        if panic_active
        else f"平稳（3日超卖 {len(opt_short4_raw)}/25｜20cm错杀 {len(opt_short1_20cm)}/3）"
    )

    short_dt = latest_date[5:] if len(latest_date) >= 10 else latest_date
    if cash_day:
        headline = f"盘后V3.5.2｜空仓观望 ({short_dt})"
        action_block = f"- 今日 **0 只**新开仓标的，以存量持仓结构与风险观察为主（总仓位约 **{total_pos_pct:.0f}%** / 现金约 **{cash_pct:.0f}%**）。"
    else:
        headline = f"盘后V3.5.2｜精选{len(new_wl)}只 ({short_dt})"
        action_block = "\n\n".join(
            f"#### {x['name']}　{x['tx_code']}\n- {x['tier_label']}\n- {x['suggested_pos']}\n- 命中　{x['tag']}"
            for x in new_wl
        )

    ov_lines = [
        f"- **数据日期**：{latest_date}（耗时 {time.time()-t0:.0f}s）",
        f"- **仓位基准**：总持仓约 **{total_pos_pct:.0f}%** / 现金约 **{cash_pct:.0f}%**",
        f"- **大盘环境**：{env_label}",
        f"- **短线情绪**：{sentiment['summary_line']}",
    ]
    if panic_active:
        ov_lines.append(f"- **恐慌雷达**：{panic_banner}")
    ov_lines.append(f"- **美股参考**：{us_line}")
    ov_lines.append("- **V3.5风控红线**：允许原仓位内做T｜单票浮亏超 **-8%** 禁加仓熔断｜**-12%** 硬止血")
    overview_block = "\n".join(ov_lines)
    weak_holds = [s["name"] for s in core_trends if pos_weights.get(s["tx_code"], 0.0) > 0 and not s.get("allow_pos_t", False)]
    if weak_holds and new_wl:
        rebalance_tip = (
            f"- **跨板块去弱留强建议**：当前偏弱持仓（{'、'.join(weak_holds)}）可借盘中反抽至 60m MA55 附近分批减仓，"
            f"腾出资金置换至明日 V3.5 低位信号（{'、'.join(x['name'] for x in new_wl)}），不额外拉高总仓位。"
        )
    else:
        rebalance_tip = "- 暂无跨板块强制调仓建议，按现有仓位节奏与反T/止损线执行。"

    dual_note = ""
    try:
        if os.path.exists(DB_PATH):
            from forward_f8a_engine import step_dual_track_forward
            dt_res = step_dual_track_forward(DB_PATH, os.path.dirname(os.path.abspath(__file__)), quiet=True)
            if not dt_res.get("ok"):
                dual_note = "\n\n> 本次更新失败，仅展示同日已保存的状态。"
    except Exception as exc:
        print(f"[双擎更新失败] {type(exc).__name__}")
        dual_note = "\n\n> 本次更新失败，仅展示同日已保存的状态。"
    dual_track_block = "\n".join(dual_track_lines(latest_date, ROOT)) + dual_note
    market_block = ""
    if os.path.isfile(DB_PATH):
        market_block = "\n".join(market_lines(fetch_market_overview(
            latest_date, db_path=DB_PATH, cache_dir=ROOT / "minute_cache",
        )))

    report = "\n\n".join(
        [
            "### 市场与账户总览",
            market_block,
            overview_block,
            "### 一、MA55 与持仓风控",
            trend_block,
            f"### 二、明日 09:15 实盘观察池（{len(new_wl)}/{MAX_DAILY_PICKS} 只）",
            action_block,
            dual_track_block,
            "### 三、跨板块调仓建议",
            rebalance_tip,
            "### 四、非追高参考池",
            "距 MA55 ≤12%，已排除北交所",
            f"#### 1. UZI 低位倍量（共 {len(uzi_low_picks)} 只）",
            fmt(uzi_low_picks, 3),
            f"#### 2. Sequoia 停机坪（共 {len(apron_picks)} 只）",
            fmt(apron_picks, 3),
            f"#### 3. 龙回头缩量踩线（共 {len(dragon_pullback_picks)} 只）",
            fmt(dragon_pullback_picks, 3),
            f"#### 4. 核心活跃股急跌 B 反（共 {len(b_rebound_picks)} 只）",
            fmt(b_rebound_picks, 3),
            "### 五、池哥哥收盘对照",
            "独立参考，沿用 MA55 纪律",
            "\n".join(
                f"- **{cs['name']}**（{cs.get('role', '')}）："
                + (
                    f"{chi_recs[cs['tx_code']]['pct']:+.2f}%｜距MA55 {chi_recs[cs['tx_code']].get('ma55_dist', 0.0):+.1f}%｜量比 {chi_recs[cs['tx_code']]['vr']:.1f}｜成交 {chi_recs[cs['tx_code']]['amt_yi']:.1f}亿"
                    if cs['tx_code'] in chi_recs else "当日库内暂无行情"
                )
                + (f"｜{cs['chi_action']}" if cs.get('chi_action') else "")
                for cs in get_chi_stocks()
            ) or "- 暂无池哥哥标的",
        ]
    )

    if push_wechat(headline, report):
        with open(LAST_DATE_PATH, "w", encoding="utf-8") as f:
            f.write(latest_date)
    else:
        print("[警告] 微信推送失败，未写入 last_pushed_date.txt，稍后可重试。", flush=True)

    print(
        f"完成！覆盖 {scanned_ok} 只，实盘入池 {len(new_wl)} 只（波段={swing_added}, 擒龙={dragon_added}, cash_day={cash_day}）-> {WATCHLIST_PATH}",
        flush=True,
    )


if __name__ == "__main__":
    main()