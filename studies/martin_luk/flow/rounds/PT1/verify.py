"""Independently rebuild the reported counts from the exported fills and scores."""
from collections import Counter
import csv
import gzip
import json
from math import exp, isclose, isfinite
from statistics import fmean

import numpy as np

from studies.martin_luk.flow.rounds.PF0.models import auc

from . import measure, samples


def csv_rows(name):
    with gzip.open(samples.OUT / name, 'rt', encoding='utf-8', newline='') as stream:
        return list(csv.DictReader(stream))


def verify_features():
    bars = np.full(128, 10.)
    h, l, v = bars.copy(), bars - 1, np.full(len(bars), 100.)
    h[65], h[67] = 11, 12
    cols = dict(c=bars, h=h, l=l, v=v)
    result = samples.added_values(cols)
    # A refresh starts the clock. A second refresh keeps the first observation date.
    assert np.isnan(result['watch_age'][64])
    assert result['watch_age'][65:69].tolist() == [0, 1, 2, 3]
    assert np.isnan(result['swing_high_distance_adr'][68])
    assert result['swing_high_distance_adr'][69] < 0
    assert result['new_high60_age'][67] == 0 and result['new_high60_age'][69] == 2
    assert np.isnan(result['watch_age'][127])
    assert not samples.reference_half(124, 10., bars, [])[1]


def verify_half_labels(dates, legs, rows):
    snap, panel, codes = samples.load_panel()
    assert snap['calendar'] == dates
    calendar = {day: i for i, day in enumerate(dates)}
    columns = {code: j for j, code in enumerate(codes)}
    by_code = {}
    for leg in legs.values():
        by_code.setdefault(leg['code'], []).append(leg)
    for r in rows:
        code = r['code']
        begin = calendar[r['day']] + 1
        end = begin + samples.HORIZON
        future = panel['c'][begin:end, columns[code]]
        observed = len(future) == samples.HORIZON and all(isfinite(c) and c > 0 for c in future)
        assert observed == bool(int(r['half_observed']))
        dates_hit = []
        if observed:
            for j, close in enumerate(future, begin):
                if any(leg['first'] <= j <= leg['peak'] and
                       close >= float(r['fill']) * exp(leg['half_log']) for leg in by_code.get(code, ())):
                    dates_hit.append(dates[j])
        assert r['half_day'] == min(dates_hit, default='')


def verify():
    source = json.loads((samples.WORK / 'probes.json').read_text())
    data = json.loads((samples.OUT / 'results.json').read_text())
    dates, legs = source['days'], source['segments']
    pos = {day: i for i, day in enumerate(dates)}
    rows = csv_rows('fills.csv.gz')
    scores = {(r['code'], r['day']): r for r in csv_rows('scores.csv.gz')}
    assert len(scores) == data['evidence']['probe_days']
    assert all(dates[pos[d] - 1] == r['cutoff'] for (_, d), r in scores.items())
    assert len({(r['leverage'], r['seed'], r['trade_id']) for r in rows}) == len(rows)
    assert {(r['leverage'], int(r['seed'])) for r in rows} == {
        (level, seed) for level in ('L2.8', 'L1') for seed in range(11)}
    labelled = [(r, r['segments'].split('|') if r['segments'] else []) for r in rows]
    for r, keys in labelled:
        d = pos[r['day']]
        assert set(keys) == {k for k, g in legs.items() if r['code'] == g['code'] and g['first'] <= d <= g['peak']}
        assert (r['code'], r['day']) in scores

    checks = 0
    for fold, split in data['results'].items():
        start, end = split['evaluate_range']
        tr0, tr1 = split['train_range']
        test = [(r, ids) for r, ids in labelled if start <= r['day'] <= end]
        assert len(test) == split['sample']['trials']
        assert sum(bool(ids) for _, ids in test) == split['sample']['positive']
        old = f'{fold}/{measure.BASELINE}'
        for name, arm in split['arms'].items():
            col = f'{fold}/{name}'
            common = [(float(s[col]), bool(ids)) for r, ids in test
                      if (s := scores[r['code'], r['day']])[old] and s[col]]
            assert len(common) == arm['auc']['common_n']
            p = np.array([val for val, tag in common if tag])
            n = np.array([val for val, tag in common if not tag])
            assert isclose(auc(p, n), arm['auc']['common'], abs_tol=1e-12)
            for tier in arm['tiers'].values():
                cut = tier['cut']['logit']
                calibration = [float(v) for r in rows if tr0 <= r['day'] <= tr1 and
                               (v := scores[r['code'], r['day']][col])]
                assert len(calibration) == tier['cut']['train_n']
                assert sum(val > cut for val in calibration) == tier['cut']['train_pass']

                for horizon, summary in tier['metrics'].items():
                    horizon = int(horizon)
                    hits, timely, pre_add = set(), set(), set()
                    fp, tp = 0, 0
                    for r, keys in test:
                        d0 = pos[r['day']]
                        stop = min(d0 + horizon, pos[r['exit']], pos[end])
                        reached = False
                        for d in range(d0 + int(horizon != 0), stop + 1):
                            s = scores[r['code'], dates[d]]
                            if not s[col] or float(s[col]) <= cut:
                                continue
                            if not keys:
                                reached = True
                                break
                            price = float(r['fill']) if d == d0 else float(s['open'] or 'nan')
                            for key in keys:
                                leg = legs[key]
                                if d > leg['peak']:
                                    continue
                                reached = True
                                hits.add((r['leverage'], int(r['seed']), key))
                                if isfinite(price) and price <= leg['midpoint']:
                                    timely.add(key)
                                    if not r['first_add'] or dates[d] < r['first_add']:
                                        pre_add.add(key)
                        tp += reached and bool(keys)
                        fp += reached and not keys
                    assert {key for _, _, key in hits} == set(summary['segment_keys'])
                    assert timely == set(summary['timely_segment_keys'])
                    assert pre_add == set(summary['early_add_segment_keys'])
                    assert fp == summary['false_positive'] and tp == summary['positive_recognized']
                    assert isclose(fp / len(test), summary['false_rate'], abs_tol=1e-12)
                    counts = Counter((lev, seed) for lev, seed, _ in hits)
                    for lev, actual in summary['per_leverage'].items():
                        assert len({k for l, _, k in hits if l == lev}) == actual['union']
                        assert fmean(counts[lev, s] for s in range(11)) == actual['mean']
                    checks += 1
    verify_half_labels(dates, legs, rows)
    print(f'{len(rows)} frozen fills, {len(scores)} scored stock-days, {checks} cutoff/window cells independently verified')


if __name__ == '__main__':
    verify_features()
    verify()
