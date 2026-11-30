import unittest

import numpy as np

from studies.martin_luk.wf05_engine import Rules as WorkflowRules
from studies.trader_replication import system
from studies.trader_replication.contract import Timing
from studies.trader_replication.execution import ExecutionAudit
from studies.trader_replication.tests.test_system import one, px


class ProofAddTiming(unittest.TestCase):
    def setUp(self):
        self.bars = [(10., 10.4, 9.6, 10.)] * 15 + [
            (10.2, 11.4, 10., 11.2),
            (11.5, 12.4, 9.7, 12.1),
            (12.2, 12.4, 11.8, 12.1),
            (11.9, 12., 10.8, 11.),
            (10.5, 11.2, 10.3, 11.),
        ]
        self.ema = [10.] * 15 + [10.7, 11.4, 11.5, 11.6, 11.5]

    def replay(self, count=None, enabled=True, **settings):
        panel = px(self.bars[:count])
        end = len(panel['dates'])
        e9 = np.array(self.ema[:end])[:, None]
        entry = one(end, 14, 1, 10., 9.)
        audit = ExecutionAudit(Timing('close', 'prior_close', 'close', 'preclose'))
        rules = system.Rules(trims=(), buy_cost=.001, sell_cost=.001, **settings)
        assert end > 14
        _, _, trades = system.simulate(
            panel, {'e9': e9}, rules, entry, panel['dates'][14], panel['dates'][-1],
            audit=True, execution_audit=audit, trial_weight=.015, daily_long='ema',
            daily_proof=enabled)
        adds = [e for e in trades[0]['executions'] if e['action'] == 'add']
        return trades[0], adds, [d for d in audit.decisions if d.action == 'add']

    def test_adds_use_two_distinct_completed_closes(self):
        self.assertEqual(self.replay(16)[1], [])
        trade, adds, audit = self.replay()
        self.assertEqual([(e['proof_day'], e['time'], e['price']) for e in adds],
                         [('2025-01-16', '2025-01-17', 11.5), ('2025-01-17', '2025-01-18', 12.2)])
        self.assertEqual([(d.known.session, d.known.phase, d.fill.session, d.fill.phase) for d in audit],
                         [(15, 'close', 16, 'open'), (16, 'close', 17, 'open')])
        self.assertEqual((trade['trail_signal'], trade['exit'], trade['why']),
                         ('2025-01-19', '2025-01-20', 'close_stop'))
        self.assertEqual(self.replay(enabled=False)[1], [])

    def test_protection_and_size_are_decided_before_fill(self):
        trade, adds, _ = self.replay()
        first = adds[0]
        self.assertGreater(first['stop'], 10.)
        self.assertLess(first['stop'], first['price'])
        self.assertLess(self.bars[16][2], first['stop'])
        entry = trade['executions'][0]
        cost = (entry['shares'] * entry['price'] + first['shares'] * first['price']) / (
            entry['shares'] + first['shares'])
        self.assertAlmostEqual(first['stop'], max(cost, first['ema_floor'], trade['stop']))
        self.assertEqual(self.replay(17)[1], [first])
        self.bars[16] = (11.5, 99., 2., 3.)
        self.ema[16] = 60.
        self.assertEqual(self.replay(17)[1], [first])

    def test_fee_adjusted_targets_and_opening_gross_cap(self):
        trade, adds, _ = self.replay()
        shares = trade['executions'][0]['shares']
        for event, target in zip(adds, (.15, .30), strict=True):
            shares += event['shares']
            self.assertAlmostEqual(shares * event['price'] / event['equity_after'], target)
            self.assertLessEqual(event['risk_at_stop'], .01 * event['equity_after'])
        _, limited, _ = self.replay(max_gross=.12)
        self.assertEqual(len(limited), 1)
        self.assertAlmostEqual(limited[0]['gross_after'], .12)

    def test_missing_or_breached_open_expires_confirmation(self):
        for opening in (float('nan'), 9.7):
            with self.subTest(opening=opening):
                self.bars[16] = (opening, 12.4, 9.6, 12.1)
                self.assertEqual(self.replay(17)[1], [])

    def test_risk_caps_the_entire_position_including_fees(self):
        rules = WorkflowRules(buy_cost=.05, sell_cost=.05)
        q = system.Pos(0, 1, 'x', 0, 10., 9., 9., .005, .005,
                       cash=-.0525, management=rules, cap=.30)
        status, plan = system.daily_proof_plan(q, 11., 1., .055, 9.9, rules)
        self.assertEqual(status, 'filled')
        notional = plan['shares']*11.
        self.assertLess((notional+.055)/(1-notional*.05), .15)
        planned_cash = q.cash-notional*1.05
        liquidation = (q.size+plan['shares'])*plan['stop']*.95
        self.assertAlmostEqual(-planned_cash-liquidation, .01*(1-notional*.05))


if __name__ == '__main__':
    unittest.main()
