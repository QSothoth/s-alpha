"""Fit and gate the registered stop-distance filter before account replay."""

from math import ceil, isfinite
import os
from pathlib import Path
from time import perf_counter

import numpy as np

from studies.martin_luk.flow.rounds.E2E11.measure import BASE, E8, MIN_SEGMENTS, ea, pools, prepare
from studies.trader_replication.contract import profile

ROOT = Path(__file__).resolve().parent
OUT = E8.with_name('e2e12')
TASK = OUT.parent/'task-e2e12-tight.md'
DIAGNOSIS = OUT.with_name('e2e1')/'diagnosis.json'
PREREG = ROOT/'PREREG_CN.md'
CANDIDATES = ('N-noB', 'N-tight', 'N-both')
ARMS = (BASE, *CANDIDATES)
STEP = .005


def distance(price, low):
    return (price-low)/price


def permitted(arm, channel, width, threshold):
    if channel == 'B':
        return arm not in ('N-noB', 'N-both')
    return arm not in ('N-tight', 'N-both') or 0 < width <= threshold


def qualified(counts):
    return [arm for arm in CANDIDATES if arm == 'N-noB' or counts[arm] >= MIN_SEGMENTS]


def measure(context, stages, panel, features, original):
    days, legs = context['days'], context['snap']['legs']
    assert len(legs) == 28
    old = ea.reading(DIAGNOSIS)
    assert old['pins'] == context['pins']
    previous = {r['key']: r for r in old['people']}
    close, low, opening = (panel[k] for k in ('close', 'low', 'open'))
    choices = {}
    records = []
    for leg in legs:
        first, peak, code = (leg[k] for k in ('first', 'peak', 'code'))
        j, mid = context['ci'][code], (first+peak)//2
        signals = []
        for d in range(first, mid+1):
            if d not in choices:
                choices[d] = features.eligible(
                    panel, context['regime_cache'], stages.market, d, original['limits'])
            flags = choices[d]
            price, floor = float(close[d, j]), float(low[d, j])
            width = distance(price, floor) if 0 < floor <= price and isfinite(price) else None
            raw = 'B' if flags['ep'][j] else 'A' if flags['a'][j] else None
            stop = min(floor, price-1.5*float(features.atr[d-1, j])) if raw == 'B' else floor
            order = raw if 0 < stop < price and isfinite(price) else None
            signals.append(dict(day=days[d], watch=bool(flags['watch'][j]), raw=raw, order=order,
                                width=width))
        anchor = signals[0]
        prior = previous[leg['key']]
        assert prior['day'] == days[first] and abs(prior['low_stop']-anchor['width']) < 1e-7
        assert anchor['width'] is not None
        group = 'EP' if anchor['raw'] == 'B' else 'A'
        gap = float(opening[first, j])/float(close[first-1, j])-1
        records.append(dict(segment=leg['key'], precision=leg['precision'], anchor=days[first], midpoint=days[mid],
                            group=group, width=anchor['width'], gap=gap, signals=signals))
    quantiles = {}
    for group in ('A', 'EP'):
        values = [r['width'] for r in records if r['group'] == group]
        quantiles[group] = dict(n=len(values), values=np.quantile(values, (0, .1, .25, .5, .75, .8, .9, 1)).tolist())
    p80 = quantiles['A']['values'][5]
    threshold = ceil(p80/STEP)*STEP
    for record in records:
        record['first'] = {
            arm: next((r['day'] for r in record['signals'] if r['watch'] and r['order']
                       and permitted(arm, r['order'], r['width'], threshold)), None)
            for arm in ARMS}
        record['tight_without_watch'] = next(
            (r['day'] for r in record['signals'] if r['order']
             and permitted('N-tight', r['order'], r['width'], threshold)), None)
        record['width_only'] = next(
            (r['day'] for r in record['signals'] if r['width'] is not None and 0 < r['width'] <= threshold), None)
    counts = {arm: sum(r['first'][arm] is not None for r in records) for arm in ARMS}
    assert counts['N-both'] <= min(counts['N-noB'], counts['N-tight']) <= counts[BASE]
    return dict(threshold=threshold, quantiles=quantiles, counts=counts, records=records,
                chosen=qualified(counts), required=MIN_SEGMENTS)


def main():
    started = perf_counter()
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    assert PREREG.read_bytes() == (OUT/PREREG.name).read_bytes()
    assert not (OUT/'preflight.json').exists()
    dossier = profile.load('martin_luk')
    context, stages, panel, features, _, original = prepare()
    ea.Q.OUT = OUT
    result = measure(context, stages, panel, features, original)
    result.update(pins=context['pins'], inputs={str(p): ea.Q.sha(p) for p in
                  (PREREG, TASK, DIAGNOSIS, Path(__file__), profile.path_for('martin_luk'))},
                  provenance=profile.provenance_table(dossier), seconds=perf_counter()-started,
                  peak_rss_mib=pools.peak_rss())
    pools.DUMP(OUT/'preflight.json', result)
    print(result['quantiles'], flush=True)
    print(f'{result["threshold"]:.2%} {result["counts"]} {result["chosen"]} '
          f'{result["seconds"]:.2f}s {result["peak_rss_mib"]:.1f} MiB', flush=True)


if __name__ == '__main__':
    main()
