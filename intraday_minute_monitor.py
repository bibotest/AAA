#!/usr/bin/env python3
"""
分钟级盘中实时监控与微信推送 V3.4（全链路实战加固版）

已完整落地全部 7 项工程加固 + 4 大新增实战功能：
  1) 防多开单实例 PID 锁（配合 setup_windows_tasks.py 每日 09:10 自动启动）。
  2) MA55 多周期实盘实时推演（自动按昨收消除复权价差），60m/15m 节点破位或共振立即推送。
  3) 彻底解决「趋势结束 vs 正T低吸」冲突，并支持左/右侧分层：
       - 多头持有态：正常发【正T低吸】/【反T高抛】；
       - 防守态不发逆势买入；B 反早盘水下仅模拟观察。日内下破前十日低点立即锁定，放量升级。
  4) 每一次做T / 买入 / 卖出 / 破位风控推送，全部强制附带具体仓位建议（读取本地 config.py 的 POSITION_WEIGHTS）。
  5) 3 个高价值固定盘中节点：09:25 开盘策略、11:30 午间复盘、14:40 尾盘隔夜风控评估。
  6) 日内状态文件持久化（intraday_state_YYYY-MM-DD.json）：重启无损恢复 RISK_BLOCK、冷却、已发送标记与雷达去重游标。
  7) 观察池过期严格校验 + 法定休市日自动识别 + 微信推送失败重试 2 次（仅成功才进冷却）+ 异常崩溃微信告警。
  8) 接入三大实战雷达：国家队宽基 ETF 放量雷达 + 财联社政策关键词快报 + 狼大 NGA 发言监控（读取本地 config.py 的 NGA_COOKIE）。
"""
from __future__ import annotations

import atexit
import csv
import json
import os
import sqlite3
import ssl
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
from pathlib import Path
from contextlib import closing
from collections import deque
from datetime import datetime, timedelta, timezone

import certifi
import config as cfg
from aaa_core import t_alerts, chi_session
from aaa_core.paths import runtime_path, state_path
from aaa_core.market_close import cached_close
from aaa_core.push_layout import mobile_markdown, dual_track_lines, market_lines, broad_lines
from aaa_core.vol_pulse import (
    AlertRuleConfig,
    CORE_INDICES,
    MARKET_TOTAL_SYMBOL,
    MONITORED_INDEX_CODES,
    VolPulseTracker,
    filter_vol_pulse_events_for_push,
    format_vol_pulse_alert,
    format_vol_pulse_summary_block,
)
from config import DB_PATH, HOLDINGS, JOURNAL_PATH, SECTORS, SERVERCHAN_KEY, WATCHLIST_PATH


def sync_holdings_from_history(warn: bool = True, history_path: str | None = None) -> list[dict]:
    """启动时以 DB_PATH 同目录的 position_history.json 最新实盘快照为准，避免离线测试误读实盘持仓。"""
    global HOLDINGS
    if not history_path and HOLDINGS is not getattr(cfg, "HOLDINGS", HOLDINGS):
        return HOLDINGS
    try:
        if history_path:
            hist_p = history_path
        else:
            if not DB_PATH or str(DB_PATH) == ":memory:":
                return HOLDINGS
            hist_p = os.path.join(os.path.dirname(os.path.abspath(str(DB_PATH))), "position_history.json")
        if not os.path.exists(hist_p):
            return HOLDINGS
        from aaa_core.position_history import (
            _load_history_with_status as _load_hist_st,
            get_latest_snapshot as _get_latest_snap,
            load_effective_holdings as _load_eff_holdings,
        )
        _hist_obj, _hist_bad = _load_hist_st(hist_p)
        _latest_dt, _latest_snap = (None, None) if _hist_bad else _get_latest_snap(history=_hist_obj)
        if _latest_snap is not None and isinstance(_latest_snap.get("positions"), dict):
            _eff_h, _eff_sh, _eff_wt, _ = _load_eff_holdings(
                HOLDINGS,
                getattr(cfg, "POSITION_SHARES", None),
                getattr(cfg, "POSITION_WEIGHTS", None),
                path=hist_p,
                warn=warn,
            )
            HOLDINGS = _eff_h
            cfg.HOLDINGS = _eff_h
            cfg.POSITION_SHARES = _eff_sh
            cfg.POSITION_WEIGHTS = _eff_wt
    except Exception as _sync_exc:
        if warn:
            print(f"[跨设备持仓同步降级] {_sync_exc}", flush=True)
    return HOLDINGS


from aaa_core.lot_sizing import calc_buy_plan, calc_sell_plan, estimate_account_yuan
from aaa_core.chi_pool import (
    format_chi_auction_block, format_chi_badge, format_chi_detail,
    get_chi_stocks, load_chi_pool, rotation_plan, rotation_alerts, RotationPlan,
)
from nga_wolf_monitor import poll_wolf_updates
from aaa_core.sector_radar import (
    detect_sector_anomalies,
    fetch_board_constituents,
    fetch_top_sectors,
    format_sector_alert,
    load_low_pos_ma55_map,
    pick_board_leaders,
)
from aaa_core.global_strong_radar import (
    detect_global_strong_signals,
    fetch_lbc_benchmark_leaders,
    fetch_market_rank_snapshot,
    format_global_strong_alert,
    format_lbc_benchmark_alert,
)
from sync_daily_minutes import run_daily_minute_review
from aaa_core.market_radars import (
    NATIONAL_TEAM_ETFS,
    evaluate_national_team_radar,
    fetch_cls_keyword_news,
    fetch_us_overnight,
    format_overnight_news_block,
    fetch_nga_author_updates,
    load_etf_20d_avg_amount_yi,
    scan_overnight_major_news,
)
from aaa_core.rebound import BAR_ENDS, DIP_END_HM, OPEN_DIP_PCT, VOLUME_MULTIPLE, WEAK_DIP_PCT, current_baseline, live_event, live_levels
from aaa_core.sentiment_pool import fetch_market_sentiment
from trend_model_lab import classify_four_states, get_core_trend_snapshot

BJ_TZ = timezone(timedelta(hours=8))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PID_FILE = os.path.join(BASE_DIR, "intraday_monitor.pid")
# 仅重定向原模板的默认路径，保留私人配置指定的其他位置。
if Path(JOURNAL_PATH) in (Path(BASE_DIR) / "signal_journal.csv", Path(BASE_DIR) / "runtime/logs/signal_journal.csv"):
    JOURNAL_PATH = str(runtime_path(BASE_DIR, "logs", "signal_journal.csv"))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
SSL_CTX = ssl.create_default_context(cafile=certifi.where())
POLL_SECONDS = 60
COOLDOWN_SECONDS = 900

DEFAULT_POS_WEIGHTS = {
    "sz300502": 30.0,
    "sh588170": 30.0,
    "sz159952": 10.0,
    "sh688521": 7.0,
}

_ts_history: dict[str, deque] = {}

BAR60_CLOSE_HM = {1030, 1130, 1400, 1500}
BAR15_CLOSE_HM = set(BAR_ENDS)
BROAD_MARKET_ETFS = ('sh588000', 'sz159952', 'sh512100', 'sh510300')


def is_broad_market_broken(state: dict) -> tuple[bool, list[str]]:
    """判断当日是否已有宽基 ETF 触发日线/60m MA55 破位熔断（兼容 bool 与 list 状态）。"""
    val = state.get('broad_ma55_broken')
    if isinstance(val, bool):
        return val, (['宽基MA55'] if val else [])
    broken = [str(c) for c in (val or []) if c]
    return bool(broken), broken


def get_pos_weights() -> dict[str, float]:
    custom = getattr(cfg, "POSITION_WEIGHTS", None)
    if isinstance(custom, dict) and custom:
        return {str(k): float(v) for k, v in custom.items()}
    return dict(DEFAULT_POS_WEIGHTS)


def get_pos_shares() -> dict[str, int]:
    custom = getattr(cfg, 'POSITION_SHARES', None)
    if isinstance(custom, dict) and custom:
        return {str(k): int(v) for k, v in custom.items()}
    return {}


def _format_live_lot_hint(
    code: str,
    price: float,
    side: str,
    target_ratio: float,
    target_acct_pct: float = 0.0,
    *,
    sellable_shares: int | None = None,
) -> str:
    """按 config.py 的 POSITION_SHARES 生成实盘可下单股数提示（卖出侧严格按 T+1 可卖股数截断）。"""
    shares_map = get_pos_shares()
    held = int(shares_map.get(code, 0) or 0)
    if side == "sell" and sellable_shares is not None:
        if sellable_shares <= 0:
            return "｜【T+1锁定】可卖0股"
        base_sh = held if held > 0 else sellable_shares
        planned, msg = calc_sell_plan(code, base_sh, target_ratio)
        unit = "份" if code.startswith(("sh5", "sz1")) else "股"
        if planned > sellable_shares:
            capped = (sellable_shares // 100) * 100 if sellable_shares >= 100 else sellable_shares
            return (
                f"｜实盘手数：昨日底仓 {sellable_shares}{unit}，本次参考卖 {capped}{unit}"
                f"（受T+1限制截断，请以券商实时可卖数量为准）"
            )
        if msg:
            return f"｜实盘手数：昨日底仓 {sellable_shares}{unit}，本次参考{msg}（请以券商实时可卖数量为准）"
        return f"｜实盘手数：昨日底仓 {sellable_shares}{unit}，请以券商实时可卖数量为准"
    if held <= 0 or price <= 0:
        return ""
    if side == "sell":
        _, msg = calc_sell_plan(code, held, target_ratio)
        return f"｜实盘手数：{msg}" if msg else ""
    target_yuan = held * price * target_ratio
    if target_yuan <= 0 and target_acct_pct > 0:
        acct = estimate_account_yuan(shares_map, get_pos_weights(), {code: price})
        target_yuan = acct * (target_acct_pct / 100.0)
    _, msg = calc_buy_plan(code, price, target_yuan)
    return f"｜实盘手数：{msg}" if msg else ""


def _format_new_buy_lot_hint(code: str, price: float, target_acct_pct: float, quotes: dict) -> str:
    """按账户估算总资金与目标仓位百分比，计算新开仓实盘可买股数。"""
    if price <= 0 or target_acct_pct <= 0:
        return ""
    shares_map = get_pos_shares()
    if not shares_map:
        return ""
    price_map = {k: float(v.get("price") or v.get("open") or 0.0) for k, v in quotes.items() if isinstance(v, dict)}
    acct = estimate_account_yuan(shares_map, get_pos_weights(), price_map)
    if acct <= 0:
        return ""
    _, msg = calc_buy_plan(code, price, acct * (target_acct_pct / 100.0))
    return f"｜参考买入手数（{target_acct_pct:.0f}%仓位）：{msg}" if msg else ""


def _pick_swap_candidates(quotes: dict, baselines: dict | None = None, max_n: int = 2) -> str:
    """挑出当前最弱/偏防守的持仓，供确定性买点触发时优先卖弱换强。"""
    cands: list[tuple[int, float, str]] = []
    bmap = baselines or {}
    for h in HOLDINGS:
        code, nm = h["tx_code"], h["name"]
        q = quotes.get(code)
        if not q:
            continue
        pct = float(q.get("pct", q.get("gap_pct", 0.0)))
        st = (bmap.get(code) or {}).get("structure") or {}
        phase = str(st.get("phase", ""))
        weak_rank = 0 if (st.get("broken") or "走弱" in phase or "破位" in phase) else 1
        cands.append((weak_rank, pct, f"{nm}({pct:+.2f}%)"))
    if not cands:
        return ""
    cands.sort(key=lambda x: (x[0], x[1]))
    return "优先可卖弱势旧仓：" + "、".join(x[2] for x in cands[:max_n])



def get_nga_cookie() -> str:
    return str(getattr(cfg, "NGA_COOKIE", "") or "").strip()


def acquire_single_instance_lock() -> bool:
    """防止 Windows 计划任务与手动启动重叠产生双份推送。"""
    if os.path.exists(PID_FILE):
        try:
            old_pid = int(open(PID_FILE, "r", encoding="utf-8").read().strip())
            if old_pid > 0 and old_pid != os.getpid():
                os.kill(old_pid, 0)
                print(f"[已存在运行实例 PID={old_pid}] 本次启动自动退出，避免重复推送。", flush=True)
                return False
        except Exception:
            pass
    with open(PID_FILE, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))

    def _cleanup():
        try:
            if os.path.exists(PID_FILE) and open(PID_FILE).read().strip() == str(os.getpid()):
                os.remove(PID_FILE)
        except Exception:
            pass

    atexit.register(_cleanup)
    return True


def state_file_for_date(date_str: str) -> str:
    return str(state_path(BASE_DIR, date_str))


BROAD_INDEX_CODES = ("sh588000", "sz159952", "sh512100", "sh510300")
CORE_BROAD_ETF_SYMBOLS = ("588000.SH", "159952.SZ", "512100.SH", "510300.SH")


def infer_broad_ma55_broken_from_baselines(
    *maps: dict | None,
    min_broken: int = 2,
    today_str: str = "",
    prev_td: str | None = None,
) -> tuple[bool, list[str]]:
    """继承上一交易日收盘后的宽基 MA55 破位状态（自动剔除数据过期的宽基，不参与有效投票）。"""
    broken: list[str] = []
    for bc in BROAD_INDEX_CODES:
        info = None
        for m in maps:
            if isinstance(m, dict) and bc in m and isinstance(m[bc], dict):
                info = m[bc]
                break
        if not info:
            continue
        _info_dt = info.get("trade_date") or info.get("last_date")
        if today_str and _info_dt:
            _ld = str(_info_dt)
            if prev_td and _ld < str(prev_td):
                continue
            if (not prev_td) and info.get("structure") and (not current_baseline(info, today_str, prev_td)):
                continue
        st_txt = str(info.get("state") or "")
        c_sig = str(info.get("c_sig") or "")
        below60 = int(info.get("below60_cnt") or 0)
        d_ok = info.get("d_ok")
        is_brk = (
            ("趋势结束" in st_txt)
            or ("空仓" in st_txt)
            or (c_sig == "CASH")
            or (d_ok is False)
            or (below60 >= 2)
        )
        if is_brk:
            broken.append(str(info.get("name") or bc))
    return (len(broken) >= int(min_broken)), broken


def evaluate_intraday_market_regime(
    daily_state: dict,
    *,
    quotes: dict,
    live_trend_state: dict | None = None,
    trend_baselines: dict | None = None,
    sentiment: dict | None = None,
    nt_radar: dict | None = None,
    today_str: str = "",
    prev_td: str | None = None,
    cash_pct: float = 100.0,
    has_major_bull_news: bool = False,
) -> tuple[str, str, float, str]:
    """
    盘中动态市场状态机（DEFENSE <=5% <-> CAUTIOUS <=10% <-> OFFENSE <=20%）：
      - 自动剔除数据过期的宽基，不参与有效统计；
      - 防抖：单只宽基短暂收复均线不解除整体防守；
      - 升级：应对 11/4、11/27 这类政策/放量反转日，多宽基共振转强或国家队爆量脉冲+普涨时动态升级；
      - 降级：跌停家数 >=30 或多只有效宽基盘中走弱破位时动态降级。
    返回 (new_regime, prev_regime, new_cap_pct, reason)。
    """
    prev_regime = str(daily_state.get("market_regime") or "")
    if prev_regime not in ("DEFENSE", "CAUTIOUS", "OFFENSE"):
        if daily_state.get("broad_ma55_broken") or float(daily_state.get("daily_new_cap_pct", 20.0)) <= 5.0:
            prev_regime = "DEFENSE"
        elif daily_state.get("guard_hands") or float(daily_state.get("daily_new_cap_pct", 20.0)) <= 10.0:
            prev_regime = "CAUTIOUS"
        else:
            prev_regime = "OFFENSE"

    lt = live_trend_state or {}
    tb = trend_baselines or {}
    sent = sentiment or {}
    nt = nt_radar or {}

    valid_cnt = 0
    broken_cnt = 0
    reclaimed_cnt = 0
    strong_intraday_cnt = 0
    broad_pcts: list[float] = []

    for bc in BROAD_INDEX_CODES:
        base = tb.get(bc) if isinstance(tb.get(bc), dict) else {}
        _base_dt = (base.get("trade_date") or base.get("last_date")) if base else ""
        if today_str and _base_dt:
            _ld2 = str(_base_dt)
            if prev_td and _ld2 < str(prev_td):
                continue
            if (not prev_td) and base.get("structure") and (not current_baseline(base, today_str, prev_td)):
                continue
        q = quotes.get(bc) if isinstance(quotes, dict) else None
        st = lt.get(bc) if isinstance(lt.get(bc), dict) else {}
        if not q and not st:
            continue
        valid_cnt += 1
        st_txt = str(st.get("state") or base.get("state") or "")
        c_sig = str(st.get("c_sig") or base.get("c_sig") or "")
        is_brk = ("趋势结束" in st_txt) or ("空仓" in st_txt) or (c_sig == "CASH") or (int(st.get("below60_cnt") or 0) >= 2)
        if is_brk:
            broken_cnt += 1
        elif st.get("m60_ok") is True or c_sig == "HOLD":
            reclaimed_cnt += 1
        if isinstance(q, dict) and q.get("price", 0) > 0:
            pct = float(q.get("pct", 0.0))
            broad_pcts.append(pct)
            vwap_ok = (not q.get("vwap_valid")) or (float(q.get("price", 0.0)) >= float(q.get("vwap", 0.0)) * 0.998)
            if pct >= 2.0 and vwap_ok:
                strong_intraday_cnt += 1

    avg_pct = (sum(broad_pcts) / len(broad_pcts)) if broad_pcts else 0.0
    zt_cnt = int(sent.get("zt_count") or 0)
    dt_cnt = int(sent.get("dt_count") or 0)
    pool_mult = float(nt.get("pool_mult") or 0.0)
    need_half = max(2, (valid_cnt + 1) // 2) if valid_cnt >= 2 else 2

    new_regime = prev_regime
    reason = ""

    # 1. 优先检查降级（防退潮核按钮）
    if dt_cnt >= 30:
        new_regime = "DEFENSE"
        reason = f"跌停家数升至 {dt_cnt}≥30，触发盘中防守降级"
    elif valid_cnt >= 2 and broken_cnt >= 2 and avg_pct <= -0.8 and prev_regime != "DEFENSE":
        new_regime = "DEFENSE"
        reason = f"有效宽基 {broken_cnt}/{valid_cnt} 只破位且均跌 {avg_pct:+.2f}%，降级防守"
    elif prev_regime == "OFFENSE" and dt_cnt >= 15 and avg_pct <= -1.0:
        new_regime = "CAUTIOUS"
        reason = f"跌停 {dt_cnt} 家且宽基走弱({avg_pct:+.2f}%)，降级谨慎控仓"
    else:
        # 2. 盘中动态升级（防抖：单只宽基短暂收复不解除防守，必须多宽基共振或爆量政策反攻）
        mega_reversal = (pool_mult >= 1.5 and zt_cnt >= 80 and dt_cnt <= 10) or (
            avg_pct >= 2.2 and zt_cnt >= 90 and dt_cnt <= 10
        )
        policy_rally = avg_pct >= 1.8 and zt_cnt >= 60 and dt_cnt <= 10 and has_major_bull_news
        # 严格互斥：当仍有 >=2 只宽基破位且均值偏弱(avg_pct < 0)或跌停>=15时，绝不触发普通升级（根治反复横跳）
        no_downgrade_conflict = (broken_cnt < 2 or avg_pct >= 0.0) and (dt_cnt < 15)
        multi_broad_strong = (valid_cnt >= 2) and no_downgrade_conflict and (
            (reclaimed_cnt >= need_half) or (strong_intraday_cnt >= need_half)
        )

        if prev_regime == "DEFENSE":
            if mega_reversal:
                new_regime = "OFFENSE" if (strong_intraday_cnt >= need_half or avg_pct >= 2.2) else "CAUTIOUS"
                reason = f"盘中爆量反攻（宽基均涨 {avg_pct:+.2f}%｜涨停 {zt_cnt}/跌停 {dt_cnt}｜国家队量比 {pool_mult:.2f}x），动态升级"
            elif policy_rally:
                new_regime = "CAUTIOUS"
                reason = f"重大利好催化+宽基放量转强（均涨 {avg_pct:+.2f}%｜涨停 {zt_cnt}），由防守升级为谨慎进攻"
            elif multi_broad_strong:
                new_regime = "CAUTIOUS"
                reason = f"多只有效宽基共振转强（收复 {reclaimed_cnt}/{valid_cnt}、强势 {strong_intraday_cnt}/{valid_cnt}），解除单边防守"
        elif prev_regime == "CAUTIOUS":
            if (valid_cnt >= 2 and broken_cnt == 0 and avg_pct >= 1.0 and dt_cnt < 10) or mega_reversal:
                new_regime = "OFFENSE"
                reason = f"宽基全面修复/强普涨（均涨 {avg_pct:+.2f}%｜涨停 {zt_cnt}），升级为正常进攻档"

    avail = max(0.0, float(cash_pct))
    cap_map = {"DEFENSE": min(5.0, avail), "CAUTIOUS": min(10.0, avail), "OFFENSE": min(20.0, avail)}
    return new_regime, prev_regime, cap_map[new_regime], reason


def should_push_risk_stop(state: dict, code: str, cur_pct: float, step_pct: float = 2.0) -> bool:
    """RISK_STOP 阶梯跌幅降噪：首次触发必推，后续需比上次告警再多跌 >= step_pct 才二次提醒。"""
    last_map = state.setdefault("last_risk_stop_pct", {})
    prev = last_map.get(code)
    if prev is None:
        return True
    return float(cur_pct) <= float(prev) - float(step_pct)


def load_daily_state(date_str: str) -> dict:
    path = state_file_for_date(date_str)
    default = {
        "date": date_str,
        "opening_sent": False,
        "midday_sent": False,
        "preclose_sent": False,
        "postclose_min_done": False,
        "stale_wl_warned": False,
        "nga_auth_warned": False,
        "broad_ma55_broken": False,
        "overnight_major_bear": False,
        "daily_new_cap_pct": 20.0,
        "guard_hands": False,
        "market_regime": "OFFENSE",
        "major_news_log": [],
        "holding_state": {h["tx_code"]: "NORMAL" for h in HOLDINGS},
        "watch_state": {},
        "last_alert": {},
        "last_alert_price": {},
        "last_risk_stop_pct": {},
        "open_pos_t": {},
        "open_rev_t": {},
        "global_radar_seen": [],
        "allocated_cash_pct": 0.0,
        "cls_last_id": 0,
        "jin10_last_id": "",
        "nga_last_pid": 0,
        "checked_60m": [],
        "checked_15m": [],
        "vol_pulse_cooldowns": {},
    }
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict) and saved.get("date") == date_str:
                default.update(saved)
        except Exception:
            pass
    return default


def save_daily_state(state: dict) -> None:
    path = state_file_for_date(state["date"])
    tmp = path + ".tmp"
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        pass


def log_signal(sig_type: str, code: str, name: str, price: float, vwap: float, pct: float, note: str) -> None:
    Path(JOURNAL_PATH).parent.mkdir(parents=True, exist_ok=True)
    new_file = not os.path.exists(JOURNAL_PATH)
    now = datetime.now(BJ_TZ)
    with open(JOURNAL_PATH, "a", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["date", "time", "signal_type", "code", "name", "price", "vwap", "pct", "note"])
        w.writerow([
            now.strftime("%Y-%m-%d"),
            now.strftime("%H:%M:%S"),
            sig_type,
            code,
            name,
            f"{price:.3f}",
            f"{vwap:.3f}",
            f"{pct:+.2f}%",
            note,
        ])


def read_watchlist() -> dict:
    try:
        with open(WATCHLIST_PATH, 'r', encoding='utf-8-sig') as f:
            data = json.load(f)
        if isinstance(data, list):
            return {'items': data}
        if isinstance(data, dict) and isinstance(data.get('items'), list):
            return data
    except (OSError, ValueError):
        pass
    return {}


def load_watchlist_payload() -> tuple[str, list[dict], dict[str, dict]]:
    data = read_watchlist()
    return data.get('generated_date', ''), data.get('items', []), data.get('holding_trend_map', {})


def expected_prev_trade_date_bj(
    today_str: str,
    now_bj: datetime | None = None,
    *,
    allow_network: bool = True,
    cache_dir: Path | str | None = None,
) -> str:
    """基于北京时间 + 自动拉取的中国 A 股法定节假日日历，精确计算 today_str 之前最近一个 A 股交易日。"""
    try:
        from aaa_core.trade_calendar import prev_ashare_trading_day
        return prev_ashare_trading_day(today_str, cache_dir=cache_dir, allow_network=allow_network)
    except Exception:
        d = datetime.strptime(today_str, "%Y-%m-%d").date()
        wd = d.weekday()
        delta = 3 if wd == 0 else (2 if wd == 6 else 1)
        return (d - timedelta(days=delta)).strftime("%Y-%m-%d")


def is_watchlist_fresh(
    gen_dt: str,
    today_str: str,
    *,
    db_path: str | None = None,
    now_bj: datetime | None = None,
    allow_network: bool = True,
    cache_dir: Path | str | None = None,
) -> tuple[bool, str]:
    """校验 watchlist.json 时效（V3.9.2：自动拉取A股节假日日历 + 逐只核对核心ETF日线 + 日线/分钟线交叉核对）。"""
    if not gen_dt:
        return False, "观察池缺少生成日期"
    if gen_dt == today_str:
        return True, "当日有效"
    try:
        d_gen = datetime.strptime(gen_dt, "%Y-%m-%d").date()
        d_now = datetime.strptime(today_str, "%Y-%m-%d").date()
        gap_days = (d_now - d_gen).days
    except Exception:
        return False, f"观察池日期格式异常({gen_dt})"

    cur_bj = now_bj or datetime.now(BJ_TZ)
    bj_today = cur_bj.strftime("%Y-%m-%d")
    if bj_today > today_str:
        today_str = bj_today
        d_now = cur_bj.date()
        gap_days = (d_now - d_gen).days

    exp_prev = expected_prev_trade_date_bj(
        today_str, now_bj=cur_bj, allow_network=allow_network, cache_dir=cache_dir
    )

    eff_db = db_path if db_path is not None else DB_PATH
    prev_daily_dt = ""
    prev_min_dt = ""
    lagging_etfs: list[str] = []
    if eff_db and os.path.exists(eff_db):
        try:
            conn = sqlite3.connect(eff_db)
            try:
                row = conn.execute(
                    "SELECT MAX(trade_date) FROM daily_bars WHERE symbol='000001.SH' AND trade_date < ?",
                    (today_str,),
                ).fetchone()
                prev_daily_dt = str(row[0] or "") if row else ""
                has_min = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='minute_bars'"
                ).fetchone()
                if has_min:
                    mrow = conn.execute(
                        "SELECT MAX(trade_date) FROM minute_bars WHERE trade_date < ?",
                        (today_str,),
                    ).fetchone()
                    prev_min_dt = str(mrow[0] or "") if mrow else ""
                has_etf = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='etf_daily_bars'"
                ).fetchone()
                if has_etf and prev_daily_dt:
                    for esym in CORE_BROAD_ETF_SYMBOLS:
                        erow = conn.execute(
                            "SELECT MAX(trade_date) FROM etf_daily_bars WHERE symbol=? AND trade_date < ?",
                            (esym, today_str),
                        ).fetchone()
                        edt = str(erow[0] or "") if erow else ""
                        if edt and edt < prev_daily_dt:
                            lagging_etfs.append(f"{esym}({edt})")
            finally:
                conn.close()
        except Exception:
            pass

    if prev_min_dt and prev_daily_dt and prev_daily_dt < prev_min_dt:
        return False, f"日线库落后于分钟线(日线={prev_daily_dt} < 分钟线={prev_min_dt})，请先更新日线并重跑选股"

    if lagging_etfs:
        return False, f"核心宽基ETF日线滞后于日线({prev_daily_dt})：{', '.join(lagging_etfs)}，请先同步ETF日线"

    latest_db_dt = max(prev_daily_dt, prev_min_dt)
    if latest_db_dt and gen_dt < latest_db_dt:
        return False, f"观察池({gen_dt})早于上一交易日({latest_db_dt})"

    # 自动对照中国 A 股法定节假日日历：即使日线、分钟线、观察池全部同时落后一天，也能精准识别过期且绝不误杀节后首日
    if gen_dt < exp_prev:
        return False, f"观察池({gen_dt})及本地库均落后于上一A股交易日({exp_prev})，请先更新日线并重跑选股"

    if gap_days > 10:
        return False, f"观察池({gen_dt})距今已超过10天"
    return True, f"有效({gen_dt})"


def _tx_to_db_symbol(tx_code: str) -> str:
    c = str(tx_code or "").strip().lower()
    if c.startswith("sh"):
        return f"{c[2:]}.SH"
    if c.startswith("sz"):
        return f"{c[2:]}.SZ"
    return c


def ensure_etf_minutes_synced(db_path: str = DB_PATH) -> bool:
    """若任一核心宽基/持仓 ETF 日线或 15m/60m 分钟库落后于股票日线，自动调用 tools/sync_etf_and_minutes.py 补齐。"""
    if not db_path or not os.path.exists(db_path):
        return False
    need_sync = False
    try:
        conn = sqlite3.connect(db_path)
        try:
            d_max = conn.execute("SELECT MAX(trade_date) FROM daily_bars").fetchone()[0] or ""
            e_max = conn.execute("SELECT MAX(trade_date) FROM etf_daily_bars").fetchone()[0] or ""
            m60 = conn.execute("SELECT MAX(trade_date) FROM minute_bars WHERE period='60m'").fetchone()[0] or ""
            m15 = conn.execute("SELECT MAX(trade_date) FROM minute_bars WHERE period='15m'").fetchone()[0] or ""
            lag_syms: list[str] = []
            if d_max:
                check_syms = list(CORE_BROAD_ETF_SYMBOLS)
                for h in HOLDINGS:
                    tx = str(h.get("tx_code") or "").lower()
                    if tx.startswith(("sh5", "sz1")):
                        sym = _tx_to_db_symbol(tx)
                        if sym not in check_syms:
                            check_syms.append(sym)
                for esym in check_syms:
                    er = conn.execute(
                        "SELECT MAX(trade_date) FROM etf_daily_bars WHERE symbol=?",
                        (esym,),
                    ).fetchone()
                    edt = str(er[0] or "") if er else ""
                    if edt and edt < d_max:
                        lag_syms.append(f"{esym}:{edt}")
            if d_max and (e_max < d_max or m60 < d_max or m15 < d_max or lag_syms):
                need_sync = True
                lag_s = f"｜滞后ETF {','.join(lag_syms)}" if lag_syms else ""
                print(f"[自动补数] 检测到本地库滞后(日线 {d_max}｜ETF {e_max}｜60m {m60}｜15m {m15}{lag_s})，正在自动同步...", flush=True)
        finally:
            conn.close()
    except Exception:
        need_sync = True
    if not need_sync:
        return True
    sync_script = os.path.join(BASE_DIR, "tools", "sync_etf_and_minutes.py")
    if not os.path.exists(sync_script):
        sync_script = os.path.join(BASE_DIR, "sync_etf_and_minutes.py")
    if not os.path.exists(sync_script):
        print("[自动补数告警] 未找到 tools/sync_etf_and_minutes.py！", flush=True)
        return False
    try:
        import subprocess
        res = subprocess.run([sys.executable, sync_script], check=False, timeout=120)
        return res.returncode == 0
    except Exception as exc:
        print(f"[自动补数告警] 同步异常: {exc}", flush=True)
        return False


def evaluate_ma55_break_transition(
    st: dict,
    *,
    d_ok_now: bool,
    m60_ok_now: bool,
    m15_ok_now: bool,
    is_60m_bar: bool,
    price: float,
    m60_ma_live: float,
    d_ma_live: float,
) -> tuple[bool, str, str, str]:
    """更新 MA55 实时状态并判断是否触发破位防守（修复连续两根 60m 破位漏报，收复后自动重置）。"""
    prev_d_ok = bool(st.get("d_ok", st.get("c_sig") == "HOLD"))
    prev_state = str(st.get("state", "趋势结束(空仓)"))
    if is_60m_bar and m60_ma_live > 0:
        if price < m60_ma_live:
            st["below60_cnt"] = int(st.get("below60_cnt", 0)) + 1
        else:
            st["below60_cnt"] = 0
            st["below60_alerted"] = False
    new_state = classify_four_states(d_ok_now, m60_ok_now, m15_ok_now)
    new_c = "HOLD" if (d_ok_now and m60_ok_now) else "CASH"
    new_d = "HOLD" if (d_ok_now and m60_ok_now and m15_ok_now) else "CASH"
    st.update({
        "state": new_state,
        "c_sig": new_c,
        "d_sig": new_d,
        "d_ok": d_ok_now,
        "ma55_60m": m60_ma_live,
        "ma55_d": d_ma_live,
        "allow_pos_t": new_state in ("趋势持有/共振", "趋势持有(短调)"),
    })
    break_daily = prev_d_ok and (not d_ok_now)
    break_60m = (int(st.get("below60_cnt", 0)) >= 2) and (not bool(st.get("below60_alerted", False)))
    if break_daily or break_60m:
        if break_60m:
            st["below60_alerted"] = True
        reason = "跌破日线MA55" if break_daily else f"连续{st['below60_cnt']}根60m跌破60m MA55"
        return True, reason, prev_state, new_state
    return False, "", prev_state, new_state


def load_intraday_trend_baselines(before_date: str | None = None) -> dict[str, dict]:
    if not os.path.exists(DB_PATH):
        return {}
    try:
        with closing(sqlite3.connect(Path(DB_PATH).resolve().as_uri() + '?mode=ro', uri=True)) as conn:
            snaps = get_core_trend_snapshot(conn, include_tails=True, before_date=before_date)
    except Exception as exc:
        print(f"[MA55基线加载跳过] {exc}", flush=True)
        return {}
    return {s["tx_code"]: s for s in snaps}


def calc_live_ma55(closes_hfq: list[float], scale: float, live_price: float) -> tuple[float, bool]:
    if len(closes_hfq) < 54 or scale <= 0:
        return 0.0, False
    series = [c * scale for c in closes_hfq] + [live_price]
    ma_now = sum(series[-55:]) / 55.0
    if len(series) >= 57:
        ma_prev2 = sum(series[-57:-2]) / 55.0
        ma_up = ma_now >= ma_prev2 * 0.999
    else:
        ma_up = True
    return ma_now, ma_up


def archive_wechat_push(
    title: str,
    content: str,
    *,
    ok: bool,
    resp_code: int | str | None = None,
    meta: dict | None = None,
    log_dir: Path | str | None = None,
    now_bj: datetime | None = None,
) -> Path | None:
    """全量归档每次微信推送（时间、标题、完整正文、接口结果及触发上下文）至 minute_cache/wechat_push_log_YYYY-MM-DD.jsonl。"""
    try:
        cur = now_bj or datetime.now(BJ_TZ)
        cdir = Path(log_dir) if log_dir is not None else (Path(BASE_DIR) / "minute_cache")
        cdir.mkdir(parents=True, exist_ok=True)
        fp = cdir / f"wechat_push_log_{cur.strftime('%Y-%m-%d')}.jsonl"
        rec = {
            "ts": cur.strftime("%Y-%m-%d %H:%M:%S"),
            "title": str(title),
            "content": str(content),
            "ok": bool(ok),
            "resp_code": resp_code,
            "meta": meta or {},
        }
        with fp.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return fp
    except Exception:
        return None


def push_wechat(
    title: str,
    content: str,
    retries: int = 2,
    *,
    meta: dict | None = None,
    archive: bool = True,
) -> bool:
    """带重试、全量归档与严格状态返回：仅推送成功返回 True，失败不误触发冷却或已发送标记。"""
    content = mobile_markdown(content)
    if not SERVERCHAN_KEY or "填入你" in SERVERCHAN_KEY:
        print(f"[未配置SendKey] {title}\n{content}\n", flush=True)
        if archive:
            archive_wechat_push(title, content, ok=True, resp_code="dry_run", meta=meta)
        return True
    data = urllib.parse.urlencode({"title": title, "desp": content}).encode("utf-8")
    last_code: int | str | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            f"https://sctapi.ftqq.com/{SERVERCHAN_KEY}.send",
            data=data,
            headers={"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urllib.request.urlopen(req, timeout=12, context=SSL_CTX) as r:
                res = json.loads(r.read().decode("utf-8"))
            last_code = res.get("code")
            ok = last_code == 0
            print(f"[{datetime.now(BJ_TZ).strftime('%H:%M:%S')}] 推送(尝试{attempt+1}): code={last_code} | {title}", flush=True)
            if ok:
                if archive:
                    archive_wechat_push(title, content, ok=True, resp_code=last_code, meta=meta)
                return True
        except Exception as exc:
            last_code = type(exc).__name__
            print(f"[推送异常 尝试{attempt+1}] {last_code}", flush=True)
        if attempt < retries:
            time.sleep(3)
    if archive:
        archive_wechat_push(title, content, ok=False, resp_code=last_code, meta=meta)
    return False





def is_cooldown_ready(daily_state: dict, key: str, cooldown: int = COOLDOWN_SECONDS) -> bool:
    last_ts = float(daily_state["last_alert"].get(key, 0.0))
    return (time.time() - last_ts) >= cooldown


def mark_alert_sent(daily_state: dict, key: str) -> None:
    daily_state["last_alert"][key] = time.time()
    save_daily_state(daily_state)


def price_moved_enough(daily_state: dict, key: str, price: float, min_move_pct: float = 1.5) -> bool:
    pmap = daily_state.setdefault("last_alert_price", {})
    prev = pmap.get(key)
    if prev is None or prev <= 0:
        return True
    return abs(price / float(prev) - 1.0) * 100.0 >= min_move_pct


def mark_alert_price(daily_state: dict, key: str, price: float) -> None:
    daily_state.setdefault("last_alert_price", {})[key] = round(float(price), 4)
    save_daily_state(daily_state)


def should_suppress_rev_t_for_breakout(daily_state: dict, code: str, allow_pos_t: bool) -> bool:
    """多头共振且当日已放量突破前10日高点时，抑制连续反T卖出提醒（不影响防守/风控/破位预警）。"""
    if not allow_pos_t:
        return False
    last_alert = daily_state.get("last_alert", {}) if isinstance(daily_state, dict) else {}
    return f"structure_{code}_UP_VOLUME" in last_alert


def push_with_cooldown(
    daily_state: dict,
    key: str,
    title: str,
    content: str,
    cooldown: int = COOLDOWN_SECONDS,
    *,
    meta: dict | None = None,
) -> bool:
    if not is_cooldown_ready(daily_state, key, cooldown):
        return False
    if push_wechat(title, content, meta=meta):
        mark_alert_sent(daily_state, key)
        return True
    return False


def notify_t_followup(state: dict, h: dict, q: dict, hm: int, d5: float, *,
                      pw: float, sent_note: str, can_watch_buy: bool, dip: bool = False) -> bool:
    """本轮回补/二次企稳优先。同一报价不再触发新的买卖提醒。"""
    code, name, price = h["tx_code"], h["name"], float(q["price"])
    etf = code.startswith(("sh5", "sz1"))
    buy = t_alerts.active_buy(state, code)
    sell = t_alerts.active_sell(state, code)
    changed = False
    for rec, key in ((buy, "price"), (sell, "sell_price")):
        if rec and price < rec.get("low", rec[key]):
            rec["low"] = price
            changed = True
    if changed:
        save_daily_state(state)

    kind = t_alerts.reentry(sell, price, q["vwap"], hm, d5, etf) if sell else ""
    if (not kind and sell and dip and not sell.get("sent_dip") and not sell.get("sent_watch")
            and not blocked(state, code) and not is_broad_market_broken(state)[0]
            and price < sell["sell_price"]):
        kind = "REV_T_DIP_WATCH"
    if kind:
        watch = kind == "REV_T_REENTRY_WATCH"
        first, low = sell["sell_price"], sell.get("low", sell["sell_price"])
        gap = (1 - price / first) * 100
        title = "ETF反T接回观察·1%" if watch else "反T接回参考·3.5%"
        if kind == "REV_T_DIP_WATCH":
            title = "反T回落·低吸条件出现"
            action = "低吸信号与本轮反T合并观察，尚未满足接回确认，不额外建议加仓。"
        elif watch:
            action = "仅观察企稳，未到 3.5% 接回线。本轮继续跟踪，不增加预算。"
        else:
            lot = _format_live_lot_hint(code, price, "buy", 1.0 / 3.0, max(3.0, round(pw / 3.0)))
            action = f"如已高抛，请对照实际成交价和剩余未接回数量{lot}。跌破回落低点时暂停。"
        flag = {"REV_T_DIP_WATCH": "sent_dip", "REV_T_REENTRY_WATCH": "sent_watch",
                "REV_T_REENTRY": "sent_reentry"}[kind]
    else:
        if not buy or not can_watch_buy or is_broad_market_broken(state)[0] or blocked(state, code):
            return False
        if price >= q["vwap"] or q["low"] <= q["prev_close"] * (1 + h["stop_pct"] / 100):
            return False
        # 兼容旧版当日状态。旧 DIP 用结构提醒时间，普通正 T 用持仓提醒时间。
        started = buy.get("entry_ts") or max(
            state["last_alert"].get(f"hold_{code}_pos_t", 0),
            state["last_alert"].get(f"structure_{code}_DIP", 0),
        )
        if not started or not t_alerts.second_buy(buy, price, d5, etf, time.time() - started):
            return False
        kind, flag, title = "POS_T_SECOND_WATCH", "sent_second", "正T二次企稳观察"
        first, low = buy["price"], buy["low"]
        gap = (1 - price / first) * 100
        action = "仅观察二次企稳。已参与请核对仓位，不重复建议加仓，兑现仍按首次提醒价跟踪。"

    bounce = (price / low - 1) * 100
    label = "低吸" if kind == "POS_T_SECOND_WATCH" else "高抛"
    note = f"首次{label}{first:.3f}|低{low:.3f}|价差{gap:.2f}%|反弹{bounce:.2f}%|5m{d5:+.2f}"
    body = (
        f"- 首次{label}参考 **{first:.3f}**，本轮低点 **{low:.3f}**\n"
        f"- 现价 **{price:.3f}**，低于首次提醒 **{gap:.2f}%**（未扣费）\n"
        f"- 自低点反弹 **{bounce:.2f}%**，5分钟涨幅变化 **{d5:+.2f}** 个百分点\n\n"
        f"{action}{sent_note}"
    )
    if push_wechat(f"【{title}】{name} {q['pct']:+.2f}%", body,
                   meta={"signal_type": kind, "code": code, "name": name, "price": price,
                         "reference": first, "low": low, "gap_pct": gap, "d5": d5, "dip": dip}):
        target = buy if kind == "POS_T_SECOND_WATCH" else sell
        target[flag] = True
        if kind == "REV_T_REENTRY":
            # 已经报过接回，相同回落不应在下一轮询立刻报新的正 T。
            state["last_alert"][f"hold_{code}_pos_t"] = time.time()
        save_daily_state(state)
        log_signal(kind, code, name, price, q["vwap"], q["pct"], note)
    return True


def notify_t_sell(state: dict, h: dict, q: dict, hm: int, d5: float, *,
                  reason: str, advice: str, pct: float, sent_note: str) -> None:
    code, name, price = h["tx_code"], h["name"], float(q["price"])
    etf = code.startswith(("sh5", "sz1"))
    key = f"hold_{code}_rev_t"
    if not is_cooldown_ready(state, key, t_alerts.COOLDOWN) or not t_alerts.higher_sell(state, code, price, etf):
        return
    rec = t_alerts.active_sell(state, code)
    if rec:
        kind, title = "REV_T_HIGHER_WATCH", "反T高位再观察"
        first = rec["sell_price"]
        advice = (f"首卖参考仍为 **{first:.3f}**。如已高抛，不重复计算卖出数量，"
                  "接回价差继续按首次提醒跟踪。")
    else:
        kind, title, first = "REV_T_SELL", f"持仓反抽·反T卖{pct:.0f}%", price
        advice += "\n\n风控参考：单票浮亏 -8% 禁加仓，-12% 止损线请按实际成本核对。"
    momentum = "近5分钟涨幅扩大，注意卖飞风险。" if d5 > 0 else "结合分时滞涨和承接判断。"
    body = (f"- 现价 **{price:.3f}**，{reason}\n"
            f"- 5分钟涨幅变化 **{d5:+.2f}** 个百分点。{momentum}\n\n"
            f"{advice}\n\n仅限原有可卖底仓，提醒不代表成交。{sent_note}")
    if push_wechat(f"【{title}】{name} {q['pct']:+.2f}%", body,
                   meta={"signal_type": kind, "code": code, "name": name, "price": price,
                         "reference": first, "d5": d5, "reason": reason}):
        t_alerts.mark_sell(state, code, price, hm, time.time())
        save_daily_state(state)
        log_signal(kind, code, name, price, q["vwap"], q["pct"],
                   f"{reason}|首卖{first:.3f}|5m{d5:+.2f}|" + ("观察" if rec else f"卖{pct:.0f}%"))


def blocked(state: dict, code: str) -> bool:
    return state['holding_state'].get(code) == 'RISK_BLOCK' or code in state.get('structure_locks', {})


def latest_prev_trade_date(today_str: str) -> str | None:
    """从本地 SQLite 查询上证上一有效交易日（兼容元旦/春节等法定节假日）。"""
    if not os.path.exists(DB_PATH):
        return None
    try:
        with closing(sqlite3.connect(Path(DB_PATH).resolve().as_uri() + '?mode=ro', uri=True)) as conn:
            row = conn.execute(
                "SELECT MAX(trade_date) FROM daily_bars WHERE symbol='000001.SH' AND trade_date < ?",
                (today_str,),
            ).fetchone()
        return str(row[0]) if (row and row[0]) else None
    except sqlite3.Error:
        return None


def quote_tick(q: dict, now: datetime) -> datetime | None:
    if q.get('quote_date') != now.strftime('%Y%m%d') or q.get('open', 0) <= 0:
        return None
    stamp = q.get('quote_time', '')
    if len(stamp) != 6 or not stamp.isdigit():
        return None
    try:
        tick = now.replace(hour=int(stamp[:2]), minute=int(stamp[2:4]), second=int(stamp[4:]), microsecond=0)
    except ValueError:
        return None
    # 允许本地与行情服务器存在小幅时钟偏差（-15s ~ +180s），避免慢 1 秒误判无效
    if not -15 <= (now - tick).total_seconds() <= 180:
        return None
    hm = tick.hour * 100 + tick.minute
    return tick if 930 <= hm <= 1130 or 1300 <= hm <= 1500 else None


def notify_chi_session(state, plan, quotes, now):
    """开盘预期、板块与持仓观察各自去重，推送失败保留重试机会。"""
    if not plan or state.get("date") != plan["date"]:
        return
    mem = state.setdefault("chi_session", {})
    before = mem.copy()
    alerts = chi_session.events(
        plan, quotes, now, mem, state["last_alert"], blocked(state, plan["dip_watch"]),
        state.get("market_regime") == "DEFENSE" or is_broad_market_broken(state)[0],
    )
    if before != mem:
        save_daily_state(state)
    for key, code, title, body in alerts:
        if key.startswith("CHI_CYBER_"):
            code = "CYBER"
        q = quotes.get(code) or {}
        meta = {"signal_type": key, "code": code, "date": plan["date"], "price": q.get("price")}
        if push_wechat(f"【池哥哥观察】{title}", body, meta=meta):
            mark_alert_sent(state, key)
            name = "网安样本" if code == "CYBER" else ("维宏股份" if code == plan["dip_watch"] else "恒宝股份")
            log_signal(key, code, name, q.get("price") or 0, q.get("vwap") or 0,
                       q.get("pct") or 0, title)


def notify_rotation(state: dict, plan: RotationPlan, quotes: dict, now: datetime) -> None:
    """仅使用当日有效行情。无效均价不参与判断，发送失败不占用其他提醒。"""
    if state.get("date") != plan.day or now.date().isoformat() != plan.day:
        return
    source = quotes.get(plan.source) or {}
    target = quotes.get(plan.target) or {}
    if not quote_tick(source, now):
        source = {}
    target_tick = quote_tick(target, now)
    if blocked(state, plan.target):
        target_tick = None
    memory = state.setdefault("chi_rotation", {}).setdefault(plan.key, {})
    before = memory.copy()
    alerts = rotation_alerts(plan, source, target, int(target_tick.timestamp()) if target_tick else 0,
                             memory, state["last_alert"])
    if memory != before:
        save_daily_state(state)
    for alert in alerts:
        code = alert["code"]
        kind = "CHI_ROT_" + alert["kind"].upper()
        body = alert["body"]
        if alert["kind"] == "support" and (
            state.get("market_regime") == "DEFENSE" or is_broad_market_broken(state)[0]
        ):
            body += "\n\n**宽基防守中，仅作观察。**"
        if push_wechat(alert["title"], body, meta={"signal_type": kind, "code": code, "plan": plan.key}):
            mark_alert_sent(state, alert["key"])
            q = quotes[code]
            name = plan.source_name if code == plan.source else plan.target_name
            log_signal(kind, code, name, q["price"], q.get("vwap") or 0, q["pct"], plan.key)


def lock_structure(
    state: dict, code: str, base: dict, q: dict, *, opening: bool = False, prev_td: str | None = None
) -> None:
    if not current_baseline(base, state['date'], prev_td):
        return
    lo, _ = live_levels(base, q)
    locks = state.setdefault('structure_locks', {})
    if code in locks:
        return
    if base['structure']['broken']:
        reason = '昨日收盘破位'
    elif 0 < q['open'] < lo:
        reason = '开盘下破前10日低点'
    elif not opening and (q['price'] < lo or 0 < q['low'] < lo):
        reason = '日内跌破前10日低点'
    else:
        return
    locks[code] = reason
    save_daily_state(state)


def is_holding_t1_locked(
    code: str,
    today_str: str,
    h: dict | None = None,
    *,
    history: dict | None = None,
) -> tuple[bool, int]:
    """统一校验标的当日按 A 股 T+1 规则是否可卖，返回 (t1_locked, sellable_shares)。"""
    h = h or {}
    cfg_sh = int(get_pos_shares().get(code) or h.get("shares") or 0)
    opened = h.get("opened_date")
    if opened and str(opened).strip() == today_str:
        return True, 0
    try:
        from aaa_core.position_history import get_sellable_shares, load_history
        hist = history if history is not None else load_history(os.path.join(BASE_DIR, "position_history.json"))
        sellable = get_sellable_shares(
            code, today_str, config_shares=cfg_sh, opened_date=opened, history=hist
        )
        # 仅当配置了股数或历史快照存在时才以 sellable <= 0 判 T+1 锁定
        has_qty_info = (cfg_sh > 0) or bool(hist)
        return (has_qty_info and sellable <= 0), sellable
    except Exception:
        return False, cfg_sh


def check_structure(
    state: dict, h: dict, base: dict, q: dict, tick: datetime, can_observe: bool,
    *, prev_td: str | None = None, pos_pct: float | None = None, cash_pct: float | None = None,
) -> str | None:
    """先锁风险。反 T 跟踪期间把 DIP 交给同轮接回逻辑，避免重复报买入。"""
    code = h['tx_code']
    if not current_baseline(base, state['date'], prev_td):
        return
    hm = tick.hour * 100 + tick.minute
    lo, _ = live_levels(base, q)
    lock_structure(state, code, base, q, prev_td=prev_td)
    locks = state['structure_locks']
    # 原有跌幅止损走独立的高优先级通道，不重复报试探信号。
    if q['pct'] <= h['stop_pct'] or state['holding_state'].get(code) == 'RISK_BLOCK':
        return
    event, note = live_event(base, q, hm, blocked(state, code))
    if code in locks and not event:
        event, note = 'BREAK', f'{locks[code]}，当前参考下沿 {lo:.3f}'
    if not event:
        return
    if event == 'DIP' and (t_alerts.active_buy(state, code) or
                           not is_cooldown_ready(state, f"hold_{code}_pos_t", t_alerts.COOLDOWN) or
                           is_broad_market_broken(state)[0] or not can_observe or not q['vwap_valid'] or q['vol_hand'] <= 0
                           or q['low'] <= q['prev_close'] * (1 + h['stop_pct'] / 100)):
        return
    pw = float(pos_pct) if pos_pct is not None else get_pos_weights().get(code, 0.0)
    avail_cash = float(cash_pct) if cash_pct is not None else max(0.0, 100.0 - sum(get_pos_weights().values()))
    cut_third = max(5.0, round(pw / 3.0)) if pw > 0 else 0
    cut_half = max(5.0, round(pw / 2.0)) if pw > 0 else 0
    probe_cap = min(5.0, max(3.0, round(avail_cash / 4.0))) if avail_cash >= 3 else 0.0
    t1_locked, _sellable_sh = is_holding_t1_locked(code, state.get('date', ''), h)
    if event == 'DIP':
        if t1_locked:
            return
        if t_alerts.active_sell(state, code):
            return "DIP"
    if event in ('BREAK', 'BREAK_VOLUME') and pw > 0:
        if t1_locked:
            pos_hint = f"｜【T+1锁定】今日新开可卖0股，不可卖出，严禁低吸补仓，等待次日开盘再按风控处理"
        else:
            lot_txt = _format_live_lot_hint(code, q['price'], 'sell', 0.5, sellable_shares=_sellable_sh)
            pos_hint = f"｜仓位参考：当前约{pw:.0f}%仓，建议防守减仓 {cut_third:.0f}%~{cut_half:.0f}%{lot_txt}（核对可卖底仓，不自动卖出）"
    elif event == 'DIP':
        lot_txt = _format_live_lot_hint(code, q['price'], 'buy', 1.0 / 3.0, probe_cap)
        pos_hint = (
            f"｜仓位参考：当前约{pw:.0f}%仓，B反正T按持仓1/3参考{lot_txt}（跌破日低或 {h['stop_pct']:.0f}% 立刻放弃）"
            if probe_cap > 0 else f"｜仓位参考：当前约{pw:.0f}%仓，可用现金不足仅观察"
        )
    elif event in ('UP', 'UP_VOLUME') and pw > 0:
        pos_hint = f"｜仓位参考：当前约{pw:.0f}%仓，遇60m/日MA55压力可分批兑现 {cut_third:.0f}%"
    else:
        pos_hint = f"｜当前约{pw:.0f}%仓" if pw > 0 else ""

    labels = {'BREAK': '结构破位预警', 'BREAK_VOLUME': '结构破位·放量升级',
              'UP': '区间上破待确认', 'UP_VOLUME': '区间上破·放量候选', 'DIP': 'B反水下正T·模拟观察'}
    key = f'structure_{code}_{event}'
    if key in state['last_alert'] or key + '_VOLUME' in state['last_alert']:
        return
    if code in locks:
        note += '。当日暂停低吸及同标的新开仓提醒；不自动卖出。'
    full_note = f"{note}{pos_hint}"
    if push_wechat(
        f"【{labels[event]}】{h['name']} {q['pct']:+.2f}%",
        f"{tick:%H:%M} 现价 {q['price']:.3f}｜{full_note}",
        meta={
            "signal_type": f"STRUCTURE_{event}",
            "code": code,
            "name": h["name"],
            "price": q["price"],
            "vwap": q.get("vwap"),
            "pct": q["pct"],
            "market_regime": state.get("market_regime"),
            "cap_pct": state.get("daily_new_cap_pct"),
            "reason": note,
        },
    ):
        if event == 'DIP':
            t_alerts.start_buy(state, code, float(q['price']), time.time(), 5.0)
        mark_alert_sent(state, key)
        log_signal('STRUCTURE_' + event, code, h['name'], q['price'], q['vwap'], q['pct'], full_note)


def normalize_quote_vol_vwap(
    code: str,
    raw_vol: float,
    amt_wan: float,
    low_p: float,
    high_p: float,
) -> tuple[float, float, bool]:
    """归一化腾讯行情的成交量(手)与分时均价(VWAP)，修复科创板按股返回导致量比放大100倍的问题。"""
    vol_hand = float(raw_vol or 0.0)
    if vol_hand <= 0 or amt_wan <= 0:
        return vol_hand, 0.0, False
    lo_bound = low_p * 0.95
    hi_bound = high_p * 1.05
    vwap = (amt_wan * 10000.0) / (vol_hand * 100.0)
    if lo_bound <= vwap <= hi_bound:
        return vol_hand, vwap, True
    # 科创板(sh688xxx)等接口按“股”返回成交量时，折算为“手”(÷100)并重新校验 VWAP
    vwap_share = (amt_wan * 10000.0) / vol_hand
    if lo_bound <= vwap_share <= hi_bound:
        return vol_hand / 100.0, vwap_share, True
    return vol_hand, vwap, False


def _fetch_a_quotes_sina(codes: list[str]) -> dict[str, dict]:
    if not codes:
        return {}
    out: dict[str, dict] = {}
    req = urllib.request.Request(
        f"https://hq.sinajs.cn/list={','.join(codes)}",
        headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"},
    )
    with urllib.request.urlopen(req, timeout=8, context=SSL_CTX) as r:
        raw = r.read().decode("gbk", errors="ignore")
    for line in raw.strip().splitlines():
        if "=" not in line or '"' not in line:
            continue
        code = line.split("=", 1)[0].replace("var hq_str_", "").strip()
        body = line.split('"', 2)[1]
        if not body:
            continue
        parts = body.split(",")
        if len(parts) < 32:
            continue
        prev_close = float(parts[2] or 0)
        if prev_close <= 0:
            continue
        price = float(parts[3] or 0) or float(parts[1] or 0)
        if price <= 0:
            continue
        open_p = float(parts[1] or 0)
        high_p = float(parts[4] or price)
        low_p = float(parts[5] or price)
        vol_share = float(parts[8] or 0)
        amt_yuan = float(parts[9] or 0)
        amt_wan = amt_yuan / 10000.0
        vol_hand_raw = vol_share / 100.0
        quote_dt = str(parts[30] or "").replace("-", "")[:8]
        quote_tm = str(parts[31] or "").replace(":", "")[:6]
        vol_hand, vwap, vwap_valid = normalize_quote_vol_vwap(code, vol_hand_raw, amt_wan, low_p, high_p)
        out[code] = {
            "price": price,
            "prev_close": prev_close,
            "open": open_p,
            "high": high_p,
            "low": low_p,
            "quote_date": quote_dt,
            "quote_time": quote_tm,
            "vol_hand": vol_hand,
            "vwap": vwap if vwap_valid else price,
            "vwap_valid": vwap_valid,
            "amt_yuan": amt_yuan,
            "amt_yi": amt_wan / 10000.0,
            "pct": (price / prev_close - 1.0) * 100.0,
            "gap_pct": (open_p / prev_close - 1.0) * 100.0 if open_p > 0 else (price / prev_close - 1.0) * 100.0,
            "vwap_dev": (price / vwap - 1.0) * 100.0 if vwap_valid else 0.0,
        }
    return out


def fetch_a_quotes(tx_codes: list[str]) -> dict[str, dict]:
    uniq = list(dict.fromkeys(tx_codes))
    if not uniq:
        return {}
    out: dict[str, dict] = {}
    first_err: Exception | None = None
    try:
        req = urllib.request.Request(f"https://qt.gtimg.cn/q={','.join(uniq)}", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=8, context=SSL_CTX) as r:
            raw = r.read().decode("gbk", errors="ignore")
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
            open_p, raw_vol, amt_wan = float(parts[5] or 0), float(parts[6] or 0), float(parts[37] or 0)
            amt_yuan = amt_wan * 10000.0
            if len(parts) > 35 and "/" in parts[35]:
                p35_segs = parts[35].split("/")
                if len(p35_segs) >= 3 and p35_segs[2]:
                    try:
                        _exact_yuan = float(p35_segs[2])
                        if _exact_yuan >= 0:
                            amt_yuan = _exact_yuan
                    except ValueError:
                        pass
            high_p, low_p = float(parts[33] or price), float(parts[34] or price)
            quote_dt = str(parts[30] or "")[:8]  # YYYYMMDD
            vol_hand, vwap, vwap_valid = normalize_quote_vol_vwap(code, raw_vol, amt_wan, low_p, high_p)
            out[code] = {
                "price": price,
                "prev_close": prev_close,
                "open": open_p,
                "high": high_p,
                "low": low_p,
                "quote_date": quote_dt,
                "quote_time": str(parts[30] or "")[8:14],
                "vol_hand": vol_hand,
                "vwap": vwap if vwap_valid else price,
                "vwap_valid": vwap_valid,
                "amt_yuan": amt_yuan,
                "amt_yi": amt_yuan / 1e8,
                "pct": (price / prev_close - 1.0) * 100.0,
                "gap_pct": (open_p / prev_close - 1.0) * 100.0 if open_p > 0 else (price / prev_close - 1.0) * 100.0,
                "vwap_dev": (price / vwap - 1.0) * 100.0 if vwap_valid else 0.0,
            }
    except Exception as exc:
        first_err = exc

    missing = [c for c in uniq if c not in out]
    if missing:
        try:
            out.update(_fetch_a_quotes_sina(missing))
        except Exception:
            if first_err is not None and not out:
                raise first_err
    return out


def update_5m_momentum(code: str, pct: float, now_ts: float) -> float:
    dq = _ts_history.setdefault(code, deque(maxlen=15))
    dq.append((now_ts, pct))
    while dq and (now_ts - dq[0][0]) > 360:
        dq.popleft()
    return (pct - dq[0][1]) if (len(dq) >= 2 and (now_ts - dq[0][0]) >= 240) else 0.0


def evaluate_watch_gate(w: dict, q: dict | None, sentiment: dict | None = None) -> str:
    if w.get("relay_gate") == "WATCH_ONLY":
        return "WATCH_ONLY"
    if not q or q["open"] <= 0:
        return "PENDING"
    gap = q["gap_pct"]
    tier = w.get("tier", "")
    tag = w.get("tag", "")
    is_dragon = tier in ("DRAGON_2B", "DRAGON_1B", "CLEAN_FIRST_BOARD") or ("擒龙" in tag) or ("首板" in tag) or ("二板" in tag)
    if is_dragon:
        if sentiment and sentiment.get("available") and not sentiment.get("relay_friendly"):
            return "WATCH_ONLY"
        return "ALLOW_BUY" if (0.0 <= gap <= 6.5) else "WATCH_ONLY"
    return "ALLOW_BUY" if (-2.0 <= gap <= 4.5) else "WATCH_ONLY"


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


def premarket_context(today: str) -> tuple[str, str, dict]:
    """只读取最近已完成交易日，绝不把复权价直接当作实时报价。"""
    try:
        with closing(sqlite3.connect(Path(DB_PATH).resolve().as_uri() + '?mode=ro', uri=True)) as conn:
            index = conn.execute(
                "SELECT trade_date,close FROM daily_bars WHERE symbol='000001.SH' AND trade_date<? "
                "ORDER BY trade_date DESC LIMIT 55", (today,),
            ).fetchall()
            if not index:
                return '', '指数数据不足', {}
            day, last = index[0]
            market = '指数均线数据不足'
            if len(index) == 55:
                ma = sum(row[1] for row in index) / 55
                market = f"{'多头偏强' if last >= ma else '弱市防守'}｜上证 {last:.2f}，MA55 {ma:.2f}"
            raw = dict(conn.execute(
                "SELECT symbol,raw_close FROM minute_bars WHERE period='15m' AND bar_time=? AND raw_close>0",
                (day + ' 15:00:00',),
            ))
            return day, market, raw
    except sqlite3.Error:
        return '', '盘前行情库不可用', {}


def premarket_report(today: str, baselines: dict, *, preview: bool) -> tuple[str, str]:
    day, market, raw = premarket_context(today)
    pos_weights = get_pos_weights()
    total_pos = sum(pos_weights.values())
    cash_pct = max(0.0, 100.0 - total_pos)
    data = read_watchlist()
    fresh = bool(day and day == data.get('generated_date') and any(
        current_baseline(s, today, day) for s in baselines.values()))
    title = f"{today[5:]} 盘前｜{'预览' if preview else '盯盘启动'}"
    sections = [
        f"**行情截至 {day or '未知'} 收盘**｜总仓位约 **{total_pos:.0f}%** / 现金 **{cash_pct:.0f}%**",
        market,
    ]
    if day:
        overview = cached_close(Path(BASE_DIR) / "minute_cache", day)
        if overview:
            sections.append("\n".join(market_lines(overview)))
        if day == data.get("generated_date"):
            sections.append("\n".join(broad_lines(data.get("holding_trend_map") or {})))
    if fresh:
        seal = data.get("seal_rate")
        if seal is not None:
            sections.append(f"前日封板率　{float(seal):.1f}%")
        pre_notes = []
        sc_cnt = data.get('scanned_count')
        if isinstance(sc_cnt, int) and sc_cnt < 4500:
            pre_notes.append(f'⚠️ 扫描覆盖偏低({sc_cnt}只)')
        if data.get('panic_active'):
            pre_notes.append('🚨 恐慌雷达触发')
        if pre_notes:
            sections.append('｜'.join(pre_notes))
    chi_data = load_chi_pool()
    session = chi_session.active(chi_data, today)
    if session:
        sections.append(chi_session.overview(session))
    plan = rotation_plan(chi_data, today)
    if plan:
        sections.append(plan.overview())
    sections.append('### 固定持仓 · 结构与仓位')
    for h in HOLDINGS:
        code = h['tx_code']
        pw = pos_weights.get(code, 0.0)
        cut_third = max(5.0, round(pw / 3.0)) if pw > 0 else 0
        s = baselines.get(code, {})
        if not day or not current_baseline(s, today, day):
            sections.append(f"**{h['name']}**（约{pw:.0f}%仓）｜基线缺失或过期，暂停结构判断")
            continue
        box = s['structure']
        price = raw.get(s['symbol'])
        prices = '原始收盘价缺失，暂不展示价位'
        if price:
            lo, hi = live_levels(s, {'prev_close': price})
            prices = f'昨收 {price:.3f}｜10日区间 {lo:.3f}～{hi:.3f}'
        action = (
            f"昨日破位，暂停低吸（反抽无力防守减{cut_third:.0f}%）" if box['broken'] else
            f"09:30–10:30水下模拟观察（限≤5%）｜遇压兑现{cut_third:.0f}%" if box['rebound'] else
            "宽基防守，水下回稳仅观察，暂停常规正T" if session and h['tx_code'] == session['dip_watch'] and infer_broad_ma55_broken_from_baselines(baselines)[0] else
            f"常规正T条件满足（单次5%~8%）" if s.get('allow_pos_t') else
            f"普通正T暂停（深跌≤{WEAK_DIP_PCT:.1f}%企稳才发≤5%观察）"
        )
        sections.append("\n".join([
            f"#### {h['name']}　仓位约 {pw:.0f}%",
            f"- {box['phase']}",
            *["- " + x for x in prices.split("｜")],
            f"- 日跌幅风控线 {h['stop_pct']:.1f}%",
            f"- {action}",
        ]))
    sections.append('### 观察池 · 等待开盘准入')
    if not fresh:
        sections.append('清单缺失或未与昨收基线对齐，不展示旧候选。')
    elif not data['items']:
        sections.append('无新增候选。')
    else:
        for item in data['items']:
            sections.append(f"**{item['name']}**（{item['tx_code']}）｜{item.get('tier_label', '观察')} · {item.get('tag', '')}")
    if day:
        sections.append("\n".join(dual_track_lines(day, BASE_DIR)))
    sections += ['### 今日提醒',
                 '09:25–09:35 核对竞价和开盘准入；11:30 午评；14:40 尾盘风险。',
                 f'09:30–{DIP_END_HM // 100:02d}:{DIP_END_HM % 100:02d}：B反候选跌幅 ≤ {OPEN_DIP_PCT:.1f}% 发模拟观察（限≤5%）；未站上MA5标的在14:00前深跌 ≤ {WEAK_DIP_PCT:.1f}% 且企稳时才发轻仓观察。',
                 f'持仓下破10日低点不等放量，暂停同标的低吸和新开仓；15分钟节点同刻量比 ≥ {VOLUME_MULTIPLE:g} 倍时升级。',
                 '仅作监控和策略验证，不自动交易。盘前价位按上次收盘折算，以开盘后更新为准。']
    return title, mobile_markdown("\n\n".join(sections))


def compute_daily_new_cap(
    *,
    broad_ma55_broken: bool = False,
    overnight_major_bear: bool = False,
    broad_gap_pct: float = 0.0,
    limit_down_cnt: int = 0,
    cash_pct: float = 100.0,
) -> dict:
    """V3.9.1 竞价作战表第一行：分级“管住手”防守提示与建议新开仓上限（单纯低开不锁死）。"""
    avail = max(0.0, float(cash_pct))
    if int(limit_down_cnt) >= 30:
        cap = min(5.0, avail)
        return {
            "cap_pct": cap,
            "guard_hands": True,
            "label": f"管住手（防守提示：建议极轻仓≤{cap:.0f}%或观望）",
            "reason": f"跌停家数 {int(limit_down_cnt)}≥30，退潮期防核按钮",
        }
    if broad_ma55_broken:
        cap = min(5.0, avail)
        return {
            "cap_pct": cap,
            "guard_hands": True,
            "label": f"管住手（防守提示：建议≤{cap:.0f}%微仓/优先反T减仓）",
            "reason": "核心宽基破MA55，严格控仓",
        }
    if overnight_major_bear and float(broad_gap_pct) <= -1.0:
        cap = min(10.0, avail)
        return {
            "cap_pct": cap,
            "guard_hands": True,
            "label": f"管住手（偏空低开：建议谨慎轻仓≤{cap:.0f}%）",
            "reason": f"隔夜偏空且宽基低开 {broad_gap_pct:+.2f}%，仅看前排承接",
        }
    cap = min(20.0, avail)
    return {
        "cap_pct": cap,
        "guard_hands": False,
        "label": f"正常分批（建议≤{cap:.0f}%）",
        "reason": "宽基无系统性破位，按买点纪律执行",
    }


def calc_auction_ratio_pct(auction_amt_yi: float | None, prev_day_amt_yi: float | None) -> float | None:
    """计算竞价成交额占昨日全天成交额比例(%)。"""
    if auction_amt_yi is None or prev_day_amt_yi is None:
        return None
    try:
        a = float(auction_amt_yi)
        p = float(prev_day_amt_yi)
    except (TypeError, ValueError):
        return None
    if p <= 0 or a < 0:
        return None
    return round(a / p * 100.0, 2)


def load_prev_day_amount_yi(tx_codes: list[str], db_path: str = DB_PATH) -> dict[str, float]:
    """从本地 ashare_20y.db 读取标的最近交易日成交额（亿元），用于竞价占昨比计算。"""
    out: dict[str, float] = {}
    if not tx_codes or not db_path or not os.path.exists(db_path):
        return out
    try:
        with sqlite3.connect(db_path, timeout=5) as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_bars)").fetchall()}
            amt_expr = "amount" if "amount" in cols else "(close * volume * 100.0)"
            for tx in set(tx_codes):
                if not tx or len(tx) < 8:
                    continue
                sym = f"{tx[2:]}.{tx[:2].upper()}"
                row = conn.execute(
                    f"SELECT {amt_expr} FROM daily_bars WHERE symbol=? ORDER BY trade_date DESC LIMIT 1",
                    (sym,),
                ).fetchone()
                if row and row[0] and float(row[0]) > 0:
                    out[tx] = round(float(row[0]) / 1e8, 4)
    except Exception:
        pass
    return out


def record_major_news(daily_state: dict, items: list[dict]) -> int:
    """将重大利空/利好快讯去重写入 daily_state['major_news_log']，供盘后[六、重大舆情汇总]使用。"""
    if not isinstance(daily_state, dict) or not items:
        return 0
    log = daily_state.setdefault("major_news_log", [])
    seen = {(str(x.get("source", "")), str(x.get("text", ""))[:40]) for x in log if isinstance(x, dict)}
    added = 0
    for it in items:
        imp = it.get("impact") or {}
        lvl = imp.get("level")
        if lvl not in ("BEARISH", "BULLISH"):
            continue
        src = str(it.get("source", "快讯"))
        txt = str(it.get("text", "")).strip()
        key = (src, txt[:40])
        if not txt or key in seen:
            continue
        seen.add(key)
        log.append({
            "time": str(it.get("time", "")),
            "source": src,
            "level": lvl,
            "tag": str(imp.get("tag", "")),
            "text": txt[:160],
            "advice": str(imp.get("advice", "")),
        })
        added += 1
    if len(log) > 50:
        del log[:-50]
    return added


def send_premarket(today: str, baselines: dict, *, preview: bool = False, daily_state: dict | None = None) -> bool:
    if not SERVERCHAN_KEY or '填入你' in SERVERCHAN_KEY:
        print('[盘前策略] 未配置推送通道，未发送。', flush=True)
        return False
    title, body = premarket_report(today, baselines, preview=preview)
    try:
        ov = scan_overnight_major_news()
        if isinstance(daily_state, dict) and not preview:
            daily_state["overnight_major_bear"] = bool(ov.get("bearish"))
            record_major_news(daily_state, (ov.get("bearish") or []) + (ov.get("bullish") or []))
            save_daily_state(daily_state)
        news_block = format_overnight_news_block(ov)
        if news_block:
            body = body.replace("### 今日提醒", news_block + "\n\n### 今日提醒", 1) if "### 今日提醒" in body else body + "\n\n" + news_block
    except Exception:
        pass
    return push_wechat(title, body, retries=0 if preview else 2)


def _build_vol_pulse_config() -> AlertRuleConfig:
    raw = getattr(cfg, "VOL_PULSE_CONFIG", None) or {}
    if not isinstance(raw, dict):
        return AlertRuleConfig()
    return AlertRuleConfig(
        enabled=bool(raw.get("enabled", True)),
        surge_slope_threshold=float(raw.get("surge_slope_threshold", 3.0)),
        surge_multiple_threshold=float(raw.get("surge_multiple_threshold", 1.5)),
        shrink_slope_threshold=float(raw.get("shrink_slope_threshold", -3.0)),
        shrink_multiple_threshold=float(raw.get("shrink_multiple_threshold", 0.65)),
        match_mode=str(raw.get("match_mode", "AND")).upper(),
        cooldown_minutes=int(raw.get("cooldown_minutes", 25)),
        cold_start_minutes=int(raw.get("cold_start_minutes", 5)),
        slope_window=int(raw.get("slope_window", 5)),
    )


def run_monitor_loop() -> None:
    cur_date, lunch_cleared_date = "", ""
    prev_td: str | None = None
    daily_state: dict = {}
    auction_snap: dict = {}
    live_trend_state: dict[str, dict] = {}
    vol_pulse_tracker: VolPulseTracker | None = None
    last_news_poll, last_nga_poll, last_sec_poll, last_global_poll, last_lbc_poll = 0.0, 0.0, 0.0, 0.0, 0.0
    sec_prev_pct: dict[str, float] = {}
    low_pos_ma55_map: dict[str, float] = {}
    premarket_attempt = 0.0
    postclose_min_running = False
    started = datetime.now(BJ_TZ)
    print(f'[{started:%Y-%m-%d %H:%M:%S}] 分钟级盯盘 V3.4 已启动', flush=True)
    if "--quiet-start" not in sys.argv and (started.weekday() >= 5 or not (910 <= started.hour * 100 + started.minute < 925)):
        push_wechat('分钟级盯盘 V3.4 已启动', '监控进程已启动，结构预警与模拟观察共用微信通道。')

    while True:
        now = datetime.now(BJ_TZ)
        today_str, today_ymd = now.strftime("%Y-%m-%d"), now.strftime("%Y%m%d")
        hm = now.hour * 100 + now.minute

        if cur_date != today_str:
            cur_date, auction_snap = today_str, {}
            daily_state = load_daily_state(today_str)
            vol_pulse_tracker = VolPulseTracker(
                os.path.join(BASE_DIR, "minute_cache", "vol_pulse_history.json"),
                alert_config=_build_vol_pulse_config(),
                cooldowns=daily_state.setdefault("vol_pulse_cooldowns", {}),
            )
            _ts_history.clear()
            pos_weights = get_pos_weights()
            total_pos = sum(pos_weights.values())
            cash_pct = max(0.0, 100.0 - total_pos)
            ensure_etf_minutes_synced(DB_PATH)
            trend_baselines = load_intraday_trend_baselines()
            prev_td = latest_prev_trade_date(today_str)
            etf_avg20 = None
            sec_prev_pct = {}
            low_pos_ma55_map = load_low_pos_ma55_map(DB_PATH, max_dist_pct=12.0)
            nga_cookie = get_nga_cookie()
            live_trend_state = {}
            for code, b in trend_baselines.items():
                b_cnt = int(b.get("below60_cnt", 0))
                live_trend_state[code] = {
                    "state": b.get("state", "趋势结束(空仓)"),
                    "c_sig": b.get("model_C_d55_60m55", "CASH"),
                    "d_sig": b.get("model_D_3tf", "CASH"),
                    "d_ok": bool(b.get("d_above_ma55", False)),
                    "below60_cnt": b_cnt,
                    "below60_alerted": b_cnt >= 2,
                    "ma55_60m": 0.0,
                    "ma55_d": 0.0,
                    "allow_pos_t": bool(b.get("allow_pos_t", False)),
                    "m60_closes": list(b.get("m60_tail_closes", [])),
                    "m15_closes": list(b.get("m15_tail_closes", [])),
                }
            _inh_broken, _inh_list = infer_broad_ma55_broken_from_baselines(
                live_trend_state, trend_baselines, today_str=today_str, prev_td=prev_td
            )
            if _inh_broken and not daily_state.get("broad_ma55_broken"):
                daily_state["broad_ma55_broken"] = True
                daily_state["market_regime"] = "DEFENSE"
                daily_state["guard_hands"] = True
                daily_state["daily_new_cap_pct"] = min(5.0, float(daily_state.get("daily_new_cap_pct", 20.0)))
                save_daily_state(daily_state)
                print(f"[宽基破位继承] 上一交易日有效宽基已破MA55({'/'.join(_inh_list)})，自动延续防守控仓状态。", flush=True)

        # 进程可能隔夜常驻，不能只在启动时发。手动预览不写入自动发送状态。
        if now.weekday() < 5 and 910 <= hm < 925 and not daily_state.get('premarket_sent'):
            if time.time() - premarket_attempt >= 120:
                premarket_attempt = time.time()
                if send_premarket(today_str, trend_baselines, daily_state=daily_state):
                    daily_state['premarket_sent'] = True
                    save_daily_state(daily_state)
        if now.weekday() < 5 and hm >= 910 and etf_avg20 is None:
            etf_avg20 = load_etf_20d_avg_amount_yi(DB_PATH)

        if 1132 <= hm <= 1259:
            if lunch_cleared_date != today_str:
                _ts_history.clear()
                lunch_cleared_date = today_str
            time.sleep(30)
            continue

        if now.weekday() < 5 and ((900 <= hm < 915) or (1501 < hm <= 1505)) and (time.time() - last_nga_poll >= 60):
            last_nga_poll = time.time()
            try:
                poll_wolf_updates(push_fn=push_wechat)
            except Exception as _nga_exc:
                print(f"[{now.strftime('%H:%M:%S')}] NGA 狼楼盘前/盘后轮询异常: {_nga_exc}", flush=True)

        if now.weekday() < 5 and 1700 <= hm <= 1715 and not daily_state.get('postclose_min_done') and not postclose_min_running:
            postclose_min_running = True
            def _run_postclose_task(_st=daily_state):
                nonlocal postclose_min_running
                try:
                    run_daily_minute_review(full_market=False, keep_raw=True, push_fn=push_wechat)
                    _st['postclose_min_done'] = True
                    save_daily_state(_st)
                except Exception as _pc_exc:
                    print(f"[17:00自动复盘异常，稍后可重试] {_pc_exc}", flush=True)
                finally:
                    postclose_min_running = False
            threading.Thread(target=_run_postclose_task, daemon=True).start()

        if now.weekday() >= 5 or not ((915 <= hm <= 1131) or (1300 <= hm <= 1501)):
            time.sleep(30)
            continue

        gen_dt, watchlist, wl_trend_map = load_watchlist_payload()
        wl_fresh, wl_reason = is_watchlist_fresh(gen_dt, today_str)
        if (not wl_fresh) and watchlist and (not daily_state.get("stale_wl_warned")):
            if push_wechat(
                f"【观察池过期告警】({today_str})",
                f"检测到 `watchlist.json` 已过期（{wl_reason}），已自动锁定今日全部新开仓提醒，避免沿用旧清单。请先补跑 `python daily_scanner.py --force`。",
            ):
                daily_state["stale_wl_warned"] = True
                save_daily_state(daily_state)

        chi_data = load_chi_pool()
        chi_stocks = get_chi_stocks(data=chi_data)
        rotation = rotation_plan(chi_data, today_str)
        session = chi_session.active(chi_data, today_str)
        session_codes = [*session["cyber"], session["robot"]] if session else []
        observe_only = {s["tx_code"] for s in chi_stocks if s.get("style") == "observe_only"}
        chi_map = {s["tx_code"]: s for s in chi_stocks}
        name_map = {h["tx_code"]: h["name"] for h in HOLDINGS}
        for w in watchlist:
            name_map[w["tx_code"]] = w["name"]
        for cs in chi_stocks:
            name_map.setdefault(cs["tx_code"], cs["name"])
        all_codes = (
            list(MONITORED_INDEX_CODES)
            + [h["tx_code"] for h in HOLDINGS]
            + [w["tx_code"] for w in watchlist]
            + [cs["tx_code"] for cs in chi_stocks]
            + session_codes
            + list(trend_baselines.keys())
            + [x[0] for x in NATIONAL_TEAM_ETFS]
            + [s[0] for s in SECTORS]
        )

        try:
            quotes = fetch_a_quotes(all_codes)
        except Exception as exc:
            print(f"[{now.strftime('%H:%M:%S')}] 行情失败: {exc}", flush=True)
            time.sleep(15 if hm < 930 else POLL_SECONDS)
            continue

        # 法定节假日休市自动识别：09:32 后若上证指数行情日期仍非今日，视为法定休市日
        sh_q = quotes.get("sh000001")
        if hm >= 932 and sh_q and sh_q.get("quote_date") and sh_q["quote_date"] != today_ymd:
            print(f"[{now.strftime('%H:%M:%S')}] 识别到法定休市日（上证最新行情日期 {sh_q['quote_date']} != {today_ymd}），休眠等待。", flush=True)
            time.sleep(300)
            continue

        # 09:15 ~ 09:24 集合竞价异动
        if 915 <= hm <= 924:
            alerts = []
            for code, nm in name_map.items():
                q = quotes.get(code)
                if not q:
                    continue
                s, pct = auction_snap.setdefault(code, {}), q["pct"]
                if hm <= 916 and "p915" not in s:
                    s["p915"] = pct
                if hm == 919:
                    s["p919"] = pct
                if hm >= 920 and "p920" not in s:
                    s["p920"] = pct
                    base = s.get("p919", s.get("p915", pct))
                    if pct - base <= -2.0 and is_cooldown_ready(daily_state, f"auc_dump_{code}", 3600):
                        alerts.append(f"- **{nm}**：09:20 竞价回落（{base:+.2f}% -> {pct:+.2f}%）")
                        mark_alert_sent(daily_state, f"auc_dump_{code}")
                if 921 <= hm <= 924 and "p920" in s and pct - s["p920"] >= 2.0 and is_cooldown_ready(daily_state, f"auc_rush_{code}", 3600):
                    alerts.append(f"- **{nm}**：09:20 后竞价走高（{s['p920']:+.2f}% -> {pct:+.2f}%）")
                    mark_alert_sent(daily_state, f"auc_rush_{code}")
            if alerts:
                push_wechat(f"【竞价异动】({now.strftime('%H:%M:%S')})", "\n".join(alerts))
            time.sleep(15)
            continue

        # 风控先于开盘报告、趋势共振及候选买点；不使用隔夜旧行情触发当日信号。
        quotes = {code: q for code, q in quotes.items() if q['quote_date'] == today_ymd}
        deferred_dips = set()
        if hm >= 930:
            sampled_at = datetime.now(BJ_TZ)
            for h in HOLDINGS:
                code = h['tx_code']
                q = quotes.get(code)
                if not q:
                    continue
                if q['pct'] <= h['stop_pct']:
                    if daily_state['holding_state'].get(code) != 'RISK_BLOCK':
                        daily_state['holding_state'][code] = 'RISK_BLOCK'
                        save_daily_state(daily_state)
                    continue  # 固定跌幅告警优先，不因分时量缺失而吞掉
                tick = quote_tick(q, sampled_at)
                if tick is None:
                    continue
                deferred = check_structure(
                    daily_state, h, trend_baselines.get(code, {}), q, tick,
                    pos_weights.get(code, 0) > 0 and cash_pct > 0 and 930 <= hm <= 1400,
                    prev_td=prev_td, pos_pct=pos_weights.get(code, 0.0), cash_pct=cash_pct,
                )
                if deferred == "DIP":
                    deferred_dips.add(code)

        if session and 925 <= hm <= 1500:
            notify_chi_session(daily_state, session, quotes, datetime.now(BJ_TZ))

        # 固定节点 1：09:25 ~ 09:35 竞价作战表（V3.9：新开仓上限 + 竞价占昨比 + 可做/只盯/放弃分层）
        ready_holds = sum(1 for h in HOLDINGS if quotes.get(h["tx_code"], {}).get("open", 0) > 0)
        if 925 <= hm <= 935 and (not daily_state.get("opening_sent")) and ready_holds >= max(1, len(HOLDINGS) - 1):
            us_cache = fetch_us_overnight()
            broad_gaps = [
                quotes[bc]["gap_pct"]
                for bc in ("sh588000", "sz159952", "sh510300", "sh512100")
                if bc in quotes and quotes[bc].get("open", 0) > 0
            ]
            broad_gap_avg = sum(broad_gaps) / len(broad_gaps) if broad_gaps else 0.0
            try:
                auc_sentiment = fetch_market_sentiment(today_str, cache_ttl=180)
            except Exception:
                auc_sentiment = {"available": False}
            auc_dt_cnt = int(auc_sentiment.get("dt_count", 0)) if (isinstance(auc_sentiment, dict) and auc_sentiment.get("available")) else -1
            _auc_broken, _ = infer_broad_ma55_broken_from_baselines(
                live_trend_state, trend_baselines, wl_trend_map, today_str=today_str, prev_td=prev_td
            )
            if _auc_broken and not daily_state.get("broad_ma55_broken"):
                daily_state["broad_ma55_broken"] = True
            cap_info = compute_daily_new_cap(
                broad_ma55_broken=bool(daily_state.get("broad_ma55_broken")) or _auc_broken,
                overnight_major_bear=bool(daily_state.get("overnight_major_bear")),
                broad_gap_pct=broad_gap_avg,
                limit_down_cnt=(auc_dt_cnt if auc_dt_cnt >= 0 else 0),
                cash_pct=cash_pct,
            )
            daily_state["daily_new_cap_pct"] = float(cap_info["cap_pct"])
            daily_state["guard_hands"] = bool(cap_info.get("guard_hands", False))
            daily_state["market_regime"] = (
                "DEFENSE" if float(cap_info["cap_pct"]) <= 5.0 else ("CAUTIOUS" if cap_info.get("guard_hands") else "OFFENSE")
            )
            save_daily_state(daily_state)
            prev_amt_map = load_prev_day_amount_yi(
                [h["tx_code"] for h in HOLDINGS] + [w["tx_code"] for w in (watchlist or [])]
            )
            lines = [
                f"### 竞价 · 新开仓参考 ≤{cap_info['cap_pct']:g}%",
                f"- {cap_info['label']}",
                f"- {cap_info['reason']}",
                f"**隔夜美股**：" + (" / ".join(f"{k} {v:+.2f}%" for k, v in us_cache.items()) or "暂无"),
                f"**账户**　持仓 {total_pos:.0f}%　现金 {cash_pct:.0f}%",
                f"**短线情绪**：{auc_sentiment.get('summary_line', '未知') if auc_sentiment.get('available') else '情绪数据暂未就绪（未知）'}",
                "\n### 一、固定持仓 09:30 防守与操作（MA55多周期 + 竞价占昨比）",
            ]
            for h in HOLDINGS:
                code = h["tx_code"]
                q = quotes.get(code)
                if not q or q["open"] <= 0:
                    continue
                pw = pos_weights.get(code, 0.0)
                us_vals = [us_cache[u] for u in h["us_pair"] if u in us_cache]
                us_avg = sum(us_vals) / len(us_vals) if us_vals else 0.0
                gap, traj = q["gap_pct"], describe_auction(auction_snap.get(code, {}), q["gap_pct"])
                auc_r = calc_auction_ratio_pct(q.get("amt_yi"), prev_amt_map.get(code))
                auc_txt = f"｜竞价占昨 {auc_r:.1f}%" if auc_r is not None else ""
                b = trend_baselines.get(code) or wl_trend_map.get(code) or {}
                t_state = b.get("state", "未知")
                allow_pos_t = bool(b.get("allow_pos_t", False))
                scale = (q["prev_close"] / b["close"]) if (b.get("close", 0) > 0) else 0.0
                ma_note = ""
                if scale > 0 and b.get("d_ma55_hfq", 0) > 0:
                    d_ma_live = b["d_ma55_hfq"] * scale
                    m60_ma_live = b["m60_ma55_hfq"] * scale if b.get("m60_ma55_hfq", 0) > 0 else 0.0
                    ma_note = f"｜日MA55 {d_ma_live:.3f} / 60mMA55 {m60_ma_live:.3f}"

                cut_half = max(3.0, round(pw / 2.0))
                cut_third = max(3.0, round(pw / 3.0))
                fresh = current_baseline(b, today_str, prev_td)
                if fresh:
                    lo, hi = live_levels(b, q)
                    ma_note += f"｜{b['structure']['phase']}｜前10日区间 {lo:.3f}～{hi:.3f}"
                    lock_structure(daily_state, code, b, q, opening=True, prev_td=prev_td)
                if blocked(daily_state, code) or gap <= h['stop_pct']:
                    reason = daily_state.get('structure_locks', {}).get(code, '当日跌幅风控')
                    if gap <= h['stop_pct'] and daily_state['holding_state'].get(code) != 'RISK_BLOCK':
                        daily_state['holding_state'][code] = 'RISK_BLOCK'
                        save_daily_state(daily_state)
                    adv = f'{reason}，暂停低吸，核对可卖仓位'
                elif not fresh:
                    adv = '基线时效不足，暂停低吸判断'
                elif rotation and code == rotation.source:
                    adv = f"轮动来源，单独关注 +{rotation.threshold:g}% 观察线及触及后的回落"
                elif rotation and code == rotation.target:
                    adv = "轮动观察，等待盘中均价承接确认"
                elif b['structure']['rebound']:
                    adv = 'B反未确认反转，早盘水下仅作模拟观察，不作补仓依据'
                elif not allow_pos_t:
                    if gap >= h["rev_t_gap"]:
                        adv = f"**{t_state} + 高开 -> 借冲高反T减仓 {cut_third:.0f}%~{cut_half:.0f}%（已屏蔽常规正T）**"
                    else:
                        adv = f"**{t_state} -> 防守观察，暂停普通正T**"
                else:
                    if gap >= h["rev_t_gap"]:
                        adv = f"**高开较多 -> 冲高反T先卖 {cut_third:.0f}% 再低接**"
                    elif us_avg >= 2.0 and 1.0 <= gap < h["rev_t_gap"]:
                        adv = f"**美股催化温和跳空 -> 持现有 {pw:.0f}% 仓观察**"
                    elif gap <= -1.5:
                        adv = "**多头低开 -> 看承接轻仓正T（5%~8%，服从风控）**"
                    else:
                        adv = f"平开/小波动 -> 沿分时均价观察（当前 {pw:.0f}% 仓）"
                lines.extend([
                    f"\n#### {h['name']}　仓位 {pw:.0f}%",
                    f"- 开盘 {q['open']:.3f}（{gap:+.2f}%）",
                    f"- {traj}",
                    f"- MA55　{t_state}",
                    *["- " + x for x in (ma_note + auc_txt).split("｜") if x],
                    f"- 操作　{adv}",
                ])

            lines.append("\n### 二、实盘观察池 09:30 分层作战表（可做 / 只盯 / 放弃）")
            if not watchlist or not wl_fresh:
                lines.append("- 今日空仓观望（0 只新开仓标的）" if wl_fresh else f"- 观察池已过期({wl_reason})，自动锁定空仓")
            else:
                grp_do, grp_watch, grp_drop = [], [], []
                for w in watchlist:
                    code, tag, q = w["tx_code"], w.get("tag", ""), quotes.get(w["tx_code"])
                    tier_lbl = w.get("tier_label", tag)
                    pos_s = w.get("suggested_pos", "建议首仓≤10%")
                    if code in observe_only:
                        daily_state["watch_state"][code] = "WATCH_ONLY"
                        continue
                    state = 'WATCH_ONLY' if blocked(daily_state, code) else evaluate_watch_gate(w, q)
                    final_st = "WATCH_ONLY" if state == "PENDING" else state
                    daily_state["watch_state"][code] = final_st
                    chi_tag = format_chi_badge(code, chi_map)
                    if not q or q["open"] <= 0:
                        grp_watch.append(f"- [只盯] **{w['name']}**{chi_tag}（{tier_lbl}）：未开盘")
                        continue
                    gap, traj = q["gap_pct"], describe_auction(auction_snap.get(code, {}), q["gap_pct"])
                    auc_r = calc_auction_ratio_pct(q.get("amt_yi"), prev_amt_map.get(code))
                    auc_txt = f"｜竞价占昨 {auc_r:.1f}%" if auc_r is not None else ""
                    if cap_info["guard_hands"]:
                        pos_s = f"防守日总额度参考 ≤{cap_info['cap_pct']:g}%"
                    row = "\n".join([
                        f"\n#### {w['name']}{chi_tag}　{gap:+.2f}%",
                        f"- {tier_lbl}",
                        f"- 开盘 {q['open']:.2f}{auc_txt}",
                        f"- {traj}",
                        f"- {pos_s}" if final_st == "ALLOW_BUY" else f"- 状态　{final_st}",
                    ])
                    if final_st == "ALLOW_BUY":
                        grp_do.append(row)
                    elif final_st in ("DROPPED", "CANCELLED", "REJECTED", "SKIP_HIGH", "SKIP_LOW"):
                        grp_drop.append(row)
                    else:
                        grp_watch.append(row)
                if grp_do:
                    lines.append("**【可做】**")
                    lines.extend(grp_do)
                if grp_watch:
                    lines.append("**【只盯】**")
                    lines.extend(grp_watch)
                if grp_drop:
                    lines.append("**【放弃】**")
                    lines.extend(grp_drop)

            sec_rank = sorted(
                [(quotes[sc]["gap_pct"], nm) for sc, nm in SECTORS if sc in quotes and quotes[sc]["open"] > 0],
                reverse=True,
            )
            if sec_rank:
                lines.append("\n### 三、竞价领跑板块\n- " + "、".join(f"{n}({g:+.2f}%)" for g, n in sec_rank[:3]))
            chi_auc = format_chi_auction_block(
                quotes, auction_snap, describe_auction, today_str=today_str, data=chi_data,
                cash_pct=cash_pct, swap_hint=_pick_swap_candidates(quotes, trend_baselines),
            )
            if chi_auc:
                lines.append(chi_auc)
            _mode_lbl = "管住手" if cap_info.get("guard_hands") else "正常"
            if push_wechat(f"09:25竞价作战表｜{_mode_lbl}≤{cap_info['cap_pct']:.0f}% ({today_str[5:]})", "\n".join(lines)):
                daily_state["opening_sent"] = True
                save_daily_state(daily_state)

        if hm < 930:
            time.sleep(10)
            continue

        if rotation and 931 <= hm <= 1450:
            notify_rotation(daily_state, rotation, quotes, datetime.now(BJ_TZ))

        now_ts = time.time()
        sentiment = fetch_market_sentiment(today_str, cache_ttl=180)
        sent_note = ""
        if sentiment.get("available"):
            sent_note = "\n\n#### 短线情绪\n\n" + "\n".join(
                "- " + part for part in sentiment["summary_line"].split("｜") if part
            )
        delta5_map = {code: update_5m_momentum(code, q["pct"], now_ts) for code, q in quotes.items()}

        # 雷达 0：实时能量看板与缩转放脉冲监测（两市总成交 + 创业板/科创综指 + 持仓 + 有效未过期观察池）
        if vol_pulse_tracker is not None and vol_pulse_tracker.alert_engine.config.enabled:
            try:
                _vp_raw_cfg = getattr(cfg, "VOL_PULSE_CONFIG", None) or {}
                _vp_idx_allow = set(_vp_raw_cfg.get("index_symbols") or ("sz399006", "sh000680"))
                _vp_push_obs = bool(_vp_raw_cfg.get("push_stock_observe", False))
                vp_targets = (
                    [(c, n) for c, n, _ in CORE_INDICES if c in _vp_idx_allow]
                    + [(h["tx_code"], h["name"]) for h in HOLDINGS]
                    + ([(w["tx_code"], w["name"]) for w in (watchlist or [])] if wl_fresh else [])
                )
                vol_pulse_tracker.ensure_baselines([s for s, _ in vp_targets], today_str)
                vp_events = vol_pulse_tracker.update_and_evaluate(
                    quotes=quotes,
                    now_dt=now,
                    today_str=today_str,
                    monitored_symbols=vp_targets,
                    now_ts=now_ts,
                )
                mkt_vp = vol_pulse_tracker.latest_metrics.get(MARKET_TOTAL_SYMBOL)
                if vp_events:
                    save_daily_state(daily_state)
                vp_push_events = filter_vol_pulse_events_for_push(
                    vp_events,
                    quotes=quotes,
                    live_trend_state=live_trend_state,
                    wl_trend_map=wl_trend_map,
                    blocked_fn=lambda s: blocked(daily_state, s),
                    push_stock_observe=_vp_push_obs,
                )
                vp_push_keys = {(e["symbol"], e["direction"]) for e in vp_push_events}
                for ev in vp_events:
                    ev_sym = ev["symbol"]
                    ev_q = quotes.get(ev_sym)
                    log_signal(
                        f"VOL_PULSE_{ev['direction']}",
                        ev["symbol"],
                        ev["name"],
                        float(ev_q["price"]) if ev_q else 0.0,
                        float(ev_q["vwap"]) if ev_q else 0.0,
                        float(ev_q["pct"]) if ev_q else 0.0,
                        ev["message"],
                    )
                    if (ev_sym, ev["direction"]) not in vp_push_keys:
                        continue
                    ev_st = live_trend_state.get(ev_sym) or wl_trend_map.get(ev_sym) or {}
                    ev_allow_pos = bool(ev_st.get("allow_pos_t")) if ev_st else None
                    vp_title, vp_body = format_vol_pulse_alert(
                        ev,
                        market_metrics=mkt_vp,
                        quote=ev_q,
                        allow_pos_t=ev_allow_pos,
                        is_blocked=blocked(daily_state, ev_sym),
                    )
                    push_wechat(
                        vp_title,
                        vp_body,
                        meta={
                            "signal_type": f"VOL_PULSE_{ev['direction']}",
                            "symbol": ev["symbol"],
                            "slope": ev["slope"],
                            "window_multiple": ev["window_multiple"],
                            "is_shrink_to_expand": ev["is_shrink_to_expand"],
                        },
                    )
            except Exception as _vp_exc:
                print(f"[{now.strftime('%H:%M:%S')}] 量能脉冲雷达异常（已忽略）: {_vp_exc}", flush=True)

        # 雷达 1：国家队宽基 ETF 盘中放量监测
        nt_radar = evaluate_national_team_radar(quotes, etf_avg20, now)
        if nt_radar.get("triggered"):
            push_with_cooldown(
                daily_state,
                "nt_etf_surge",
                f"【大资金托底雷达】宽基放量 {nt_radar['pool_mult']:.2f}倍",
                f"{nt_radar['summary']}\n大白话：几只核心宽基ETF加起来比平时同一时间多成交了超过一半，说明大资金在真金白银托底，可作安全垫参考。{sent_note}",
                cooldown=2400,
            )

        # 雷达 2：财联社盘中实时快讯与重大利空/利好解读（已停用金十数据推送，消除外汇噪音与误判）
        if now_ts - last_news_poll >= 60:
            last_news_poll = now_ts
            all_news_hits = []
            new_cls_id, cls_hits = fetch_cls_keyword_news(int(daily_state.get("cls_last_id", 0)))
            if new_cls_id != daily_state.get("cls_last_id", 0):
                daily_state["cls_last_id"] = new_cls_id
                save_daily_state(daily_state)
            all_news_hits.extend(cls_hits)
            if all_news_hits:
                if record_major_news(daily_state, all_news_hits):
                    save_daily_state(daily_state)
                has_bear = any((h.get("impact") or {}).get("level") == "BEARISH" for h in all_news_hits)
                has_bull = any((h.get("impact") or {}).get("level") == "BULLISH" for h in all_news_hits)
                n_title = (
                    f"【重大利空快讯】命中 {len(all_news_hits)} 条"
                    if has_bear else (f"【重大利好快讯】命中 {len(all_news_hits)} 条" if has_bull else f"【财联社快报】命中 {len(all_news_hits)} 条")
                )
                rows = []
                for h in all_news_hits[:4]:
                    imp = h.get("impact") or {}
                    tag = imp.get("tag") or f"（{'/'.join(h.get('keywords') or [])}）"
                    adv = f"\n  - 解读：{imp['advice']}" if imp.get("advice") else ""
                    rows.append(f"#### {tag}\n\n{h.get('source', '快讯')}　{h['time']}\n\n{h['text']}{adv}")
                push_wechat(n_title, "\n\n".join(rows))

        # 雷达 3：狼大 NGA 盘中发言监控（每 60 秒轮询，自动维护访客 Cookie，免弹窗零配置）
        if now_ts - last_nga_poll >= 60:
            last_nga_poll = now_ts
            try:
                poll_wolf_updates(push_fn=push_wechat)
            except Exception as _nga_exc:
                print(f"[{now.strftime('%H:%M:%S')}] NGA 狼楼轮询异常（已忽略不阻塞行情）: {_nga_exc}", flush=True)

        # 雷达 4：全市场行业+概念板块异动雷达（每 3 分钟轮询，两层输出防追高）
        if 935 <= hm <= 1455 and (now_ts - last_sec_poll >= 180):
            last_sec_poll = now_ts
            try:
                top_boards = fetch_top_sectors(pz=25)
                sec_hits = detect_sector_anomalies(top_boards, sec_prev_pct)
                for b in top_boards:
                    sec_prev_pct[b['code']] = b['pct']
                for b in sec_hits[:2]:
                    s_key = f"sector_radar_{b['code']}"
                    if not is_cooldown_ready(daily_state, s_key, cooldown=2700):
                        continue
                    cons = fetch_board_constituents(b['code'], pz=30)
                    bench, picks = pick_board_leaders(cons, low_pos_ma55_map, max_picks=2)
                    s_title, s_body = format_sector_alert(b, bench, picks, sent_note)
                    if push_with_cooldown(daily_state, s_key, s_title, s_body, cooldown=2700):
                        log_signal('SECTOR_ANOMALY', b['code'], b['name'], b['pct'], 0.0, b['pct'], f"急拉{b['delta']:+.2f}%")
            except Exception as _sec_exc:
                print(f"[{now.strftime('%H:%M:%S')}] 板块异动雷达异常（已忽略）: {_sec_exc}", flush=True)

        # 雷达 5：全市场动态强势股雷达（弱市逆势核心 + 5m急拉点火 + 连板风向标，不写死固定票池）
        if 935 <= hm <= 1455 and (now_ts - last_global_poll >= 180):
            last_global_poll = now_ts
            try:
                _mkt_weak = (daily_state.get("market_regime") in ("DEFENSE", "CAUTIOUS")) or is_broad_market_broken(daily_state)[0]
                _seen_g = set(daily_state.setdefault("global_radar_seen", []))
                _hold_set = {h["tx_code"] for h in HOLDINGS}
                rank_snap = fetch_market_rank_snapshot(pz_gain=80, pz_speed=50)
                g_sigs = detect_global_strong_signals(
                    rank_snap,
                    market_weak=_mkt_weak,
                    seen_codes=_seen_g,
                    exclude_codes=_hold_set,
                    max_counter=3,
                    max_ignition=3,
                )
                g_alert = format_global_strong_alert(g_sigs, market_weak=_mkt_weak, sent_note=sent_note)
                if g_alert and push_with_cooldown(daily_state, "global_strong_radar", g_alert[0], g_alert[1], cooldown=600):
                    new_codes = [s["code"] for s in (g_sigs["counter_trend"] + g_sigs["ignition"])]
                    daily_state["global_radar_seen"] = sorted(_seen_g | set(new_codes))
                    save_daily_state(daily_state)
                    for s in (g_sigs["counter_trend"] + g_sigs["ignition"]):
                        log_signal("GLOBAL_STRONG", s["tx_code"], s["name"], s["price"], s["vwap"], s["pct"], f"额{s['amt_yi']:.1f}亿|5m{s['speed_5m']:+.2f}%")
            except Exception as _g_exc:
                print(f"[{now.strftime('%H:%M:%S')}] 全局强势股雷达异常（已忽略）: {_g_exc}", flush=True)

        if 945 <= hm <= 1445 and (now_ts - last_lbc_poll >= 2700):
            last_lbc_poll = now_ts
            try:
                lbc_leaders = fetch_lbc_benchmark_leaders(date_ymd=today_str.replace("-", ""), min_lbc=2, max_items=5)
                lbc_alert = format_lbc_benchmark_alert(lbc_leaders, sent_note=sent_note)
                if lbc_alert and push_with_cooldown(daily_state, "global_lbc_benchmark", lbc_alert[0], lbc_alert[1], cooldown=2700):
                    log_signal("GLOBAL_LBC", lbc_leaders[0]["code"], lbc_leaders[0]["name"], 0.0, 0.0, 0.0, f"{lbc_leaders[0]['lbc']}板|共{len(lbc_leaders)}只")
            except Exception as _lbc_exc:
                print(f"[{now.strftime('%H:%M:%S')}] 连板风向标雷达异常（已忽略）: {_lbc_exc}", flush=True)

        # 盘中 60m / 15m MA55 节点推演与趋势切换预警
        is_60m_bar = (hm in BAR60_CLOSE_HM) and (hm not in daily_state["checked_60m"])
        is_15m_bar = (hm in BAR15_CLOSE_HM) and (hm not in daily_state["checked_15m"])
        if is_60m_bar or is_15m_bar:
            for code, b in trend_baselines.items():
                q = quotes.get(code)
                st = live_trend_state.get(code)
                if not q or not st or b.get("close", 0) <= 0:
                    continue
                scale = q["prev_close"] / b["close"]
                d_ma_live = b["d_ma55_hfq"] * scale if b.get("d_ma55_hfq", 0) > 0 else 0.0
                d_ok_now = (q["price"] > d_ma_live) if d_ma_live > 0 else False

                m60_ma_live, m60_up = calc_live_ma55(st["m60_closes"], scale, q["price"])
                m15_ma_live, m15_up = calc_live_ma55(st["m15_closes"], scale, q["price"])
                m60_ok_now = bool(m60_ma_live > 0 and q["price"] > m60_ma_live and m60_up)
                m15_ok_now = bool(m15_ma_live > 0 and q["price"] > m15_ma_live and m15_up)

                if is_60m_bar and m60_ma_live > 0:
                    st["m60_closes"].append(q["price"] / scale)
                if is_15m_bar and m15_ma_live > 0:
                    st["m15_closes"].append(q["price"] / scale)

                prev_d = st["d_sig"]
                should_break, reason, prev_state, new_state = evaluate_ma55_break_transition(
                    st,
                    d_ok_now=d_ok_now,
                    m60_ok_now=m60_ok_now,
                    m15_ok_now=m15_ok_now,
                    is_60m_bar=is_60m_bar,
                    price=q["price"],
                    m60_ma_live=m60_ma_live,
                    d_ma_live=d_ma_live,
                )
                new_d = st["d_sig"]

                pw = pos_weights.get(code, 0.0)
                if should_break:
                    if code in BROAD_INDEX_CODES:
                        daily_state["broad_ma55_broken"] = True
                        save_daily_state(daily_state)
                    _h_match = next((x for x in HOLDINGS if x.get("tx_code") == code), None)
                    _ma_t1_locked, _ma_sellable = is_holding_t1_locked(code, today_str, _h_match)
                    if _ma_t1_locked and pw > 0:
                        cut_txt = "【T+1锁定】今日新开可卖0股，不可卖出，严禁低吸补仓，等次日开盘处理"
                    else:
                        _ma_lot = _format_live_lot_hint(code, q["price"], "sell", 0.5, sellable_shares=_ma_sellable) if pw > 0 else ""
                        cut_txt = f"建议立即减仓 {max(5.0, round(pw/2.0)):.0f}%（约当前 {pw:.0f}% 持仓的一半）{_ma_lot}" if pw > 0 else "观察防守"
                    if push_with_cooldown(
                        daily_state, f"ma55_break_{code}",
                        f"【MA55破位防守】{b['name']} {q['pct']:+.2f}%",
                        f"现价 **{q['price']:.3f}**，触发 **{reason}**（日MA55 {d_ma_live:.3f}｜60mMA55 {m60_ma_live:.3f}）。\n"
                        f"状态：`{prev_state}` -> **`{new_state}`**｜**仓位建议**：{cut_txt}。{sent_note}",
                        cooldown=3600,
                    ):
                        log_signal("MA55_BREAK", code, b["name"], q["price"], q["vwap"], q["pct"], reason)
                elif prev_d != "HOLD" and new_d == "HOLD" and not blocked(daily_state, code):
                    if code in BROAD_INDEX_CODES and all(
                        live_trend_state.get(bc, {}).get("d_sig") == "HOLD"
                        for bc in BROAD_INDEX_CODES if bc in live_trend_state
                    ):
                        daily_state["broad_ma55_broken"] = False
                        save_daily_state(daily_state)
                    add_txt = f"当前 {pw:.0f}% 仓可恢复持股/5%~8%滚动做T" if pw > 0 else "可按波段计划观察"
                    if push_with_cooldown(
                        daily_state, f"ma55_res_{code}",
                        f"【MA55多周期共振】{b['name']} {q['pct']:+.2f}%",
                        f"现价 **{q['price']:.3f}**，日({d_ma_live:.3f}) + 60m({m60_ma_live:.3f}) + 15m({m15_ma_live:.3f}) 三级均线全部多头。\n"
                        f"状态：`{prev_state}` -> **`{new_state}`**｜**仓位建议**：{add_txt}。{sent_note}",
                        cooldown=3600,
                    ):
                        log_signal("MA55_RESONANCE", code, b["name"], q["price"], q["vwap"], q["pct"], f"{prev_state}->{new_state}")

            if is_60m_bar:
                daily_state["checked_60m"].append(hm)
            if is_15m_bar:
                daily_state["checked_15m"].append(hm)
            save_daily_state(daily_state)

        # 盘中动态市场状态升级/降级检查（应对 11/4、11/27 政策/放量转折日或盘中突发退潮）
        if 940 <= hm <= 1450:
            _has_bull_news = any(
                isinstance(x, dict) and x.get("level") == "BULLISH"
                for x in (daily_state.get("major_news_log") or [])
            )
            _new_reg, _prev_reg, _new_cap, _reg_reason = evaluate_intraday_market_regime(
                daily_state,
                quotes=quotes,
                live_trend_state=live_trend_state,
                trend_baselines=trend_baselines,
                sentiment=sentiment,
                nt_radar=nt_radar,
                today_str=today_str,
                prev_td=prev_td,
                cash_pct=cash_pct,
                has_major_bull_news=_has_bull_news,
            )
            if _new_reg != _prev_reg and _reg_reason:
                _rank = {"DEFENSE": 0, "CAUTIOUS": 1, "OFFENSE": 2}
                _is_up = _rank.get(_new_reg, 0) > _rank.get(_prev_reg, 0)
                _reg_key = f"market_regime_{'up' if _is_up else 'down'}_{_new_reg}"
                # 状态更新与消息冷却彻底解耦：行情真实变好/变差立即切换状态并即时推送（不吞掉真实切换）
                daily_state["market_regime"] = _new_reg
                daily_state["daily_new_cap_pct"] = float(_new_cap)
                daily_state["guard_hands"] = (_new_reg != "OFFENSE")
                daily_state["broad_ma55_broken"] = (_new_reg == "DEFENSE")
                save_daily_state(daily_state)
                _act_lbl = "市场状态升级" if _is_up else "市场状态降级"
                push_wechat(
                    f"【{_act_lbl}】{_prev_reg}→{_new_reg}（参考≤{_new_cap:.0f}%）",
                    f"**状态切换**：`{_prev_reg}` → **`{_new_reg}`**（盘中参考新开上限调整为 **≤{_new_cap:.0f}%**）\n"
                    f"**触发依据**：{_reg_reason}。\n"
                    f"**盘面快照**：{nt_radar.get('summary', '')}｜{sentiment.get('summary_line', '')}",
                    meta={
                        "signal_type": "MARKET_REGIME_CHANGE",
                        "prev_regime": _prev_reg,
                        "market_regime": _new_reg,
                        "cap_pct": _new_cap,
                        "reason": _reg_reason,
                    },
                )
                mark_alert_sent(daily_state, _reg_key)
                log_signal("REGIME_" + _new_reg, "sh000001", "市场状态", 0.0, 0.0, 0.0, _reg_reason)

        # 固定节点 2：11:30 午间复盘
        if 1129 <= hm <= 1131 and (not daily_state.get("midday_sent")):
            h_lines = []
            for h in HOLDINGS:
                code = h["tx_code"]
                q = quotes.get(code)
                if not q:
                    continue
                st = live_trend_state.get(code) or wl_trend_map.get(code) or {}
                pw = pos_weights.get(code, 0.0)
                risk_tag = '｜当日风控锁定' if blocked(daily_state, code) else ''
                h_lines.extend([
                    f"\n#### {h['name']}　{q['pct']:+.2f}%",
                    f"- 现价 {q['price']:.3f}　仓位 {pw:.0f}%",
                    f"- 均价偏离 {q['vwap_dev']:+.2f}%",
                    f"- MA55　{st.get('state', '未知')}",
                ])
                if risk_tag:
                    h_lines.append("- **当日风控锁定**")
            vp_mid_block = format_vol_pulse_summary_block(
                vol_pulse_tracker.latest_metrics.get(MARKET_TOTAL_SYMBOL) if vol_pulse_tracker else None
            )
            body = "\n".join([
                *([vp_mid_block, ""] if vp_mid_block else []),
                f"**宽基 ETF 量能**　{nt_radar['summary']}",
                f"**短线情绪**：{sentiment['summary_line']}",
                "\n### 固定持仓午盘体检",
                "\n".join(h_lines),
            ])
            if push_wechat(f"11:30 午间持仓复盘 · {today_str[5:]}", body):
                daily_state["midday_sent"] = True
                save_daily_state(daily_state)

        # 固定节点 3：14:40 尾盘隔夜持仓风控评估
        if 1438 <= hm <= 1452 and (not daily_state.get("preclose_sent")):
            h_lines = []
            for h in HOLDINGS:
                code = h["tx_code"]
                q = quotes.get(code)
                if not q:
                    continue
                st = live_trend_state.get(code) or wl_trend_map.get(code) or {}
                pw = pos_weights.get(code, 0.0)
                t_state = st.get("state", "未知")
                risk_tag = "【今日已触发风控锁定】" if blocked(daily_state, code) else ""
                adv = '风控锁定，暂停低吸并核对风险' if risk_tag else (
                    f"防守减仓 {max(5.0, round(pw/3.0)):.0f}%"
                    if (not st.get("allow_pos_t", False) and q["pct"] < 0)
                    else "按现仓持有/收盘等日线确认"
                )
                h_lines.extend([
                    f"\n#### {h['name']}　{q['pct']:+.2f}%",
                    f"- 现价 {q['price']:.3f}　仓位 {pw:.0f}%",
                    f"- MA55　{t_state}",
                    f"- 尾盘　**{adv}**",
                ])
            vp_close_block = format_vol_pulse_summary_block(
                vol_pulse_tracker.latest_metrics.get(MARKET_TOTAL_SYMBOL) if vol_pulse_tracker else None
            )
            body = "\n".join([
                *([vp_close_block, ""] if vp_close_block else []),
                f"**账户总仓位**：约 **{total_pos:.0f}%** / 现金约 **{cash_pct:.0f}%**",
                f"**宽基 ETF 量能**　{nt_radar['summary']}",
                f"**短线情绪**：{sentiment['summary_line']}",
                "\n### 14:40 尾盘风险",
                "\n".join(h_lines),
                "\n".join(
                    f"- **观察池尾盘确认 · {w['name']}**：现价 {quotes[w['tx_code']]['price']:.2f}（{quotes[w['tx_code']]['pct']:+.2f}%）｜日内低点 {quotes[w['tx_code']]['low']:.2f}（{'守住防守线' if quotes[w['tx_code']]['price'] >= quotes[w['tx_code']]['low'] * 1.003 else '逼近日低慎买'}）"
                    for w in watchlist if w["tx_code"] in quotes and daily_state["watch_state"].get(w["tx_code"]) == "ALLOW_BUY"
                ),
            ])
            if push_wechat(f"14:40 尾盘风险与隔夜持仓 · {today_str[5:]}", body):
                daily_state["preclose_sent"] = True
                save_daily_state(daily_state)

        # 板块脉冲监控
        sec_status, hot_moves = [], []
        for sc, nm in SECTORS:
            sq = quotes.get(sc)
            if not sq:
                continue
            d5 = delta5_map.get(sc, 0.0)
            sec_status.append((sq["pct"], d5, nm))
            if d5 >= 0.85 and sq["vwap_valid"] and sq["vwap_dev"] >= 0.45 and sq["pct"] >= 0.8:
                hot_moves.append((d5, nm, sq["pct"]))
        if hot_moves:
            sec_status.sort(reverse=True)
            hot_moves.sort(reverse=True)
            push_with_cooldown(
                daily_state, "sector_pulse",
                f"【板块脉冲】{hot_moves[0][1]} {hot_moves[0][2]:+.2f}%",
                f"5分钟急拉：{'；'.join(f'**{n}**({d:+.2f}%)' for d, n, _ in hot_moves[:3])}\n\n"
                f"领涨：{'、'.join(f'{n}({p:+.2f}%)' for p, _, n in sec_status[:3])}{sent_note}",
                cooldown=1200,
            )

        # 固定持仓风控 + 两级权限做T（必带具体仓位建议；严格遵守 A 股 T+1 约束）
        try:
            import config as _cfg_live
            _pos_shares_live = getattr(_cfg_live, "POSITION_SHARES", None) or {}
        except Exception:
            _pos_shares_live = {}
        try:
            from aaa_core.position_history import get_sellable_shares as _get_sellable_shares
        except Exception:
            _get_sellable_shares = None
        for h in HOLDINGS:
            code, name, q = h["tx_code"], h["name"], quotes.get(h["tx_code"])
            if not q:
                continue
            pw = pos_weights.get(code, 0.0)
            st = live_trend_state.get(code) or wl_trend_map.get(code) or {}
            t_state = st.get("state", "未知")
            cfg_sh = int(_pos_shares_live.get(code, 0))
            sellable_sh = (
                _get_sellable_shares(code, today_str, config_shares=cfg_sh, opened_date=h.get("opened_date"))
                if _get_sellable_shares is not None
                else (0 if str(h.get("opened_date") or "").strip() == today_str else cfg_sh)
            )
            t1_locked = (sellable_sh <= 0) and (cfg_sh > 0 or str(h.get("opened_date") or "").strip() == today_str)
            allow_pos_t = (bool(st.get('allow_pos_t')) and (not t1_locked) and not blocked(daily_state, code)
                           and current_baseline(trend_baselines.get(code, {}), today_str, prev_td))

            if q["pct"] <= h["stop_pct"]:
                daily_state["holding_state"][code] = "RISK_BLOCK"
                save_daily_state(daily_state)
                if t1_locked:
                    if should_push_risk_stop(daily_state, code, q["pct"]) and push_with_cooldown(
                        daily_state, f"hold_{code}_stop_t1",
                        f"【T+1锁定观察】{name} {q['pct']:+.2f}%",
                        f"现价 **{q['price']:.3f}**，触及当日风控线 {h['stop_pct']}%，但该标的为**当日新开仓（T+1锁定，可卖底仓为0）**。\n"
                        f"**纪律提醒**：今日不可卖出，**严禁低吸补仓**，等待次日开盘再按风控计划处理。{sent_note}",
                    ):
                        daily_state.setdefault("last_risk_stop_pct", {})[code] = float(q["pct"])
                        save_daily_state(daily_state)
                        log_signal("RISK_STOP_T1_LOCKED", code, name, q["price"], q["vwap"], q["pct"], f"T+1锁定|跌破{h['stop_pct']}%")
                    continue
                cut_amt = max(5.0, round(pw / 2.0))
                _rs_lot = _format_live_lot_hint(code, q["price"], "sell", 0.5, sellable_shares=sellable_sh)
                if should_push_risk_stop(daily_state, code, q["pct"]) and push_with_cooldown(
                    daily_state, f"hold_{code}_stop",
                    f"【持仓风控·卖出预警】{name} {q['pct']:+.2f}%",
                    f"现价 **{q['price']:.3f}**（当前约 **{pw:.0f}%** 仓｜MA55：`{t_state}`），跌破当日风控线 {h['stop_pct']}%。\n"
                    f"**仓位建议**：已锁定当日 **RISK_BLOCK**（停止低吸），建议果断减仓 **{cut_amt:.0f}%**（约一半持仓）{_rs_lot}保护本金。{sent_note}",
                ):
                    daily_state.setdefault("last_risk_stop_pct", {})[code] = float(q["pct"])
                    save_daily_state(daily_state)
                    log_signal("RISK_STOP", code, name, q["price"], q["vwap"], q["pct"], f"跌破{h['stop_pct']}%|{t_state}")
                continue

            if (t1_locked or daily_state["holding_state"].get(code) == "RISK_BLOCK" or not q["vwap_valid"]
                    or q["price"] <= 0 or q["vwap"] <= 0 or quote_tick(q, sampled_at) is None):
                continue

            is_etf_h = code.startswith(("sh5", "sz1"))
            h_base = trend_baselines.get(code, {})
            h_scale = (q["prev_close"] / h_base["close"]) if (h_base.get("close", 0) > 0 and q.get("prev_close", 0) > 0) else 1.0
            m60_ma55 = float(st.get("ma55_60m") or 0.0) or (float(h_base.get("m60_ma55_hfq") or 0.0) * h_scale)
            d_ma55 = float(st.get("ma55_d") or 0.0) or (float(h_base.get("d_ma55_hfq") or 0.0) * h_scale)
            raw_hi10 = float((h_base.get("structure") or {}).get("upper") or h_base.get("hi10") or 0.0)
            hi10 = raw_hi10 * h_scale if raw_hi10 > 0 else 0.0
            d5_h = float(delta5_map.get(code, 0.0))
            t_rec = t_alerts.active_buy(daily_state, code)
            if t_rec:
                entry_p = float(t_rec["price"])
                peak_p = max(float(t_rec.get("peak", entry_p)), float(q["price"]))
                previous_peak = t_rec.get("peak")
                above_before = t_rec.get("seen_above_vwap", False)
                if peak_p > float(t_rec.get("peak", 0.0)):
                    t_rec["peak"] = peak_p
                if q["price"] >= q["vwap"]:
                    t_rec["seen_above_vwap"] = True
                if peak_p != previous_peak or above_before != t_rec.get("seen_above_vwap", False):
                    save_daily_state(daily_state)
                gain_t = (q["price"] / entry_p - 1.0) * 100.0
                pullback_from_peak = (1.0 - q["price"] / peak_p) * 100.0 if peak_p > 0 else 0.0
                mkt_strong = (int(sentiment.get("zt_count", 0)) >= 60 and int(sentiment.get("dt_count", 0)) <= 5) or (float(nt_radar.get("pool_mult", 0.0)) >= 1.3)
                pb_limit = (0.70 if is_etf_h else 1.20) if mkt_strong else (0.45 if is_etf_h else 0.70)
                res_levels = [(v, lbl) for v, lbl in ((m60_ma55, "60m MA55"), (d_ma55, "日MA55"), (hi10, "10日高点")) if v > entry_p]
                near_res = next((lbl for v, lbl in res_levels if peak_p >= v * 0.994), "")
                exit_reason = ""
                if gain_t > 0.3:
                    if near_res and (d5_h <= -0.25 or pullback_from_peak >= (0.35 if is_etf_h else 0.55)):
                        exit_reason = f"冲高触及{near_res}压力后动能转弱（自高点{peak_p:.3f}回落{pullback_from_peak:.2f}%，5m{d5_h:+.2f}%）"
                    elif t_rec.get("seen_above_vwap") and (q["price"] < q["vwap"]) and (d5_h <= -0.20):
                        exit_reason = f"冲高后跌破分时均价({q['vwap']:.3f})，分时承接转弱"
                    elif (pullback_from_peak >= pb_limit) and (d5_h <= -0.35):
                        mkt_lbl = "今日盘面偏强，已放宽回撤容忍度" if mkt_strong else "今日盘面偏弱，收紧回撤保护"
                        exit_reason = f"自高点{peak_p:.3f}回落{pullback_from_peak:.2f}%且5m转负({d5_h:+.2f}%)（{mkt_lbl}）"
                    elif hm >= 1445:
                        exit_reason = f"尾盘全程强势未现滞涨（当前浮盈{gain_t:+.2f}%），可择机兑现正T或留作底仓"
                if exit_reason:
                    title_t = f"【正T尾盘决策】{name} {q['pct']:+.2f}%" if hm >= 1445 else f"【正T滞涨兑现】{name} {q['pct']:+.2f}%"
                    if push_wechat(
                        title_t,
                        f"日内低吸参考 {entry_p:.3f} -> 最高 {peak_p:.3f} -> 现价 **{q['price']:.3f}**（该笔正T浮盈 **{gain_t:+.2f}%**）。\n"
                        f"**触发依据**：{exit_reason}。{sent_note}",
                    ):
                        t_rec["sent_exit"] = True
                        save_daily_state(daily_state)
                        log_signal("POS_T_EXIT", code, name, q["price"], q["vwap"], q["pct"], f"入{entry_p:.3f}|高{peak_p:.3f}|盈{gain_t:+.2f}%")
                    continue

            normal_dip = (allow_pos_t and not is_broad_market_broken(daily_state)[0]
                          and q["vwap_dev"] <= h["pos_t_vwap"] and q["pct"] <= -1.5)
            if notify_t_followup(
                daily_state, h, q, hm, d5_h, pw=pw, sent_note=sent_note,
                dip=normal_dip or code in deferred_dips,
                can_watch_buy=(pw > 0 and cash_pct > 0 and hm <= 1445
                               and current_baseline(h_base, today_str, prev_td)),
            ):
                continue

            eff_rev_vwap = min(h["rev_t_vwap"], 1.6) if (not allow_pos_t and not is_etf_h) else h["rev_t_vwap"]
            suppress_rev_t_breakout = should_suppress_rev_t_for_breakout(daily_state, code, allow_pos_t)
            hit_vwap_rev = (not suppress_rev_t_breakout) and (
                ((q["vwap_dev"] >= eff_rev_vwap) and (q["pct"] >= (1.2 if is_etf_h else 2.0))) or (
                    (not allow_pos_t) and (not is_etf_h) and (q["pct"] >= 3.0) and (d5_h <= -0.25)
                )
            )
            hit_m60_resist = (
                (not allow_pos_t) and (hm >= 940) and (m60_ma55 > 0)
                and (q["prev_close"] < m60_ma55 * 0.998)
                and (q["price"] >= m60_ma55 * 0.995)
                and (q["pct"] >= (0.8 if is_etf_h else 1.5))
            )
            if hit_vwap_rev or hit_m60_resist:
                sell_pct = max(3.0, round(pw / (2.0 if not allow_pos_t else 3.0)))
                reason_txt = (
                    f"反抽触及60m MA55强压力({m60_ma55:.3f})"
                    if hit_m60_resist
                    else f"高于分时均价 {q['vwap']:.3f} 达 {q['vwap_dev']:+.2f}%"
                )
                rev_ratio = 0.5 if not allow_pos_t else (1.0 / 3.0)
                lot_txt = _format_live_lot_hint(code, q["price"], "sell", rev_ratio, sellable_shares=sellable_sh)
                def_hint = (
                    f"当前处于 `{t_state}`，借反抽果断反T/减仓 **{sell_pct:.0f}%**（约现有 {pw:.0f}% 仓的一半）{lot_txt}，不急着接回。"
                    if not allow_pos_t
                    else f"建议先高抛 **{sell_pct:.0f}%**（约现有 {pw:.0f}% 仓的 1/3）{lot_txt}，接回另看价差和企稳。"
                )
                notify_t_sell(daily_state, h, q, hm, d5_h, reason=reason_txt, advice=def_hint,
                              pct=sell_pct, sent_note=sent_note)

            elif (normal_dip and not t_rec and not t_alerts.active_sell(daily_state, code)
                  and is_cooldown_ready(daily_state, f"hold_{code}_pos_t", t_alerts.COOLDOWN)):
                buy_pct = min(8.0, max(5.0, round(pw / 4.0)))
                lot_txt = _format_live_lot_hint(code, q["price"], "buy", 1.0 / 3.0, buy_pct)
                if push_wechat(
                    f"【正T低吸·买{buy_pct:.0f}%】{name} {q['pct']:+.2f}%",
                    f"现价 **{q['price']:.3f}**（当前 {pw:.0f}% 仓｜MA55：`{t_state}`），低于均价 {q['vwap']:.3f} 达 **{q['vwap_dev']:+.2f}%**。\n"
                    f"**仓位建议**：趋势多头支持正T，建议低吸 **{buy_pct:.0f}%** 总资金{lot_txt}，后续按压力位+分时量价滞涨动态提示兑现。{sent_note}",
                ):
                    t_alerts.start_buy(daily_state, code, float(q["price"]), time.time(), buy_pct)
                    save_daily_state(daily_state)
                    log_signal("POS_T_BUY", code, name, q["price"], q["vwap"], q["pct"], f"VWAP{q['vwap_dev']:+.2f}%|买{buy_pct:.0f}%")

        # 实盘观察池分类买点监控（仅在观察池未过期时执行，必带仓位建议）
        if wl_fresh and hm <= 1445:
            for w in watchlist:
                code, name = w["tx_code"], w["name"]
                if code in observe_only:
                    continue
                tag, tier = w.get("tag", ""), w.get("tier", "")
                tier_lbl = w.get("tier_label", tag)
                pos_s = w.get("suggested_pos", "建议首仓≤10%")
                q = quotes.get(code)
                if blocked(daily_state, code):
                    continue
                if code not in daily_state["watch_state"]:
                    st_gate = evaluate_watch_gate(w, q, sentiment)
                    if st_gate != "PENDING":
                        daily_state["watch_state"][code] = st_gate
                        save_daily_state(daily_state)
                        print(f"[{now.strftime('%H:%M:%S')}] 补评准入 {name}({tier_lbl}): open_gap={q['gap_pct']:+.2f}% -> {st_gate}", flush=True)
                if daily_state["watch_state"].get(code, "PENDING") != "ALLOW_BUY":
                    continue
                if not q or not q["vwap_valid"]:
                    continue

                is_dragon = tier in ("DRAGON_2B", "DRAGON_1B", "CLEAN_FIRST_BOARD") or ("擒龙" in tag)
                if is_dragon and sentiment.get("available") and not sentiment.get("relay_friendly"):
                    continue

                d5 = delta5_map.get(code, 0.0)
                prefix = "擒龙买点" if is_dragon else "波段买点"
                pb_key = f"buy_{code}_pullback"
                bk_key = f"buy_{code}_breakout"
                daily_cap = float(daily_state.get("daily_new_cap_pct", 20.0))
                guard_hands = bool(daily_state.get("guard_hands", False)) or is_broad_market_broken(daily_state)[0]
                alloc_used = float(daily_state.get("allocated_cash_pct", 0.0))
                rem_cash = max(0.0, min(cash_pct - alloc_used, daily_cap - alloc_used))
                eff_step = min(5.0, daily_cap) if guard_hands else (5.0 if is_dragon else min(10.0, daily_cap))
                eff_step = max(0.0, min(eff_step, rem_cash)) if rem_cash >= 3.0 else 0.0
                swap_hint_wl = _pick_swap_candidates(quotes, trend_baselines)
                swap_tail = f"（{swap_hint_wl}）" if swap_hint_wl else ""
                quota_full = rem_cash < 3.0
                if quota_full:
                    budget_note = (
                        f"观察或换仓，已达参考上限 {daily_cap:.0f}%\n"
                        "- 暂不增加模拟额度，转强后再评估换仓。"
                    )
                else:
                    mode = "防守参考" if guard_hands else "参考"
                    budget_note = (
                        f"{mode} ≤{eff_step:.0f}%\n"
                        f"- 参考余量 {rem_cash:.0f}%　上限 {daily_cap:.0f}%\n"
                        "- 浮亏超 8% 禁加仓，12% 止血参考"
                    )
                if guard_hands or quota_full:
                    budget_note += "\n- 转强时可评估卖弱换强" + swap_tail
                pb_title_act = "观察/换仓" if quota_full else "低吸买入"
                bk_title_act = "观察/换仓" if quota_full else "点火买入"
                _wl_defense_block = (daily_state.get("market_regime") == "DEFENSE") or is_broad_market_broken(daily_state)[0]
                if (not _wl_defense_block) and (-1.5 <= q["pct"] <= 3.8) and (-0.5 <= q["vwap_dev"] <= 0.6) and (q["price"] > q["low"] * 1.005) and (hm >= 940):
                    if price_moved_enough(daily_state, pb_key, q["price"], 1.5) and push_with_cooldown(
                        daily_state, pb_key,
                        f"【{prefix}·{pb_title_act}】{name}{format_chi_badge(code, chi_map)} {q['pct']:+.2f}%",
                        f"{tier_lbl}（{tag}）｜现价 **{q['price']:.2f}**，回踩均价 {q['vwap']:.2f} 企稳，低点 {q['low']:.2f} 防守。\n"
                        f"{(format_chi_detail(code, chi_map) + chr(10)) if code in chi_map else ''}"
                        f"**仓位建议**：{budget_note}。{sent_note}",
                        cooldown=1800,
                    ):
                        mark_alert_price(daily_state, pb_key, q["price"])
                        if (not quota_full) and eff_step > 0:
                            daily_state["allocated_cash_pct"] = min(daily_cap, alloc_used + eff_step)
                        save_daily_state(daily_state)
                        log_signal("OPEN_PULLBACK", code, name, q["price"], q["vwap"], q["pct"], f"{tier_lbl}|step={eff_step:.0f}%")
                elif (hm >= 940) and (2.0 <= q["pct"] <= 4.5) and (0.8 <= q["vwap_dev"] <= 2.2) and (d5 >= 1.2):
                    if price_moved_enough(daily_state, bk_key, q["price"], 1.5) and push_with_cooldown(
                        daily_state, bk_key,
                        f"【{prefix}·{bk_title_act}】{name}{format_chi_badge(code, chi_map)} {q['pct']:+.2f}%",
                        f"{tier_lbl}（{tag}）｜5分钟急拉 **{d5:+.2f}%**，站稳均价 {q['vwap']:.2f}，防守看均价。\n"
                        f"{(format_chi_detail(code, chi_map) + chr(10)) if code in chi_map else ''}"
                        f"**仓位建议**：{budget_note}。{sent_note}",
                        cooldown=1800,
                    ):
                        mark_alert_price(daily_state, bk_key, q["price"])
                        if (not quota_full) and eff_step > 0:
                            daily_state["allocated_cash_pct"] = min(daily_cap, alloc_used + eff_step)
                        save_daily_state(daily_state)
                        log_signal("OPEN_BREAKOUT", code, name, q["price"], q["vwap"], q["pct"], f"{tier_lbl}|step={eff_step:.0f}%")

        # 池哥哥核心池盘中确定性买点与异动监控（确认启动/承接即提示买入，允许卖弱换强）
        if 940 <= hm <= 1445 and chi_stocks:
            wl_codes = {w["tx_code"] for w in watchlist}
            hold_codes = {h["tx_code"] for h in HOLDINGS}
            swap_hint = _pick_swap_candidates(quotes, trend_baselines)
            rem_cash_chi = max(0.0, cash_pct - float(daily_state.get("allocated_cash_pct", 0.0)))
            _chi_defense_block = (daily_state.get("market_regime") == "DEFENSE") or is_broad_market_broken(daily_state)[0]
            for cs in chi_stocks:
                code, name = cs["tx_code"], cs["name"]
                if code in observe_only:
                    continue
                # 轮动标的单独观察，避免普通池在兑现与等承接阶段同时提示买入。
                if rotation and code in (rotation.source, rotation.target):
                    continue
                if code in wl_codes or code in hold_codes:
                    continue
                q = quotes.get(code)
                if not q or not q.get("vwap_valid"):
                    continue
                d5 = delta5_map.get(code, 0.0)
                detail = format_chi_detail(code, chi_map)
                lot_hint = _format_new_buy_lot_hint(code, q["price"], 10.0, quotes)
                broad_warn = "\n【⚠️大盘破位·谨慎轻仓】宽基当日已触发MA55破位，建议严格轻仓试探或等待企稳确认。" if daily_state.get("broad_ma55_broken") else ""
                swap_line = (
                    f"当前剩余现金约 {rem_cash_chi:.0f}%，**允许直接卖出/减仓弱势旧仓置换买入**（{swap_hint}）。{broad_warn}"
                    if rem_cash_chi < 10.0
                    else f"建议首仓 10%（可用现金约 {rem_cash_chi:.0f}%，必要时也可卖弱换强｜{swap_hint}）。{broad_warn}"
                )
                prev_c = float(q.get("prev_close") or 0.0)
                intraday_high_pct = ((q["high"] / prev_c - 1.0) * 100.0) if prev_c > 0 else 0.0
                _chi_counter_trend_ok = (hm >= 1330) and (q["pct"] >= 3.0) and (q["vwap_dev"] >= 0.4)
                if (not _chi_defense_block or _chi_counter_trend_ok) and (1.8 <= q["pct"] <= 5.8) and (0.4 <= q["vwap_dev"] <= 2.2) and (d5 >= 1.2) and (q["price"] >= q["high"] * 0.992):
                    ck = f"chi_buy_bk_{code}"
                    if price_moved_enough(daily_state, ck, q["price"], 1.8) and push_with_cooldown(
                        daily_state, ck,
                        f"【池哥哥同观点·确定性买入】{name} {q['pct']:+.2f}%",
                        f"{detail}\n**触发信号**：5分钟资金主动点火 **{d5:+.2f}%**，现价 **{q['price']:.2f}** 贴近高点且稳站均价 {q['vwap']:.2f} 上方（偏离 {q['vwap_dev']:+.2f}%），防守看均价{lot_hint}。\n"
                        f"**仓位与换仓**：{swap_line}",
                        cooldown=2400,
                    ):
                        mark_alert_price(daily_state, ck, q["price"])
                        log_signal("CHI_CERTAIN_BUY", code, name, q["price"], q["vwap"], q["pct"], f"d5={d5:+.2f}%")
                elif (not _chi_defense_block) and (hm >= 945) and (-2.0 <= q["pct"] <= 2.5) and (-0.4 <= q["vwap_dev"] <= 0.6) and (q["price"] > q["low"] * 1.008) and (cs.get("style") == "bottom_build" or intraday_high_pct >= 2.0):
                    ck = f"chi_buy_dip_{code}"
                    _bm_broken, _bm_list = is_broad_market_broken(daily_state)
                    _bm_warn = f"\n**大盘警示**：【⚠️大盘破位·谨慎轻仓】宽基({'/'.join(_bm_list)})已破MA55，系统性弱势日切勿重仓接力。" if _bm_broken else ""
                    if price_moved_enough(daily_state, ck, q["price"], 1.8) and push_with_cooldown(
                        daily_state, ck,
                        f"【池哥哥同观点·承接买入】{name} {q['pct']:+.2f}%",
                        f"{detail}\n**触发信号**：回踩分时均价 {q['vwap']:.2f} 附近获强承接，现价 **{q['price']:.2f}**（日内低点 {q['low']:.2f} 防守）{lot_hint}。\n"
                        f"**仓位与换仓**：{swap_line}{_bm_warn}",
                        cooldown=2400,
                    ):
                        mark_alert_price(daily_state, ck, q["price"])
                        log_signal("CHI_CERTAIN_DIP", code, name, q["price"], q["vwap"], q["pct"], cs.get("style", "watch"))
                elif (q["pct"] >= 6.5) and (q["vwap_dev"] >= 0.8) and (d5 >= 1.5):
                    ck = f"chi_pulse_{code}"
                    if price_moved_enough(daily_state, ck, q["price"], 2.5) and push_with_cooldown(
                        daily_state, ck,
                        f"【池哥哥核心池·高位异动】{name} {q['pct']:+.2f}%",
                        f"{detail}｜[高位防追·只看不追]\n现价 **{q['price']:.2f}**｜均价 {q['vwap']:.2f}（偏离 {q['vwap_dev']:+.2f}%）｜5m脉冲 **{d5:+.2f}%**。已偏离低吸区，防替先手接盘。",
                        cooldown=3600,
                    ):
                        mark_alert_price(daily_state, ck, q["price"])
                        log_signal("CHI_PULSE", code, name, q["price"], q["vwap"], q["pct"], f"high_d5={d5:+.2f}%")

        time.sleep(POLL_SECONDS)


def main() -> None:
    sync_holdings_from_history(warn=True)
    if '--premarket-once' in sys.argv:
        today = datetime.now(BJ_TZ).date().isoformat()
        ensure_etf_minutes_synced(DB_PATH)
        if not send_premarket(today, load_intraday_trend_baselines(), preview=True):
            raise SystemExit(1)
        return
    if not acquire_single_instance_lock():
        return
    try:
        run_monitor_loop()
    except KeyboardInterrupt:
        print("[手动停止] 分钟级盯盘已退出。", flush=True)
    except Exception:
        tb = traceback.format_exc()
        print(f"[严重异常退出]\n{tb}", flush=True)
        push_wechat("【盯盘异常退出告警】", f"盘中监控程序发生未捕获异常并已停止，请尽快检查并重启：\n\n```\n{tb[-600:]}\n```")
        sys.exit(1)


if __name__ == "__main__":
    main()