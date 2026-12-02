import unittest
from datetime import datetime, timedelta
import numpy as np
from studies.signal_lab.sources import compute_non_repainting_intraday_features, FIELD_TO_SOURCE, build_daily_features_for_symbol


class Seed2FeatureTests(unittest.TestCase):
    def bars(self, n=150):
        start = datetime(2026, 3, 10, 9, 31)
        times = [(start + timedelta(minutes=i)).strftime('%Y-%m-%d %H:%M:%S') for i in range(n)]
        close = 100 + np.arange(n) * .01
        return times, close-.01, close+.1, close-.1, close, np.ones(n)*100

    def test_all_features_causal_under_future_change(self):
        bars = self.bars()
        base = compute_non_repainting_intraday_features(*bars, prev_close=99)
        changed = [bars[0]] + [a.copy() for a in bars[1:]]
        for a in changed[1:]:
            a[72:] *= 3
        other = compute_non_repainting_intraday_features(*changed, prev_close=99)
        for key in base:
            np.testing.assert_array_equal(base[key][:72], other[key][:72], err_msg=key)
            self.assertEqual(FIELD_TO_SOURCE[key], 'intraday_bars')

    def test_missing_benchmark_gap_and_warmup_stay_nan(self):
        result = compute_non_repainting_intraday_features(*self.bars(30))
        for key in ('intra_rel_hsi', 'intra_rel_hstech', 'intra_gap_pct', 'intra_gap_fill', 'intra_pm_open_ret'):
            self.assertTrue(np.isnan(result[key]).all(), key)
        self.assertTrue(np.isnan(result['intra_or15_hi_dev'][:14]).all())
        self.assertTrue(np.isfinite(result['intra_or15_hi_dev'][14:]).all())
        self.assertTrue(np.isnan(result['m5_range_ratio'][:9]).all())

    def test_missing_minute_does_not_close_partial_bucket(self):
        bars = self.bars(15)
        keep = [i for i in range(15) if i != 2]
        sliced = [[bars[0][i] for i in keep]] + [a[keep] for a in bars[1:]]
        result = compute_non_repainting_intraday_features(*sliced)
        self.assertEqual(result['m5_closed'][3], 0)
        self.assertEqual(result['m5_closed'][8], 1)
        self.assertEqual(result['m15_closed'][-1], 0)

    def test_sweep_uses_prior_bars_and_close_recovery(self):
        bars = list(self.bars(10))
        bars[3][5:] = 98
        bars[4][5:] = 100.2
        bars[2][5:] = 100.3
        result = compute_non_repainting_intraday_features(*bars)
        self.assertEqual(result['m5_sweep_low'][9], 1)
        self.assertGreater(result['m5_lower_wick'][9], .8)
        self.assertTrue(np.isnan(result['m5_sweep_low'][:4]).all())

    def test_invalid_minute_is_nan_and_does_not_poison_later_buckets(self):
        bars = list(self.bars(15))
        bars[4][2] = np.nan
        result = compute_non_repainting_intraday_features(*bars)
        self.assertTrue(all(np.isnan(x[2]) for x in result.values()))
        self.assertEqual(result['m5_closed'][4], 0)
        self.assertEqual(result['m5_closed'][9], 1)
        self.assertTrue(np.isfinite(result['intra_vwap_dev'][9]))

    def test_lunch_boundaries_freeze_am_and_reset_pm_open(self):
        bars = list(self.bars(153))
        bars[0][150:] = ['2026-03-10 13:01:00', '2026-03-10 13:02:00', '2026-03-10 13:03:00']
        result = compute_non_repainting_intraday_features(*bars)
        self.assertTrue(np.isnan(result['intra_am_high_dev'][:150]).all())
        self.assertAlmostEqual(result['intra_am_high_dev'][152], bars[4][152]/max(bars[2][:150])-1)
        self.assertAlmostEqual(result['intra_pm_open_ret'][152], bars[4][152]/bars[1][150]-1)
        self.assertEqual(result['m60_closed'][149], 1)
        self.assertEqual(result['m60_closed'][150], 0)

    def test_gap_max_fill_remembers_touch_after_close_recovers(self):
        for prev_close, touch, wick_index in ((99.0, 98.5, 3), (101.0, 101.5, 2)):
            bars = list(self.bars(10))
            bars[wick_index][2] = touch
            result = compute_non_repainting_intraday_features(*bars, prev_close=prev_close)
            self.assertGreater(result['intra_gap_max_fill'][-1], 1)
            self.assertLess(result['intra_gap_fill'][-1], 1)
            self.assertGreaterEqual(result['intra_gap_max_fill'][-1], result['intra_gap_max_fill'][2])

    def test_strict_sweep_requires_six_prior_closed_bars(self):
        for side, wick_index, touch, close in (('low', 3, 98.0, 100.2), ('high', 2, 102.0, 99.8)):
            bars = list(self.bars(35))
            bars[wick_index][5:10] = touch
            bars[4][5:10] = close
            bars[wick_index][30:35] = touch - .1 if side == 'low' else touch + .1
            bars[4][30:35] = close
            result = compute_non_repainting_intraday_features(*bars)
            self.assertEqual(result[f'm5_sweep_{side}'][9], 1)
            self.assertTrue(np.isnan(result[f'm5_sweep_{side}_6'][:34]).all())
            self.assertEqual(result[f'm5_sweep_{side}_6'][34], 1)

    def test_live_gap_reconstruction_without_prev_close_argument(self):
        rows = [dict(time_key='2026-03-09', open='100', high='102', low='98', close='99', volume='1000'),
                dict(time_key='2026-03-10', open='100', high='103', low='97', close='102', volume='1000')]
        daily, _ = build_daily_features_for_symbol(rows, {}, {}, {}, ['2026-03-10'])
        pc = daily['2026-03-10']['d1_prev_close']
        self.assertEqual(pc, 99)
        self.assertEqual(FIELD_TO_SOURCE['d1_prev_close'], 'daily_bars')
        for prev_close, touch, wick_index in ((pc, 98.5, 3), (101.0, 101.5, 2)):
            bars = list(self.bars(10))
            bars[wick_index][2] = touch
            live = compute_non_repainting_intraday_features(*bars)
            study = compute_non_repainting_intraday_features(*bars, prev_close=prev_close)
            opening = live['intra_day_open']
            reconstructed_gap = opening / prev_close - 1
            extreme = live['intra_day_low'] if opening[0] > prev_close else live['intra_day_high']
            reconstructed_max = (opening - extreme) / (opening - prev_close)
            np.testing.assert_array_equal(reconstructed_gap, study['intra_gap_pct'])
            np.testing.assert_array_equal(reconstructed_max, study['intra_gap_max_fill'])
            np.testing.assert_array_equal(live['intra_day_close'], bars[4])
            self.assertTrue(np.isnan(live['intra_gap_pct']).all())

    def test_zero_volume_obv_unknown_and_gap_formula(self):
        bars = list(self.bars(10))
        bars[-1][:] = 0
        result = compute_non_repainting_intraday_features(*bars, prev_close=99)
        self.assertTrue(np.isnan(result['m5_obv_balance']).all())
        self.assertAlmostEqual(result['intra_gap_pct'][0], bars[1][0]/99-1)
        self.assertTrue(np.isfinite(result['intra_gap_fill']).all())


if __name__ == '__main__':
    unittest.main()
