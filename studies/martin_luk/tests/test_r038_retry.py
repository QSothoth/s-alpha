"""Synthetic prices are used only to verify actual retry admission."""
import unittest

import numpy as np

from studies.martin_luk import wf05_engine as engine
from studies.martin_luk.flow.r038_execute import KIND, RetryFilter


class PoolRetryTests(unittest.TestCase):
    def setUp(self):
        self.days = np.array([f'2024-01-{d:02}' for d in range(2, 8)])
        self.A = dict(days=self.days, codes=np.array(['US.TEST']))
        self.leg = dict(code='US.TEST', first=0, peak=5, first_date=self.days[0], peak_date=self.days[-1])
        self.order = ((0,), 0, 1, 100., 99., KIND)

    def test_retry_needs_a_completed_fill_and_waits_until_next_day(self):
        gate = RetryFilter(self.A, [self.leg], 'PE3')
        self.assertEqual(gate(2, [self.order], {}, []), [])
        prior = dict(code='US.TEST', side=1, kind='initial', entry=self.days[0], exit=self.days[1], why='stop')
        self.assertEqual(gate(2, [self.order], {0: object()}, [prior]), [])
        self.assertEqual(gate(1, [self.order], {}, [prior]), [])
        self.assertEqual(gate(2, [self.order], {}, [prior]), [self.order])
        self.assertEqual(gate(2, [self.order], {}, [dict(prior, why='time')]), [])
        retries = [dict(prior, kind=KIND) for _ in range(3)]
        self.assertEqual(gate(2, [self.order], {}, [prior, *retries]), [])

    def test_real_engine_retries_after_stops_and_default_filter_is_inert(self):
        close = np.array([100., 98., 100., 98., 100., 101.])[:, None]
        px = dict(dates=self.days, codes=self.A['codes'], close=close, open=close,
                  high=close + .5, low=close - .5)
        book = [[((0,), 0, 1, 100., 99., 'initial')]] + [
            [((0,), 0, 1, float(price), float(price) * .99, KIND)] for price in close[1:, 0]]
        rules = engine.Rules(trail='', trims=(), max_gross=2.8)
        gate = RetryFilter(self.A, [self.leg], 'PE3')
        _, _, trades = engine.simulate(px, {}, rules, book, self.days[0], self.days[-1],
                                      audit=True, close_book_filter=gate)
        self.assertEqual([t['entry'] for t in trades], list(self.days[[0, 2, 4]]))
        self.assertEqual([t['why'] for t in trades[:2]], ['gap_stop', 'gap_stop'])
        ordinary = engine.simulate(px, {}, rules, book, self.days[0], self.days[-1], audit=True)
        passthrough = engine.simulate(px, {}, rules, book, self.days[0], self.days[-1], audit=True,
                                     close_book_filter=lambda d, orders, positions, trades: orders)
        np.testing.assert_array_equal(ordinary[0], passthrough[0])
        self.assertEqual(ordinary[2], passthrough[2])


if __name__ == '__main__':
    unittest.main()
