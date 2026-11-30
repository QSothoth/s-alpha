"""Check that queue priority activates only when the existing order book is crowded."""

from types import SimpleNamespace
import unittest

import numpy as np

from .queue import Ranking
from .run import replay_functions


class QueueTest(unittest.TestCase):
    def test_ranking_keeps_existing_competition_boundary(self):
        _, runner = replay_functions()
        orders = runner.__globals__['orders']
        codes = np.array(['A', 'B', 'C'])
        prices = np.full((3, 3), 10.)
        panel = dict(codes=codes, days=['night', 'signal', 'fill'], open=prices, close=prices, low=prices-1)
        book = {1: dict.fromkeys(range(3), 'A')}
        scores = np.array([[np.nan]*3, [2., 1., 0.], [0., 1., 2.]])
        early = np.array([[False]*3, [True, False, False], [False, False, True]])
        for arm, expected in (('Q-taste', [2, 1, 0]), ('Q-mix', [1, 2, 0]), ('Q-early', [0, 2, 1])):
            logits = np.array([[0.]*3, [2., 3., 1.], [3., 1., 2.]])
            ranking = Ranking(arm, codes, scores, logits, early)
            limits = iter((3, 2, 2, 2))
            gate = SimpleNamespace(daily_limit=lambda _: next(limits))
            provide = orders(panel, None, book, ranking, 'E-a', False, None, {}, {}, gate=gate)
            self.assertEqual([row[1] for row in provide(1, (), {}, ())], [0, 1, 2])
            self.assertEqual([row[1] for row in provide(1, (), {}, ())], expected)
            self.assertEqual([row[1] for row in provide(1, (), {0: None}, ())], [0, 1, 2])
            next_open = orders(panel, None, book, ranking, 'E-a', True, None, {}, {}, gate=gate)
            self.assertEqual([row[1] for row in next_open(2, (), {}, ())], expected)
