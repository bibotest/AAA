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
        import position_history as ph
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
        import market_radars as mr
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
                "turnover_wan_yi": 2.02,
                "turnover_delta_yi": 3900.0,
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
            self.assertIn("2.02 万亿", txt)
            self.assertIn("放量约 3900 亿", txt)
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
        import market_radars as mr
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
        self.assertIn("[一、今日速览]", wx)
        self.assertIn("[五、明日操作总表]", wx)
        self.assertIn("海汽集团", wx)


if __name__ == "__main__":
    unittest.main()
