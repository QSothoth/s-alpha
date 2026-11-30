"""Check the corrected model basis and enforce the selection-period boundary."""
from contextlib import nullcontext
import io
from pathlib import Path
import unittest
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.CP1.run import guard_dates
from studies.martin_luk.flow.rounds.PFH1.regression import MARTIN
from studies.martin_luk.flow.rounds.SL1.build import source
from studies.martin_luk.flow.rounds.SL1.replay import eligible_prior

from .fit import CORE, LIQUIDITY, STAGES, basis


class SL2Tests(unittest.TestCase):
    def test_liquidity_enters_monotonically_with_no_upper_eligibility_bound(self):
        self.assertEqual(CORE[-1], LIQUIDITY)
        self.assertEqual(len(CORE) + len(STAGES), 25)
        matrix = np.ones((25, 3))
        matrix[len(CORE) - 1] = (1., 2., 5.)
        refs = [np.array([1., 2., 3.])] * len(CORE)
        design, states = basis(matrix, refs, False)
        self.assertTrue(np.all(np.diff(design[:, len(CORE)]) > 0.))
        np.testing.assert_array_equal(design[:, 2 * len(CORE)], np.zeros(3))
        np.testing.assert_array_equal(states[0], (1, 5, 9))
        turnover = np.tile([50_000_000., 500_000_000., 49_000_000.], (21, 1))
        turnover[20, 2] = 100_000_000.
        np.testing.assert_array_equal(eligible_prior(turnover)[20], [True, True, False])

    def test_final_selection_row_is_the_final_byte_read(self):
        prefix = b'date,close,high,low\n2025-12-31,4,5,3\n'
        with io.BytesIO(prefix + b'2026-01-02,\xff,\xff,\xff\n') as stream:
            with patch.object(Path, 'open', return_value=nullcontext(stream)) as opened:
                bars = source.selection_bars(Path('synthetic.csv'), ['2025-12-31'])
                self.assertEqual(stream.tell(), len(prefix))
            opened.assert_called_once_with('rb', buffering=0)
        np.testing.assert_array_equal(bars['close'], [4.])
        with self.assertRaises(ValueError):
            guard_dates(['2026-01-02'])

    def test_suite_guard_blocks_mixed_real_ledger(self):
        with self.assertRaisesRegex(unittest.SkipTest, 'selection-only guard'):
            (MARTIN / 'notes/trades.csv').open('rb')
