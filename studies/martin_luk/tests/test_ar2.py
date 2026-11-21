"""Exercise opt-in AR2 hooks on small daily-bar fixtures."""
from dataclasses import replace
from types import SimpleNamespace
import unittest

import numpy as np

from studies.martin_luk.flow.lab.ar2_hooks import BufferedManager, ObservedQueue, PullbackUniverse, pullback_21
from studies.martin_luk.flow.lab.replay import account_rules


class AR2HooksTest(unittest.TestCase):
    def test_pullback_needs_three_prior_bars_and_rising_lows(self):
        panel = {name: np.array(values, dtype=float).reshape(4, 1) for name, values in {
            'high': [13, 12, 11.5, 20], 'low': [8, 9, 10, 1], 'close': [11, 11, 10.5, 20],
            'e9': [11, 11, 11, 20], 'e21': [10, 10, 10, 1],
        }.items()}
        adr = np.full((4, 1), .12)
        self.assertTrue(pullback_21(panel, adr, np.array([9]), 2)[0])
        panel['low'][1, 0] = 10
        self.assertFalse(pullback_21(panel, adr, np.array([9]), 2)[0])

    def test_added_book_preserves_original_channel_and_uses_prior_close(self):
        panel = {name: np.tile(np.array(values, dtype=float).reshape(-1, 1), (1, 3))
                 for name, values in {
                     'high': [13, 12, 11.5, 12], 'low': [8, 9, 10, 10], 'close': [7, 8, 10.5, 11],
                     'e9': [9, 9, 11, 12], 'e21': [8, 8, 10, 11],
                 }.items()}
        features = SimpleNamespace(atr=np.ones((4, 3)), adr=np.full((4, 3), .12),
                                   cloc=np.full((4, 3), .8))

        def eligible(*_):
            return {key: np.array(mask, dtype=bool) for key, mask in {
                'watch': [1, 1, 0], 'near': [0, 1, 0], 'shape': [0, 1, 0],
                'valid': [1, 1, 1], 'a': [0, 1, 0], 'ep': [0, 0, 0],
            }.items()}

        features.eligible = eligible
        pending, completed, _ = PullbackUniverse().build(panel, features, None, [1]*4, range(3, 4), {})
        self.assertEqual(pending[3], {0: 'K-21', 1: 'A'})
        self.assertEqual(completed[3], pending[3])
        panel['high'][3] = 11.5
        still_pending, completed, _ = PullbackUniverse().build(panel, features, None, [1]*4, range(3, 4), {})
        self.assertEqual(still_pending, pending)
        self.assertNotIn(0, completed[3])

    def test_standby_tickets_share_prior_gross_and_open_fills_come_first(self):
        panel = {name: np.array(values, dtype=float) for name, values in {
            'high': [[10]*5, [10, 11, 10, 12, 12]],
            'low': [[9]*5, [9]*5],
            'open': [[9]*5, [9, 9, 9, 11, 11]],
            'close': [[9]*5, [9]*5],
        }.items()}
        book = {1: dict.fromkeys(range(5), 'A')}
        rank = lambda names, day, competing: list(names)
        rules = replace(account_rules('L1'), max_new_all=2)
        queue = ObservedQueue(widen=True)
        reserved = queue.reserve(1, panel, book, {}, rank, {}, 1., .94, rules, None)
        self.assertEqual(list(reserved), [0, 1, 2, 3])
        orders = queue.orders(1, panel, None, book, {}, rank, {}, rules, None, reserved)
        self.assertEqual([(o.j, o.phase) for o in orders], [(3, 'open'), (1, 'intraday')])
        self.assertEqual(queue.counts['q2x_triggers'], 1)

    def test_buffer_keeps_21ema_and_prior_structure_stops(self):
        panel = {k: np.array(v, dtype=float).reshape(2, 1) for k, v in {
            'low': [8, 8], 'close': [9, 9.5], 'e9': [10, 10], 'e21': [9.8, 9.8],
        }.items()}
        features = SimpleNamespace(cloc=np.array([[.3], [.5]]), atr=np.full((2, 1), 2.))
        q = SimpleNamespace(d0=0, j=0, fill=10., stop0=8., daily_exit_ema21=False,
                            ema_stop_confirmed=False)
        manager = BufferedManager(weak_close='C-uw')
        self.assertIsNone(manager.decision(q, 0, panel, features, False, True))
        self.assertIsNone(manager.decision(q, 1, panel, features, False, True))
        q.daily_exit_ema21 = True
        self.assertEqual(manager.decision(q, 1, panel, features, False, True), ('ema21', 1.))
        self.assertIsNone(manager.decision(q, 1, panel, features, True, True))
        panel['close'][1, 0] = 7.9
        self.assertEqual(manager.decision(q, 1, panel, features, True, True), ('signal_low', 1.))
        self.assertEqual(manager.counts['weak_close_buffered'], 1)
        self.assertEqual(manager.counts['ema9_buffered'], 2)
