"""V3.6 离线单元测试：覆盖 DIP 状态修复、60m MA55 压力方向、板块异动雷达、分钟K重采样分析。"""
import unittest

from aaa_core import sector_radar as sr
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
        from aaa_core import lot_sizing as ls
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
        from aaa_core import chi_pool
        import sync_daily_minutes as sdm
        stocks = chi_pool.get_chi_stocks()
        self.assertEqual(len(stocks), 4)
        self.assertEqual(chi_pool.format_chi_badge("sz300674"), "【池哥哥同观点】")
        self.assertEqual(chi_pool.format_chi_badge("sz300508"), "【池哥哥同观点】")
        self.assertEqual(chi_pool.format_chi_badge("sz300502"), "")
        block = chi_pool.format_chi_auction_block(
            {"sz300674": {"open": 24.18, "gap_pct": 6.5}, "sz300508": {"open": 64.70, "gap_pct": 1.1}, "sh603080": {"open": 39.45, "gap_pct": 2.2}},
            cash_pct=4.0, today_str="2026-12-25",
            swap_hint="优先可卖弱势旧仓：新易盛(-1.20%)",
        )
        self.assertIn("宇信科技", block)
        self.assertIn("[轮动来源·只观察冲高与回落]", block)
        self.assertIn("[轮动目标·等盘中承接确认]", block)
        self.assertIn("[★高确定性·可买/可换仓]", block)
        self.assertIn("确定性买入/换仓提醒", block)
        self.assertIn("允许直接卖出/减仓弱势旧仓置换买入", block)
        plan = chi_pool.rotation_plan(chi_pool.load_chi_pool(), "2026-12-25")
        self.assertEqual((plan.source, plan.target), ("sz300674", "sz300508"))
        self.assertEqual(block.count("可买/可换仓"), 1)
        targets = sdm.collect_target_codes(include_market_hot=False)
        secids = {sid for sid, _ in targets}
        self.assertIn("0.300674", secids)
        self.assertIn("0.300508", secids)
        self.assertIn("1.603080", secids)
        self.assertIn("0.000026", secids)


    def test_resolve_default_review_date_before_open_and_weekend(self) -> None:
        from datetime import datetime, timezone, timedelta
        import sync_daily_minutes as sdm
        bj = timezone(timedelta(hours=8))
        self.assertEqual(sdm.resolve_default_review_date(datetime(2026, 12, 25, 1, 15, tzinfo=bj)), "2026-12-24")
        self.assertEqual(sdm.resolve_default_review_date(datetime(2026, 12, 25, 9, 29, tzinfo=bj)), "2026-12-24")
        self.assertEqual(sdm.resolve_default_review_date(datetime(2026, 12, 25, 9, 30, tzinfo=bj)), "2026-12-25")
        self.assertEqual(sdm.resolve_default_review_date(datetime(2026, 12, 26, 14, 0, tzinfo=bj)), "2026-12-25")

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

    def test_normalize_quote_vol_vwap_star_market(self) -> None:
        import intraday_minute_monitor as imm
        # 科创板芯原股份按“股”返回成交量 5,000,000 股，成交额 43,000 万元 -> 均价 86.0 元，折算 50,000 手
        vol_hand, vwap, ok = imm.normalize_quote_vol_vwap("sh688521", 5_000_000, 43_000.0, 84.5, 88.0)
        self.assertTrue(ok)
        self.assertAlmostEqual(vol_hand, 50_000.0)
        self.assertAlmostEqual(vwap, 86.0, places=2)
        # 普通主板按“手”返回成交量 50,000 手，成交额 43,000 万元 -> 均价 86.0 元，保持 50,000 手
        vol_hand2, vwap2, ok2 = imm.normalize_quote_vol_vwap("sz300461", 50_000, 43_000.0, 84.5, 88.0)
        self.assertTrue(ok2)
        self.assertAlmostEqual(vol_hand2, 50_000.0)
        self.assertAlmostEqual(vwap2, 86.0, places=2)

    def test_should_push_risk_stop_stepped(self) -> None:
        import intraday_minute_monitor as imm
        st: dict = {}
        self.assertTrue(imm.should_push_risk_stop(st, "sz300461", -5.2))
        st["last_risk_stop_pct"]["sz300461"] = -5.2
        self.assertFalse(imm.should_push_risk_stop(st, "sz300461", -6.5))
        self.assertTrue(imm.should_push_risk_stop(st, "sz300461", -7.3))

    def test_broad_ma55_broken_blocks_dip_and_dynamic_minute_targets(self) -> None:
        from datetime import datetime
        from unittest.mock import patch
        import intraday_minute_monitor as imm
        from tools import sync_etf_and_minutes as sem

        targets = sem.build_minute_targets([{"tx_code": "sz300461", "name": "田中精机"}])
        self.assertIn(("sz300461", "300461.SZ", "田中精机", False), targets)

        st = {
            "date": "2026-12-22",
            "broad_ma55_broken": True,
            "holding_state": {},
            "structure_locks": {},
            "last_alert": {},
        }
        h = {"tx_code": "sh588170", "name": "科创半导ETF", "stop_pct": -3.0}
        q = {"price": 0.76, "prev_close": 0.78, "open": 0.78, "low": 0.758, "high": 0.785, "pct": -2.56, "vwap": 0.77, "vwap_valid": True, "vol_hand": 10000}
        base = {"last_date": "2026-12-21", "close": 0.78, "structure": {"lower": 0.75, "upper": 0.82, "broken": False}}
        with patch.object(imm, "live_event", return_value=("DIP", "回踩测试")), \
             patch.object(imm, "push_wechat") as mock_push:
            imm.check_structure(st, h, base, q, datetime(2026, 12, 22, 10, 15), True, prev_td="2026-12-21")
            mock_push.assert_not_called()

    def test_position_history_t1_and_cleared_diff(self) -> None:
        from aaa_core import position_history as ph
        import trend_model_lab as tml

        hist = {
            "2026-12-21": {
                "positions": {
                    "sz300502": {"name": "新易盛", "shares": 600, "weight_pct": 30.0},
                    "sh688521": {"name": "芯原股份", "shares": 233, "weight_pct": 7.0},
                    "sh588170": {"name": "科创半导ETF", "shares": 152500, "weight_pct": 30.0},
                    "sz159952": {"name": "创业板ETF", "shares": 11700, "weight_pct": 10.0},
                }
            },
            "2026-12-22": {
                "positions": {
                    "sh588170": {"name": "科创半导ETF", "shares": 95700, "weight_pct": 21.75},
                    "sz300461": {"name": "田中精机", "shares": 800, "cost": 56.248, "weight_pct": 13.13, "opened_date": "2026-12-22"},
                    "sz159952": {"name": "创业板ETF", "shares": 13000, "weight_pct": 5.47},
                }
            },
        }
        prev_d, rows = ph.build_review_positions("2026-12-22", [], history=hist)
        self.assertEqual(prev_d, "2026-12-21")
        by_code = {r["tx_code"]: r for r in rows}
        # 田中精机当日新开：T+1 锁定，可卖底仓为 0
        self.assertTrue(by_code["sz300461"]["t1_locked"])
        self.assertEqual(by_code["sz300461"]["start_shares"], 0)
        self.assertEqual(ph.get_sellable_shares("sz300461", "2026-12-22", config_shares=800, history=hist), 0)
        # 次日 2026-12-23 起田中精机可卖底仓解锁为 800 股
        self.assertEqual(ph.get_sellable_shares("sz300461", "2026-12-23", config_shares=800, history=hist), 800)
        # 新易盛与芯原股份今日清仓，必须保留在 12-22 复盘中
        self.assertTrue(by_code["sz300502"]["cleared_today"])
        self.assertEqual(by_code["sz300502"]["start_shares"], 600)
        self.assertTrue(by_code["sh688521"]["cleared_today"])
        # 科创半导ETF 净减 56,800 份
        self.assertEqual(by_code["sh588170"]["delta_shares"], -56800)
        # trend_model_lab 动态合并持仓
        targets = tml.get_targets([{"tx_code": "sz300461", "name": "田中精机"}])
        self.assertIn(("300461.SZ", "田中精机", False), targets)

    def test_build_daily_narrative_section_includes_sectors_and_holdings(self) -> None:
        boards = [
            {
                "code": "BK01",
                "name": "免税概念",
                "type": "概念",
                "pct": 4.25,
                "amt_yi": 185.0,
                "leaders": [{"code": "603069", "name": "海汽集团", "pct": 10.0, "amt_yi": 4.2, "is_leader": True}],
            }
        ]
        sims = [("田中精机", {"action_tag": "今日新开(0→800｜T+1锁定)", "bh_ret": -1.34, "t_alpha_acct": 0.0, "signals": []})]
        lines = sm.build_daily_narrative_section(
            "2026-12-22",
            summaries=[{"secid": "0.300461", "name": "田中精机", "intraday_ret": -2.23, "above_vwap_pct": 7.0}],
            holding_sims=sims,
            hot_boards=boards,
            wl_payload={"bull_env": False, "relay_friendly": False, "seal_rate": 53.3, "items": [{"name": "招商蛇口", "tier_label": "UZI低位倍量"}]},
            day_snap={"position_pct": 40.35, "day_pnl": -21527.0},
            chi_map={"sz300461": {"name": "田中精机"}},
        )
        txt = "\n".join(lines)
        self.assertIn("当日综合复盘", txt)
        self.assertIn("免税概念", txt)
        self.assertIn("★海汽集团", txt)
        self.assertIn("40.4%", txt)
        self.assertIn("【池哥哥同观点】", txt)

    def test_classify_news_impact_bearish_and_bullish(self) -> None:
        from aaa_core import market_radars as mr
        r1 = mr.classify_news_impact("OpenAI新模型Ada靠软件优化推理效率，可降低72%硬件投入")
        self.assertIsNotNone(r1)
        self.assertEqual(r1["level"], "BEARISH")
        self.assertIn("海外算力", r1["tag"])

        r2 = mr.classify_news_impact("市场传闻英伟达下调订单并砍单部分光模块")
        self.assertIsNotNone(r2)
        self.assertEqual(r2["level"], "BEARISH")

        r3 = mr.classify_news_impact("美国芯片法案落地，进一步收紧光刻机出口限制")
        self.assertIsNotNone(r3)
        self.assertEqual(r3["level"], "BEARISH")
        self.assertIn("半导体产能", r3["tag"])

        r4 = mr.classify_news_impact("中央汇金公告继续增持宽基ETF维护市场稳定")
        self.assertIsNotNone(r4)
        self.assertEqual(r4["level"], "BULLISH")
        self.assertIn("政策稳市", r4["tag"])

    def test_v39_compute_daily_new_cap_and_auction_ratio(self) -> None:
        import intraday_minute_monitor as imm
        c0 = imm.compute_daily_new_cap(limit_down_cnt=35, cash_pct=60.0)
        self.assertEqual(c0["cap_pct"], 5.0)
        self.assertTrue(c0["guard_hands"])
        self.assertIn("管住手", c0["label"])

        # 单纯低开不锁死，不触发管住手
        c_low = imm.compute_daily_new_cap(overnight_major_bear=False, broad_gap_pct=-1.2, cash_pct=60.0)
        self.assertEqual(c_low["cap_pct"], 20.0)
        self.assertFalse(c_low["guard_hands"])

        c1 = imm.compute_daily_new_cap(overnight_major_bear=True, broad_gap_pct=-1.2, cash_pct=60.0)
        self.assertEqual(c1["cap_pct"], 10.0)
        self.assertTrue(c1["guard_hands"])

        c2 = imm.compute_daily_new_cap(broad_ma55_broken=True, cash_pct=60.0)
        self.assertEqual(c2["cap_pct"], 5.0)
        self.assertTrue(c2["guard_hands"])

        c3 = imm.compute_daily_new_cap(cash_pct=60.0)
        self.assertEqual(c3["cap_pct"], 20.0)
        self.assertFalse(c3["guard_hands"])

        self.assertEqual(imm.calc_auction_ratio_pct(1.5, 15.0), 10.0)
        self.assertIsNone(imm.calc_auction_ratio_pct(1.0, 0.0))

        st: dict = {}
        hits = [
            {"source": "财联社", "time": "10:05", "text": "传英伟达砍单光模块", "impact": {"level": "BEARISH", "tag": "海外算力利空", "advice": "严禁抄底"}},
            {"source": "财联社", "time": "10:06", "text": "传英伟达砍单光模块", "impact": {"level": "BEARISH", "tag": "海外算力利空", "advice": "严禁抄底"}},
        ]
        self.assertEqual(imm.record_major_news(st, hits), 1)
        self.assertEqual(len(st["major_news_log"]), 1)

    def test_v39_six_section_review_and_yesterday_backcheck(self) -> None:
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            # First day: no previous snapshot
            first_lines = sm.build_yesterday_review_block("2026-12-22", [], cache_dir=cdir)
            self.assertIn("尚未归档", "\n".join(first_lines))

            # Archive 2026-12-21 watchlist and evaluate on 2026-12-22
            sm.save_daily_watchlist_snapshot(
                "2026-12-21",
                {"items": [{"tx_code": "sz300461", "name": "田中精机"}, {"tx_code": "sh603069", "name": "海汽集团"}]},
                cache_dir=cdir,
            )
            summaries = [
                {"secid": "0.300461", "name": "田中精机", "day_ret": -2.5, "intraday_ret": -2.5, "above_vwap_pct": 12.0},
                {"secid": "1.603069", "name": "海汽集团", "day_ret": 6.8, "intraday_ret": 6.8, "above_vwap_pct": 92.0},
            ]
            ov = {
                "indices": [{"name": "上证", "close": 3350.0, "pct": -1.24}, {"name": "创业板指", "close": 2200.0, "pct": -3.10}],
                "total_yi": 20200.0, "delta_yi": 3900.0, "delta_pct": 23.93,
            }
            news_log = [
                {"source": "金十", "time": "14:10", "level": "BEARISH", "tag": "海外算力利空", "text": "传英伟达砍单", "advice": "防守减仓"}
            ]
            lines = sm.build_daily_narrative_section(
                "2026-12-22",
                summaries=summaries,
                holding_sims=[("田中精机", {"action_tag": "今日新开(T+1锁定)", "bh_ret": -1.34, "signals": ["T+1锁定"]})],
                hot_boards=[{"name": "免税概念", "pct": 4.2, "leaders": [{"name": "海汽集团", "pct": 10.0, "is_leader": True}]}],
                wl_payload={"bull_env": False, "relay_friendly": False, "seal_rate": 53.3, "items": [{"name": "招商蛇口", "tier_label": "UZI低位倍量"}]},
                day_snap={"total_assets": 331797.0, "position_pct": 40.35, "day_pnl": -21527.0},
                chi_map={"sz300461": {"name": "田中精机"}},
                market_overview=ov,
                major_news_log=news_log,
                cache_dir=cdir,
            )
            txt = "\n".join(lines)
            for hdr in (
                "[一、今日速览]",
                "[二、我的持仓昨→今复盘]",
                "[三、昨日建议回检]",
                "[四、领涨板块龙头 + 池哥哥分化]",
                "[五、明日操作总表]",
                "[六、重大舆情汇总]",
            ):
                self.assertIn(hdr, txt)
            self.assertIn("20,200 亿元", txt)
            self.assertIn("放量 3,900 亿", txt)
            self.assertIn("海汽集团(+6.80%)", txt)
            self.assertIn("田中精机(-2.50%)", txt)
            self.assertIn("传英伟达砍单", txt)


    def test_normalize_quote_vol_vwap_star_market_shares_to_lots(self) -> None:
        import intraday_minute_monitor as imm
        # 芯原股份 sh688521: 腾讯返回股数 1000000 股，成交额 8672 万元 -> 真实 VWAP=86.72，应自动转成 10000 手
        vol_hand, vwap, ok = imm.normalize_quote_vol_vwap(
            code="sh688521", raw_vol=1000000.0, amt_wan=8672.0, low_p=85.5, high_p=88.0
        )
        self.assertTrue(ok)
        self.assertAlmostEqual(vol_hand, 10000.0, places=2)
        self.assertAlmostEqual(vwap, 86.72, places=2)
        # 普通主板/创业板：腾讯返回手数 10000 手，成交额 5626 万元 -> 真实 VWAP=56.26
        vol_hand2, vwap2, ok2 = imm.normalize_quote_vol_vwap(
            code="sz300461", raw_vol=10000.0, amt_wan=5626.0, low_p=53.99, high_p=58.98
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
        with patch.object(imm, "live_event", return_value=("DIP", "深跌企稳")), \
             patch.object(imm, "push_wechat", side_effect=lambda *a, **kw: pushed.append(a) or True):
            imm.check_structure(
                state, h, base, q, datetime(2026, 12, 22, 11, 23), True,
                prev_td="2026-12-21", pos_pct=21.8, cash_pct=59.6,
            )
        self.assertEqual(len(pushed), 0)

    def test_risk_stop_stepped_deduplication(self) -> None:
        import intraday_minute_monitor as imm
        st = {"last_risk_stop_pct": {}}
        self.assertTrue(imm.should_push_risk_stop(st, "sz300502", -5.14, step_pct=2.0))
        st["last_risk_stop_pct"]["sz300502"] = -5.14
        # -5.45 / -6.01 未再多跌 2% -> 不刷屏
        self.assertFalse(imm.should_push_risk_stop(st, "sz300502", -5.45, step_pct=2.0))
        self.assertFalse(imm.should_push_risk_stop(st, "sz300502", -6.01, step_pct=2.0))
        # -7.58 再多跌超过 2% -> 二次告警
        self.assertTrue(imm.should_push_risk_stop(st, "sz300502", -7.58, step_pct=2.0))


    def test_v391_t1_locked_structure_break_never_suggests_sell(self) -> None:
        from datetime import datetime
        from unittest.mock import patch
        import intraday_minute_monitor as imm

        state = {
            "date": "2026-12-22",
            "holding_state": {},
            "structure_locks": {},
            "last_alert": {},
        }
        h = {"tx_code": "sz300461", "name": "田中精机", "stop_pct": -5.0, "opened_date": "2026-12-22", "shares": 800}
        base = {
            "trade_date": "2026-12-21",
            "close": 56.0,
            "structure": {"lower": 55.0, "upper": 60.0, "phase": "震荡", "rebound": False, "broken": False},
        }
        q = {
            "price": 54.46, "prev_close": 56.0, "open": 55.99, "high": 56.5, "low": 54.05,
            "pct": -2.75, "vwap": 55.2, "vwap_valid": True, "vwap_dev": -1.34, "vol_hand": 10000.0,
        }
        msgs = []
        with patch.object(imm, "live_event", return_value=("BREAK", "跌破10日低点")), \
             patch.object(imm, "push_wechat", side_effect=lambda title, body, **kw: msgs.append((title, body)) or True), \
             patch.object(imm, "save_daily_state"), \
             patch.object(imm, "log_signal"):
            imm.check_structure(
                state, h, base, q, datetime(2026, 12, 22, 14, 15), True,
                prev_td="2026-12-21", pos_pct=13.1, cash_pct=59.6,
            )
        self.assertEqual(len(msgs), 1)
        self.assertIn("T+1锁定", msgs[0][1])
        self.assertNotIn("建议防守减仓", msgs[0][1])

    def test_v391_watchlist_freshness_catches_stale_daily_vs_minute_and_bj_time(self) -> None:
        import sqlite3
        import tempfile
        from datetime import datetime
        from pathlib import Path
        import intraday_minute_monitor as imm

        with tempfile.TemporaryDirectory() as td:
            dbp = str(Path(td) / "test.db")
            conn = sqlite3.connect(dbp)
            try:
                conn.execute("CREATE TABLE daily_bars (symbol TEXT, trade_date TEXT, close REAL)")
                conn.execute("CREATE TABLE minute_bars (symbol TEXT, period TEXT, bar_time TEXT, trade_date TEXT)")
                conn.execute("INSERT INTO daily_bars VALUES ('000001.SH', '2026-12-21', 3350.0)")
                conn.execute("INSERT INTO minute_bars VALUES ('300461.SZ', '15m', '2026-12-22 15:00:00', '2026-12-22')")
                conn.commit()
            finally:
                conn.close()
            ok, reason = imm.is_watchlist_fresh(
                "2026-12-21",
                "2026-12-23",
                db_path=dbp,
                now_bj=datetime(2026, 12, 23, 9, 25, tzinfo=imm.BJ_TZ),
            )
            self.assertFalse(ok)
            self.assertIn("日线库落后于分钟线", reason)

    def test_v391_yesterday_review_uses_unified_day_ret_prev_close(self) -> None:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sm.save_daily_watchlist_snapshot(
                "2026-12-21",
                {"items": [{"tx_code": "sz300461", "name": "高开收红样本"}]},
                cache_dir=cdir,
            )
            # 昨收100、今开106、今收103 -> intraday_ret=-2.83%，但全天相对昨收 day_ret=+3.00%
            lines = sm.build_yesterday_review_block(
                "2026-12-22",
                summaries=[{"secid": "0.300461", "name": "高开收红样本", "intraday_ret": -2.83, "day_ret": 3.00}],
                cache_dir=cdir,
            )
            txt = "\n".join(lines)
            self.assertIn("判对（命中强势 ≥+2%）**：高开收红样本(+3.00%)", txt)

    def test_v391_news_negation_filter_and_wechat_summary(self) -> None:
        from aaa_core import market_radars as mr
        self.assertIsNone(mr.classify_news_impact("公司澄清，未收到英伟达砍单通知"))
        self.assertIsNone(mr.classify_news_impact("美国取消半导体出口限制"))
        self.assertIsNone(mr.classify_news_impact("央行表示近期没有降息计划"))

        wx = sm.build_wechat_daily_summary(
            [
                "### [一、今日速览]",
                "- 指数与量能：上证 -0.58%",
                "### [二、我的持仓昨→今复盘]",
                "- 账户总览：40.4%",
                "### [五、明日操作总表]",
                "- 明日新开仓上限：≤5%",
            ],
            [{"name": "海汽集团", "intraday_ret": 11.79, "above_vwap_pct": 94.0}],
            "2026-12-22",
            "daily_minute_review_2026-12-22.md",
        )
        self.assertIn("### 今日速览", wx)
        self.assertIn("### 明日操作总表", wx)
        self.assertIn("海汽集团", wx)



    def test_v392_holiday_calendar_and_all_stale_detection(self) -> None:
        import sqlite3
        import tempfile
        from datetime import datetime, timedelta, timezone
        from pathlib import Path
        import intraday_minute_monitor as imm
        from aaa_core import trade_calendar as tc

        # 1. 元旦假期校验：2026-01-05(周一) 的上一 A 股交易日应自动跳过 1/1~1/4 返回 2025-12-31
        self.assertFalse(tc.is_ashare_trading_day("2026-01-01", allow_network=False))
        self.assertFalse(tc.is_ashare_trading_day("2026-01-02", allow_network=False))
        self.assertEqual(tc.prev_ashare_trading_day("2026-01-05", allow_network=False), "2025-12-31")
        # 正常工作日：2026-12-23(周三) 的上一交易日是 2026-12-22(周二)
        self.assertEqual(tc.prev_ashare_trading_day("2026-12-23", allow_network=False), "2026-12-22")

        bj = timezone(timedelta(hours=8))
        with tempfile.TemporaryDirectory() as td:
            dbp = str(Path(td) / "test.db")
            conn = sqlite3.connect(dbp)
            try:
                with conn:
                    conn.execute("CREATE TABLE daily_bars (symbol TEXT, trade_date TEXT)")
                    conn.execute("CREATE TABLE etf_daily_bars (symbol TEXT, trade_date TEXT)")
                    conn.execute("CREATE TABLE minute_bars (symbol TEXT, period TEXT, ts TEXT, trade_date TEXT)")
                    # 场景A：日线、分钟线、观察池全部同时停在 2026-12-21，在 2026-12-23（昨日12-22非节假日）必须判过期！
                    conn.execute("INSERT INTO daily_bars VALUES ('000001.SH', '2026-12-21')")
                    conn.execute("INSERT INTO minute_bars VALUES ('300461.SZ', '15m', '2026-12-21 15:00:00', '2026-12-21')")
                    for esym in ("588000.SH", "159952.SZ", "512100.SH", "510300.SH"):
                        conn.execute("INSERT INTO etf_daily_bars VALUES (?, '2026-12-21')", (esym,))
            finally:
                conn.close()
            ok_all_stale, reason_all_stale = imm.is_watchlist_fresh(
                "2026-12-21",
                "2026-12-23",
                db_path=dbp,
                now_bj=datetime(2026, 12, 23, 9, 20, tzinfo=bj),
                allow_network=False,
                cache_dir=td,
            )
            self.assertFalse(ok_all_stale)
            self.assertIn("2026-12-22", reason_all_stale)

            # 场景B：单只核心 ETF (510300.SH) 日线落后一天，其余均已更新至 12-22，也必须抓出！
            conn2 = sqlite3.connect(dbp)
            try:
                with conn2:
                    conn2.execute("INSERT INTO daily_bars VALUES ('000001.SH', '2026-12-22')")
                    conn2.execute("INSERT INTO minute_bars VALUES ('300461.SZ', '15m', '2026-12-22 15:00:00', '2026-12-22')")
                    for esym in ("588000.SH", "159952.SZ", "512100.SH"):
                        conn2.execute("INSERT INTO etf_daily_bars VALUES (?, '2026-12-22')", (esym,))
            finally:
                conn2.close()
            ok_etf_lag, reason_etf_lag = imm.is_watchlist_fresh(
                "2026-12-22",
                "2026-12-23",
                db_path=dbp,
                now_bj=datetime(2026, 12, 23, 9, 20, tzinfo=bj),
                allow_network=False,
                cache_dir=td,
            )
            self.assertFalse(ok_etf_lag)
            self.assertIn("510300.SH", reason_etf_lag)

            # 场景C：节后首日 2026-01-05，观察池为 2025-12-31，不应误杀！
            ok_hol, _ = imm.is_watchlist_fresh(
                "2025-12-31",
                "2026-01-05",
                db_path=str(Path(td) / "none.db"),
                now_bj=datetime(2026, 1, 5, 9, 20, tzinfo=bj),
                allow_network=False,
                cache_dir=td,
            )
            self.assertTrue(ok_hol)

    def test_v392_broad_ma55_inheritance_and_partial_t1_sell_cap(self) -> None:
        from unittest.mock import patch
        import intraday_minute_monitor as imm

        # 1. 四只宽基均处于趋势结束，隔夜继承 broad_ma55_broken=True，次日平开也必须给出 ≤5% 管住手
        wl_trend = {
            "sh588000": {"name": "科创50ETF", "state": "趋势结束(空仓)", "c_sig": "CASH", "below60_cnt": 18},
            "sz159952": {"name": "创业板ETF", "state": "趋势结束(空仓)", "c_sig": "CASH", "below60_cnt": 4},
            "sh512100": {"name": "中证1000ETF", "state": "趋势结束(空仓)", "c_sig": "CASH", "below60_cnt": 3},
            "sh510300": {"name": "沪深300ETF", "state": "趋势结束(空仓)", "c_sig": "CASH", "below60_cnt": 27},
        }
        inherited, brk_list = imm.infer_broad_ma55_broken_from_baselines(wl_trend)
        self.assertTrue(inherited)
        self.assertEqual(len(brk_list), 4)
        cap_info = imm.compute_daily_new_cap(broad_ma55_broken=inherited, broad_gap_pct=0.0, cash_pct=59.6)
        self.assertTrue(cap_info["guard_hands"])
        self.assertEqual(cap_info["cap_pct"], 5.0)

        # 2. 滚动做T部分可卖：总持仓 800 股，昨日底仓 100 股 -> 减半本应卖 400 股，受 T+1 截断为 100 股
        with patch.object(imm, "get_pos_shares", return_value={"sz300461": 800}):
            hint = imm._format_live_lot_hint("sz300461", 55.0, "sell", 0.5, sellable_shares=100)
        self.assertIn("昨日底仓 100股", hint)
        self.assertIn("受T+1限制", hint)
        self.assertIn("请以券商实时可卖数量为准", hint)
        self.assertNotIn("400股", hint)

    def test_v392_position_history_first_init_empty_corrupt_and_replay_guards(self) -> None:
        import tempfile
        from pathlib import Path
        from aaa_core import position_history as ph

        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "position_history.json"
            holdings = [
                {"tx_code": "sh588170", "name": "科创半导ETF", "shares": 95700},
                {"tx_code": "sz300461", "name": "田中精机", "shares": 800, "opened_date": "2026-12-22"},
            ]
            # 1. 回放历史日期（2026-12-20 < bj_today 2026-12-22）不写入
            self.assertFalse(ph.ensure_today_snapshot_from_config("2026-12-20", holdings, path=hp, bj_today="2026-12-22"))
            self.assertFalse(hp.exists())

            # 2. 首次初始化 2026-12-22，老持仓标为“首次建档·历史底仓”，仅 opened_date==2026-12-22 标为今日新开(T+1锁定)
            self.assertTrue(ph.ensure_today_snapshot_from_config("2026-12-22", holdings, path=hp, bj_today="2026-12-22"))
            _, rows = ph.build_review_positions("2026-12-22", holdings, path=hp)
            by_code = {r["tx_code"]: r for r in rows}
            self.assertFalse(by_code["sh588170"]["t1_locked"])
            self.assertIn("首次建档", by_code["sh588170"]["action_tag"])
            self.assertTrue(by_code["sz300461"]["t1_locked"])
            self.assertIn("今日新开", by_code["sz300461"]["action_tag"])

            # 3. 空仓日可正常写入空快照
            self.assertTrue(ph.ensure_today_snapshot_from_config("2026-12-23", [], path=hp, bj_today="2026-12-23"))
            self.assertEqual(ph.get_day_snapshot("2026-12-23", path=hp)["positions"], {})

            # 4. 文件损坏时拒绝覆盖
            hp.write_text("{bad json", encoding="utf-8")
            self.assertFalse(ph.ensure_today_snapshot_from_config("2026-12-24", holdings, path=hp, bj_today="2026-12-24"))
            self.assertEqual(hp.read_text(encoding="utf-8"), "{bad json")



    def test_v392_intraday_regime_upgrade_downgrade_debounce_and_stale_filter(self) -> None:
        import intraday_minute_monitor as imm

        # 1. 过期宽基不参与统计：4只里3只过期(12-20)，仅1只有效且破位 -> 不触发>=2破位
        stale_tb = {
            "sh588000": {"name": "科创50ETF", "state": "趋势结束(空仓)", "c_sig": "CASH", "last_date": "2026-12-22"},
            "sz159952": {"name": "创业板ETF", "state": "趋势结束(空仓)", "c_sig": "CASH", "last_date": "2026-12-20"},
            "sh512100": {"name": "中证1000ETF", "state": "趋势结束(空仓)", "c_sig": "CASH", "last_date": "2026-12-20"},
            "sh510300": {"name": "沪深300ETF", "state": "趋势结束(空仓)", "c_sig": "CASH", "last_date": "2026-12-20"},
        }
        brk_stale, brk_list_stale = imm.infer_broad_ma55_broken_from_baselines(
            stale_tb, today_str="2026-12-23", prev_td="2026-12-22"
        )
        self.assertFalse(brk_stale)
        self.assertEqual(len(brk_list_stale), 1)

        # 2. 防抖：防守态下仅单只宽基短暂收复均线，不解除整体防守
        st_def = {"market_regime": "DEFENSE", "broad_ma55_broken": True, "daily_new_cap_pct": 5.0}
        lt_one_reclaim = {
            "sh588000": {"state": "多头", "c_sig": "HOLD", "m60_ok": True},
            "sz159952": {"state": "趋势结束(空仓)", "c_sig": "CASH", "below60_cnt": 4},
            "sh512100": {"state": "趋势结束(空仓)", "c_sig": "CASH", "below60_cnt": 3},
            "sh510300": {"state": "趋势结束(空仓)", "c_sig": "CASH", "below60_cnt": 27},
        }
        q_flat = {bc: {"price": 1.0, "vwap": 1.0, "vwap_valid": True, "pct": 0.3} for bc in imm.BROAD_INDEX_CODES}
        reg_stay, _, cap_stay, _ = imm.evaluate_intraday_market_regime(
            st_def, quotes=q_flat, live_trend_state=lt_one_reclaim, sentiment={"zt_count": 30, "dt_count": 8}, cash_pct=60.0
        )
        self.assertEqual(reg_stay, "DEFENSE")
        self.assertEqual(cap_stay, 5.0)

        # 3. 类似 11/4 & 11/27 放量政策反攻日：从 DEFENSE 动态升级
        q_rally = {bc: {"price": 1.05, "vwap": 1.02, "vwap_valid": True, "pct": 3.5} for bc in imm.BROAD_INDEX_CODES}
        reg_up, prev_up, cap_up, reason_up = imm.evaluate_intraday_market_regime(
            st_def,
            quotes=q_rally,
            live_trend_state=lt_one_reclaim,
            sentiment={"zt_count": 130, "dt_count": 2},
            nt_radar={"pool_mult": 1.8},
            cash_pct=60.0,
            has_major_bull_news=True,
        )
        self.assertEqual(prev_up, "DEFENSE")
        self.assertEqual(reg_up, "OFFENSE")
        self.assertEqual(cap_up, 20.0)
        self.assertIn("爆量反攻", reason_up)

        # 4. 盘中跌停飙升 >=30：从 OFFENSE 动态降级到 DEFENSE
        st_off = {"market_regime": "OFFENSE", "broad_ma55_broken": False, "daily_new_cap_pct": 20.0}
        reg_dn, _, cap_dn, reason_dn = imm.evaluate_intraday_market_regime(
            st_off, quotes=q_flat, live_trend_state=lt_one_reclaim, sentiment={"zt_count": 20, "dt_count": 35}, cash_pct=60.0
        )
        self.assertEqual(reg_dn, "DEFENSE")
        self.assertEqual(cap_dn, 5.0)
        self.assertIn("35", reason_dn)

    def test_v392_wechat_push_archive_and_config_bak_backfill(self) -> None:
        import json
        import tempfile
        from datetime import datetime, timedelta, timezone
        from pathlib import Path
        import intraday_minute_monitor as imm
        from aaa_core import position_history as ph
        from tools.backfill_prev_snapshot import backfill_snapshot_from_config_file

        bj = timezone(timedelta(hours=8))
        with tempfile.TemporaryDirectory() as td:
            # 1. 微信推送全量归档 JSONL
            fp = imm.archive_wechat_push(
                "【测试告警】田中精机 -3.20%",
                "完整正文内容：现价 55.00，触及防守位。",
                ok=True,
                resp_code=0,
                meta={"signal_type": "RISK_STOP", "code": "sz300461", "price": 55.0, "market_regime": "DEFENSE", "cap_pct": 5.0},
                log_dir=td,
                now_bj=datetime(2026, 12, 23, 10, 15, 30, tzinfo=bj),
            )
            self.assertIsNotNone(fp)
            rows = [json.loads(line) for line in Path(fp).read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["title"], "【测试告警】田中精机 -3.20%")
            self.assertIn("完整正文内容", rows[0]["content"])
            self.assertTrue(rows[0]["ok"])
            self.assertEqual(rows[0]["meta"]["market_regime"], "DEFENSE")

            # 2. 从 config.py.bak 自动补建 12-21 参考快照，恢复 12-22 清仓与调仓对比
            bak = Path(td) / "config.py.bak"
            bak.write_text(
                'HOLDINGS = [{"tx_code": "sh588170", "name": "科创半导ETF"}, {"tx_code": "sz300502", "name": "新易盛"}, {"tx_code": "sh688521", "name": "芯原股份"}]\n'
                'POSITION_SHARES = {"sh588170": 110000, "sz300502": 600, "sh688521": 233}\n'
                'POSITION_WEIGHTS = {"sh588170": 25.0, "sz300502": 20.0, "sh688521": 10.0}\n',
                encoding="utf-8",
            )
            hp = Path(td) / "position_history.json"
            ok_bf, msg_bf = backfill_snapshot_from_config_file("2026-12-21", bak, hp)
            self.assertTrue(ok_bf)
            self.assertIn("新易盛(600)", msg_bf)
            snap21 = ph.get_day_snapshot("2026-12-21", path=hp)
            self.assertEqual(snap21["source"], "historical_config_ref")
            self.assertTrue(snap21["unverified_by_statement"])

            # 结合 12-22 持仓，验证新易盛/芯原被准确识别为今日清仓、科创半导识别为今日净减
            today_h = [
                {"tx_code": "sh588170", "name": "科创半导ETF", "shares": 95700},
                {"tx_code": "sz300461", "name": "田中精机", "shares": 800, "opened_date": "2026-12-22"},
            ]
            ph.ensure_today_snapshot_from_config("2026-12-22", today_h, path=hp, bj_today="2026-12-22")
            prev_dt, review_rows = ph.build_review_positions("2026-12-22", today_h, path=hp)
            self.assertEqual(prev_dt, "2026-12-21")
            by_c = {r["tx_code"]: r for r in review_rows}
            self.assertTrue(by_c["sz300502"]["cleared_today"])
            self.assertTrue(by_c["sh688521"]["cleared_today"])
            self.assertIn("今日净减", by_c["sh588170"]["action_tag"])
            self.assertTrue(by_c["sz300461"]["t1_locked"])



    def test_v392_etf_daily_sina_fallback_aligns_hfq_factor(self) -> None:
        import sqlite3
        import tempfile
        from pathlib import Path
        from tools.sync_etf_and_minutes import backfill_lagging_etf_from_sina, init_tables

        with tempfile.TemporaryDirectory() as td:
            dbp = str(Path(td) / "test.db")
            conn = sqlite3.connect(dbp)
            try:
                init_tables(conn)
                # 510300.SH 腾讯 hfqday 停在 2026-12-21（后复权收盘 6.000，原始收盘 4.000 -> 复权系数 1.5）
                conn.execute(
                    "INSERT INTO etf_daily_bars VALUES ('510300.SH', '沪深300ETF', '2026-12-21', 5.9, 6.1, 5.8, 6.0, 1000)"
                )
                conn.commit()

                def _fake_sina(tx: str, datalen: int = 15):
                    return [
                        {"trade_date": "2026-12-21", "open": 3.95, "high": 4.05, "low": 3.90, "close": 4.00, "volume": 1000.0},
                        {"trade_date": "2026-12-22", "open": 4.02, "high": 4.10, "low": 3.98, "close": 4.06, "volume": 1200.0},
                    ]

                added = backfill_lagging_etf_from_sina(
                    conn, "sh510300", "510300.SH", "沪深300ETF", "2026-12-22", sina_fetcher=_fake_sina
                )
                self.assertEqual(added, 1)
                row = conn.execute(
                    "SELECT trade_date, close FROM etf_daily_bars WHERE symbol='510300.SH' AND trade_date='2026-12-22'"
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertAlmostEqual(float(row[1]), 4.06 * 1.5, places=3)
            finally:
                conn.close()



    def test_v393_no_flip_flop_and_trade_date_stale_filter(self) -> None:
        import intraday_minute_monitor as imm

        # 1. GPT 复现场景：4只宽基中2只破位、2只持有、均跌 -1.2%、跌停 4 家，连续评估 3 次必须稳定在 DEFENSE，绝不反复横跳
        st = {"market_regime": "DEFENSE", "broad_ma55_broken": True, "daily_new_cap_pct": 5.0}
        lt = {
            "sh588000": {"state": "趋势结束(空仓)", "c_sig": "CASH", "below60_cnt": 18},
            "sz159952": {"state": "趋势结束(空仓)", "c_sig": "CASH", "below60_cnt": 4},
            "sh512100": {"state": "多头", "c_sig": "HOLD", "m60_ok": True},
            "sh510300": {"state": "多头", "c_sig": "HOLD", "m60_ok": True},
        }
        q_weak = {bc: {"price": 1.0, "vwap": 1.01, "vwap_valid": True, "pct": -1.2} for bc in imm.BROAD_INDEX_CODES}
        seq = []
        for _ in range(3):
            nr, _, _, _ = imm.evaluate_intraday_market_regime(
                st, quotes=q_weak, live_trend_state=lt, sentiment={"zt_count": 30, "dt_count": 4}, cash_pct=60.0
            )
            st["market_regime"] = nr
            seq.append(nr)
        self.assertEqual(seq, ["DEFENSE", "DEFENSE", "DEFENSE"])

        # 2. 真实趋势快照字段 trade_date 过期时同样被剔除出有效统计
        tb_td = {
            "sh588000": {"name": "科创50ETF", "state": "趋势结束(空仓)", "c_sig": "CASH", "trade_date": "2026-12-22"},
            "sz159952": {"name": "创业板ETF", "state": "趋势结束(空仓)", "c_sig": "CASH", "trade_date": "2026-12-20"},
            "sh512100": {"name": "中证1000ETF", "state": "趋势结束(空仓)", "c_sig": "CASH", "trade_date": "2026-12-20"},
            "sh510300": {"name": "沪深300ETF", "state": "趋势结束(空仓)", "c_sig": "CASH", "trade_date": "2026-12-20"},
        }
        brk, brk_list = imm.infer_broad_ma55_broken_from_baselines(tb_td, today_str="2026-12-23", prev_td="2026-12-22")
        self.assertFalse(brk)
        self.assertEqual(len(brk_list), 1)

    def test_v393_etf_sina_fallback_normalizes_volume_100x(self) -> None:
        import sqlite3
        import tempfile
        from pathlib import Path
        from tools.sync_etf_and_minutes import backfill_lagging_etf_from_sina, init_tables

        with tempfile.TemporaryDirectory() as td:
            dbp = str(Path(td) / "test.db")
            conn = sqlite3.connect(dbp)
            try:
                init_tables(conn)
                # 腾讯单位=手 (11,342,234)，新浪单位=份 (1,134,223,400) -> 差 100 倍，应自动 ÷100
                conn.execute(
                    "INSERT INTO etf_daily_bars VALUES ('510300.SH', '沪深300ETF', '2026-12-21', 5.9, 6.1, 5.8, 6.0, 11342234)"
                )
                conn.commit()

                def _fake_sina(tx: str, datalen: int = 15):
                    return [
                        {"trade_date": "2026-12-21", "open": 3.95, "high": 4.05, "low": 3.90, "close": 4.00, "volume": 1134223400.0},
                        {"trade_date": "2026-12-22", "open": 4.02, "high": 4.10, "low": 3.98, "close": 4.06, "volume": 4840924455.0},
                    ]

                added = backfill_lagging_etf_from_sina(
                    conn, "sh510300", "510300.SH", "沪深300ETF", "2026-12-22", sina_fetcher=_fake_sina
                )
                self.assertEqual(added, 1)
                vol = conn.execute(
                    "SELECT volume FROM etf_daily_bars WHERE symbol='510300.SH' AND trade_date='2026-12-22'"
                ).fetchone()[0]
                self.assertAlmostEqual(float(vol), 48409244.55, places=1)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
