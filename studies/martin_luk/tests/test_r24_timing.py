"""Synthetic close-batch admission checks for R024; no real market data."""
import unittest
from dataclasses import replace

import numpy as np

from studies.martin_luk import wf05_engine as engine
from studies.martin_luk.tests.test_wf05_joint import entry, fixture, policy


class CapitalTimingTests(unittest.TestCase):
    def market(self, columns=6):
        a, book = fixture(n=18, columns=columns)
        a['e21'] = np.full_like(a['close'], 100.)
        a['adr'] = np.full_like(a['close'], 5.)
        return a, book

    def replay(self, a, book, **changes):
        rules = replace(policy(), **changes)
        px = {k: a[k] for k in ('open', 'high', 'low', 'close', 'codes')}
        px['dates'] = a['days']
        trace = {'entry_attempts': []}
        _, _, trades = engine.simulate(px, {k: a[k] for k in ('e21', 'adr')}, rules,
            book, a['days'][0], a['days'][-1], audit=True, track=trace)
        return trades, trace

    def winners(self):
        a, book = self.market()
        book[0] = [entry(0, stop=99.), entry(1, stop=99.)]
        a['close'][1:, :2], a['high'][1:, :2] = 120., 121.
        a['low'][1:, :2] = 100.
        a['e21'][:, 0], a['e21'][:, 1] = 118., 105.
        book[12] = [entry(2)]
        return a, book

    def test_yield_sells_most_extended_at_close_and_buys_same_close(self):
        a, book = self.winners()
        a['open'][12, :], a['close'][12, 2] = 110., 103.
        book[12] = [entry(2, fill=103.)]
        trades, trace = self.replay(a, book, yield_mature_winner=True)
        sold = [t for t in trades if t['why'] == 'yield_mature']
        self.assertEqual([t['code'] for t in sold], ['SYN_01'])
        self.assertEqual(sold[0]['executions'][-1]['price'], 120.)
        bought = next(t for t in trades if t['code'] == 'SYN_02')
        self.assertEqual((sold[0]['exit'], bought['entry'], bought['fill']),
                         (a['days'][12], a['days'][12], 103.))
        self.assertEqual(len(trace['mature_yields']), 1)

    def test_yield_requires_full_slots_and_ten_sessions_and_ten_r(self):
        for changes, born, price in (({'max_open': 3}, 0, 120.), ({}, 4, 120.), ({}, 0, 109.)):
            a, book = self.winners()
            book[born], book[0] = book[0], []
            if born == 0:
                book[0] = [entry(0, stop=99.), entry(1, stop=99.)]
            a['close'][born+1:, :2], a['high'][born+1:, :2] = price, price+1
            trades, _ = self.replay(a, book, yield_mature_winner=True, **changes)
            self.assertFalse(any(t['why'] == 'yield_mature' for t in trades))

    def test_yield_includes_exact_ten_day_ten_r_boundary(self):
        a, book = self.winners()
        book[10], book[12] = book[12], []
        a['close'][1:, :2], a['high'][1:, :2] = 110., 111.
        trades, _ = self.replay(a, book, yield_mature_winner=True)
        self.assertEqual(sum(t['why'] == 'yield_mature' for t in trades), 1)

    def test_existing_rotation_precedes_yield(self):
        a, book = self.winners()
        a['close'][12:, 0], a['low'][12:, 0] = 99.5, 99.25
        trades, _ = self.replay(a, book, yield_mature_winner=True, rotate_below=.02,
                                rotate_min_days=3, rotate_losers_only=True)
        self.assertEqual([t['why'] for t in trades if t['exit'] == a['days'][12]], ['rotate'])
        self.assertTrue(any(t['code'] == 'SYN_02' for t in trades))

    def test_only_top_pending_long_can_yield_once_per_day(self):
        a, book = self.winners()
        book[12] = [entry(2), entry(3)]
        trades, trace = self.replay(a, book, yield_mature_winner=True)
        self.assertEqual(sum(t['why'] == 'yield_mature' for t in trades), 1)
        self.assertEqual([t['code'] for t in trades if t['entry'] == a['days'][12]], ['SYN_02'])
        # Top long uses an ordinary free slot: rank two must not evict a winner.
        trades, _ = self.replay(a, book, max_open=3, yield_mature_winner=True)
        self.assertFalse(any(t['why'] == 'yield_mature' for t in trades))
        self.assertFalse(any(t['code'] == 'SYN_03' for t in trades))

    def test_yield_does_not_sell_when_incoming_cannot_be_sized(self):
        a, book = self.winners()
        book[12] = [entry(2, stop=100.)]
        trades, _ = self.replay(a, book, yield_mature_winner=True)
        self.assertFalse(any(t['why'] == 'yield_mature' for t in trades))

    def test_yield_uses_fresh_order_top_and_only_close_batch(self):
        a, book = self.winners()
        a['close'][12, 2:4] = [101., 110.]
        book[12] = [entry(2, fill=101.), entry(3, fill=110.)]
        trades, _ = self.replay(a, book, yield_mature_winner=True, fresh_ignition_order=True)
        self.assertEqual([t['code'] for t in trades if t['entry'] == a['days'][12]], ['SYN_03'])
        trades, _ = self.replay(a, book, yield_mature_winner=True, intraday_kinds=('close',))
        self.assertFalse(any(t['why'] == 'yield_mature' for t in trades))

    def test_fresh_order_crosses_source_tiers_and_keeps_native_reserve(self):
        a, book = self.market()
        a['close'][12, :2] = [102., 110.]
        book[12] = [((0, 0), 0, 1, 102., 90., 'ie47_close_pdh'),
                    ((1, 0), 1, 1, 110., 90., 'persistent_close_pdh')]
        trades, trace = self.replay(a, book, max_open=2, reserve_native_slot=True,
                                    fresh_ignition_order=True)
        self.assertEqual([r['code'] for r in trace['entry_attempts']], ['SYN_01', 'SYN_00'])
        self.assertEqual(len(trades), 2)
        before = trace['entry_attempts'][:]
        a['close'][13:], a['e21'][13:], a['adr'][13:] = 900., 1., 1000.
        _, changed = self.replay(a, book, max_open=2, reserve_native_slot=True,
                                  fresh_ignition_order=True)
        self.assertEqual(before, changed['entry_attempts'])
        book[0] = [entry(2)]
        trades, trace = self.replay(a, book, max_open=2, reserve_native_slot=True,
                                    fresh_ignition_order=True, yield_mature_winner=True)
        self.assertEqual(trace['entry_attempts'][1]['reason'], 'native_reserve')

    def test_fresh_score_penalizes_prior_extension_and_preserves_ties(self):
        a, book = self.market()
        a['close'][12, :3] = [110., 105., 105.]
        a['e21'][11, 0] = 80.
        book[12] = [entry(j, fill=a['close'][12, j]) for j in range(3)]
        _, trace = self.replay(a, book, fresh_ignition_order=True)
        self.assertEqual([t['code'] for t in trace['entry_attempts']], ['SYN_01', 'SYN_02', 'SYN_00'])

    def test_breadth_counts_unique_pool_triggers_before_admission(self):
        for count in (5, 6):
            a, book = self.market(columns=8)
            book[12] = [((j,), j, 1, 100., 90., 'persistent_close_pdh') for j in range(count)]
            # Same-name roster trigger must not turn five names into six.
            book[12].append(((9,), 0, 1, 100., 90., 'roster_close_pdh'))
            book[12].append(((10,), 7, 1, 100., 90., 'ie47_close_pdh'))
            trades, trace = self.replay(a, book, max_open=10, pool_breadth_min=6)
            self.assertTrue(any(t['code'] == 'SYN_07' for t in trades))
            pools = [t for t in trades if t['kind'] != 'ie47_close_pdh']
            self.assertEqual(len(pools), 0 if count == 5 else 6)
            if count == 5:
                self.assertEqual(trace['entry_attempts'][0]['reason'], 'pool_breadth')
