"""轮动专项。使用合成行情、临时状态目录和模拟微信接口。"""
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import intraday_minute_monitor as monitor
from aaa_core.chi_pool import rotation_plan, format_chi_auction_block


class RotationTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 25, 10, 0, tzinfo=monitor.BJ_TZ)
        self.day = self.now.date().isoformat()
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(monitor, "BASE_DIR", str(folder)))
        self.enterContext(patch.object(monitor, "JOURNAL_PATH", str(folder / "journal.csv")))
        self.send = self.enterContext(patch.object(monitor, "push_wechat", return_value=True))
        self.data = {
            "stocks": [{"tx_code": "a", "name": "来源"}, {"tx_code": "b", "name": "目标"}],
            "rotation_plan": {"from_tx_code": "a", "to_tx_code": "b",
                              "date": self.day, "expected_upside_pct": 10},
        }
        self.plan = rotation_plan(self.data, self.day)
        self.state = monitor.load_daily_state(self.day)

    def tick(self, minute, a=110, high=110, b=100, extra=None, source=None):
        now = self.now + timedelta(minutes=minute)
        def quote(price):
            return dict(price=price, prev_close=100, open=100, vwap_valid=True, vwap=100,
                        low=98, pct=price - 100, quote_time=now.strftime("%H%M%S"),
                        quote_date=now.strftime("%Y%m%d"))
        quotes = {}
        if a:
            quotes["a"] = quote(a) | {"high": high} | (source or {})
        if b:
            quotes["b"] = quote(b) | (extra or {})
        monitor.notify_rotation(self.state, self.plan, quotes, now)

    def kinds(self):
        return [c.kwargs["meta"]["signal_type"] for c in self.send.call_args_list]

    def test_three_independent_and_persisted(self):
        self.tick(0, b=99.9)
        self.tick(1, a=108, b=100.1)
        self.assertEqual(self.kinds(), ["CHI_ROT_REACH", "CHI_ROT_PULLBACK", "CHI_ROT_SUPPORT"])
        self.state = monitor.load_daily_state(self.day)
        self.tick(40, a=110, high=112)
        self.tick(41, a=109, high=112)
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(len(self.state["last_alert"]), 3)

    def test_support_without_pullback_or_sale(self):
        self.tick(0)
        self.tick(1, a=111, high=111, b=100.1)
        self.assertEqual(self.kinds(), ["CHI_ROT_REACH", "CHI_ROT_SUPPORT"])
        self.assertIn("是否已兑现", self.send.call_args.args[1])
        self.assertEqual(self.state["allocated_cash_pct"], 0)

    def test_support_waits_for_source_and_rejects_stale_quotes(self):
        self.tick(0, 109, 109)
        self.tick(1, 109, 109)
        self.tick(2, source={"quote_date": "20261224"})
        self.tick(3, source={"quote_time": "093000"})
        self.send.assert_not_called()
        self.tick(4)
        self.tick(5, extra={"quote_time": "100400"})
        self.tick(8)
        self.assertEqual(self.kinds(), ["CHI_ROT_REACH"])

    def test_no_bad_support(self):
        self.tick(0)
        for m, (px, override) in enumerate([
            (91, {"low": 90}), (100, {"vwap_valid": False}), (100, {"vwap": 0}),
            (100, {"vwap": 109}), (100, {"low": 99.8}), (100.4, {}),
            (100.1, {}), (100.1, {"low": 97}), (100.1, {"vwap": float("nan")}),
        ], 1):
            self.tick(m, b=px, extra=override)
        self.state["structure_locks"] = {"b": "破位"}
        self.tick(10)
        self.tick(11)
        self.assertEqual(self.kinds(), ["CHI_ROT_REACH"])

    def test_restart_after_peak_reports_only_risk(self):
        self.tick(0, a=92, high=112, b=None)
        self.assertEqual(self.kinds(), ["CHI_ROT_PULLBACK"])
        self.assertNotIn("兑现窗", self.send.call_args.args[1])

    def test_failed_delivery_retries_without_blocking_other_kinds(self):
        self.send.side_effect = [False, True, True]
        self.tick(0, high=112, b=None)
        self.assertEqual(len(self.state["last_alert"]), 1)
        self.tick(1, high=112, b=None)
        self.assertEqual(self.kinds(), ["CHI_ROT_REACH", "CHI_ROT_PULLBACK", "CHI_ROT_REACH"])

    def test_vwap_break_requires_valid_price(self):
        self.tick(0, a=109.5, b=None, source={"vwap": 109.8, "vwap_valid": False})
        self.assertEqual(self.kinds(), ["CHI_ROT_REACH"])
        self.tick(1, a=109.5, b=None, source={"vwap": 109.8})
        self.assertEqual(self.kinds(), ["CHI_ROT_REACH", "CHI_ROT_PULLBACK"])

    def test_defensive_mode_and_exact_threshold(self):
        self.state["market_regime"] = "DEFENSE"
        self.tick(0, a=24.96, high=24.96, source={"prev_close": 22.7, "vwap": 24})
        self.send.assert_not_called()
        self.tick(1, a=24.97, high=24.97, source={"prev_close": 22.7, "vwap": 24})
        self.tick(2, a=0)
        self.assertEqual(self.kinds(), ["CHI_ROT_REACH", "CHI_ROT_SUPPORT"])
        self.assertIn("仅作观察", self.send.call_args.args[1])

    def test_plan_and_auction(self):
        self.assertIsNone(rotation_plan(self.data, "2026-12-26"))
        self.assertIsNone(rotation_plan(self.data | {"stocks": []}, self.day))
        items = {c: {"open": 101, "gap_pct": 1} for c in ("a", "b")}
        body = format_chi_auction_block(items, today_str=self.day, data=self.data)
        self.assertIn("轮动来源", body)
        self.assertIn("轮动目标", body)
        self.assertNotIn("可买", body)
        self.assertNotIn("确定性买入", body)
