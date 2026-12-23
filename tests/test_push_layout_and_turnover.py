import json
import tempfile
import unittest
from pathlib import Path

from aaa_core.market_close import aligned_amounts, volume_stats
from aaa_core.push_layout import broad_lines, dual_track_lines, market_lines, mobile_markdown


class PushLayoutAndTurnoverTest(unittest.TestCase):
    def test_shrink_new_low_bold_and_streak(self) -> None:
        # 今日 13190，较前日缩量，且创近 6 日新低、连缩 3 日
        amounts = [13190.0, 14432.0, 15000.0, 15500.0, 14200.0, 13800.0, 12000.0]
        st = volume_stats(amounts)
        self.assertEqual(st["low"], 6)
        self.assertEqual(st["streak"], 3)
        ov = {"indices": [{"name": "上证", "pct": -0.68}], **st}
        txt = "\n".join(market_lines(ov))
        self.assertIn("沪深京合计　**13,190 亿元**", txt)
        self.assertIn("较前日**缩量 1,242 亿**", txt)
        self.assertIn("**创近 6 个交易日成交额新低**", txt)
        self.assertIn("**连续 3 个交易日缩量**", txt)

    def test_expand_new_high_bold_and_streak(self) -> None:
        amounts = [21000.0, 18000.0, 16500.0, 15000.0, 16000.0, 17000.0]
        st = volume_stats(amounts)
        self.assertEqual(st["high"], 6)
        self.assertEqual(st["streak"], 3)
        txt = "\n".join(market_lines({"indices": [], **st}))
        self.assertIn("较前日**放量 3,000 亿**", txt)
        self.assertIn("**创近 6 个交易日成交额新高**", txt)
        self.assertIn("**连续 3 个交易日放量**", txt)

    def test_flat_turnover_never_shows_zero_expand(self) -> None:
        for today_v in (15000.0, 15000.2):
            st = volume_stats([today_v, 15000.0, 14000.0])
            txt = "\n".join(market_lines({"indices": [], **st}))
            self.assertIn("较前日基本持平", txt)
            self.assertNotIn("放量 0 亿", txt)

    def test_missing_data_and_gap_stops_window(self) -> None:
        # 无总成交额时提示待补
        txt = "\n".join(market_lines({"indices": []}))
        self.assertIn("指数行情待补", txt)
        self.assertIn("沪深京合计　**数据待补**", txt)

        # 第 3 天缺北交所数据时立即截断，不跨缺口计算
        dates = ["2026-12-23", "2026-12-22", "2026-12-21", "2026-12-18"]
        stocks = {(d, "SH"): 5e11 for d in dates}
        stocks.update({(d, "SZ"): 8e11 for d in dates})
        sh = {d: (3000.0, 5e11) for d in dates}
        sz = {d: (10000.0, 8e11) for d in dates}
        bj = {"2026-12-23": (1000.0, 1.9e10), "2026-12-22": (1000.0, 2.0e10), "2026-12-18": (1000.0, 1.5e10)}
        res = aligned_amounts(dates, stocks, sh, sz, bj)
        self.assertEqual(len(res), 2)

    def test_broad_lines_and_dual_track_lines(self) -> None:
        b_txt = "\n".join(broad_lines({"sh588000": {"state": "趋势结束(空仓)"}}))
        self.assertIn("- **科创50**　趋势结束(空仓)", b_txt)
        self.assertIn("- **沪深300**　待同步", b_txt)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "f8a_forward_state.json").write_text(json.dumps({
                "last_date": "2026-12-23", "csi1000_above_ma20": False,
                "nav": 1.0, "drawdown_pct": 0.0, "active_slots": 5,
                "positions": {}, "pending_candidates": [],
            }), encoding="utf-8")
            (root / "d_strong_trend_pool.json").write_text(json.dumps({
                "latest_date": "2026-12-23", "latest_picks": [], "history": {"2026-12-23": []},
            }), encoding="utf-8")
            d_txt = "\n".join(dual_track_lines("2026-12-23", root))
            self.assertIn("未站上 MA20，暂停模拟开仓", d_txt)
            self.assertIn("入池 **0 只**", d_txt)
            # 跨日未同步时明确提示待同步
            miss_txt = "\n".join(dual_track_lines("2026-12-24", root))
            self.assertIn("当日模拟账户待同步", miss_txt)

    def test_mobile_markdown_keeps_bold_and_breaks_pipes(self) -> None:
        s = mobile_markdown("- **维宏股份**｜仓位 30%｜MA55 趋势多头｜止损参考 53.44")
        self.assertIn("\n", s)
        self.assertIn("**维宏股份**", s)


if __name__ == "__main__":
    unittest.main()
