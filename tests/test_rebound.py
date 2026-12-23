"""用模拟行情、临时日志验证结构和正T提醒，禁止实际联网。"""
from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

from aaa_core.rebound import BAR_ENDS, current_baseline, daily_structure, live_event, volume_profile, structure_series
try:
    from tests.test_offline import monitor, scanner
except ImportError:
    from test_offline import monitor, scanner


def sample():
    prices = [120] * 45 + [90, 101, 94, 98, 96, 97, 98, 99, 99, 100]
    return pd.DataFrame({
        'trade_date': pd.bdate_range(end='2026-12-18', periods=55).strftime('%Y-%m-%d'),
        'close': prices, 'high': [p + 1 for p in prices], 'low': [p - 1 for p in prices],
        'volume': [1600] * 50 + [800] * 5,
    })


class StructureTests(unittest.TestCase):
    def test_bounce_and_fading(self):
        d = sample()
        self.assertEqual(daily_structure(d.iloc[1:]), {})
        b = daily_structure(d)
        self.assertTrue(b['rebound'])
        self.assertEqual(b['phase'], 'B反缩量整理')
        d.loc[55] = ['2026-12-21', 97, 101, 96, 700]
        self.assertEqual(daily_structure(d)['phase'], 'B反走弱·失守MA5')
        self.assertFalse(daily_structure(d)['rebound'])

    def test_price_first_and_latest_day_exclusion(self):
        d = sample()
        d.loc[54, ['close', 'low']] = [80, 79]
        b = daily_structure(d)
        self.assertTrue(b['broken'])
        self.assertEqual(b['lower'], 79)
        self.assertIn('下破', b['phase'])
        d.loc[54, 'volume'] = 5000
        self.assertEqual(daily_structure(d)['phase'], '放量破位')
        d.loc[54, ['close', 'high', 'low']] = [122, 123, 121]  # 此前十日含一根高点为121的K线
        self.assertIn('放量突破', daily_structure(d)['phase'])

    def test_no_future_bars_and_no_volume_required_for_break(self):
        d = sample()
        d.loc[54, ['low', 'close', 'volume']] = [78, 79, 0]
        before = structure_series(d)
        self.assertTrue(daily_structure(d)['broken'])
        self.assertIsNone(daily_structure(d)['volume_ratio'])
        d.loc[55] = ['2026-12-21', 180, 200, 100, 8000]
        pd.testing.assert_frame_equal(before, structure_series(d).iloc[:-1])

    def test_volume_units_and_missing_bars(self):
        d = sample()
        rows = []
        for i, row in enumerate(d.tail(20).itertuples()):
            for hm in BAR_ENDS:
                rows.append((row.trade_date, f'{row.trade_date} {hm // 100:02}:{hm % 100:02}:00',
                             row.volume / 16 * (100 if i % 2 else 1)))
        bars = pd.DataFrame(rows, columns=['trade_date', 'bar_time', 'volume'])
        profile = volume_profile(d, bars)
        self.assertEqual(profile[945], 87.5)
        self.assertEqual(profile[1500], 1400)
        self.assertFalse(volume_profile(d, bars.iloc[1:]))
        bars.loc[0, 'volume'] = 1e8
        self.assertFalse(volume_profile(d, bars))


class MonitorTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(monitor, 'BASE_DIR', folder))
        self.enterContext(patch.object(monitor, 'JOURNAL_PATH', str(Path(folder) / 'events.csv')))
        self.enterContext(patch('urllib.request.urlopen', side_effect=AssertionError('offline')))
        self.send = self.enterContext(patch.object(monitor, 'push_wechat', return_value=True))
        self.h = dict(tx_code='szTEST', name='测试', stop_pct=-5, rev_t_vwap=2, pos_t_vwap=-1)
        self.base = dict(trade_date='2026-12-18', close=200, structure=dict(
            phase='B反延续候选', broken=False, rebound=True, lower=194, upper=210, volume_ratio=.88),
            volume_profile={945: 100}, state='趋势结束(空仓)')
        self.q = dict(open=99, price=99, prev_close=100, low=98, pct=-1, gap_pct=-1,
                      vol_hand=150, vwap_valid=True, vwap=99, vwap_dev=0,
                      quote_date='20261221', quote_time='093100')
        self.now = datetime(2026, 12, 21, 9, 31, tzinfo=monitor.BJ_TZ)
        self.state = monitor.load_daily_state('2026-12-21')

    def check(self, can=True):
        monitor.check_structure(self.state, self.h, self.base, self.q, self.now, can)

    def test_stale_and_invalid_quotes(self):
        self.assertTrue(current_baseline(self.base, '2026-12-21'))
        self.assertFalse(current_baseline(self.base, '2026-12-22'))
        self.assertEqual(monitor.quote_tick(self.q, self.now), self.now)
        for change in [dict(quote_date='20261218'), dict(quote_time='092900'), dict(quote_time='999999'),
                       dict(quote_time=''), dict(open=0)]:
            self.assertIsNone(monitor.quote_tick(self.q | change, self.now))
        self.base['trade_date'] = '2026-12-17'
        self.check()
        self.send.assert_not_called()

    def test_open_dip_is_observation_only_and_deduplicated(self):
        self.check(False)
        self.send.assert_not_called()
        self.check()
        self.state = monitor.load_daily_state('2026-12-21')
        self.check()
        self.send.assert_called_once()
        self.assertIn('模拟观察', self.send.call_args.args[0])
        self.assertIn('STRUCTURE_DIP', Path(monitor.JOURNAL_PATH).read_text(encoding='utf-8-sig'))
        self.assertEqual(live_event(self.base, self.q, 1031, False)[0], '')
        self.assertEqual(live_event(self.base, self.q, 929, False)[0], '')
        self.assertEqual(live_event(self.base, self.q | {'pct': -.99}, 930, False)[0], '')
        self.base['structure']['rebound'] = False
        self.assertEqual(live_event(self.base, self.q, 930, False)[0], '')

    def test_break_precedes_dip_and_escalates_once_after_restart(self):
        self.q.update(price=96, low=96, pct=-4)
        self.send.return_value = False
        self.check()
        self.state = monitor.load_daily_state('2026-12-21')
        self.assertTrue(monitor.blocked(self.state, 'szTEST'))
        self.assertFalse(self.state['last_alert'])
        self.send.return_value = True
        self.check()
        self.assertIn('结构破位预警', self.send.call_args.args[0])
        self.now = self.now.replace(minute=45)
        self.check()
        self.check()
        self.assertIn('放量升级', self.send.call_args.args[0])
        self.q.update(price=106, pct=6)
        self.check()
        self.assertEqual(self.send.call_count, 3)
        self.assertFalse(monitor.blocked(monitor.load_daily_state('2026-12-22'), 'szTEST'))

    def test_missing_volume_never_suppresses_price_warning(self):
        self.base['volume_profile'] = {}
        self.q.update(vol_hand=0, low=96)
        self.check()
        self.assertIn('结构破位预警', self.send.call_args.args[0])
        self.assertTrue(monitor.blocked(self.state, 'szTEST'))

    def test_opening_breach_blocks_same_symbol_before_gate(self):
        self.q['open'] = 96
        monitor.lock_structure(self.state, 'szTEST', self.base, self.q, opening=True)
        self.assertTrue(monitor.blocked(self.state, 'szTEST'))
        self.check()
        self.assertIn('开盘下破', self.send.call_args.args[1])

    def test_previous_break_locks_even_inside_new_range(self):
        self.base['structure']['broken'] = True
        self.check()
        self.assertTrue(monitor.blocked(self.state, 'szTEST'))
        self.assertIn('昨日收盘破位', self.send.call_args.args[1])

    def test_stop_and_breakout(self):
        self.state['holding_state']['szTEST'] = 'RISK_BLOCK'
        self.check()
        self.send.assert_not_called()
        q = self.q | {'price': 106, 'pct': 6}
        self.assertEqual(live_event(self.base, q, 945, False)[0], 'UP_VOLUME')
        self.assertEqual(live_event(self.base, q | {'vol_hand': 149}, 945, False)[0], 'UP')
        self.assertIn('B反观察', scanner._format_trend_item(self.base | {'name': '测试'}, 10))

    def test_premarket_preview_uses_real_price_and_does_not_lock_monitor(self):
        self.base['symbol'] = 'TEST.SZ'
        wl = dict(generated_date='2026-12-18', items=[dict(name='候选', tx_code='szABC')])
        with (
            patch.object(monitor, 'HOLDINGS', [self.h]),
            patch.object(monitor, 'SERVERCHAN_KEY', 'test'),
            patch.object(monitor, 'premarket_context', return_value=('2026-12-18', '市场', {'TEST.SZ': 100})),
            patch.object(monitor, 'read_watchlist', return_value=wl),
            patch.object(monitor, 'datetime') as clock,
            patch.object(monitor, 'load_intraday_trend_baselines', return_value={'szTEST': self.base}),
            patch.object(monitor, 'acquire_single_instance_lock') as lock,
            patch.object(monitor, 'save_daily_state') as save,
            patch('sys.argv', ['monitor', '--premarket-once']),
        ):
            clock.now.return_value = self.now
            monitor.main()
            self.send.assert_called_once()
            title, body = self.send.call_args.args
            self.assertIn('预览', title)
            self.assertIn('97.000～105.000', body)
            self.assertIn('B反延续候选', body)
            self.assertIn('候选（', body.replace('**', ''))
            self.assertEqual(self.send.call_args.kwargs['retries'], 0)
            save.assert_not_called()
            lock.assert_not_called()
            wl['generated_date'] = '2026-12-17'
            self.assertNotIn('szABC', monitor.premarket_report('2026-12-21', {'szTEST': self.base}, preview=False)[1])

    def test_scheduled_premarket_only_marks_success_and_survives_restart(self):
        with (
            patch.object(monitor, 'datetime') as clock,
            patch.object(monitor, 'load_intraday_trend_baselines', return_value={}),
            patch.object(monitor, 'load_etf_20d_avg_amount_yi', return_value={}),
            patch.object(monitor, 'send_premarket', side_effect=[False, True]) as send,
            patch.object(monitor.time, 'sleep', side_effect=KeyboardInterrupt),
            patch('builtins.print'),
        ):
            clock.now.return_value = self.now.replace(minute=10)
            for expected in (False, True, True):
                with self.assertRaises(KeyboardInterrupt):
                    monitor.run_monitor_loop()
                saved = monitor.load_daily_state('2026-12-21')
                self.assertEqual(saved.get('premarket_sent', False), expected)
                self.assertFalse(saved['opening_sent'])
            self.assertEqual(send.call_count, 2)
            self.send.assert_not_called()

    def test_full_loop_lock_prevents_watchlist_and_positive_t(self):
        # 同一标的盘中曾下破，回升后分别满足观察池买点和普通正T，均应拦截。
        self.now = self.now.replace(minute=41)
        self.q.update(quote_time='094100', low=96, vwap_dev=0)
        self.base['allow_pos_t'] = True
        wl = ('2026-12-18', [{'tx_code': 'szTEST', 'name': '测试'}], {})
        ticks = [{'szTEST': self.q}, {'szTEST': self.q | dict(pct=-2, price=98, vwap_dev=-1.8)}]
        with (
            patch.object(monitor, 'datetime') as clock,
            patch.object(monitor, 'HOLDINGS', [self.h]), patch.object(monitor, 'SECTORS', []),
            patch.object(monitor, 'get_pos_weights', return_value={'szTEST': 10}),
            patch.object(monitor, 'load_intraday_trend_baselines', return_value={'szTEST': self.base}),
            patch.object(monitor, 'load_watchlist_payload', return_value=wl),
            patch.object(monitor, 'is_watchlist_fresh', return_value=(True, '测试')),
            patch.object(monitor, 'load_etf_20d_avg_amount_yi', return_value={}),
            patch.object(monitor, 'fetch_cls_keyword_news', return_value=(0, [])),
            patch.object(monitor, 'fetch_market_sentiment', return_value={}),
            patch.object(monitor, 'fetch_a_quotes', side_effect=ticks),
            patch.object(monitor.time, 'sleep', side_effect=[None, KeyboardInterrupt]),
            patch('builtins.print'), self.assertRaises(KeyboardInterrupt),
        ):
            clock.now.return_value = self.now
            monitor.run_monitor_loop()
        self.assertEqual(self.send.call_count, 2)
        self.assertIn('结构破位', self.send.call_args.args[0])

    def test_clock_skew_and_holiday_baseline_and_position_sizing(self):
        skewed_now = self.now.replace(second=0)
        q_ahead = self.q | {'quote_time': '093110'}
        self.assertIsNotNone(monitor.quote_tick(q_ahead, skewed_now))
        hol_base = self.base | {'trade_date': '2026-12-31'}
        self.assertFalse(current_baseline(hol_base, '2027-01-04'))
        self.assertTrue(current_baseline(hol_base, '2027-01-04', expected_prev_date='2026-12-31'))
        weak_base = dict(self.base, structure=dict(self.base['structure'], rebound=False, phase='反弹未确认或走弱'))
        self.assertEqual(live_event(weak_base, self.q, 1000, False)[0], '')
        q_deep = self.q | {'pct': -2.0, 'vwap_dev': -1.0, 'low': 97.5, 'price': 98.0}
        self.assertEqual(live_event(weak_base, q_deep, 1015, False)[0], 'DIP')
        monitor.check_structure(self.state, self.h, weak_base, q_deep, self.now.replace(hour=10, minute=15),
                                True, pos_pct=30.0, cash_pct=23.0)
        self.assertIn('仓位参考', self.send.call_args.args[1])
        self.assertIn('30%仓', self.send.call_args.args[1])
