import math
from types import SimpleNamespace
import unittest

import numpy as np

from studies.martin_luk.flow import js1_system
from studies.martin_luk.flow.rounds.DK3.orders import OpeningEP, Orders
from studies.trader_replication import system
from studies.trader_replication.contract import Timing
from studies.trader_replication.execution import ExecutionAudit
from studies.trader_replication.tests.test_system import NOCOST, px


class DailyEPTiming(unittest.TestCase):
    def setUp(self):
        self.panel = px([(10, 11, 9, 10), (12, 14, 11, 13.5), (13, 17, 12, 13), (15, 16, 4, 4)])
        self.panel['adr'] = np.array([[10.], [50.], [.01], [0.]])
        self.order = ((0, (1, 1, 'X')), 0, 1, 13.5, 12., 'js1_close', None, None, .05, 1.)

    def test_completed_signal_fixes_stop_and_width_scale(self):
        truncated = {key: value[:2] for key, value in self.panel.items()}
        plan = OpeningEP.confirm(truncated, 1, self.order)
        self.assertEqual(plan, OpeningEP.confirm(self.panel, 1, self.order))
        self.assertEqual((plan.stop, plan.adr), (11., .10))
        self.panel['low'][2, 0] = 1.
        self.assertEqual(plan.resolve(13., 2.)[3:9], (13., 11., 'daily_ep_open', None, None, .30))
        self.assertIsNone(plan.resolve(14., 2.))
        self.assertIsNotNone(plan.resolve(14., math.inf))
        for opening in (float('nan'), 11., 10.):
            self.assertIsNone(plan.resolve(opening, math.inf))

    def test_ep_confirmation_changes_only_next_open_supply(self):
        A = self.panel
        A['adr'][0, 0] = 40.
        x = dict(days=list(A['dates']), native=[{} for _ in A['dates']],
                 shorts={0: [[] for _ in A['dates']]},
                 recognition={'2024': dict(basic=np.ones((4, 1), bool),
                                            scores={'likelihood': np.ones((4, 1))},
                                            ranks={'likelihood': np.zeros((4, 1), int)})})
        cfg = {**js1_system.DEFAULT, 'pending': False, 'H': False, 'V': False,
               'E': False, 'I': False, 'EP': False, 'N': False}
        signals = {'ep': np.array([[False], [True], [False], [False]])}
        gate = js1_system.Orders(x, A, SimpleNamespace(), cfg, '2024', 2, None)
        adapter = Orders(gate, signals, np.full((4, 1), 15), 2., diagnostic=True)
        adapter.morning(1, [], {}, [])
        closing = adapter.close(1, [], {}, [])
        self.assertEqual(len(closing), 1)
        self.assertEqual(adapter.morning(2, [], {}, [])[0][3:6], (13., 11., 'daily_ep_open'))
        signals['ep'][1, 0] = False
        adapter.morning(1, [], {}, [])
        self.assertEqual(adapter.close(1, [], {}, []), closing)
        self.assertEqual(adapter.morning(2, [], {}, []), [])

    def simulate(self, panel, plan, ema):
        trace = {'daily_long_stops': []}
        audit = ExecutionAudit(Timing('prior_close', 'prior_close', 'open'))
        trades = system.simulate(
            panel, {'e9': np.array(ema)[:, None]}, system.Rules(trims=(), **NOCOST),
            [[], [], [plan.resolve(13., 2.)], []], panel['dates'][2], panel['dates'][-1],
            audit=True, track=trace, execution_audit=audit, trial_weight=.015, daily_long='ema')[2]
        audit.validate()
        return trades[0], trace, audit

    def test_real_open_fill_ignores_entry_bar_ema_and_respects_day_zero_touch(self):
        plan = OpeningEP.confirm(self.panel, 1, self.order)
        held, trace, audit = self.simulate(self.panel, plan, [10., 12., 21., 8.])
        self.assertEqual((held['entry'], held['fill'], held['stop']), ('2025-01-03', 13., 11.))
        self.assertAlmostEqual(held['executions'][0]['shares'] * (13.-11.), .005)
        entry = next(d for d in audit.decisions if d.action == 'open')
        self.assertEqual((entry.known.session, entry.known.phase, entry.fill.phase), (1, 'close', 'open'))

        panel = {key: value[:3] for key, value in self.panel.items()}
        prefix, _, _ = self.simulate(panel, plan, [10., 12., 0.])
        self.assertEqual(held['executions'][0], prefix['executions'][0])
        panel['low'][2, 0] = 11.
        stopped, stopped_trace, stopped_audit = self.simulate(panel, plan, [10., 12., 0.])
        self.assertEqual(stopped['executions'][0], held['executions'][0])
        self.assertEqual((stopped['why'], stopped['exit'], stopped['executions'][-1]['price']),
                         ('stop_day0', stopped['entry'], 11.))
        self.assertEqual(len(stopped_audit.path_unknown), 1)
        self.assertEqual(trace['daily_ep_entries'], stopped_trace['daily_ep_entries'])


if __name__ == '__main__':
    unittest.main()
