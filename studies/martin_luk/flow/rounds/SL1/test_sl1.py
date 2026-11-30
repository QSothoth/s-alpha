import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.PFH1.regression import MARTIN, guard

from .build import check_panel, source
from .fit import CORE, LEVELS, TECHNICAL, basis
from .replay import eligible_prior, quick_pass
from .screen import top_four


class SelectionBoundaryTests(unittest.TestCase):
    def test_last_selection_close_is_the_last_byte_read(self):
        selection = b'date,close,high,low\n2025-12-31,4,5,3\n'
        data = io.BytesIO(selection + b'2026-01-02,\xff,\xff,\xff\n')

        class Unbuffered:
            def __enter__(self):
                return data

            def __exit__(self, *args):
                return False

        with patch.object(Path, 'open', return_value=Unbuffered()) as open_file:
            bars = source.selection_bars(Path('synthetic.csv'), ['2025-12-31'])
        open_file.assert_called_once_with('rb', buffering=0)
        self.assertEqual(data.tell(), len(selection))
        np.testing.assert_array_equal(bars['close'], [4.])

    def test_guard_rejects_mixed_ledger_before_open(self):
        with self.assertRaisesRegex(unittest.SkipTest, 'selection-only guard'):
            guard('open', (str(MARTIN / 'notes/trades.csv'), 'r', 0))

    def test_guard_rejects_panel_with_extra_session_before_hashing(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            np.save(folder/'days.npy', ['2025-12-31', '2026-01-02'])
            with self.assertRaises(AssertionError):
                check_panel(folder, {'panel': name, 'calendar': ['2025-12-31']})


class SelectionTests(unittest.TestCase):
    def test_full_prior_window_at_floor_has_no_upper_bound_and_excludes_today(self):
        turnover = np.full((22, 4), 50_000_000.)
        turnover[:, 1] *= 10
        turnover[0, 2] = np.nan
        turnover[:, 3] = 49_000_000
        turnover[20, 3] = 100_000_000
        eligible = eligible_prior(turnover)
        np.testing.assert_array_equal(eligible[20], [True, True, False, False])
        np.testing.assert_array_equal(eligible[21], [True, True, True, True])

    def test_core_model_has_additive_stage_intercepts_and_no_liquidity_rank(self):
        self.assertEqual(len(TECHNICAL['PF1']) - len(TECHNICAL['S-a']), 14)
        self.assertEqual(len(CORE), 21)
        self.assertNotIn('dollar_vol20_M', CORE)
        raw, states = basis(np.array([[3.], [0.], [1.], [np.nan]]),
                            [np.array([3.])], with_interactions=False)
        self.assertEqual(raw.shape, (1, 1 + 3 + 12))
        np.testing.assert_array_equal(states, [[0, 5, 11]])
        np.testing.assert_array_equal(np.flatnonzero(raw[0, 4:]), [0, 5, 11])

    def test_queue_finite_scores_first_with_fixed_code_ties(self):
        scores = np.array([1., 1., np.nan, 0., 2., 0.])
        self.assertEqual(top_four(scores, range(6), ['Z', 'A', 'Q', 'M', 'H', 'N']), (4, 1, 0, 3))

    def test_fast_gate_requires_score_parity_and_strictly_better_outside(self):
        def account(v4, outside):
            return [dict(summary={'v4': v4}, attribution={'outside': outside})]

        ref = account(50., -1.)
        self.assertEqual(LEVELS, ('L2.8', 'L1'))
        self.assertTrue(quick_pass(account(50., -.9), ref)['pass_'])
        self.assertFalse(quick_pass(account(49., -.9), ref)['pass_'])
        self.assertFalse(quick_pass(account(51., -1.), ref)['pass_'])
