import unittest

import numpy as np

from studies.martin_luk.flow.rounds.EX12.proof import proof_engine
from studies.trader_replication import system
from studies.trader_replication.contract import Timing, timing
from studies.trader_replication.execution import ExecutionAudit
from studies.trader_replication.tests.test_system import NOCOST, one, px


class EarlyExitTiming(unittest.TestCase):
    def replay(self, bars, e9, e21, exit_rule, **options):
        panel = px([(10., 10.4, 9.6, 10.)] * 15 + bars)
        ema = {key: np.array([10.] * 15 + values)[:, None]
               for key, values in [('e9', e9), ('e21', e21)]}
        dates = panel['dates']
        track = {'daily_long_stops': []}
        audit = ExecutionAudit(Timing('close', 'prior_close', 'close', 'preclose'))
        _, _, trades = proof_engine(False)(
            panel, ema, system.Rules(trims=(3, 5), **NOCOST),
            one(len(dates), 15, 1, 10., 9.), dates[15], dates[-1], audit=True,
            trial_weight=.015, daily_long='ema', execution_audit=audit, track=track,
            daily_proof=system.DailyProof(targets=(.30,), risk_fraction=.01, freeze_stop=True),
            daily_exit=exit_rule, **options)
        self.assertFalse(timing.check(audit.decisions))
        return trades[0], track['daily_long_stops']

    def test_e1_updates_only_after_fill_with_previous_low_and_keeps_add_sizing(self):
        bars = [(10., 10.5, 9.75, 10.), (10., 11.2, 9.8, 11.),
                (11.8, 11.9, 9.05, 10.1), (10.2, 10.5, 9.6, 9.7),
                (9.5, 13., 9.1, 12.9)]
        e9 = [10., 11.6, 11.7, 12., 1.]
        x3 = system.DailyLongExit(ema21_after_r=2.)
        base, _ = self.replay(bars, e9, [10.] * 5, x3)
        e1, trace = self.replay(bars, e9, [10.] * 5, x3, daily_structure_before_ema21=True)
        self.assertEqual([round(r['active'], 3) for r in trace], [9., 9.8, 9.8])
        self.assertEqual([e for e in e1['executions'] if e['action'] == 'add'],
                         [e for e in base['executions'] if e['action'] == 'add'])
        self.assertEqual((e1['trail_signal'], e1['exit'], e1['executions'][-1]['price']),
                         ('2025-01-19', '2025-01-20', 9.5))

    def test_e1_without_filled_add_uses_initial_floor_then_switches_at_2r(self):
        bars = [(10., 10.5, 9.75, 10.), (10., 11.2, 9.8, 10.6),
                (9.4, 11.1, 9.1, 9.7), (10., 12.3, 9.5, 12.),
                (12., 12.1, 10.6, 10.8), (11.4, 13., 11., 12.)]
        x3 = system.DailyLongExit(ema21_after_r=2.)
        e1, trace = self.replay(bars, [30.] * 6, [10., 15., 15., 11., 11., 1.], x3,
                                daily_structure_before_ema21=True)
        self.assertEqual([r['active'] for r in trace], [9., 9., 11., 11.])
        self.assertEqual([e['action'] for e in e1['executions']], ['entry', 'close_stop'])
        self.assertEqual(e1['exit'], '2025-01-21')

    def test_e2_compares_prior_atr_floor_and_switches_at_2r(self):
        bars = [(10., 10.5, 9.75, 10.), (10., 11.2, 9.8, 11.),
                (11.8, 12.7, 9.05, 10.9), (10.2, 12.5, 9.6, 12.),
                (11.3, 11.8, 10.4, 10.8), (10., 13., 9.1, 12.9)]
        e9 = [10., 11.6, 40., 40., 40., 1.]
        trade, trace = self.replay(bars, e9, [10., 40., 40., 11., 11., 1.],
                                   system.DailyLongExit(atr_buffer=1., ema21_after_r=2.))
        self.assertEqual(trace[0]['active'], 9.)
        self.assertAlmostEqual(trace[0]['next'], 11.6 - (12 * .8 + .75 + 1.4) / 14)
        self.assertEqual(trace[1]['active'], trace[0]['next'])
        self.assertFalse(trace[1]['signal'])
        self.assertEqual([r['active'] for r in trace[2:]], [11., 11.])
        self.assertEqual((trade['trail_signal'], trade['exit']), ('2025-01-20', '2025-01-21'))

    def test_e3_switches_on_1r_close_and_keeps_ema21_below_1r(self):
        bars = [(10., 10.5, 9.75, 10.), (10., 12.4, 9.8, 10.5),
                (11.8, 12., 9.5, 11.), (10.2, 11.1, 9.6, 10.3),
                (10.7, 13., 10.1, 12.9)]
        trade, trace = self.replay(bars, [10.] * 5, [10., 15., 10.7, 10.4, 1.],
                                   system.DailyLongExit(ema21_after_r=1.))
        self.assertEqual([r['active'] for r in trace], [9., 10.7, 10.4])
        self.assertEqual((trade['trail_signal'], trade['exit'], trade['executions'][-1]['price']),
                         ('2025-01-19', '2025-01-20', 10.7))
