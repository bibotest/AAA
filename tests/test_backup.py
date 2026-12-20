import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from backup_db import backup


class BackupTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.source = Path(work.name) / "market.db"
        self.directory = Path(work.name) / "backups"

    def test_live_wal_snapshot_is_independent(self):
        with closing(sqlite3.connect(self.source)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("CREATE TABLE daily_bars(symbol, trade_date)")
            writer.execute("INSERT INTO daily_bars VALUES ('TEST', '2025-01-02')")
            writer.commit()
            first = backup(self.source, self.directory)
            writer.execute("INSERT INTO daily_bars VALUES ('TEST', '2025-01-03')")
            writer.commit()
            second = backup(self.source, self.directory)
        for path, count in [(first, 1), (second, 2)]:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM daily_bars").fetchone()[0], count)
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_missing_source_is_not_created(self):
        with self.assertRaises(sqlite3.OperationalError):
            backup(self.source, self.directory)
        self.assertFalse(self.source.exists())

    def test_empty_table_does_not_publish_snapshot(self):
        with closing(sqlite3.connect(self.source)) as writer:
            writer.execute("CREATE TABLE daily_bars(symbol, trade_date)")
        with self.assertRaises(ValueError):
            backup(self.source, self.directory)
        self.assertEqual(list(self.directory.iterdir()), [])
