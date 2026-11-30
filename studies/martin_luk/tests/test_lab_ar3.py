"""Exercise the AR3 order path on bars with a known setup."""
from datetime import date, timedelta
from types import SimpleNamespace
import unittest

import numpy as np

from studies.martin_luk.flow.lab.ar3_shorts import simulate
from studies.martin_luk.flow.lab.replay import Candidate


class ShortOrderTest(unittest.TestCase):
    def setUp(self):
        self.days = [(date(2024, 1, 2)+timedelta(days=i)).isoformat() for i in range(9)]
        self.runner = SimpleNamespace(context=dict(days=self.days, di=dict(zip(self.days, range(9))),
                                                   codes=['US.TEST']), mask=None)
        self.runner.panel = {
            k: np.array(v, dtype=float).reshape(-1, 1) for k, v in {
                'open': [10.5, 10.5, 10.5, 11.8, 9., 9., 9., 9., 9.],
                'high': [11., 11., 11.7, 12., 10., 10., 10., 10., 10.],
                'low': [10., 10., 9.8, 11., 8., 8., 8., 8., 8.],
                'close': [10.5, 10.5, 11.2, 11.5, 9., 9., 9., 9., 9.],
            }.items()
        }
        self.tape = dict(curve=dict(days=self.days, equity=[1.] * 9),
                         trades=[dict(side=1, entry=self.days[1])] * 4)

    def run_book(self, stage, book=None):
        return simulate(self.runner, Candidate('test'), 'L1', self.tape,
                        {2: (0,)} if book is None else book, 'SH-a', stage)

    def test_close_stop_and_aud7_path(self):
        normal = self.run_book('pooled')
        trade, = normal['trades']
        self.assertEqual((trade['entry'], trade['fill']), (self.days[2], 10.))
        cover = trade['executions'][-1]
        self.assertEqual((cover['action'], cover['time'], cover['signal_day'], cover['price']),
                         ('close_stop_open', self.days[3], self.days[2], 11.8))
        self.assertLess(trade['pnl'], 0.)
        self.assertGreater(trade['borrow'], 0.)
        stress = self.run_book('aud7')
        self.assertEqual((stress['count'], stress['actions']['stop_first_cancel']), (0, 1))
        self.assertEqual(self.run_book('next-open')['count'], 0)

        self.runner.panel['open'][2, 0] = 9.9
        gap = self.run_book('aud7')['trades'][0]
        self.assertEqual((gap['fill'], gap['exit'], gap['why']), (9.9, self.days[2], 'entry_day_stop'))

    def test_delayed_entry_and_two_covers(self):
        self.runner.panel['close'][2:4, 0] = [10.1, 10.1]
        self.runner.panel['open'][3, 0] = 10.5
        self.runner.panel['low'][3, 0] = 9.8
        trade, = self.run_book('next-open')['trades']
        self.assertEqual((trade['entry'], trade['signal_day'], trade['days']),
                         (self.days[3], self.days[1], 5))
        first, last = trade['executions'][1:]
        self.assertEqual((first['action'], first['time'], last['action'], last['time']),
                         ('profit_half_open', self.days[5], 'time_open', self.days[8]))
        self.assertAlmostEqual(first['shares'], last['shares'])
        self.assertGreater(trade['pnl'], 0.)

    def test_quota_uses_previous_sessions(self):
        self.tape['trades'] = [dict(side=1, entry=self.days[2])] * 4
        self.assertEqual(self.run_book('pooled')['count'], 0)


if __name__ == '__main__':
    unittest.main()
