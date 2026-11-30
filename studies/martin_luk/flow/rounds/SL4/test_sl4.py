"""Exercise the shared-cache selection boundary without market data."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from . import cache


class SelectionTests(unittest.TestCase):
    def test_cache_rejects_late_index_before_opening_arrays(self):
        with TemporaryDirectory() as staging:
            folder = Path(staging)
            cache.write_json(folder / 'index.json',
                             dict(days=[cache.WARMUP, '2026-01-02'], codes=[],
                                  warmup_from=cache.WARMUP))
            with (patch.object(cache.np, 'load', side_effect=AssertionError('array opened')),
                  self.assertRaisesRegex(AssertionError, 'calendar extends beyond selection period')):
                cache.describe(folder)

    def test_cache_rejects_late_manifest_before_opening_index(self):
        with TemporaryDirectory() as staging:
            folder = Path(staging)
            cache.write_json(folder / 'MANIFEST.json', dict(max_date='2026-01-02'))
            with (patch.object(cache, 'describe', side_effect=AssertionError('index opened')),
                  self.assertRaisesRegex(AssertionError, 'manifest extends beyond selection period')):
                cache.validate(folder)


class ModelTests(unittest.TestCase):
    def test_recipes_restore_every_momentum_column_and_only_drop_two(self):
        from . import fit

        self.assertEqual(fit.TECHNICAL[fit.MB], fit.TECHNICAL[fit.MC])
        self.assertEqual(set(fit.TECHNICAL[fit.MB]) - set(fit.TECHNICAL[fit.SB]), set(fit.MOMENTUM))
        self.assertEqual(set(fit.TECHNICAL[fit.MC]) - set(fit.TECHNICAL[fit.MC2]), {'adr20_pct', 'nr7'})
        for model, width in zip(fit.CANDIDATES, (37, 37, 35), strict=True):
            technical = fit.TECHNICAL[model]
            self.assertEqual(len(set(technical)) + len(fit.STAGES), width)
            self.assertEqual(technical[-1], fit.LIQUIDITY)
            self.assertTrue(set(technical) <= set(cache.COLS))

    def test_expanded_basis_keeps_liquidity_monotonic(self):
        from . import fit

        np = fit.np
        for model in fit.CANDIDATES:
            n = len(fit.TECHNICAL[model])
            values = np.ones((n + len(fit.STAGES), 3))
            values[n - 1] = (1., 2., 5.)
            refs = [np.array([1., 2., 3.])] * n
            design, states = fit.basis(values, refs, False)
            self.assertTrue(np.all(np.diff(design[:, n]) > 0))
            np.testing.assert_array_equal(design[:, 2 * n], (0., 0., 0.))
            np.testing.assert_array_equal(states[0], (1, 5, 9))
            self.assertEqual(design.shape, (3, 1 + 3 * n + 4 * len(fit.STAGES)))

    def test_floor_uses_twenty_complete_prior_sessions_with_no_upper_bound(self):
        from . import replay

        np = replay.np
        turnover = np.tile([50e6, 500e6, 49e6, 60e6], (21, 1))
        turnover[20, 2] = 100e6
        turnover[5, 3] = np.nan
        np.testing.assert_array_equal(replay.sl2.sl1.eligible_prior(turnover)[20],
                                      (True, True, False, False))

    def test_guard_rejects_mixed_ledger_open_in_repo_suite(self):
        from studies.martin_luk.flow.rounds.PFH1 import regression

        with self.assertRaisesRegex(unittest.SkipTest, 'selection-only guard'):
            # Exercise the hook before attempting any filesystem I/O.
            regression.guard('open', (str(regression.MARTIN / 'notes/trades.csv'), 'r', 0))
