import unittest

import numpy as np

from studies.trader_replication import system
from studies.trader_replication.contract import Timing, timing
from studies.trader_replication.execution import ExecutionAudit
from studies.trader_replication.tests.test_system import one, px


class CapitalTiming(unittest.TestCase):
    def replay(self, last_bar, *, max_gross=2.8, trace=True):
        panel = px([(10., 10.4, 9.6, 10.)] * 15 + [
            (10.3, 11.4, 10., 11.2),
            last_bar,
        ])
        n = len(panel['dates'])
        ema = {name: np.array([10.] * 15 + [10.7, last_bar[-1]])[:, None] for name in ('e9', 'e21')}
        audit = ExecutionAudit(Timing('close', 'prior_close', 'close', 'preclose'))
        track = {'entry_attempts': []}
        if trace:
            track['capital_trace'] = []
        curve, _, trades = system.simulate(panel, ema,
            system.Rules(trims=(), buy_cost=.001, sell_cost=.001, max_gross=max_gross),
            one(n, 14, 1, 10., 9.), panel['dates'][14], panel['dates'][-1],
            audit=True, track=track, execution_audit=audit, trial_weight=.015,
            daily_long='ema', daily_proof=system.DailyProof(freeze_stop=True),
            daily_exit=system.DailyLongExit(ema21_after_r=2.))
        self.assertEqual(timing.check(audit.decisions), [])
        return curve.tolist(), trades, track

    def test_add_uses_completed_confirmation_and_next_open_marks(self):
        _, trades, track = self.replay((11.5, 11.8, 11.1, 11.6))
        _, _, changed = self.replay((11.5, 30., 1., 3.))
        proof, = track['daily_proofs']
        self.assertEqual(proof, changed['daily_proofs'][0])
        self.assertEqual((proof['proof_day'], proof['day'], proof['price']), ('2025-01-16', '2025-01-17', 11.5))
        self.assertIn('add_risk', proof['rooms'])
        self.assertNotEqual(proof['equity'], 1.)
        events = trades[0]['executions']
        self.assertEqual(events[1]['action'], 'add')
        self.assertEqual(events[1]['shares'] * 11.5, proof['amount'])

    def test_gross_clips_at_admission_and_trace_leaves_results_unchanged(self):
        traced = self.replay((11.5, 11.8, 11.1, 11.6), max_gross=.02)
        plain = self.replay((11.5, 11.8, 11.1, 11.6), max_gross=.02, trace=False)
        self.assertEqual(traced[:2], plain[:2])
        entry, = traced[2]['entry_attempts']
        self.assertEqual(entry['phase'], 'close')
        self.assertEqual(entry['amount'], entry['rooms']['gross'])
        proof, = traced[2]['daily_proofs']
        self.assertEqual(proof['status'], 'gross_full')
        self.assertGreater(proof['rooms']['add_risk'], proof['rooms']['gross'])

    def test_protection_distinguishes_failed_open_from_failed_confirmation(self):
        _, _, track = self.replay((9.9, 11.8, 9.5, 11.6))
        proof, = track['daily_proofs']
        self.assertEqual(proof['status'], 'open_below_protection')
        self.assertEqual(proof['price'], 9.9)
        self.assertTrue(any(x['status'] == 'queued' and x['day'] == proof['proof_day']
                            for x in track['capital_trace']))


if __name__ == '__main__':
    unittest.main()
