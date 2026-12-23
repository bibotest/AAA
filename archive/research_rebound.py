"""只读结构事件对照，不调用行情、推送或交易接口。"""
import argparse
import sqlite3
from contextlib import closing
from pathlib import Path

import pandas as pd

from aaa_core.rebound import VOLUME_MULTIPLE, structure_series


def events(db, start, end):
    calendar = pd.Index([r[0] for r in db.execute(
        "SELECT trade_date FROM daily_bars WHERE symbol='000001.SH' AND trade_date<=? ORDER BY trade_date", (end,)
    )])
    rows = []
    # 只用可交易 ETF，避免把指数及其跟踪基金重复计权。
    for symbol in ['159952.SZ', '588170.SH', '588000.SH', '510300.SH', '512100.SH']:
        d = pd.read_sql_query(
            'SELECT trade_date,open,high,low,close,volume FROM etf_daily_bars WHERE symbol=? AND trade_date<=? ORDER BY trade_date',
            db, params=[symbol, end], index_col='trade_date',
        ).reindex(calendar)
        flags = structure_series(d)
        setup = (flags.compressed & ~flags.broken & ~flags.breakout).shift(1, fill_value=False)
        # 先算信号，再看未来报价；日期缺失不顺延，未到期留空。
        event = flags.broken | (setup & flags.breakout)
        subset = pd.DataFrame(dict(symbol=symbol, setup=setup, down=flags.broken,
                                   heavy=flags.volume_ratio >= VOLUME_MULTIPLE), index=calendar)
        entry = d.open.shift(-1)
        tradable = (d.volume > 0) & (d.high > d.low)
        for k in (5, 10, 20):
            complete = tradable.rolling(k).sum().shift(-k).eq(k)
            subset[k] = ((d.close.shift(-k) / entry - 1) * 100 - .30).where((entry > 0) & complete)
        rows.append(subset[event & (calendar >= start) & flags.volume_ratio.notna()])
    return pd.concat(rows).rename_axis('date').reset_index()


def report(df):
    for label, mask in [('研究对照：仅放量下破', df.down & df.heavy), ('新：全部下破', df.down),
                        ('新增：非放量下破', df.down & ~df.heavy), ('整理后向下', df.setup & df.down),
                        ('整理后向上', df.setup & ~df.down)]:
        group = df[mask]
        print(label, '事件', len(group), '日期', group.date.nunique())
        for k in (5, 10, 20):
            values = group.dropna(subset=[k]).groupby('date')[k].mean()
            if len(values):
                print(f'  D+{k} 有效日 {len(values)}，日等权净均值 {values.mean():+.2f}%，中位 {values.median():+.2f}%，净跌占比 {(values < 0).mean():.1%}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=Path(__file__).with_name('ashare_20y.db'))
    parser.add_argument('--start', default='2021-01-01')
    parser.add_argument('--end', required=True)
    args = parser.parse_args()
    with closing(sqlite3.connect(args.db.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.execute('PRAGMA query_only=ON')
        conn.execute('PRAGMA trusted_schema=OFF')
        report(events(conn, args.start, args.end))
