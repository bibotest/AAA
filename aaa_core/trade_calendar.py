"""中国 A 股法定节假日与交易日历工具（自动联网拉取 + 本地 JSON 缓存 + 内置官方兜底表）。"""
from __future__ import annotations

import json
import ssl
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

from aaa_core.paths import ROOT

BASE_DIR = ROOT
DEFAULT_CACHE_DIR = BASE_DIR / "minute_cache"

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
SSL_CTX = ssl.create_default_context()

# 国务院办公厅官方节假日放假安排内置兜底（仅收录工作日休市日期；周末默认休市，调休上班日 A 股仍休市）
BUILTIN_OFF_DAYS: dict[int, set[str]] = {
    2025: {
        # 元旦
        "2025-01-01",
        # 春节 (1/28 - 2/4)
        "2025-01-28", "2025-01-29", "2025-01-30", "2025-01-31",
        "2025-02-01", "2025-02-02", "2025-02-03", "2025-02-04",
        # 清明 (4/4 - 4/6)
        "2025-04-04", "2025-04-05", "2025-04-06",
        # 劳动节 (5/1 - 5/5)
        "2025-05-01", "2025-05-02", "2025-05-03", "2025-05-04", "2025-05-05",
        # 端午 (5/31 - 6/2)
        "2025-05-31", "2025-06-01", "2025-06-02",
        # 国庆 + 中秋 (10/1 - 10/8)
        "2025-10-01", "2025-10-02", "2025-10-03", "2025-10-04",
        "2025-10-05", "2025-10-06", "2025-10-07", "2025-10-08",
    },
    2026: {
        # 元旦 (1/1 - 1/3)
        "2026-01-01", "2026-01-02", "2026-01-03",
        # 春节 (2/15 - 2/23)
        "2026-02-15", "2026-02-16", "2026-02-17", "2026-02-18",
        "2026-02-19", "2026-02-20", "2026-02-21", "2026-02-22", "2026-02-23",
        # 清明 (4/4 - 4/6)
        "2026-04-04", "2026-04-05", "2026-04-06",
        # 劳动节 (5/1 - 5/5)
        "2026-05-01", "2026-05-02", "2026-05-03", "2026-05-04", "2026-05-05",
        # 端午 (6/19 - 6/21)
        "2026-06-19", "2026-06-20", "2026-06-21",
        # 中秋 (9/25 - 9/27)
        "2026-09-25", "2026-09-26", "2026-09-27",
        # 国庆 (10/1 - 10/7)
        "2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04",
        "2026-10-05", "2026-10-06", "2026-10-07",
    },
    2027: {
        # 元旦
        "2027-01-01", "2027-01-02", "2027-01-03",
    },
}

_MEM_CACHE: dict[tuple[int, str], set[str]] = {}


def _fetch_holidays_online(year: int, timeout: float = 5.0) -> set[str] | None:
    """从公开节假日接口拉取中国法定放假日期（isOffDay=True）。"""
    # 源 1：holiday-cn (GitHub/jsDelivr 静态 JSON，结构稳定)
    urls = [
        f"https://fastly.jsdelivr.net/gh/NateScarlet/holiday-cn@master/{year}.json",
        f"https://cdn.jsdelivr.net/gh/NateScarlet/holiday-cn@master/{year}.json",
    ]
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
                data = json.loads(r.read().decode("utf-8", errors="ignore"))
            days = data.get("days") if isinstance(data, dict) else None
            if isinstance(days, list) and days:
                return {
                    str(item["date"]).strip()
                    for item in days
                    if isinstance(item, dict) and item.get("isOffDay") is True and item.get("date")
                }
        except Exception:
            continue

    # 源 2：timor.tech 节假日接口
    try:
        url = f"https://timor.tech/api/holiday/year/{year}"
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
            data = json.loads(r.read().decode("utf-8", errors="ignore"))
        hol = data.get("holiday") if isinstance(data, dict) else None
        if isinstance(hol, dict) and hol:
            out: set[str] = set()
            for item in hol.values():
                if isinstance(item, dict) and item.get("holiday") is True and item.get("date"):
                    out.add(str(item["date"]).strip())
            if out:
                return out
    except Exception:
        pass
    return None


def load_ashare_holidays(
    year: int,
    *,
    cache_dir: Path | str | None = None,
    allow_network: bool = True,
) -> set[str]:
    """加载指定年份中国 A 股法定休市日期集合（优先本地缓存 -> 自动联网拉取并缓存 -> 内置官方兜底）。"""
    cdir = Path(cache_dir) if cache_dir is not None else DEFAULT_CACHE_DIR
    mem_key = (int(year), str(cdir.resolve()))
    if mem_key in _MEM_CACHE:
        return set(_MEM_CACHE[mem_key])

    cache_file = cdir / f"ashare_holidays_{int(year)}.json"
    if cache_file.exists():
        try:
            raw = json.loads(cache_file.read_text(encoding="utf-8"))
            days = raw.get("off_days") if isinstance(raw, dict) else raw
            if isinstance(days, list) and days:
                s = {str(d).strip() for d in days if str(d).strip()}
                _MEM_CACHE[mem_key] = s
                return set(s)
        except Exception:
            pass

    fetched = _fetch_holidays_online(int(year)) if allow_network else None
    if fetched:
        try:
            cdir.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(
                json.dumps(
                    {
                        "year": int(year),
                        "source": "online_holiday_api",
                        "off_days": sorted(fetched),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception:
            pass
        _MEM_CACHE[mem_key] = set(fetched)
        return set(fetched)

    fallback = set(BUILTIN_OFF_DAYS.get(int(year), set()))
    _MEM_CACHE[mem_key] = fallback
    return set(fallback)


def is_ashare_trading_day(
    date_str: str,
    *,
    cache_dir: Path | str | None = None,
    allow_network: bool = True,
) -> bool:
    """判断 YYYY-MM-DD 是否为 A 股交易日（周末及法定节假日均休市；调休周末同样休市）。"""
    d = datetime.strptime(date_str, "%Y-%m-%d").date()
    if d.weekday() >= 5:
        return False
    off_days = load_ashare_holidays(d.year, cache_dir=cache_dir, allow_network=allow_network)
    return date_str not in off_days


def prev_ashare_trading_day(
    today_str: str,
    *,
    cache_dir: Path | str | None = None,
    allow_network: bool = True,
) -> str:
    """返回严格早于 today_str 的最近一个 A 股真实交易日（自动跳过周末与法定节假日）。"""
    d: date = datetime.strptime(today_str, "%Y-%m-%d").date() - timedelta(days=1)
    for _ in range(30):
        ds = d.strftime("%Y-%m-%d")
        if is_ashare_trading_day(ds, cache_dir=cache_dir, allow_network=allow_network):
            return ds
        d -= timedelta(days=1)
    return d.strftime("%Y-%m-%d")
