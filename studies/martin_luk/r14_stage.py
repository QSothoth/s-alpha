"""Causal three-level sizing inputs for the R14 research candidates."""
from collections import OrderedDict

import numpy as np

from studies.martin_luk import stage_profile
def acceleration(A, panel, book):
    days = list(map(str, A['days']))
    n, width = A['close'].shape
    result = np.zeros((n, width), dtype=bool)
    ema50 = np.full((n, width), np.nan)
    from studies.trader_screens import screens
    for start in range(0, width, 64):
        sl = slice(start, start + 64)
        ema50[:, sl] = screens.ema(A['close'][:, sl], 50)
    rising = (A['close'] >= A['e21']) & (A['e21'] >= ema50)

    def valid_adr(t, columns):
        with np.errstate(all='ignore'):
            ranges = A['high'][t-19:t+1, columns] / A['low'][t-19:t+1, columns] - 1
        valid = np.isfinite(ranges)
        return (valid.sum(axis=0) >= 15) & (np.where(valid, ranges, 0).sum(axis=0) > 0)
    pools = OrderedDict()
    for d, orders in enumerate(book):
        t = d-1
        if t < 200 or A['e8_scale'][d] != 1:
            continue
        candidates = {e[1] for e in orders if e[2] > 0 and rising[t, e[1]]}
        candidates = {j for j in candidates if valid_adr(t, np.array([j]))[0]}
        if not candidates:
            continue
        a, b = stage_profile.completed_week(days, t)
        if b is None or b < 21:
            continue
        if t not in pools:
            with np.errstate(all='ignore'):
                dollar = panel['close'][b] * panel['volume'][a:b+1].sum(axis=0)
                gain = panel['close'][b] / panel['close'][b-21]
                mask = (dollar > 3e8) & np.isfinite(gain) & np.isfinite(panel['close'][t]) & (panel['close'][t] > 0)
            pools[t] = np.flatnonzero(mask)
            if len(pools) > 2:
                pools.popitem(last=False)
        for j in candidates:
            members = pools[t][pools[t] != j]
            if len(members) < stage_profile.PEER['minimum']:
                continue
            close = np.asarray(panel['close'][t-200:t+1, members], dtype=float)
            own = np.asarray(panel['close'][t-60:t+1, j], dtype=float)
            if not np.all(np.isfinite(own) & (own > 0)):
                continue
            valid = np.all(np.isfinite(close) & (close > 0), axis=0)
            for field in ('open', 'high', 'low', 'volume', 'turnover'):
                valid &= np.all(np.isfinite(panel[field][t-200:t+1, members]), axis=0)
            members, close = members[valid], close[:, valid]
            if not len(members):
                continue
            returns = close[-60:] / close[-61:-1] - 1
            own = own[1:] / own[:-1] - 1
            centered, own = returns-returns.mean(axis=0), own-own.mean()
            denominator = np.sqrt(np.sum(centered*centered, axis=0)*np.sum(own*own))
            corr = np.divide(own @ centered, denominator, out=np.full(len(members), np.nan), where=denominator > 0)
            members = members[corr >= stage_profile.PEER['correlation']]
            if len(members) >= stage_profile.PEER['minimum']:
                result[d, j] = np.count_nonzero(rising[t, members] & valid_adr(t, members)) > len(members)/2
    return result
