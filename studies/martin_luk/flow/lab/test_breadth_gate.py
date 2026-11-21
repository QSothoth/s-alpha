"""Check list counting, cutoff dates and how the cold-market budgets stack."""
import unittest

import numpy as np

from .breadth_gate import list_counts, retreat_flags
from .engine import GateHook, GateSession
from .replay import account_rules


class BreadthGateTests(unittest.TestCase):
    def test_only_eligible_strict_extrema_count_at_the_close(self):
        high, low = np.full((22, 5), 10.), np.full((22, 5), 5.)
        turnover = np.full_like(high, 65_000_000.)
        high[19, :4] = 11.
        low[19, 0] = 4.
        low[19, 4] = 4.
        turnover[19, 1] -= 1.
        low[18, 2] = np.nan
        high[20, 0] = 11.
        counts = list_counts(dict(high=high, low=low, turnover=turnover))
        self.assertEqual(counts[18].tolist(), [0, 0, 0])
        self.assertEqual(counts[19].tolist(), [2, 2, 3])
        self.assertEqual(counts[20].tolist(), [0, 0, 3])

    def test_retreat_compares_both_rolling_windows_and_ignores_future(self):
        counts = np.full((80, 3), [20, 10, 50])
        counts[39:49, :2] = [19, 11]
        self.assertFalse(retreat_flags(counts)[47])
        self.assertTrue(retreat_flags(counts)[48])
        counts[39:49, 1] = 10
        counts[49:, :2] = [0, 50]
        self.assertFalse(retreat_flags(counts)[48])
        self.assertTrue(retreat_flags(counts)[49])

    def test_prior_close_and_index_stacking_on_both_leverages(self):
        days = ['2025-01-02', '2025-01-03', '2025-01-06', '2025-01-07']
        below = {'QQQ': [1, 0, 1, 0], 'IWM': [1, 0, 1, 0]}
        retreat = [True, True, False, True]
        for mode, level, expected in (
                ('BR-a', 'L2.8', [(1, 1., .005), (2, 1.8, .005), (2, 1., .005)]),
                ('BR-b', 'L2.8', [(2, 1., .005), (2, 1.8, .005), (2, 1., .005)]),
                ('BR-a', 'L1', [(1, 1., .0035), (2, 1., .0035), (2, 1., .005)]),
                ('BR-c', 'L2.8', [(1, 1., .005), (2, 1., .0025), (2, 1., .0025)])):
            hook = GateHook(breadth_mode=mode, feedback_mode='FB-DD' if mode == 'BR-c' else None)
            gate = GateSession(hook, days, below, None, retreat)
            rules = account_rules(level)
            for d, equity in enumerate([1., .74, .75], start=1):
                live = gate.start(d, [], rules, equity)
                self.assertEqual((live.max_new_all, live.max_gross, live.risk), expected[d-1])
                self.assertEqual(gate.trace[d]['cutoff'], days[d-1])
