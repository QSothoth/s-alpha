import unittest
import gzip
from pathlib import Path
import tempfile
from unittest.mock import patch

import numpy as np

from studies.martin_luk import rflow_daily
from studies.trader_replication import standard_indicators


class DailyInputsTests(unittest.TestCase):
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
