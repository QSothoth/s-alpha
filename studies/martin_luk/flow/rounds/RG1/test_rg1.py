from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import SkipTest, TestCase

import numpy as np

from . import lights, run


class RegimeTest(TestCase):
    def test_preclose_boundaries(self):
        self.assertEqual(lights.color(2, .39), 'red')
        self.assertEqual(lights.color(2, .40), 'yellow')
        self.assertEqual(lights.color(0, .60), 'green')
        self.assertEqual(lights.color(1, .90), 'yellow')
        self.assertEqual(lights.limits('G-2', 'yellow', 5, 1.8), (2, .9))
        self.assertEqual(lights.limits('G-3s', 'yellow', 5, 1.8), (5, .9))
        self.assertEqual(lights.limits('G-3s', 'red', 2, 1.), (0, .5))
        days = ['2025-01-02', '2025-01-03', '2025-01-06']
        close = np.array([[10., 20.], [10., 25.], [90., 9.]])
        below = {'QQQ': [False, True, True], 'IWM': [True, False, True]}
        expected = dict(lights.market_rows(days, close, below, [2]))[2]
        self.assertEqual(expected['cutoff'], days[1])
        self.assertEqual(expected['breadth'], .5)
        close[-1] = np.nan
        below['IWM'][-1] = False
        self.assertEqual(dict(lights.market_rows(days, close, below, [2]))[2], expected)

    def test_peer_match_uses_only_the_completed_window(self):
        increments = np.resize(np.array([.01, -.02, .03]), 62)
        benchmark = np.exp(np.cumsum(increments))[:, None]
        close = np.column_stack((10 * benchmark[:, 0], np.full(62, np.nan)))
        phases = np.zeros((1, 62))
        stages, matched = lights.peer_tags(close, [0, 1], benchmark, phases, 60)
        np.testing.assert_array_equal(matched, [0, -1])
        np.testing.assert_array_equal(stages, [0, np.nan])
        close[-1] = 200
        benchmark[-1] = 10
        phases[0, -1] = 2
        current = lights.peer_tags(close, [0, 1], benchmark, phases, 60)
        for actual, expected in zip(current, (stages, matched), strict=True):
            np.testing.assert_array_equal(actual, expected)

    def test_selection_guard_and_prefix(self):
        with self.assertRaisesRegex(SkipTest, 'selection-only guard'):
            run.vr.kn4.ROOT.parents[2].joinpath('notes/trades.csv').open()
        with TemporaryDirectory() as directory:
            for header, reader in ((b'time_key', run.vr.index_prefix), (b'date', run.peer_prefix)):
                path = Path(directory)/f'{header.decode()}.csv'
                selected = header + b',close,high,low\n2025-12-30,2,3,1\n2025-12-31,3,4,2\n'
                path.write_bytes(selected + b'2026-01-02,\xff,\xff,\xff\n')
                _, rows, end = reader(path)
                self.assertEqual(tuple(rows), ('2025-12-30', '2025-12-31'))
                self.assertEqual(end, len(selected))
