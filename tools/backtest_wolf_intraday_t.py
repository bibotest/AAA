#!/usr/bin/env python3
"""离线回测：狼大日内做T规则（缩转放+站上VWAP买点 / 缩量二次不过高卖点）及“放转缩”反证对比。

数据源：minute_cache/minutes_1m_*_core.csv.gz（纯离线，不发微信、不连外网）。
用法：
  python -X utf8 tools/backtest_wolf_intraday_t.py
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent.parent
CACHE_DIR = BASE_DIR / "minute_cache"


def _hhmm_int(ts_str: str) -> int:
    # ts format: "2026-12-23 09:31" or "2026-12-23 09:31:00"
    part = str(ts_str).strip().split()[-1]
    hh, mm = part.split(":")[:2]
    return int(hh) * 100 + int(mm)


def _is_etf(secid: str) -> bool:
    code = str(secid).split(".")[-1]
    return code.startswith(("5", "15", "16"))


def _compute_signals_for_day(df: pd.DataFrame) -> dict[str, list[dict[str, Any]]]:
    """对单只标的单个交易日的 1 分钟 K 线生成信号并计算后验收益。"""
    df = df.sort_values("ts").reset_index(drop=True)
    n = len(df)
    if n < 30:
        return {"buy_shrink_to_expand": [], "buy_expand_to_shrink_bait": [], "sell_shrink_double_top": [], "roundtrip": []}

    close = df["close"].astype(float).to_numpy()
    high = df["high"].astype(float).to_numpy()
    low = df["low"].astype(float).to_numpy()
    vol = df["vol"].astype(float).to_numpy()
    vwap = df["vwap"].astype(float).to_numpy()
    ts = df["ts"].astype(str).to_numpy()
    hm = np.array([_hhmm_int(t) for t in ts], dtype=int)

    # 滚动均量（过去 20 分钟均值，不含当前）
    vol_s = pd.Series(vol)
    vol_ma20 = vol_s.shift(1).rolling(20, min_periods=5).mean().to_numpy()
    vol_prev5 = vol_s.shift(1).rolling(5, min_periods=5).mean().to_numpy()
    vol_cur3 = vol_s.rolling(3, min_periods=3).mean().to_numpy()

    eod_close = float(close[-1])
    secid = str(df["secid"].iloc[0])
    name = str(df["name"].iloc[0]) if "name" in df.columns else secid
    trade_date = str(ts[0])[:10]

    buy_s2e: list[dict[str, Any]] = []
    buy_e2s_bait: list[dict[str, Any]] = []
    sell_sdt: list[dict[str, Any]] = []
    roundtrip: list[dict[str, Any]] = []

    last_s2e_i = -999
    last_bait_i = -999
    last_sell_i = -999

    # 1. 买点扫描：缩转放 + 站上分时均线 VWAP（对比反写陷阱：放转缩 + 站上 VWAP）
    for i in range(10, n - 15):
        if hm[i] < 935 or hm[i] > 1435:
            continue
        if not (np.isfinite(vol_ma20[i]) and vol_ma20[i] > 0 and np.isfinite(vol_prev5[i]) and np.isfinite(vol_cur3[i])):
            continue
        if vwap[i] <= 0 or close[i] <= 0:
            continue

        # 站上分时均线：当前收盘 >= VWAP，且前 3 分钟内曾处于 VWAP 下方（刚上穿/回踩站上，避免高位追涨）
        crossed_or_reclaimed = (close[i] >= vwap[i]) and bool(
            np.any(close[max(0, i - 3) : i] < vwap[max(0, i - 3) : i])
        )
        near_vwap = (close[i] / vwap[i] - 1.0) * 100.0 <= 1.0
        if not (crossed_or_reclaimed and near_vwap):
            continue

        # 缩转放：此前 5m 均量偏缩（<= 0.90 * ma20），当前 3m 均量放大（>= 1.5 * prev5 且 >= 1.2 * ma20）
        is_s2e = (vol_prev5[i] <= 0.90 * vol_ma20[i]) and (vol_cur3[i] >= 1.50 * vol_prev5[i]) and (vol_cur3[i] >= 1.20 * vol_ma20[i])
        # 反写陷阱（放转缩）：此前 5m 放量（>= 1.30 * ma20），当前 3m 明显缩量（<= 0.65 * prev5）
        is_e2s_bait = (vol_prev5[i] >= 1.30 * vol_ma20[i]) and (vol_cur3[i] <= 0.65 * vol_prev5[i])

        def _make_buy_rec(idx: int) -> dict[str, Any]:
            ep = float(close[idx])
            ret_15m = (float(close[min(n - 1, idx + 15)]) / ep - 1.0) * 100.0
            ret_30m = (float(close[min(n - 1, idx + 30)]) / ep - 1.0) * 100.0
            ret_eod = (eod_close / ep - 1.0) * 100.0
            max_after = (float(np.max(high[idx + 1 :])) / ep - 1.0) * 100.0 if idx + 1 < n else 0.0
            min_after = (float(np.min(low[idx + 1 :])) / ep - 1.0) * 100.0 if idx + 1 < n else 0.0
            return {
                "date": trade_date,
                "secid": secid,
                "name": name,
                "is_etf": _is_etf(secid),
                "idx": idx,
                "ts": ts[idx],
                "hm": int(hm[idx]),
                "price": ep,
                "ret_15m": ret_15m,
                "ret_30m": ret_30m,
                "ret_eod": ret_eod,
                "max_after": max_after,
                "min_after": min_after,
            }

        if is_s2e and (i - last_s2e_i >= 15):
            buy_s2e.append(_make_buy_rec(i))
            last_s2e_i = i
        if is_e2s_bait and (i - last_bait_i >= 15):
            buy_e2s_bait.append(_make_buy_rec(i))
            last_bait_i = i

    # 2. 卖点扫描：缩量二次不过高
    # 维护此前已形成的局部高点 peak1（至少经历 >= 0.6% 回撤），当二次上攻接近 peak1（-0.8% ~ +0.1%）
    # 且近 5m 量能明显低于 peak1 附近 5m 量能（<= 0.80），同时当前 K 线转弱（close < high 或 close <= prev_close）
    peak_price = float(high[0])
    peak_idx = 0
    peak_vol5 = float(np.mean(vol[:5]))
    pulled_back = False

    for i in range(10, n - 5):
        if high[i] > peak_price * 1.0015:
            peak_price = float(high[i])
            peak_idx = i
            peak_vol5 = float(np.mean(vol[max(0, i - 4) : i + 1]))
            pulled_back = False
            continue

        if peak_price > 0 and (1.0 - low[i] / peak_price) * 100.0 >= 0.6:
            pulled_back = True

        if hm[i] < 945 or hm[i] > 1450:
            continue
        if not pulled_back or (i - peak_idx < 8) or (i - last_sell_i < 20):
            continue

        gap_to_peak = (high[i] / peak_price - 1.0) * 100.0
        cur_vol5 = float(np.mean(vol[max(0, i - 4) : i + 1]))
        vol_shrink = peak_vol5 > 0 and (cur_vol5 <= 0.80 * peak_vol5)
        stalling = close[i] <= close[i - 1] or (high[i] > close[i] and (high[i] - close[i]) / close[i] >= 0.0015)

        if (-0.8 <= gap_to_peak <= 0.15) and vol_shrink and stalling:
            sp = float(close[i])
            # 卖点后验：卖出后是否下跌（saved > 0 表示卖对了，即后续价格低于卖出价）
            saved_15m = (1.0 - float(close[min(n - 1, i + 15)]) / sp) * 100.0
            saved_30m = (1.0 - float(close[min(n - 1, i + 30)]) / sp) * 100.0
            saved_eod = (1.0 - eod_close / sp) * 100.0
            max_dip_after = (1.0 - float(np.min(low[i + 1 :])) / sp) * 100.0 if i + 1 < n else 0.0
            max_miss_after = (float(np.max(high[i + 1 :])) / sp - 1.0) * 100.0 if i + 1 < n else 0.0
            sell_sdt.append({
                "date": trade_date,
                "secid": secid,
                "name": name,
                "is_etf": _is_etf(secid),
                "idx": i,
                "ts": ts[i],
                "hm": int(hm[i]),
                "price": sp,
                "peak_price": peak_price,
                "vol_ratio": cur_vol5 / peak_vol5 if peak_vol5 > 0 else 1.0,
                "saved_15m": saved_15m,
                "saved_30m": saved_30m,
                "saved_eod": saved_eod,
                "max_dip_after": max_dip_after,
                "max_miss_after": max_miss_after,
            })
            last_sell_i = i

    # 3. 闭环正T回测：买入（缩转放+站上VWAP）后，若后续出现“缩量二次不过高”则按该价T出，否则尾盘14:55平仓
    sell_indices = {s["idx"]: s for s in sell_sdt}
    sorted_sells = sorted(sell_sdt, key=lambda x: x["idx"])
    eod_exit_idx = next((idx for idx in range(n - 1, -1, -1) if hm[idx] <= 1455), n - 1)
    for b in buy_s2e:
        bi = b["idx"]
        matched_sell = next((s for s in sorted_sells if s["idx"] >= bi + 5), None)
        if matched_sell is not None:
            exit_p = matched_sell["price"]
            exit_ts = matched_sell["ts"]
            exit_type = "缩量二次不过高"
        else:
            exit_p = float(close[eod_exit_idx])
            exit_ts = ts[eod_exit_idx]
            exit_type = "尾盘14:55平仓"
        gross_ret = (exit_p / b["price"] - 1.0) * 100.0
        # 扣除双边摩擦成本（印花税0.05%+双向佣金滑点约0.05% ≈ 0.10%，ETF约0.02%）
        cost_pct = 0.02 if b["is_etf"] else 0.10
        net_ret = gross_ret - cost_pct
        roundtrip.append({
            "date": trade_date,
            "secid": secid,
            "name": name,
            "is_etf": b["is_etf"],
            "buy_ts": b["ts"],
            "buy_price": b["price"],
            "exit_ts": exit_ts,
            "exit_price": exit_p,
            "exit_type": exit_type,
            "gross_ret": gross_ret,
            "net_ret": net_ret,
        })

    return {
        "buy_shrink_to_expand": buy_s2e,
        "buy_expand_to_shrink_bait": buy_e2s_bait,
        "sell_shrink_double_top": sell_sdt,
        "roundtrip": roundtrip,
    }


def _summ_buy(rows: list[dict[str, Any]], label: str) -> str:
    if not rows:
        return f"- **{label}**: 0 笔信号"
    df = pd.DataFrame(rows)
    n = len(df)
    wr_15 = (df["ret_15m"] > 0).mean() * 100
    wr_30 = (df["ret_30m"] > 0).mean() * 100
    wr_eod = (df["ret_eod"] > 0).mean() * 100
    wr_peak08 = (df["max_after"] >= 0.8).mean() * 100
    return (
        f"- **{label}** (`n={n}`): "
        f"15m胜率 `{wr_15:.1f}%` (均 `{df['ret_15m'].mean():+.2f}%`) | "
        f"30m胜率 `{wr_30:.1f}%` (均 `{df['ret_30m'].mean():+.2f}%`) | "
        f"收盘胜率 `{wr_eod:.1f}%` (均 `{df['ret_eod'].mean():+.2f}%`) | "
        f"后续摸+0.8%占比 `{wr_peak08:.1f}%` (均最高 `{df['max_after'].mean():+.2f}%` / 均回撤 `{df['min_after'].mean():+.2f}%`)"
    )


def _summ_sell(rows: list[dict[str, Any]], label: str) -> str:
    if not rows:
        return f"- **{label}**: 0 笔信号"
    df = pd.DataFrame(rows)
    n = len(df)
    wr_15 = (df["saved_15m"] > 0).mean() * 100
    wr_30 = (df["saved_30m"] > 0).mean() * 100
    wr_eod = (df["saved_eod"] > 0).mean() * 100
    wr_dip08 = (df["max_dip_after"] >= 0.8).mean() * 100
    return (
        f"- **{label}** (`n={n}`): "
        f"15m回落胜率 `{wr_15:.1f}%` (均省 `{df['saved_15m'].mean():+.2f}%`) | "
        f"30m回落胜率 `{wr_30:.1f}%` (均省 `{df['saved_30m'].mean():+.2f}%`) | "
        f"收盘卖对率 `{wr_eod:.1f}%` (均省 `{df['saved_eod'].mean():+.2f}%`) | "
        f"后续给>=0.8%接回差价占比 `{wr_dip08:.1f}%` (均最大回撤 `{df['max_dip_after'].mean():+.2f}%` / 卖飞风险 `{df['max_miss_after'].mean():+.2f}%`)"
    )


def _summ_rt(rows: list[dict[str, Any]], label: str) -> str:
    if not rows:
        return f"- **{label}**: 0 笔闭环"
    df = pd.DataFrame(rows)
    n = len(df)
    wr_gross = (df["gross_ret"] > 0).mean() * 100
    wr_net = (df["net_ret"] > 0).mean() * 100
    hit_sdt = (df["exit_type"] == "缩量二次不过高").sum()
    return (
        f"- **{label}** (`n={n}`, 触发二次不过高止盈 `{hit_sdt}` 笔): "
        f"毛胜率 `{wr_gross:.1f}%` (均 `{df['gross_ret'].mean():+.2f}%`) | "
        f"扣费净胜率 `{wr_net:.1f}%` (均 `{df['net_ret'].mean():+.2f}%`, 中位 `{df['net_ret'].median():+.2f}%`)"
    )


def main() -> None:
    files = sorted(CACHE_DIR.glob("minutes_1m_*_core.csv.gz"))
    if not files:
        raise SystemExit(f"未找到分钟缓存文件：{CACHE_DIR}")

    all_s2e: list[dict[str, Any]] = []
    all_bait: list[dict[str, Any]] = []
    all_sell: list[dict[str, Any]] = []
    all_rt: list[dict[str, Any]] = []
    days_info: list[str] = []

    for fp in files:
        df = pd.read_csv(fp, dtype={"secid": str, "ts": str})
        n_syms = int(df["secid"].nunique())
        days_info.append(f"{fp.name} ({n_syms}只)")
        for _, grp in df.groupby("secid", sort=False):
            res = _compute_signals_for_day(grp)
            all_s2e.extend(res["buy_shrink_to_expand"])
            all_bait.extend(res["buy_expand_to_shrink_bait"])
            all_sell.extend(res["sell_shrink_double_top"])
            all_rt.extend(res["roundtrip"])

    print("=== 狼大日内做T规则离线回测（基于本地 1m 核心池缓存） ===")
    print("样本文件:", " | ".join(days_info))
    print()

    print("【一、买点对比：真规则（缩转放+站上VWAP） vs 污染AI陷阱（放转缩+站上VWAP）】")
    print(_summ_buy(all_s2e, "全样本·缩转放+站上VWAP"))
    print(_summ_buy([r for r in all_s2e if not r["is_etf"]], "仅个股·缩转放+站上VWAP"))
    print(_summ_buy([r for r in all_s2e if (945 <= r["hm"] <= 1030) or (1400 <= r["hm"] <= 1430)], "狼大黄金窗(09:45-10:30 & 14:00-14:30)·缩转放"))
    print(_summ_buy(all_bait, "全样本·放转缩+站上VWAP（污染AI反写陷阱）"))
    print(_summ_buy([r for r in all_bait if not r["is_etf"]], "仅个股·放转缩+站上VWAP（污染AI反写陷阱）"))
    print()

    print("【二、卖点验证：缩量二次不过高】")
    print(_summ_sell(all_sell, "全样本·缩量二次不过高"))
    print(_summ_sell([r for r in all_sell if not r["is_etf"]], "仅个股·缩量二次不过高"))
    print(_summ_sell([r for r in all_sell if r["hm"] >= 1000], "10:00后·缩量二次不过高"))
    print()

    print("【三、完整正T闭环（缩转放买 -> 缩量二次不过高卖 / 14:55平）】")
    print(_summ_rt(all_rt, "全样本闭环"))
    print(_summ_rt([r for r in all_rt if not r["is_etf"]], "仅个股闭环"))
    print(_summ_rt([r for r in all_rt if r["exit_type"] == "缩量二次不过高"], "仅命中二次不过高卖出的闭环"))
    print()

    # 按日期拆解
    print("【四、分交易日表现（全样本闭环）】")
    if all_rt:
        rt_df = pd.DataFrame(all_rt)
        for dt, grp in rt_df.groupby("date"):
            print(_summ_rt(grp.to_dict("records"), f"{dt}"))
    print()

    # 展示最近一天（最新日期）的典型闭环明细 Top 8
    if all_rt:
        rt_df = pd.DataFrame(all_rt)
        latest_dt = rt_df["date"].max()
        sub = rt_df[rt_df["date"] == latest_dt].sort_values("net_ret", ascending=False)
        print(f"【五、最新缓存日 {latest_dt} 闭环样例（前5盈利 / 后5亏损）】")
        for _, r in pd.concat([sub.head(5), sub.tail(5)]).drop_duplicates().iterrows():
            print(
                f"  {r['name']}({r['secid']}) 买 {r['buy_ts'][11:16]}@{r['buy_price']:.3f} -> "
                f"卖 {r['exit_ts'][11:16]}@{r['exit_price']:.3f} [{r['exit_type']}] 净收益 {r['net_ret']:+.2f}%"
            )


if __name__ == "__main__":
    main()
