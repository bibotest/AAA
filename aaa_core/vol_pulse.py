"""A股盘中实时量能与缩转放脉冲引擎（全量移植自 ashare-volpulse 核心策略）。

核心能力：
1. 沪深两市总成交额聚合（MARKET_TOTAL = 000001.SH + 399106.SZ，不含北证，防重复累加）；
2. 未闭合分钟昨日同期线性插值（消除每分钟前几秒假缩量锯齿）；
3. 全天预测成交额（最多 10 个完整交易日分时占比模板 + 剩余时段贝叶斯收缩 λ=0.12）；
4. 滚动 W 分钟边际量比 M_W(t)（剔除 09:25 竞价）+ 边际量比偏离 D_W(t) + OLS 趋势斜率 S_W(t)；
5. 急放量（含缩转放脉冲）/ 急缩量双指标告警引擎（09:30-09:34 冷启动保护 + 同标的同方向 5 分钟冷却）；
6. 腾讯 day/query 主源 + 东财 push2his trends2 备源的近 5 日 1 分钟基线拉取与本地 10 日滚动缓存。
"""
from __future__ import annotations

import json
import math
import os
import ssl
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

BJ_TZ = timezone(timedelta(hours=8))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
SSL_CTX = ssl._create_unverified_context()

MARKET_TOTAL_SYMBOL = "MARKET_TOTAL"
MARKET_TOTAL_NAME = "沪深两市"
MARKET_TOTAL_COMPONENTS = ("sh000001", "sz399106")

# 与 ashare-volpulse 默认四大核心指数对齐（全市场口径）
CORE_INDICES: tuple[tuple[str, str, str], ...] = (
    ("sh000001", "上证指数", "全市场"),
    ("sz399001", "深证成指", "全市场"),
    ("sz399006", "创业板指", "全市场"),
    ("sh000680", "科创综指", "全市场"),
)

# 盘中必采的 5 只基础指数（含深证综指用于两市总成交额聚合）
MONITORED_INDEX_CODES: tuple[str, ...] = (
    "sh000001",
    "sz399106",
    "sz399001",
    "sz399006",
    "sh000680",
)

CORE_INDEX_NAMES: dict[str, str] = {
    "sh000001": "上证指数",
    "sz399106": "深证综指",
    "sz399001": "深证成指",
    "sz399006": "创业板指",
    "sh000680": "科创综指",
    "sh000016": "上证50",
    "sh000300": "沪深300",
    "sh000852": "中证1000",
    "sh000688": "科创50",
}

DEFAULT_PREDICTION_PRIOR_STRENGTH = 0.12
DEFAULT_PREDICTION_PROFILE_DAYS = 10
DEFAULT_EXPAND_THRESHOLD_PCT = 5.0
DEFAULT_SHRINK_THRESHOLD_PCT = -5.0
DEFAULT_SLOPE_WINDOW = 5

DEFAULT_SURGE_SLOPE_THRESHOLD = 3.0
DEFAULT_SURGE_MULTIPLE_THRESHOLD = 1.5
DEFAULT_SHRINK_SLOPE_THRESHOLD = -3.0
DEFAULT_SHRINK_MULTIPLE_THRESHOLD = 0.65
DEFAULT_MATCH_MODE = "AND"
DEFAULT_COOLDOWN_MINUTES = 5
DEFAULT_COLD_START_MINUTES = 5


def _is_valid_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def hhmm_to_minute_index(hhmm: str) -> int | None:
    """将上游分时标签 HHMM（0931..1130, 1301..1500）映射为连续分钟索引 0..239。

    清洗规则：
    - 0930 为开盘集合竞价锚点，不进入 0..239；
    - 1300 为腾讯午休重复点，跳过；
    - > 1500 为盘后固定价格交易，硬截断丢弃。
    """
    s = str(hhmm or "").strip().replace(":", "")
    if len(s) < 4 or not s[:4].isdigit():
        return None
    hh = int(s[:2])
    mm = int(s[2:4])
    if mm < 0 or mm > 59:
        return None
    val = hh * 100 + mm
    if 931 <= val <= 1130:
        return (hh - 9) * 60 + mm - 31
    if 1301 <= val <= 1500:
        return 120 + (hh - 13) * 60 + mm - 1
    return None


def minute_index_to_label(minute_index: int) -> str:
    """将分钟索引 0..239 转为上游/展示时间标签（09:31..11:30, 13:01..15:00）。"""
    if minute_index < 0 or minute_index > 239:
        return "--:--"
    if minute_index <= 119:
        total_m = 9 * 60 + 31 + minute_index
    else:
        total_m = 13 * 60 + 1 + (minute_index - 120)
    return f"{total_m // 60:02d}:{total_m % 60:02d}"


def dt_to_minute_index_and_elapsed(dt: datetime) -> tuple[int, float] | None:
    """将北京时间转为 (minute_index, elapsed_seconds)。

    - 09:30:00..11:29:59 -> (0..119, second)
    - 11:30:00..11:30:59 -> (119, 60.0)
    - 13:00:00..14:59:59 -> (120..239, second)
    - 15:00:00..15:00:59 -> (239, 60.0)
    - 非连续竞价时段返回 None
    """
    if dt.tzinfo is not None:
        dt = dt.astimezone(BJ_TZ)
    sec_of_day = dt.hour * 3600 + dt.minute * 60 + dt.second
    sec_0930 = 9 * 3600 + 30 * 60
    sec_1130 = 11 * 3600 + 30 * 60
    sec_1300 = 13 * 3600
    sec_1500 = 15 * 3600

    if sec_0930 <= sec_of_day < sec_1130:
        idx = (dt.hour - 9) * 60 + dt.minute - 30
        return idx, float(dt.second)
    if sec_1130 <= sec_of_day < sec_1130 + 60:
        return 119, 60.0
    if sec_1300 <= sec_of_day < sec_1500:
        idx = 120 + (dt.hour - 13) * 60 + dt.minute
        return idx, float(dt.second)
    if sec_1500 <= sec_of_day < sec_1500 + 60:
        return 239, 60.0
    return None


def _to_turnover_map(series: Mapping[int, float] | Sequence[tuple[int, float]] | Sequence[Mapping[str, Any]]) -> dict[int, float]:
    out: dict[int, float] = {}
    if isinstance(series, Mapping):
        for k, v in series.items():
            try:
                ik = int(k)
            except (TypeError, ValueError):
                continue
            if 0 <= ik <= 239 and _is_valid_num(v) and float(v) >= 0:
                out[ik] = float(v)
        return out
    for item in series:
        if isinstance(item, Mapping):
            k = item.get("minute_index", item.get("minuteIndex"))
            v = item.get("cum_turnover", item.get("cumTurnover"))
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            k, v = item[0], item[1]
        else:
            continue
        try:
            ik = int(k)
        except (TypeError, ValueError):
            continue
        if 0 <= ik <= 239 and _is_valid_num(v) and float(v) >= 0:
            out[ik] = float(v)
    return out


def build_prediction_profile(days: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """从最近 N 个完整交易日构建多日平均分时成交占比模板。

    严格要求历史日具备完整 240 根连续分钟（0..239）且收盘累计成交额 > 0。
    """
    valid_days: list[dict[str, Any]] = []
    for day in days:
        bars_map = _to_turnover_map(day.get("bars") or {})
        if len(bars_map) < 240:
            continue
        full_day = bars_map.get(239)
        first_min = bars_map.get(0)
        if full_day is None or full_day <= 0 or first_min is None:
            continue
        auc = day.get("auction_turnover", day.get("auctionTurnover"))
        auc_share: float | None = None
        if _is_valid_num(auc) and float(auc) >= 0:
            auc_share = min(first_min / full_day, min(1.0, float(auc) / full_day))
        valid_days.append({
            "map": bars_map,
            "full_day_turnover": full_day,
            "auction_share": auc_share,
        })

    if not valid_days:
        return None

    avg_full_day = sum(d["full_day_turnover"] for d in valid_days) / len(valid_days)
    minute_shares: dict[int, float] = {}
    running_max = 0.0
    for m in range(240):
        s = 0.0
        cnt = 0
        for d in valid_days:
            val = d["map"].get(m)
            if val is not None:
                s += max(0.0, min(1.0, val / d["full_day_turnover"]))
                cnt += 1
        if cnt > 0:
            avg = 1.0 if m == 239 else max(running_max, min(1.0, s / cnt))
            running_max = avg
            minute_shares[m] = avg

    auc_shares = [d["auction_share"] for d in valid_days if d["auction_share"] is not None]
    first_avg_share = minute_shares.get(0, 1.0)
    avg_auc_share = (
        min(first_avg_share, sum(auc_shares) / len(auc_shares))
        if auc_shares else None
    )

    return {
        "sample_days": len(valid_days),
        "avg_full_day_turnover": avg_full_day,
        "avg_auction_share": avg_auc_share,
        "minute_shares": minute_shares,
    }


def _align_profile_share(profile: Mapping[str, Any], minute_index: int, elapsed_seconds: float) -> float | None:
    if not _is_valid_num(elapsed_seconds):
        return None
    minute_shares = profile.get("minute_shares") or {}
    share_at_t = minute_shares.get(minute_index)
    if share_at_t is None or share_at_t <= 0:
        return None

    clamped = max(0.0, min(60.0, float(elapsed_seconds)))
    if clamped >= 60.0:
        return float(share_at_t)

    if minute_index == 0:
        base_share = profile.get("avg_auction_share")
        if base_share is None:
            return None
    else:
        base_share = minute_shares.get(minute_index - 1)
        if base_share is None:
            return None

    delta = max(0.0, float(share_at_t) - float(base_share))
    aligned = float(base_share) + (clamped / 60.0) * delta
    return min(1.0, aligned) if aligned > 0 else None


def compute_bayesian_full_day_prediction(
    today_cum_turnover: float,
    baseline_full_day_turnover: float,
    aligned_share: float,
    prior_strength: float = DEFAULT_PREDICTION_PRIOR_STRENGTH,
) -> float | None:
    """贝叶斯收缩全天预测公式：
    Â_full(t) = A_today(t) + (α(t) * r(t) + (1 - α(t))) * Ā_full * (1 - w(t))
    其中 α(t) = w(t) / (w(t) + λ)
    """
    lam = float(prior_strength) if (_is_valid_num(prior_strength) and float(prior_strength) >= 0) else DEFAULT_PREDICTION_PRIOR_STRENGTH
    if (
        not _is_valid_num(today_cum_turnover) or float(today_cum_turnover) < 0
        or not _is_valid_num(baseline_full_day_turnover) or float(baseline_full_day_turnover) <= 0
        or not _is_valid_num(aligned_share) or float(aligned_share) <= 0
    ):
        return None

    w = min(1.0, float(aligned_share))
    if w >= 1.0:
        return float(today_cum_turnover)

    expected_so_far = float(baseline_full_day_turnover) * w
    if expected_so_far <= 0:
        return None

    observed_ratio = float(today_cum_turnover) / expected_so_far
    alpha = (w / (w + lam)) if (w + lam) > 0 else 1.0
    effective_remaining_ratio = alpha * observed_ratio + (1.0 - alpha)
    remaining_base = float(baseline_full_day_turnover) * (1.0 - w)
    return float(today_cum_turnover) + max(0.0, effective_remaining_ratio) * remaining_base


def compute_ols_slope(points: Sequence[tuple[float, float]]) -> float | None:
    """普通最小二乘（OLS）线性回归斜率。"""
    n = len(points)
    if n < 2:
        return None
    mean_x = sum(p[0] for p in points) / n
    mean_y = sum(p[1] for p in points) / n
    num = 0.0
    den = 0.0
    for x, y in points:
        dx = x - mean_x
        num += dx * (y - mean_y)
        den += dx * dx
    if den <= 0:
        return None
    return num / den


def align_prev_cum_turnover(
    prev_map: Mapping[int, float],
    minute_index: int,
    elapsed_seconds: float,
    prev_auction_turnover: float | None = None,
) -> float | None:
    """未闭合分钟线性插值对齐昨日同期累计成交额，缺失时不补零。"""
    if not _is_valid_num(elapsed_seconds):
        return None
    prev_at_t = prev_map.get(minute_index)
    if prev_at_t is None:
        return None

    clamped = max(0.0, min(60.0, float(elapsed_seconds)))
    if clamped >= 60.0:
        return float(prev_at_t)

    if minute_index == 0:
        if not _is_valid_num(prev_auction_turnover) or float(prev_auction_turnover) < 0:
            return None
        prev_base = float(prev_auction_turnover)
    else:
        prev_prev = prev_map.get(minute_index - 1)
        if prev_prev is None:
            return None
        prev_base = float(prev_prev)

    delta = max(0.0, float(prev_at_t) - prev_base)
    return prev_base + (clamped / 60.0) * delta


def _compute_window_multiple_at(
    today_map: Mapping[int, float],
    prev_map: Mapping[int, float],
    k: int,
    window: int,
    today_override: float | None = None,
    prev_override: float | None = None,
    use_override: bool = False,
) -> float | None:
    """计算时刻 k 的滚动边际量比倍数 M_W(k)，彻底剔除 09:25 集合竞价污染。"""
    if not isinstance(window, int) or window < 1 or k < 1:
        return None
    anchor_idx = (k - window) if k >= window else 0
    today_val = today_override if use_override else today_map.get(k)
    prev_val = prev_override if use_override else prev_map.get(k)
    today_anchor = today_map.get(anchor_idx)
    prev_anchor = prev_map.get(anchor_idx)

    if today_val is None or prev_val is None or today_anchor is None or prev_anchor is None:
        return None

    today_delta = float(today_val) - float(today_anchor)
    prev_delta = float(prev_val) - float(prev_anchor)
    if prev_delta <= 0 or today_delta < 0:
        return None
    return today_delta / prev_delta


def evaluate_energy(
    today_series: Mapping[int, float] | Sequence[Any],
    prev_series: Mapping[int, float] | Sequence[Any],
    minute_index: int,
    *,
    current_today_cum_turnover: float | None = None,
    elapsed_seconds: float = 60.0,
    prev_full_day_turnover: float | None = None,
    prev_auction_turnover: float | None = None,
    prediction_profile: Mapping[str, Any] | None = None,
    expand_threshold_pct: float = DEFAULT_EXPAND_THRESHOLD_PCT,
    shrink_threshold_pct: float = DEFAULT_SHRINK_THRESHOLD_PCT,
    slope_window: int = DEFAULT_SLOPE_WINDOW,
    prediction_prior_strength: float = DEFAULT_PREDICTION_PRIOR_STRENGTH,
) -> dict[str, Any]:
    """计算单个标的（两市聚合、指数或个股）在指定时刻的能量指标。"""
    t = int(minute_index)
    has_valid_elapsed = _is_valid_num(elapsed_seconds)
    clamped_elapsed = max(0.0, min(60.0, float(elapsed_seconds))) if has_valid_elapsed else 0.0
    today_map = _to_turnover_map(today_series)
    prev_map = _to_turnover_map(prev_series)

    if current_today_cum_turnover is not None:
        today_at_t = (
            float(current_today_cum_turnover)
            if (_is_valid_num(current_today_cum_turnover) and float(current_today_cum_turnover) >= 0)
            else None
        )
    else:
        today_at_t = today_map.get(t)

    prev_aligned_at_t = (
        align_prev_cum_turnover(prev_map, t, clamped_elapsed, prev_auction_turnover)
        if has_valid_elapsed else None
    )

    cum_diff: float | None = None
    cum_ratio: float | None = None
    cum_ratio_pct: float | None = None
    predicted_full: float | None = None
    volume_state = "UNAVAILABLE"

    if today_at_t is not None and prev_aligned_at_t is not None and prev_aligned_at_t > 0:
        cum_diff = today_at_t - prev_aligned_at_t
        cum_ratio = cum_diff / prev_aligned_at_t
        cum_ratio_pct = cum_ratio * 100.0
        if cum_ratio_pct >= expand_threshold_pct:
            volume_state = "EXPANDING"
        elif cum_ratio_pct <= shrink_threshold_pct:
            volume_state = "SHRINKING"
        else:
            volume_state = "FLAT"

    if today_at_t is not None and has_valid_elapsed:
        if prediction_profile and int(prediction_profile.get("sample_days") or 0) > 0:
            profile_share = _align_profile_share(prediction_profile, t, clamped_elapsed)
            if profile_share is not None:
                predicted_full = compute_bayesian_full_day_prediction(
                    today_at_t,
                    float(prediction_profile["avg_full_day_turnover"]),
                    profile_share,
                    prior_strength=prediction_prior_strength,
                )
        if (
            predicted_full is None
            and prev_aligned_at_t is not None and prev_aligned_at_t > 0
            and _is_valid_num(prev_full_day_turnover) and float(prev_full_day_turnover) > 0
        ):
            single_share = min(1.0, prev_aligned_at_t / float(prev_full_day_turnover))
            predicted_full = compute_bayesian_full_day_prediction(
                today_at_t,
                float(prev_full_day_turnover),
                single_share,
                prior_strength=prediction_prior_strength,
            )

    w = int(slope_window)
    window_multiple: float | None = None
    if w >= 1 and t >= w:
        window_multiple = _compute_window_multiple_at(
            today_map, prev_map, t, w,
            today_override=today_at_t, prev_override=prev_aligned_at_t, use_override=True,
        )

    window_deviation_pct: float | None = None
    if window_multiple is not None:
        window_deviation_pct = (window_multiple - 1.0) * 100.0
    elif w >= 1 and 1 <= t < w:
        prefix_mult = _compute_window_multiple_at(
            today_map, prev_map, t, w,
            today_override=today_at_t, prev_override=prev_aligned_at_t, use_override=True,
        )
        if prefix_mult is not None:
            window_deviation_pct = (prefix_mult - 1.0) * 100.0

    slope: float | None = None
    if w >= 2 and t >= w:
        window_points: list[tuple[float, float]] = []
        all_valid = True
        for k in range(t - w + 1, t + 1):
            if k == t:
                mult = window_multiple
            else:
                mult = _compute_window_multiple_at(today_map, prev_map, k, w)
            if mult is None:
                all_valid = False
                break
            window_points.append((float(k), (mult - 1.0) * 100.0))
        if all_valid and len(window_points) == w:
            slope = compute_ols_slope(window_points)

    return {
        "minute_index": t,
        "elapsed_seconds": clamped_elapsed,
        "today_cum_turnover": today_at_t,
        "prev_aligned_cum_turnover": prev_aligned_at_t,
        "cum_diff": cum_diff,
        "cum_ratio": cum_ratio,
        "cum_ratio_pct": cum_ratio_pct,
        "predicted_full_day_turnover": predicted_full,
        "volume_state": volume_state,
        "slope": slope,
        "window_multiple": window_multiple,
        "window_deviation_pct": window_deviation_pct,
        "slope_window": w,
    }


def aggregate_market_total_series(
    sh_bars: Mapping[int, float] | Sequence[Any],
    sz_bars: Mapping[int, float] | Sequence[Any],
) -> dict[int, float]:
    """按分钟索引对齐聚合沪深两市（000001.SH + 399106.SZ）累计成交额。任一侧缺失该分钟则跳过，不补零。"""
    sh_map = _to_turnover_map(sh_bars)
    sz_map = _to_turnover_map(sz_bars)
    out: dict[int, float] = {}
    for m in sorted(set(sh_map.keys()) & set(sz_map.keys())):
        out[m] = sh_map[m] + sz_map[m]
    return out


def aggregate_market_total_snapshot(
    sh_quote: Mapping[str, Any] | None,
    sz_quote: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """聚合沪深两市实时快照成交额（严格要求双边存在、日期一致且成交额合法）。"""
    if not sh_quote and not sz_quote:
        return {"cum_turnover": None, "degraded": True, "reason": "MISSING_BOTH"}
    if not sh_quote:
        return {"cum_turnover": None, "degraded": True, "reason": "MISSING_SH"}
    if not sz_quote:
        return {"cum_turnover": None, "degraded": True, "reason": "MISSING_SZ"}

    sh_dt = str(sh_quote.get("quote_date") or "")
    sz_dt = str(sz_quote.get("quote_date") or "")
    if sh_dt and sz_dt and sh_dt != sz_dt:
        return {"cum_turnover": None, "degraded": True, "reason": "TRADE_DATE_MISMATCH"}

    sh_amt = _extract_quote_turnover_yuan(sh_quote)
    sz_amt = _extract_quote_turnover_yuan(sz_quote)
    if sh_amt is None or sz_amt is None:
        return {"cum_turnover": None, "degraded": True, "reason": "INVALID_TURNOVER"}

    return {
        "cum_turnover": sh_amt + sz_amt,
        "sh_turnover": sh_amt,
        "sz_turnover": sz_amt,
        "degraded": False,
        "reason": None,
    }


def _extract_quote_turnover_yuan(q: Mapping[str, Any] | None) -> float | None:
    if not q:
        return None
    if _is_valid_num(q.get("amt_yuan")) and float(q["amt_yuan"]) >= 0:
        return float(q["amt_yuan"])
    if _is_valid_num(q.get("amt_yi")) and float(q["amt_yi"]) >= 0:
        return float(q["amt_yi"]) * 1e8
    return None


@dataclass
class AlertRuleConfig:
    enabled: bool = True
    surge_slope_threshold: float = DEFAULT_SURGE_SLOPE_THRESHOLD
    surge_multiple_threshold: float = DEFAULT_SURGE_MULTIPLE_THRESHOLD
    shrink_slope_threshold: float = DEFAULT_SHRINK_SLOPE_THRESHOLD
    shrink_multiple_threshold: float = DEFAULT_SHRINK_MULTIPLE_THRESHOLD
    match_mode: str = DEFAULT_MATCH_MODE
    cooldown_minutes: int = DEFAULT_COOLDOWN_MINUTES
    cold_start_minutes: int = DEFAULT_COLD_START_MINUTES
    slope_window: int = DEFAULT_SLOPE_WINDOW


class VolPulseAlertEngine:
    """急放量 / 急缩量状态化告警引擎（严格对齐 ashare-volpulse alertEngine.ts）。"""

    def __init__(
        self,
        config: AlertRuleConfig | None = None,
        cooldowns: dict[str, float] | None = None,
    ) -> None:
        self.config = config or AlertRuleConfig()
        # key = f"{symbol}:{direction}" -> last_triggered_ts_sec
        self.cooldowns: dict[str, float] = cooldowns if cooldowns is not None else {}

    def is_in_cooldown(self, symbol: str, direction: str, now_ts: float, cooldown_minutes: int | None = None) -> bool:
        cd = self.config.cooldown_minutes if cooldown_minutes is None else cooldown_minutes
        last_ts = self.cooldowns.get(f"{symbol}:{direction}")
        if last_ts is None:
            return False
        return (now_ts - float(last_ts)) < cd * 60.0

    def evaluate(
        self,
        *,
        symbol: str,
        name: str,
        trade_date: str,
        now_ts: float,
        metrics: Mapping[str, Any],
        degraded: bool = False,
        prev_volume_state: str | None = None,
        override: AlertRuleConfig | None = None,
    ) -> dict[str, Any]:
        cfg = override or self.config
        if not self.config.enabled or not cfg.enabled:
            return {"triggered": False, "event": None, "direction": None, "skip_reason": "DISABLED"}
        if degraded:
            return {"triggered": False, "event": None, "direction": None, "skip_reason": "DEGRADED"}

        minute_idx = int(metrics.get("minute_index", -1))
        if minute_idx < cfg.cold_start_minutes:
            return {"triggered": False, "event": None, "direction": None, "skip_reason": "COLD_START"}

        if int(metrics.get("slope_window", -1)) != cfg.slope_window:
            return {"triggered": False, "event": None, "direction": None, "skip_reason": "WINDOW_MISMATCH"}

        slope = metrics.get("slope")
        window_mult = metrics.get("window_multiple")
        cum_ratio = metrics.get("cum_ratio")
        if not (_is_valid_num(slope) and _is_valid_num(window_mult) and _is_valid_num(cum_ratio)):
            return {"triggered": False, "event": None, "direction": None, "skip_reason": "METRICS_UNAVAILABLE"}

        slope_f = float(slope)
        mult_f = float(window_mult)
        ratio_f = float(cum_ratio)

        surge_slope_hit = slope_f >= cfg.surge_slope_threshold
        surge_mult_hit = mult_f >= cfg.surge_multiple_threshold
        surge_matched = (
            (surge_slope_hit and surge_mult_hit)
            if cfg.match_mode == "AND"
            else (surge_slope_hit or surge_mult_hit)
        )

        shrink_slope_hit = slope_f <= cfg.shrink_slope_threshold
        shrink_mult_hit = mult_f <= cfg.shrink_multiple_threshold
        shrink_matched = (
            (shrink_slope_hit and shrink_mult_hit)
            if cfg.match_mode == "AND"
            else (shrink_slope_hit or shrink_mult_hit)
        )

        direction: str | None = None
        if surge_matched and not shrink_matched:
            direction = "SURGE"
        elif shrink_matched and not surge_matched:
            direction = "SHRINK"
        elif surge_matched and shrink_matched:
            direction = "SURGE" if slope_f >= 0 else "SHRINK"

        if not direction:
            return {"triggered": False, "event": None, "direction": None, "skip_reason": "NO_SIGNAL"}

        if self.is_in_cooldown(symbol, direction, now_ts, cfg.cooldown_minutes):
            return {"triggered": False, "event": None, "direction": direction, "skip_reason": "COOLDOWN"}

        self.cooldowns[f"{symbol}:{direction}"] = float(now_ts)

        is_shrink_to_expand = (
            direction == "SURGE"
            and (prev_volume_state == "SHRINKING" or ratio_f <= 0.0)
        )
        dir_label = (
            "缩转放脉冲" if is_shrink_to_expand
            else ("快速放量" if direction == "SURGE" else "快速缩量")
        )
        event = {
            "symbol": symbol,
            "name": name,
            "trade_date": trade_date,
            "minute_index": minute_idx,
            "time_label": minute_index_to_label(minute_idx),
            "direction": direction,
            "dir_label": dir_label,
            "is_shrink_to_expand": is_shrink_to_expand,
            "slope": slope_f,
            "window_multiple": mult_f,
            "cum_ratio": ratio_f,
            "cum_ratio_pct": metrics.get("cum_ratio_pct"),
            "cum_diff": metrics.get("cum_diff"),
            "today_cum_turnover": metrics.get("today_cum_turnover"),
            "predicted_full_day_turnover": metrics.get("predicted_full_day_turnover"),
            "volume_state": metrics.get("volume_state"),
            "message": f"{name}{dir_label}：斜率 {slope_f:+.2f}%/分，区间量比 {mult_f:.2f}x",
        }
        return {"triggered": True, "event": event, "direction": direction, "skip_reason": None}


def _tx_to_em_secid(tx_code: str) -> str:
    c = str(tx_code or "").strip().lower()
    if c.startswith("sh"):
        return f"1.{c[2:]}"
    if c.startswith("sz"):
        return f"0.{c[2:]}"
    return f"1.{c}" if c.startswith("6") else f"0.{c}"


def parse_tencent_day_query_payload(payload: Mapping[str, Any], tx_code: str) -> dict[str, dict[str, Any]]:
    """解析腾讯 day/query JSON 为 {YYYY-MM-DD: {'bars': {0..239: yuan}, 'auction_turnover': yuan|None}}。"""
    node = (payload.get("data") or {}).get(tx_code) or {}
    days_list = node.get("data") or []
    result: dict[str, dict[str, Any]] = {}
    for day_obj in days_list:
        if not isinstance(day_obj, Mapping):
            continue
        raw_date = str(day_obj.get("date") or "").strip()
        if len(raw_date) != 8 or not raw_date.isdigit():
            continue
        date_str = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
        bars: dict[int, float] = {}
        auction_turnover: float | None = None
        for row in (day_obj.get("data") or []):
            parts = str(row).strip().split()
            if len(parts) < 4:
                continue
            hhmm = parts[0]
            try:
                cum_yuan = float(parts[3])
            except (TypeError, ValueError):
                continue
            if not math.isfinite(cum_yuan) or cum_yuan < 0:
                continue
            if hhmm == "0930":
                auction_turnover = cum_yuan
                continue
            if hhmm == "1300" or hhmm > "1500":
                continue
            idx = hhmm_to_minute_index(hhmm)
            if idx is not None:
                bars[idx] = cum_yuan
        if bars:
            result[date_str] = {
                "bars": bars,
                "auction_turnover": auction_turnover,
            }
    return result


def parse_eastmoney_trends2_payload(payload: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """解析东财 push2his trends2 JSON（单分钟增量成交额累加为累计成交额）。"""
    trends = ((payload.get("data") or {}).get("trends")) or []
    grouped: dict[str, list[tuple[str, float]]] = {}
    for row in trends:
        parts = str(row).split(",")
        if len(parts) < 7:
            continue
        dt_part = parts[0].strip()
        if len(dt_part) < 16:
            continue
        date_str = dt_part[:10]
        hhmm = dt_part[11:16].replace(":", "")
        try:
            bar_yuan = float(parts[6])
        except (TypeError, ValueError):
            continue
        if not math.isfinite(bar_yuan) or bar_yuan < 0:
            continue
        grouped.setdefault(date_str, []).append((hhmm, bar_yuan))

    result: dict[str, dict[str, Any]] = {}
    for date_str, rows in grouped.items():
        bars: dict[int, float] = {}
        auction_turnover: float | None = None
        running = 0.0
        for hhmm, bar_yuan in rows:
            if hhmm == "1300" or hhmm > "1500":
                continue
            running += bar_yuan
            if hhmm == "0930":
                auction_turnover = running
                continue
            idx = hhmm_to_minute_index(hhmm)
            if idx is not None:
                bars[idx] = running
        if bars:
            result[date_str] = {
                "bars": bars,
                "auction_turnover": auction_turnover,
            }
    return result


def fetch_5d_minute_baseline(tx_code: str, timeout: int = 8) -> dict[str, dict[str, Any]]:
    """拉取近 5 日 1 分钟累计成交额基线（腾讯 day/query 主源 -> 东财 push2his 备源）。"""
    try:
        url = f"https://web.ifzq.gtimg.cn/appstock/app/day/query?code={tx_code}"
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://gu.qq.com/"})
        with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
            payload = json.loads(r.read().decode("utf-8", errors="ignore"))
        parsed = parse_tencent_day_query_payload(payload, tx_code)
        if parsed:
            return parsed
    except Exception:
        pass

    try:
        secid = _tx_to_em_secid(tx_code)
        url = (
            "https://push2his.eastmoney.com/api/qt/stock/trends2/get?"
            "fields1=f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13"
            f"&fields2=f51,f52,f53,f54,f55,f56,f57,f58&ndays=2&iscr=1&secid={secid}"
        )
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"})
        with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
            payload = json.loads(r.read().decode("utf-8", errors="ignore"))
        return parse_eastmoney_trends2_payload(payload)
    except Exception:
        return {}


def _fmt_yi(yuan: float | None, signed: bool = False) -> str:
    if not _is_valid_num(yuan):
        return "--"
    yi = float(yuan) / 1e8
    if abs(yi) >= 100:
        return f"{yi:+,.0f} 亿" if signed else f"{yi:,.0f} 亿"
    return f"{yi:+,.2f} 亿" if signed else f"{yi:,.2f} 亿"


def _volume_state_cn(state: str) -> str:
    return {
        "EXPANDING": "放量",
        "SHRINKING": "缩量",
        "FLAT": "平量",
    }.get(state, "待补")


def _classify_stock_vol_pulse_action(
    event: Mapping[str, Any],
    quote: Mapping[str, Any] | None = None,
    *,
    allow_pos_t: bool | None = None,
    is_blocked: bool = False,
) -> tuple[str, str]:
    """针对个股/ETF的量能脉冲给出直接操作定性（偏加仓/正T点 vs 偏反T点 vs 观察）。"""
    direction = str(event.get("direction") or "").upper()
    price = float(quote["price"]) if quote and _is_valid_num(quote.get("price")) else 0.0
    vwap = float(quote["vwap"]) if quote and _is_valid_num(quote.get("vwap")) else 0.0
    pct = float(quote["pct"]) if quote and _is_valid_num(quote.get("pct")) else 0.0
    if quote and _is_valid_num(quote.get("vwap_dev")):
        vwap_dev = float(quote["vwap_dev"])
    elif price > 0 and vwap > 0:
        vwap_dev = (price / vwap - 1.0) * 100.0
    else:
        vwap_dev = 0.0
    above_vwap = (price >= vwap) if (price > 0 and vwap > 0) else (pct >= 0.0)

    if is_blocked or allow_pos_t is False:
        if direction == "SURGE":
            if pct > 0.0 or above_vwap:
                return "反T点", "偏反T/减仓（弱势放量反抽，禁加仓）"
            return "观察", "弱势水下放量（禁加仓，防破位）"
        return "观察", "弱势缩量整理（禁低吸）"

    if direction == "SURGE":
        if pct >= 5.0 or vwap_dev >= 2.5:
            return "反T点", "偏反T/分批兑现（高位放量勿追）"
        if above_vwap:
            return "加仓/正T点", "偏加仓/正T（放量站稳均价）"
        return "观察", "水下放量承接（等站稳均价再正T）"

    # direction == "SHRINK"
    if pct >= 2.0 or vwap_dev >= 1.5:
        return "反T点", "偏反T/兑现（高位缩量滞涨）"
    return "观察", "缩量整理（暂观察）"


def _is_limit_up_sealed(symbol: str, quote: Mapping[str, Any] | None) -> bool:
    """判断个股是否处于涨停封板状态（仅用于静音无意义的封板缩/放量反T推送）。"""
    if not quote:
        return False
    sym = str(symbol or "").lower()
    if sym.startswith(("sh51", "sh56", "sh58", "sz15", "sz16")):
        return False
    pct = float(quote["pct"]) if _is_valid_num(quote.get("pct")) else 0.0
    price = float(quote["price"]) if _is_valid_num(quote.get("price")) else 0.0
    if sym.startswith(("sz30", "sh688", "sh689")):
        threshold = 19.6
    elif sym.startswith("bj"):
        threshold = 29.6
    else:
        threshold = 9.6

    limit_up = quote.get("limit_up")
    if _is_valid_num(limit_up) and float(limit_up) > 0 and price > 0:
        at_limit = price >= float(limit_up) - 0.011
    else:
        at_limit = pct >= threshold
    if not at_limit:
        return False

    if _is_valid_num(quote.get("ask1")):
        return float(quote["ask1"]) <= 0.0
    if _is_valid_num(quote.get("ask1_vol")):
        return float(quote["ask1_vol"]) <= 0.0
    high = quote.get("high")
    if _is_valid_num(high) and float(high) > 0 and price > 0:
        return price >= float(high) - 0.011
    return True


def should_push_vol_pulse_alert(
    event: Mapping[str, Any],
    *,
    quote: Mapping[str, Any] | None = None,
    allow_pos_t: bool | None = None,
    is_blocked: bool = False,
    push_stock_observe: bool = False,
) -> bool:
    """判断量能脉冲事件是否值得微信推送：大盘/指数保留，个股/ETF 默认仅推加仓/正T点与反T点，静音纯观察及涨停封板。"""
    sym = str(event.get("symbol") or "")
    if (sym == MARKET_TOTAL_SYMBOL) or (sym in CORE_INDEX_NAMES):
        return True
    if push_stock_observe:
        return True
    if _is_limit_up_sealed(sym, quote):
        return False
    action_tag, _ = _classify_stock_vol_pulse_action(
        event, quote, allow_pos_t=allow_pos_t, is_blocked=is_blocked
    )
    return action_tag != "观察"


def filter_vol_pulse_events_for_push(
    events: Sequence[Mapping[str, Any]],
    *,
    quotes: Mapping[str, Mapping[str, Any]],
    live_trend_state: Mapping[str, Mapping[str, Any]] | None = None,
    wl_trend_map: Mapping[str, Mapping[str, Any]] | None = None,
    blocked_fn: Callable[[str], bool] | None = None,
    push_stock_observe: bool = False,
) -> list[dict[str, Any]]:
    """过滤拟推送的量能脉冲事件：1) 静音个股/ETF 纯观察；2) 同帧两市已触发同方向时抑制冗余单指数连发。"""
    mkt_dirs = {
        str(ev.get("direction") or "").upper()
        for ev in events
        if str(ev.get("symbol") or "") == MARKET_TOTAL_SYMBOL
    }
    out: list[dict[str, Any]] = []
    for ev in events:
        sym = str(ev.get("symbol") or "")
        direction = str(ev.get("direction") or "").upper()
        if sym in CORE_INDEX_NAMES and direction in mkt_dirs:
            continue
        ev_q = quotes.get(sym)
        ev_st = (live_trend_state or {}).get(sym) or (wl_trend_map or {}).get(sym) or {}
        ev_allow_pos = bool(ev_st.get("allow_pos_t")) if ev_st else None
        ev_blocked = bool(blocked_fn(sym)) if blocked_fn else False
        if not should_push_vol_pulse_alert(
            ev,
            quote=ev_q,
            allow_pos_t=ev_allow_pos,
            is_blocked=ev_blocked,
            push_stock_observe=push_stock_observe,
        ):
            continue
        out.append(dict(ev))
    return out



def format_vol_pulse_alert(
    event: Mapping[str, Any],
    *,
    market_metrics: Mapping[str, Any] | None = None,
    quote: Mapping[str, Any] | None = None,
    allow_pos_t: bool | None = None,
    is_blocked: bool = False,
) -> tuple[str, str]:
    """生成手机端易读的量能脉冲微信标题与正文（大盘/指数给完整看板，个股/ETF精简为加仓/反T定性）。"""
    sym = str(event.get("symbol") or "")
    name = str(event.get("name") or sym)
    dir_label = str(event.get("dir_label") or "量能异动")
    slope = float(event["slope"])
    mult = float(event["window_multiple"])
    time_label = str(event.get("time_label") or "")

    pct_txt = ""
    if quote and _is_valid_num(quote.get("pct")):
        pct_txt = f" {float(quote['pct']):+.2f}%"

    is_market_or_index = (sym == MARKET_TOTAL_SYMBOL) or (sym in CORE_INDEX_NAMES)
    if not is_market_or_index:
        action_tag, action_advice = _classify_stock_vol_pulse_action(
            event, quote, allow_pos_t=allow_pos_t, is_blocked=is_blocked
        )
        title = f"【{action_tag}·{dir_label}】{name}{pct_txt} ({time_label})"
        lines = [f"**判定**：{action_advice}"]
        if quote and _is_valid_num(quote.get("price")) and _is_valid_num(quote.get("pct")):
            price_v = float(quote["price"])
            pct_v = float(quote["pct"])
            vwap_v = float(quote["vwap"]) if _is_valid_num(quote.get("vwap")) else 0.0
            dev_v = (
                float(quote["vwap_dev"])
                if _is_valid_num(quote.get("vwap_dev"))
                else ((price_v / vwap_v - 1.0) * 100.0 if vwap_v > 0 else None)
            )
            dev_txt = f"｜均价偏离 {dev_v:+.2f}%" if dev_v is not None else ""
            lines.append(f"现价 **{price_v:.3f}**（{pct_v:+.2f}%{dev_txt}）")
        pred_txt = (
            f"｜预测全天 {_fmt_yi(event['predicted_full_day_turnover'])}"
            if _is_valid_num(event.get("predicted_full_day_turnover"))
            else ""
        )
        lines.append(f"5m量比 **{mult:.2f}x**（斜率 {slope:+.2f}%/分）{pred_txt}")
        return title, "\n".join(lines)

    title = f"【{dir_label}】{name}{pct_txt} ({time_label})"
    lines = [
        f"### {name} · {dir_label}（{time_label}）",
        "",
        f"- 5分钟边际量比　**{mult:.2f}x**（斜率 **{slope:+.2f}%/分**）",
    ]
    if _is_valid_num(event.get("today_cum_turnover")):
        lines.append(f"- 当日累计成交　**{_fmt_yi(event['today_cum_turnover'])}**")
    if _is_valid_num(event.get("cum_diff")) and _is_valid_num(event.get("cum_ratio_pct")):
        st_cn = _volume_state_cn(str(event.get("volume_state") or ""))
        lines.append(
            f"- 较昨日同期　**{_fmt_yi(event['cum_diff'], signed=True)}**（{float(event['cum_ratio_pct']):+.1f}%，{st_cn}）"
        )
    if _is_valid_num(event.get("predicted_full_day_turnover")):
        lines.append(f"- 贝叶斯全天预测　**{_fmt_yi(event['predicted_full_day_turnover'])}**")

    if quote and _is_valid_num(quote.get("price")) and _is_valid_num(quote.get("pct")):
        lines.append(f"- 当前价格　{float(quote['price']):.3f}（{float(quote['pct']):+.2f}%）")

    if sym != MARKET_TOTAL_SYMBOL and market_metrics:
        m_cur = market_metrics.get("today_cum_turnover")
        m_pred = market_metrics.get("predicted_full_day_turnover")
        m_pct = market_metrics.get("cum_ratio_pct")
        if _is_valid_num(m_cur) and _is_valid_num(m_pred):
            pct_s = f"（较昨 {float(m_pct):+.1f}%）" if _is_valid_num(m_pct) else ""
            lines.extend([
                "",
                "#### 同期两市大盘",
                "",
                f"- 沪深累计　**{_fmt_yi(m_cur)}**{pct_s}",
                f"- 预测全天　**{_fmt_yi(m_pred)}**",
            ])

    return title, "\n".join(lines)


def format_vol_pulse_summary_block(market_metrics: Mapping[str, Any] | None) -> str:
    """生成嵌入午间/尾盘复盘的两市实时量能摘要块。"""
    if not market_metrics or not _is_valid_num(market_metrics.get("today_cum_turnover")):
        return ""
    cur = market_metrics["today_cum_turnover"]
    pred = market_metrics.get("predicted_full_day_turnover")
    diff = market_metrics.get("cum_diff")
    pct = market_metrics.get("cum_ratio_pct")
    st_cn = _volume_state_cn(str(market_metrics.get("volume_state") or ""))
    mult = market_metrics.get("window_multiple")
    slope = market_metrics.get("slope")

    rows = [
        "#### 两市实时量能（沪+深）",
        "",
        f"- 累计成交　**{_fmt_yi(cur)}**（{st_cn}）",
    ]
    if _is_valid_num(diff) and _is_valid_num(pct):
        rows.append(f"- 较昨日同期　**{_fmt_yi(diff, signed=True)}**（{float(pct):+.1f}%）")
    if _is_valid_num(pred):
        rows.append(f"- 贝叶斯全天预测　**{_fmt_yi(pred)}**")
    if _is_valid_num(mult) and _is_valid_num(slope):
        rows.append(f"- 5分钟边际量比　{float(mult):.2f}x（斜率 {float(slope):+.2f}%/分）")
    return "\n".join(rows)


class VolPulseTracker:
    """盘中全量量能跟踪器：管理多日基线缓存、实时分钟累积、指标计算与告警评估。"""

    def __init__(
        self,
        cache_path: str | Path,
        *,
        alert_config: AlertRuleConfig | None = None,
        cooldowns: dict[str, float] | None = None,
        max_history_days: int = DEFAULT_PREDICTION_PROFILE_DAYS,
        fetcher: Callable[[str], dict[str, dict[str, Any]]] | None = None,
    ) -> None:
        self.cache_path = Path(cache_path)
        self.max_history_days = max(1, int(max_history_days))
        self.fetcher = fetcher or fetch_5d_minute_baseline
        self.alert_engine = VolPulseAlertEngine(config=alert_config, cooldowns=cooldowns)
        # history[symbol][date_str] = {"bars": {0..239: float}, "auction_turnover": float|None}
        self.history: dict[str, dict[str, dict[str, Any]]] = {}
        self.today_series: dict[str, dict[int, float]] = {}
        self.today_date: str | None = None
        self.last_volume_state: dict[str, str] = {}
        self.latest_metrics: dict[str, dict[str, Any]] = {}
        self._profile_cache: dict[str, dict[str, Any] | None] = {}
        self._fetched_symbols_for_date: dict[str, set[str]] = {}
        self._load_cache()

    def _load_cache(self) -> None:
        if not self.cache_path.exists():
            return
        try:
            raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            for sym, day_map in raw.items():
                if not isinstance(day_map, dict):
                    continue
                sym_days: dict[str, dict[str, Any]] = {}
                for d, info in day_map.items():
                    if not isinstance(info, dict):
                        continue
                    bars = _to_turnover_map(info.get("bars") or {})
                    if bars:
                        auc = info.get("auction_turnover")
                        sym_days[str(d)] = {
                            "bars": bars,
                            "auction_turnover": float(auc) if _is_valid_num(auc) else None,
                        }
                if sym_days:
                    self.history[str(sym)] = sym_days
        except Exception:
            pass

    def save_cache(self) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        serializable: dict[str, dict[str, Any]] = {}
        for sym, day_map in self.history.items():
            # 每个标的最多保留最近 max_history_days + 2 天
            keep_dates = sorted(day_map.keys())[-(self.max_history_days + 2):]
            serializable[sym] = {
                d: {
                    "bars": {str(k): v for k, v in day_map[d]["bars"].items()},
                    "auction_turnover": day_map[d].get("auction_turnover"),
                }
                for d in keep_dates
            }
        tmp = self.cache_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(serializable, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.cache_path)

    def _reset_if_new_day(self, today_str: str) -> None:
        if self.today_date != today_str:
            self.today_date = today_str
            self.today_series.clear()
            self.last_volume_state.clear()
            self.latest_metrics.clear()
            self._profile_cache.clear()

    def ensure_baselines(self, symbols: Sequence[str], today_str: str) -> None:
        """确保目标标的（含两市聚合底层 sh000001 + sz399106）具备历史 1 分钟基线。"""
        self._reset_if_new_day(today_str)
        fetched_today = self._fetched_symbols_for_date.setdefault(today_str, set())
        req_syms = list(dict.fromkeys(list(MARKET_TOTAL_COMPONENTS) + [s for s in symbols if s != MARKET_TOTAL_SYMBOL]))
        changed = False
        for sym in req_syms:
            if sym in fetched_today:
                continue
            existing = self.history.get(sym, {})
            prev_complete = [d for d, v in existing.items() if d < today_str and len(v.get("bars") or {}) >= 240]
            if not prev_complete:
                fetched = self.fetcher(sym)
                if fetched:
                    sym_map = self.history.setdefault(sym, {})
                    for d, info in fetched.items():
                        if d < today_str:
                            sym_map[d] = info
                        elif d == today_str and info.get("bars"):
                            # 盘中重启时，直接用今日已闭合分时回填 today_series，避免从零冷启动
                            self.today_series.setdefault(sym, {}).update(info["bars"])
                    changed = True
                    self._profile_cache.pop(sym, None)
                    self._profile_cache.pop(MARKET_TOTAL_SYMBOL, None)
            fetched_today.add(sym)
            if len(req_syms) > 2:
                time.sleep(0.05)

        # 回填两市聚合的今日已闭合分时（如果重启于盘中）
        sh_today = self.today_series.get(MARKET_TOTAL_COMPONENTS[0], {})
        sz_today = self.today_series.get(MARKET_TOTAL_COMPONENTS[1], {})
        if sh_today and sz_today:
            self.today_series.setdefault(MARKET_TOTAL_SYMBOL, {}).update(
                aggregate_market_total_series(sh_today, sz_today)
            )
        if changed:
            self.save_cache()

    def _get_prev_day_data(self, symbol: str, today_str: str) -> tuple[dict[int, float], float | None, float | None]:
        """返回 (prev_bars, prev_full_day_turnover, prev_auction_turnover)。"""
        if symbol == MARKET_TOTAL_SYMBOL:
            sh_days = self.history.get(MARKET_TOTAL_COMPONENTS[0], {})
            sz_days = self.history.get(MARKET_TOTAL_COMPONENTS[1], {})
            common = sorted(
                d for d in (set(sh_days.keys()) & set(sz_days.keys()))
                if d < today_str and len(sh_days[d].get("bars") or {}) >= 240 and len(sz_days[d].get("bars") or {}) >= 240
            )
            if not common:
                return {}, None, None
            prev_d = common[-1]
            bars = aggregate_market_total_series(sh_days[prev_d]["bars"], sz_days[prev_d]["bars"])
            sh_auc = sh_days[prev_d].get("auction_turnover")
            sz_auc = sz_days[prev_d].get("auction_turnover")
            auc = (float(sh_auc) + float(sz_auc)) if (_is_valid_num(sh_auc) and _is_valid_num(sz_auc)) else None
            return bars, bars.get(239), auc

        sym_days = self.history.get(symbol, {})
        valid = sorted(d for d, v in sym_days.items() if d < today_str and len(v.get("bars") or {}) >= 240)
        if not valid:
            return {}, None, None
        prev_d = valid[-1]
        bars = sym_days[prev_d]["bars"]
        return bars, bars.get(239), sym_days[prev_d].get("auction_turnover")

    def _get_prediction_profile(self, symbol: str, today_str: str) -> dict[str, Any] | None:
        if symbol in self._profile_cache:
            return self._profile_cache[symbol]

        days_input: list[dict[str, Any]] = []
        if symbol == MARKET_TOTAL_SYMBOL:
            sh_days = self.history.get(MARKET_TOTAL_COMPONENTS[0], {})
            sz_days = self.history.get(MARKET_TOTAL_COMPONENTS[1], {})
            common = sorted(
                d for d in (set(sh_days.keys()) & set(sz_days.keys()))
                if d < today_str and len(sh_days[d].get("bars") or {}) >= 240 and len(sz_days[d].get("bars") or {}) >= 240
            )[-self.max_history_days:]
            for d in common:
                bars = aggregate_market_total_series(sh_days[d]["bars"], sz_days[d]["bars"])
                sh_auc = sh_days[d].get("auction_turnover")
                sz_auc = sz_days[d].get("auction_turnover")
                auc = (float(sh_auc) + float(sz_auc)) if (_is_valid_num(sh_auc) and _is_valid_num(sz_auc)) else None
                days_input.append({"bars": bars, "auction_turnover": auc})
        else:
            sym_days = self.history.get(symbol, {})
            valid = sorted(
                d for d, v in sym_days.items()
                if d < today_str and len(v.get("bars") or {}) >= 240
            )[-self.max_history_days:]
            for d in valid:
                days_input.append({
                    "bars": sym_days[d]["bars"],
                    "auction_turnover": sym_days[d].get("auction_turnover"),
                })

        prof = build_prediction_profile(days_input)
        self._profile_cache[symbol] = prof
        return prof

    def _record_today_point(self, symbol: str, minute_idx: int, cum_turnover: float) -> None:
        series = self.today_series.setdefault(symbol, {})
        prev_val = series.get(minute_idx)
        # 同分钟内只增不减（防偶发回退脏包）
        if prev_val is None or cum_turnover >= prev_val:
            series[minute_idx] = cum_turnover

    def update_and_evaluate(
        self,
        *,
        quotes: Mapping[str, Mapping[str, Any]],
        now_dt: datetime,
        today_str: str,
        monitored_symbols: Sequence[tuple[str, str]],
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        """消费一帧实时行情，更新分钟序列，评估全部标的并返还本帧触发的告警列表。

        monitored_symbols: [(symbol, display_name), ...]（不含 MARKET_TOTAL，内部自动首位评估 MARKET_TOTAL）
        """
        self._reset_if_new_day(today_str)
        mapped = dt_to_minute_index_and_elapsed(now_dt)
        if mapped is None:
            return []
        minute_idx, elapsed_sec = mapped
        ts = float(now_ts) if now_ts is not None else now_dt.timestamp()

        # 1. 先聚合沪深两市总成交额
        mkt_snap = aggregate_market_total_snapshot(
            quotes.get(MARKET_TOTAL_COMPONENTS[0]),
            quotes.get(MARKET_TOTAL_COMPONENTS[1]),
        )
        if not mkt_snap["degraded"] and mkt_snap["cum_turnover"] is not None:
            self._record_today_point(MARKET_TOTAL_SYMBOL, minute_idx, mkt_snap["cum_turnover"])

        # 2. 更新各单标的今日分钟点
        targets: list[tuple[str, str]] = [(MARKET_TOTAL_SYMBOL, MARKET_TOTAL_NAME)]
        seen = {MARKET_TOTAL_SYMBOL}
        for sym, nm in monitored_symbols:
            if sym in seen:
                continue
            seen.add(sym)
            targets.append((sym, nm))
            amt = _extract_quote_turnover_yuan(quotes.get(sym))
            if amt is not None:
                self._record_today_point(sym, minute_idx, amt)

        # 3. 逐标的评估能量指标与告警
        triggered_events: list[dict[str, Any]] = []
        for sym, nm in targets:
            is_mkt = sym == MARKET_TOTAL_SYMBOL
            degraded = bool(mkt_snap["degraded"]) if is_mkt else (sym not in quotes)
            cur_amt = mkt_snap["cum_turnover"] if is_mkt else _extract_quote_turnover_yuan(quotes.get(sym))
            prev_bars, prev_full, prev_auc = self._get_prev_day_data(sym, today_str)
            if not prev_bars:
                continue
            profile = self._get_prediction_profile(sym, today_str)
            metrics = evaluate_energy(
                self.today_series.get(sym, {}),
                prev_bars,
                minute_idx,
                current_today_cum_turnover=cur_amt,
                elapsed_seconds=elapsed_sec,
                prev_full_day_turnover=prev_full,
                prev_auction_turnover=prev_auc,
                prediction_profile=profile,
                slope_window=self.alert_engine.config.slope_window,
            )
            prev_state = self.last_volume_state.get(sym)
            self.latest_metrics[sym] = metrics
            res = self.alert_engine.evaluate(
                symbol=sym,
                name=nm,
                trade_date=today_str,
                now_ts=ts,
                metrics=metrics,
                degraded=degraded,
                prev_volume_state=prev_state,
            )
            if metrics["volume_state"] != "UNAVAILABLE":
                self.last_volume_state[sym] = metrics["volume_state"]
            if res["triggered"] and res["event"] is not None:
                triggered_events.append(res["event"])

        # 收盘闭合（minute_idx == 239 且 elapsed >= 55s）落盘当日完整分钟线，供次日多日模板使用
        if minute_idx == 239 and elapsed_sec >= 55.0:
            self.flush_today_to_history(today_str)

        return triggered_events

    def flush_today_to_history(self, today_str: str) -> None:
        """将当日已采集完整（240根）的单标的分钟序列归档到本地多日缓存。"""
        changed = False
        for sym, bars in self.today_series.items():
            if sym == MARKET_TOTAL_SYMBOL:
                continue
            if len(bars) >= 240:
                self.history.setdefault(sym, {})[today_str] = {
                    "bars": dict(bars),
                    "auction_turnover": None,
                }
                changed = True
        if changed:
            self.save_cache()
