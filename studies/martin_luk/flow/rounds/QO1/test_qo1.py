from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import os
import unittest

import numpy as np

from .run import funded_prefix, pressure_orders, vr


class QueueTest(unittest.TestCase):
    def test_prefix_cannot_spend_an_unfunded_ticket_on_a_later_name(self):
        budget, orders = funded_prefix([(0, 10., 5.), (1, 10., 9.9), (2, 10., 5.)],
                                       1., .97, 1., .0005, .0005)
        self.assertEqual(list(orders), [0])
        self.assertLess(sum(orders.values()), budget)

    def test_same_nightly_order_and_no_replacement_after_a_miss(self):
        panel = {
            'codes': ['US.A', 'US.B', 'US.C'],
            'high': np.array([[10., 10., 10.], [11., 10., 11.]]),
            'low': np.array([[9., 9., 9.], [9., 9., 9.]]),
            'open': np.array([[9., 9., 9.], [9., 9., 11.]]),
        }
        logits = np.array([[0., 0., 0.], [2., 3., 1.]])
        rules = SimpleNamespace(max_gross=1., buy_cost=.0005, sell_cost=.0005)
        gate = SimpleNamespace(daily_limit=lambda _: 2)
        supply = {}
        orders = pressure_orders(panel, None, {1: {0: 'A', 1: 'A', 2: 'A'}},
                                 logits, 'E-a', False, None, supply, None, gate=gate)
        orders.reserve(1, {}, 1., .94, rules, .15)
        self.assertEqual(list(orders.reserved), [1])
        self.assertEqual(orders(1, None, {}, []), [])
        panel['high'][1, 1] = 11.
        self.assertEqual([e[1] for e in orders(1, None, {}, [])], [1])
        self.assertEqual(list(supply[1]), [1])

    def test_selection_guard_and_index_prefix(self):
        self.assertEqual(os.environ['RFLOW_SELECTION_ONLY'], '1')
        with self.assertRaisesRegex(unittest.SkipTest, 'selection-only guard'):
            Path(vr.kn4.ROOT.parents[2]/'notes/trades.csv').open()
        with TemporaryDirectory() as temp:
            path = Path(temp)/'index.csv'
            prefix = b'time_key,close,high,low\n2023-01-03,1,2,1\n2025-12-31,4,5,3\n'
            path.write_bytes(prefix + b'2026-01-02,\xff,\xff,\xff\n')
            _, rows, end = vr.index_prefix(path)
            self.assertEqual(end, len(prefix))
            self.assertEqual(set(rows), {'2023-01-03', '2025-12-31'})
