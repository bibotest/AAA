#!/usr/bin/env python3
"""V4.0 热点轮动日历、多源发酵雷达 & 全周期分时红买绿卖量价图离线单元测试。"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing

from aaa_core import intraday_chart_data as icd
from aaa_core import radar_hub as rh
from aaa_core import web_dashboard_builder as wdb


class TestRadarV40(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "test_radar.db")
        rh.init_radar_tables(self.db_path)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_composite_ranks_and_noise_filter(self) -> None:
        self.assertTrue(rh._is_noise_board("昨日涨停_含一字"))
        self.assertTrue(rh._is_noise_board("融资融券"))
        self.assertFalse(rh._is_noise_board("光刻机"))
        self.assertFalse(rh._is_noise_board("减速器"))

        rows = [
            {"board_code": "BK1", "board_name": "减速器", "pct": 4.5, "amt_yi": 220.0, "up_count": 40, "down_count": 5},
            {"board_code": "BK2", "board_name": "光刻机", "pct": 2.1, "amt_yi": 180.0, "up_count": 25, "down_count": 10},
            {"board_code": "BK3", "board_name": "边缘概念", "pct": -1.2, "amt_yi": 12.0, "up_count": 3, "down_count": 20},
        ]
        ranked = rh.compute_composite_ranks(rows)
        self.assertEqual([r["board_name"] for r in ranked], ["减速器", "光刻机", "边缘概念"])
        self.assertEqual([r["rank"] for r in ranked], [1, 2, 3])

    def test_calendar_matrix_sorting_and_holdings_highlight(self) -> None:
        days = ["2026-12-18", "2026-12-21", "2026-12-22"]
        for d_idx, dt in enumerate(days):
            rows = [
                {"board_code": "BK10", "board_name": "减速器", "pct": 3.0, "amt_yi": 150.0, "score": 0.9, "rank": 1, "top_stock": "田中精机", "top_stock_pct": 10.2},
                {"board_code": "BK20", "board_name": "光刻机", "pct": 1.0, "amt_yi": 120.0, "score": 0.6, "rank": 8 + d_idx, "top_stock": "芯源微", "top_stock_pct": 4.1},
            ]
            rh.save_sector_ranks(self.db_path, dt, rows)

        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "INSERT INTO sector_holdings_map(board_code, board_name, matched_symbols, updated_at) VALUES (?, ?, ?, ?)",
                ("BK10", "减速器", json.dumps(["田中精机(300461)"], ensure_ascii=False), "2026-12-22 15:05:00"),
            )
            conn.commit()

        cal = rh.build_calendar_matrix(self.db_path, days=20, max_rows=10)
        self.assertEqual(cal["dates"], days)
        self.assertEqual(cal["rows"][0]["board_name"], "减速器")
        self.assertEqual(cal["rows"][0]["avg_rank"], 1.0)
        self.assertEqual(cal["rows"][0]["matched_holdings"], ["田中精机(300461)"])

    def test_parse_rss_and_atom(self) -> None:
        rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>SemiNews</title>
          <item>
            <title>ASML plans 30% DUV capacity expansion by 2027</title>
            <description><![CDATA[<p>ASML confirmed DUV lithography expansion.</p>]]></description>
            <link>/news/asml-duv</link>
            <pubDate>Tue, 22 Dec 2026 09:10:00 GMT</pubDate>
          </item>
        </channel></rss>"""
        parsed_rss = rh.parse_rss_or_atom(rss_xml, source_name="TrendForce", source_type="rss", category="半导体")
        self.assertEqual(len(parsed_rss), 1)
        self.assertIn("ASML", parsed_rss[0]["title"])

        atom_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>AI Feed</title>
          <entry>
            <title>Anthropic launches Claude 5.6</title>
            <link rel="alternate" href="/news/claude56" />
            <updated>2026-12-22T08:00:00Z</updated>
            <summary>Lower inference cost.</summary>
          </entry>
        </feed>"""
        parsed_atom = rh.parse_rss_or_atom(atom_xml, source_name="Anthropic News", source_type="rss", category="AI动态")
        self.assertEqual(len(parsed_atom), 1)
        self.assertEqual(parsed_atom[0]["url"], "/news/claude56")

    def test_fermenting_event_clustering_and_delta_1h(self) -> None:
        now_ts = int(time.time())
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.executemany(
                """
                INSERT INTO radar_news_items
                    (item_hash, source_name, source_type, category, title, summary, url,
                     pub_ts, first_seen_ts, topic_tag, impact_level, impact_tag, matched_holdings)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    ("h1", "TrendForce", "rss", "半导体", "ASML plans 30% DUV capacity expansion despite MATCH Act", "", "/item/1", now_ts - 600, now_ts - 600, "半导体设备/光刻", "", "", json.dumps(["科创半导ETF"], ensure_ascii=False)),
                    ("h2", "EE Times", "rss", "半导体", "ASML DUV capacity expansion 30% by 2027 after MATCH Act", "", "/item/2", now_ts - 300, now_ts - 300, "半导体设备/光刻", "", "", json.dumps(["科创半导ETF"], ensure_ascii=False)),
                    ("h3", "财联社", "domestic", "A股快讯", "某公司发布常规年度股东大会通知", "", "/item/3", now_ts - 7200, now_ts - 7200, "", "", "", "[]"),
                ],
            )
            conn.commit()

        clusters = rh.build_fermenting_clusters(self.db_path, hours=24, now_ts=now_ts, limit=10)
        self.assertEqual(len(clusters), 2)
        self.assertEqual(clusters[0]["independent_sources"], 2)
        self.assertEqual(clusters[0]["delta_1h"], 2)
        self.assertIn("Δ1h +2", clusters[0]["heat_badge"])

    def test_tick_orderflow_aggregation_15s_60s_and_buy_sell_amounts(self) -> None:
        self.assertEqual(icd.to_em_secid("588170"), "1.588170")
        self.assertEqual(icd.to_em_secid("300461.SZ"), "0.300461")

        # 09:30:03 主买 300 手 @ 10.00 = 300,000 元; 09:30:20 主卖 100 手 @ 10.00 = 100,000 元
        details = [
            "09:30:03,10.00,300,15,2",
            "09:30:20,10.00,100,5,1",
        ]
        bars_60 = icd.aggregate_ticks_to_bars(details, step_sec=60, prev_close=10.0)
        self.assertEqual(len(bars_60), 1)
        b = bars_60[0]
        self.assertEqual(b["t"], "09:30")
        self.assertAlmostEqual(b["amt"], 400000.0, places=1)
        self.assertAlmostEqual(b["buy_amt"], 300000.0, places=1)
        self.assertAlmostEqual(b["sell_amt"], 100000.0, places=1)
        self.assertAlmostEqual(b["buy_ratio"], 0.75, places=4)
        self.assertEqual(b["trades"], 20)

        bars_15 = icd.aggregate_ticks_to_bars(details, step_sec=15, prev_close=10.0)
        self.assertEqual(len(bars_15), 2)
        self.assertEqual(bars_15[0]["buy_ratio"], 1.0)
        self.assertEqual(bars_15[1]["buy_ratio"], 0.0)

    def test_multi_timeframe_kline_parse_and_ma55(self) -> None:
        # 构造 60 根日K，验证第 55 根起有精确 MA55 且红买/绿卖金额之和等于总金额
        klines = [
            f"2026-10-{(i % 28) + 1:02d},10.0,10.5,10.6,9.9,1000,1020000,7.0,5.0"
            for i in range(60)
        ]
        bars = icd.parse_em_klines_to_bars(klines, is_intraday_only_latest=False, prev_close=10.0)
        self.assertEqual(len(bars), 60)
        self.assertIsNone(bars[53]["ma55"])
        self.assertAlmostEqual(bars[54]["ma55"], 10.5, places=3)
        self.assertGreater(bars[0]["buy_ratio"], 0.75)
        self.assertAlmostEqual(bars[0]["buy_amt"] + bars[0]["sell_amt"], bars[0]["amt"], places=2)

    def test_render_dashboard_html_with_kline_tab(self) -> None:
        html_out = wdb.render_dashboard_html(
            calendar_data={"dates": ["2026-12-22"], "latest_date": "2026-12-22", "rows": []},
            fermenting_clusters=[],
            review_ctx={"latest_pos_date": "2026-12-22", "holdings": [], "watchlist": [], "chi_pool": [], "push_count": 0},
            source_status=[],
            prefetched_charts={"588170": {"symbol": "588170", "name": "科创半导ETF", "periods": {}}},
            serve_mode=True,
        )
        self.assertIn("个股分时与全周期 K 线", html_out)
        self.assertIn('data-p="week"', html_out)
        self.assertIn('data-p="month"', html_out)
        self.assertIn("kline-canvas", html_out)
        self.assertIn("/api/kline", html_out)


if __name__ == "__main__":
    unittest.main()
