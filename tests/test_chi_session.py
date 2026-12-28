"""双票观察。模拟行情和微信，状态放在临时目录。"""
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
import tempfile
import unittest

import intraday_minute_monitor as m
from aaa_core import chi_session as cs


class Session(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(m, "BASE_DIR", str(root)))
        self.enterContext(patch.object(m, "JOURNAL_PATH", str(root / "signals.csv")))
        self.push = self.enterContext(patch.object(m, "push_wechat", return_value=True))
        self.day = "2026-12-28"
        self.s = m.load_daily_state(self.day)
        self.plan = cs.active(m.load_chi_pool(), self.day)
        self.h, self.w = "sz002104", "sz300508"

    def feed(self, tm, rows):
        now = datetime(2026,12,28,tm//100,tm%100,tzinfo=m.BJ_TZ)
        quotes = {c: dict(quote_date="20261228", quote_time=f"{tm:04}00", open=100,
                          prev_close=100, price=100, low=98, vwap_valid=True, vwap=99) | d
                  for c,d in rows.items()}
        m.notify_chi_session(self.s, self.plan, quotes, now)

    def keys(self):
        return [x.kwargs["meta"]["signal_type"] for x in self.push.call_args_list]

    def test_expectation_and_reseal(self):
        q = {self.h: dict(prev_close=13.43, open=14.77, price=14.77, low=14.77)}
        self.feed(925, q)
        self.feed(930, q)
        self.s = m.load_daily_state(self.day)
        q[self.h]["low"] = 14.70
        self.feed(936, q)
        self.feed(937, q)
        self.assertEqual(self.keys(), ["CHI_HB_OPEN","CHI_HB_BREAK"])
        self.assertIn("回到涨停价", self.push.call_args.args[0])

    def test_not_limit_failed_push_and_no_false_break(self):
        q = {self.h: dict(prev_close=13.43,open=14.76,price=14.77,low=14.76)}
        self.push.side_effect = [False, True]
        self.feed(925,q)
        self.feed(926,q)
        self.feed(930,q)
        self.assertEqual(self.keys(), ["CHI_HB_OPEN"]*2)
        self.assertIn("预期落空", self.push.call_args.args[0])

    def test_guard_expiry_stale_missing(self):
        self.assertIsNone(cs.active(m.load_chi_pool(), "2026-12-29"))
        self.feed(924,{self.h:{}})
        self.feed(925,{self.h:dict(quote_date="20261225")})
        self.feed(926,{self.h:dict(quote_time="092400")})
        self.feed(927,{self.h:dict(open=0)})
        self.push.assert_not_called()
        self.feed(931,{})
        self.assertEqual(self.keys(), ["CHI_HB_MISSING","CHI_CYBER_MISSING"])

    def test_cyber_strength_and_missing(self):
        codes = self.plan["cyber"]
        rows = {c:dict(open=103 if i<2 else 100) for i,c in enumerate(codes[:3])}
        self.feed(925,rows)
        self.push.assert_not_called()
        self.feed(926,rows | {codes[3]:dict(open=104)})
        self.assertEqual(self.keys(),["CHI_CYBER_OPEN"])
        self.assertIn("强开",self.push.call_args.args[0])

    def test_dip_fall_then_stable(self):
        self.s["broad_ma55_broken"] = True
        self.feed(940,{self.w:dict(price=99)})
        self.feed(941,{self.w:dict(price=98.9)})
        self.feed(942,{self.w:dict(price=99,low=97.7)})
        self.assertEqual(self.keys(),["CHI_WH_DIP"])
        self.feed(943,{self.w:dict(price=99.1,low=97.7)})
        self.assertIn("暂停常规正T",self.push.call_args.args[1])
        self.feed(944,{self.w:dict(price=99.5,low=97.7)})
        self.assertEqual(self.keys(),["CHI_WH_DIP","CHI_WH_STABLE"])
        self.assertEqual(self.s["allocated_cash_pct"],0)
        self.assertEqual(self.s["open_pos_t"],{})

    def test_support_fails_after_restart(self):
        self.feed(941,{self.w:dict(price=99)})
        self.feed(942,{self.w:dict(price=99.3)})
        self.s = m.load_daily_state(self.day)
        self.feed(943,{self.w:dict(price=98,low=97.9)})
        self.feed(944,{self.w:dict(price=99,low=97.9)})
        self.assertEqual(self.keys(),["CHI_WH_DIP","CHI_WH_STABLE","CHI_WH_RISK"])

    def test_defensive_lock(self):
        self.feed(940,{self.w:dict(price=99)})
        self.s["structure_locks"]={self.w:"break"}
        self.feed(941,{self.w:dict(price=99.3)})
        self.feed(942,{self.w:dict(price=99.4)})
        self.assertEqual(self.keys(),["CHI_WH_DIP","CHI_WH_RISK"])

    def test_rotation_requires_both_sectors_and_stock(self):
        rows = {c:dict(price=99) for c in self.plan["cyber"]}
        rows[self.w] = dict(price=100)
        self.feed(950,rows)
        rows[self.w]["price"]=101
        self.feed(951,rows)
        self.push.assert_not_called()
        rows[self.w]["price"]=101.2
        rows[self.plan["robot"]]=dict(price=101.5)
        self.feed(952,rows)
        self.assertEqual(self.keys(),["CHI_ROBOT"])
