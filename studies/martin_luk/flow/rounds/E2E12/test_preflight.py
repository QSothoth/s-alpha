import unittest

import numpy as np

from .preflight import qualified
from .run import filtered_book


class EntryGateTests(unittest.TestCase):
    def test_coverage_gates_only_the_distance_arms(self):
        counts = {'N-noB': 19, 'N-tight': 21, 'N-both': 22}
        self.assertEqual(qualified(counts), ['N-noB', 'N-both'])

    def test_filters_keep_the_frozen_channel_and_use_next_open_when_delayed(self):
        book = {0: {0: 'A', 1: 'A', 2: 'B'}}
        counts = {0: {'main': 3, 'small': 0, 'a': 2, 'b': 1}}
        close = np.array([[8, 8, 8], [8, 8, 8]])
        opening = np.array([[8, 8, 8], [16, 8, 8]])
        low = np.array([[7, 6, 6], [15, 7, 7]])
        for arm, delayed, keep in (
            ('N-noB', False, {0: 'A', 1: 'A'}),
            ('N-tight', False, {0: 'A', 2: 'B'}),
            ('N-tight', True, {2: 'B'}),
            ('N-both', False, {0: 'A'}),
        ):
            with self.subTest(arm=arm, delayed=delayed):
                signals, totals = filtered_book(book, counts, arm, delayed, close, low, opening, .125)
                self.assertEqual(signals, {0: keep})
                self.assertEqual(totals[0]['a']+totals[0]['b'], len(keep))
                self.assertEqual(totals[0]['main'], 3)
