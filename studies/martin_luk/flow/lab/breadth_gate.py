"""Daily leader and laggard counts for the selection-period breadth gate."""
import numpy as np

from .cache import prior_liquidity

MODES = ('BR-a', 'BR-b', 'BR-c')


def list_counts(panel):
    high, low, turnover = (panel[key] for key in ('high', 'low', 'turnover'))
    counts = np.zeros((len(high), 3), dtype=np.int64)
    for day in range(19, len(high)):
        highs, lows = high[day-19:day+1], low[day-19:day+1]
        prior_high, prior_low = highs[:-1].max(axis=0), lows[:-1].min(axis=0)
        eligible = (prior_liquidity(turnover, day+1, 65_000_000)
                    & np.isfinite(highs).all(axis=0) & np.isfinite(lows).all(axis=0)
                    & (lows.min(axis=0) > 0))
        counts[day] = (np.count_nonzero(eligible & (high[day] > prior_high)),
                       np.count_nonzero(eligible & (low[day] < prior_low)),
                       np.count_nonzero(eligible))
    return counts


def retreat_flags(counts):
    retreat = np.zeros(len(counts), dtype=bool)
    for day in range(48, len(counts)):
        recent = counts[day-9:day+1, :2].sum(axis=0)
        earlier = counts[day-29:day-19, :2].sum(axis=0)
        retreat[day] = recent[0] < earlier[0] and recent[1] > earlier[1]
    return retreat
