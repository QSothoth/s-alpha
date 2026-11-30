"""Regression tests for short stop timing and long-priority admission."""

from types import SimpleNamespace
from unittest import TestCase

import numpy as np

from .book import replay, short_room
from .run import order_book


class ShortBookTests(TestCase):
    def setUp(self):
        self.days = ['2025-02-03', '2025-02-04', '2025-02-05', '2025-02-06']
        self.context = dict(days=self.days, codes=['US.A', 'US.B'])
        self.settings = dict(max_gross=2.8, buy_cost=.0005, sell_cost=.0005, borrow_rate=.03)
        self.path = [(d, {}, 1., {}, 1., 5) for d in range(1, 4)]

    def run_prices(self, opens, closes, arm='S-25', orders=None, path=None):
        panel = dict(open=np.asarray(opens, dtype=float), close=np.asarray(closes, dtype=float),
                     high=np.full((4, 2), 1000.))
        return replay(arm, panel, self.context, self.path if path is None else path,
                      {1: [(0, 100.)]} if orders is None else orders, self.settings)

    def test_only_close_can_stop_the_short(self):
        opens = [[90, 90], [90, 90], [110, 90], [80, 90]]
        trades, curve, _, _ = self.run_prices(opens, [[90, 90], [99, 90], [100, 90], [90, 90]])
        trade, = trades
        entry, half, final = trade['executions']
        self.assertEqual((half['time'], half['price'], half['action']),
                         (self.days[2], 110., 'short_half_open'))
        self.assertEqual((final['time'], final['price'], final['action']),
                         (self.days[3], 80., 'short_time_open'))
        self.assertEqual(half['shares'] + final['shares'], entry['shares'])
        fee = .03 / 252 * entry['shares'] * (99 + 100/2)
        pnl = entry['shares'] * 90 * .9995 - half['shares'] * (110+80) * 1.0005 - fee
        self.assertAlmostEqual(trade['pnl'], pnl)
        self.assertAlmostEqual(curve[-1], 1 + pnl)

    def test_prior_close_stop_supersedes_the_scheduled_half(self):
        opens = [[90, 90], [90, 90], [95, 90], [80, 90]]
        trades, *_ = self.run_prices(opens, [[90, 90], [101, 90], [90, 90], [90, 90]])
        entry, cover = trades[0]['executions']
        self.assertEqual(cover['action'], 'short_close_stop')
        self.assertEqual((cover['time'], cover['signal_day'], cover['price']),
                         (self.days[2], self.days[1], 95.))
        self.assertEqual(cover['shares'], entry['shares'])

    def test_open_at_stop_cancels_and_final_mark_has_no_exit_fee(self):
        opens = [[90, 90], [90, 90], [90, 90], [100, 90]]
        closes = [[90, 90]] * 4
        trades, curve, audit, end_fee = self.run_prices(opens, closes, orders={3: [(0, 100.), (1, 100.)]})
        trade, = trades
        self.assertEqual(trade['code'], 'US.B')
        self.assertEqual(audit[-1]['rejects'], {'open_at_or_above_stop': 1})
        self.assertEqual(trade['why'], 'end')
        self.assertGreater(end_fee, 0.)
        self.assertAlmostEqual(curve[-1] - 1, trade['pnl'] + end_fee)

    def test_caps_and_long_slot_reservation(self):
        prices = [[99.99, 99.99]] * 4
        orders = {1: [(0, 100.), (1, 100.)]}
        trades25, _, audit25, _ = self.run_prices(prices, prices, 'S-25', orders)
        trades40, _, audit40, _ = self.run_prices(prices, prices, 'S-40', orders)
        self.assertEqual((len(trades25), len(trades40)), (1, 2))
        self.assertAlmostEqual(audit25[0]['accepted'][-1]['gross'], .25)
        self.assertAlmostEqual(audit40[0]['accepted'][-1]['gross'], .40)
        self.assertEqual(short_room(8, 2, 0), 0)
        self.assertEqual(short_room(5, 2, 1), 2)
        at_open = {j: .05 for j in range(2, 10)}
        path = [(d, at_open, 1., at_open, 1., 2) for d in range(1, 4)]
        trades, _, audit, _ = self.run_prices(prices, prices, 'S-40', orders, path)
        self.assertFalse(trades)
        self.assertEqual(audit[0]['rejects'], {'long_reserve': 2})

    def test_weak_gate_uses_fill_day_state_derived_from_prior_close(self):
        rally = SimpleNamespace(day=1, column=0, high=100.)
        mask = np.zeros((4, 2), dtype=bool)
        book, rejected = order_book([rally], {0}, mask, {1}, 'S-25g', 4)
        self.assertFalse(book)
        self.assertEqual(rejected, {'index_gate': 1})
        book, rejected = order_book([rally], {0}, mask, {2}, 'S-25g', 4)
        self.assertEqual(book, {2: [(0, 100.)]})
        self.assertFalse(rejected)
