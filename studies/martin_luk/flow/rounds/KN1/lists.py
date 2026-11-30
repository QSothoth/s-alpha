"""Rebuild PF1 features and verify the three frozen watchlist variants."""
import gzip
from hashlib import sha256
import json
import mmap
import os
import resource
import sys

import numpy as np

from studies.martin_luk.flow.rounds.PF0 import models
from studies.martin_luk.flow.rounds.PF1 import build, fit

OUT = fit.OUT.with_name('kn1')
WORK = OUT / 'work'
ARCHIVE = fit.OUT
ARMS = {'K10': 'LOG+-10', 'K20': 'LOG+-20', 'L10': 'LOG-10'}


def reference(matrix, index, meta, sessions, fit_row):
    rows = np.concatenate([np.arange(sessions[d].start, sessions[d].stop)
                           for key in meta['union'] if (d := int(key)) in sessions])
    columns = {code: j for j, code in enumerate(meta['codes'])}
    hits = np.array([index['lookup'][int(day) - index['ixs'][0], columns[code]]
                     for day, codes in meta['union'].items() if int(day) in sessions
                     for code in codes if code in columns])
    hits = np.unique(hits[hits >= 0])
    positive = np.searchsorted(rows, hits)
    assert np.array_equal(rows[positive], hits)
    assert len(hits) == fit_row['positive'] and len(rows) - len(hits) == fit_row['negative']
    rows = np.delete(rows, positive)
    distributions = []
    digest = sha256()
    for i in range(len(models.TECHNICAL)):
        values = matrix[i, rows]
        ordered = np.sort(values[np.isfinite(values)])
        distributions.append(ordered)
        digest.update(len(ordered).to_bytes(8, 'little'))
        digest.update(ordered.tobytes())
        if i % 16 == 0:
            matrix._mmap.madvise(mmap.MADV_DONTNEED)
    assert digest.hexdigest() == fit_row['reference_sha256']
    return distributions


def score_lists():
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    meta = json.loads((WORK / 'index.json').read_text())
    fits = json.loads((ARCHIVE / 'fits.json').read_text())['folds']
    days, codes = meta['days'], meta['codes']
    assert days[-1] == '2025-12-31' and len(codes) == 3433
    with np.load(WORK / 'index.npz', allow_pickle=False) as source:
        index = dict(source)
    matrix = np.load(WORK / 'features.npy', mmap_mode='r', allow_pickle=False)
    with (gzip.open(ARCHIVE / 'watchlists.jsonl.gz', 'rt', encoding='utf-8') as archive,
          gzip.open(OUT / 'watchlists.jsonl.gz', 'xt', encoding='utf-8') as dest):
        for fold in ('2024', '2025', 'pooled'):
            fit_row = fits[fold]
            assert fit_row['train_years'] == list(fit.FOLDS[fold])
            training = fit.day_slices(index, meta, fit.FOLDS[fold])
            evaluation = training if fold == 'pooled' else fit.day_slices(index, meta, (fold,))
            assert fold == 'pooled' or training.keys().isdisjoint(evaluation)
            distributions = reference(matrix, index, meta, training, fit_row)
            params = {m: np.asarray(fit_row['fits'][m]) for m in ('LOG', 'LOG+')}
            for n, (d, sl) in enumerate(evaluation.items()):
                old = json.loads(next(archive))
                i = d - index['ixs'][0]
                assert index['ixs'][i] == d and index['p'][i] == d - 1
                day, cutoff, week = days[d], days[d-1], days[index['completed'][i]]
                assert (fold, day, cutoff, week) == tuple(old[k] for k in ('fold', 'day', 'cutoff', 'week'))
                assert week <= cutoff
                columns = np.flatnonzero(index['lookup'][i] >= 0)
                base, stages = models.design(matrix[:, sl], distributions)
                scores = {model: np.empty(len(base)) for model in params}
                for model, values in scores.items():
                    models.logistic_objective(base, stages, None, None, params[model],
                                              model == 'LOG+', scores=values)
                lists = {}
                for arm, key in ARMS.items():
                    values = scores[key.split('-')[0]]
                    cut = fit_row['cutoffs'][key]['score']
                    listed = [[codes[columns[j]], float(values[j])] for j in np.flatnonzero(values > cut)]
                    assert listed == old['lists'][key], (fold, day, arm)
                    lists[arm] = listed
                fit.pf0.dn.write_row(dest, dict(fold=fold, day=day, cutoff=cutoff, lists=lists))
                if n % 32 == 0:
                    matrix._mmap.madvise(mmap.MADV_DONTNEED)
            del distributions
            matrix._mmap.madvise(mmap.MADV_DONTNEED)
            print(f'{fold}: {len(evaluation)} sessions match all archived PF1 lists and scores', flush=True)
        assert not archive.readline()
    print('peak RSS MiB', resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, flush=True)


if __name__ == '__main__':
    if sys.argv[1:] == ['build']:
        build.OUT, build.WORK = OUT, WORK
        build.main()
    else:
        assert sys.argv[1:] == ['score']
        score_lists()
