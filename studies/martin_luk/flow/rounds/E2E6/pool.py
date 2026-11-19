"""Build the three registered daily watch pools from frozen prior-close inputs."""
from dataclasses import dataclass
from math import floor
from statistics import median

import numpy as np

from studies.martin_luk.flow.rounds.DK1.structure import completed_week_location, week_ends
from studies.martin_luk.flow.rounds.PF0 import features as pf0

BASE = 'R-idx'
ARMS = (BASE, 'P-q', 'P-cap', 'P-sector')
DIMENSIONS = ('adr20', 'turnover20', 'return_rank', 'week_location')
QUANTILES = (.1, .2, .5, .8, .9)
ETF_FILES = {name: pf0.INDEX_FILES[name] for name in pf0.ETF}


def strength_rank(prices, previous):
    ranks = []
    with np.errstate(divide='ignore', invalid='ignore'):
        for n in (60, 126):
            change = prices[previous] / prices[previous-n] - 1
            finite = np.isfinite(change)
            ordered = np.sort(change[finite])
            rank = np.full(change.shape, np.nan)
            if ordered.size:
                rank[finite] = np.searchsorted(ordered, change[finite], side='right') / ordered.size
            ranks.append(rank)
    return np.fmax(*ranks)


def values(panel, features, weeks, d):
    p = d-1
    return np.stack((features.adr[p], features.tv20[p], strength_rank(panel['close'], p), weeks[d]), axis=-1)


def center_cap(watch, values, codes, limits, cap):
    ids = np.flatnonzero(watch)
    if ids.size <= cap:
        return watch.copy()
    low, _, center, _, high = limits
    distance = np.abs((values[ids] - center)/(high-low)).sum(axis=1)
    distance[~np.isfinite(distance)] = np.inf
    keep = ids[np.lexsort((codes[ids], distance))[:cap]]
    result = np.zeros_like(watch)
    result[keep] = True
    return result


def sector_mask(watch, close, etfs, etf_states, previous):
    ids = np.flatnonzero(watch)
    result = np.zeros_like(watch)
    # Slice the window first so advanced indexing never copies the full stock history.
    recent = close[previous-60:previous+1, :][:, ids]
    with np.errstate(all='ignore'):
        phase, _ = pf0.etf_stage(recent, etfs[previous-60:previous+1],
                                 etf_states[:, previous-60:previous+1], 60)
    result[ids] = phase == 2
    return result


@dataclass
class Book:
    watch: dict
    signals: dict
    counts: dict

    def add(self, d, watch, choices):
        a, b = watch & choices['a'], watch & choices['ep']
        self.watch[d] = watch
        self.signals[d] = {int(j): channel for channel, flags in (('A', a), ('B', b))
                           for j in np.flatnonzero(flags)}
        main = int(np.count_nonzero(watch & choices['main']))
        self.counts[d] = dict(main=main, small=int(watch.sum())-main, a=int(a.sum()), b=int(b.sum()))

    def restrict(self, roster, is_main):
        watch = {d: row & roster for d, row in self.watch.items()}
        signals = {d: {j: channel for j, channel in row.items() if roster[j]} for d, row in self.signals.items()}
        return Book(watch, signals, {d: dict(main=int((row & is_main[d-1]).sum()),
                                             small=int((row & ~is_main[d-1]).sum()),
                                             a=sum(v == 'A' for v in signals[d].values()),
                                             b=sum(v == 'B' for v in signals[d].values()))
                                     for d, row in watch.items()})


def build_books(panel, features, context, stages, dates, limits):
    close = panel['close']
    codes, days = np.asarray(context['codes']), context['days']
    with np.errstate(all='ignore'):
        weeks = completed_week_location(close, panel['high'], panel['low'], week_ends(days))
    bars = {name: pf0.etf_bars(path, days) for name, path in ETF_FILES.items()}
    etfs = np.column_stack([bar['close'] for bar in bars.values()])
    etf_states = np.stack([pf0.states(pf0.stage(**bar)[0]) for bar in bars.values()])
    region = context['regime_cache']
    anchors = []
    for leg in context['snap']['legs']:
        d, j = leg['first'], context['ci'][leg['code']]
        row = values(panel, features, weeks, d)[j]
        size = int(features.eligible(panel, region, stages.market, d, limits)['watch'].sum())
        anchors.append(dict(segment=leg['key'], prior=days[d-1], base_size=size,
                            features=[float(x) if np.isfinite(x) else None for x in row]))
    fit = np.array([r['features'] for r in anchors], dtype=float)
    bounds = np.nanquantile(fit, QUANTILES, axis=0)
    assert np.isfinite(bounds).all() and np.all(bounds[-1] > bounds[0])
    cap = floor(median(r['base_size'] for r in anchors)+.5)
    assert cap > 0
    books = {arm: Book({}, {}, {}) for arm in ARMS}
    for d in dates:
        choices = features.eligible(panel, region, stages.market, d, limits)
        watch = choices['watch']
        row = values(panel, features, weeks, d)
        masks = (watch, watch & np.all((row >= bounds[1]) & (row <= bounds[3]), axis=1),
                 center_cap(watch, row, codes, bounds, cap),
                 sector_mask(watch, close, etfs, etf_states, d-1))
        for arm, mask in zip(ARMS, masks, strict=True):
            books[arm].add(d, mask, choices)
    for anchor, leg in zip(anchors, context['snap']['legs'], strict=True):
        anchor['in_pool'] = {arm: bool(book.watch[leg['first']][context['ci'][leg['code']]])
                             for arm, book in books.items()}
    fit_meta = dict(anchors=anchors, counts=np.isfinite(fit).sum(axis=0).tolist(),
                    quantiles=bounds.tolist(), cap=cap)
    return books, fit_meta
