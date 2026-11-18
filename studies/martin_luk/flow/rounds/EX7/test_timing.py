import unittest

import numpy as np

from .signals import Measurements, admission_filter, pf0, stock_features


class PriorCloseTest(unittest.TestCase):
    def test_stock_features_match_prefix_with_different_entry_bar(self):
        close = np.linspace(10, 20, 253)
        high, low = close + .5, close - .5
        before = stock_features(close[:-1], high[:-1], low[:-1])
        close[-1], high[-1], low[-1] = 100, 110, 1
        after = stock_features(close, high, low)
        for key, values in before.items():
            np.testing.assert_equal(values[-1], after[key][-2])

    def test_all_order_phases_use_previous_session_and_keep_shorts(self):
        panel = {'days': ['2024-01-04', '2024-01-05', '2024-01-08'], 'codes': ['US.X']}
        seen, blocked = [], []
        gate = admission_filter(lambda d, orders, positions, trades: orders, panel,
            lambda prior, code, kind: seen.append((prior, code, kind)) or prior != 1, blocked)
        for kind in ('js1_pending', 'js1_close', 'daily_signal_open_retry'):
            long = (0, 0, 1, 20, 19, kind)
            short = (1, 0, -1, 20, 21, 's_r036_close')
            self.assertEqual(gate(2, [long, short], {}, []), [short])
            self.assertEqual(gate(1, [long], {}, []), [long])
        self.assertEqual([item[0] for item in seen], [1, 0] * 3)
        self.assertTrue(all(item['cutoff'] == '2024-01-05' for item in blocked))

    def test_filter_does_not_change_order_sequence(self):
        panel = {'days': ['2024-01-04', '2024-01-05'], 'codes': ['US.X', 'US.Y']}
        orders = [(2, 0, 1, 20, 19, 'js1_pending'), (0, 1, 1, 20, 19, 'js1_close')]
        gate = admission_filter(lambda d, entries, positions, trades: entries, panel,
                                lambda prior, code, kind: code == 'US.Y', [])
        self.assertEqual(gate(1, orders, {}, []), orders[1:])

    def test_market_and_etf_stage_match_truncated_history(self):
        rng = np.random.default_rng(2)
        close = 10 * np.exp(np.cumsum(rng.normal(0, .02, 80)))
        benchmark = {}
        for key in ('QQQ', 'SPY', *pf0.ETF):
            prices = close.copy() if key in ('QQQ', 'SMH') else (
                10 * np.exp(np.cumsum(rng.normal(0, .02, len(close)))))
            benchmark[key] = dict(close=prices, high=prices * 1.01, low=prices * .99)
        prefix = Measurements(range(79), {key: {field: a[:-1] for field, a in bars.items()}
                                          for key, bars in benchmark.items()})
        for bars in benchmark.values():
            bars['close'][-1], bars['high'][-1], bars['low'][-1] = 100., 110., 1.
        full = Measurements(range(80), benchmark)
        for key in full.market:
            np.testing.assert_equal(full.market[key][-2], prefix.market[key][-1])
        state, sector = full.sector(close[:, None], 78)
        expected, expected_sector = prefix.sector(close[:-1, None], 78)
        np.testing.assert_equal(state, expected)
        np.testing.assert_equal(sector, expected_sector)
        self.assertEqual(int(sector[0]), pf0.ETF.index('SMH'))
