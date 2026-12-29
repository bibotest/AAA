"""离线单元测试：aaa_core.vol_pulse 全量量能预测与缩转放脉冲引擎。"""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from aaa_core.vol_pulse import (
    AlertRuleConfig,
    BJ_TZ,
    MARKET_TOTAL_SYMBOL,
    VolPulseAlertEngine,
    VolPulseTracker,
    aggregate_market_total_series,
    aggregate_market_total_snapshot,
    align_prev_cum_turnover,
    build_prediction_profile,
    compute_bayesian_full_day_prediction,
    compute_ols_slope,
    dt_to_minute_index_and_elapsed,
    evaluate_energy,
    filter_vol_pulse_events_for_push,
    format_vol_pulse_alert,
    format_vol_pulse_summary_block,
    should_push_vol_pulse_alert,
    hhmm_to_minute_index,
    minute_index_to_label,
    parse_eastmoney_trends2_payload,
    parse_tencent_day_query_payload,
)


def _linear_day(full_day: float, auction: float = 0.0) -> dict[int, float]:
    """构造均匀递增的 240 根分钟累计成交额序列。"""
    step = (full_day - auction) / 240.0
    return {m: auction + step * (m + 1) for m in range(240)}


class VolPulseTest(unittest.TestCase):
    def test_clock_and_hhmm_mapping(self):
        self.assertIsNone(hhmm_to_minute_index("0930"))
        self.assertEqual(hhmm_to_minute_index("0931"), 0)
        self.assertEqual(hhmm_to_minute_index("1130"), 119)
        self.assertIsNone(hhmm_to_minute_index("1300"))
        self.assertEqual(hhmm_to_minute_index("1301"), 120)
        self.assertEqual(hhmm_to_minute_index("1500"), 239)
        self.assertIsNone(hhmm_to_minute_index("1505"))

        self.assertEqual(minute_index_to_label(0), "09:31")
        self.assertEqual(minute_index_to_label(119), "11:30")
        self.assertEqual(minute_index_to_label(120), "13:01")
        self.assertEqual(minute_index_to_label(239), "15:00")

        self.assertEqual(dt_to_minute_index_and_elapsed(datetime(2026, 12, 24, 9, 30, 15, tzinfo=BJ_TZ)), (0, 15.0))
        self.assertEqual(dt_to_minute_index_and_elapsed(datetime(2026, 12, 24, 11, 30, 0, tzinfo=BJ_TZ)), (119, 60.0))
        self.assertIsNone(dt_to_minute_index_and_elapsed(datetime(2026, 12, 24, 12, 15, 0, tzinfo=BJ_TZ)))
        self.assertEqual(dt_to_minute_index_and_elapsed(datetime(2026, 12, 24, 13, 0, 30, tzinfo=BJ_TZ)), (120, 30.0))
        self.assertEqual(dt_to_minute_index_and_elapsed(datetime(2026, 12, 24, 15, 0, 10, tzinfo=BJ_TZ)), (239, 60.0))

    def test_linear_interpolation_prev_cum(self):
        prev = {0: 100.0, 1: 160.0}
        # t=0 未闭合，依赖 prev_auction_turnover，缺失不补零
        self.assertIsNone(align_prev_cum_turnover(prev, 0, 30.0, prev_auction_turnover=None))
        self.assertAlmostEqual(align_prev_cum_turnover(prev, 0, 30.0, prev_auction_turnover=40.0), 70.0)
        # t=1 已过 30 秒，插值 100 + 0.5 * 60 = 130
        self.assertAlmostEqual(align_prev_cum_turnover(prev, 1, 30.0), 130.0)
        # t=1 已闭合（60秒）直接取 160
        self.assertAlmostEqual(align_prev_cum_turnover(prev, 1, 60.0), 160.0)

    def test_bayesian_full_day_prediction(self):
        # 平量无偏：w=0.1, today=100, base=1000 -> 预测严格等于 1000
        self.assertAlmostEqual(
            compute_bayesian_full_day_prediction(100.0, 1000.0, 0.1, prior_strength=0.12),
            1000.0,
        )
        # 收盘零误差：w=1.0 -> 预测严格等于 today
        self.assertAlmostEqual(
            compute_bayesian_full_day_prediction(1234.5, 1000.0, 1.0, prior_strength=0.12),
            1234.5,
        )
        # 开盘爆量 2 倍（w=0.05, today=100, base=1000）：
        # 传统外推=2000，贝叶斯收缩 α=0.05/0.17≈0.2941 -> 温和预测约 1329.4
        pred = compute_bayesian_full_day_prediction(100.0, 1000.0, 0.05, prior_strength=0.12)
        self.assertGreater(pred, 1000.0)
        self.assertLess(pred, 1400.0)

    def test_prediction_profile_requires_complete_240(self):
        incomplete = {"bars": {m: float(m + 1) for m in range(200)}, "auction_turnover": 1.0}
        self.assertIsNone(build_prediction_profile([incomplete]))
        day1 = {"bars": _linear_day(10000e8, 200e8), "auction_turnover": 200e8}
        day2 = {"bars": _linear_day(14000e8, 280e8), "auction_turnover": 280e8}
        prof = build_prediction_profile([incomplete, day1, day2])
        self.assertIsNotNone(prof)
        self.assertEqual(prof["sample_days"], 2)
        self.assertAlmostEqual(prof["avg_full_day_turnover"], 12000e8)
        self.assertAlmostEqual(prof["minute_shares"][239], 1.0)
        self.assertAlmostEqual(prof["avg_auction_share"], 0.02)

    def test_ols_slope_and_energy_surge_shrink(self):
        self.assertAlmostEqual(compute_ols_slope([(1, 10), (2, 20), (3, 30)]), 10.0)
        prev = _linear_day(24000e8)
        # 构造前 5 分钟缩量，随后 5 分钟（idx 6..10）边际量比加速放大触发 SURGE
        today = {m: prev[m] * 0.8 for m in range(240)}
        # 从 minute 6 开始单分钟成交额逐分钟加速放大
        base_bar = 100e8
        cur = today[5]
        for idx, mult in [(6, 1.2), (7, 1.6), (8, 2.2), (9, 2.8), (10, 3.6)]:
            cur += base_bar * mult
            today[idx] = cur

        metrics = evaluate_energy(
            today,
            prev,
            10,
            elapsed_seconds=60.0,
            prev_full_day_turnover=prev[239],
            slope_window=5,
        )
        self.assertIsNotNone(metrics["window_multiple"])
        self.assertGreater(metrics["window_multiple"], 1.5)
        self.assertIsNotNone(metrics["slope"])
        self.assertGreater(metrics["slope"], 3.0)

        engine = VolPulseAlertEngine()
        # 冷启动保护：minute_index < 5 不触发
        cold = engine.evaluate(
            symbol=MARKET_TOTAL_SYMBOL,
            name="沪深两市",
            trade_date="2026-12-24",
            now_ts=1000.0,
            metrics={**metrics, "minute_index": 4},
        )
        self.assertFalse(cold["triggered"])
        self.assertEqual(cold["skip_reason"], "COLD_START")

        # 正常触发，且因为前态为 SHRINKING，应识别为「缩转放脉冲」
        res = engine.evaluate(
            symbol=MARKET_TOTAL_SYMBOL,
            name="沪深两市",
            trade_date="2026-12-24",
            now_ts=2000.0,
            metrics=metrics,
            prev_volume_state="SHRINKING",
        )
        self.assertTrue(res["triggered"])
        self.assertEqual(res["direction"], "SURGE")
        self.assertTrue(res["event"]["is_shrink_to_expand"])
        self.assertEqual(res["event"]["dir_label"], "缩转放脉冲")

        # 5 分钟内同方向进入冷却
        cd = engine.evaluate(
            symbol=MARKET_TOTAL_SYMBOL,
            name="沪深两市",
            trade_date="2026-12-24",
            now_ts=2120.0,
            metrics=metrics,
        )
        self.assertFalse(cd["triggered"])
        self.assertEqual(cd["skip_reason"], "COOLDOWN")

        # 5 分钟后恢复可触发
        after_cd = engine.evaluate(
            symbol=MARKET_TOTAL_SYMBOL,
            name="沪深两市",
            trade_date="2026-12-24",
            now_ts=2301.0,
            metrics=metrics,
        )
        self.assertTrue(after_cd["triggered"])

    def test_shrink_alert_and_opposite_direction_no_block(self):
        engine = VolPulseAlertEngine(AlertRuleConfig(cooldown_minutes=5))
        surge_m = {"minute_index": 20, "slope_window": 5, "slope": 4.2, "window_multiple": 1.8, "cum_ratio": 0.12, "cum_ratio_pct": 12.0, "volume_state": "EXPANDING"}
        shrink_m = {"minute_index": 21, "slope_window": 5, "slope": -4.5, "window_multiple": 0.55, "cum_ratio": -0.08, "cum_ratio_pct": -8.0, "volume_state": "SHRINKING"}
        r1 = engine.evaluate(symbol="sh000001", name="上证指数", trade_date="2026-12-24", now_ts=1000.0, metrics=surge_m)
        self.assertTrue(r1["triggered"])
        self.assertEqual(r1["direction"], "SURGE")
        # 1 分钟后反方向 SHRINK 应立即触发，不受 SURGE 冷却影响
        r2 = engine.evaluate(symbol="sh000001", name="上证指数", trade_date="2026-12-24", now_ts=1060.0, metrics=shrink_m)
        self.assertTrue(r2["triggered"])
        self.assertEqual(r2["direction"], "SHRINK")
        self.assertEqual(r2["event"]["dir_label"], "快速缩量")

    def test_market_total_aggregation_and_degradation(self):
        sh = {"quote_date": "20261224", "amt_yuan": 6000e8}
        sz = {"quote_date": "20261224", "amt_yuan": 7200e8}
        ok = aggregate_market_total_snapshot(sh, sz)
        self.assertFalse(ok["degraded"])
        self.assertAlmostEqual(ok["cum_turnover"], 13200e8)

        # 单边缺失显式降级，不补零
        miss = aggregate_market_total_snapshot(sh, None)
        self.assertTrue(miss["degraded"])
        self.assertEqual(miss["reason"], "MISSING_SZ")
        self.assertIsNone(miss["cum_turnover"])

        # 日期不对齐降级
        mismatch = aggregate_market_total_snapshot(sh, {"quote_date": "20261223", "amt_yuan": 7200e8})
        self.assertTrue(mismatch["degraded"])
        self.assertEqual(mismatch["reason"], "TRADE_DATE_MISMATCH")

        series = aggregate_market_total_series({0: 10.0, 1: 20.0}, {0: 15.0, 2: 30.0})
        self.assertEqual(series, {0: 25.0})

    def test_parsers_tencent_and_eastmoney(self):
        tx_payload = {
            "data": {
                "sh000001": {
                    "data": [
                        {
                            "date": "20261223",
                            "data": [
                                "0930 3300.0 100 1000000",
                                "0931 3301.0 200 2500000",
                                "1130 3310.0 500 9000000",
                                "1300 3310.0 500 9000000",  # 午休重复点应丢弃
                                "1301 3312.0 550 9800000",
                                "1500 3320.0 900 15000000",
                                "1505 3320.0 905 15100000",  # 盘后固定价格交易应丢弃
                            ],
                        }
                    ]
                }
            }
        }
        parsed_tx = parse_tencent_day_query_payload(tx_payload, "sh000001")
        day = parsed_tx["2026-12-23"]
        self.assertAlmostEqual(day["auction_turnover"], 1000000.0)
        self.assertEqual(set(day["bars"].keys()), {0, 119, 120, 239})
        self.assertAlmostEqual(day["bars"][239], 15000000.0)

        em_payload = {
            "data": {
                "trends": [
                    "2026-12-23 09:30,0,3300,3300,3300,100,1000000,3300",
                    "2026-12-23 09:31,0,3301,3301,3300,100,1500000,3300",
                    "2026-12-23 15:00,0,3320,3320,3319,200,2000000,3320",
                ]
            }
        }
        parsed_em = parse_eastmoney_trends2_payload(em_payload)
        em_day = parsed_em["2026-12-23"]
        self.assertAlmostEqual(em_day["auction_turnover"], 1000000.0)
        self.assertAlmostEqual(em_day["bars"][0], 2500000.0)
        self.assertAlmostEqual(em_day["bars"][239], 4500000.0)

    def test_tracker_end_to_end_and_wechat_formatting(self):
        prev_sh = _linear_day(6000e8, 120e8)
        prev_sz = _linear_day(6000e8, 120e8)

        def fake_fetcher(sym: str):
            if sym == "sh000001":
                return {"2026-12-23": {"bars": prev_sh, "auction_turnover": 120e8}}
            if sym == "sz399106":
                return {"2026-12-23": {"bars": prev_sz, "auction_turnover": 120e8}}
            return {}

        with tempfile.TemporaryDirectory() as td:
            cache_file = Path(td) / "vol_pulse_history.json"
            tracker = VolPulseTracker(cache_file, fetcher=fake_fetcher)
            tracker.ensure_baselines(["sh000001"], "2026-12-24")
            self.assertTrue(cache_file.exists())

            # 模拟 09:30..09:35 缩量，随后 09:36..09:40 急放量触发缩转放脉冲
            base_sh_step = (6000e8 - 120e8) / 240.0
            sh_cum, sz_cum = 90e8, 90e8
            triggered_all = []
            for m in range(11):
                mult = 0.7 if m <= 5 else (1.0 + (m - 5) * 0.65)
                sh_cum += base_sh_step * mult
                sz_cum += base_sh_step * mult
                dt = datetime(2026, 12, 24, 9, 30 + m, 59, tzinfo=BJ_TZ)
                quotes = {
                    "sh000001": {"quote_date": "20261224", "amt_yuan": sh_cum, "price": 3350.0, "pct": 0.45},
                    "sz399106": {"quote_date": "20261224", "amt_yuan": sz_cum, "price": 2000.0, "pct": 0.60},
                }
                evs = tracker.update_and_evaluate(
                    quotes=quotes,
                    now_dt=dt,
                    today_str="2026-12-24",
                    monitored_symbols=[("sh000001", "上证指数")],
                    now_ts=dt.timestamp(),
                )
                triggered_all.extend(evs)

            self.assertTrue(any(e["symbol"] == MARKET_TOTAL_SYMBOL and e["direction"] == "SURGE" for e in triggered_all))
            mkt_ev = next(e for e in triggered_all if e["symbol"] == MARKET_TOTAL_SYMBOL)
            title, body = format_vol_pulse_alert(mkt_ev, market_metrics=tracker.latest_metrics[MARKET_TOTAL_SYMBOL])
            self.assertIn("沪深两市", title)
            self.assertIn("5分钟边际量比", body)
            self.assertIn("贝叶斯全天预测", body)

            summary = format_vol_pulse_summary_block(tracker.latest_metrics[MARKET_TOTAL_SYMBOL])
            self.assertIn("两市实时量能", summary)
            self.assertIn("贝叶斯全天预测", summary)

    def test_stock_alert_concise_action_judgment(self):
        base_ev = {
            "symbol": "sz300674",
            "name": "宇信科技",
            "direction": "SURGE",
            "dir_label": "缩转放脉冲",
            "slope": 8.4,
            "window_multiple": 2.35,
            "time_label": "10:18",
            "predicted_full_day_turnover": 21.85e8,
        }
        # 多头且刚站稳均价 -> 加仓/正T点，不含大盘冗余块
        t1, b1 = format_vol_pulse_alert(
            base_ev,
            quote={"price": 23.20, "vwap": 22.95, "pct": 2.20},
            allow_pos_t=True,
            is_blocked=False,
        )
        self.assertIn("加仓/正T点", t1)
        self.assertIn("偏加仓/正T", b1)
        self.assertNotIn("同期两市大盘", b1)

        # 弱势趋势放量反抽 -> 反T点
        t2, b2 = format_vol_pulse_alert(
            base_ev,
            quote={"price": 23.20, "vwap": 22.95, "pct": 2.20},
            allow_pos_t=False,
            is_blocked=False,
        )
        self.assertIn("反T点", t2)
        self.assertIn("禁加仓", b2)

        # 高位缩量滞涨 -> 反T点
        shrink_ev = dict(base_ev, direction="SHRINK", dir_label="急缩量", slope=-4.5, window_multiple=0.55)
        t3, b3 = format_vol_pulse_alert(
            shrink_ev,
            quote={"price": 24.00, "vwap": 23.30, "pct": 4.50},
            allow_pos_t=True,
            is_blocked=False,
        )
        self.assertIn("反T点", t3)
        self.assertIn("高位缩量滞涨", b3)

    def test_vol_pulse_noise_filtering_and_market_dedup(self):
        quotes = {
            "sh588170": {"price": 0.710, "vwap": 0.720, "pct": -3.50},
            "sz300674": {"price": 23.20, "vwap": 22.95, "pct": 2.20},
        }
        obs_ev = {"symbol": "sh588170", "name": "科创半导ETF", "direction": "SURGE", "slope": 12.0, "window_multiple": 2.1}
        act_ev = {"symbol": "sz300674", "name": "宇信科技", "direction": "SURGE", "slope": 10.0, "window_multiple": 2.2}
        mkt_ev = {"symbol": MARKET_TOTAL_SYMBOL, "name": "沪深两市", "direction": "SURGE", "slope": 10.0, "window_multiple": 1.6}
        cyb_ev = {"symbol": "sz399006", "name": "创业板指", "direction": "SURGE", "slope": 12.0, "window_multiple": 1.7}

        self.assertFalse(should_push_vol_pulse_alert(obs_ev, quote=quotes["sh588170"], allow_pos_t=False, is_blocked=True))
        self.assertTrue(should_push_vol_pulse_alert(act_ev, quote=quotes["sz300674"], allow_pos_t=True, is_blocked=False))

        kept = filter_vol_pulse_events_for_push(
            [mkt_ev, cyb_ev, obs_ev, act_ev],
            quotes=quotes,
            live_trend_state={"sz300674": {"allow_pos_t": True}, "sh588170": {"allow_pos_t": False}},
            blocked_fn=lambda s: s == "sh588170",
        )
        self.assertEqual([e["symbol"] for e in kept], [MARKET_TOTAL_SYMBOL, "sz300674"])

        kept_idx = filter_vol_pulse_events_for_push([cyb_ev], quotes=quotes)
        self.assertEqual([e["symbol"] for e in kept_idx], ["sz399006"])

        # 涨停封板静音（如通鼎互联 +9.99% 封板），但 20cm 未涨停（如维宏 +8.25%）仍保留
        sealed_q = {"price": 13.54, "vwap": 13.00, "pct": 9.99, "high": 13.54}
        open_20cm_q = {"price": 67.34, "vwap": 65.45, "pct": 8.25, "high": 69.69}
        sealed_ev = {"symbol": "sz002491", "name": "通鼎互联", "direction": "SHRINK", "slope": -12.0, "window_multiple": 0.40}
        weihong_ev = {"symbol": "sz300508", "name": "维宏股份", "direction": "SURGE", "slope": 20.0, "window_multiple": 1.60}
        self.assertFalse(should_push_vol_pulse_alert(sealed_ev, quote=sealed_q, allow_pos_t=True))
        self.assertTrue(should_push_vol_pulse_alert(weihong_ev, quote=open_20cm_q, allow_pos_t=True))
        # 炸板（现价低于日高或卖一有挂单）不静音
        broken_q = {"price": 13.54, "vwap": 13.00, "pct": 9.99, "ask1": 13.54}
        self.assertTrue(should_push_vol_pulse_alert(sealed_ev, quote=broken_q, allow_pos_t=True))


if __name__ == "__main__":
    unittest.main()
