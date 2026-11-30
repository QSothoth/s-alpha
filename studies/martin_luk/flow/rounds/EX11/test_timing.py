"""EX11 completed-close signals and open execution on daily bars."""
import unittest

import numpy as np

from studies.trader_replication.contract import Timing
from studies.trader_replication.execution import ExecutionAudit
from studies.trader_replication.system import simulate
from studies.martin_luk.wf05_engine import Rules

KIND = 'daily_timed_short'


def test_panel():
    days = np.array(['2024-03-01', '2024-03-04', '2024-03-05', '2024-03-06', '2024-03-07'])
    return dict(dates=days, codes=np.array(['US.TEST']), open=np.array([[10.], [9.], [8.], [7.], [6.]]),
                close=np.array([[9.7], [9.5], [7.5], [6.5], [5.5]]),
                high=np.array([[10.], [9.9], [8.5], [7.5], [6.5]]),
                low=np.array([[9.5], [9.], [7.], [6.], [5.]]))


def account(px, orders, **kwargs):
    audit = ExecutionAudit(Timing('close', 'prior_close', 'close', 'preclose'))
    _, _, trades = simulate(px, {}, Rules(borrow_rate=.03, margin_rate=0., trail='', **kwargs),
                            [[] for _ in px['dates']], px['dates'][0], px['dates'][-1],
                            day_book_filter=lambda d, *args: orders.get(d, []),
                            audit=True, execution_audit=audit, trial_weight=.015)
    return trades, audit


class TimingTests(unittest.TestCase):
    def test_prior_close_entry_and_two_scheduled_covers(self):
        px = test_panel()
        (trade,), audit = account(px, {2: [((2, 'US.TEST'), 0, -1, 8., 9.9, KIND)]})
        self.assertEqual([(e['time'], e['price']) for e in trade['executions']],
                         [('2024-03-05', 8.), ('2024-03-06', 7.), ('2024-03-07', 6.)])
        a, b, c = [e['shares'] for e in trade['executions']]
        self.assertAlmostEqual(b, a / 2)
        self.assertAlmostEqual(c, a / 2)
        self.assertAlmostEqual(a * (9.9 - 8. + .0005 * (9.9 + 8.)), .005)
        entry = next(d for d in audit.decisions if d.action == 'open')
        self.assertEqual((entry.known.session, entry.known.phase, entry.fill.session, entry.fill.phase),
                         (1, 'close', 2, 'open'))

    def test_same_day_stop_and_gap_stop_before_timed_cover(self):
        order = {2: [((2, 'US.TEST'), 0, -1, 8., 9.9, KIND)]}
        for date, opening, high, why, expected in (
            (2, 8., 10., 'stop_day0', 9.9), (3, 10.2, 11., 'gap_stop', 10.2),
        ):
            with self.subTest(why=why):
                px = test_panel()
                px['open'][date, 0], px['high'][date, 0] = opening, high
                (trade,), _ = account(px, order)
                self.assertEqual(trade['why'], why)
                self.assertEqual(trade['executions'][-1]['price'], expected)
