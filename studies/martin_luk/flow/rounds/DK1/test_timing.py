from datetime import date, timedelta
import unittest

import numpy as np

from studies.trader_screens.screens import ema

from .structure import features


class FeatureTimingTest(unittest.TestCase):
    def setUp(self):
        dates = [date(2024, 1, 1) + timedelta(i) for i in range(155)]
        self.days = [d.isoformat() for d in dates if d.weekday() < 5]
        n = len(self.days)
        trend = np.linspace(20, 32, n)
        self.c = np.column_stack((trend, trend + np.sin(np.arange(n)/2)))
        self.v = np.full_like(self.c, 1e6)
        self.qqq = np.linspace(100, 120, n)

    def panel(self, n=None, shock_from=None):
        c, v = self.c[:n].copy(), self.v[:n].copy()
        qqq = self.qqq[:n].copy()
        if shock_from is not None:
            c[shock_from:] /= 2
            qqq[shock_from:] *= 10
            v[shock_from:] *= 20
        A = dict(close=c, high=c*1.03, low=c*.97, open=c*.99, adr=np.full_like(c, 6.))
        A.update({f'e{span}': ema(c, span) for span in (9, 21, 50)})
        A['_stage_panel'] = dict(volume=v, turnover=c*v)
        return features(A, c, qqq, self.days[:n])

    def test_truncated_after_signal_matches_pool_signal_and_all_rank_inputs(self):
        full = self.panel()
        for d in (69, 77, 85, 94):
            with self.subTest(day=self.days[d]):
                prefix = self.panel(n=d+1)
                for name in ('eligible', 'atr', 'setups'):
                    np.testing.assert_array_equal(prefix[name], full[name][:d+1])
                np.testing.assert_array_equal(prefix['factors'], full['factors'][:, :d+1])
                self.assertTrue(prefix['eligible'][-1].any())
                self.assertTrue(np.isfinite(prefix['factors'][:, -1]).all())

    def test_same_day_price_volume_and_index_cannot_change_rank_or_eligibility(self):
        for d in (75, 79, 80):
            with self.subTest(day=self.days[d]):
                full, shock = self.panel(), self.panel(shock_from=d)
                for name in ('eligible', 'atr'):
                    np.testing.assert_array_equal(shock[name][d], full[name][d])
                np.testing.assert_array_equal(shock['factors'][:, d], full['factors'][:, d])
                self.assertFalse(np.array_equal(shock['factors'][:, d+1], full['factors'][:, d+1]))

    def test_unfinished_week_does_not_feed_week_location_even_at_friday_close(self):
        monday, friday = 80, 84
        base, shock = self.panel(), self.panel(shock_from=monday)
        # Isolate weekly position from the causal daily trend component.
        from .structure import completed_week_location, week_ends
        c = self.c.copy()
        shifted = c.copy()
        shifted[monday:] *= 2
        ends = week_ends(self.days)
        level = completed_week_location(c, c*1.03, c*.97, ends)
        changed = completed_week_location(shifted, shifted*1.03, shifted*.97, ends)
        np.testing.assert_array_equal(level[monday:friday+1], changed[monday:friday+1])
        self.assertFalse(np.array_equal(level[friday+1], changed[friday+1]))
        np.testing.assert_array_equal(base['factors'][:, monday], shock['factors'][:, monday])


if __name__ == '__main__':
    unittest.main()
