"""Regression checks for one-sided admission and a date-bounded gate."""
import unittest

import numpy as np

from .pool import Book, clean, coverage


class PoolTest(unittest.TestCase):
    def test_turnover_has_a_floor_and_no_upper_tail_penalty(self):
        mask = clean(
            adr=np.array([.04, .12, .08, .08, .13, .08]),
            turnover=np.array([70e6, 4e9, 69e6, 1e9, 1e9, 1e9]),
            rank=np.array([.70, .99, .99, .699, .90, np.nan]),
            low=.04, high=.12, percentile=.70,
        )
        np.testing.assert_array_equal(mask, [True, True, False, False, False, False])

    def test_first_half_includes_midpoint_and_excludes_later_membership(self):
        book = Book({d: [d >= 2, d > 2] for d in range(5)}, {2: {0: 'A'}}, {})
        legs = [dict(first=0, peak=4, code=code, key=code) for code in ('A', 'B')]
        first, second = coverage(book, legs, list('abcde'), {'A': 0, 'B': 1})
        self.assertEqual(first['first_in_pool'], 'c')
        self.assertEqual(first['signals'], ['c'])
        self.assertIsNone(second['first_in_pool'])
