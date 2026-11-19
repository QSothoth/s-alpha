import unittest
from types import SimpleNamespace

import numpy as np

from .prior import orders


class PriorOrdersTest(unittest.TestCase):
    def test_unfilled_reservation_is_not_replaced_by_a_later_breakout(self):
        panel = dict(codes=['US.A', 'US.B', 'US.C'], open=np.array([[9, 9, 9], [9, 12, 10]]),
                     high=np.array([[10, 10, 10], [10, 13, 11]]), low=np.array([[8, 7, 6], [8, 9, 9]]))
        book = {1: {0: 'A', 1: 'A', 2: 'A'}}
        logits = np.array([[0, 0, 0], [3, 1, 2]])
        supply = {}
        gate = SimpleNamespace(daily_limit=lambda d: 2)
        provide = orders(panel, None, book, logits, 'E-a', False, None, supply, None, gate=gate)
        provide.reserve(1, {})
        actual = provide(1, [], {}, [])
        self.assertEqual([(rank, j, fill, stop) for rank, j, _, fill, stop, *_ in actual],
                         [((True, 1), 2, 10., 6.)])
        self.assertEqual(supply, {1: {2: (1, 'A')}})
