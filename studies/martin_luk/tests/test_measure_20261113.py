"""Timing checks for the read-only trial-cost measurement."""
import unittest

from studies.martin_luk.flow.measure_20261113 import common as C
import numpy as np


class TrialTimingTests(unittest.TestCase):
    def panel(self):
        close = np.full((30, 1), 100.)
        p = dict(days=np.array([f'2024-01-{d:02d}' for d in range(1, 31)]),
                 codes=np.array(['US.TEST']), close=close, open=close.copy(),
                 high=close*1.04, low=close*.96, turnover=close*2e6)
        f = C.features(p)
        f['adr'][:] = .10
        return p, f

    def test_entry_day_low_does_not_stop(self):
        p, f = self.panel()
        p['low'][20, 0] = 80
        p['low'][21:, 0] = 99
        for x in ('X9', 'X21'):
            self.assertEqual(C.trial(p, f, 20, 0)[x]['why'], 'end')

    def test_next_day_touch_fills_at_stop(self):
        p, f = self.panel()
        p['low'][21, 0] = 96
        result = C.trial(p, f, 20, 0)
        self.assertEqual(result['X9']['days'], 1)
        self.assertEqual(result['X9']['price'], 96)
        self.assertEqual(result['X9']['r'], -1)

    def test_gap_below_stop_fills_at_open(self):
        p, f = self.panel()
        p['open'][21, 0], p['low'][21, 0] = 90, 89
        result = C.trial(p, f, 20, 0)['X9']
        self.assertEqual(result['price'], 90)
        self.assertEqual(result['r'], -2.5)
        self.assertTrue(result['gap'])

    def test_stop_precedes_same_day_ema_exit(self):
        p, f = self.panel()
        p['low'][21, 0], p['close'][21, 0] = 95, 97
        f['e9'][21, 0] = 99
        result = C.trial(p, f, 20, 0)['X9']
        self.assertEqual(result['why'], 'stop')
        self.assertEqual(result['price'], 96)

    def test_ema_uses_current_close_and_fills_that_close(self):
        p, _ = self.panel()
        p['low'][21:, 0], p['close'][21:, 0] = 98, 99
        f = C.features(p)
        result = C.trial(p, f, 20, 0)
        for n in (9, 21):
            self.assertAlmostEqual(f['e'+str(n)][21, 0], 100-2/(n+1))
            self.assertEqual(result['X'+str(n)]['why'], 'ema')
            self.assertEqual(result['X'+str(n)]['price'], 99)
            self.assertEqual(result['X'+str(n)]['exit'], 21)

    def test_future_changes_do_not_change_signals_or_indicators(self):
        p, _ = self.panel()
        p['close'][20, 0] = 106
        f = C.features(p)
        rows = [r for r in C.signals(p, f) if r['d'] <= 20]
        changed = {k: v.copy() for k, v in p.items()}
        for key in ('close', 'high', 'low', 'open', 'turnover'):
            changed[key][21:] *= 7
        later = C.features(changed)
        self.assertEqual(rows, [r for r in C.signals(changed, later) if r['d'] <= 20])
        for key in f:
            np.testing.assert_equal(f[key][:21], later[key][:21])
        row = next(r for r in rows if r['d'] == 20)
        self.assertAlmostEqual(row['gain_adr'], .06/f['adr'][19, 0])
        self.assertAlmostEqual(row['rvol'], 1.)
        self.assertAlmostEqual(C.initial_stop(106, 96, f['adr'][19, 0]),
                               max(96, 106*(1-min(f['adr'][19, 0]/2, .05))))

    def test_zero_r_excluded_and_mfe_stops_before_stop_close(self):
        p, f = self.panel()
        p['low'][20, 0] = 100
        self.assertEqual(C.trial(p, f, 20, 0)['excluded'], 'nonpositive_R')
        p['low'][20, 0] = 96
        p['close'][21, 0] = 150
        p['low'][21, 0] = 95
        self.assertEqual(C.trial(p, f, 20, 0)['mfe_r'], 0)

    def test_float32_panel_uses_wide_float64_return_arithmetic(self):
        p, _ = self.panel()
        for key in ('close','open','high','low','turnover'):
            p[key] = p[key].astype(np.float32)
        p['close'][20,0] = np.float32(106.07)
        f = C.features(p)
        row = next(r for r in C.signals(p,f) if r['d'] == 20)
        expected = (float(p['close'][20,0])/float(p['close'][19,0])-1)/f['adr'][19,0]
        self.assertAlmostEqual(row['gain_adr'],expected,places=14)


if __name__ == '__main__':
    unittest.main()
