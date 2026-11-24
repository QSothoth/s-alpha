"""screens.rolling max / min (van Herk / Gil-Werman blocks) equals the lag-by-lag loop bit for bit: NaN, +-Inf,
signed zeros, n = 1 / len / > len, float32 input and random panels with gaps."""
from __future__ import annotations

import unittest
import unittest.mock

import numpy as np

from studies.trader_screens import screens as S


def loop(x, n, how):
    out = np.full(x.shape, np.nan)
    if len(x) < n:
        return out
    return S._rolling_extreme_loop(x, n, how, out)


class RollingExtremes(unittest.TestCase):
    def same(self, x, n):
        for how in ('max', 'min'):
            got, want = S.rolling(x, n, how), loop(x, n, how)
            self.assertEqual(got.dtype, want.dtype)
            self.assertTrue(np.array_equal(got, want, equal_nan=True), (how, n))
            self.assertTrue(np.array_equal(np.signbit(got), np.signbit(want)), (how, n, 'sign'))

    def test_random_panels_with_gaps(self):
        rng = np.random.default_rng(3)
        for T, M in ((1, 3), (7, 5), (60, 40), (257, 33)):
            x = rng.normal(100, 20, (T, M))
            x[rng.random((T, M)) < .07] = np.nan
            x[:, 0] = np.nan                                   # an empty column
            for n in sorted({1, 2, 3, 5, 10, 20, max(1, T // 2), T, T + 1, 252}):
                self.same(x, n)
                self.same(x.astype(np.float32), n)

    def test_infinities_and_ties(self):
        x = np.array([[1., np.inf, -np.inf, 5.], [1., 2., -np.inf, 5.], [np.inf, np.nan, 3., 5.],
                      [-np.inf, 4., 3., 5.], [2., np.inf, -np.inf, 5.], [2., -np.inf, np.inf, 5.]])
        for n in range(1, 8):
            self.same(x, n)

    def test_signed_zeros_keep_the_latest_rows_sign(self):
        x = np.array([[-0., 0., 1.], [0., -0., -1.], [-0., -0., 0.], [0., 0., -0.], [-0., 1., 0.]])
        for n in range(1, 7):
            self.same(x, n)
        rng = np.random.default_rng(5)
        z = rng.choice([-0., 0., 1., -1., np.nan], size=(50, 12))
        for n in (1, 2, 3, 7, 50, 51):
            self.same(z, n)

    def test_one_dimensional_and_boolean_inputs(self):
        x = np.array([3., np.nan, 1., 4., 1., 5., 9., 2.])
        for n in range(1, 10):
            self.same(x, n)
        b = np.random.default_rng(1).random((30, 4)) < .5
        for n in (1, 3, 30):
            self.same(b, n)


if __name__ == '__main__':
    unittest.main()


class ColumnBlocks(unittest.TestCase):
    """A wide panel is computed COLUMN_BLOCK columns at a time (P5 memory): the same bytes as one pass."""

    def test_signed_zero_ties_across_column_512(self):
        x = np.ones((16, 513))
        x[:, [0, 1, 512]] = 0.
        x[15, 512] = -0.
        for n in (3, 16):
            for how in ('max', 'min'):
                with self.subTest(window=n, extreme=how):
                    with unittest.mock.patch.object(S, 'COLUMN_BLOCK', x.shape[1]):
                        whole = S.rolling(x, n, how)
                    blocks = S.rolling(x, n, how)
                    np.testing.assert_array_equal(np.signbit(blocks), np.signbit(whole))
                    self.assertEqual(blocks.tobytes(), whole.tobytes())

    def test_blocks_equal_one_pass(self):
        rng = np.random.default_rng(5)
        x = rng.normal(0, 1, (120, 37))
        x[rng.random(x.shape) < .08] = np.nan
        x[3:7, 4], x[9, 11], x[2, 30] = 0.0, -0.0, np.inf
        for how in ('mean', 'max', 'min'):
            for n in (1, 3, 20, 100, 130):
                with unittest.mock.patch.object(S, 'COLUMN_BLOCK', 10 ** 9):
                    whole = S.rolling(x, n, how)
                with unittest.mock.patch.object(S, 'COLUMN_BLOCK', 8):
                    blocks = S.rolling(x, n, how)
                self.assertEqual(whole.tobytes(), blocks.tobytes(), (how, n))
                self.assertEqual(whole.dtype, blocks.dtype)
