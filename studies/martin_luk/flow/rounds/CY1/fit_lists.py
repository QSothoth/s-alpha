"""Refit PF1 LOG+ with training-year prices and fully observed peak windows."""
from bisect import bisect_left
from collections import defaultdict
import gzip
from hashlib import sha256
import json
import mmap
import os
from pathlib import Path
import resource
import sys
import tempfile

import numpy as np

from studies.martin_luk.flow.rounds.PF1 import build, fit
from studies.trader_replication import mainleg

OUT = Path('/root/replication-jobs/cy1')
WORK = OUT / 'work'
YEARS = ('2024', '2025')
HORIZON = 60
WIDTHS = (10, 20)
pf0, models = fit.pf0, fit.models
write_row = pf0.dn.write_row


def labels(days, rows, columns, high, close):
    """All indices and prices in this function are local to the training year."""
    assert len(days) == len(high) == len(close)
    positives = defaultdict(set)
    anchors, prices, censored = [], {}, []
    for row in rows:
        date = row['entry_date'] or row['window_lo']
        code = pf0.match(row['ticker'], columns) or pf0.full_code(row['ticker'], 'us')
        i = bisect_left(days, date)
        if row['side'] != 'long' or date[:4] != days[0][:4] or i == len(days):
            continue
        if i + HORIZON >= len(days):
            censored.append(dict(code=code, date=days[i], id=row['id']))
            continue
        if row['entry_date']:
            assert days[i] == date
            positives[i].add(code)
        j = columns.get(code)
        if j is not None:
            anchors.append((code, i, row['id']))
            prices[code] = {'h': high[:, j], 'c': close[:, j]}
    segments = mainleg.legs(sorted(anchors, key=lambda row: (row[1], row[0])), prices,
                            horizon=HORIZON, big=.30)
    for segment in segments:
        first, peak = segment['entries'][0]['index'], segment['peak']
        end = max(e['index'] + HORIZON for e in segment['entries'])
        assert first <= peak <= end < len(days) and not segment['censored']
        for d in range(first, (first + peak) // 2 + 1):
            positives[d].add(segment['code'])
        segment.update(start=days[first], peak_day=days[peak], known_on=days[end])
    return dict(sorted(positives.items())), segments, censored


def fit_rows(index, sessions, targets, columns):
    rows = np.concatenate([np.arange(sessions[d].start, sessions[d].stop) for d in targets])
    assert np.all(np.diff(rows) > 0)
    positive = np.zeros(len(rows), dtype=bool)
    for d, names in targets.items():
        indexes = [index['lookup'][d - index['ixs'][0], columns[c]] for c in names if c in columns]
        hits = np.asarray([i for i in indexes if i >= 0], dtype=np.intp)
        local = np.searchsorted(rows, hits)
        assert np.array_equal(rows[local], hits)
        positive[local] = True
    return rows, positive


def train(matrix, rows, positive):
    p = len(models.TECHNICAL)
    assert len(rows) > positive.sum() > 0
    market = rows[~positive]
    reference, digest = [], sha256()
    for i in range(p):
        values = matrix[i, market]
        values = np.sort(values[np.isfinite(values)])
        reference.append(values)
        digest.update(len(values).to_bytes(8, 'little'))
        digest.update(values.tobytes())
        if i % 16 == 0:
            matrix._mmap.madvise(mmap.MADV_DONTNEED)
    states = np.empty((len(rows), len(pf0.STAGES)), dtype=np.intp)
    with tempfile.TemporaryFile(dir=WORK) as stream:
        base = np.memmap(stream, mode='w+', dtype=np.float32, shape=(len(rows), 1 + 3 * p))
        for start in range(0, len(rows), 8192):
            block = slice(start, start + 8192)
            base[block], states[block] = models.design(matrix[:, rows[block]], reference)
            matrix._mmap.madvise(mmap.MADV_DONTNEED)
        base.flush()
        params, check = models.fit_logistic(base, states, positive, True)
    return params, reference, dict(check, reference_sha256=digest.hexdigest())


def daily_scores(matrix, sessions, reference, params):
    scores = {}
    for i, (d, sl) in enumerate(sessions.items()):
        base, states = models.design(matrix[:, sl], reference)
        result = np.empty(len(base))
        models.logistic_objective(base, states, None, None, params, True, scores=result)
        assert np.isfinite(result).all()
        scores[d] = result
        if i % 16 == 0:
            matrix._mmap.madvise(mmap.MADV_DONTNEED)
    matrix._mmap.madvise(mmap.MADV_DONTNEED)
    return scores


def stock_days(targets, index, columns):
    raw = {(int(d), c) for d, names in targets.items() for c in names}
    eligible = {(d, c) for d, c in raw
                if c in columns and index['lookup'][d - index['ixs'][0], columns[c]] >= 0}
    return raw, eligible


def label_audit(snap, year, days, index, columns, old, targets, segments):
    old_raw, old_eligible = stock_days(old, index, columns)
    raw, eligible = stock_days(targets, index, columns)
    starts = {(g['code'], g['start'], g['peak_day']) for g in segments}
    removed = []
    for g in snap['legs']:
        if g['first_date'][:4] != year or (g['code'], g['first_date'], g['peak_date']) in starts:
            continue
        window = {(d, g['code']) for d in range(g['first'], (g['first'] + g['peak']) // 2 + 1)
                  if days[d][:4] == year}
        removed.append(dict(key=g['key'], cross_year=g['peak_date'][:4] != year,
                            raw_removed=len(window & (old_raw - raw)),
                            eligible_removed=len(window & (old_eligible - eligible))))
    describe = lambda values: sorted((days[d], c) for d, c in values)
    return dict(old_raw=len(old_raw), old_eligible=len(old_eligible), raw=len(raw), eligible=len(eligible),
                removed_raw=describe(old_raw - raw), removed_eligible=describe(old_eligible - eligible),
                added_raw=describe(raw - old_raw), added_eligible=describe(eligible - old_eligible),
                removed_segments=removed)


def score_lists():
    _, snap = build.r029_diagnose.inputs()
    rows, ledger_sha = build.r036_benchmark.ledger()
    meta = json.loads((WORK / 'index.json').read_text())
    assert ledger_sha == meta['ledger_sha256'] and snap['calendar'] == meta['days']
    days, codes = meta['days'], meta['codes']
    columns = {code: j for j, code in enumerate(codes)}
    with np.load(WORK / 'index.npz', allow_pickle=False) as source:
        index = dict(source)
    matrix = np.load(WORK / 'features.npy', mmap_mode='r')
    high, close = (np.load(Path(snap['panel']) / f'{k}.npy', mmap_mode='r')[:len(days)]
                   for k in ('high', 'close'))
    assert matrix.shape == (len(pf0.NAMES), int(index['offsets'][-1]))
    history = json.loads((fit.OUT / 'fits.json').read_text())['folds']
    fits = {}
    with gzip.open(OUT / 'watchlists.jsonl.gz', 'xt', encoding='utf-8') as stream:
        for year, evaluation in (YEARS, YEARS[::-1]):
            sessions = fit.day_slices(index, meta, (year,))
            start, stop = min(sessions), max(sessions) + 1
            targets, segments, censored = labels(days[start:stop], rows, columns,
                                                  high[start:stop], close[start:stop])
            targets = {d + start: names for d, names in targets.items()}
            old = {int(d): names for d, names in meta['union'].items() if int(d) in sessions}
            audit = label_audit(snap, year, days, index, columns, old, targets, segments)
            assert audit['old_eligible'] == history[evaluation]['positive']
            indexes, positive = fit_rows(index, sessions, targets, columns)
            assert int(positive.sum()) == audit['eligible']
            params, reference, check = train(matrix, indexes, positive)
            training = daily_scores(matrix, sessions, reference, params)
            joined = np.concatenate(list(training.values()))
            cutoffs = {f'K{w}': fit.capacity_cut(joined, len(sessions) * w) for w in WIDTHS}
            fit_info = dict(cutoffs=cutoffs, params=params.tolist(), check=check, period=(days[start], days[stop - 1]),
                            negative=int((~positive).sum()), sessions=len(sessions), label_days=len(targets),
                            segments=segments, censored_anchors=censored, labels=audit, widths={})
            validation = fit.day_slices(index, meta, (evaluation,))
            assert sessions.keys().isdisjoint(validation)
            for fold, scores in ((year, training), (evaluation, daily_scores(matrix, validation, reference, params))):
                totals = dict.fromkeys(cutoffs, 0)
                for d, values in scores.items():
                    i = d - index['ixs'][0]
                    assert index['ixs'][i] == d and index['p'][i] == d - 1 and index['completed'][i] < d
                    eligible = np.flatnonzero(index['lookup'][i] >= 0)
                    assert len(eligible) == len(values)
                    lists = {arm: [[codes[eligible[j]], float(values[j])] for j in np.flatnonzero(values > cut)]
                             for arm, (cut, _) in cutoffs.items()}
                    assert set(map(tuple, lists['K10'])) <= set(map(tuple, lists['K20']))
                    for arm in totals:
                        totals[arm] += len(lists[arm])
                    write_row(stream, dict(train_year=year, fold=fold, day=days[d], cutoff=days[d - 1],
                                           week=days[index['completed'][i]], lists=lists))
                fit_info['widths'][fold] = {arm: n / len(scores) for arm, n in totals.items()}
                if fold == year:
                    assert totals == {arm: n for arm, (_, n) in cutoffs.items()}
            fits[year] = fit_info
            print(year, 'train positive', audit['old_eligible'], '→', audit['eligible'],
                  'train/evaluation width', fit_info['widths'], flush=True)
    with (OUT / 'fits.json').open('x') as stream:
        write_row(stream, dict(fits=fits, pins=meta['pins'], ledger_sha256=ledger_sha,
                               index_hashes=meta['index_hashes'], watchlists_sha256=pf0.dn.harness.J.Q.sha(
                                   OUT / 'watchlists.jsonl.gz'), rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024))


if __name__ == '__main__':
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    if sys.argv[1:] == ['build']:
        build.OUT, build.WORK = OUT, WORK
        build.main()
    else:
        assert sys.argv[1:] == ['fit']
        score_lists()
