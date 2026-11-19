"""Small checks for the new admission rules and their time cutoffs."""
import unittest

import numpy as np

from .pool import center_cap, completed_week_location, sector_mask, strength_rank, week_ends


class PoolTest(unittest.TestCase):
    def test_day_slice_keeps_ties_and_uses_prior_prices(self):
        prices = np.full((128, 4), 10.)
        prices[126] = [11., 11., 20., np.nan]
        prices[127] = [50., 1., 1., 1.]
        np.testing.assert_equal(strength_rank(prices, 126), [2/3, 2/3, 1., np.nan])

    def test_cap_prefers_center_and_breaks_ties_by_code(self):
        watch = np.array([True, True, True, True, False])
        points = np.array([[7.], [3.], [9.], [np.nan], [5.]])
        limits = np.array([[0.], [2.], [5.], [8.], [10.]])
        codes = np.array(['US.B', 'US.A', 'US.C', 'US.D', 'US.E'])
        np.testing.assert_equal(center_cap(watch, points, codes, limits, 1),
                                [False, True, False, False, False])

    def test_week_position_uses_the_last_completed_week(self):
        days = ['2024-01-05', '2024-01-12', '2024-01-19', '2024-01-26', '2024-02-02', '2024-02-09']
        close = np.array([[2.], [3.], [4.], [5.], [6.], [7.]])
        high = close + 1
        low = close - 1
        levels = completed_week_location(close, high, low, week_ends(days))
        self.assertTrue(np.isnan(levels[3, 0]))
        self.assertEqual(levels[4, 0], .8)
        high[4] = 1000.
        revised = completed_week_location(close, high, low, week_ends(days))
        self.assertEqual(revised[4, 0], levels[4, 0])

    def test_sector_gate_requires_bullish_matched_etf_at_cutoff(self):
        daily = np.tile([.01, -.01, .02], 21)
        benchmark = 100*np.exp(np.cumsum(daily))
        close = np.column_stack([benchmark, 10_000/benchmark, benchmark])
        selected = np.array([True, True, False])
        phase = np.zeros((1, len(benchmark)))
        phase[0, 60] = 2
        np.testing.assert_equal(sector_mask(selected, close, benchmark[:, None], phase, 60),
                                [True, False, False])
        np.testing.assert_equal(sector_mask(selected, close, benchmark[:, None], phase, 61),
                                [False, False, False])


if __name__ == '__main__':
    unittest.main()
