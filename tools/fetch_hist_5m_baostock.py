#!/usr/bin/env python3
"""使用免费 BaoStock 拉取核心池近 1~2 年 5 分钟历史 K 线，存为单个精简 Parquet（~20-40MB，不进 Git）供深度回测。

首次运行前请安装：pip install baostock pyarrow
用法：
  python fetch_hist_5m_baostock.py --years 1
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

try:
    import config as cfg
except Exception:
    cfg = None

BASE_DIR = Path(__file__).resolve().parent

DEFAULT_CORE_EXTRA = [
    "sh.510300", "sh.588000", "sz.159915",  # 核心宽基参考
]


def to_bs_code(tx_code: str) -> str:
    c = tx_code.strip().lower()
    if c.startswith(("sh", "sz")):
        return f"{c[:2]}.{c[2:]}"
    if "." in c:
        num, mkt = c.split(".", 1)
        return f"{mkt}.{num}"
    return f"{'sh' if c.startswith(('5', '6')) else 'sz'}.{c}"


def main() -> None:
    ap = argparse.ArgumentParser(description="BaoStock 免费拉取核心池 5 分钟历史 K 线")
    ap.add_argument("--years", type=int, default=1, help="回溯年数（建议 1~2 年，默认 1）")
    ap.add_argument("--freq", default="5", choices=("5", "15", "30", "60"), help="分钟周期（默认 5）")
    args = ap.parse_args()

    try:
        import baostock as bs
    except ImportError as exc:
        raise SystemExit("请先安装 baostock：pip install baostock pyarrow") from exc

    codes: list[str] = []
    if cfg is not None:
        for h in getattr(cfg, "HOLDINGS", []) or []:
            bc = to_bs_code(h["tx_code"])
            if bc not in codes:
                codes.append(bc)
    for extra in DEFAULT_CORE_EXTRA:
        if extra not in codes:
            codes.append(extra)

    end_dt = datetime.now().strftime("%Y-%m-%d")
    start_dt = (datetime.now() - timedelta(days=365 * args.years)).strftime("%Y-%m-%d")
    print(f"[BaoStock] 登录并拉取 {len(codes)} 只标的 {start_dt} ~ {end_dt} 的 {args.freq} 分钟 K 线...", flush=True)

    lg = bs.login()
    if lg.error_code != "0":
        raise SystemExit(f"BaoStock 登录失败: {lg.error_msg}")

    frames: list[pd.DataFrame] = []
    try:
        for idx, code in enumerate(codes, 1):
            rs = bs.query_history_k_data_plus(
                code,
                "date,time,code,open,high,low,close,volume,amount",
                start_date=start_dt,
                end_date=end_dt,
                frequency=args.freq,
                adjustflag="2",  # 前复权
            )
            rows = []
            while rs.error_code == "0" and rs.next():
                rows.append(rs.get_row_data())
            if rows:
                df = pd.DataFrame(rows, columns=rs.fields)
                for col in ("open", "high", "low", "close", "volume", "amount"):
                    df[col] = pd.to_numeric(df[col], errors="coerce")
                frames.append(df)
                print(f"  [{idx}/{len(codes)}] {code}: {len(df)} 根", flush=True)
            else:
                print(f"  [{idx}/{len(codes)}] {code}: 无数据（ETF 若无分钟线将跳过）", flush=True)
    finally:
        bs.logout()

    if not frames:
        raise SystemExit("未拉取到任何历史分钟数据。")

    out_path = BASE_DIR / f"hist_{args.freq}m_core_{args.years}y.parquet"
    full_df = pd.concat(frames, ignore_index=True)
    full_df.to_parquet(out_path, index=False)
    size_mb = out_path.stat().st_size / (1024 * 1024)
    print(f"[完成] 共 {len(full_df):,} 行，已保存至 {out_path.name}（{size_mb:.2f} MB，已自动 .gitignore 不进 Git）", flush=True)


if __name__ == "__main__":
    main()
