"""Check that only the first profitable close can put a trial on P2."""
from unittest import TestCase

import numpy as np

from studies.trader_replication import system
from studies.trader_replication.tests.test_system import one, px

from .run import cy1, ex1, gated_engine, kn2


class PreferenceTiming(TestCase):
    @classmethod
    def setUpClass(cls):
        pinned = ex1.read(cy1.OUT / 'manifest-2025.json')['seal']['pinned_engine']
        cls.candidate = staticmethod(gated_engine(pinned))
        cls.base = staticmethod(kn2.engines(pinned)['T15n'])

    def replay(self, gate=None, opening=11.3):
        bars = [(10., 10.4, 9.6, 10.)] * 15 + [
            (10.2, 10.5, 9.8, 10.),
            (10.2, 10.8, 9.9, 10.4),
            (opening, 12.0, min(opening, 10.4), 11.8),
            (12.4, 12.9, 12.1, 12.7),
        ]
        panel = px(bars)
        n = len(bars)
        ema = {'e9': np.array([10.] * 16 + [10.6, 10.7, 11.2])[:, None]}
        rules = system.Rules(trims=(), buy_cost=.001, sell_cost=.001, max_gross=2.8)
        proof = system.DailyProof(freeze_stop=True)
        track = {'capital_trace': []}
        execute = self.base
        if gate is not None:
            execute = self.candidate
            panel['ad1_gate'] = gate
        _, _, trades = execute(panel, ema, rules, one(n, 14, 1, 10., 9.),
                               panel['dates'][14], panel['dates'][-1], audit=True,
                               track=track, trial_weight=.015, daily_long='ema', daily_proof=proof)
        return trades, track

    def test_preference_is_checked_once_and_rejection_retains_a1(self):
        calls = []

        def gate(day, code):
            calls.append(day)
            return {'allowed': len(calls) > 1}

        trades, track = self.replay(gate)
        baseline, old = self.replay()
        self.assertEqual(calls, ['2025-01-17'])
        self.assertEqual(trades, baseline)
        self.assertEqual(track['daily_proofs'], old['daily_proofs'])
        add, = (e for t in trades for e in t['executions'] if e['action'] == 'add')
        self.assertEqual((add['proof_day'], add['time'], add['target']), ('2025-01-18', '2025-01-19', .15))

    def test_allowed_fill_is_next_open_and_targets_30_percent_once(self):
        trades, _ = self.replay(lambda *_: {'allowed': True})
        add, = (e for t in trades for e in t['executions'] if e['action'] == 'add')
        self.assertEqual((add['proof_day'], add['time'], add['price'], add['target']),
                         ('2025-01-17', '2025-01-18', 11.3, .30))

    def test_protection_rejects_without_rearming(self):
        trades, track = self.replay(lambda *_: {'allowed': True}, opening=10.05)
        self.assertFalse(any(e['action'] == 'add' for t in trades for e in t['executions']))
        order, = track['daily_proofs']
        self.assertEqual(order['status'], 'open_below_protection')
