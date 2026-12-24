"""做 T 微信提醒，临时状态、模拟时钟、无真实推送。"""
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from aaa_core import t_alerts as ta
import intraday_minute_monitor as mon


class TAlertTests(unittest.TestCase):
    day = "2026-12-25"

    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(mon, "BASE_DIR", folder))
        self.enterContext(patch.object(mon, "JOURNAL_PATH", str(Path(folder) / "events.csv")))
        self.enterContext(patch.object(mon, "_format_live_lot_hint", return_value=""))
        self.enterContext(patch.object(mon, "is_holding_t1_locked", return_value=(False, 100)))
        self.clock = self.enterContext(patch.object(mon.time, "time", return_value=10000))
        self.push = self.enterContext(patch.object(mon, "push_wechat", return_value=True))
        self.s = mon.load_daily_state(self.day)
        self.code = "sh588170"
        self.h = dict(name="测试", stop_pct=-5)
        self.q = dict(prev_close=101.1, vwap=101, vwap_valid=True, pct=-1, low=98, vol_hand=100, open=101)

    def sell(self, p):
        mon.notify_t_sell(self.s, self.h | dict(tx_code=self.code), self.q | dict(price=p),
                          1000, .25, reason="测试", advice="模拟", pct=10, sent_note="")

    def follow(self, p, d5=.2, hm=1330, can=True):
        return mon.notify_t_followup(self.s, self.h | dict(tx_code=self.code),
            self.q | dict(price=p), hm, d5, pw=12, sent_note="", can_watch_buy=can)

    def kinds(self):
        return [x.kwargs["meta"]["signal_type"] for x in self.push.call_args_list]

    def test_repeat_price_and_time(self):
        self.sell(100)
        self.clock.return_value += 899
        self.sell(103)
        self.clock.return_value += 1
        self.sell(98)
        self.sell(101.19)
        self.sell(101.2)
        self.clock.return_value += 900
        self.sell(102)
        self.assertEqual(self.kinds(), ["REV_T_SELL", "REV_T_HIGHER_WATCH"])
        self.s = mon.load_daily_state(self.day)
        self.assertEqual(ta.active_sell(self.s, self.code)["sell_price"], 100)
        self.assertFalse(self.follow(100.1))
        self.assertEqual(self.s["allocated_cash_pct"], 0)

    def test_stock_threshold_and_no_early_reentry(self):
        self.code = "sz300502"
        self.sell(100)
        self.clock.return_value += 900
        self.sell(101.49)
        self.sell(101.5)
        self.assertFalse(self.follow(98))
        self.assertTrue(self.follow(96.5))
        self.assertEqual(self.kinds(), ["REV_T_SELL", "REV_T_HIGHER_WATCH", "REV_T_REENTRY"])

    def test_watch_then_reentry_then_new_cycle(self):
        self.sell(100)
        self.assertFalse(self.follow(99, 0))
        self.assertFalse(self.follow(99, .5, 1059))
        self.assertTrue(self.follow(99, .15))
        self.clock.return_value += 900
        self.sell(103)
        self.s = mon.load_daily_state(self.day)
        self.assertEqual(ta.active_sell(self.s, self.code)["low"], 99)
        self.assertFalse(self.follow(98))
        self.assertTrue(self.follow(96.5))
        self.assertFalse(self.follow(96))
        self.clock.return_value += 900
        self.sell(98)
        self.assertEqual(ta.active_sell(self.s, self.code)["sell_price"], 98)
        self.assertEqual(self.kinds(), ["REV_T_SELL", "REV_T_REENTRY_WATCH", "REV_T_HIGHER_WATCH",
                                        "REV_T_REENTRY", "REV_T_SELL"])

    def test_direct_reentry_priority_and_morning_turn(self):
        self.sell(100)
        self.assertFalse(self.follow(95, 0, 1100))
        self.assertFalse(self.follow(96, .34, 1101))
        self.assertTrue(self.follow(96, .35, 1102))
        self.assertEqual(self.kinds(), ["REV_T_SELL", "REV_T_REENTRY"])

    def test_failed_send_does_not_consume_signals(self):
        self.push.side_effect = [False, True, False, True, False, True]
        self.sell(100)
        self.assertFalse(ta.active_sell(self.s, self.code))
        self.sell(100)
        self.follow(99)
        self.assertFalse(ta.active_sell(self.s, self.code)["sent_watch"])
        self.follow(99)
        self.follow(96)
        self.assertTrue(ta.active_sell(self.s, self.code))
        self.follow(96)
        self.assertIsNone(ta.active_sell(self.s, self.code))
        self.assertEqual(len(Path(mon.JOURNAL_PATH).read_text(encoding="utf-8-sig").splitlines()), 4)

    def test_second_buy_uses_post_alert_low_only(self):
        ta.start_buy(self.s, self.code, 100, 10000, 5)
        self.clock.return_value += 899
        self.assertFalse(self.follow(99.5))
        self.assertFalse(self.follow(99.8))
        self.clock.return_value += 1
        self.s = mon.load_daily_state(self.day)
        self.assertFalse(self.follow(99.5))
        self.assertFalse(self.follow(99.7, .14))
        self.assertTrue(self.follow(99.7, .15))
        self.s = mon.load_daily_state(self.day)
        self.assertFalse(self.follow(99.7))
        self.assertEqual(self.kinds(), ["POS_T_SECOND_WATCH"])
        self.assertEqual(ta.active_buy(self.s, self.code)["price"], 100)
        self.assertEqual(self.s["allocated_cash_pct"], 5)

    def test_stock_second_and_guards(self):
        self.code = "sz300502"
        ta.start_buy(self.s, self.code, 100, 10000, 6)
        self.clock.return_value += 900
        self.follow(99)
        self.assertFalse(self.follow(99.5))
        self.follow(98.8)
        self.s["broad_ma55_broken"] = True
        self.assertFalse(self.follow(99.4))
        self.s["broad_ma55_broken"] = False
        self.s["structure_locks"] = {self.code: "破位"}
        self.assertFalse(self.follow(99.4))
        self.s["structure_locks"].clear()
        self.assertFalse(self.follow(99.4, can=False))
        self.assertTrue(self.follow(99.4, 0))
        self.assertEqual(self.kinds(), ["POS_T_SECOND_WATCH"])

    def test_dip_does_not_overwrite_or_charge_twice(self):
        base = dict(trade_date="2026-12-24", close=101.1, structure=dict(
            phase="B反", broken=False, rebound=True, lower=95, upper=105))
        def dip():
            mon.check_structure(self.s, self.h | dict(tx_code=self.code), base, self.q | dict(price=99),
                                datetime(2026,12,25,10), True, prev_td="2026-12-24", pos_pct=20, cash_pct=80)
        ta.start_buy(self.s, self.code, 100, 9000, 6)
        dip()
        self.push.assert_not_called()
        self.assertEqual(self.s["allocated_cash_pct"], 6)
        ta.active_buy(self.s, self.code)["sent_exit"] = True
        dip()
        self.assertEqual(self.kinds(), ["STRUCTURE_DIP"])
        self.assertEqual(ta.active_buy(self.s, self.code)["price"], 99)
        ta.start_buy(self.s, self.code, 98, 11000, 6)
        self.assertEqual(self.s["allocated_cash_pct"], 11)

    def test_legacy_state_and_daily_reset(self):
        self.s["open_pos_t"][self.code] = {"price":100, "peak":102, "sent_exit":False}
        self.s["last_alert"][f"structure_{self.code}_DIP"] = 9000
        self.follow(99)
        self.assertTrue(self.follow(99.7))
        self.assertEqual(ta.active_buy(self.s, self.code)["peak"], 102)
        self.assertFalse(ta.active_buy(mon.load_daily_state("2026-12-28"), self.code))

    def test_full_loop_stock_and_etf(self):
        # 股票走普通正T，ETF走反T。禁用真实行情、同步和消息发送。
        stock, fund = "sz300502", self.code
        sources = [dict(self.h, tx_code=c, rev_t_gap=2, rev_t_vwap=1.5, pos_t_vwap=-1.5)
                   for c in (stock, fund)]
        base = dict(trade_date="2026-12-24", close=100, allow_pos_t=True,
                    model_C_d55_60m55="HOLD", state="趋势持有/共振",
                    structure=dict(phase="测试", broken=False, rebound=False, lower=90, upper=112))
        ticks = [(1001,98.4,103), (1017,97,104.5), (1018,97.6,103), (1331,97.7,101.3),
                 (1332,97.7,101.9), (1333,97.7,98), (1334,97.7,99), (1335,97.7,98)]
        times = [datetime(2026,12,25,hm//100,hm%100,tzinfo=mon.BJ_TZ) for hm,_,_ in ticks]
        def quote(hm, p):
            return dict(self.q, price=p, open=100, vwap=100, prev_close=100, low=min(p,100),
                        vwap_dev=p-100, pct=p-100, gap_pct=0, high=max(p,100),
                        quote_date="20261225", quote_time=f"{hm:04}00")
        quotes = [{stock:quote(t,a),fund:quote(t,b)} for t,a,b in ticks]
        for attr, result in dict(
            get_pos_weights={stock:10,fund:12}, ensure_etf_minutes_synced=True,
            load_intraday_trend_baselines={stock:base,fund:base},
            latest_prev_trade_date="2026-12-24", load_low_pos_ma55_map={}, get_nga_cookie="",
            load_watchlist_payload=("2026-12-24", [], {}), is_watchlist_fresh=(True,""),
            load_etf_20d_avg_amount_yi={}, fetch_cls_keyword_news=(0,[]), fetch_market_sentiment={},
        ).items():
            self.enterContext(patch.object(mon, attr, return_value=result))
        self.enterContext(patch.object(mon, "HOLDINGS", sources))
        self.enterContext(patch.object(mon, "SECTORS", []))
        self.enterContext(patch.object(mon, "fetch_a_quotes", side_effect=quotes))
        self.enterContext(patch("aaa_core.position_history.get_sellable_shares", return_value=100))
        tracker = self.enterContext(patch.object(mon, "VolPulseTracker"))
        tracker.return_value.alert_engine.config.enabled = False
        clock = self.enterContext(patch.object(mon, "datetime"))
        def advance(_=0):
            if times:
                clock.now.return_value = times.pop(0)
                self.clock.return_value = clock.now.return_value.timestamp()
            else:
                raise KeyboardInterrupt
        advance()
        self.enterContext(patch.object(mon.time, "sleep", side_effect=advance))
        with patch("builtins.print"), self.assertRaises(KeyboardInterrupt):
            mon.run_monitor_loop()
        saved = mon.load_daily_state(self.day)
        self.assertEqual(saved["allocated_cash_pct"], 5, Path(mon.JOURNAL_PATH).read_text(encoding="utf-8-sig"))
        self.assertEqual(saved["open_pos_t"][stock]["price"], 98.4)
        self.assertTrue(saved["open_pos_t"][stock]["sent_second"])
        self.assertEqual(saved["open_rev_t"][fund]["sell_price"], 103)
        self.assertTrue(saved["open_rev_t"][fund]["sent_watch"])
        self.assertTrue(saved["open_rev_t"][fund]["sent_reentry"])
        journal = Path(mon.JOURNAL_PATH).read_text(encoding="utf-8-sig")
        for event in ["POS_T_BUY", "POS_T_SECOND_WATCH", "REV_T_SELL", "REV_T_HIGHER_WATCH",
                      "REV_T_REENTRY_WATCH", "REV_T_REENTRY"]:
            self.assertEqual(journal.count("," + event + ","), 1, journal)

    def test_deferred_dip_is_only_an_observation(self):
        self.sell(102)
        base = dict(trade_date="2026-12-24", close=101.1, structure=dict(
            phase="B反", broken=False, rebound=True, lower=95, upper=105))
        h, q = self.h | dict(tx_code=self.code), self.q | dict(price=99)
        result = mon.check_structure(self.s, h, base, q, datetime(2026,12,25,10), True,
                                     prev_td="2026-12-24", pos_pct=20, cash_pct=80)
        self.assertEqual(result, "DIP")
        for _ in range(2):
            mon.notify_t_followup(self.s, h, q, 1000, 0, pw=20, sent_note="", can_watch_buy=True, dip=True)
        self.assertEqual(self.kinds(), ["REV_T_SELL", "REV_T_DIP_WATCH"])
        self.assertEqual(self.s["allocated_cash_pct"], 0)
        self.assertFalse(ta.active_buy(self.s, self.code))
        self.assertTrue(self.follow(98, .2))
        self.assertFalse(mon.is_cooldown_ready(self.s, f"hold_{self.code}_pos_t"))
