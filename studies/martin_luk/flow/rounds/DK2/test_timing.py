from datetime import date, timedelta
from types import SimpleNamespace
import unittest

import numpy as np

from studies.martin_luk.flow import js1_system
from studies.martin_luk.flow.rounds.DK1.structure import FACTORS, features
from studies.trader_screens.screens import ema

from .orders import Orders, ranked
from .upstream import hit_flags


class TimingTest(unittest.TestCase):
    def feature_panel(self, n, shock=None, reclaim=None):
        start = date(2024, 1, 1)
        days = [(start+timedelta(days=i)).isoformat() for i in range(150)
                if (start+timedelta(days=i)).weekday() < 5][:n]
        c = (20 + np.arange(n)*.1)[:, None]
        v = np.full_like(c, 1e6)
        qqq = 100 + np.arange(n)*.1
        o, h, low = c*.997, c*1.006, c*.993
        if shock is not None:
            o[shock] *= 1.08
            c[shock] *= 1.1
            h[shock] = c[shock]*1.005
            low[shock] = o[shock]*.997
            v[shock] *= 5
            qqq[shock:] *= 3
        if reclaim is not None:
            low[reclaim] = c[reclaim]*.975
        A = dict(close=c, open=o, high=h, low=low, adr=np.full_like(c, 6.))
        A.update({f'e{span}': ema(c, span) for span in (9, 21, 50)})
        A['_stage_panel'] = dict(volume=v, turnover=c*v)
        return features(A, c, qqq, days, union=True)

    def test_cutoff_and_same_day_shock(self):
        bands = dict(zip(FACTORS, [(0, 1), (.8, 1.2), (0, 3), (0, 2)], strict=True))
        full = self.feature_panel(100)
        for d in (80, 84):
            prefix = self.feature_panel(d+1)
            shock = self.feature_panel(100, shock=d)
            for key in ('ep', 'pullback', 'atr'):
                np.testing.assert_array_equal(prefix[key], full[key][:d+1])
            np.testing.assert_array_equal(prefix['factors'], full['factors'][:, :d+1])
            np.testing.assert_array_equal(shock['factors'][:, d], full['factors'][:, d])
            np.testing.assert_array_equal(shock['atr'][d], full['atr'][d])
            np.testing.assert_array_equal(hit_flags(shock['factors'], bands)[d],
                                          hit_flags(full['factors'], bands)[d])
            self.assertFalse(full['ep'][d, 0])
            self.assertTrue(shock['ep'][d, 0])

    def test_reclaim_is_an_independent_close_signal(self):
        full = self.feature_panel(100)
        reclaim = self.feature_panel(100, reclaim=80)
        self.assertFalse(full['pullback'][80, 0])
        self.assertTrue(reclaim['pullback'][80, 0])
        self.assertFalse(reclaim['ep'][80, 0])

    def test_score_and_exact_ties_override_column_order(self):
        scores = np.array([4., 4., 9., np.nan])
        ties = np.array([31, 12, 90, 1])
        self.assertEqual(ranked(scores, ties, {3, 0, 2, 1}, None), [2, 1, 0, 3])
        self.assertEqual(ranked(scores, ties, [0, 1, 2], 2), [2, 1])
        self.assertEqual(ranked(scores, ties, [2, 1, 0], 2), [2, 1])

    def test_pending_retries_share_the_prior_score_order(self):
        orders = Orders.__new__(Orders)
        orders.gate = SimpleNamespace(scores=np.array([[3., 7., 100.], [12., 1., 100.]]))
        orders.ties = np.array([2, 3, 1])
        orders.diagnostic = False
        old = (((0, (2, 1, 'US.A')), 0, 1, 10., 9., 'js1_pending'),
               ((0, (13, 1, 'US.B')), 1, 1, 10., 9., 'js1_pending_retry'),
               ((1, 0), 2, -1, 10., 11., 's_js1'))
        orders.gate_morning = lambda *args: old
        outcome = orders.rank_pending(1, [], {}, [])
        self.assertEqual([e[1] for e in sorted(outcome)], [1, 0, 2])
        self.assertEqual([e[1:] for e in outcome], [e[1:] for e in old])
        self.assertEqual(outcome[-1], old[-1])

    def test_live_close_lane_merges_before_cutoff_and_shares_dnb_protection(self):
        days = ['2023-12-29', '2024-01-02', '2024-01-03']
        codes = ['US.A', 'US.B', 'US.C', 'US.D', 'US.E']
        scores = np.array([[5., 8., 4., 10., 50.], [50., 9., 4., 70., 1.], [0.]*5])
        config = {**js1_system.DEFAULT, 'pending': False, 'breadth': 3, 'H': False,
                  'V': False, 'E': False, 'I': False, 'EP': False, 'N': False}
        c = np.array([[100.]*5, [104., 101., 103., 101., 104.], [100.]*5])
        A = dict(codes=codes, close=c, high=np.array([[102.]*5, [105.]*5, [102.]*5]),
                 low=np.array([[99.]*5, [99., 99., 99., 79., 99.], [99.]*5]),
                 open=c.copy(), adr=np.full_like(c, 10.))
        x = dict(days=days, shorts={0: [[], [], []]}, native=[{}, {}, {}],
                 recognition={'2024': dict(basic=np.ones_like(c, dtype=bool),
                                            scores={'likelihood': scores},
                                            ranks={'likelihood': np.argsort(np.argsort(-scores), axis=1)})})
        f = dict(ep=np.array([[False]*5, [True, True, False, True, True], [False]*5]),
                 pullback=np.array([[False]*5, [False, True, False, False, False], [False]*5]),
                 atr=np.array([[10.]*5, [1., 5., 10., 1., 10.], [10.]*5]))
        flags = np.full(c.shape, 15)
        flags[1, 4] = 7
        for union, breadth, expected in ((False, 3, [0, 2]), (True, 3, [1, 0]), (True, 4, [1, 0, 2])):
            gate = js1_system.Orders(x, A, SimpleNamespace(), {**config, 'breadth': breadth}, '2024', 2, None)
            orders = Orders(gate, f, flags, True, union, diagnostic=True)
            orders.morning(1, [], {}, [])
            entries = orders.close(1, [], {}, [])
            self.assertEqual([e[1] for e in entries], expected)
            self.assertEqual([(e[3], e[4]) for e in entries], [(c[1, j], 99.) for j in expected])
            self.assertEqual(3 in orders.raw, union)
            self.assertNotIn(4, orders.raw)
            if union:
                self.assertEqual(orders.setup(1, entries[0]), ('EP', 'added', ('EP', 'pullback')))
                self.assertEqual(orders.setup(1, entries[1]), ('EP', 'overlap', ('EP',)))
                self.assertEqual(orders.rejected['stop_rejected'], 1)


if __name__ == '__main__':
    unittest.main()
