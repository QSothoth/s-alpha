import unittest

import numpy as np

from studies.trader_replication import system
from studies.trader_replication.contract import Timing, timing
from studies.trader_replication.execution import ExecutionAudit
from studies.trader_replication.tests.test_system import NOCOST, one, px


class ExitTiming(unittest.TestCase):
    def replay(self, rows, e9, e21, **exit_options):
        panel = px([(10., 11., 9., 10.)] * 15 + rows)
        ema = {name: np.array([10.] * 15 + line)[:, None]
               for name, line in [('e9', e9), ('e21', e21)]}
        entries = one(len(panel['dates']), 15, 1, 10., 9.)
        track = {'daily_long_stops': []}
        audit = ExecutionAudit(Timing('close', 'prior_close', 'close', 'preclose'))
        _, _, trades = system.simulate(panel, ema, system.Rules(trims=(3, 5), **NOCOST), entries,
            panel['dates'][15], panel['dates'][-1], audit=True, track=track,
            trial_weight=.015, daily_long='ema', execution_audit=audit,
            daily_exit=system.DailyLongExit(**exit_options))
        self.assertEqual(timing.check(audit.decisions), [])
        return trades[0], track['daily_long_stops'], audit

    def test_x2_close_breach_of_prior_buffer_fills_next_open(self):
        bars = [(10., 11., 9., 10.), (10., 12., 9., 11.), (9., 11.5, 8., 10.8),
                (10.8, 11., 9., 9.5), (8.5, 15., 7., 14.)]
        e9 = [10., 12., 12., 20., 5.]
        trade, trace, audit = self.replay(bars, e9, [10.] * 5, atr_buffer=1.)
        self.assertFalse(trace[1]['signal'])
        self.assertAlmostEqual(trace[2]['active'], trace[1]['next'])
        self.assertEqual((trade['trail_signal'], trade['exit'], trade['executions'][-1]['price']),
                         ('2025-01-19', '2025-01-20', 8.5))
        decision = audit.decisions[-1]
        self.assertEqual((decision.known.session, decision.known.phase, decision.fill.session, decision.fill.phase),
                         (18, 'close', 19, 'open'))
        prefix, prefix_trace, _ = self.replay(bars[:-1], e9[:-1], [10.] * 4, atr_buffer=1.)
        self.assertEqual(prefix['why'], 'end')
        self.assertEqual(prefix_trace, trace)
        base, _, _ = self.replay(bars, e9, [10.] * 5)
        self.assertEqual(base['exit'], '2025-01-19')

    def test_x3_switches_on_completed_2r_and_keeps_daily_ema21(self):
        bars = [(10., 11., 9., 10.), (10., 12., 9., 11.),
                (10.7, 12.2, 10.5, 12.), (10.5, 11.2, 9., 10.5),
                (10.5, 10.6, 8.9, 9.3), (8.7, 13., 8., 12.)]
        e9 = [10., 12., 13., 13., 13., 5.]
        e21 = [10., 15., 11., 10., 9.5, 1.]
        trade, trace, audit = self.replay(bars, e9, e21, ema21_after_r=2.)
        self.assertEqual([round(row['active'], 3) for row in trace], [9., 11., 10., 9.5])
        self.assertEqual((trade['trail_signal'], trade['exit'], trade['executions'][-1]['price']),
                         ('2025-01-20', '2025-01-21', 8.7))
        self.assertEqual((audit.decisions[-1].known.session, audit.decisions[-1].fill.session), (19, 20))
        base, _, _ = self.replay(bars, e9, e21)
        self.assertEqual(base['exit'], '2025-01-20')

    def test_x1_removes_resting_long_partials(self):
        bars = [(10., 11., 9., 10.), (10., 16., 9., 12.), (10., 11., 9., 10.)]
        base, _, _ = self.replay(bars, [10.] * 3, [10.] * 3)
        trade, _, _ = self.replay(bars, [10.] * 3, [10.] * 3, trim=False)
        self.assertEqual([e['action'] for e in base['executions']], ['entry', 'trim', 'trim', 'end'])
        self.assertEqual([e['action'] for e in trade['executions']], ['entry', 'end'])
