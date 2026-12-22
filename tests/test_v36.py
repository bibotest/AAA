"""V3.6 离线单元测试：覆盖 DIP 状态修复、60m MA55 压力方向、板块异动雷达、分钟K重采样分析。"""
import unittest

import sector_radar as sr
import sync_daily_minutes as sm


class V36UnitTest(unittest.TestCase):
    def test_detect_sector_anomalies(self):
        boards = [
            {"code": "BK01", "name": "网络安全", "type": "概念", "pct": 3.5, "amt_yi": 180.0},
            {"code": "BK02", "name": "银行", "type": "行业", "pct": 0.4, "amt_yi": 200.0},
        ]
        hits = sr.detect_sector_anomalies(boards, {"BK01": 2.4, "BK02": 0.2})
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["code"], "BK01")
        self.assertAlmostEqual(hits[0]["delta"], 1.1)

    def test_pick_board_leaders_anti_chase(self):
        constituents = [
            {"code": "688489", "name": "三未信安", "price": 55.8, "pct": 20.0, "amt_yi": 4.7, "above_mid": True},
            {"code": "002268", "name": "电科网安", "price": 28.5, "pct": 3.4, "amt_yi": 12.0, "above_mid": True},
            {"code": "300999", "name": "高位追涨", "price": 50.0, "pct": 4.2, "amt_yi": 8.0, "above_mid": True},
            {"code": "000001", "name": "缩量小票", "price": 10.0, "pct": 2.5, "amt_yi": 0.6, "above_mid": True},
        ]
        low_pos = {"002268": 4.5, "000001": 1.2}
        bench, picks = sr.pick_board_leaders(constituents, low_pos, max_picks=2)
        self.assertEqual(bench["code"], "688489")
        self.assertEqual([p["code"] for p in picks], ["002268"])

    def test_parse_and_analyze_1m(self):
        klines = [
            "2026-12-21 09:31,10.00,10.10,10.15,9.95,1000,1005000.0,2.0",
            "2026-12-21 09:32,10.10,10.20,10.25,10.08,1200,1220000.0,1.7",
            "2026-12-21 09:36,10.20,10.30,10.32,10.18,1500,1540000.0,1.4",
        ]
        res = sm.parse_and_analyze_1m(klines, target_date="2026-12-21")
        self.assertIsNotNone(res)
        self.assertEqual(res["bars_1m"], 3)
        self.assertEqual(res["bars_5m"], 2)
        self.assertAlmostEqual(res["intraday_ret"], 3.0)
        self.assertEqual(res["high_time"], "09:36")

    def test_simulate_holding_v36_dip_and_exit(self):
        klines = [
            "2026-12-21 09:31,100.0,100.0,100.5,99.5,1000,10000000.0,1.0",
            "2026-12-21 10:15,99.0,98.9,99.2,98.8,1000,9890000.0,0.4",
            "2026-12-21 11:00,100.5,101.2,101.5,100.2,1000,10120000.0,1.3",
            "2026-12-21 11:05,100.0,99.8,100.1,99.7,1000,9980000.0,0.4",
            "2026-12-21 15:00,99.0,98.5,99.1,98.4,1000,9850000.0,0.7",
        ]
        res = sm.parse_and_analyze_1m(klines, target_date="2026-12-21")
        sim = sm.simulate_holding_v36(
            res["df_1m"], prev_close=100.0, rebound=True, allow_pos_t=False, weight_pct=30.0
        )
        self.assertGreater(sim["t_alpha_acct"], 0.0)
        self.assertTrue(any("B反水下正T" in s for s in sim["signals"]))
        self.assertTrue(any("正T兑现" in s for s in sim["signals"]))

    def test_lot_sizing_star_and_main(self):
        import lot_sizing as ls
        s_star, msg_star = ls.calc_sell_plan('sh688521', 233, 0.5)
        self.assertEqual(s_star, 233)
        self.assertIn('200股', msg_star)
        b_star_no, _ = ls.calc_buy_plan('sh688521', 90.8, 10000)
        self.assertEqual(b_star_no, 0)
        s_main, _ = ls.calc_sell_plan('sz300502', 600, 0.5)
        self.assertEqual(s_main, 300)
        b_main, _ = ls.calc_buy_plan('sz300502', 195.5, 20000)
        self.assertEqual(b_main, 100)

    def test_secid_mapping(self):
        self.assertEqual(sm.to_em_secid("sh588170"), "1.588170")
        self.assertEqual(sm.to_em_secid("sz300502"), "0.300502")
        self.assertEqual(sm.to_em_secid("688521.SH"), "1.688521")



    def test_collect_target_codes_core_pool_sources(self):
        targets = sm.collect_target_codes(
            full_market=False,
            include_market_hot=True,
            zt_fetcher=lambda: [("002268", "电科网安"), ("688489", "三未信安")],
            sector_fetcher=lambda: [("688489", "三未信安"), ("300502", "新易盛")],
        )
        sids = [sid for sid, _ in targets]
        self.assertIn("0.002268", sids)
        self.assertIn("1.688489", sids)
        self.assertIn("0.300502", sids)
        self.assertEqual(len(sids), len(set(sids)))



    def test_parse_tencent_minute_query(self):
        payload = {
            "data": {
                "sz300502": {
                    "qt": {"sz300502": ["51", "新易盛"]},
                    "data": {
                        "date": "20261221",
                        "data": [
                            "0930 100.00 100 1000000.00",
                            "0931 101.00 250 2515000.00",
                        ],
                    },
                }
            }
        }
        name, klines = sm._parse_tencent_minute_query(payload, "sz300502")
        self.assertEqual(name, "新易盛")
        self.assertEqual(len(klines), 2)
        res = sm.parse_and_analyze_1m(klines, target_date="2026-12-21")
        self.assertIsNotNone(res)
        self.assertAlmostEqual(res["close"], 101.0)
        self.assertAlmostEqual(res["vwap"], 100.6, places=2)


    def test_before_date_point_in_time(self):
        import sqlite3
        import trend_model_lab as tml
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE daily_bars (symbol TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL)")
        conn.executemany(
            "INSERT INTO daily_bars VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("300502.SZ", "2026-12-18", 195.0, 199.0, 194.0, 197.49, 10000),
                ("300502.SZ", "2026-12-21", 198.0, 200.0, 194.8, 195.50, 8000),
            ],
        )
        df_before = tml.load_daily(conn, "300502.SZ", False, before_date="2026-12-21")
        self.assertEqual(list(df_before["trade_date"]), ["2026-12-18"])
        df_all = tml.load_daily(conn, "300502.SZ", False)
        self.assertEqual(list(df_all["trade_date"]), ["2026-12-18", "2026-12-21"])

    def test_chi_pool_integration(self) -> None:
        import chi_pool
        import sync_daily_minutes as sdm
        stocks = chi_pool.get_chi_stocks()
        self.assertEqual(len(stocks), 12)
        self.assertEqual(chi_pool.format_chi_badge("sz300461"), "【池哥哥同观点】")
        self.assertEqual(chi_pool.format_chi_badge("sz300502"), "")
        block = chi_pool.format_chi_auction_block(
            {"sz300461": {"open": 30.0, "gap_pct": 6.5}, "sh605118": {"open": 20.0, "gap_pct": 1.1}, "sz002530": {"open": 10.0, "gap_pct": 2.2}},
            cash_pct=4.0,
            swap_hint="优先可卖弱势旧仓：新易盛(-1.20%)",
        )
        self.assertIn("田中精机", block)
        self.assertIn("[高开防追·仅观察]", block)
        self.assertIn("[★底部承接·可买/可换仓]", block)
        self.assertIn("[★高确定性·可买/可换仓]", block)
        self.assertIn("确定性买入/换仓提醒", block)
        self.assertIn("允许直接卖出/减仓弱势旧仓置换买入", block)
        targets = sdm.collect_target_codes(include_market_hot=False)
        secids = {sid for sid, _ in targets}
        self.assertIn("0.300461", secids)
        self.assertIn("1.605118", secids)


    def test_ma55_60m_two_bar_break_alerts_once_and_resets(self) -> None:
        import intraday_minute_monitor as imm
        st = {"state": "趋势持有/共振", "c_sig": "HOLD", "d_sig": "HOLD", "d_ok": True, "below60_cnt": 0, "below60_alerted": False}
        # Bar 1 below 60m MA55 -> no alert yet, c_sig flips CASH
        trig1, _, _, _ = imm.evaluate_ma55_break_transition(
            st, d_ok_now=True, m60_ok_now=False, m15_ok_now=False,
            is_60m_bar=True, price=99.0, m60_ma_live=100.0, d_ma_live=95.0,
        )
        self.assertFalse(trig1)
        self.assertEqual(st["below60_cnt"], 1)
        self.assertEqual(st["ma55_60m"], 100.0)
        self.assertEqual(st["ma55_d"], 95.0)
        # Bar 2 below 60m MA55 -> MUST alert even though prev c_sig was CASH!
        trig2, reason2, _, _ = imm.evaluate_ma55_break_transition(
            st, d_ok_now=True, m60_ok_now=False, m15_ok_now=False,
            is_60m_bar=True, price=98.5, m60_ma_live=100.0, d_ma_live=95.0,
        )
        self.assertTrue(trig2)
        self.assertIn("连续2根60m", reason2)
        # Bar 3 below 60m MA55 -> must NOT spam
        trig3, _, _, _ = imm.evaluate_ma55_break_transition(
            st, d_ok_now=True, m60_ok_now=False, m15_ok_now=False,
            is_60m_bar=True, price=98.0, m60_ma_live=100.0, d_ma_live=95.0,
        )
        self.assertFalse(trig3)
        # Recovery above 60m MA55 -> resets counter and alert flag
        trig4, _, _, _ = imm.evaluate_ma55_break_transition(
            st, d_ok_now=True, m60_ok_now=True, m15_ok_now=True,
            is_60m_bar=True, price=101.0, m60_ma_live=100.0, d_ma_live=95.0,
        )
        self.assertFalse(trig4)
        self.assertEqual(st["below60_cnt"], 0)
        self.assertFalse(st["below60_alerted"])

    def test_resample_ashare_60m_exactly_four_bars(self) -> None:
        import pandas as pd
        import sync_daily_minutes as sdm
        times = [
            "2026-12-21 09:25", "2026-12-21 09:30", "2026-12-21 10:30",
            "2026-12-21 10:31", "2026-12-21 11:30", "2026-12-21 13:00",
            "2026-12-21 14:00", "2026-12-21 14:01", "2026-12-21 15:00",
            "2026-12-21 15:30",
        ]
        df = pd.DataFrame([
            {"dt": pd.Timestamp(t), "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.2, "vol": 100, "amt": 1000}
            for t in times
        ])
        b60 = sdm.resample_ashare_60m(df)
        self.assertEqual(len(b60), 4)
        self.assertEqual([ts.strftime("%H:%M") for ts in b60.index], ["10:30", "11:30", "14:00", "15:00"])


    def test_normalize_quote_vol_vwap_star_market_shares_to_lots(self) -> None:
        import intraday_minute_monitor as imm
        # 芯原股份 sh688521: 腾讯返回股数 1000000 股，成交额 8672 万元 -> 真实 VWAP=86.72，应自动转成 10000 手
        vol_hand, vwap, ok = imm.normalize_quote_vol_vwap(
            vol_raw=1000000.0, amt_wan=8672.0, low_p=85.5, high_p=88.0, code="sh688521"
        )
        self.assertTrue(ok)
        self.assertAlmostEqual(vol_hand, 10000.0, places=2)
        self.assertAlmostEqual(vwap, 86.72, places=2)
        # 普通主板/创业板：腾讯返回手数 10000 手，成交额 5626 万元 -> 真实 VWAP=56.26
        vol_hand2, vwap2, ok2 = imm.normalize_quote_vol_vwap(
            vol_raw=10000.0, amt_wan=5626.0, low_p=53.99, high_p=58.98, code="sz300461"
        )
        self.assertTrue(ok2)
        self.assertAlmostEqual(vol_hand2, 10000.0, places=2)
        self.assertAlmostEqual(vwap2, 56.26, places=2)

    def test_broad_market_broken_blocks_structure_dip(self) -> None:
        from datetime import datetime
        from unittest.mock import patch
        import intraday_minute_monitor as imm
        state = {
            "date": "2026-12-22",
            "holding_state": {},
            "structure_locks": {},
            "last_alert": {},
            "broad_ma55_broken": ["sh588000"],
        }
        h = {"tx_code": "sh588170", "name": "科创半导ETF", "stop_pct": -3.0}
        base = {
            "date": "2026-12-21",
            "close": 0.80,
            "structure": {"lower": 0.75, "upper": 0.85, "phase": "B反", "rebound": True, "broken": False},
        }
        q = {
            "price": 0.786, "prev_close": 0.801, "open": 0.80, "high": 0.808, "low": 0.782,
            "pct": -1.87, "vwap": 0.797, "vwap_valid": True, "vwap_dev": -1.41, "vol_hand": 50000.0,
        }
        pushed = []
        with patch.object(imm, "live_event", return_value=("DIP", "深跌企稳")),              patch.object(imm, "push_wechat", side_effect=lambda *a, **kw: pushed.append(a) or True):
            imm.check_structure(
                state, h, base, q, datetime(2026, 12, 22, 11, 23), True,
                prev_td="2026-12-21", pos_pct=21.8, cash_pct=59.6,
            )
        self.assertEqual(len(pushed), 0)

    def test_risk_stop_stepped_deduplication(self) -> None:
        import intraday_minute_monitor as imm
        st = {"risk_stop_last_pct": {}}
        self.assertTrue(imm.should_push_risk_stop(st, "sz300502", -5.14, step_pct=2.0))
        st["risk_stop_last_pct"]["sz300502"] = -5.14
        # -5.45 / -6.01 未再多跌 2% -> 不刷屏
        self.assertFalse(imm.should_push_risk_stop(st, "sz300502", -5.45, step_pct=2.0))
        self.assertFalse(imm.should_push_risk_stop(st, "sz300502", -6.01, step_pct=2.0))
        # -7.58 再多跌超过 2% -> 二次告警
        self.assertTrue(imm.should_push_risk_stop(st, "sz300502", -7.58, step_pct=2.0))


if __name__ == "__main__":
    unittest.main()
