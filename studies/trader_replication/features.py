"""Features every trader reads from the shared daily panel alone (no ETF, side file or trader directory)."""
from __future__ import annotations

import numpy as np

from studies.trader_screens import screens as S


def pool_index(F):
    """The existing pool equal-weight index, computed one row at a time."""
    def f():
        pool = F.rank_pool
        returns = np.zeros(len(F.c))
        with np.errstate(invalid='ignore', divide='ignore'):
            for t in range(1, len(F.c)):
                prev = F.c[t - 1]
                row = np.where(pool[t] & np.isfinite(prev), F.c[t] / prev - 1, np.nan)
                if np.any(~np.isnan(row)):
                    returns[t] = np.nanmean(row)
        return np.cumprod(1 + np.nan_to_num(returns))
    return F.get('pool_index', f)


def index_above(F, n):
    """Pool equal-weight index closing above its EMA(n), as of each day's close."""
    def f():
        idx = pool_index(F)[:, None]
        return (idx > S.ema(idx, n))[:, 0]
    return F.get(('index_above', n), f)
