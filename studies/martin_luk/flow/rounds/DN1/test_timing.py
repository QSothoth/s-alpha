import unittest

import numpy as np

from studies.trader_replication import system
from studies.trader_replication.tests.test_system import NOCOST, one, px
from studies.martin_luk.flow.rounds.DN1.run import long_order


class DailyStopTiming(unittest.TestCase):
    def test_entry_stop_uses_only_the_signal_bar_and_prior_bar(self):
        panel = px([(10, 11, 9.5, 10), (10, 11, 9.8, 10), (10, 12, 4, 11)])
        panel['adr'] = np.array([[6.], [100.], [3.]])
        order = ((0, (1,)), 0, 1, 10., 9.8, 'close', None, None, .05, 1.)
        stop = long_order(panel, 1, order, 'structure', 0)
        self.assertEqual(stop[3:5], (10., 9.5))
        self.assertEqual(stop[6:], (None, None, .30, 1.))
        truncated = {k: v[:2] for k, v in panel.items()}
        truncated['adr'] = np.array([[6.], [0.]])
        self.assertEqual(stop, long_order(truncated, 1, order, 'ema', 0))
        panel['low'][1, 0] = 9.
        self.assertIsNone(long_order(panel, 1, order, 'structure', 0))
        self.assertIsNone(long_order(panel, 1, order, '', 0))

    def run_case(self, mode, rows, ema, end=None):
        panel = px([(10, 11, 9, 10)] * 15 + rows)
        lines = {'e9': np.array([10] * 15 + ema, float)[:, None]}
        entries = one(len(panel['dates']), 15, 1, 10., 9.)
        trace = {'daily_long_stops': []}
        curve, _, trades = system.simulate(
            panel, lines, system.Rules(trims=(), **NOCOST), entries,
            panel['dates'][15], end or panel['dates'][-1], audit=True, track=trace,
            trial_weight=.015, daily_long=mode)
        return trades[0], curve, trace['daily_long_stops']

    def test_structure_starts_after_fill_and_uses_next_open_for_ema(self):
        rows = [(10, 11, 8, 10), (10, 10.4, 9.2, 9.6), (9.4, 10.2, 9.3, 10)]
        trade, _, trace = self.run_case('structure', rows, [10.1, 10., 10.])
        self.assertEqual([(e['time'], e['action'], e['price']) for e in trade['executions']],
                         [('2025-01-16', 'entry', 10.), ('2025-01-18', 'trail_open', 9.4)])
        self.assertAlmostEqual(trade['executions'][0]['shares'] * 10., .05)
        self.assertEqual(trace[0]['signal'], True)
        rows[1] = (9.8, 10.4, 8.8, 10.)
        trade, _, _ = self.run_case('structure', rows, [10.1, 10., 10.])
        self.assertEqual((trade['why'], trade['executions'][-1]['price']), ('stop', 9.))

    def test_ema_update_is_after_close_and_has_no_intraday_stop(self):
        rows = [(10, 11, 8, 10), (10.1, 11.2, 8.9, 11.),
                (8.8, 10.9, 8.5, 10.8), (10.8, 11., 9.9, 10.),
                (9.8, 10.1, 9.7, 10.)]
        ema = [10, 11.3, 11.7, 12., 10.]
        trade, curve, trace = self.run_case('ema', rows, ema)
        self.assertEqual((trade['why'], trade['trail_signal'], trade['exit']),
                         ('close_stop', '2025-01-19', '2025-01-20'))
        self.assertEqual(trade['executions'][-1]['price'], 9.8)
        self.assertEqual(trace[0]['active'], 9.)
        self.assertGreater(trace[0]['next'], 10.)
        self.assertEqual(trace[1]['active'], trace[0]['next'])
        self.assertFalse(trace[1]['signal'])
        self.assertGreater(trace[2]['active'], 10.)
        prefix, short_curve, short_trace = self.run_case('ema', rows[:3], ema[:3])
        self.assertEqual(prefix['why'], 'end')
        np.testing.assert_array_equal(curve[:3], short_curve)
        self.assertEqual(trace[:2], short_trace)

    def test_ema_before_confirmation_exits_only_after_close_below_structure(self):
        rows = [(10, 10.5, 8, 10), (8.5, 10., 8., 9.), (8.7, 9.3, 8.6, 8.9),
                (8.3, 8.8, 8.2, 8.5)]
        trade, _, trace = self.run_case('ema', rows, [10., 10.5, 10.3, 10.2])
        self.assertEqual((trade['trail_signal'], trade['exit']), ('2025-01-18', '2025-01-19'))
        self.assertEqual(trade['executions'][-1]['price'], 8.3)
        self.assertEqual([v['active'] for v in trace], [9., 9.])


if __name__ == '__main__':
    unittest.main()
