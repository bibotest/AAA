"""使用 SQLite 在线备份 API 生成独立、经过校验的日线库快照。"""
import argparse
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path


def backup(source: Path, directory: Path) -> Path:
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src:
        src.execute("SELECT symbol, trade_date FROM daily_bars LIMIT 1")
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        target = directory / f"{source.stem}-{stamp}.db"
        with tempfile.TemporaryDirectory(dir=directory) as work:
            partial = Path(work) / "snapshot.db"
            with closing(sqlite3.connect(partial)) as dest:
                src.backup(dest, pages=2048)
                # 备份应当可以单文件移走，不依赖同目录的 WAL 文件。
                dest.execute("PRAGMA journal_mode=DELETE")
                if dest.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise sqlite3.DatabaseError("快照校验失败")
                if not dest.execute("SELECT 1 FROM daily_bars LIMIT 1").fetchone():
                    raise ValueError("日线表为空，未生成快照")
            # 同一文件系统内原子发布；即使文件名冲突也不覆盖历史备份。
            target.hardlink_to(partial)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, help="默认读取 config.DB_PATH")
    parser.add_argument("--output", type=Path, default=Path(__file__).resolve().parent / "backups")
    args = parser.parse_args()
    if args.source is None:
        from config import DB_PATH

        args.source = Path(DB_PATH)
    print(backup(args.source, args.output))
