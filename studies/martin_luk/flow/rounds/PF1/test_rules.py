from types import SimpleNamespace
import unittest

import numpy as np

from .build import own_rank
from .fit import capacity_cut
from .measure import PreferenceOrders, supply


class WatchlistTest(unittest.TestCase):
    def test_own_rank_uses_each_stocks_finite_history(self):
        current = np.array([10., 10., 10.])
        history = np.column_stack((np.r_[np.full(10, 5.), np.full(10, 10.), -np.inf],
                                   np.r_[np.full(20, 20.), np.nan], np.r_[np.ones(19), np.nan, np.nan]))
        np.testing.assert_array_equal(own_rank(current, history), [75., 0., np.nan])

    def test_capacity_cut_keeps_equal_scores_together(self):
        scores = np.array([0., 3., 1., 3., 0.])
        for wanted, count in ((0, 0), (1, 0), (2, 2), (3, 3), (4, 3), (5, 5)):
            cut, size = capacity_cut(scores, wanted)
            self.assertEqual(size, count)
            self.assertEqual(int((scores > cut).sum()), count)

    def test_overflow_ranks_fillable_names_across_batches_and_breaks_ties(self):
        orders = PreferenceOrders.__new__(PreferenceOrders)
        orders.preference = np.array([1., 3., 1., 5., 9., 12.])
        orders.ties = np.array([3, 2, 1, 4, 5, 6], dtype=np.uint64)
        orders.gate = SimpleNamespace(resolved={0: []})
        orders.morning = lambda *args: []
        orders.close = lambda *args: [((0, (0, 0)), 0), ((0, (0, 1)), 1), ((0, (0, 2)), 2),
                                       ((0, (1, 0)), 3), ((0, (1, 1)), 4), ((0, (1, 2)), 1)]
        self.assertEqual(list(supply(orders, 0, pref=True)), [4, 3, 1, 2, 0])
        self.assertNotIn(0, orders.gate.resolved)
