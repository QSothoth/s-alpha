from dataclasses import replace
import unittest

import numpy as np

from studies.trader_replication import system
from studies.trader_replication.contract import Timing, timing
from studies.trader_replication.execution import ExecutionAudit
from studies.trader_replication.tests.test_system import one, px


class EarlierProofTiming(unittest.TestCase):
    def replay(self, multiples, final_bar=(11.7, 11.9, 11.6, 11.8), proof_close=10.7):
        panel = px([(10., 10.4, 9.6, 10.)] * 15 + [
            (10.3, 10.9, 10.1, proof_close),
            (10.8, 11.7, 10.7, 11.6),
            final_bar,
        ])
        n = len(panel['dates'])
        ema = {name: np.array([10.] * 15 + [10.3, 10.8, 11.])[:, None]
               for name in ('e9', 'e21')}
        audit = ExecutionAudit(Timing('close', 'prior_close', 'close', 'preclose'))
        policy = system.DailyProof(freeze_stop=True)
        if multiples:
            policy = replace(policy, r_multiples=multiples)
        _, _, trades = system.simulate(panel, ema,
            system.Rules(trims=(), buy_cost=.001, sell_cost=.001, max_gross=2.8),
            one(n, 14, 1, 10., 9.), panel['dates'][14], panel['dates'][-1],
            audit=True, track={}, execution_audit=audit, trial_weight=.015,
            daily_long='ema', daily_proof=policy,
            daily_exit=system.DailyLongExit(ema21_after_r=2.))
        self.assertEqual(timing.check(audit.decisions), [])
        events = trades[0]['executions']
        adds = [e for e in events if e['action'] == 'add']
        return events[0], adds

    def test_earlier_multiples_use_only_completed_close_and_next_open(self):
        entry, earlier = self.replay((.5, 1.))
        baseline_entry, baseline = self.replay(())
        self.assertEqual(entry, baseline_entry)
        self.assertEqual([(e['proof_day'], e['time'], e['price']) for e in earlier],
                         [('2025-01-16', '2025-01-17', 10.8), ('2025-01-17', '2025-01-18', 11.7)])
        self.assertEqual([(e['stage'], e['time']) for e in baseline], [(1, '2025-01-18')])
        _, changed = self.replay((.5, 1.), (11.7, 30., 1., 3.))
        self.assertEqual(earlier, changed)
        for e in earlier:
            self.assertLessEqual(e['risk_at_stop'], e['risk_budget'] + 1e-12)
            self.assertLessEqual(e['weight_after'], e['target'] + 1e-12)

    def test_intraday_touch_without_close_does_not_confirm(self):
        _, adds = self.replay((.5, 1.), proof_close=10.49)
        self.assertEqual([(e['stage'], e['time']) for e in adds], [(1, '2025-01-18')])
