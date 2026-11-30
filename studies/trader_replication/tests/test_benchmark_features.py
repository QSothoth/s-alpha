"""Session-aligned ETF stages and rolling betas from the attached daily panel."""
import unittest

import numpy as np

from studies.trader_replication import features, invariants, regime


class BenchmarkFeatureTests(unittest.TestCase):
    def test_stage_starts_after_twenty_bars_and_strength_is_relative_to_spy(self):
        A = invariants.board_panel(benchmarks=True)
        result = regime.etf_stages(A)
        stage = result['stage']
        self.assertEqual(set(stage), set(A['benchmarks']))
        self.assertTrue(np.isnan(stage['US.QQQ'][:20]).all())
        self.assertTrue(np.isfinite(stage['US.QQQ'][20:]).all())
        np.testing.assert_array_equal(result['relative_strength']['US.SPY'][22:], 0.0)
        self.assertTrue(np.isnan(result['relative_strength']['US.SMH'][:22]).all())
        spy, smh = (A['benchmarks'][f'US.{code}']['close'] for code in ('SPY', 'SMH'))
        np.testing.assert_allclose(result['relative_strength']['US.SMH'][22:],
                                   (smh[21:-1] / smh[:-22]) / (spy[21:-1] / spy[:-22]) - 1)
        sectors = np.stack([stage[k][20:] for k in stage if k not in ('US.QQQ', 'US.IWM', 'US.SPY')])
        np.testing.assert_allclose(result['sector_mean'][20:], sectors.mean(0))
        np.testing.assert_array_equal(result['sector_best'][20:], sectors.max(0))

    def test_beta_matches_paired_covariance_and_requires_a_complete_window(self):
        A = invariants.board_panel(benchmarks=True)
        c = A['close']
        qqq = A['benchmarks']['US.QQQ']['close']
        c[63, 1] = np.nan
        beta = features.beta60(A)
        self.assertTrue(np.isnan(beta[:61]).all())
        self.assertTrue(np.isfinite(beta[63, 1]))
        self.assertTrue(np.isnan(beta[64:125, 1]).all())
        self.assertTrue(np.isfinite(beta[125, 1]))
        for t in (61, 94, 200):
            stock = c[t - 60:t, 0] / c[t - 61:t - 1, 0] - 1
            market = qqq[t - 60:t] / qqq[t - 61:t - 1] - 1
            self.assertAlmostEqual(beta[t, 0], np.cov(stock, market, ddof=0)[0, 1] / market.var(), places=6)
        A['benchmarks']['US.QQQ']['close'][:] = 42.0
        self.assertTrue(np.isnan(features.beta60(A, 'US.QQQ')).all())

    def test_current_day_and_future_are_invisible_even_in_the_next_session_book(self):
        full = invariants.board_panel(benchmarks=True)
        cut = 110
        part = invariants.prefix(full, full['days'][cut - 1])
        changed = invariants.prefix(full, full['days'][-1])
        changed['close'][cut:] *= .5
        for bars in changed['benchmarks'].values():
            for series in bars.values():
                series[cut:] *= .5
        beta = features.beta60(full)
        np.testing.assert_array_equal(beta[:cut+1], features.beta60(part, include_next=True))
        np.testing.assert_array_equal(beta[:cut+1], features.beta60(changed)[:cut+1])
        stages = regime.etf_stages(full)
        for actual in (regime.etf_stages(part, include_next=True), regime.etf_stages(changed)):
            for name in ('stage', 'relative_strength'):
                for symbol, values in stages[name].items():
                    np.testing.assert_array_equal(values[:cut+1], actual[name][symbol][:cut+1])
            for name in ('sector_mean', 'sector_best'):
                np.testing.assert_array_equal(stages[name][:cut+1], actual[name][:cut+1])
        self.assertFalse(np.array_equal(beta[cut+1], features.beta60(changed)[cut+1]))

    def test_missing_benchmarks_and_non_us_return_unknown(self):
        A = invariants.board_panel(benchmarks=True)
        for panel in (dict(A, benchmarks={}), dict(A, market='hk'), dict(A, market='cn')):
            self.assertTrue(np.isnan(features.beta60(panel)).all())
            stages = regime.etf_stages(panel)
            self.assertTrue(np.isnan(stages['stage']['US.QQQ']).all())
            self.assertTrue(np.isnan(stages['sector_mean']).all())
            self.assertTrue(np.isnan(stages['sector_best']).all())
