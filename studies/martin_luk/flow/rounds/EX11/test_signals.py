"""First-rally ordering and completed-week source bars."""
from datetime import date, timedelta
import unittest

import numpy as np

from .signals import first_rallies, opening


def rally_panel():
    start = date(2023, 12, 4)
    dates = [start + timedelta(days=d) for d in range(100)]
    days = [d.isoformat() for d in dates if d.weekday() < 5]
    close = np.full((len(days), 1), 102.)
    close[50:] = 100.
    close[56:60, 0] = (97., 96., 95., 94.)
    panel = dict(days=days, codes=['US.TEST'], open=close.copy(), close=close,
                 high=close + 1, low=close - 1, e50=np.full_like(close, 100.),
                 e9=close.copy(), e21=close.copy())
    panel['high'][57, 0] = 99.8
    panel['high'][59, 0] = 99.8
    return panel


class SignalTests(unittest.TestCase):
    def test_confirmed_bar_has_same_result_with_or_without_future(self):
        panel = rally_panel()
        rally = next(first_rallies(panel))
        prefix = {k: v[:58] if k != 'codes' else v for k, v in panel.items()}
        self.assertEqual(list(first_rallies(prefix)), [rally])
        self.assertEqual((rally.break_day, rally.day, rally.week_day), (56, 57, 54))
        self.assertLess(rally.week_close, rally.week_sma)
        self.assertTrue(rally.eligible(True))
        self.assertEqual(opening(prefix, rally, 'S1', None), (None, 'cutoff'))
        order, reason = opening(panel, rally, 'S1', None)
        self.assertEqual((reason, order[3:5]), ('submitted', (95., 99.8)))
        panel['high'][58, 0] = 200.
        panel['close'][58, 0] = 190.
        self.assertEqual(opening(panel, rally, 'S1', None), (order, reason))
        buffered, _ = opening(panel, rally, 'S3', None)
        self.assertAlmostEqual(buffered[4] - order[4], .5 * rally.atr)

    def test_rejected_first_touch_consumes_the_episode(self):
        panel = rally_panel()
        panel['high'][57, 0] = 105.
        touches = [r for r in first_rallies(panel) if r.break_day == 56]
        self.assertEqual([r.day for r in touches], [57])
        self.assertFalse(touches[0].eligible(False))

    def test_no_week_gate_and_next_open_invalidates_without_retry(self):
        panel = rally_panel()
        panel['close'][:50] = 99.
        panel['e50'][:50] = 99.
        rally = next(r for r in first_rallies(panel) if r.break_day == 56)
        self.assertFalse(rally.eligible(True))
        self.assertTrue(rally.eligible(False))
        panel['open'][58, 0] = rally.high
        self.assertEqual(opening(panel, rally, 'S2', None), (None, 'open_at_or_above_stop'))
        panel['open'][58, 0] = np.nan
        self.assertEqual(opening(panel, rally, 'S2', None), (None, 'missing_open'))
