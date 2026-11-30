import unittest

import numpy as np

from studies.trader_replication import system
from studies.trader_replication.contract import Timing, timing
from studies.trader_replication.execution import ExecutionAudit
from studies.trader_replication.tests.test_system import one, px


class ProofAddTiming(unittest.TestCase):
    def setUp(self):
        self.bars = [(10., 10.4, 9.6, 10.)] * 15 + [
            (10.2, 11.4, 10., 11.2),
            (11.5, 12.4, 9.7, 12.1),
            (12.2, 12.4, 11.8, 12.1),
            (11.9, 12., 9.8, 10.),
            (9.5, 11.2, 9.3, 11.),
        ]
        self.ema = [10.] * 15 + [10.7, 11.4, 11.5, 11.6, 11.5]

    def replay(self, targets=(.15, .30), risk=.01, count=None, gross=2.):
        panel = px(self.bars[:count])
        n = len(panel['dates'])
        audit = ExecutionAudit(Timing('close', 'prior_close', 'close', 'preclose'))
        rules = system.Rules(trims=(), buy_cost=.001, sell_cost=.001, max_gross=gross)
        policy = system.DailyProof(targets=targets, risk_fraction=risk, freeze_stop=True)
        _, _, trades = system.simulate(
            panel, {'e9': np.array(self.ema[:n])[:, None]}, rules, one(n, 14, 1, 10., 9.),
            panel['dates'][14], panel['dates'][-1], audit=True, execution_audit=audit,
            trial_weight=.015, daily_long='ema', daily_proof=policy)
        self.assertFalse(timing.check(audit.decisions))
        trade = trades[0]
        return trade, [e for e in trade['executions'] if e['action'] == 'add'], audit.decisions

    def test_adds_only_at_open_after_distinct_confirmation_closes(self):
        self.assertEqual(self.replay(count=16)[1], [])
        trade, adds, decisions = self.replay()
        self.assertEqual([(a['proof_day'], a['time'], a['price']) for a in adds],
                         [('2025-01-16', '2025-01-17', 11.5), ('2025-01-17', '2025-01-18', 12.2)])
        self.assertEqual([(d.known.session, d.known.phase, d.fill.session, d.fill.phase)
                          for d in decisions if d.action == 'add'],
                         [(15, 'close', 16, 'open'), (16, 'close', 17, 'open')])
        self.assertEqual((trade['exit'], trade['why']), ('2025-01-20', 'close_stop'))
        self.assertEqual(len(self.replay(targets=(.30,))[1]), 1)

    def test_protection_is_frozen_at_confirmation_close(self):
        first = self.replay(count=17)[1][0]
        self.assertAlmostEqual(first['stop'], 10.7 - .5 * ((13 * .8 + 1.4) / 14))
        self.assertGreater(first['stop'], 10.)
        self.assertLess(self.bars[16][2], first['stop'])
        self.bars[16] = (11.5, 99., 2., 3.)
        self.ema[16] = 60.
        self.assertEqual(self.replay(count=17)[1], [first])
        self.bars[16] = (20., 99., 2., 3.)
        higher_open = self.replay(count=17)[1][0]
        self.assertEqual(higher_open['stop'], first['stop'])
        self.assertLess(higher_open['shares'], first['shares'])

    def test_fee_adjusted_risk_and_weight_caps(self):
        self.bars[16] = (20., 21., 19., 20.)
        a2 = self.replay(targets=(.30,), count=17)[1][0]
        a3 = self.replay(risk=.02, count=17)[1][0]
        self.assertAlmostEqual(a2['risk_at_stop'], .01 * a2['equity_after'])
        self.assertAlmostEqual(a3['risk_at_stop'], .02 * a3['equity_after'])
        self.assertGreater(a3['shares'], a2['shares'])
        self.assertLessEqual(a2['weight_after'], .30 + 1e-12)
        self.bars[16] = (10.4, 10.8, 10.3, 10.5)
        trade, adds, _ = self.replay(targets=(.30,), count=17)
        total_shares = trade['executions'][0]['shares'] + adds[0]['shares']
        self.assertAlmostEqual(total_shares * adds[0]['price'] / adds[0]['equity_after'], .30)
        limited = self.replay(targets=(.30,), gross=.12, count=17)[1][0]
        self.assertAlmostEqual(limited['gross_after'], .12)

    def test_open_through_frozen_protection_cancels_add(self):
        self.bars[16] = (10.1, 12.4, 9.6, 12.1)
        self.assertEqual(self.replay(count=17)[1], [])
