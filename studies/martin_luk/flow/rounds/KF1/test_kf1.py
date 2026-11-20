from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import os
import unittest

import numpy as np

from .engine import entry, ep_terms, orders, replay_engine, vr
from .screen import qualify, weak_variant


class KF1Test(unittest.TestCase):
    def test_gap_limit_does_not_refill_the_night_queue(self):
        panel = {'codes': ['US.A', 'US.B', 'US.C'], 'high': np.array([[100.]*3, [120.]*3]),
                 'low': np.array([[90.]*3, [90.]*3]), 'open': np.array([[100.]*3, [106., 105., 94.]])}
        features = SimpleNamespace(adr=np.full((2, 3), .05))
        gate = SimpleNamespace(daily_limit=lambda _: 2)
        rules = SimpleNamespace(max_gross=1., buy_cost=.0005, sell_cost=.0005)
        ep = {1: {1: (100., 90.)}}
        supply = {}
        provider = orders(panel, features, {1: {0: 'A', 1: 'B', 2: 'A'}},
                          np.array([[0.]*3, [3., 2., 1.]]), 'E-a', False, None, supply, None,
                          gate=gate, ep=ep, cap=True)
        provider.reserve(1, {}, 1., 0., rules, .15)
        self.assertEqual(list(provider.reserved), [0, 1])
        self.assertEqual([row[1] for row in provider(1, None, {}, [])], [1])
        self.assertEqual(supply[1], {1: (0, 'B')})
        self.assertTrue(provider.at_open(1))
        panel['open'][1, 1] = 89.
        self.assertEqual(provider(1, None, {}, []), [])
        self.assertEqual(entry(panel, features, 1, 2, 'A', ep, True), (100., 90., False))

    def test_ep_nomination_uses_previous_bar_and_original_stop(self):
        seen = []
        features = SimpleNamespace(eligible=lambda panel, region, market, d, limits: (
            seen.append(d) or dict(ep=np.array([True, True]), watch=np.array([True, False]))))
        features.atr = np.array([[10., 10.], [20., 20.], [90., 90.]])
        panel = {'close': np.array([[100., 100.], [110., 110.], [900., 900.]]),
                 'low': np.array([[90., 90.], [100., 100.], [500., 500.]])}
        context, stages = dict(regime_cache=None), SimpleNamespace(market=None)
        self.assertEqual(dict(ep_terms(panel, features, context, stages, {}, [2])), {2: {0: (110., 95.)}})
        self.assertEqual(seen, [1])

    def test_gate_and_policies(self):
        self.assertEqual(qualify({'QO1': {1, 2}, 'F-a': {1, 2}, 'F-b': {1, 3}, 'F-c': {1}}), ['F-a', 'F-b'])
        self.assertEqual(weak_variant('F-a', 'L2.8'), 'C-uw')
        self.assertFalse(vr.e20.weak_exit('C-uw', .25, 101., 100.))
        self.assertTrue(vr.e20.weak_exit('C-uw', .25, 99., 100.))
        self.assertEqual(weak_variant('F-c', 'L2.8'), 'C-50')
        for arm in ('QO1', 'F-a', 'F-b', 'F-c'):
            for stress in (False, True):
                simulate, run, _ = replay_engine(arm, {}, stress)
                self.assertTrue(callable(simulate) and callable(run))

    def test_selection_guard_and_bounded_prefix(self):
        self.assertEqual(os.environ['RFLOW_SELECTION_ONLY'], '1')
        with self.assertRaisesRegex(unittest.SkipTest, 'selection-only guard'):
            (vr.kn4.ROOT.parents[2]/'notes/trades.csv').open()
        with TemporaryDirectory() as directory:
            path = Path(directory)/'index.csv'
            selection = b'time_key,close,high,low\n2025-12-31,10,11,9\n'
            path.write_bytes(selection + b'2026-01-02,\xff,\xff,\xff\n')
            _, rows, end = vr.index_prefix(path)
            self.assertEqual((rows, end), ({'2025-12-31': [10., 11., 9.]}, len(selection)))
