"""Reproduce PF0's two frozen fits, then score dated C1 entries out of fold."""
import gzip
import hashlib
import json
import os
from collections import defaultdict

import numpy as np

from studies.martin_luk.flow.rounds.PF0 import models
from studies.trader_screens.screens import rolling

from .signals import OUT, pf0

JOBS = OUT.parent
METHODS = ('LOG', 'LOG+')


def json_file(path):
    with path.open() as src:
        return json.load(src)


def baseline_ledgers():
    baseline = json_file(JOBS/'ex6/baseline.json')
    ledgers = {('L0', lev): item['ledger'] for lev, item in baseline['baselines'].items()}
    with gzip.open(JOBS/'ex5/ledgers.jsonl.gz', 'rt') as stream:
        for line in stream:
            ledger = json.loads(line)
            if ledger['arm'] == 'C1' and ledger['pool'] == 'full' and ledger['seed'] == 0:
                ledgers['full', ledger['leverage']] = ledger
    assert len(ledgers) == 4
    return ledgers


def open_panel(snap):
    days = snap['calendar']
    directory = pf0.OUT.parent
    q = pf0.dn.harness.J.Q
    record = json_file(directory/'pf0/separability.json')
    benchmark = {key: pf0.etf_bars(path, days) for key, path in pf0.INDEX_FILES.items()}
    for key, bars in benchmark.items():
        digest = hashlib.sha256(np.stack(tuple(bars.values())).tobytes()).hexdigest()
        assert digest == record['index_hashes'][key], key
    path = snap['panel']
    from pathlib import Path
    path = Path(path)
    for field in (*pf0.BARS.values(), 'codes', 'days'):
        assert q.sha(path/f'{field}.npy') == record['input_sha256'][f'{path.name}/{field}.npy'], field
    panel = {key: np.load(path/f'{field}.npy', mmap_mode='r')[:len(days)]
             for key, field in pf0.BARS.items()}
    assert tuple(map(str, np.load(path/'days.npy', mmap_mode='r')[:len(days)])) == tuple(days)
    panel['codes'] = list(map(str, np.load(path/'codes.npy', mmap_mode='r')))
    return panel, benchmark, record


def event_features(panel, days, benchmark, events):
    from .signals import Measurements
    by_col, by_day = defaultdict(list), defaultdict(list)
    by_code = {code: j for j, code in enumerate(panel['codes'])}
    columns = {key: i for i, key in enumerate(pf0.NAMES)}
    values = np.full((len(columns), len(events)), np.nan, np.float32)
    statuses = ['outside_pool'] * len(events)
    week = pf0.week_ends(days)
    measurements = Measurements(days, benchmark)
    with np.errstate(all='ignore'):
        turnover = rolling(panel['t'], 20, 'mean')
    for i, (d, code) in enumerate(events):
        j = by_code.get(code)
        if j is not None:
            statuses[i] = 'liquidity'
            if pf0.eligible(panel, d - 1, turnover)[j]:
                statuses[i] = 'eligible'
                by_col[j].append((i, d - 1))
                by_day[d - 1].append((i, j))
    del turnover
    for j, rows in by_col.items():
        indices, prior = map(np.asarray, zip(*rows, strict=True))
        end = max(prior) + 1
        arrays = {k: panel[k][:end, j] for k in pf0.BARS}
        arrays['days'] = days[:end]
        features = pf0.stock_values(arrays, benchmark['QQQ']['close'][:end])
        completed = week[np.searchsorted(week, prior, side='right') - 1]
        for key in columns.keys() - pf0.CROSS - {'market_stage', 'etf_stage'}:
            values[columns[key], indices] = features[key][completed if key in pf0.WEEKLY else prior]
    for prior, rows in sorted(by_day.items()):
        indices, cols = map(np.asarray, zip(*rows, strict=True))
        window = slice(max(0, prior-252), prior+1)
        with np.errstate(all='ignore'):
            cross = pf0.si.cross_section(panel['c'][window].T, panel['h'][window].T,
                panel['l'][window].T, rows=cols, block_size=64)
        for key in pf0.CROSS:
            values[columns[key], indices] = cross[key]
        values[columns['market_stage'], indices] = measurements.market['market_stage'][prior]
        values[columns['etf_stage'], indices], _ = measurements.sector(panel['c'][:, cols], prior)
    return values, statuses


def fit_scores(data, days, union, panel, values, events, statuses, frozen_record):
    offsets, lookup, x = (data[k] for k in ('offsets', 'lookup', 'values'))
    by_code = {code: j for j, code in enumerate(panel['codes'])}
    positions = {key: i for i, key in enumerate(events)}
    y = np.zeros(x.shape[1], dtype=bool)
    for i, (d, names) in enumerate(union.items()):
        for code in names:
            j = by_code.get(code)
            if j is not None and lookup[i, j] >= 0:
                y[lookup[i, j]] = True
    middle = sum(days[d].startswith('2024') for d in union)
    outputs = [dict(status=status, LOG=None, **{'LOG+': None}) for status in statuses]
    for training, evaluation in (pf0.YEARS, pf0.YEARS[::-1]):
        columns = (slice(0, offsets[middle]) if training == '2024' else slice(offsets[middle], None))
        train, labels = x[:, columns], y[columns]
        reference = [np.sort(c[~labels & np.isfinite(c)]) for c in train[:len(models.TECHNICAL)]]
        train_base, train_stage = models.design(train, reference)
        ids = [i for i, (d, _) in enumerate(events)
               if days[d].startswith(evaluation) and statuses[i] == 'eligible']
        details = frozen_record['folds'][evaluation]
        # Score event rows and the original PF0 positive rows independently of entry labels.
        check_rows, expected = [], []
        for i, (d, names) in enumerate(union.items()):
            day = days[d]
            if not day.startswith(evaluation):
                continue
            for code in sorted(names):
                entry = details['detail'][day][code]
                if not entry['eligible']:
                    continue
                row = lookup[i, by_code[code]]
                event = positions.get((d, code))
                if event is not None:
                    np.testing.assert_allclose(x[:, row], values[:, event], rtol=1e-5, atol=1e-5,
                                               equal_nan=True, err_msg=f'{day} {code}')
                check_rows.append(row)
                expected.append(entry['methods'])
        test = np.column_stack((values[:, ids], x[:, check_rows]))
        test_base, test_stage = models.design(test, reference)
        for method, with_stage in zip(METHODS, (False, True), strict=True):
            params, fit = models.fit_logistic(train_base, train_stage, labels, with_stage)
            np.testing.assert_allclose(fit['loss'], details['fit_checks'][method]['loss'], atol=1e-8)
            scores = np.empty(len(test_base))
            models.logistic_objective(test_base, test_stage, None, None, params, with_stage, scores=scores)
            np.testing.assert_allclose(scores[len(ids):], [e[method]['score'] for e in expected], atol=1e-4)
            for i, score in zip(ids, scores[:len(ids)], strict=True):
                outputs[i][method] = float(np.exp(-np.logaddexp(0., -score)))
            print(training, '→', evaluation, method, len(ids), 'entries', len(expected), 'PF0 matches', flush=True)
        del train_base, train_stage, reference
    return {days[d]: {code: outputs[i] for i, (date, code) in enumerate(events) if date == d}
            for d in sorted({date for date, _ in events})}


def main():
    assert os.environ.get('RFLOW_SELECTION_ONLY') == '1'
    from studies.martin_luk.flow.rounds.EX5.run import resources
    resources(OUT)
    _, snap = pf0.r029_diagnose.inputs()
    days = snap['calendar']
    assert days[-1] == '2025-12-31'
    panel, benchmark, record = open_panel(snap)
    rows, digest = pf0.r036_benchmark.ledger()
    assert digest == record['ledger_sha256']
    dk2 = json_file(JOBS/'dk2/upstream.json')['choices']['DK2-a']['cases']
    _, _, _, union = pf0.targets(snap, rows, panel['codes'], dk2)
    di = {day: d for d, day in enumerate(days)}
    events = sorted({(di[t['entry']], t['code']) for ledger in baseline_ledgers().values()
                     for t in ledger['trades'] if t['side'] > 0})
    values, statuses = event_features(panel, days, benchmark, events)
    print('event features', len(events), flush=True)
    data = pf0.build(snap, panel, union, benchmark)
    result = fit_scores(data, days, union, panel, values, events, statuses, record)
    with (OUT/'preference.json').open('x') as dst:
        json.dump(dict(entries=result, rss_mib=resources(OUT)), dst, allow_nan=False)


if __name__ == '__main__':
    main()
