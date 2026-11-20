"""Check winner eligibility, close chronology, and completed-week boundaries."""

from types import SimpleNamespace
import unittest

import numpy as np

from .trail import ARMS, Lines, Policy, previous_weeks, winner_manager


class WinnerTrailTest(unittest.TestCase):
    def test_short_week_and_year_boundary(self):
        days = ['2024-12-23', '2024-12-24', '2024-12-26', '2024-12-27',
                '2024-12-30', '2024-12-31', '2025-01-02', '2025-01-03', '2025-01-06']
        lows = np.array([[7, np.nan], [6, 0], [8, np.nan], [10, np.nan],
                         [3, 4], [2, 5], [1, 6], [.5, 7], [.1, .2]])
        slots, completed = previous_weeks(days, lows)
        np.testing.assert_equal(completed[slots], [[np.nan, np.nan]]*4 + [[6, np.nan]]*4 + [[.5, 4]])
        np.testing.assert_equal(previous_weeks(days[:7], lows[:7])[1][slots[:7]], completed[slots[:7]])

    def test_two_closes_count_from_proof_and_keep_td_priority(self):
        days = ['2024-01-02', '2024-01-03', '2024-01-04', '2024-01-05']
        prices = lambda values: np.array(values, dtype=float).reshape(-1, 1)
        panel = dict(close=prices([121, 122, 122, 119]), e9=prices([120, 120, 120, 120]),
                     e21=prices([125, 125, 125, 125]), low=prices([100]*4),
                     open=prices([120]*4), high=prices([128]*4))
        lines = Lines(days, panel)
        policy = object.__new__(Policy)
        policy.arm = 'T-D'
        policy.active = False
        manage = winner_manager(panel, None, None, policy, lines, 'X-2c')
        q = SimpleNamespace(j=0, fill=100., stop0=90., daily_exit_ema21=False, ema_stop_confirmed=False, d0=0)
        self.assertIsNone(manage(q, 1))
        self.assertEqual(manage(q, 2), (ARMS['X-2c'], 1.))
        panel['open'][1, 0] = np.nan
        self.assertIsNone(manage(q, 2))
        policy.active = True
        self.assertEqual(manage(q, 3), ('top_drawdown_ema9', 1.))
        policy.active = False
        q.daily_exit_ema21 = False
        q.ema_stop_confirmed = False
        self.assertEqual(manage(q, 3), ('ema9', 1.))

    def test_alternate_lines_can_trigger_on_either_side_of_ema21(self):
        days = ['2024-01-04', '2024-01-05', '2024-01-08', '2024-01-09']
        panel = {key: np.array(values, dtype=float).reshape(-1, 1) for key, values in {
            'close': [120, 124, 123, 119], 'open': [120]*4, 'high': [125]*4, 'low': [119, 121, 110, 108],
            'e9': [122]*4, 'e21': [121]*4, 'e50': [124]*4,
        }.items()}
        lines = Lines(days, panel)
        policy = object.__new__(Policy)
        policy.arm = 'T-D'
        policy.active = False

        def position(entry):
            return SimpleNamespace(j=0, fill=100., stop0=90., daily_exit_ema21=False,
                                   ema_stop_confirmed=False, d0=entry)

        # The cutoff values themselves can be either looser or tighter than EMA21.
        self.assertEqual(lines.threshold('X-50', 2, 0, False), 124.)
        self.assertEqual(lines.threshold('X-wk', 2, 0, False), 119.)
        self.assertEqual(lines.threshold('X-wk', 1, 0, False), 121.)
        self.assertEqual(winner_manager(panel, None, None, policy, lines, 'X-50')(position(0), 2),
                         (ARMS['X-50'], 1.))
        self.assertIsNone(winner_manager(panel, None, None, policy, lines, 'X-wk')(position(0), 2))
        for arm in ('X-50', 'X-wk'):
            manage = winner_manager(panel, None, None, policy, lines, arm)
            self.assertEqual(manage(position(2), 3), ('ema9', 1.))


if __name__ == '__main__':
    unittest.main()
