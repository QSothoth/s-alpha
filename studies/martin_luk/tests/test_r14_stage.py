"""Execution-time checks for R14's peer-stage input."""
import unittest
from datetime import date, timedelta

import numpy as np

from studies.martin_luk import r14_stage
from studies.trader_screens import screens


class R14StageTests(unittest.TestCase):
    def test_future_bars_do_not_change_acceleration(self):
        n, width = 230, 5
        days = np.array([(date(2023, 1, 1)+timedelta(days=i)).isoformat() for i in range(n)])
        values = 100 * np.cumprod(1 + .003 + .002*np.sin(np.arange(n)))
        close = np.repeat(values[:, None], width, axis=1)
        panel = dict(close=close, open=close.copy(), high=close*1.01, low=close*.99,
                     volume=np.full_like(close, 10_000_000), turnover=np.full_like(close, 1e9))
        A = dict(days=days, close=close, high=panel['high'], low=panel['low'], e21=screens.ema(close, 21),
                 adr=np.full_like(close, 2.), e8_scale=np.ones(n))
        book = [[] for _ in days]
        book[220] = [((0,), 0, 1, 100., 90., 'close')]
        before = r14_stage.acceleration(A, panel, book)
        self.assertTrue(before[220, 0])
        panel['close'][221:] *= 2
        after = r14_stage.acceleration(A, panel, book)
        np.testing.assert_array_equal(before[:221], after[:221])
