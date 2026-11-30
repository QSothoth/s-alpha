import unittest

import numpy as np

from studies.trader_replication import stage, standard_indicators


def series(length=270):
    t = np.arange(length, dtype=float)
    close = 30 + t / 20 + np.sin(t / 7)
    return {'o': close * .995, 'h': close * 1.02, 'l': close * .98, 'c': close,
            'v': np.full(length, 1000.), 't': close * 1000}


class StageTests(unittest.TestCase):
    def test_calendar_state_distribution_counts_missing_and_shares(self):
        result = stage.state_distribution(iter(['up', None, 'down', 'up']), ('up', 'down'))
        self.assertEqual((result['n'], result['available'], result['missing']), (4, 3, 1))
        self.assertEqual(result['stages']['up'], {'count': 2, 'share': 2/3})
        self.assertIsNone(stage.state_distribution([None], ('up',))['stages']['up']['share'])
        with self.assertRaisesRegex(ValueError, 'unknown state'):
            stage.state_distribution(['other'], ('up',))

    def test_snapshot_and_standard_library_match_at_cutoff(self):
        data = series()
        benchmark = np.linspace(100, 120, len(data['c']))
        actual = standard_indicators.snapshot(data, benchmark, 220)
        before = {key: values[:221] for key, values in data.items()}
        expected = standard_indicators.per_stock(before, benchmark[:221], names=standard_indicators.DEFAULT_NAMES)
        for name, value in actual.items():
            self.assertAlmostEqual(value, expected[name][-1])
        changed = {key: values.copy() for key, values in data.items()}
        for values in changed.values():
            values[221:] *= 100
        self.assertEqual(actual, standard_indicators.snapshot(changed, benchmark, 220))
        self.assertEqual(actual, standard_indicators.snapshot(before, benchmark[:221], 220))

    def test_peers_use_only_pool_and_past(self):
        data = series(270)
        panel = {field: np.column_stack([data[key] * scale for scale in (1., 1.1, .9, 1.2, 1.3)])
                 for field, key in (('open', 'o'), ('high', 'h'), ('low', 'l'), ('close', 'c'),
                                    ('volume', 'v'), ('turnover', 't'))}
        options = {'correlation': .5, 'lookback': 60, 'history': 200, 'minimum': 3}
        basket, count = stage.peer_basket(panel, 240, 0, [0, 1, 2, 3], **options)
        self.assertEqual(count, 3)
        self.assertEqual(len(basket['c']), 201)
        altered = {key: value.copy() for key, value in panel.items()}
        for value in altered.values():
            value[241:] *= 100
            value[:, 4] *= 100
        again, count_again = stage.peer_basket(altered, 240, 0, [0, 1, 2, 3], **options)
        self.assertEqual(count_again, count)
        np.testing.assert_allclose(again['c'], basket['c'])
        short = {key: value[:241] for key, value in panel.items()}
        truncated, _ = stage.peer_basket(short, 240, 0, [0, 1, 2, 3], **options)
        np.testing.assert_allclose(truncated['c'], basket['c'])
        self.assertIsNone(stage.peer_basket(panel, 240, 0, [0, 1, 2], **options)[0])

    def test_any_explicit_basket_uses_only_its_members_and_cutoff(self):
        close = np.array([[10., 20., 100.], [11., 24., 900.], [12.1, 24., 5.], [999., 999., 1.]])
        panel = {name: close.copy() for name in ('open', 'high', 'low', 'close')}
        panel.update({name: np.ones_like(close) for name in ('volume', 'turnover')})
        actual = stage.basket(panel, 2, [0, 1], history=2)
        np.testing.assert_allclose(actual['c'], [100., 115., 120.75])
        truncated = {name: values[:3, :2] for name, values in panel.items()}
        for name, values in stage.basket(truncated, 2, [0, 1], history=2).items():
            np.testing.assert_allclose(values, actual[name])
        panel['volume'][1, 1] = np.nan
        self.assertIsNone(stage.basket(panel, 2, [0, 1], history=2))
        with self.assertRaisesRegex(ValueError, 'distinct'):
            stage.basket(panel, 2, [0, 0], history=2)

    def test_other_standard_indicators_are_available_without_a_fixed_stage_list(self):
        data = series()
        benchmark = {'c': np.full(len(data['c']), 100.)}
        actual = standard_indicators.snapshot(data, benchmark, 220, names=('cmf20',))
        expected = standard_indicators.per_stock({k: v[:221] for k, v in data.items()},
                                                 benchmark['c'][:221])['cmf20'][-1]
        self.assertAlmostEqual(actual['cmf20'], expected)


if __name__ == '__main__':
    unittest.main()
