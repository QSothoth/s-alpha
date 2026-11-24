"""Daily measures shared by the v5 stock studies: a lag, NaN-strict rolling mean / min (an inf counts as missing),
and Bars, the per-row measures of a watch list on the float32 panel (adr, 20-day volume and turnover, the 20-day
high, close location, the inside / EMA-touch / quiet setup days).  Moved unchanged from studies/martin_luk
(P5 batch A): every value is the same.
"""
from __future__ import annotations

import numpy as np

from . import study


def lag(x, n=1):
    return study.lag(x, n)


def _rolling_mean(x, n):
    out = np.full(x.shape, np.nan, dtype=float)
    if len(x) < n:
        return out
    v = np.where(np.isfinite(x), x, 0.0)
    c = np.vstack([np.zeros((1, x.shape[1])), np.cumsum(v, axis=0)])
    k = np.vstack([np.zeros((1, x.shape[1])), np.cumsum(np.isfinite(x), axis=0)])
    s, m = c[n:] - c[:-n], k[n:] - k[:-n]
    out[n - 1:] = np.where(m == n, s / np.maximum(m, 1), np.nan)
    return out


def _rolling_min(x, n):
    out = np.full(x.shape, np.nan, dtype=float)
    if len(x) < n:
        return out
    acc = x[n - 1:].astype(float).copy()
    bad = ~np.isfinite(acc)
    for k in range(1, n):
        part = x[n - 1 - k:len(x) - k]
        bad |= ~np.isfinite(part)
        acc = np.fmin(acc, part)
    out[n - 1:] = np.where(bad, np.nan, acc)
    return out


class Bars:
    """His daily measures on the float32 panel, each row from bars through that row (E2E1 Features)."""

    def __init__(self, A):
        F = A['F']
        h, l, c, v, t = (np.asarray(x, np.float32) for x in (F.h, F.l, F.c, F.v, F.turnover))
        self.c, self.h, self.l, self.turnover = c, h, l, t
        fast, slow = F.ema(9), F.ema(21)
        shape = c.shape
        self.adr, self.v20, self.tv20, self.v5, self.high20, self.cloc = (
            np.full(shape, np.nan, np.float32) for _ in range(6))
        self.setup = np.zeros(shape, bool)
        self.recent = np.zeros(shape, bool)
        with np.errstate(all='ignore'):
            for d in range(20, len(c)):
                span = h[d-19:d+1].astype(float) / l[d-19:d+1] - 1
                self.adr[d] = span.mean(axis=0)
                self.v20[d] = v[d-19:d+1].mean(axis=0, dtype=np.float64)
                self.tv20[d] = t[d-19:d+1].mean(axis=0, dtype=np.float64)
                self.v5[d] = v[d-4:d+1].mean(axis=0, dtype=np.float64)
                self.high20[d] = h[d-19:d+1].max(axis=0)
                self.cloc[d] = np.divide(c[d] - l[d], h[d] - l[d], where=h[d] > l[d],
                                         out=np.full(shape[1], np.nan, np.float32))
                inside = (h[d] <= h[d-1]) & (l[d] >= l[d-1])
                touch = ((l[d] <= fast[d]) & (c[d] >= fast[d])) | ((l[d] <= slow[d]) & (c[d] >= slow[d]))
                quiet = (span[-1] <= .8 * self.adr[d-1]) & (v[d] <= .8 * self.v20[d-1])
                self.setup[d] = inside | touch | quiet
                self.recent[d] = self.setup[d-4:d+1].any(axis=0)
        self.v, self.fast = v, fast

    def liquid(self, d, floor):
        """The 20 sessions before d all traded and averaged at least floor (the night before d)."""
        window = self.turnover[d-20:d]
        return np.isfinite(window).all(axis=0) & (window.mean(axis=0, dtype=np.float64) >= floor)

    def strong(self, p, quantile):
        out = np.zeros(self.c.shape[1], bool)
        with np.errstate(all='ignore'):
            for n in (60, 126):
                change = self.c[p] / self.c[p-n] - 1
                valid = change[np.isfinite(change)]
                if len(valid):
                    out |= change >= np.quantile(valid, quantile, method='inverted_cdf')
        return out

    def trims(self, volume=3., extension=3.):
        """(climax, extended) at each close, as his E2E5 trims read them."""
        climax, extended = np.zeros(self.c.shape, bool), np.zeros(self.c.shape, bool)
        with np.errstate(all='ignore'):
            for d in range(1, len(self.c)):
                climax[d] = ((self.v[d] >= volume * self.v20[d-1]) & (self.h[d] > self.high20[d-1])
                             & (self.cloc[d] <= .4))
                extended[d] = self.c[d] >= self.fast[d] * (1 + extension * self.adr[d])
        return climax, extended
