"""Execution timing for the R12 daily-bar orders."""
import unittest
from dataclasses import replace

import numpy as np

from studies.martin_luk import rflow_evaluator
from studies.martin_luk.tests.test_wf05_joint import fixture, policy, run


class R12TimingTests(unittest.TestCase):
    def test_pdh_fill_uses_prior_high_and_today_open_high(self):
        a, _ = fixture(n=4, columns=1)
        a['adr'] = np.full_like(a['close'], 8.)
        a['high'][0, 0] = 101.
        a['open'][1, 0] = 100.
        a['high'][1, 0] = 101.
        a['close'][1, 0] = 99.
        picks = {str(a['days'][0]): [str(a['codes'][0])]}
        def book():
            return rflow_evaluator.pdh_book(a, picks)[0]
        first = book()[1][0]
        self.assertEqual(first[3], 101.)
        a['low'][1, 0] = 1.
        a['close'][1, 0] = 100.
        a['high'][2:, 0] = 900.
        self.assertEqual(first, book()[1][0])
        a['high'][1, 0] = 100.99
        self.assertEqual(book()[1], [])
        a['high'][1, 0] = 104.
        a['open'][1, 0] = 103.
        self.assertEqual(book()[1][0][3], 103.)

    def test_day_zero_exit_uses_close_and_not_next_day(self):
        a, book = fixture(n=4, columns=1)
        book[1] = [((0,), 0, 1, 100., 95., 'ie47_pdh', None)]
        a['close'][1, 0] = 99.
        rules = policy(pdh_entry=True, intraday_kinds=('ie47_pdh',))
        trade = run(a, book, rules)[2][0]
        self.assertEqual((trade['exit'], trade['why'], trade['executions'][-1]['price']),
                         (a['days'][1], 'pdh_close_failure', 99.))
        a['open'][2:, 0] = 50.
        self.assertEqual(trade, run(a, book, rules)[2][0])

    def test_unconfirmed_stop_fills_at_level_or_gap(self):
        for opening, expected in ((100., 95.), (93., 93.)):
            a, book = fixture(n=4, columns=1)
            book[0] = [((0,), 0, 1, 100., 95., 'close', None)]
            a['open'][1, 0] = opening
            a['low'][1, 0] = 92.
            rules = policy(probe_hard_mult=2., proof_risk=True, probe_stop_1r=True)
            trade = run(a, book, rules)[2][0]
            self.assertEqual(trade['executions'][-1]['price'], expected)


if __name__ == '__main__':
    unittest.main()
