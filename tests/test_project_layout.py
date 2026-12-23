"""只用临时文件和模拟行情验证项目目录与共用函数。"""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import daily_scanner as scanner
import intraday_minute_monitor as monitor
import nga_wolf_monitor as wolf
import sync_daily_minutes as review
from aaa_core import chi_pool, position_history, radar_hub, trade_calendar
from aaa_core.paths import review_path, runtime_path, state_path
from tools import backtest_common, sync_etf_and_minutes


class LayoutTests(unittest.TestCase):
    def test_shared_sources_and_project_root(self):
        root = Path(__file__).resolve().parents[1]
        self.assertEqual(position_history.DEFAULT_HISTORY_PATH, root / "position_history.json")
        self.assertEqual(trade_calendar.DEFAULT_CACHE_DIR, root / "minute_cache")
        self.assertEqual(chi_pool.DEFAULT_POOL_PATH, root / "chi_pool.json")
        self.assertEqual(Path(radar_hub.DEFAULT_CONFIG_PATH), root / "radar_sources.json")
        self.assertIs(scanner.fetch_us_overnight, monitor.fetch_us_overnight)
        tx = scanner.to_tx_code("000001.SZ")
        targets = sync_etf_and_minutes.build_minute_targets([{"tx_code": tx}] * 2)
        self.assertEqual([t[1] for t in targets if t[0] == tx], ["000001.SZ"])

    def test_monitor_state_visible_to_review(self):
        day = "2026-01-06"
        news = [{"title": "测试快讯"}]
        with tempfile.TemporaryDirectory() as td, patch.object(monitor, "BASE_DIR", td):
            root = Path(td)
            monitor.save_daily_state({"date": day, "major_news_log": news})
            self.assertTrue((root / "runtime/state/intraday_state_2026-01-06.json").is_file())
            self.assertEqual(monitor.load_daily_state(day)["major_news_log"], news)
            self.assertEqual(review.load_day_major_news(day, root), news)
            self.assertEqual(review_path(root, day), root / "reports/daily_minute_review_2026-01-06.md")

    def test_legacy_only_then_both_locations(self):
        day = "2026-01-06"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old = root / f"intraday_state_{day}.json"
            old.write_text('{"major_news_log":[{"title":"old"}]}', encoding="utf8")
            self.assertEqual(state_path(root, day), old)
            self.assertEqual(review.load_day_major_news(day, root), [{"title": "old"}])
            new = root / "runtime/state" / old.name
            new.parent.mkdir(parents=True)
            new.write_text('{"major_news_log":[{"title":"new"}]}', encoding="utf8")
            self.assertEqual(review.load_day_major_news(day, root), [{"title": "new"}])

    def test_first_write_creates_state_and_log_dirs(self):
        with tempfile.TemporaryDirectory() as td:
            path = runtime_path(td, "state", "wolf_monitor_state.json")
            wolf.save_state({"last_pid": 42}, path)
            self.assertEqual(wolf.load_state(path)["last_pid"], 42)
            journal = runtime_path(td, "logs", "signal_journal.csv")
            with patch.object(monitor, "JOURNAL_PATH", str(journal)):
                monitor.log_signal("TEST", "sz000001", "Test", 1, 1, 0, "mock")
            self.assertIn("TEST,sz000001", journal.read_text(encoding="utf-8-sig"))

    def test_backtest_loader_readonly_and_ordered(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "sample.db"
            with self.assertRaises(sqlite3.OperationalError):
                backtest_common.load_daily_bars(path)
            self.assertFalse(path.exists())
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("CREATE TABLE daily_bars(symbol, name, trade_date, open, high, low, close, volume, amount)")
                conn.executemany("INSERT INTO daily_bars(symbol, trade_date) VALUES (?,?)", [
                    ("B", "2009-06-01"), ("A", "2009-06-02"), ("A", "2009-05-31"), ("A", "2009-06-01"),
                ])
            rows = backtest_common.load_daily_bars(path)
            self.assertEqual(list(zip(rows.symbol, rows.trade_date)),
                             [("A", "2009-06-01"), ("A", "2009-06-02"), ("B", "2009-06-01")])
