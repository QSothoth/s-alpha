"""Refit the fixed PF1 ablations and the two isolated year models."""
from hashlib import sha256
from pathlib import Path
import mmap
import resource
from tempfile import TemporaryDirectory, TemporaryFile

import numpy as np

from studies.martin_luk.flow.rounds.CY1 import fit_lists as cy
from studies.martin_luk.flow.rounds.PF1.fit import capacity_cut, day_slices, quantiles

from .build import OUT, PREREG, WORK, pf0, q, require_limits, selected_input
from .families import FAMILIES, columns, models

YEARS = ('2024', '2025')
ARMS = {key: columns(mode, family) for key, mode, family in (
    ('full', 'full', ()),
    *((f'{mode}-{name}', mode, family) for name, family in FAMILIES.items()
      for mode in ('omit', 'only')),
)}
CROSS = {'forward': ('2024', '2025'), 'reverse': ('2025', '2024')}


class Features:
    def __init__(self, label):
        folder = WORK / label
        self.meta = q.read(folder / 'index.json')
        with np.load(folder / 'index.npz', allow_pickle=False) as source:
            self.index = dict(source)
        self.matrix = np.load(folder / 'features.npy', mmap_mode='r', allow_pickle=False)
        self.dates = self.meta['days']
        self.codes = self.meta['codes']
        self.columns = {c: i for i, c in enumerate(self.codes)}
        idx = self.index
        assert np.array_equal(idx['ixs'] - 1, idx['p']) and np.all(idx['completed'] <= idx['p'])
        assert self.matrix.shape == (len(pf0.NAMES), int(idx['offsets'][-1]))
        self.sessions = day_slices(idx, self.meta, YEARS)

    def rows(self, targets):
        use = {d: names for d, names in targets.items() if d in self.sessions}
        ids, y = cy.fit_rows(self.index, self.sessions, use, self.columns)
        return ids, y, list(use)

    def lookup(self, day):
        return self.index['lookup'][day - self.index['ixs'][0]]


def pooled_targets(legs, ledger, data):
    targets = {}
    for g in legs:
        for d in range(g['first'], (g['first'] + g['peak']) // 2 + 1):
            targets.setdefault(d, set()).add(g['code'])
    by_day = {day: d for d, day in enumerate(data.dates)}
    for row in ledger:
        if row['side'] == 'long' and row['entry_date']:
            code = pf0.match(row['ticker'], data.columns) or pf0.full_code(row['ticker'], 'us')
            targets.setdefault(by_day[row['entry_date']], set()).add(code)
    return dict(sorted(targets.items()))


def year_targets(year, ledger, full, high, close):
    dates = [d for d in full.sessions if full.dates[d].startswith(year)]
    lo, hi = dates[0], dates[-1] + 1
    targets, legs, censored = cy.labels(full.dates[lo:hi], ledger, full.columns, high[lo:hi], close[lo:hi])
    assert all(g['known_on'].startswith(year) for g in legs)
    return {lo + d: names for d, names in targets.items()}, legs, censored


def reference(data, market):
    result, digest = [], sha256()
    for i in range(len(models.TECHNICAL)):
        row = data.matrix[i, market]
        sorted_row = np.sort(row[np.isfinite(row)])
        result.append(sorted_row)
        digest.update(len(sorted_row).to_bytes(8, 'little'))
        digest.update(sorted_row.tobytes())
        data.matrix._mmap.madvise(mmap.MADV_DONTNEED)
    return result, digest.hexdigest()


def feature_profiles(data, ids, y):
    records = {}
    for i, name in enumerate(pf0.NAMES):
        own = data.matrix[i, ids[y]]
        market = data.matrix[i, ids[~y]]
        valid = own[np.isfinite(own)]
        records[name] = dict(own=quantiles(own), market=quantiles(market),
                             observed=[float(valid.min()), float(valid.max())] if len(valid) else None,
                             missing=int((~np.isfinite(own)).sum()),
                             curve=pf0.likelihood.curve(market, own, 10))
        if name in pf0.STAGES:
            records[name]['states'] = {
                k: [int((v == k).sum()) for v in (own, market)] for k in range(3)}
        data.matrix._mmap.madvise(mmap.MADV_DONTNEED)
    return records


def canonical(data, ids, refs, stream):
    p = len(refs)
    base = np.memmap(stream, mode='w+', dtype=np.float32, shape=(len(ids), 3*p+1))
    states = np.empty((len(ids), len(pf0.STAGES)), dtype=np.intp)
    for start in range(0, len(ids), 8192):
        sl = slice(start, start+8192)
        base[sl], states[sl] = models.design(data.matrix[:, ids[sl]], refs)
        base._mmap.madvise(mmap.MADV_DONTNEED)
        data.matrix._mmap.madvise(mmap.MADV_DONTNEED)
    base.flush()
    base._mmap.madvise(mmap.MADV_DONTNEED)
    return base, states


def design_columns(keep, total):
    return [0, *(1 + j for block in range(3) for j in (i + block*total for i in keep))]


def fit_models(data, ids, labels, refs, recipes, archived=None):
    p = len(refs)
    with TemporaryFile(dir=WORK) as storage:
        base, states = canonical(data, ids, refs, storage)
        for name, (keep, stage) in recipes.items():
            recipe = design_columns(keep, p)
            if archived is not None and name == 'full':
                yield name, (keep, stage, np.asarray(archived['fits']['LOG+']), archived['fit_checks']['LOG+'])
                continue
            if len(keep) == p:
                params, check = models.fit_logistic(base, states, labels, stage)
            else:
                with TemporaryFile(dir=WORK) as stream:
                    subset = np.memmap(stream, mode='w+', dtype=np.float32, shape=(len(base), len(recipe)))
                    for offset in range(0, len(base), models.BLOCK):
                        sl = slice(offset, offset + models.BLOCK)
                        subset[sl] = base[sl][:, recipe]
                        if offset % (8 * models.BLOCK) == 0:
                            base._mmap.madvise(mmap.MADV_DONTNEED)
                            subset._mmap.madvise(mmap.MADV_DONTNEED)
                    subset.flush()
                    base._mmap.madvise(mmap.MADV_DONTNEED)
                    params, check = models.fit_logistic(subset, states, labels, stage)
                    del subset
            print(name, check, 'RSS MiB', rss(), flush=True)
            yield name, (keep, stage, params, check)


def score(data, sessions, refs, fitted, folder):
    outputs = {name: np.lib.format.open_memmap(folder / f'{name}.npy', mode='w+',
              dtype=np.float32, shape=(len(data.dates), len(data.codes))) for name in fitted}
    for grid in outputs.values():
        grid[:] = np.nan
        grid._mmap.madvise(mmap.MADV_DONTNEED)
    values = {name: [] for name in fitted}
    p = len(refs)
    recipes = {name: design_columns(keep, p) for name, (keep, _, _, _) in fitted.items()}
    for offset, (d, sl) in enumerate(sessions.items()):
        base, states = models.design(data.matrix[:, sl], refs)
        stocks = np.flatnonzero(data.lookup(d) >= 0)
        assert np.array_equal(data.lookup(d)[stocks], np.arange(sl.start, sl.stop))
        for name, (_, use_stages, params, _) in fitted.items():
            raw = np.ascontiguousarray(base[:, recipes[name]]) if len(recipes[name]) < base.shape[1] else base
            rank = np.empty(len(raw), dtype=np.float32)
            models.logistic_objective(raw, states, None, None, params, use_stages, scores=rank)
            assert np.isfinite(rank).all()
            outputs[name][d, stocks] = rank
            values[name].append(rank)
        if offset % 16 == 0:
            data.matrix._mmap.madvise(mmap.MADV_DONTNEED)
            for grid in outputs.values():
                grid._mmap.madvise(mmap.MADV_DONTNEED)
    for grid in outputs.values():
        grid.flush()
    data.matrix._mmap.madvise(mmap.MADV_DONTNEED)
    return values


def rss():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def run_fit(name, training, evaluation, targets, season, recipes, pooled=None):
    ids, y, label_days = training.rows(targets)
    train_dates = {d: sl for d, sl in training.sessions.items() if training.dates[d][:4] in season}
    assert len(ids) > y.sum() > 0 and all(d in train_dates for d in label_days)
    refs, fingerprint = reference(training, ids[~y])
    profiles = feature_profiles(training, ids, y) if pooled is not None else None
    if pooled is not None:
        assert fingerprint == pooled['reference_sha256']
        assert (y.sum(), (~y).sum()) == (pooled['positive'], pooled['negative'])
    print(f'{name}: {len(label_days)} label days, {y.sum()} positive, {(~y).sum()} negative', flush=True)
    fitted = dict(fit_models(training, ids, y, refs, recipes, pooled))
    folder = WORK / f'scores-{name}'
    folder.mkdir(exist_ok=False)
    if season == YEARS:
        scores = score(training, train_dates, refs, fitted, folder)
    else:
        with TemporaryDirectory(dir=WORK) as scratch:
            scores = score(training, train_dates, refs, fitted, Path(scratch))
        test_dates = {d: sl for d, sl in evaluation.sessions.items() if evaluation.dates[d][:4] not in season}
        assert train_dates.keys().isdisjoint(test_dates)
        score(evaluation, test_dates, refs, fitted, folder)
    results = {}
    for arm, day_scores in scores.items():
        # Cast to float64 before taking nextafter, as PF1 does.
        cut, n = capacity_cut(np.concatenate(day_scores, dtype=np.float64), 10 * len(train_dates))
        params, check = fitted[arm][2:]
        results[arm] = dict(cut=cut, training_width=n / len(train_dates), params=params.tolist(), fit=check)
    # All PF1 complete-model logits and their cutoff are independently checked against AD1 at replay.
    if pooled is not None:
        assert results['full']['cut'] == pooled['cutoffs']['LOG+-10']['score']
    return dict(season=season, scores=results, profiles=profiles, positive=int(y.sum()),
                negative=int((~y).sum()), reference_sha256=fingerprint, warmup=training.meta['warmup_from'],
                cutoff_sessions=[training.dates[d] for d in train_dates],
                fit_sessions=[training.dates[d] for d in label_days])


def main():
    require_limits()
    assert PREREG.read_bytes() == (OUT / PREREG.name).read_bytes()
    directory, snap = selected_input()
    q.OUT = OUT
    q.guard(directory, (WORK.resolve(),))
    full, cold = Features('full'), Features('cold')
    labels = q.read(WORK / 'labels.json')
    assert labels['days'] == full.dates == cold.dates and labels['codes'] == full.codes == cold.codes
    assert labels['pins'] == full.meta['pins'] == cold.meta['pins']
    assert labels['ledger_sha'] == full.meta['ledger_sha256'] == cold.meta['ledger_sha256']
    history = q.read(OUT.parent / 'pf1/fits.json')['folds']['pooled']
    high, close = (np.load(Path(snap['panel']) / f'{field}.npy', mmap_mode='r', allow_pickle=False)
                   for field in ('high', 'close'))
    results = {}
    # Separate files preserve completed fits if a later stage exits.
    for name, (train, test) in CROSS.items():
        assert train != test
        targets, legs, censored = year_targets(train, labels['rows'], full, high, close)
        matrix = full if name == 'forward' else cold
        info = run_fit(name, matrix, full, targets, (train,), {'full': ARMS['full']})
        info.update(clean_legs=legs, censored_anchors=censored)
        if name == 'forward':
            archive = q.read(OUT.parent / 'cy1/fits.json')['fits'][train]
            assert info['reference_sha256'] == archive['check']['reference_sha256']
            assert info['scores']['full']['cut'] == archive['cutoffs']['K10'][0]
            assert info['scores']['full']['params'] == archive['params']
        results[name] = info
    targets = pooled_targets(labels['legs'], labels['rows'], full)
    results['pooled'] = run_fit('pooled', full, full, targets, YEARS, ARMS, history)
    results['rss_mib'] = rss()
    assert results['rss_mib'] <= 700
    with (OUT / 'fits.json').open('x', encoding='utf-8') as stream:
        pf0.dn.write_row(stream, results)


if __name__ == '__main__':
    main()
