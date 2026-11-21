import unittest

import numpy as np

from .reentry import ReentryState, forward_trade


class ReentryTest(unittest.TestCase):
    def test_first_reclaim_is_after_stop_and_single_use(self):
        panel = {name: np.array(values, dtype=float)[:, None] for name, values in {
            'high': [9, 10, 11, 99, 13, 14, 15, 16, 17],
            'close': [8, 9, 10, 90, 11, 12, 13, 14, 15],
            'e21': [7, 8, 9, 80, 10, 11, 12, 13, 14],
        }.items()}
        state = ReentryState(3)
        state.close(panel, 0, 0, 3, 1, 'gap_stop')
        self.assertEqual(state.signal(panel, 3), {})
        self.assertEqual(state.signal(panel, 4), {})
        self.assertEqual(state.signal(panel, 5)[0].high, 11)
        self.assertEqual(state.signal(panel, 6), {})

        state.close(panel, 0, 0, 4, 1, 'stop')
        self.assertNotIn(0, state.stopped)
        state = ReentryState(None)
        state.close(panel, 0, 0, 4, 1, 'stop')
        self.assertIn(0, state.stopped)
        state.close(panel, 0, 5, 6, 1, 'ema9')
        self.assertNotIn(0, state.stopped)
        state.close(panel, 0, 6, 6, 1, 'entry_day_prior_low')
        self.assertEqual(state.stopped[0].high, 14)

    def test_fixed_stop_uses_next_gap_and_excludes_incomplete_horizon(self):
        panel = {name: np.full((23, 1), value, dtype=float) for name, value in {
            'open': 10, 'high': 11, 'low': 9, 'close': 10,
        }.items()}
        panel['high'][0, 0] = 10
        panel['low'][1, 0] = 9.5
        panel['open'][2, 0] = 8
        self.assertEqual(forward_trade(panel, 0, 1, 19, None, .1, 0, 0)['status'], 'censored')
        result = forward_trade(panel, 0, 1, 20, None, .1, 0, 0)
        self.assertEqual((result['status'], result['r'], result['ret']), ('measured', -2, -.2))
