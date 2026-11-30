"""Fit and freeze E2E18 ranks on pinned 2024–25 data."""
from collections import defaultdict
import hashlib
import os
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.AD1.prepare import OUT as AD1
from studies.martin_luk.flow.rounds.E2E2.diagnose import INDEX_FILES, market_inputs
from studies.martin_luk.flow.rounds.E2E6.pool import Book, completed_week_location, strength_rank, week_ends
from studies.martin_luk.flow.rounds.E2E7.pool import clean
from studies.martin_luk.flow.rounds.E2E8.measure import OUT as E8, ea, pools
from studies.martin_luk.flow.rounds.PF0 import features as pf0, models
from studies.martin_luk.flow.rounds.PF1 import build as pf1_build, fit as pf1

ROOT = Path(__file__).resolve().parent
OUT = E8.with_name('e2e18')
TASK = OUT.parent/'task-e2e18-lowdim.md'
RANKS = OUT/'ranks.npz'
FITS = OUT/'fit.json'
CORE = ('adr', 'strength', 'week', 'ema9', 'own5', 'peer')
OPTIONS = ('ema21', 'etf', 'stock', 'weak_ema9')
NAMES = CORE + OPTIONS
ZERO = 'D0'
LOW = 'D1'
HIGH = 'D2'
MAIN = (ZERO, LOW, HIGH)


def load():
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    assert (ROOT/'PREREG_CN.md').read_bytes() == (OUT/'PREREG_CN.md').read_bytes()
    pf0.dn.resources(OUT)
    seal = ea.reading(E8/'manifest.json')
    guard = ea.Q.guard

    def local_guard(directory, extra_arrays=()):
        guard(directory, (*extra_arrays, AD1/'logits.npy', RANKS))

    with patch.object(ea.Q, 'guard', local_guard):
        context, stages, panel = ea.load()
    ea.Q.OUT = OUT
    assert context['pins'] == seal['pins']
    feature = ea.Features(panel)
    original = ea.reading(E8.with_name('e2e2')/'manifest.json')
    assert original['pins'] == seal['pins'] and original['masks'] == seal['masks']
    assert {str(p): ea.Q.sha(p) for p in INDEX_FILES.values()} == original['benchmarks']
    return context, stages, panel, feature, original['limits'], seal


def supply(context, stages, panel, feature, limits):
    start, end = (context['di'][d] for d in ea.PERIOD)
    dates = range(start, end+1)
    close = panel['close']
    book, pending = Book({}, {}, {}), {}
    with np.errstate(all='ignore'):
        weeks = completed_week_location(close, panel['high'], panel['low'], week_ends(context['days']))
    strength = np.full(close.shape, np.nan, dtype=np.float32)
    region = context['regime_cache']
    for d in dates:
        p = d-1
        rank = strength_rank(close, p)
        watch = clean(feature.adr[p], feature.tv20[p], rank, limits['adr_low'], limits['adr_high'], .70)
        flags = feature.eligible(panel, region, stages.market, d, limits)
        book.add(d, watch, dict(flags, main=True))
        prior = watch & flags['near'] & flags['shape'] & (panel['low'][p] > 0) & (panel['high'][p] > panel['low'][p])
        pending[d] = dict.fromkeys(map(int, np.flatnonzero(prior)), 'A')
        strength[d, watch] = rank[watch]
    frozen = ea.reading(E8.with_name('e2e7')/'preflight.json')['daily']['C1']
    assert {context['days'][d]: r for d, r in book.counts.items()} == frozen
    return dates, book, pending, strength, weeks


def timely(leg):
    return range(leg['first'], (leg['first'] + leg['peak'])//2+1)


def stratify(legs, phase):
    strata = defaultdict(list)
    for leg in sorted(legs, key=lambda leg: (leg['first'], leg['key'])):
        strata[int(phase[leg['first']-1])].append(leg)
    quotas = {p: 12*len(group)//28 for p, group in strata.items()}
    for p in sorted(strata, key=lambda p: (-(12*len(strata[p]) % 28), p)):
        if sum(quotas.values()) < 12 and 2*(quotas[p]+1) <= len(strata[p]):
            quotas[p] += 1
    assert sum(quotas.values()) == 12
    return [[leg for p, group in sorted(strata.items()) for leg in group[fold:2*quotas[p]:2]]
            for fold in (0, 1)]


def exact_candidates(panel, feature, book, dates):
    no_scores = np.broadcast_to(np.nan, panel['close'].shape)
    order = ea.orders(panel, feature, book.signals, no_scores, 'E-a', False, None, {}, None)
    return {d: [row[1] for row in order(d, None, {}, ())] for d in dates}


def ranking(values, candidates, codes):
    return sorted(candidates, key=lambda j: (-float(values[j]) if np.isfinite(values[j]) else float('inf'), codes[j]))


def daily_ranks(grid, candidates, codes):
    return {d: {j: n for n, j in enumerate(ranking(grid[d], items, codes), 1)}
            for d, items in candidates.items()}


def hit_count(grid, legs, candidates, context):
    columns, codes = context['ci'], context['codes']
    hits = set()
    for leg in legs:
        j = columns[leg['code']]
        for d in timely(leg):
            if j in ranking(grid[d], candidates[d], codes)[:4]:
                hits.add(leg['key'])
                break
    return len(hits)


def rows_for(index, dates, context, training, testing, extra=None):
    columns = context['ci']
    labels, excluded = defaultdict(set), defaultdict(set)
    for legs, target, window in ((training, labels, timely),
                                 (testing, excluded, lambda g: range(g['first']-1, g['peak']+1))):
        for g in legs:
            for d in window(g):
                target[d].add(columns[g['code']])
    for d, names in (extra or {}).items():
        labels[d].update(columns[c] for c in names if c in columns)
    ids, positive = [], []
    for d, names in sorted(labels.items()):
        keep = index['lookup'][d-dates.start]
        deny = excluded[d]
        admitted = [j for j in np.flatnonzero(keep >= 0) if j not in deny]
        ids.extend(keep[admitted])
        positive.extend(j in names for j in admitted)
    ids, positive = np.asarray(ids), np.asarray(positive, dtype=bool)
    denied = {int(index['lookup'][d-dates.start, j]) for d, names in excluded.items() if d in dates
              for j in names} - {-1}
    assert denied.isdisjoint(ids) and positive.any()
    return ids, positive, dict(positive=int(positive.sum()), negative=int((~positive).sum()),
                              excluded=len(denied), fit_days=len(labels),
                              row_sha256=hashlib.sha256(ids.tobytes()+positive.tobytes()).hexdigest())


def design_inputs(data, context, panel, feature, strength, weeks, phase):
    x = data['values']
    raw = np.empty((len(NAMES), x.shape[1]), np.float32)
    phases = np.empty(x.shape[1], dtype=np.int8)
    cols_by_day = []
    for i, d in enumerate(data['ixs']):
        p = d-1
        cols = np.flatnonzero(data['lookup'][i] >= 0)
        cols_by_day.append(cols)
        sl = slice(data['offsets'][i], data['offsets'][i+1])
        assert data['p'][i] == p and data['completed'][i] <= p
        close = panel['close']
        samples = close[p-65:p+1, cols]
        adr = feature.adr[p, cols]
        with np.errstate(all='ignore'):
            returns = 100*(pf0.si.divide(samples[5:], samples[:-5])-1)
            ext = [(close[p, cols]/panel[line][p, cols]-1)/adr for line in ('e9', 'e21')]
        raw[:, sl] = (adr, strength[d, cols], weeks[d, cols], ext[0],
                      pf1_build.own_rank(returns[-1], returns[:-1]),
                      context['regime_cache'].theme_score[p, cols], ext[1],
                      x[pf1.FI['etf_stage'], sl], x[pf1.FI['stock_stage'], sl], ext[0])
        phases[sl] = phase[p]
    return raw, phases, cols_by_day


def preferences(raw, phase, ids, y, train, data, context, dates):
    positive = ids[y]
    centers = np.nanmedian(raw[:, positive], axis=1)
    scales = np.diff(np.nanquantile(raw[:, ids], [.25, .75], axis=1), axis=0)[0]
    scales = np.where(np.isfinite(scales) & (scales > 0), scales, 1.)
    peer = NAMES.index('peer')
    own = set(map(int, positive))
    support = defaultdict(set)
    for g in train:
        j = context['ci'][g['code']]
        for d in timely(g):
            i = int(data['lookup'][d-dates.start, j])
            if i in own and np.isfinite(raw[peer, i]):
                support[int(phase[i])].add(g['key'])
    per_phase = {}
    base = np.zeros((raw.shape[1], len(NAMES)), dtype=np.float32)
    for i, row in enumerate(raw):
        center = centers[i]
        if i == peer:
            per_phase = {p: float(np.nanmedian(row[positive[phase[positive] == p]]))
                         if len(support[p]) >= 3 else float(center) for p in range(3)}
            center = np.array(list(per_phase.values()))[phase]
        if NAMES[i] == 'weak_ema9':
            base[:, i] = base[:, NAMES.index('ema9')]*phase/2
        else:
            base[:, i] = np.nan_to_num(1-np.minimum(abs(row-center)/scales[i], 1), nan=0.)
    return base, dict(centers=dict(zip(NAMES, map(float, centers))),
                      scales=dict(zip(NAMES, map(float, scales))), peer_center=per_phase)


def as_grid(scores, data, columns, strength):
    grid = np.full(strength.shape, np.nan, dtype=np.float32)
    grid[np.isfinite(strength)] = 0.
    for i, d in enumerate(data['ixs']):
        grid[d, columns[i]] = scores[data['offsets'][i]:data['offsets'][i+1]]
    return grid


def low_fit(names, design, ids, y):
    selected = [NAMES.index(k) for k in names]
    x = np.ones((len(ids), len(selected)+1), dtype=np.float32)
    x[:, 1:] = design[np.ix_(ids, selected)]
    params, checks = models.fit_logistic(x, None, y, False)
    effective = np.maximum(params[1:], 0.)
    scores = design[:, selected] @ effective.astype(np.float32)
    return scores, dict(coefs=dict(zip(names, params[1:].tolist())),
                        effective=dict(zip(names, effective.tolist())), intercept=float(params[0]), checks=checks)


def high_fit(x, ids, y):
    ref = [np.sort(v[np.isfinite(v)]) for row in x[:len(models.TECHNICAL)] for v in [row[ids[~y]]]]
    base, stages = models.design(x[:, ids], ref)
    params, check = models.fit_logistic(base, stages, y, True)
    del base, stages
    scores = np.empty(x.shape[1], dtype=np.float32)
    for start in range(0, len(scores), models.BLOCK):
        sl = slice(start, start+models.BLOCK)
        base, stages = models.design(x[:, sl], ref)
        models.logistic_objective(base, stages, None, None, params, True, scores=scores[sl])
    return scores, dict(params=params.tolist(), checks=check)


def fold_rows(legs, training, phase, context):
    keys = {g['key'] for g in training}
    return [dict(key=g['key'], code=g['code'], start=context['days'][g['first']],
                 phase=int(phase[g['first']-1]), train=g['key'] in keys) for g in legs]


def main():
    started = perf_counter()
    assert not FITS.exists() and not RANKS.exists()
    context, stages, panel, feature, limits, seal = load()
    dates, book, _, strength, weeks = supply(context, stages, panel, feature, limits)
    days, codes, legs = (context['days'], context['codes'], context['snap']['legs'])
    _, below = market_inputs(days)
    phase = np.add(below['QQQ'], below['IWM'])
    train = stratify(legs, phase)
    tests = [[g for g in legs if g not in group] for group in train]
    assert all(len(group) == 16 for group in tests) and not any(g in train[1] for g in train[0])
    q = ea.Q
    frozen = ea.reading(pf0.OUT/'separability.json')
    bars = {name: pf0.etf_bars(path, days) for name, path in pf0.INDEX_FILES.items()}
    hashes = {k: hashlib.sha256(np.stack(tuple(v.values())).tobytes()).hexdigest() for k, v in bars.items()}
    assert hashes == frozen['index_hashes']
    folder = Path(context['snap']['panel'])
    pf_panel = {k: (panel[name] if name in panel else np.load(folder/f'{name}.npy', mmap_mode='r')[:len(days)])
                for k, name in pf0.BARS.items()}
    pf_panel['codes'] = codes
    _, _, ledger, _ = pf0.targets(context['snap'], context['rows'], codes,
                                  ea.reading(OUT.parent/'dk2/upstream.json')['choices']['DK2-a']['cases'])
    source_eligibility = pf0.eligible

    def eligible(pf_panel, p, turnover):
        return source_eligibility(pf_panel, p, turnover) & book.watch[p+1]

    candidates = exact_candidates(panel, feature, book, dates)
    with patch.multiple(pf0, AUDIT=set(), OUT=OUT, eligible=eligible):
        # PF0 keeps full market context for the cross-section and materializes C1 rows only.
        data = pf0.build(context['snap'], pf_panel, dict.fromkeys(dates, ()), bars, matrix_limit_mib=120)
    raw, phases, columns = design_inputs(data, context, panel, feature, strength, weeks, phase)
    scores, fits, search, prepared = {}, {}, [], {}
    def expand(s):
        return as_grid(s, data, columns, strength)

    for fold, tr, te in zip(('F1', 'F2', 'pooled'), (*train, legs), (*tests, legs), strict=True):
        ids, y, receipt = rows_for(data, dates, context, tr, [] if fold == 'pooled' else te,
                                   ledger if fold == 'pooled' else None)
        base, centers = preferences(raw, phases, ids, y, tr, data, context, dates)
        prepared[fold] = (base, ids, y, te)
        fits[fold] = dict(training=receipt, transforms=centers, split=fold_rows(legs, tr, phase, context))
        if fold != 'pooled':
            out, fitted = high_fit(data['values'], ids, y)
            scores[f'{fold}-{HIGH}'] = expand(out)
            fits[fold][HIGH] = fitted
        print(fold, receipt, flush=True)

    def measure(names):
        hits = {}
        for fold in ('F1', 'F2'):
            base, ids, y, te = prepared[fold]
            out, _ = low_fit(names, base, ids, y)
            hits[fold] = hit_count(expand(out), te, candidates, context)
        search.append(dict(names=names, hits=hits))
        return sum(hits.values())

    names = CORE
    best, best_hits = names, measure(names)
    while len(names) < len(NAMES):
        options = [(measure((*names, addition)), addition) for addition in OPTIONS if addition not in names]
        count, choice = max(options, key=lambda item: item[0])
        names = (*names, choice)
        if count > best_hits:
            best, best_hits = names, count
    for fold, (base, ids, y, te) in prepared.items():
        for key, names in [(LOW, best), *[(f'omit-{k}', tuple(n for n in best if n != k)) for k in best]]:
            out, fitted = low_fit(names, base, ids, y)
            grid = expand(out)
            fits[fold][key] = dict(fitted, hits=hit_count(grid, te, candidates, context))
            if key == LOW or fold == 'pooled':
                scores[f'{fold}-{key}'] = grid
    # Verify a ranking input with individually truncated bars for each selected audit symbol.
    samples = []
    assert context['ledger_sha'] == frozen['ledger_sha256']
    ends = week_ends(days)
    for g in legs[::6]:
        d, j = g['first'], context['ci'][g['code']]
        p = d-1
        sample_close = panel['close'][:d, j]
        rank = strength_rank(panel['close'][:d], p)[j]
        if book.watch[d][j]:
            assert np.isclose(rank, strength[d, j])
        for k in ('e9', 'e21'):
            calc = pf0.si.ema(sample_close.astype(float), int(k[1:]))[-1]
            assert np.isclose(calc, panel[k][p, j], rtol=1e-5)
        prefix = [np.r_[panel[k][:d, j], np.nan][:, None] for k in ('close', 'high', 'low')]
        week = completed_week_location(*prefix, ends[ends < d])
        np.testing.assert_allclose(week[-1, 0], weeks[d, j], rtol=1e-5)
        samples.append(dict(key=g['key'], decision=days[d], cutoff=days[p], ema=True,
                            strength=bool(book.watch[d][j]), completed_before=days[data['completed'][d-dates.start]]))
    scores['strength'] = strength
    np.savez_compressed(RANKS, **scores)
    pools.DUMP(FITS, dict(fits=fits, selected=best, search=search, samples=samples, pins=context['pins'],
                         rank_sha256=q.sha(RANKS), indexes=hashes, period=ea.PERIOD,
                         seconds=perf_counter()-started, peak_rss_mib=pools.peak_rss()))
    print(f'Selected {best} with {best_hits} held-out hits; RSS {pools.peak_rss():.1f} MiB', flush=True)


if __name__ == '__main__':
    main()
