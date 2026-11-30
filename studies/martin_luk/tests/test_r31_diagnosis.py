"""Entry cohorts, missing observations and previous-close diagnostic peers."""
import unittest
import numpy as np
from studies.martin_luk.flow import r031_diagnose as R


class DiagnosticTests(unittest.TestCase):
    def test_groups_cover_longs_without_calling_small_wins_losses(self):
        legs = [dict(code='US.A', first=10, peak=20)]
        trade = dict(code='US.A', r=-1.)
        self.assertEqual(R.cohort(trade, legs, 10), 'a')
        self.assertEqual(R.cohort(trade, legs, 20), 'a')
        self.assertEqual(R.cohort(trade, legs, 21), 'c')
        self.assertEqual(R.cohort(dict(trade, r=0), legs, 21), 'd')
        self.assertEqual(R.cohort(dict(trade, r=4.999), legs, 21), 'd')
        self.assertEqual(R.cohort(dict(trade, r=5), legs, 21), 'b')

    def test_missing_values_never_become_upper_tail_observations(self):
        model = R.L.curve(np.arange(100.), np.arange(80., 100.), 10)
        stats = R.curve_summary([0., 99., np.nan], model)
        self.assertEqual(stats['n'], 2)
        self.assertEqual(sum(stats['counts']), 2)
        self.assertEqual(stats['counts'][0], 1)
        self.assertEqual(stats['counts'][-1], 1)
        self.assertAlmostEqual(stats['mean_log_likelihood'],
                               np.log([model['ratio'][0], model['ratio'][-1]]).mean())

    def test_same_day_and_future_prices_cannot_change_previous_close_peers(self):
        # Synthetic inputs are used only here, never in research output.
        returns = .01 * np.sin(np.arange(90) / 3)
        close = np.cumprod(1 + np.column_stack((returns, returns * 2, -returns)), axis=0)
        before, usable, _ = R.peer_groups(close, np.arange(3), 70, [0])
        np.testing.assert_array_equal(before[0], [1])
        self.assertIn(0, usable)
        close[71:] = 1e9
        after, _, _ = R.peer_groups(close, np.arange(3), 70, [0])
        np.testing.assert_array_equal(after[0], before[0])


if __name__ == '__main__':
    unittest.main()
