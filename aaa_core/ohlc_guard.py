#!/usr/bin/env python3
"""OHLC 4价完整性校验工具（过滤 NaN/Inf、<=0 或 high/low 倒挂的脏 K 线）。"""
from __future__ import annotations

import math
from typing import Any


def is_valid_ohlc(o: float, h: float, l: float, c: float, tol: float = 1e-6) -> bool:
    try:
        ov, hv, lv, cv = float(o), float(h), float(l), float(c)
    except Exception:
        return False
    if not (math.isfinite(ov) and math.isfinite(hv) and math.isfinite(lv) and math.isfinite(cv)):
        return False
    if ov <= 0 or hv <= 0 or lv <= 0 or cv <= 0:
        return False
    if hv + tol < lv:
        return False
    if hv + tol < max(ov, cv):
        return False
    if lv - tol > min(ov, cv):
        return False
    return True


def filter_valid_ohlc_bars(
    bars: list[dict[str, Any]],
    keys: tuple[str, str, str, str] = ("open", "high", "low", "close"),
) -> tuple[list[dict[str, Any]], int]:
    ko, kh, kl, kc = keys
    kept: list[dict[str, Any]] = []
    dropped = 0
    for b in bars:
        if is_valid_ohlc(b.get(ko, 0), b.get(kh, 0), b.get(kl, 0), b.get(kc, 0)):
            kept.append(b)
        else:
            dropped += 1
    return kept, dropped
