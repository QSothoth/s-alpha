"""Check the restoration window and the T-D threshold at the execution boundary."""

from types import SimpleNamespace
import unittest

import numpy as np

from .policy import DRAWDOWN_EXIT, REUP, Reentry, SoftPolicy


class ReentryTests(unittest.TestCase):
    def setUp(self):
        self.panel = dict(days=list(range(13)), codes=['US.TEST'],
                          open=np.full((13, 1), 12.), close=np.full((13, 1), 13.),
                          low=np.full((13, 1), 11.), e9=np.full((13, 1), 12.))
        self.reup = Reentry(self.panel, None)
        self.position = SimpleNamespace(j=0, d0=0, size=4.)
        self.reup.sold(self.position, 1, 13., 100., DRAWDOWN_EXIT)

    def test_reclaim_and_last_open(self):
        self.reup.at_close(1, {})
        self.assertEqual(self.reup.orders(2), [])  # Equal to the actual exit price.
        self.panel['close'][10, 0] = 14.
        self.reup.at_close(10, {})
        order, = self.reup.orders(11)
        self.assertEqual(order[3:6], (12., 11., REUP))
        self.assertEqual(order[8], .30)
        self.reup.at_close(11, {})
        self.assertEqual(self.reup.orders(12), [])

    def test_gap_rejects_order_and_existing_position_consumes_ticket(self):
        self.panel['close'][1:3, 0] = 14.
        self.panel['open'][2, 0] = 11.
        self.reup.at_close(1, {})
        self.assertEqual(self.reup.orders(2), [])
        self.reup.at_close(2, {0: self.position})
        self.assertEqual(self.reup.orders(3), [])
        self.assertNotIn(0, self.reup.watch)


class SoftPolicyTests(unittest.TestCase):
    def test_uses_current_r_during_td(self):
        q = SimpleNamespace(j=0, fill=10., stop0=9., daily_exit_ema21=True)
        policy = SoftPolicy({'days': ['2024-01-02'], 'di': {'2024-01-02': 0}},
                            None, 'L2.8', {'close': np.array([[12.], [11.9]])})
        policy.active, policy.day = True, 0
        self.assertEqual(policy.line(q, 13., 11.), (11., 'ema21'))
        self.assertEqual(policy.saved, [(0, 0)])
        policy.day = 1
        self.assertEqual(policy.line(q, 13., 11.), (13., DRAWDOWN_EXIT))
        policy.active = False
        self.assertEqual(policy.line(q, 13., 11.), (11., 'ema21'))
