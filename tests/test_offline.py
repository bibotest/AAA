"""用脱敏模板和临时文件验证 V3 数据接口，不启动行情和推送。"""
import os
import runpy
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
config = ModuleType('config')
with patch.dict(os.environ, SERVERCHAN_KEY=""):
    config.__dict__.update(runpy.run_path(str(ROOT / 'config.example.py')))
    # 只恢复 config，不能撤销 NumPy 等原生扩展的模块缓存。
    previous = sys.modules.get("config")
    sys.modules["config"] = config
    try:
        import build_local_db as builder
        import daily_scanner as scanner
        import intraday_minute_monitor as monitor
    finally:
        if previous is None:
            del sys.modules["config"]
        else:
            sys.modules["config"] = previous


class OfflineTest(unittest.TestCase):
    def test_template_is_private_by_default(self):
        self.assertEqual(config.SERVERCHAN_KEY, "")
        self.assertFalse(config.HOLDINGS)
        self.assertFalse(config.SECTORS)

    def test_symbol_mapping(self):
        self.assertEqual(scanner.to_tx_code("000001.SZ"), "sz000001")
        self.assertEqual(scanner.to_tx_code("600000.SH"), "sh600000")

    def test_watchlist_round_trip(self):
        items = [{"tx_code": "sz000001", "name": "测试", "tag": "首板"}]
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "watchlist.json")
            with patch.object(monitor, "WATCHLIST_PATH", path):
                self.assertEqual(monitor.load_watchlist_payload(), ("", [], {}))
                scanner.atomic_write_json(path, {"generated_date": "2025-01-02", "items": items})
                self.assertEqual(monitor.load_watchlist_payload(), ("2025-01-02", items, {}))
                self.assertFalse(Path(path + ".tmp").exists())

    def test_open_gate_boundaries(self):
        gate = monitor.evaluate_watch_gate
        for tag, lower, upper in [("Opt首板", 0, 6.5), ("Opt低位点火", -2, 4.5)]:
            with self.subTest(tag=tag):
                item = {"tag": tag}
                self.assertEqual(gate(item, None), "PENDING")
                self.assertEqual(gate(item, {"open": 0}), "PENDING")
                self.assertEqual(gate(item, {"open": 10, "gap_pct": lower}), "ALLOW_BUY")
                self.assertEqual(gate(item, {"open": 10, "gap_pct": upper}), "ALLOW_BUY")
                self.assertEqual(gate(item, {"open": 10, "gap_pct": upper + .01}), "WATCH_ONLY")
                self.assertEqual(gate(item, {"open": 10, "gap_pct": lower - .01}), "WATCH_ONLY")
                item["relay_gate"] = "WATCH_ONLY"
                self.assertEqual(gate(item, {"open": 10, "gap_pct": 1}), "WATCH_ONLY")

    def test_low_coverage_preserves_watchlist_and_failed_push_can_retry(self):
        today = "2025-01-02"
        index = scanner.pd.DataFrame({"close": [10.0] * 70, "trade_date": [today] * 70})
        with tempfile.TemporaryDirectory() as folder:
            watch = Path(folder) / "watchlist.json"
            last = Path(folder) / "last.txt"
            watch.write_text("[]", encoding="utf-8")
            last.write_text("2024-12-31", encoding="utf-8")
            with (
                patch.object(scanner.tickflow.TickFlow, "free") as client,
                patch.object(scanner, "DB_PATH", str(Path(folder) / "isolated_offline.db")),
                patch.object(scanner, "WATCHLIST_PATH", str(watch)),
                patch.object(scanner, "LAST_DATE_PATH", str(last)),
                patch.object(scanner, "sync_and_evaluate_core_trends", return_value=[]),
                patch.object(scanner, "ensure_local_db_updated", return_value=True),
                patch.object(scanner, "load_bars_from_local_db", return_value={}),
                patch.object(scanner, "fetch_market_sentiment", return_value={"summary_line": "测试"}),
                patch.object(scanner, "fetch_us_overnight", return_value={}),
                patch.object(scanner, "push_wechat", return_value=False) as send,
                patch("builtins.print"),
            ):
                client.return_value.klines.get.return_value = index
                scanner.main()
                self.assertIn("覆盖不足", send.call_args.args[0])
                self.assertEqual(watch.read_text(encoding="utf-8"), "[]")
                self.assertEqual(last.read_text(encoding="utf-8"), "2024-12-31")
                # 放宽模拟数据的覆盖门槛，单独测试正常报告的推送状态。
                with patch.object(scanner, "MIN_SCANNED_COUNT", 0):
                    scanner.main()
                    self.assertIn("盘后", send.call_args.args[0])
                    self.assertEqual(last.read_text(encoding="utf-8"), "2024-12-31")
                    send.return_value = True
                    scanner.main()
                    self.assertEqual(last.read_text(encoding="utf-8"), today)

    def test_sentiment_threshold_and_date_cache(self):
        from aaa_core import sentiment_pool as pool

        for sealed, friendly in [(2, False), (3, True)]:
            with self.subTest(sealed=sealed), patch.object(pool, "_CACHE", {}):
                rows = [{"c": i + 1, "fbt": 93100} for i in range(sealed)]
                with patch.object(pool, "_fetch_em_pool", side_effect=[rows, [{}] * (5 - sealed), []]) as fetch:
                    result = pool.fetch_market_sentiment("2025-01-02")
                    self.assertEqual(result["relay_friendly"], friendly)
                    self.assertEqual(result["zt_map"]["000001"]["fbt"], "09:31")
                    self.assertEqual(pool.fetch_market_sentiment("20250102"), result)
                    self.assertEqual(fetch.call_count, 3)

    def test_momentum_ignores_stale_quotes(self):
        with patch.object(monitor, "_ts_history", {}):
            self.assertEqual(monitor.update_5m_momentum("test", 1, 0), 0)
            self.assertEqual(monitor.update_5m_momentum("test", 3, 300), 2)
            self.assertEqual(monitor.update_5m_momentum("test", 4, 900), 0)

    def test_schema_repeated_init_and_duplicate_rejection(self):
        with closing(sqlite3.connect(":memory:")) as db:
            builder.init_db(db)
            builder.init_db(db)
            insert = "INSERT INTO daily_bars(symbol, trade_date) VALUES ('TEST','2025-01-02')"
            db.execute(insert)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(insert)
            indexes = db.execute("PRAGMA index_info(idx_daily_date)").fetchall()
            self.assertEqual([row[2] for row in indexes], ["trade_date"])
