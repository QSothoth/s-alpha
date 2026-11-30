"""Completed-day price and equity signals. This module has no segment inputs."""

from bisect import bisect_right
from calendar import monthrange
from datetime import date

import numpy as np

BASE = 'R-idx'
CANDIDATES = ('T-V', 'T-E', 'T-D')
VOLUME_EXIT = 'top_volume'
EXTENSION_TRIM = 'top_extension_trim'
EXTENSION_EXIT = 'top_extension_ema9'
DRAWDOWN_EXIT = 'top_drawdown_ema9'
SALE_REASONS = {VOLUME_EXIT, EXTENSION_TRIM, EXTENSION_EXIT, DRAWDOWN_EXIT}


def price_signals(panel, atr, start):
    """Compute two boolean arrays, one date at a time."""
    close, fast, slow, turnover = (panel[k] for k in ('close', 'e9', 'e21', 'turnover'))
    volume, extension = (np.zeros(close.shape, dtype=bool) for _ in range(2))
    with np.errstate(invalid='ignore'):
        for d in range(start, len(close)):
            valid = np.isfinite(close[d]) & (close[d] > 0) & np.isfinite(atr[d]) & (atr[d] > 0)
            extension[d] = valid & np.isfinite(fast[d]) & (close[d] - fast[d] >= 3 * atr[d])
            if d >= 49:
                history = turnover[d-49:d]
                current = turnover[d]
                volume[d] = (valid & np.isfinite(slow[d]) & (close[d] - slow[d] >= 3 * atr[d])
                             & np.isfinite(current) & np.isfinite(history).all(axis=0)
                             & (history.min(axis=0) > 0) & (current > history.max(axis=0)))
    return volume, extension


def three_months_before(day):
    current = date.fromisoformat(day)
    year, month = divmod(current.year * 12 + current.month - 4, 12)
    month += 1
    return date(year, month, min(current.day, monthrange(year, month)[1])).isoformat()


class Drawdown:
    def __init__(self, days):
        self.peak = 1.
        self.references = [None] + [
            bisect_right(days, three_months_before(day), hi=i+1)-1
            for i, day in enumerate(days[:-1])
        ]

    def close(self, curve):
        """The new close sets drawdown. The lookback return ends at the prior close."""
        current = float(curve[-1])
        self.peak = max(current, self.peak)
        drawdown = 1 - current / self.peak
        reference = self.references[len(curve)-1]
        trailing = None if reference is None or reference < 0 or curve[reference] <= 0 else (
            float(curve[-2]) / curve[reference] - 1)
        active = trailing is not None and current <= .85*self.peak and curve[-2] >= 1.5*curve[reference]
        return bool(active), drawdown, trailing
