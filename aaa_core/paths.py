"""应用目录和跨设备升级时的旧文件兼容。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def runtime_path(root: str | Path, group: str, name: str) -> Path:
    """优先使用新目录。若另一台电脑只有旧文件，则继续读写原文件。"""
    base = Path(root)
    current = base / "runtime" / group / name
    legacy = base / name
    return legacy if not current.exists() and legacy.is_file() else current


def state_path(root: str | Path, date: str) -> Path:
    return runtime_path(root, "state", f"intraday_state_{date}.json")


def review_path(root: str | Path, date: str) -> Path:
    return Path(root) / "reports" / f"daily_minute_review_{date}.md"
