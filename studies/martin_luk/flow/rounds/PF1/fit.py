"""Fit PF0 models and freeze an absolute list threshold for each capacity."""
import gzip
import hashlib
import json
import mmap
import resource
import tempfile

import numpy as np

from studies.martin_luk.flow.rounds.PF0 import features as pf0, models
from .build import OUT, OWN, WORK

METHODS = ('LR', 'LOG', 'LOG+', 'Compact', 'CompactBase')
WIDTHS = (10, 20, 40)
BASE = ('best_prior60_gain_pct', 'adr20_pct', 'dollar_vol20_M', 'ext_ema9_adr')
CONTEXT = (OWN, 'theme_strength_percentile')
FACTORS = (*BASE, *CONTEXT, 'low252_distance_pct', 'low20_lift', 'perf21_pct', 'perf63_pct')
EXTREMES = (*FACTORS, 'perf1_pct', 'perf5_pct', 'from_high252_pct', 'ibd_rs_percentile')
FI = {k: i for i, k in enumerate(pf0.NAMES)}
ARMS = tuple(f'{m}-{w}' for m in METHODS for w in WIDTHS)
FEATURE_COUNTS = dict(LR=7, LOG=105, Compact=len(BASE + CONTEXT) + len(pf0.STAGES),
                      CompactBase=len(BASE) + len(pf0.STAGES), **{'LOG+': 108})
FOLDS = {'pooled': ('2024', '2025'), '2024': ('2025',), '2025': ('2024',)}


def quantiles(x):
    x = x[np.isfinite(x)]
    return np.quantile(x, [.05, .50, .95], method='inverted_cdf').tolist() if len(x) else None


def probability(s):
    return 1 / (1 + np.exp(-s))


def capacity_cut(scores, wanted):
    # Each distinct score is a boundary. At a tie the entire tier moves together.
    values, counts = np.unique(scores, return_counts=True)
    sizes = len(scores) - np.cumsum(counts)
    values = np.r_[np.nextafter(values[0], -np.inf), values]
    sizes = np.r_[len(scores), sizes]
    distance = abs(sizes - wanted)
    chosen = int(np.flatnonzero(distance == distance.min())[-1])
    return float(values[chosen]), int(sizes[chosen])


def day_slices(index, meta, years):
    return {int(d): slice(int(a), int(b))
            for d, a, b in zip(index['ixs'], index['offsets'][:-1], index['offsets'][1:], strict=True)
            if meta['days'][d][:4] in years}


def known_longs(meta):
    rows, digest = pf0.r036_benchmark.ledger()
    assert digest == meta['ledger_sha256']
    return {s['code'] for s in meta['segments'].values()} | {
        code for row in rows if row['side'] == 'long'
        and (code := pf0.match(row['ticker'], meta['codes'])) is not None
    }


def row_for(matrix, own, name):
    return own if name == OWN else matrix[FI[name]]


def compact_rows(x, own, names):
    rows = [own if k == OWN else x[FI[k]] for k in (*names, *pf0.STAGES)]
    return np.stack(rows)


def compact_effects(names, reference, params):
    p = len(names)
    base_size, width = 1 + 3 * p, 1 + 2 * p
    phases = params[base_size:].reshape(len(pf0.STAGES), 4, width)
    effects = {}
    for i, name in enumerate(names, 1):
        a, b = params[i], params[p+i]
        distribution = reference[i-1]
        values = quantiles(distribution)
        rank = ((np.searchsorted(distribution, values, side='left') +
                 np.searchsorted(distribution, values, side='right')) / len(distribution) - 1)
        effects[name] = dict(
            values=values,
            coeff=[float(a), float(b), float(params[2*p+i])],
            contribution=(a*rank + b*(rank*rank-1/3)).tolist(),
            stage_linear_delta=phases[:, :, i].tolist(),
            stage_quadratic_delta=phases[:, :, p+i].tolist())
    return dict(features=effects, stage_intercepts=phases[:, :, 0].tolist())


def train(matrix, own, index, meta, sessions, train_years, reference_fold):
    labels = {int(d): codes for d, codes in meta['union'].items() if int(d) in sessions}
    fit_rows = np.concatenate([np.arange(sessions[d].start, sessions[d].stop) for d in labels])
    assert np.all(np.diff(fit_rows) > 0)
    x = np.empty((len(FI), len(fit_rows)), np.float32)
    for i in range(len(x)):
        x[i] = matrix[i, fit_rows]
    matrix._mmap.madvise(mmap.MADV_DONTNEED)
    by_code = {code: j for j, code in enumerate(meta['codes'])}
    label_rows = np.array([index['lookup'][d - index['ixs'][0], by_code[c]]
                           for d, codes in labels.items() for c in codes if c in by_code])
    hits = label_rows[label_rows >= 0]
    local = np.searchsorted(fit_rows, hits)
    assert np.array_equal(fit_rows[local], hits)
    y = np.zeros(len(fit_rows), bool)
    y[local] = True
    if reference_fold:
        assert (int(y.sum()), int((~y).sum()), len(labels)) == (
            reference_fold['train_positive'], reference_fold['train_market'], reference_fold['train_sessions'])
    lr = models.basic_models(x, y)
    if reference_fold:
        assert list(lr.values()) == reference_fold['model']
    self_history = own[fit_rows]
    intervals = {name: quantiles(row_for(x, self_history, name)[y]) for name in (*FACTORS, *pf0.STAGES)}
    reference = [np.sort(row[(~y) & np.isfinite(row)]) for row in x[:len(models.TECHNICAL)]]
    reference_digest = hashlib.sha256()
    for row in reference:
        reference_digest.update(len(row).to_bytes(8, 'little'))
        reference_digest.update(row.tobytes())
    compact = {}
    for method, names in (('Compact', BASE + CONTEXT), ('CompactBase', BASE)):
        rows = compact_rows(x, self_history, names)
        compact[method] = (names, rows, [np.sort(v[(~y) & np.isfinite(v)]) for v in rows[:len(names)]])
    del x
    # The pooled design is about 450 MiB. Its clean pages must be reclaimable
    # while the frozen training distributions and per-block input remain live.
    p = len(reference)
    stages = np.empty((len(fit_rows), len(pf0.STAGES)), np.intp)
    fits, checks, explanations = {}, {}, {}
    with tempfile.TemporaryFile(dir=WORK) as stream, tempfile.TemporaryFile(dir=WORK) as distributions:
        base = np.memmap(stream, mode='w+', dtype=np.float32, shape=(len(fit_rows), 1 + 3*p))
        for start in range(0, len(fit_rows), 8192):
            sl = slice(start, start + 8192)
            base[sl], stages[sl] = models.design(matrix[:, fit_rows[sl]], reference)
            matrix._mmap.madvise(mmap.MADV_DONTNEED)
            if start % 65536 == 0:
                base._mmap.madvise(mmap.MADV_DONTNEED)
        base.flush()
        base._mmap.madvise(mmap.MADV_DONTNEED)
        for values in reference:
            np.save(distributions, values, allow_pickle=False)
        reference.clear()
        print(train_years, 'design rows', len(fit_rows), flush=True)
        for method in ('LOG', 'LOG+'):
            fits[method], checks[method] = models.fit_logistic(base, stages, y, method == 'LOG+')
            if reference_fold:
                old = reference_fold['fit_checks'][method]
                assert abs(checks[method]['loss'] - old['loss']) < 1e-7
            print(train_years, method, checks[method], flush=True)
        del base
        distributions.seek(0)
        reference = [np.load(distributions, allow_pickle=False) for _ in range(p)]
    del stages
    compact_models = {}
    for method, (names, x, ref) in compact.items():
        base, stages = models.design(x, ref)
        fits[method], checks[method] = models.fit_logistic(base, stages, y, True)
        compact_models[method] = (names, ref)
        explanations[method] = compact_effects(names, ref, fits[method])
        print(train_years, method, checks[method], flush=True)
    provenance = dict(train_years=list(train_years), days=[meta['days'][d] for d in labels],
                      positive=int(y.sum()), negative=int((~y).sum()), reference_sha256=reference_digest.hexdigest(),
                      lr=list(lr.values()), fits={k: v.tolist() for k, v in fits.items()}, fit_checks=checks,
                      train_intervals=intervals, explanations=explanations)
    return lr, reference, fits, compact_models, provenance


def score(x, own, lr, reference, fits, compact):
    output = {'LR': models.basic_scores(x, lr)['LR']}
    base, stages = models.design(x, reference)
    for method in METHODS[1:]:
        if method in compact:
            names, ref = compact[method]
            base, stages = models.design(compact_rows(x, own, names), ref)
        result = np.empty(len(base))
        models.logistic_objective(base, stages, None, None, fits[method], method != 'LOG', scores=result)
        output[method] = result
    return output


def score_year(matrix, own, sessions, lr, reference, fits, compact):
    begin, end = next(iter(sessions.values())).start, list(sessions.values())[-1].stop
    scores = {m: np.empty(end - begin) for m in METHODS}
    for offset, s in enumerate(sessions.values(), 1):
        daily = score(matrix[:, s], own[s], lr, reference, fits, compact)
        for m, values in daily.items():
            scores[m][s.start - begin:s.stop - begin] = values
        if offset % 32 == 0:
            matrix._mmap.madvise(mmap.MADV_DONTNEED)
    matrix._mmap.madvise(mmap.MADV_DONTNEED)
    assert all(np.isfinite(v).all() for v in scores.values())
    return begin, scores


def main():
    meta = json.loads((WORK / 'index.json').read_text(encoding='utf-8'))
    prior = json.loads((OUT.parent / 'pf0/separability.json').read_text(encoding='utf-8'))
    with np.load(WORK / 'index.npz', allow_pickle=False) as source:
        index = dict(source)
    matrix = np.load(WORK / 'features.npy', mmap_mode='r', allow_pickle=False)
    own = np.load(WORK / 'own.npy', mmap_mode='r', allow_pickle=False)
    assert list(pf0.NAMES) == prior['features']
    assert matrix.shape == (len(FI), int(index['offsets'][-1])) and own.shape == (matrix.shape[1],)
    by_code = {c: j for j, c in enumerate(meta['codes'])}
    known = known_longs(meta)
    target_dates = {}
    for g in meta['segments'].values():
        for d in g['indices']:
            target_dates.setdefault(d, set()).add(g['code'])
    all_folds = {}
    with gzip.open(OUT / 'watchlists.jsonl.gz', 'wt', encoding='utf-8') as stream:
        for fold in ('2024', '2025', 'pooled'):
            training = FOLDS[fold]
            fit = day_slices(index, meta, training)
            test = fit if fold == 'pooled' else day_slices(index, meta, (fold,))
            old = None
            if fold != 'pooled':
                assert fit.keys().isdisjoint(test) and len(fit) + len(test) == len(index['ixs'])
                old = dict(prior['folds'][fold], train_sessions=prior['folds'][training[0]]['sessions'])
            lr, reference, fits, compact, manifest = train(matrix, own, index, meta, fit, training, old)
            begin, training_scores = score_year(matrix, own, fit, lr, reference, fits, compact)
            cutoffs = {}
            for m, scores in training_scores.items():
                for w in WIDTHS:
                    cut, n = capacity_cut(scores, len(fit) * w)
                    cutoffs[f'{m}-{w}'] = dict(score=cut, probability=float(probability(cut)),
                                              train_n=n, train_mean=n / len(fit))
            if fold == 'pooled':
                scores = training_scores
            else:
                begin, scores = score_year(matrix, own, test, lr, reference, fits, compact)
            del training_scores, reference, fits, compact
            masks = {a: scores[a.split('-')[0]] > cutoffs[a]['score'] for a in ARMS}
            extremes = {a: {k: [0, 0] for k in EXTREMES} for a in ARMS}
            check_scores = 0
            for d, sl in test.items():
                i = d - index['ixs'][0]
                assert index['ixs'][i] == d and index['p'][i] == d - 1
                assert index['completed'][i] <= d - 1
                relative = slice(sl.start - begin, sl.stop - begin)
                eligible = np.flatnonzero(index['lookup'][i] >= 0)
                assert np.array_equal(index['lookup'][i, eligible], np.arange(sl.start, sl.stop))
                symbols = [meta['codes'][j] for j in eligible]
                day = meta['days'][d]
                daily = {a: np.flatnonzero(v[relative]) for a, v in masks.items()}
                prior_targets = old['detail'].get(day, {}) if old else {}
                measured = set(target_dates.get(d, ())) | prior_targets.keys()
                target_pos = {c: (int(index['lookup'][i, by_code[c]]) if c in by_code else -1)
                              for c in measured}
                target_scores = {}
                for c, pos in sorted(target_pos.items()):
                    actual = {m: float(v[pos - begin]) if pos >= 0 else None for m, v in scores.items()}
                    if c in prior_targets:
                        for m in METHODS[:3]:
                            value = actual[m]
                            expected = prior_targets[c]['methods'][m]['score']
                            assert ((value is None and expected is None) or
                                    (value is not None and abs(value - expected) < 1e-5)), (day, c, m)
                            check_scores += 1
                    if c in target_dates.get(d, ()):
                        target_scores[c] = dict(scores=actual)
                lists = {}
                for a, ids in daily.items():
                    m = a.split('-')[0]
                    lists[a] = [[symbols[j], float(scores[m][relative][j])] for j in ids]
                for name in EXTREMES:
                    factor = row_for(matrix, own, name)[sl]
                    valid = np.flatnonzero(np.isfinite(factor))
                    low = valid[np.argsort(factor[valid], kind='stable')]
                    high = valid[np.argsort(-factor[valid], kind='stable')]
                    for a, members in daily.items():
                        n = len(members)
                        if n:
                            extremes[a][name][0] += int(np.isin(members, low[:n]).sum())
                            extremes[a][name][1] += int(np.isin(members, high[:n]).sum())
                pf0.dn.write_row(stream, dict(fold=fold, day=day, cutoff=meta['days'][d-1],
                    week=meta['days'][index['completed'][i]], targets=target_scores,
                    pool=len(eligible), lists=lists, known_matches={
                        a: sum(c in known for c, _ in v) for a, v in lists.items()},
                    dated_matches={a: sum(c in meta['union'].get(str(d), ()) for c, _ in v)
                                   for a, v in lists.items()}))
            profiles = {}
            for a, mask in masks.items():
                entries = int(mask.sum())
                profiles[a] = dict(entries=entries, ranges={})
                for name in (*FACTORS, *pf0.STAGES):
                    values = row_for(matrix, own, name)[begin:begin + len(mask)][mask]
                    bounds = manifest['train_intervals'][name]
                    valid = np.isfinite(values)
                    in_train = 0 if bounds is None else int(((values >= bounds[0]) & (values <= bounds[2])).sum())
                    profiles[a]['ranges'][name] = dict(listed=quantiles(values), valid=int(valid.sum()),
                                                       in_train=in_train)
                profiles[a]['extreme_overlap'] = extremes[a]
            matrix._mmap.madvise(mmap.MADV_DONTNEED)
            all_folds[fold] = dict(manifest, cutoffs=cutoffs, profiles=profiles,
                                   evaluation_sessions=len(test), checked_pf0_scores=check_scores)
            del scores, masks
    with (OUT / 'fits.json').open('w', encoding='utf-8') as stream:
        pf0.dn.write_row(stream, dict(folds=all_folds, rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


if __name__ == '__main__':
    main()
