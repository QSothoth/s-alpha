import unittest

import numpy as np

from studies.trader_replication import system
from studies.trader_replication.contract import Timing, timing
from studies.trader_replication.execution import ExecutionAudit
from studies.trader_replication.tests.test_system import one, px

from .proof import proof_engine


class FirstProofTiming(unittest.TestCase):
    def setUp(self):
        self.bars = [(10., 10.4, 9.6, 10.)] * 15 + [
            (10.2, 11.5, 9.8, 10.),
            (10.2, 10.8, 9.9, 10.4),
            (12., 12.2, 10.7, 11.2),
            (12.4, 12.9, 12.1, 12.7),
        ]
        self.ema = [10.] * 15 + [10.1, 10.5, 10.6, 11.2]

    def replay(self, *, ema=False, risk=None, count=None):
        panel = px(self.bars[:count])
        n = len(panel['dates'])
        audit = ExecutionAudit(Timing('close', 'prior_close', 'close', 'preclose'))
        rules = system.Rules(trims=(), buy_cost=.001, sell_cost=.001, max_gross=2.8)
        policy = system.DailyProof(targets=(.30,), risk_fraction=risk, freeze_stop=True)
        track = {'capital_trace': []}
        _, _, trades = proof_engine(ema)(
            panel, {'e9': np.array(self.ema[:n])[:, None]}, rules, one(n, 14, 1, 10., 9.),
            panel['dates'][14], panel['dates'][-1], audit=True, execution_audit=audit,
            track=track, trial_weight=.015, daily_long='ema', daily_proof=policy)
        self.assertFalse(timing.check(audit.decisions))
        adds = [e for t in trades for e in t['executions'] if e['action'] == 'add']
        return adds, track.get('daily_proofs', []), audit.decisions

    def test_first_strictly_higher_close_fills_at_the_next_open_only(self):
        self.assertEqual(self.replay(count=16)[:2], ([], []))
        self.assertEqual(self.replay(count=17)[0], [])
        adds, _, decisions = self.replay(count=18)
        self.assertEqual([(e['proof_day'], e['time'], e['price']) for e in adds],
                         [('2025-01-17', '2025-01-18', 12.)])
        self.assertEqual([(d.known.session, d.known.phase, d.fill.session, d.fill.phase)
                          for d in decisions if d.action == 'add'], [(16, 'close', 17, 'open')])
        self.assertAlmostEqual(adds[0]['weight_after'], .30)
        self.bars[17] = (12., 99., 2., 3.)
        self.ema[17] = 60.
        self.assertEqual(self.replay(count=18)[0], adds)

    def test_ema_variant_waits_for_first_close_above_both_levels(self):
        adds, _, _ = self.replay(ema=True)
        self.assertEqual([(e['proof_day'], e['time'], e['price']) for e in adds],
                         [('2025-01-18', '2025-01-19', 12.4)])

    def test_risk_cap_changes_size_and_leaves_confirmation_unchanged(self):
        adds, _, _ = self.replay(risk=.01)
        self.assertEqual([(e['proof_day'], e['time']) for e in adds],
                         [('2025-01-17', '2025-01-18')])
        self.assertAlmostEqual(adds[0]['risk_at_stop'], .01 * adds[0]['equity_after'])
        self.assertLess(adds[0]['weight_after'], .30)

    def test_protection_blocks_first_order_without_rearming(self):
        self.bars[17] = (10.05, 12.2, 10.04, 11.2)
        adds, attempts, _ = self.replay()
        self.assertEqual(adds, [])
        self.assertEqual([(e['proof_day'], e['day'], e['status']) for e in attempts],
                         [('2025-01-17', '2025-01-18', 'open_below_protection')])
