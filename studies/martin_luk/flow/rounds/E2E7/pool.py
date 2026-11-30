"""Measure the registered pools without creating any account."""
from statistics import fmean

import numpy as np

from studies.martin_luk.flow.rounds.E2E6.pool import (
    BASE, Book, center_cap, completed_week_location, strength_rank, week_ends,
)

FLOOR = 70_000_000
MIN_SEGMENTS = 22
PLANS = (('C1', 'C1-P65'), ('C2', 'C2-N100'), ('C3', 'C3-soft'))


def clean(adr, turnover, rank, low, high, percentile):
    return (adr >= low) & (adr <= high) & (turnover >= FLOOR) & (rank >= percentile)


def coverage(book, legs, days, columns):
    rows = []
    for leg in legs:
        first, peak, code = (leg[k] for k in ('first', 'peak', 'code'))
        j = columns[code]
        middle = (first+peak)//2
        eligible = [d for d in range(first, middle+1) if book.watch[d][j]]
        signals = [days[d] for d in eligible if j in book.signals[d]]
        rows.append(dict(segment=leg['key'], anchor=days[first], midpoint=days[middle],
                         first_in_pool=days[eligible[0]] if eligible else None,
                         pool_days=len(eligible), signals=signals))
    return rows


def snapshot(book, legs, days, columns):
    segments = coverage(book, legs, days, columns)
    annual = {}
    for year in ('2024', '2025'):
        daily = [r for d, r in book.counts.items() if days[d].startswith(year)]
        own = [r for r in segments if r['anchor'].startswith(year)]
        annual[year] = dict(
            pool=fmean(r['main']+r['small'] for r in daily),
            signals=fmean(r['a']+r['b'] for r in daily),
            anchor=sum(r['anchor'] == r['first_in_pool'] for r in own),
            early=sum(r['first_in_pool'] is not None for r in own),
            signaled=sum(bool(r['signals']) for r in own),
        )
    return dict(early=sum(r['early'] for r in annual.values()), annual=annual, segments=segments)


def build(panel, features, context, stages, dates, limits):
    days, columns = context['days'], context['ci']
    legs = context['snap']['legs']
    codes = np.asarray(context['codes'])
    region = context['regime_cache']
    close = panel['close']
    with np.errstate(all='ignore'):
        weeks = completed_week_location(close, panel['high'], panel['low'], week_ends(days))
    strong_peers = region.theme_score[:-1] > .5
    points = {d: np.stack((features.adr[d-1], strength_rank(close, d-1), weeks[d]), axis=-1)
              for d in dates}
    anchors = np.array([points[g['first']][columns[g['code']]] for g in legs])
    bounds = np.nanquantile(anchors, [.1, .2, .5, .8, .9], axis=0)
    assert np.isfinite(bounds).all() and np.all(bounds[-1] > bounds[0])

    flags = {d: features.eligible(panel, region, stages.market, d, limits) for d in dates}
    single = {d: dict(a=flag['a'], ep=flag['ep'], main=True) for d, flag in flags.items()}
    books, metrics, chosen = {}, {}, {}

    def evaluate(label, masks, choices=single):
        book = Book({}, {}, {})
        for d, watch in masks:
            book.add(d, watch, choices[d])
        metrics[label] = snapshot(book, legs, days, columns)
        books[label] = book
        return metrics[label]['early'] >= MIN_SEGMENTS

    def select(primary, fallback, masks):
        for label, argument in (primary, fallback):
            passed = evaluate(label, ((d, masks(d, argument)) for d in dates))
            if passed:
                chosen[primary[0]] = label
                return label
        return fallback[0]

    evaluate(BASE, ((d, f['watch']) for d, f in flags.items()), flags)
    first = select(('C1', .70), ('C1-P65', .65), lambda d, q: clean(
        points[d][:, 0], features.tv20[d-1], points[d][:, 1], limits['adr_low'], limits['adr_high'], q))
    second = select(('C2', 80), ('C2-N100', 100), lambda d, n: center_cap(
        books[first].watch[d], points[d], codes, bounds, n))
    select(('C3', True), ('C3-soft', False), lambda d, hard: (
        books[second].watch[d] & strong_peers[d-1] if hard else books[second].watch[d]))
    return books, dict(chosen=chosen, measured=metrics, inherited={'C2': first, 'C3': second},
                       quantiles=bounds.tolist(), valid_anchors=np.isfinite(anchors).sum(axis=0).tolist()), strong_peers
