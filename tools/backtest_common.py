"""历史回测共用的数据读取与指数均线计算。"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
import pandas as pd


def load_daily_bars(path: str | Path) -> pd.DataFrame:
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        return pd.read_sql_query(
            "SELECT symbol, name, trade_date, open, high, low, close, volume, amount "
            "FROM daily_bars WHERE trade_date >= '2009-06-01' ORDER BY symbol, trade_date",
            conn,
        )


def build_index_gates(raw: pd.DataFrame, sym: str, fallback: dict[str, tuple[bool, bool]] | None = None):
    sub = raw[raw["symbol"] == sym].sort_values("trade_date").reset_index(drop=True)
    dates = sub["trade_date"].to_numpy()
    c = sub["close"].to_numpy(dtype=np.float64)
    ma20 = pd.Series(c).rolling(20).mean().to_numpy()
    ma60 = pd.Series(c).rolling(60).mean().to_numpy()
    out = {}
    for i, d in enumerate(dates):
        ok20 = bool(c[i] > ma20[i]) if not np.isnan(ma20[i]) else False
        ok60 = bool(c[i] > ma60[i]) if not np.isnan(ma60[i]) else False
        out[d] = (ok20, ok60)
    if fallback:
        for d, val in fallback.items():
            if d not in out:
                out[d] = val
    return out, dates, c
