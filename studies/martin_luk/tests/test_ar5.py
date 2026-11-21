"""Watch-volume changes preserve the original signal channels and prior-close timing."""
from types import SimpleNamespace
import unittest

import numpy as np

from studies.martin_luk.flow.lab.ar5 import WatchEligible


class WatchVolumeTest(unittest.TestCase):
    def test_replaces_active_and_preserves_watch_gates(self):
        def days(row):
            return np.tile(row, (4, 1))

        panel = dict(close=days([10.] * 7), e9=days([12.] * 7),
                     e21=days([11., 11., 11., 11., 11., 9., 11.]))
        panel['close'][3] = 1_000.
        strong = np.array([False, False, True, False, False, False, False])
        prior_signal = np.ones(7, dtype=bool)
        features = SimpleNamespace(
            adr=days([.07, .07, .07, .01, .07, .07, .07]),
            tv20=days([30e6, 30e6, 30e6, 30e6, 29e6, 30e6, 30e6]),
            v20=days([100.] * 7), v5=days([90., 130., 90., 90., 90., 90., 90.]),
            atr=days([1.] * 7), eligible=lambda *_: dict(strong=strong, a=prior_signal),
        )
        region = SimpleNamespace(stock_score=days([0., 0., -1., -1., 0., 0., -1.]),
                                 theme_score=days([-1., -1., -1., 0., -1., -1., -1.]))
        limits = dict(adr_low=.02, adr_high=.20)
        cases = {
            'WV-a': ([1, 1, 0, 1, 1, 1, 0], [1, 1, 1, 0, 0, 1, 0]),
            'WV-b': ([1, 0, 0, 1, 1, 0, 0], [1, 0, 1, 0, 0, 0, 0]),
        }
        for arm, (active, watch) in cases.items():
            with self.subTest(arm=arm):
                alternative = WatchEligible(features, arm, panel, first=3)
                flags = alternative.eligible(panel, region, None, 3, limits)
                np.testing.assert_array_equal(flags['active'], active)
                np.testing.assert_array_equal(flags['watch'], watch)
                self.assertIs(flags['a'], prior_signal)
