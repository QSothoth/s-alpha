"""Replay the locked SL7 rank blends on the selection snapshot."""
import argparse
from dataclasses import asdict, replace
import mmap
import os
from pathlib import Path
from statistics import fmean
from tempfile import TemporaryDirectory

import numpy as np

from studies.trader_replication.standard_indicators import midrank

from . import cache, fz2, replay, sl5, sl6, sl6_fit, xsection
from .gt1 import pair, paired_stats
from .guard import JOBS, read_json, sha256

OUT = JOBS / 'sl7'
PREREG_SHA = '983bcab9875974f24a404f4a561312081a4e033c277ec36f08bba5916d40047f'
BLEND, STOP_BLEND, NB = 'B-50', 'B-nb+stop', 'U-nb-11'
L1_BLEND = 'B-50-L1'
BASES = {BLEND: fz2.MODEL, STOP_BLEND: fz2.MODEL, NB: fz2.MODEL, L1_BLEND: 'Sa_C50'}
MAIN_NAMES = (BLEND, STOP_BLEND, NB)
BIN_NAMES = ('<1%', '1–<3.5%, ≤½ ADR', '3.5–5%, ≤½ ADR', '1–5%, >½ ADR', '>5%')


def seal_for(out):
    if os.environ.get('RFLOW_SELECTION_ONLY') != '1' or not os.environ.get('RFLOW_LAB_OPEN_LOG'):
        raise RuntimeError('SL7 requires selection-only mode and open auditing')
    if not out.is_relative_to(OUT) or sha256(OUT/'PREREG_CN.md') != PREREG_SHA:
        raise ValueError('Invalid SL7 output directory or preregistration')
    return sl6.locks()


def stop_bins(close, low, adr):
    valid = (np.isfinite(close) & np.isfinite(low) & np.isfinite(adr)
             & (close >= low) & (low > 0.) & (adr > 0.))
    width = np.full(len(close), np.nan)
    width[valid] = 100 * (close[valid] - low[valid]) / close[valid]
    return np.select(
        (width < 1., width > 5., width > adr/2, width < 3.5, valid),
        (0, 4, 3, 1, 2), default=-1).astype(np.int8)


def stop_input(full, panel, directory):
    def prices(name):
        path = panel / f'{name}.npy'
        assert sha256(path) == full.meta['pins'][str(path.relative_to(directory))]
        return np.load(path, mmap_mode='r', allow_pickle=False)

    close, low = map(prices, ('close', 'low'))
    adr = full.manifest['columns'].index('adr20_pct')
    result = np.empty(full.matrix.shape[1], dtype=np.int8)
    for day, span in full.sessions.items():
        stocks = np.flatnonzero(full.lookup(day) >= 0)
        prior = int(full.index['p'][day - full.index['ixs'][0]])
        assert prior == day - 1
        result[span] = stop_bins(close[prior, stocks], low[prior, stocks], full.matrix[adr, span])
    return result


def stop_fit(stop, days, ids, labels, eligible):
    def counts(bins):
        return np.bincount(bins[bins >= 0], minlength=len(BIN_NAMES))

    pool = np.zeros(len(BIN_NAMES), dtype=np.int64)
    size = 0
    for span in days.values():
        bins = stop[span][eligible[span]]
        pool += counts(bins)
        size += len(bins)
    targets = stop[ids[labels]]
    positive = counts(targets)
    log_ratio = np.log(((positive+1)/(positive.sum()+len(BIN_NAMES))) /
                       ((pool+1)/(pool.sum()+len(BIN_NAMES))))
    return dict(pool=pool.tolist(), positive=positive.tolist(), log_ratio=log_ratio.tolist(),
                missing_pool=int(size-pool.sum()), missing_positive=int(len(targets)-positive.sum()))


def logits(values, refs, params, liquidity_square, selected=(), ratios=()):
    block, states = cache.design(values, refs, True, liquidity_square)
    result = np.empty(values.shape[1], dtype=np.float32)
    cache.logistic.logistic_objective(block, states, None, None, params, True, scores=result)
    for i, ratio in zip(selected, ratios, strict=True):
        raw = values[i]
        finite = np.isfinite(raw)
        bins = sl6_fit.bins(sl6_fit.static_rank(raw[finite], refs[i]), len(refs[i]))
        result[finite] += ratio[bins]
    assert np.isfinite(result).all()
    return result


def frozen_grid(asset):
    path = Path(asset['score_grid'])
    assert sha256(path) == asset['score_grid_sha256']
    return np.load(path, mmap_mode='r', allow_pickle=False)


def fit_fold(out, full, context, panel, fold, eligible, stop, assets):
    model = fz2.FIT_MODEL
    asset = assets[f'{fold}/{model}']
    (columns, indexes, refs, digest, days, ids, labels, sessions, censored, selected, positives,
     _) = sl6_fit.train_data(full, context, panel, fold, model, eligible, asset)
    ratios = [np.asarray(b['log_ratio'])
              for b in sl6_fit.fit_nb(full, indexes, refs, days, selected, positives, eligible)]
    stop_record = stop_fit(stop, days, ids, labels, eligible)
    stop_ratio = np.asarray(stop_record['log_ratio'])
    liquidity_square = bool(asset['liquidity_square_option'])
    lr_params = np.asarray(asset['fit']['params'])
    nb_params = lr_params.copy()
    nb_params[1+np.asarray(selected)] = 0.
    nb_params[1+len(refs)+np.asarray(selected)] = 0.
    lr_grid = frozen_grid(asset)
    pooled = fold == 'pooled'
    names = list(MAIN_NAMES)
    if pooled:
        l1 = assets['pooled/S-a']
        l1_grid = frozen_grid(l1)
        names.append(L1_BLEND)
    paths = {name: out/f'{fold}-{name}.npy' for name in names}
    shape = (len(full.dates), len(full.codes))
    grids = {name: np.lib.format.open_memmap(path.with_suffix('.tmp'), mode='w+', dtype=np.float32, shape=shape)
             for name, path in paths.items()}
    for grid in grids.values():
        grid[:] = np.nan
    training = {name: [] for name in names}
    for n, (day, span) in enumerate(full.sessions.items()):
        stocks = np.flatnonzero(full.lookup(day) >= 0)
        values = full.matrix[indexes, span]
        use = eligible[span]
        narrow = stocks[use]
        raw = values[:, use]
        nb = logits(raw, refs, nb_params, liquidity_square, selected, ratios)
        on_train = day in days
        if pooled or not on_train:
            np.testing.assert_array_equal(np.flatnonzero(np.isfinite(lr_grid[day])), narrow)
            lr = lr_grid[day, narrow]
        else:
            lr = logits(raw, refs, lr_params, liquidity_square)
        lr_rank = midrank(lr)
        stop_group = stop[span][use]
        with_stop = nb + np.r_[stop_ratio, 0.][stop_group]
        scores = {NB: nb, BLEND: (lr_rank+midrank(nb))/2,
                  STOP_BLEND: (lr_rank+midrank(with_stop))/2}
        scopes = dict.fromkeys(MAIN_NAMES, narrow)
        if pooled:
            np.testing.assert_array_equal(np.flatnonzero(np.isfinite(l1_grid[day])), stocks)
            nb_wide = np.empty(len(stocks), dtype=nb.dtype)
            nb_wide[use] = nb
            nb_wide[~use] = logits(values[:, ~use], refs, nb_params, liquidity_square, selected, ratios)
            scores[L1_BLEND] = (midrank(l1_grid[day, stocks])+midrank(nb_wide))/2
            scopes[L1_BLEND] = stocks
        for name, score in scores.items():
            score = score.astype(np.float32, copy=False)
            if on_train:
                training[name].append(score)
            if pooled or not on_train:
                grids[name][day, scopes[name]] = score
        if n % 16 == 0:
            full.matrix._mmap.madvise(mmap.MADV_DONTNEED)

    records = {}
    for name, path in paths.items():
        grids.pop(name).flush()
        path.with_suffix('.tmp').replace(path)
        cut, count = cache.capacity_cut(np.concatenate(training.pop(name), dtype=np.float64), 10*len(days))
        columns_used = columns
        if name == L1_BLEND:
            columns_used = list(dict.fromkeys([*l1['fit']['columns'][:-len(cache.STAGES)],
                                               *columns[:-len(cache.STAGES)], *cache.STAGES]))
        records[f'{fold}/{name}'] = dict(
            file=path.name, sha256=sha256(path), cut=cut, training_width=count/len(days),
            columns=columns_used, reference_sha256=digest, training_years=list(cache.FOLDS[fold]),
            fit_sessions=sessions, pool_sessions=len(days), positive=int(labels.sum()),
            negative=int((~labels).sum()), censored=censored, interactions=True,
            liquidity_square=liquidity_square, bin_boundaries=sl6_fit.BIN_BOUNDARIES,
            **({'stop': stop_record} if name == STOP_BLEND else {}))
    print(f'{fold}: {len(days)} training sessions, {sum(labels)} positives, stop bins {stop_record}', flush=True)
    return records


def fit(out, seal):
    guard, directory, panel, full, turnover, eligible = sl5.setup(out, seal)
    context = cache.context_data(directory, labels_only=True)
    stop = stop_input(full, panel, directory)
    fits = {}
    for fold in cache.FOLDS:
        fits.update(fit_fold(out, full, context, panel, fold, eligible, stop, seal['model_assets']))
    sl6.save(out/'fits.json', fits)
    sl6.save(out/'input-audit.json', dict(days=xsection.check_days(full, turnover, eligible),
                                        guard_denied=guard.denied))
    assert not guard.denied


def verify_nb(out, seal):
    guard, directory, panel, full, _, eligible = sl5.setup(out, seal)
    context = cache.context_data(directory, labels_only=True)
    fits = read_json(out/'fits.json')
    checks = {}
    with TemporaryDirectory(dir=out) as folder:
        for fold in cache.FOLDS:
            model = fz2.FIT_MODEL
            original = sl6_fit.fit_model(Path(folder), full, context, panel, fold, model, 'U-nb',
                                         eligible, seal['model_assets'][f'{fold}/{model}'])
            fitted = fits[f'{fold}/{NB}']
            fields = ('sha256', 'cut', 'training_width', 'reference_sha256', 'fit_sessions', 'positive', 'negative')
            for key in fields:
                assert fitted[key] == original[key], (fold, key, fitted[key], original[key])
            checks[fold] = {key: original[key] for key in fields}
            (Path(folder)/original['file']).unlink()
    assert not guard.denied
    sl6.save(out/'nb-parity.json', checks)


def definitions(runner, seal, stage, fits, names):
    bases = [fz2.MODEL, 'PF1_C50'] if stage == 'pooled' else [fz2.MODEL]
    if L1_BLEND in names:
        bases.append('Sa_C50')
    cases, records, expected = sl5.model_cases(runner, seal, stage, fits, (), bases)
    for name in names:
        base = cases[BASES[name]]
        record = records[name] = fits[f'{base.fold}/{name}']
        cases[name] = replace(base, name=name, model=name, columns=tuple(record['columns'][:-len(cache.STAGES)]))
    return cases, records, expected


def stage_run(runner, cases, expected, names, seeds):
    accounts = {name: {} for name in cases}
    paired = {name: {} for name in names}
    pf1 = {name: {} for name in names if name in MAIN_NAMES and 'PF1_C50' in cases}
    for seed in seeds:
        for name, recipe in cases.items():
            base = BASES.get(name, name)
            row = sl5.inspect_account(runner, recipe, sl5.LEVEL[base], seed, expected.get(name))
            row['coverage_score'] = sl6.coverage(row)
            accounts[name][str(seed)] = row
            if name in paired:
                paired[name][str(seed)] = pair(row, accounts[base][str(seed)])
            if name in pf1:
                pf1[name][str(seed)] = pair(row, accounts['PF1_C50'][str(seed)])
    return dict(accounts=accounts, paired=paired, paired_pf1=pf1, specs={k: asdict(v) for k, v in cases.items()},
                guard_denied=runner.guard.denied)


def decision(name, stages, preflight):
    stats = {stage: paired_stats(list(data['paired'][name].values())) for stage, data in stages.items()}
    cross = [stats[s] for s in sl6.MAIN[1:]]
    pooled = stages['pooled']['accounts']
    candidate, base = pooled[name], pooled[BASES[name]]
    assert candidate.keys() == base.keys()
    cover = fmean(candidate[s]['coverage_score'] - base[s]['coverage_score'] for s in candidate)
    checks = dict(
        eligibility=all(not preflight[s][name]['blocked'] for s in sl6.MAIN),
        pooled=stats['pooled']['v4']['delta'] >= -1.,
        coverage=cover >= -2.,
        cross_both=all(r['v4']['delta'] >= 0. and r['compound']['delta'] >= 0. for r in cross),
        cross_advantage=any(r['v4']['delta'] >= 1. and r['compound']['delta'] >= .10 for r in cross),
        aud7=stats['aud7']['v4']['delta'] >= -1.,
        next_open=stats['next-open']['v4']['delta'] >= -1.)
    return dict(passed=all(checks.values()), checks=checks, stats=stats, coverage_delta=cover)


def run(out, seal, track):
    guard, *_ = sl5.setup(out, seal)
    runner = replay.Replay(out, guard)
    fits = read_json(out/'fits.json')
    evidence = out/'preflight.json'
    names = MAIN_NAMES
    if track == 'fast':
        preflight = {'trader_features': sl5.trader_features(runner)}
    else:
        preflight = read_json(evidence)
        fast = read_json(out/'fast-decision.json')
        names = tuple(n for n in MAIN_NAMES if n == NB or fast[n]['passed'])
    stages = {}
    for stage in sl6.STAGES:
        if track == 'full' and stage in sl6.STRESS:
            stages[stage] = read_json(out/f'fast-{stage}.json')
            continue
        stage_names = (*names, L1_BLEND) if stage == 'pooled' and track == 'fast' else names
        cases, records, expected = definitions(runner, seal, stage, fits, stage_names)
        if track == 'fast' and stage in sl6.MAIN:
            preflight[stage] = sl6.precheck(runner, cases, records)
            sl6.save(evidence, preflight)
        seeds = (0,) if stage in sl6.STRESS else range(3) if track == 'fast' else range(3, 11)
        data = stage_run(runner, cases, expected, stage_names, seeds)
        if track == 'full':
            early = read_json(out/f'fast-{stage}.json')
            for field in ('accounts', 'paired', 'paired_pf1'):
                for name, rows in data[field].items():
                    assert not early[field][name].keys() & rows.keys()
                    data[field][name] = {**early[field][name], **rows}
            assert all(len(rows) == 11 for rows in data['accounts'].values())
        sl6.save(out/f'{track}-{stage}.json', data)
        stages[stage] = data
    decisions = {name: decision(name, stages, preflight) for name in names}
    sl6.save(out/f'{track}-decision.json', decisions)
    print({name: d['checks'] for name, d in decisions.items()}, flush=True)
    assert not guard.denied


def check_transforms():
    np.testing.assert_array_equal(midrank(np.array([4., 4., 7., 0., np.nan])),
                                  [50., 50., 100., 0., np.nan])
    np.testing.assert_array_equal(midrank(np.array([4.])), [50.])
    np.testing.assert_array_equal(
        stop_bins(np.full(10, 100.), np.array([100., 99., 97., 96.5, 95., 94., 96.5, 99., 101., 97.]),
                  np.array([10., 2., 5., 7., 10., 15., 6., 1., 7., np.nan])),
        [0, 1, 3, 2, 2, 4, 3, 3, -1, -1])
    sample = np.array([0, 1, 1, -1, 4, 4], dtype=np.int8)
    days = {1: slice(0, 4)}
    ids, labels = np.array([1, 2, 3]), np.array([True, False, True])
    keep = np.array([False, True, True, True, True, True])
    expected = stop_fit(sample, days, ids, labels, keep)
    assert expected['pool'] == [0, 2, 0, 0, 0] and expected['positive'] == [0, 1, 0, 0, 0]
    assert expected['missing_pool'] == expected['missing_positive'] == 1
    sample[4:] = 2
    assert stop_fit(sample, days, ids, labels, keep) == expected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('fit', 'fast', 'full', 'verify-nb', 'verify-parity', 'test'))
    parser.add_argument('--out', type=Path, default=OUT)
    parser.add_argument('--tier', choices=('full',))
    args = parser.parse_args()
    out = args.out.resolve()
    seal = seal_for(out)
    if args.command == 'test':
        from . import test_runner

        if args.tier is None:
            parser.error('test requires --tier full')
        check_transforms()
        test_runner.LAB = Path(__file__).with_name('sl5_site')
        return test_runner.test(out, args.tier)
    if args.command == 'verify-parity':
        from .report import finalize_parity
        from .verify_parity import run_parity

        result = finalize_parity(out, run_parity(out))
        return int(result['matched'] != result['expected'] or result['frozen_files_verified'] != 350)
    if args.command == 'fit':
        check_transforms()
        fit(out, seal)
    elif args.command == 'verify-nb':
        verify_nb(out, seal)
    else:
        run(out, seal, args.command)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
