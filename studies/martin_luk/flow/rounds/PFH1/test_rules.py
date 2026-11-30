from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from .build import selection_bars
from .families import FAMILIES, columns
from . import fit
from .fit import design_columns
from .regression import MARTIN, excluded, guard
from .replay import scope, year_rosters
from .screen import passes


class SelectionTests(unittest.TestCase):
    def test_benchmark_reader_stops_at_last_selection_row(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'index.csv'
            path.write_bytes(b'date,close,high,low\n2024-01-02,2,3,1\n2025-12-31,4,5,3\n'
                             b'2026-01-02,\xff,\xff,\xff\n')
            result = selection_bars(path, ['2024-01-02', '2025-12-31'])
            np.testing.assert_array_equal(result['close'], [2., 4.])
            with self.assertRaisesRegex(ValueError, 'Selection prefix'):
                path.write_bytes(b'date,close,high,low\n2024-01-02,2,3,1\n2026-01-02,4,5,3\n')
                selection_bars(path, ['2024-01-02', '2025-12-31'])

    def test_real_mixed_ledger_is_locked_for_tests(self):
        path = MARTIN / 'notes/trades.csv'
        self.assertTrue(excluded(path))
        with self.assertRaisesRegex(unittest.SkipTest, 'selection-only guard'):
            guard('open', (str(path), 'r', 0))

    def test_stage_only_keeps_intercepts_and_no_technical_columns(self):
        self.assertEqual(columns('only', FAMILIES['regime']), ((), True))
        self.assertEqual(columns('omit', FAMILIES['regime']), (tuple(range(105)), False))
        self.assertEqual(design_columns((0, 2), 3), [0, 1, 3, 4, 6, 7, 9])

    def test_only_own_appearances_make_a_code_repeated(self):
        legs = [{'code': 'US.A', 'first_date': '2024-11-20', 'peak_date': '2025-01-15'}]
        rows = [dict(ticker='B', entry_date='', window_lo='2024-12-10', window_hi='2025-01-03'),
                dict(ticker='C', entry_date='2025-01-02', window_lo='', window_hi='')]
        self.assertEqual(year_rosters(legs, rows, ['US.A', 'US.B', 'US.C', 'US.D']), {
            '2024': {'US.A', 'US.B'}, '2025': {'US.A', 'US.B', 'US.C'}})

    def test_segment_weight_days_use_one_common_denominator(self):
        day = '2024-01-02'
        legs = [dict(key='a', code='US.A', first=0, peak=0),
                dict(key='b', code='US.B', first=0, peak=0)]
        trades = [dict(code=code, side=1, entry=day,
                       executions=[dict(action='entry', time=day, shares=shares)])
                  for code, shares in (('US.A', 1.), ('US.B', 3.), ('US.C', 4.))]
        tape = dict(trades=trades, curve=dict(days=[day], equity=[100.]))
        result = scope(tape, {'close': np.array([[10., 10., 10.]])},
                       dict(di={day: 0}, days=[day], ci={'US.A': 0, 'US.B': 1, 'US.C': 2}),
                       legs, {'US.A'})
        self.assertEqual(set(result['novel']['cases']), {'b'})
        self.assertAlmostEqual(result['all']['share'], .5)
        self.assertAlmostEqual(result['novel']['share'], .375)

    def test_forward_fold_scores_test_days_on_a_shared_feature_matrix(self):
        data = SimpleNamespace(
            dates=['2024-01-02', '2025-01-02'],
            sessions={0: slice(0, 2), 1: slice(2, 4)},
            rows=lambda _: (np.array([0, 1]), np.array([True, False]), [0]),
            meta={'warmup_from': '2023-01-03'},
        )
        dates_read = []

        def score(matrix, sessions, refs, fitted, folder):
            self.assertIs(matrix, data)
            dates_read.append(tuple(sessions))
            return {'full': [np.array([0., 1.])]}

        with TemporaryDirectory() as temp, patch.multiple(
                fit, WORK=Path(temp), score=score,
                reference=lambda *_: ([], 'reference'),
                fit_models=lambda *_: [('full', ((), True, np.zeros(1), {}))]):
            info = fit.run_fit('forward', data, data, {0: {'US.A'}}, ('2024',), {})
        self.assertEqual(dates_read, [(0,), (1,)])
        self.assertEqual(info['cutoff_sessions'], ['2024-01-02'])

    def test_bands_are_closed_and_missing_values_do_not_exclude(self):
        bounds = [(1., 4.), (2., 3.)]
        self.assertTrue(passes([1., np.nan], bounds))
        self.assertFalse(passes([np.nan, 3.1], bounds))


if __name__ == '__main__':
    unittest.main()
