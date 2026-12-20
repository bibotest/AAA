"""反弹结构观察：收盘只看已完成日线，盘中固定使用截至昨收的区间。"""
from datetime import date, timedelta
from math import isfinite

import pandas as pd


VOLUME_MULTIPLE = 1.5
OPEN_DIP_PCT = -1.0
DIP_END_HM = 1030
WEAK_DIP_PCT = -1.8
WEAK_DIP_VWAP = -0.8
WEAK_DIP_END_HM = 1400
BAR_ENDS = (945, 1000, 1015, 1030, 1045, 1100, 1115, 1130,
            1315, 1330, 1345, 1400, 1415, 1430, 1445, 1500)


def structure_series(daily: pd.DataFrame) -> pd.DataFrame:
    """只使用截至每个收盘日已知的数据。盘后、盘中基线与历史研究共用。"""
    z, vol = daily.close, daily.volume
    valid_prices = (daily[['close', 'high', 'low']].gt(0) & daily[['close', 'high', 'low']].lt(float('inf'))).all(axis=1)
    valid = (valid_prices & (daily.low <= z) & (z <= daily.high)).rolling(55).sum().eq(55)
    low, high = daily.low.rolling(10).min(), daily.high.rolling(10).max()
    ma5, ma55 = z.rolling(5).mean(), z.rolling(55).mean()
    bounce = valid & (z <= ma55) & (z > ma5) & (ma5 > ma5.shift())
    fading = bounce.shift(fill_value=False) & (z <= ma55) & (z <= ma5)
    broken = valid & (z < low.shift())
    breakout = valid & (z > high.shift())
    vol = vol.where((vol > 0) & (vol < float('inf')))
    avg = vol.rolling(5).mean()
    width = daily.high.rolling(5).max() / daily.low.rolling(5).min()
    compressed = valid & (width < width.shift(5)) & (avg < avg.shift(5))
    return pd.DataFrame(dict(valid=valid, lower=low, upper=high, volume_ratio=vol / avg.shift(),
                             compressed=compressed, broken=broken, breakout=breakout, fading=fading,
                             rebound=bounce & ~broken, weak=z <= ma55))


def daily_structure(daily: pd.DataFrame) -> dict:
    """收盘与此前十日比较；次日监控边界则包括本日。"""
    if len(daily) < 55:
        return {}
    row = structure_series(daily.tail(56)).iloc[-1]
    if not row.valid:
        return {}
    ratio = float(row.volume_ratio)
    if row.broken:
        phase = '放量破位' if ratio >= VOLUME_MULTIPLE else '下破前10日低点'
    elif row.breakout:
        phase = '放量突破候选' if ratio >= VOLUME_MULTIPLE else '向上突破待确认'
    elif row.rebound:
        phase = 'B反缩量整理' if row.compressed else 'B反延续候选'
    elif row.fading:
        phase = 'B反走弱·失守MA5'
    elif row.compressed:
        phase = '缩量整理·方向未定'
    elif row.weak:
        phase = '反弹未确认或走弱'
    else:
        phase = '区间内观察'
    return dict(phase=phase, rebound=bool(row.rebound), broken=bool(row.broken),
                lower=float(row.lower), upper=float(row.upper), volume_ratio=ratio if isfinite(ratio) else None)


def volume_profile(daily: pd.DataFrame, bars: pd.DataFrame) -> dict[int, float]:
    """近20个完整日各节点累计均量（手）；对照日线辨别分钟源的股/手口径。"""
    if bars.empty or len(daily) < 20:
        return {}
    vols = daily.tail(20).set_index('trade_date').volume
    sub = bars[bars.trade_date.isin(vols.index)].copy()
    if sub.empty:
        return {}
    sub['hm'] = pd.to_numeric(sub.bar_time.str[11:16].str.replace(':', '', regex=False), errors='coerce')
    if not sub.hm.isin(BAR_ENDS).all() or sub.duplicated(['trade_date', 'hm']).any():
        return {}
    matrix = sub.pivot(index='trade_date', columns='hm', values='volume').reindex(index=vols.index, columns=BAR_ENDS)
    if matrix.isna().any().any() or (matrix < 0).any().any() or (vols <= 0).any():
        return {}
    scale = matrix.sum(axis=1) / vols
    if not (scale.between(0.8, 1.2) | scale.between(80, 120)).all():
        return {}
    hands = matrix.div(scale.gt(10).map({True: 100, False: 1}), axis=0)
    return hands.cumsum(axis=1).mean().to_dict()


def current_baseline(snapshot: dict, today: str, expected_prev_date: str | None = None) -> bool:
    # 优先使用数据库上证上一有效交易日（兼容法定节假日）；未传入时退回工作日推导。
    if expected_prev_date:
        target_prev = expected_prev_date
    else:
        prev = date.fromisoformat(today) - timedelta(days=1)
        while prev.weekday() >= 5:
            prev -= timedelta(days=1)
        target_prev = prev.isoformat()
    return (snapshot.get('trade_date') == target_prev and snapshot.get('close', 0) > 0
            and bool(snapshot.get('structure')))


def live_levels(snapshot: dict, q: dict) -> tuple[float, float]:
    factor = q['prev_close'] / snapshot['close']
    box = snapshot['structure']
    # 回到可报价的最小价位，避免复权浮点尾差把恰好触线误报为破位。
    decimals = 3 if snapshot.get('is_etf') else 2
    return round(box['lower'] * factor, decimals), round(box['upper'] * factor, decimals)


def live_event(snapshot: dict, q: dict, hm: int, locked: bool) -> tuple[str, str]:
    """每次报价检查价格风险；量只在完整15分钟节点比较，不用全日量做盘中分母。"""
    lo, hi = live_levels(snapshot, q)
    box = snapshot['structure']
    base = snapshot.get('volume_profile', {}).get(hm, 0)
    ratio = q['vol_hand'] / base if base > 0 else None
    volume = f'同刻量比 {ratio:.2f}×' if ratio is not None else '同刻量比待确认'
    heavy = ratio is not None and ratio >= VOLUME_MULTIPLE
    if q['price'] < lo:
        return ('BREAK_VOLUME' if heavy else 'BREAK'), f'低于前10日低点 {lo:.3f}，{volume}'
    if locked or box['broken']:
        return '', ''
    if q['price'] > hi and hm in BAR_ENDS:
        return ('UP_VOLUME' if heavy else 'UP'), f'高于前10日高点 {hi:.3f}，{volume}，非反转确认'
    if box['rebound'] and 930 <= hm <= DIP_END_HM and q['pct'] <= OPEN_DIP_PCT + 1e-9:
        return 'DIP', f"{box['phase']}｜相对昨收 {q['pct']:+.2f}%（09:30–10:30窗口），仅记录有可卖旧仓的模拟正T，未验证、不下单"
    if (
        not box['rebound']
        and 930 <= hm <= WEAK_DIP_END_HM
        and q['pct'] <= WEAK_DIP_PCT + 1e-9
        and q.get('vwap_dev', 0.0) <= WEAK_DIP_VWAP + 1e-9
        and q.get('low', 0.0) > 0
        and q['price'] > q['low'] * 1.002
    ):
        return 'DIP', f"{box['phase']}·深跌企稳｜跌幅 {q['pct']:+.2f}% / 偏离均价 {q.get('vwap_dev', 0.0):+.2f}%（已脱离日低），仅轻仓模拟观察，未验证、不下单"
    return '', ''
