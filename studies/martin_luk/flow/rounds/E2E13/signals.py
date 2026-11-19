"""Explain the frozen A conjunction and apply its registered one-sided changes."""
from collections import defaultdict
from math import ceil, floor, isfinite

import numpy as np

from studies.martin_luk.flow.rounds.E2E6.pool import Book, strength_rank

CONDITIONS = ('ema9', 'setup', 'pdh', 'cloc', 'watch', 'other')
BASE, PRIOR = 'E8-c', 'K-pre'
ARMS = (BASE, 'W1', 'W2', 'W3', PRIOR)


def day_inputs(panel, features, stages, region, d, limits):
    p = d - 1
    flags = features.eligible(panel, region, stages.market, d, limits)
    c, h, low, op = (panel[k] for k in ('close', 'high', 'low', 'open'))
    cloc_min = .75 if stages.market[p] == 0 else .6
    with np.errstate(all='ignore'):
        pdh_gap = h[d].astype(float) / h[p] - 1
        a_price = flags['valid'] & (c[d] > low[d])
        b_floor = np.minimum(low[d], c[d].astype(float) - 1.5 * features.atr[p].astype(float))
        b_price = (b_floor > 0) & (c[d] > b_floor)
    checks = dict(ema9=flags['near'], setup=flags['shape'], pdh=h[d] > h[p],
                  cloc=features.cloc[d] >= cloc_min, watch=flags['watch'], other=a_price)
    # No completed candle fields enter the pending order or its trigger.
    prior = flags['watch'] & flags['near'] & flags['shape'] & (low[p] > 0) & (h[p] > low[p])
    prior_fill = prior & np.isfinite(op[d]) & (op[d] > 0) & (h[d] > h[p])
    return flags, checks, pdh_gap, cloc_min, b_price, prior, prior_fill


def channels(flags, checks):
    a = np.logical_and.reduce(tuple(v for k, v in checks.items() if k != 'other'))
    a &= flags['valid'] & ~flags['ep']
    b = flags['ep'] & flags['watch']
    return a, b


def observation(d, j, panel, features, stages, region, inputs, limits):
    flags, checks, gap, threshold, b_price, _, prior_fill = inputs
    p = d - 1
    c, h, low, v, e9, e21 = (panel[k][:, j] for k in ('close', 'high', 'low', 'volume', 'e9', 'e21'))
    previous = []
    with np.errstate(all='ignore'):
        for k in range(p-4, p+1):
            quiet_range = (float(h[k])/low[k]-1) / features.adr[k-1, j]
            quiet_vol = float(v[k])/features.v20[k-1, j]
            previous.append(dict(touch9=bool(low[k] <= e9[k] <= c[k]),
                                 touch21=bool(low[k] <= e21[k] <= c[k]),
                                 inside=bool(h[k] <= h[k-1] and low[k] >= low[k-1]),
                                 range_adr=finite(quiet_range), vol20=finite(quiet_vol),
                                 quiet=bool(quiet_range <= .8 and v[k] <= .8*features.v20[k-1, j])))
        adr = features.adr[p, j]
        turnover = features.tv20[p, j]
        lookup = np.flatnonzero(features.setup[20:p+1, j])
        age = p - (20 + int(lookup[-1])) + 1 if lookup.size else None
        strength = bool(flags['strong'][j] or flags['active'][j])
        pool = dict(turnover=bool(turnover >= 30_000_000), adr_low=bool(adr >= limits['adr_low']),
                    adr_high=bool(adr <= limits['adr_high']), strength=strength)
        return dict(failed=[k for k in CONDITIONS if not checks[k][j]],
                    ema9=finite(flags['extension'][j]), ce9=finite(c[p]/e9[p]-1),
                    ce21=finite(c[p]/e21[p]-1), setup=age, pdh=finite(gap[j]),
                    cloc=finite(features.cloc[d, j]), cloc_min=threshold,
                    volume=finite(float(v[d])/features.v20[p, j]), watch=pool,
                    adr=finite(adr), turnover=finite(turnover),
                    v5=finite(features.v5[p, j]/features.v20[p, j]),
                    stock_stage=finite(region.stock_score[p, j]), theme_stage=finite(region.theme_score[p, j]),
                    market=int(stages.market[p]),
                    rank=finite(strength_rank(panel['close'], p)[j]),
                    stop_width=finite(1 - float(low[d])/c[d]), valid=bool(flags['valid'][j]),
                    ep=bool(flags['ep'][j]), b_legal=bool(b_price[j]), prior_fill=bool(prior_fill[j]),
                    previous=previous)


def finite(value):
    return float(value) if isfinite(value) else None


def choose_adjustments(records, limits):
    sole = defaultdict(list)
    for segment in records:
        for row in segment['days']:
            if row['baseline'] is None and len(row['failed']) == 1:
                sole[row['failed'][0]].append((segment['segment'], row))

    def support(evidence):
        return len({segment for segment, _ in evidence}), len(evidence)

    def make(name, field, edge, step, evidence, lower):
        values = [r[field] for _, r in evidence if r[field] is not None]
        if not values:
            return None
        if lower:
            value = min(edge, floor(min(values)/step)*step)
        else:
            value = max(edge, ceil(max(values)/step)*step)
        return dict(field=name, from_value=edge, value=value, segments=support(evidence)[0],
                    days=support(evidence)[1])

    ranked = sorted((key for key in CONDITIONS if sole[key]), key=lambda key: -support(sole[key])[0])
    selected = []
    for key in ranked:
        rows = sole[key]
        change = None
        if key == 'ema9':
            sides = [[item for item in rows if item[1]['ema9'] is not None and check(item[1]['ema9'])]
                     for check in (lambda x: x < -.8, lambda x: x > .6)]
            index = max(range(2), key=lambda i: support(sides[i]))
            change = make(('ema9_low', 'ema9_high')[index], 'ema9', (-.8, .6)[index], .01,
                          sides[index], index == 0)
        elif key == 'setup':
            change = make('setup', 'setup', 5, 1, rows, False)
        elif key == 'pdh':
            change = make('pdh', 'pdh', 0., .01, rows, True)
        elif key == 'cloc':
            margins = [(segment, dict(r, margin=r['cloc'] - r['cloc_min'])) for segment, r in rows
                       if r['cloc'] is not None]
            change = make('cloc_shift', 'margin', 0., .01, margins, True)
        elif key == 'watch':
            options = []
            for field, metric, edge, step, lower in (
                ('adr_low', 'adr', limits['adr_low'], .01, True),
                ('adr_high', 'adr', limits['adr_high'], .01, False),
                ('turnover', 'turnover', 30_000_000, 1_000_000, True),
                ('strength', 'rank', limits['strength'], .01, True),
            ):
                evidence = [(segment, r) for segment, r in rows
                            if [k for k, ok in r['watch'].items() if not ok] == [field]]
                if change := make(field, metric, edge, step, evidence, lower):
                    options.append(change)
            change = max(options, key=lambda c: (c['segments'], c['days']), default=None)
        if change is not None:
            selected.append(dict(change, condition=key))
        if len(selected) == 2:
            break
    return ranked, selected


def variants(adjustments):
    values = {a['field']: a['value'] for a in adjustments}
    return {BASE: {}, 'W1': dict(list(values.items())[:1]), 'W2': values,
            'W3': dict(values, weak_close=True)}


def loosen(panel, features, d, limits, flags, checks, gap, cloc_min, values):
    p = d - 1
    result = dict(checks)
    if 'ema9_low' in values or 'ema9_high' in values:
        x = flags['extension']
        result['ema9'] = checks['ema9'] | ((x >= values.get('ema9_low', -.8)) &
                                          (x <= values.get('ema9_high', .6)))
    if 'setup' in values:
        result['setup'] = np.any(features.setup[max(0, d-int(values['setup'])):d], axis=0)
    if 'pdh' in values:
        result['pdh'] = checks['pdh'] | (gap >= values['pdh'])
    if 'cloc_shift' in values or 'weak_close' in values:
        threshold = cloc_min + values.get('cloc_shift', 0.)
        if values.get('weak_close') and cloc_min == .6:
            threshold = min(threshold, .5)
        result['cloc'] = checks['cloc'] | (features.cloc[d] >= threshold)
    if {'adr_low', 'adr_high', 'turnover', 'strength'} & values.keys():
        adr, turnover = features.adr[p], features.tv20[p]
        strong = flags['strong']
        if 'strength' in values:
            strong = strong | (strength_rank(panel['close'], p) >= values['strength'])
        result['watch'] = checks['watch'] | ((adr >= values.get('adr_low', limits['adr_low'])) &
            (adr <= values.get('adr_high', limits['adr_high'])) &
            (turnover >= values.get('turnover', 30_000_000)) & (strong | flags['active']))
    return result


def build(context, stages, panel, features, limits, dates, configurations, observe=None):
    region = context['regime_cache']
    books = {arm: Book({}, {}, {}) for arm in configurations}
    prior_orders, prior_counts, prior_fills = {}, {}, {}
    for d in dates:
        inputs = day_inputs(panel, features, stages, region, d, limits)
        flags, checks, gap, floor, _, prior, prior_fill = inputs
        a, b = channels(flags, checks)
        assert np.array_equal(a, flags['watch'] & flags['a'])
        for arm, values in configurations.items():
            relaxed = loosen(panel, features, d, limits, flags, checks, gap, floor, values)
            wa, _ = channels(flags, relaxed)
            assert np.all(~a | wa)
            # Keep original B eligibility and priority even when A's pool changes.
            book = books[arm]
            book.add(d, relaxed['watch'], dict(flags, a=wa, ep=b))
        prior_orders[d] = {int(j): 'A' for j in np.flatnonzero(prior)}
        prior_counts[d] = dict(a=int(prior_fill.sum()), b=0)
        if observe is not None:
            observe(d, inputs, books)
            prior_fills[d] = set(np.flatnonzero(prior_fill))
    return books, (prior_orders, prior_counts), prior_fills
