"""Build prior-night watch eligibility and two independent daily entry paths."""
from collections import defaultdict
from math import ceil, floor

import numpy as np


ARMS = ('E-a', 'E-b', 'E-c')


def bands(anchors, year=None):
    rows = [r for r in anchors if year is None or
            (r['day'].startswith(year) and r['key'].rsplit(':', 1)[-1].startswith(year))]
    a, b = np.quantile([r['adr'] for r in rows if r['adr'] is not None], [.1, .9])
    strength = [max(r['rank60'] or 0, r['rank126'] or 0) for r in rows
                if r['rank60'] is not None or r['rank126'] is not None]
    return dict(adr_low=floor(a * 100)/100, adr_high=ceil(b * 100)/100,
                strength=round(float(np.quantile(strength, .1))*20)/20, anchors=len(rows))


def strong(prices, previous, quantile):
    results = []
    for n in (60, 126):
        change = prices[previous]/prices[previous-n]-1
        valid = change[np.isfinite(change)]
        # Empirical percentiles use the same inclusive rank as the public-anchor calculation.
        results.append(change >= np.quantile(valid, quantile, method='inverted_cdf'))
    return results[0] | results[1]


class Features:
    def __init__(self, panel):
        o, h, l, c, v, turnover = (panel[k] for k in ('open', 'high', 'low', 'close', 'volume', 'turnover'))
        fast, slow = panel['e9'], panel['e21']
        shape = c.shape
        self.adr, self.atr, self.v20, self.tv20, self.v5, self.high20, self.cloc = [
            np.full(shape, np.nan, dtype=np.float32) for _ in range(7)]
        self.setup = np.zeros(shape, dtype=bool)
        self.recent_setup = np.zeros(shape, dtype=bool)
        with np.errstate(all='ignore'):
            for d in range(20, len(c)):
                rng = h[d-19:d+1].astype(float)/l[d-19:d+1]-1
                self.adr[d] = rng.mean(axis=0)
                self.atr[d] = (np.maximum(h[d-13:d+1], c[d-14:d]) -
                               np.minimum(l[d-13:d+1], c[d-14:d])).mean(axis=0)
                self.v20[d] = v[d-19:d+1].mean(axis=0, dtype=np.float64)
                self.tv20[d] = turnover[d-19:d+1].mean(axis=0, dtype=np.float64)
                self.v5[d] = v[d-4:d+1].mean(axis=0, dtype=np.float64)
                self.high20[d] = h[d-19:d+1].max(axis=0)
                self.cloc[d] = np.divide(c[d]-l[d], h[d]-l[d], where=h[d] > l[d],
                                         out=np.full(h.shape[1], np.nan, dtype=np.float32))
                inside = (h[d] <= h[d-1]) & (l[d] >= l[d-1])
                touch = ((l[d] <= fast[d]) & (c[d] >= fast[d])) | ((l[d] <= slow[d]) & (c[d] >= slow[d]))
                quiet = (rng[-1] <= .8*self.adr[d-1]) & (v[d] <= .8*self.v20[d-1])
                self.setup[d] = inside | touch | quiet
                self.recent_setup[d] = np.any(self.setup[d-4:d+1], axis=0)

    def eligible(self, panel, region, market, d, limits):
        o, h, l, c, v, fast = (panel[k] for k in ('open', 'high', 'low', 'close', 'volume', 'e9'))
        p = d-1
        adr, v20, tv = self.adr[p], self.v20[p], self.tv20[p]
        with np.errstate(all='ignore'):
            stock = region.stock_score[p]
            theme = region.theme_score[p]
            active = (self.v5[p] >= 1.2*v20) & (v20 > 0) & ((stock >= -.5) | (theme >= -.5))
            strong_stock = strong(c, p, limits['strength'])
            watch = (tv >= 30_000_000) & (adr >= limits['adr_low']) & (adr <= limits['adr_high']) & (
                active | strong_stock)
            valid = np.isfinite(o[d]+h[d]+l[d]+c[d]+v[d]+c[p]) & (o[d] > 0) & (l[d] > 0) & (
                c[d] >= l[d]) & (h[d] >= c[d]) & (c[p] > 0)
            extension = (c[p]/fast[p]-1)/adr
            near = (extension >= -.8) & (extension <= .6)
            ep = ((o[d]-c[p]) >= 1.5*self.atr[p]) & (v[d] >= 1.5*v20) & (v20 > 0) & (
                self.cloc[d] >= (.75 if market[p] == 0 else .7)) & (self.atr[p] > 0) & valid
            a = near & self.recent_setup[p] & (h[d] > h[p]) & (
                self.cloc[d] >= (.75 if market[p] == 0 else .6)) & valid
        return dict(watch=watch, near=near, shape=self.recent_setup[p], strong=strong_stock, active=active,
                    main=tv >= 100_000_000, a=a & ~ep, ep=ep, valid=valid, extension=extension)


def build_book(panel, features, stages, regime, indices, limits, hints=None, roster=None):
    book, counts = {}, {}
    for d in indices:
        choices = features.eligible(panel, regime, stages.market, d, limits)
        watch = choices['watch'].copy()
        if roster is not None:
            watch &= roster
        a, b = watch & choices['a'], watch & choices['ep']
        if hints is not None:
            given = np.zeros_like(watch)
            given[list(hints.get(d, ()))] = True
            given &= choices['valid']
            a, b = given & ~choices['ep'], given & choices['ep']
        signals = {int(j): 'A' for j in np.flatnonzero(a)}
        signals.update((int(j), 'B') for j in np.flatnonzero(b))
        book[d] = signals
        counts[d] = dict(main=int(np.count_nonzero(watch & choices['main'])),
                         small=int(np.count_nonzero(watch & ~choices['main'])),
                         a=int(a.sum()), b=int(b.sum()))
    return book, counts


def orders(panel, features, book, logits, arm, delayed, mask, supply, details):
    days, codes = panel['days'], panel['codes']
    op, close, low = (panel[k] for k in ('open', 'close', 'low'))

    def provide(d, _, positions, trades):
        signal = d-1 if delayed else d
        signals = book.get(signal, {})
        proposed = []
        for j, channel in signals.items():
            if channel == 'B' and arm == 'E-c' or (mask is not None and mask[signal, j]):
                continue
            stop = float(low[signal, j])
            if channel == 'B':
                stop = min(stop, float(close[signal, j])-1.5*float(features.atr[signal-1, j]))
            elif arm == 'E-b':
                stop = min(stop, float(low[signal-1, j]))
            price = float(op[d, j] if delayed else close[d, j])
            if not np.isfinite(price) or not 0 < stop < price:
                continue
            proposed.append((j, channel, price, stop))
        open_room = min(5, 15-len(positions))
        contenders = sum(j not in positions for j, *_ in proposed)
        competition = contenders > open_room
        if competition:
            proposed.sort(key=lambda item: (-logits[signal, item[0]]
                         if np.isfinite(logits[signal, item[0]]) else np.inf, str(codes[item[0]])))
        else:
            proposed.sort(key=lambda item: str(codes[item[0]]))
        if details is not None:
            details[d] = dict(competition=competition, contenders=contenders, room=open_room)
        supply[d] = {j: (signal, channel) for j, channel, *_ in proposed}
        return [((rank,), j, 1, price, stop, 'daily_signal_open' if delayed else channel, None, None, .30)
                for rank, (j, channel, price, stop) in enumerate(proposed)]

    return provide
