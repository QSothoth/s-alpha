import unittest

import numpy as np

from studies.trader_replication import system
from studies.trader_replication.contract import Timing, timing
from studies.trader_replication.execution import ExecutionAudit
from studies.trader_replication.tests.test_system import one, px


class CombinedTiming(unittest.TestCase):
    def replay(self, second_ema, second_close=12., second_e21=11.6, changed_fill_bar=False,
               next_open=12.2, count=None, first_e9=10.7, first_e21=11.8):
        rows = [
            (10.2, 11.4, 10., 11.2),
            (11.5, 12.4, 9.7, second_close),
            (next_open, 22., 2., 3.) if changed_fill_bar else (next_open, 12.4, 11.8, 12.1),
            (11.9, 12., 9.8, 10.),
            (9.5, 11.2, 9.3, 11.),
        ][:count]
        panel = px([(10., 10.4, 9.6, 10.)] * 15 + rows)
        n = len(panel['dates'])
        ema = {name: np.array(([10.] * 15 + line)[:n])[:, None] for name, line in (
            ('e9', [first_e9, 12.3, 13., 11.6, 11.5]),
            ('e21', [first_e21, second_e21, 22. if changed_fill_bar else 11.6, 10.5, 11.9]),
        )}
        audit = ExecutionAudit(Timing('close', 'prior_close', 'close', 'preclose'))
        track = {'daily_long_stops': []}
        proof = system.DailyProof(freeze_stop=True)
        if second_ema == 'e21':
            proof = system.DailyProof(freeze_stop=True, second_stage_ema='e21')
        _, _, trades = system.simulate(panel, ema, system.Rules(trims=(), buy_cost=.001, sell_cost=.001),
            one(n, 14, 1, 10., 9.), panel['dates'][14], panel['dates'][-1],
            audit=True, track=track, execution_audit=audit, trial_weight=.015, daily_long='ema',
            daily_proof=proof, daily_exit=system.DailyLongExit(ema21_after_r=2.))
        self.assertEqual(timing.check(audit.decisions), [])
        trade = trades[0]
        return trade, [e for e in trade['executions'] if e['action'] == 'add'], track

    def test_second_stage_uses_ema21_at_exact_2r_and_fills_next_open(self):
        self.assertEqual(len(self.replay('e9')[1]), 1)
        self.assertEqual(len(self.replay('e21', count=2)[1]), 1)
        trade, adds, track = self.replay('e21')
        self.assertEqual([(a['stage'], a['proof_day'], a['time'], a['price']) for a in adds], [
            (1, '2025-01-16', '2025-01-17', 11.5), (2, '2025-01-17', '2025-01-18', 12.2),
        ])
        self.assertEqual(adds[-1], self.replay('e21', changed_fill_bar=True)[1][-1])
        self.assertGreater(adds[-1]['stop'], 11.6)
        self.assertEqual(track['daily_long_stops'][1]['active'], 11.6)
        self.assertEqual((trade['trail_signal'], trade['exit'], trade['executions'][-1]['price']),
                         ('2025-01-19', '2025-01-20', 9.5))

    def test_second_stage_needs_profit_and_strictly_above_ema21(self):
        for close, ema21 in ((11.9, 11.6), (12., 12.), (12., 12.1)):
            with self.subTest(close=close, ema21=ema21):
                trade, adds, track = self.replay('e21', second_close=close, second_e21=ema21, count=3)
                self.assertEqual([a['stage'] for a in adds], [1])
                self.assertEqual(len(track['daily_proofs']), 1)
                if close < ema21 and close >= 12.:
                    self.assertEqual((trade['trail_signal'], trade['exit']), ('2025-01-17', '2025-01-18'))

    def test_first_stage_still_needs_ema9(self):
        _, adds, track = self.replay('e21', first_e9=11.2, first_e21=10.7, count=2)
        self.assertEqual(adds, [])
        self.assertEqual(track.get('daily_proofs', []), [])
