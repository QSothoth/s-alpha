"""Causal persistent-watch entries for the native evaluator."""
import unittest

import numpy as np

from studies.martin_luk import rflow_evaluator


class WatchTimingTests(unittest.TestCase):
    def test_watch_adds_only_later_entries_and_keeps_original_orders(self):
        close = np.array([10., 10., 10.5, 10.2, 10.9, 11.5])[:, None]
        A = {'days': np.array([f'2024-01-{d:02d}' for d in range(1, 7)]),
             'codes': np.array(['US.X']), 'close': close, 'high': close*1.01,
             'low': close*.99, 'adr': np.full_like(close, 6.), 'e21': np.zeros_like(close)}
        picks = {'2024-01-02': ['US.X']}
        original = [[] for _ in close]
        original[2] = [((0, 1, 'US.X'), 0, 1, 10.5, 10.4, 'ie47_close_pdh', None)]
        result = rflow_evaluator.watch_book(A, original, picks, 'trend')
        self.assertEqual(result[2], original[2])
        self.assertEqual([day for day, row in enumerate(result) if row and row[0][5] == 'ie47_close_retry'], [4, 5])
        truncated = {key: value[:5] if key != 'codes' else value for key, value in A.items()}
        short = rflow_evaluator.watch_book(truncated, original[:5], picks, 'trend')
        self.assertEqual(result[:5], short)


if __name__ == '__main__':
    unittest.main()
