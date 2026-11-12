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

    def test_entry_stages_only_use_previous_close(self):
        n = 230
        days = np.array([(date(2023, 1, 1)+timedelta(days=i)).isoformat() for i in range(n)])
        close = np.linspace(100, 120, n)
        q = {'c': close.copy(), 'h': close*1.01, 'l': close*.99}
        A = {'days': days, 'close': close[:, None], '_qqq_ohlcv': q}
        book = [[] for _ in days]
        before, _ = r14_stage.entry_stages(A, book)
        self.assertEqual(before[220], 1)
        q['c'][220:] *= .1
        q['h'][220:] *= .1
        q['l'][220:] *= .1
        after, _ = r14_stage.entry_stages(A, book)
        np.testing.assert_array_equal(before[:221], after[:221])
        self.assertEqual(after[221], -1)

    def test_peer_stage_excludes_entry_day_and_future_bars(self):
        n, width = 230, 5
        days = np.array([(date(2023, 1, 1)+timedelta(days=i)).isoformat() for i in range(n)])
        values = 100 * np.cumprod(1 + .003 + .002*np.sin(np.arange(n)))
        close = np.repeat(values[:, None], width, axis=1)
        panel = dict(close=close, open=close.copy(), high=close*1.01, low=close*.99,
                     volume=np.full_like(close, 10_000_000), turnover=np.full_like(close, 1e9))
        q = {'c': values.copy(), 'h': values*1.01, 'l': values*.99}
        A = dict(days=days, close=close, _stage_panel=panel, _qqq_ohlcv=q)
        book = [[] for _ in days]
        book[220] = [((0,), 0, 1, 100., 90., 'close')]
        market, peer = r14_stage.entry_stages(A, book, peers=True)
        self.assertEqual(peer[220, 0], 1)
        for key in ('close', 'open', 'high', 'low'):
            panel[key][220:] *= .1
        q['c'][220:] *= .1
        market2, peer2 = r14_stage.entry_stages(A, book, peers=True)
        self.assertEqual(market[220], market2[220])
        self.assertEqual(peer[220, 0], peer2[220, 0])
