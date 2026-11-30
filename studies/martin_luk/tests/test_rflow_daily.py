import unittest
import gzip
from pathlib import Path
import tempfile
from unittest.mock import patch

import numpy as np

from studies.martin_luk import rflow_daily, stage_profile, wf05_engine
from studies.trader_replication import standard_indicators


class DailyInputsTests(unittest.TestCase):
    def test_market_state_matches_profile_and_uses_previous_close(self):
        n = 90
        close = np.linspace(150., 60., n)
        ohlcv = {'o': close, 'h': close*1.02, 'l': close*.98, 'c': close,
                 'v': np.ones(n), 't': np.ones(n)}
        indicators = standard_indicators.per_stock(ohlcv, close, names=('ext_ema21_adr', 'ext_ema50_adr'))
        state = rflow_daily.market_decline(ohlcv)
        for i in range(25, n):
            row = {key: values[i] for key, values in indicators.items()}
            self.assertEqual(state[i] == 1, stage_profile.classify(row) == '下跌')
        self.assertEqual(state[59], 1)
        A = {key: np.column_stack([close, close]) for key in ('open', 'close')}
        A.update(high=A['close']*1.02, low=A['close']*.98)
        book = [[] for _ in range(n)]
        book[60] = [((0,), 0, 1, 10., 9., 'long', None, None, None, .8),
                    ((1,), 1, -1, 10., 11., 'short')]
        blocked, _ = rflow_daily.entry_overlays(A, book, {'market_decline_risk': 0}, {'qqq_ohlcv': ohlcv})
        self.assertEqual([row[2] for row in blocked[60]], [-1])
        halved, _ = rflow_daily.entry_overlays(A, book, {'market_decline_risk': .5}, {'qqq_ohlcv': ohlcv})
        self.assertAlmostEqual(halved[60][0][9], .4)
        changed = {key: value.copy() for key, value in ohlcv.items()}
        for value in changed.values():
            value[60:] *= 2
        again, _ = rflow_daily.entry_overlays(A, book, {'market_decline_risk': .5}, {'qqq_ohlcv': changed})
        self.assertEqual(halved[60], again[60])

    def test_priority_reorders_only_when_a_limit_may_bind(self):
        days = np.array(['2024-01-02', '2024-01-03'])
        prices = np.full((2, 2), 100.)
        px = {'dates': days, 'codes': np.array(['A', 'B']),
              'open': prices, 'high': prices+1, 'low': prices-1, 'close': prices,
              'entry_rank': np.array([[2., .2], [2., .2]])}
        book = [[((0,), 0, 1, 100., 90., 'close'), ((1,), 1, 1, 100., 90., 'close')], []]
        base = dict(risk=.005, max_position=.5, max_gross=2.8, max_open=2,
                    trail='', trims=(), buy_cost=0., sell_cost=0., margin_rate=0.)
        def attempts(limit):
            track = {'entry_attempts': []}
            wf05_engine.simulate(px, {}, wf05_engine.Rules(**base, max_new_long=limit), book,
                                 days[0], days[-1], audit=True, track=track)
            return [(row['code'], row['reason']) for row in track['entry_attempts']]
        self.assertEqual(attempts(1), [('B', 'filled'), ('A', 'daily_long')])
        self.assertEqual(attempts(2), [('A', 'filled'), ('B', 'filled')])
        px['entry_rank'][:] = .5
        self.assertEqual(attempts(1), [('A', 'filled'), ('B', 'daily_long')])

    def test_g1_support_physically_excludes_later_daily_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root/'source/us'
            source.mkdir(parents=True)
            for name, header in (('bars_raw.csv.gz', 'code,date'), ('actions.csv.gz', 'code,ex_date')):
                with gzip.open(source/name, 'wt') as stream:
                    stream.write(header+'\nUS.A,2024-01-01\nUS.A,2025-01-01\n')
            rflow_daily.cut_support(root/'source', root/'cut', '2024-12-31')
            for path in (root/'cut/us').iterdir():
                with gzip.open(path, 'rt') as stream:
                    self.assertNotIn('2025-', stream.read())

    def test_turnover_substitution_uses_only_past_daily_values(self):
        panel = {'days': np.array([f'{i:03}' for i in range(30)]),
                 'codes': np.array(['US.A', 'US.B']),
                 'turnover': np.arange(60, dtype=float).reshape(30, 2)}
        original = rflow_daily.IE.SP.option_volume
        with rflow_daily.daily_inputs(panel, np.arange(30.)):
            values, _ = rflow_daily.IE.SP.option_volume(panel['codes'], panel['days'], 'frozen')
            self.assertAlmostEqual(values[21, 0], np.mean(panel['turnover'][2:22, 0]))
            prefix = values[:22].copy()
        self.assertIs(rflow_daily.IE.SP.option_volume, original)
        panel['turnover'][22:] *= 100
        with rflow_daily.daily_inputs(panel, np.arange(30.)):
            values, _ = rflow_daily.IE.SP.option_volume(panel['codes'], panel['days'], 'frozen')
            np.testing.assert_allclose(values[:22], prefix, equal_nan=True)

    def test_extension_filter_uses_previous_close_and_cutoff(self):
        n = 80
        close = np.linspace(10, 25, n)[:, None]
        A = {'close': close, 'open': close*.995, 'high': close*1.02, 'low': close*.98}
        book = [[] for _ in range(n)]
        book[60] = [(('a',), 0, 1, 10., 9., 'entry'), (('b',), 0, -1, 10., 11., 'short')]
        _, trace = rflow_daily.filter_extension(A, book, 100)
        data = {'o': A['open'][:, 0], 'h': A['high'][:, 0], 'l': A['low'][:, 0],
                'c': close[:, 0], 'v': np.zeros(n), 't': np.zeros(n)}
        expected = standard_indicators.per_stock(data, np.ones(n), names=('ext_ema21_adr',))['ext_ema21_adr'][59]
        self.assertAlmostEqual(trace[60, 0], expected, places=6)
        preserved, details = rflow_daily.entry_overlays(A, book, {'entry_priority': 'ema21_adr'}, {})
        self.assertEqual(preserved, book)
        self.assertAlmostEqual(details['entry-extension'][60, 0], expected)
        chosen, _ = rflow_daily.filter_extension(A, book, expected-.01)
        self.assertEqual(len(chosen[60]), 1)
        self.assertEqual(chosen[60][0][2], -1)
        shorter = {key: value[:61] for key, value in A.items()}
        _, short_trace = rflow_daily.filter_extension(shorter, book[:61], 100)
        np.testing.assert_allclose(short_trace, trace[:61], equal_nan=True)
        altered = {key: value.copy() for key, value in A.items()}
        for value in altered.values():
            value[60:] *= 2
        _, changed_trace = rflow_daily.filter_extension(altered, book, 100)
        self.assertEqual(changed_trace[60, 0], trace[60, 0])

    def test_selection_rebuild_passes_daily_turnover_to_frozen_selector(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            days = [f'{i:03}' for i in range(25)]
            for name in ('days', 'codes', 'open', 'high', 'low', 'close', 'volume', 'turnover', 'raw_close'):
                value = days if name == 'days' else ['US.A'] if name == 'codes' else np.arange(25.)[:, None]+1
                np.save(folder/(name+'.npy'), np.asarray(value))
            snapshot = {'panel': str(folder), 'calendar': days, 'qqq': [100.]*25,
                        'daily_support': str(folder/'daily'), 'selection_profile': {'first_signal': '000'}}
            def selector(panel, dataset, mode, profile):
                turnover, _ = rflow_daily.IE.SP.option_volume(panel['codes'], panel['days'], mode)
                self.assertAlmostEqual(turnover[21, 0], np.mean(np.arange(3., 23.)))
                return {'row_t': np.array([21]), 'night_indices': [21], 'kept': [np.array([0])],
                        'picks': {days[21]: ['US.A']}}
            with patch.object(rflow_daily.IE, 'selection', side_effect=selector):
                result = rflow_daily.selection(snapshot)
            self.assertEqual(result['picks']['21'], ['US.A'])
            self.assertEqual(result['counts'][21], 1)
            self.assertEqual(result['upstream_order']['21'], ['US.A'])


if __name__ == '__main__':
    unittest.main()

class ProofSignalTimingTest(unittest.TestCase):
    def test_signals_use_only_through_today(self):
        from studies.martin_luk.rflow_evaluator import proof_signal
        close = np.arange(1., 26.)[:, None]
        data = {'close': close, 'high': close + .5, 'e9': close - .1}
        a, b = (proof_signal(data, name) for name in ('proof_a', 'proof_b'))
        self.assertFalse(a[0, 0])
        self.assertTrue(a[1:, 0].all())
        self.assertFalse(b[:19, 0].any())
        self.assertTrue(b[19:, 0].all())
        for end in (20, 23):
            truncated = {key: value[:end] for key, value in data.items()}
            for name, full in (('proof_a', a), ('proof_b', b)):
                np.testing.assert_array_equal(proof_signal(truncated, name), full[:end])
        data['close'][19, 0] = data['close'][18, 0]
        self.assertFalse(proof_signal(data, 'proof_b')[19, 0])
