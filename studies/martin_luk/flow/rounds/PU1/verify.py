"""Recount the exported results and independently inspect frozen price paths."""
from collections import Counter, defaultdict
from math import isclose, log, sqrt
from statistics import fmean
import resource

import numpy as np

from .data import FOLDS, JOBS, OUT, frozen, pf0, read, selection, write
from .measure import MODES, WIDTHS, csv_rows


def path_stats(base, path):
    gains, drawdown, changes = [], 0., []
    high, last = base, base
    for close in path:
        changes.append(log(close / last))
        gains.append(close / base)
        high = max(high, close)
        drawdown = max(drawdown, 1 - close / high)
        last = close
    net = log(gains[-1])
    return dict(sessions=len(path), gain=gains[-1] - 1, drawdown=drawdown,
                efficiency=net / sum(map(abs, changes)),
                two_day_share=max(a + b for a, b in zip(changes, changes[1:])) / net)


def verify_paths(meta, panel, waves, features):
    days, codes = (meta[k] for k in ('days', 'codes'))
    periods = selection(days)
    start = periods['pooled'].start
    by_day = {d: i for i, d in enumerate(days)}
    by_code = {c: j for j, c in enumerate(codes)}
    audit = []
    for fold in FOLDS:
        reference = waves[fold]['reference']
        bounds = reference['limits']
        public = defaultdict(list)
        for r in meta['legs'].values():
            if r['first'] >= periods[fold].start and r['first'] < periods[fold].stop:
                public[r['code']].append((r['first'], r['peak']))
        seen = defaultdict(list)
        rows = waves[fold]['waves']
        assert len(rows) == waves[fold]['counts']['waves']
        assert len({r['code'] for r in rows}) == waves[fold]['counts']['stocks']
        with np.load(OUT / f'labels-{fold}.npz') as labels:
            weights = labels['weak']
            negative = labels['negative']
            published = labels['public']
        np.testing.assert_allclose(weights.sum(dtype=float), len(rows), atol=1e-4)
        np.testing.assert_allclose(published.sum(dtype=float), waves[fold]['counts']['public_scored'], atol=1e-4)
        assert not negative[-(bounds['sessions'][1] - 1):].any()
        for r in rows:
            a, b = (by_day[r[k]] for k in ('start', 'end'))
            j = by_code[r['code']]
            base = float(panel['c'][a - 1, j])
            path = panel['c'][a:b + 1, j].tolist()
            stats = path_stats(base, path)
            assert all(isclose(v, r[k], rel_tol=1e-9, abs_tol=1e-10) for k, v in stats.items())
            assert periods[fold].start <= a <= b < periods[fold].stop
            assert path[0] > base and path[-1] == max(path)
            assert not any(first <= b and peak >= a for first, peak in public[r['code']])
            assert not any(first - 4 <= b and peak + 4 >= a for first, peak in seen[r['code']])
            seen[r['code']].append((a, b))
            for key in ('sessions', 'gain', 'adr', 'turnover'):
                assert bounds[key][0] <= r[key] <= bounds[key][1]
            assert (r['drawdown'] <= bounds['drawdown'] and r['efficiency'] >= bounds['efficiency'] and
                    r['two_day_share'] <= bounds['two_day_share'] and r['timely_turnover'] > 1070)
            assert r['adr'] == features[a - start, j, 0] and r['turnover'] == features[a - start, j, 1]
            timely = [(by_day[d], weights[by_day[d] - periods[fold].start, j]) for d in r['training_days']]
            assert isclose(sum(float(w) for _, w in timely), 1., rel_tol=1e-6)
            assert all(a <= d <= min(a + 4, b) and panel['c'][d - 1, j] <= sqrt(base * path[-1]) for d, _ in timely)
            if fold == 'pooled' and r in waves[fold]['audit']:
                audit.append(dict(code=r['code'], start=r['start'], closes_pct=[100 * (v / base - 1) for v in path],
                                  up_days=sum(b > a for a, b in zip([base, *path[:-1]], path, strict=True))))
        for tag in (1, 2):
            ds, js = np.nonzero(negative == tag)
            for i in np.linspace(0, len(ds) - 1, 30, dtype=int):
                a = ds[i] + periods[fold].start
                path = panel['c'][a - 1:a + bounds['sessions'][1], js[i]].astype(float)
                assert len(path) == bounds['sessions'][1] + 1 and np.isfinite(path).all()
                if tag == 1:
                    assert path.max() / path[0] <= 1.10 and path[-1] / path[0] <= .90
                else:
                    assert path.max() / path.min() <= 1.10 and .95 <= path[-1] / path[0] <= 1.05
    assert len(audit) == 10
    return audit


def verify_trials(meta, results):
    days, known, legs = (meta[k] for k in ('days', 'known', 'legs'))
    by_day = {d: i for i, d in enumerate(days)}
    fills = list(csv_rows(JOBS / 'pt1/fills.csv.gz'))
    scores = list(csv_rows(JOBS / 'pt1/scores.csv.gz'))
    pairs = {(r['code'], r['day']): n for n, r in enumerate(scores)}
    checks = 0
    for fold, row in results['folds'].items():
        training = row['training']
        train_fills = [r for r in fills if training == 'pooled' or r['day'][:4] == training]
        test_fills = [r for r in fills if fold == 'pooled' or r['day'][:4] == fold]
        sessions = selection(days)[fold]
        with np.load(OUT / f'trial-scores-{fold}.npz') as data:
            predictions = dict(data)
        for model in MODES:
            values = predictions[model]
            for w in WIDTHS:
                res = row['trial'][model][str(w)]
                cut = res['cut']['logit']
                assert sum(values[pairs[r['code'], r['day']]] > cut for r in train_fills) == res['cut']['train_pass']
                for h in (0, 3):
                    hits, half = set(), set()
                    counts = Counter()
                    for r in test_fills:
                        code = r['code']
                        d = by_day[r['day']]
                        tags = r['segments'].split('|') if r['segments'] else []
                        passed = False
                        for t in range(d + int(h > 0), min(d + h, by_day[r['exit']], sessions.stop - 1) + 1):
                            i = pairs[code, days[t]]
                            if values[i] <= cut:
                                continue
                            if not tags:
                                passed = True
                                break
                            for tag in tags:
                                g = legs[tag]
                                if t <= g['peak']:
                                    hits.add(tag)
                                    passed = True
                                    px = float(r['fill'] if t == d else scores[i]['open'] or 'nan')
                                    if px <= g['midpoint']:
                                        half.add(tag)
                        counts['passed'] += passed
                        counts['known'] += passed and code in known
                        counts['false_positive'] += passed and not tags
                    observed = res['windows'][str(h)]
                    assert hits == set(observed['segment_keys']) and half == set(observed['timely_segment_keys'])
                    assert all(observed[k] == v for k, v in counts.items())
                    checks += 1
    return checks


def verify_lists(meta, results):
    periods = selection(meta['days'])
    begin = periods['pooled'].start
    eligible = np.load(OUT / 'eligible.npy', mmap_mode='r')
    columns = {c: j for j, c in enumerate(meta['codes'])}
    known = [columns[c] for c in meta['known']]
    checks = 0
    for fold in FOLDS:
        period = periods[fold]
        mask = eligible[period.start - begin:period.stop - begin]
        with np.load(OUT / f'labels-{fold}.npz') as data:
            negative = data['negative']
        with np.load(OUT / f'market-scores-{fold}.npz') as scores:
            for name in MODES:
                z = scores[name]
                for tier in results['folds'][fold]['market'][name].values():
                    passed = (z > tier['cut']) & mask
                    assert passed.sum() == tier['listed']
                    assert passed[:, known].sum() == tier['known']
                    assert fmean(map(int, passed.sum(axis=1))) == tier['per_day']
                    for tag, value in [('down', 1), ('flat', 2)]:
                        assert passed[negative == value].sum() == tier['negative'][tag]['passed']
                    for key, expected in tier['firsts'].items():
                        g = meta['legs'][key]
                        j = columns[g['code']]
                        first, last = max(period.start, g['first']), min(period.stop - 1, (g['first'] + g['peak']) // 2)
                        found = next((meta['days'][d] for d in range(first, last + 1) if passed[d - period.start, j]), None)
                        assert found == expected
                    checks += 1
    return checks


def public_overlap(meta, waves):
    legs = meta['legs'].values()
    days = meta['days']
    known = set(meta['known'])
    rows, digest = pf0.r036_benchmark.ledger()
    assert digest == meta['ledger_sha256']
    ledger = defaultdict(set)
    for trade in rows:
        if trade['side'] == 'long' and trade['entry_date']:
            code = pf0.match(trade['ticker'], meta['codes'])
            ledger[code].add(trade['entry_date'])
    results = {}
    for fold in FOLDS:
        mined = waves[fold]['waves']
        dated = [{k: r[k] for k in ('code', 'start', 'end')} | {'dates': sorted(
            d for d in ledger[r['code']] if r['start'] <= d <= r['end'])}
                 for r in mined if any(r['start'] <= d <= r['end'] for d in ledger[r['code']])]
        public = [{k: r[k] for k in ('code', 'start', 'end')} for r in mined if any(
            r['code'] == leg['code'] and r['start'] <= days[leg['peak']] and r['end'] >= days[leg['first']]
            for leg in legs)]
        results[fold] = dict(known_stock_waves=sum(r['code'] in known for r in mined),
                             known_stocks=len({r['code'] for r in mined if r['code'] in known}),
                             dated_ledger_overlap=dated, public_segment_overlap=public)
    assert not results['pooled']['public_segment_overlap']
    return results


def main():
    panel, meta = frozen()
    waves, results = (read(OUT / name) for name in ('waves.json', 'results.json'))
    features = np.load(OUT / 'features.npy', mmap_mode='r')
    audit = verify_paths(meta, panel, waves, features)
    trials = verify_trials(meta, results)
    market = verify_lists(meta, results)
    run = dict(paths=len(audit), trials=trials, market=market, audit=audit, public_overlap=public_overlap(meta, waves),
               rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024)
    write(OUT / 'verification.json', run)
    print(f'{len(audit)} inspected paths, {trials} trial cells and {market} market cells independently verified')


if __name__ == '__main__':
    main()
