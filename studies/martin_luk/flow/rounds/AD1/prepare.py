"""Recover PF1 and CY1 LOG+ logits from archived coefficients and ranks."""
from collections import Counter
import gzip
from hashlib import sha256
import json
import mmap
import os
from pathlib import Path
import sys

import numpy as np

from studies.martin_luk.flow.rounds.CY1 import fit_lists as cy1
from studies.martin_luk.flow.rounds.KN1 import lists as kn1

ROOT = Path(__file__).resolve().parent
OUT = cy1.OUT.with_name('ad1')
WORK = OUT / 'work'
Q = cy1.pf0.dn.harness.J.Q
WIDTHS = {'A-p50': .50, 'A-p20': .20}
POOLED = 'pooled'
PF1_FITS = kn1.ARCHIVE / 'fits.json'
KN1_LISTS = kn1.OUT / 'watchlists.jsonl.gz'
CY1_FITS = cy1.OUT / 'fits.json'
CY1_LISTS = cy1.OUT / 'watchlists.jsonl.gz'


def build():
    cy1.build.OUT, cy1.build.WORK = OUT, WORK
    cy1.build.main()


def reference_ranks(matrix, negative):
    reference, digest = [], sha256()
    for i in range(len(cy1.models.TECHNICAL)):
        values = matrix[i, negative]
        values = np.sort(values[np.isfinite(values)])
        reference.append(values)
        digest.update(len(values).to_bytes(8, 'little'))
        digest.update(values.tobytes())
        if i % 16 == 0:
            matrix._mmap.madvise(mmap.MADV_DONTNEED)
    return reference, digest.hexdigest()


def saved_lists(path, pooled=False):
    with gzip.open(path, 'rt', encoding='utf-8') as stream:
        return {(r.get('train_year', POOLED), r['day']): r
                for r in map(json.loads, stream) if not pooled or r['fold'] == POOLED}


def checked_scores(matrix, sessions, reference, params, index, meta, saved, train, cutoffs):
    days, codes = meta['days'], meta['codes']
    scores = cy1.daily_scores(matrix, sessions, reference, np.asarray(params))
    for d, values in scores.items():
        i = d - index['ixs'][0]
        assert index['ixs'][i] == d and index['p'][i] == d - 1
        assert index['completed'][i] < d
        original = saved.pop((train, days[d]))
        assert original['cutoff'] == days[d - 1]
        if train != POOLED:
            assert (original['fold'], original['week']) == (days[d][:4], days[index['completed'][i]])
        js = np.flatnonzero(index['lookup'][i] >= 0)
        assert np.array_equal(index['lookup'][i, js], np.arange(sessions[d].start, sessions[d].stop))
        assert len(js) == len(values)
        for name, cut in cutoffs.items():
            measured = [[codes[js[k]], float(values[k])] for k in np.flatnonzero(values > cut)]
            assert measured == original['lists'][name], (train, days[d], name)
    return scores


def publish(grid, scores, training, train, list_cut, digest, index):
    joined = np.concatenate(list(training.values()))
    cuts = {arm: cy1.fit.capacity_cut(joined, round(len(joined) * width))[0]
            for arm, width in WIDTHS.items()} | {'A-list': list_cut}
    counts = Counter(eligible=sum(map(len, scores.values())))
    for d, values in scores.items():
        grid[d, np.flatnonzero(index['lookup'][d - index['ixs'][0]] >= 0)] = values
        for arm, cut in cuts.items():
            counts[arm] += int(np.count_nonzero(values > cut))
    return dict(train=train, train_rows=len(joined), cutoffs=cuts, evaluated=dict(counts),
                probabilities={arm: float(cy1.fit.probability(cut)) for arm, cut in cuts.items()},
                reference_sha256=digest)


def recover():
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    archive = json.loads(CY1_FITS.read_text())
    assert Q.sha(CY1_LISTS) == archive['watchlists_sha256']
    pooled = json.loads(PF1_FITS.read_text())['folds'][POOLED]
    assert tuple(pooled['train_years']) == cy1.YEARS
    meta = json.loads((WORK / 'index.json').read_text())
    _, snap = cy1.build.r029_diagnose.inputs()
    rows, ledger_digest = cy1.build.r036_benchmark.ledger()
    for key in ('pins', 'index_hashes', 'ledger_sha256'):
        assert meta[key] == archive[key]
    days, codes = meta['days'], meta['codes']
    assert days == snap['calendar'] and days[-1] == '2025-12-31'
    assert ledger_digest == archive['ledger_sha256']
    columns = {code: i for i, code in enumerate(codes)}
    with np.load(WORK / 'index.npz', allow_pickle=False) as source:
        index = dict(source)
    matrix = np.load(WORK / 'features.npy', mmap_mode='r')
    assert matrix.shape == (len(cy1.pf0.NAMES), int(index['offsets'][-1]))
    grid = np.full((2, len(days), len(codes)), np.nan)
    sessions = cy1.fit.day_slices(index, meta, cy1.YEARS)
    reference = kn1.reference(matrix, index, meta, sessions, pooled)
    saved = saved_lists(KN1_LISTS, pooled=True)
    cuts = {name: pooled['cutoffs'][f'LOG+-{width}']['score']
            for name, width in [('K10', 10), ('K20', 20)]}
    scores = checked_scores(matrix, sessions, reference, pooled['fits']['LOG+'], index, meta, saved, POOLED, cuts)
    assert not saved
    assert all(sum(int(np.count_nonzero(values > cut)) for values in scores.values()) ==
               pooled['cutoffs'][f'LOG+-{width}']['train_n']
               for cut, width in zip(cuts.values(), cy1.WIDTHS, strict=True))
    summaries = {POOLED: publish(grid[0], scores, scores, POOLED, cuts['K10'],
                                pooled['reference_sha256'], index)}
    print(POOLED, summaries[POOLED], flush=True)
    del reference, scores

    saved = saved_lists(CY1_LISTS)
    high, close = (np.load(Path(snap['panel']) / f'{name}.npy', mmap_mode='r')[:len(days)]
                   for name in ('high', 'close'))
    for train, evaluate in (cy1.YEARS, cy1.YEARS[::-1]):
        frozen = archive['fits'][train]
        sessions = cy1.fit.day_slices(index, meta, (train,))
        lo, hi = min(sessions), max(sessions) + 1
        targets, _, _ = cy1.labels(days[lo:hi], rows, columns, high[lo:hi], close[lo:hi])
        train_rows, positive = cy1.fit_rows(index, sessions, {lo + d: c for d, c in targets.items()}, columns)
        assert positive.sum() == frozen['labels']['eligible'] and (~positive).sum() == frozen['negative']
        reference, digest = reference_ranks(matrix, train_rows[~positive])
        assert digest == frozen['check']['reference_sha256']
        cuts = {name: value[0] for name, value in frozen['cutoffs'].items()}
        training = checked_scores(matrix, sessions, reference, frozen['params'], index, meta, saved, train, cuts)
        joined = np.concatenate(list(training.values()))
        assert all(list(cy1.fit.capacity_cut(joined, len(sessions) * w)) == frozen['cutoffs'][f'K{w}']
                   for w in cy1.WIDTHS)
        validation = checked_scores(matrix, cy1.fit.day_slices(index, meta, (evaluate,)), reference,
                                    frozen['params'], index, meta, saved, train, cuts)
        summaries[evaluate] = publish(grid[1], validation, training, train, cuts['K10'], digest, index)
        print(train, '→', evaluate, summaries[evaluate], flush=True)
        del reference, training, validation
    assert not saved
    path = OUT / 'logits.npy'
    with path.open('xb') as out:
        np.save(out, grid, allow_pickle=False)
    files = (PF1_FITS, KN1_LISTS, CY1_FITS, CY1_LISTS)
    with (OUT / 'probabilities.json').open('x') as out:
        cy1.write_row(out, dict(folds=summaries, rows_sha256=Q.digest(days), columns_sha256=Q.digest(codes),
                               sources={str(p): Q.sha(p) for p in files}, logits_sha256=Q.sha(path),
                               data=meta['pins'], features_sha256=Q.sha(WORK / 'features.npy')))


if __name__ == '__main__':
    command, = sys.argv[1:]
    {'build': build, 'recover': recover}[command]()
