"""Synthetic timing checks for the R026 preference-band adapter."""
import unittest
import numpy as np
from studies.martin_luk import rflow_bands as B


class BandTimingTests(unittest.TestCase):
    def panel(self, n=95):
        close = np.array([10 + d * .04 + (d % 7) * .1 for d in range(n)])[:, None]
        return dict(days=np.array([f'2024-{1+d//28:02d}-{1+d%28:02d}' for d in range(n)]),
                    codes=np.array(['US.TEST']), close=close, open=close-.1,
                    high=close+.3, low=close-.3, volume=np.full_like(close, 2e6),
                    turnover=close*2e6, raw_close=close)

    def test_prefix_features_and_events_do_not_read_later_prices(self):
        panel = self.panel()
        names = B.FIELDS
        whole = B.stock_features(panel, 0, np.arange(95)+100.)
        cut = {k: v if k == 'codes' else v[:75] for k, v in panel.items()}
        prefix = B.stock_features(cut, 0, np.arange(75)+100.)
        for name in names:
            if name not in ('h4_history', 'option_volume', 'ie_scope', 'lag_any'):
                np.testing.assert_allclose(whole[name][:75], prefix[name], equal_nan=True)
        event = np.array([[False], [True], [False], [False]])
        np.testing.assert_equal(B.event_ages(event).ravel(), [np.nan, 1, 2, 3])
        np.testing.assert_equal(B.event_ages(event[:3]), B.event_ages(event)[:3])

    def test_fitting_uses_only_requested_year_and_excludes_windows(self):
        rows = [dict(year='2024', precision='exact', values=[1., 2.]),
                dict(year='2024', precision='exact', values=[3., 4.]),
                dict(year='2024', precision='window', values=[1e8, 1e8]),
                dict(year='2025', precision='exact', values=[8., 9.])]
        first = B.fit_rows(rows, ['2024'], ['x', 'y'])
        rows[-1]['values'] = [-1e20, 1e20]
        self.assertEqual(first, B.fit_rows(rows, ['2024'], ['x', 'y']))
        self.assertEqual(first['centre'], [2., 3.])
        self.assertEqual(B.training_years('2024', 'crossfit'), ['2025'])
        self.assertEqual(B.training_years('2025', 'crossfit'), ['2024'])

    def test_night_list_is_fixed_before_entry_day(self):
        row = np.zeros((3, len(B.FIELDS)))
        for name, value in [('basic', 1), ('price', 10), ('dollar_vol20_M', 100)]:
            row[:, B.FI[name]] = value
        model = dict(names=list(B.SCORE_FIELDS), centre=[0.]*13, scale=[1.]*13,
                     low=[-1.]*13, high=[1.]*13)
        chosen = B.rank_night(row, ['US.A', 'US.B', 'US.C'], model, 'cross_section', {}, k=2)
        self.assertEqual(chosen, [0, 1])
        row[2, B.FI['perf5_pct']] = 100
        self.assertEqual(chosen, B.rank_night(row, ['US.A', 'US.B', 'US.C'], model,
                                            'cross_section', {}, k=2))
        # The ranking API receives one completed night, never an entry-day bar.
        self.assertNotIn('entry_day', B.rank_night.__code__.co_varnames)

    def test_stop_band_uses_only_the_close_fill_and_existing_stop(self):
        order = ((0, 0, 'US.TEST'), 0, 1, 100., 95., 'ie47_close_pdh', None, None, .30)
        changed = B.narrow_book([[order]], [.02, .035])[0][0]
        self.assertAlmostEqual(changed[4], 96.5)
        tight = order[:4] + (99.,) + order[5:]
        self.assertAlmostEqual(B.narrow_book([[tight]], [.02, .035])[0][0][4], 98.)
        self.assertEqual(B.narrow_book([[order]], None), [[order]])

    def test_soft_gates_demote_outside_bands_without_discarding(self):
        values = np.array([[1., 2.], [1., 5.], [np.nan, 2.]])
        model = dict(names=['x', 'y'], centre=[1., 2.], scale=[1., 1.],
                     low=[0., 1.], high=[2., 3.])
        penalties = B.outside_distance(values, model)
        self.assertEqual(penalties[0], 0.)
        self.assertGreater(penalties[1], penalties[0])
        self.assertTrue(np.isfinite(penalties).all())

    def test_crossfit_selection_and_pool_are_prefix_invariant(self):
        from copy import deepcopy
        cube = np.zeros((4, 2, len(B.FIELDS)))
        for name, value in [('basic', 1), ('price', 10), ('dollar_vol20_M', 100),
                            ('lag_any', 2), ('drawdown20_adr', 1)]:
            cube[:, :, B.FI[name]] = value
        model = dict(names=list(B.SCORE_FIELDS), centre=[0.]*13, scale=[1.]*13,
                     low=[-1.]*13, high=[1.]*13)
        fitted = dict(regimes=[0]*4, crossfit={'2024': dict(score=model, gates={},
            pool=dict(lag=[1, 3], depth=[0, 2]))}, full={})
        days = ['2023-12-29','2024-01-02','2024-01-03','2024-01-04']
        profile = dict(cooldown=10)
        whole = B.select(cube, days, ['US.A','US.B'], fitted, 'pullback_pool', 'crossfit', profile)
        changed = cube.copy()
        changed[2:, :, :] = np.nan
        poisoned = deepcopy(fitted)
        poisoned['full'] = {'2024': 'test-year constants must never be used'}
        other = B.select(changed, days, ['US.A','US.B'], poisoned, 'pullback_pool', 'crossfit', profile)
        self.assertEqual(whole['0'], other['0'])
        self.assertEqual(whole['1'], other['1'])
        prefix = B.select(cube[:3], days[:3], ['US.A','US.B'], fitted, 'pullback_pool', 'crossfit', profile)
        self.assertEqual(prefix, {k:v for k,v in whole.items() if int(k)<2})


if __name__ == '__main__':
    unittest.main()
