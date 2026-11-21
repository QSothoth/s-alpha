"""Replay and seal the five FZ4 candidates using only selection-period evidence."""
import argparse
from dataclasses import asdict, replace
from math import isclose, log
import os
from pathlib import Path
import shutil

from . import cache, fz2, fz3, replay, sl5, sl6, sl6_fit, sl7
from .fz2_report import files, stage_dir
from .guard import JOBS, L1, L2, ROOT, check_dates, install_guard, preflight_check, read_json, sha256

OUT = JOBS / 'fz4'
CROSS = fz2.STAGES[1:3]
BASES = tuple(name for name, _ in fz2.ARMS[:3])
NAMES = (*BASES, 'U-nb', sl7.STOP_BLEND)
ROLES = ('L2.8 主候选', 'L1 主候选', 'L2.8 对照', 'L2.8 泛化版并列候选', 'L2.8 参考')
LEVELS = {**dict(fz2.ARMS[:3]), **dict.fromkeys(NAMES[3:], 'L2.8')}
FULL_SEEDS = tuple(range(11))
PROFILE = 'profile.pinned.json'


def locked_inputs():
    seal = fz3.pinned_json(sl5.FZ3/'FREEZE.json', sl5.FREEZE_SHA)
    for directory, checksum in ((sl5.OUT, sl5.PREREG_SHA), (sl6.OUT, sl6.PREREG_SHA), (sl7.OUT, sl7.PREREG_SHA)):
        if sha256(directory/'PREREG_CN.md') != checksum:
            raise ValueError(f'Preregistration changed: {directory}')
    return seal


def probabilities(counts):
    smoothed_total = sum(counts) + len(counts)
    return [(count + 1) / smoothed_total for count in counts]


def bins_record(positive, pool, ratios):
    p, q = probabilities(positive), probabilities(pool)
    if not all(isclose(log(a / b), ratio, abs_tol=1e-12) for a, b, ratio in zip(p, q, ratios, strict=True)):
        raise ValueError('Frozen bin probabilities do not reproduce the fitted log ratios')
    return dict(positive_counts=positive, pool_counts=pool, p_positive=p, p_pool=q, log_ratio=ratios)


def model_assets(seal):
    assets = dict(seal['model_assets'])
    nb_source, blend_source = sl6.OUT/'fits.json', sl7.OUT/'fits.json'
    nb_fits, blend_fits = read_json(nb_source), read_json(blend_source)
    nb_sha, blend_sha = sha256(nb_source), sha256(blend_source)
    for fold in cache.FOLDS:
        lr_key = f'{fold}/{fz2.FIT_MODEL}'
        lr = assets[lr_key]['fit']
        nb, nb_check, blend = nb_fits[f'{fold}/U-nb'], blend_fits[f'{fold}/{sl7.NB}'], blend_fits[f'{fold}/{sl7.STOP_BLEND}']
        for key in ('reference_sha256', 'columns', 'fit_sessions', 'positive', 'negative', 'censored'):
            if not lr[key] == nb[key] == nb_check[key] == blend[key]:
                raise ValueError(f'Training evidence changed: {fold}/{key}')
        if (nb['bin_boundaries'] != sl6_fit.BIN_BOUNDARIES or nb['sha256'] != nb_check['sha256']
                or nb['training_years'] != list(cache.FOLDS[fold])):
            raise ValueError(f'SL6 and SL7 U-nb assets disagree: {fold}')
        params = lr['params'].copy()
        technical = len(lr['columns']) - len(cache.STAGES)
        for name in sl6_fit.INTERVAL:
            index = lr['columns'].index(name)
            params[1 + index] = params[1 + technical + index] = 0.
        if params != nb['params']:
            raise ValueError(f'U-nb coefficients disagree with the frozen LR: {fold}')

        def asset(record, source, checksum):
            return dict(fit=record, fit_source=str(source), fit_source_sha256=checksum,
                        training_years=list(cache.FOLDS[fold]), score_grid=str(sl7.OUT/record['file']),
                        score_grid_sha256=record['sha256'])

        nb_key = f'{fold}/{sl7.NB}'
        nb_bins = {name: bins_record(b['positives'], b['pool'], b['log_ratio'])
                   for name, b in nb['peaks'].items()}
        nb_binning = dict(edges=[-1., -.6, -.2, .2, .6, 1.], method=sl6_fit.BIN_BOUNDARIES,
                          tie_rule='boundary goes right, +1 stays in the last bin', smoothing=1,
                          columns=nb_bins)
        assets[nb_key] = dict(asset(dict(nb, file=nb_check['file']), nb_source, nb_sha),
                              grid_source=str(blend_source), grid_source_sha256=blend_sha,
                              lr_asset=lr_key, scoring='static_rank_nb_with_frozen_lr_terms',
                              missing_bin_contribution=0, binning=nb_binning, binning_sha256=replay.digest(nb_binning))
        stop = blend['stop']
        stop_binning = dict(rules=list(sl7.BIN_NAMES), width_pct='100 * (prior_close - prior_low) / prior_close',
                            width_edges_pct=[1., 3.5, 5.], adr='prior_close ADR20 pct', adr_fraction=.5,
                            missing_log_ratio=0, smoothing=1,
                            **bins_record(stop['positive'], stop['pool'], stop['log_ratio']))
        assets[f'{fold}/{sl7.STOP_BLEND}'] = dict(
            asset(blend, blend_source, blend_sha), lr_asset=lr_key, nb_asset=nb_key,
            scoring='daily_midrank_percentile_blend', weights=dict(lr=.5, nb_with_stop=.5),
            rank_range=[0, 100], ties='average rank, single stock 50', stop_binning=stop_binning,
            stop_binning_sha256=replay.digest(stop_binning))
    return assets


def archives(stage, seal):
    old_path = stage_dir(sl5.FZ3, stage)/f'{stage}.json'
    old = fz3.pinned_json(old_path, seal['replay_evidence'][str(old_path)])
    fast_path = sl7.OUT/f'fast-{stage}.json'
    fast = read_json(fast_path)
    full_path = sl7.OUT/f'full-{stage}.json' if stage in sl6.MAIN else fast_path
    full = read_json(full_path) if full_path != fast_path else fast
    sources = [old_path, fast_path, full_path]
    results = {name: [(old_path, old['specs'][f'{name} {LEVELS[name]}'], old['accounts'][f'{name} {LEVELS[name]}'])]
               for name in BASES}
    if stage in CROSS:
        sa_path = sl6.OUT/f'fast-{stage}.json'
        sa = read_json(sa_path)
        if sa['guard_denied']:
            raise ValueError(f'Invalid archive: {sa_path}')
        sources.append(sa_path)
        results[fz2.MODEL].append((full_path, full['specs'][fz2.MODEL], full['accounts'][fz2.MODEL]))
        results['Sa_C50'].append((sa_path, sa['specs']['Sa_C50'], sa['accounts']['Sa_C50']))
    results['U-nb'] = [(full_path, full['specs'][sl7.NB], full['accounts'][sl7.NB])]
    results[sl7.STOP_BLEND] = [(fast_path, fast['specs'][sl7.STOP_BLEND], fast['accounts'][sl7.STOP_BLEND])]
    if any(item['guard_denied'] for item in (old, fast, full)):
        raise ValueError(f'Invalid selection archive: {stage}')
    return results, files(sources)


def candidate(stage, name, seal, assets):
    base = name if name in BASES else fz2.MODEL
    recipe, expected = sl5.recipe(stage, base, seal)
    if name in BASES:
        return recipe, expected
    model = sl7.NB if name == 'U-nb' else name
    fit = assets[f'{recipe.fold}/{model}']['fit']
    return replace(recipe, name=model, model=model, columns=tuple(fit['columns'][:-len(cache.STAGES)])), None


def replay_stage(runner, stage, seal, assets):
    archive, sources = archives(stage, seal)
    cases = {}
    for name in NAMES:
        recipe, expected = candidate(stage, name, seal, assets)
        model_key = recipe.fold, recipe.model
        if model_key not in runner.grids:
            asset = assets['/'.join(model_key)]
            runner.grids[model_key] = sl7.frozen_grid(asset)
            if runner.grids[model_key].shape != runner.panel['close'].shape:
                raise ValueError(f'Unexpected grid shape: {model_key}')
        spec, rows, origins = asdict(recipe), {}, {}
        for path, archived_spec, archived_rows in archive[name]:
            if replay.digest(spec) != replay.digest(archived_spec):
                raise ValueError(f'Frozen spec differs from {path}: {name}')
            for seed, row in archived_rows.items():
                check_dates(row['manifest']['period'])
                if (row['seed'], row['leverage'], row['fold'], row['model']) != (
                        int(seed), LEVELS[name], recipe.fold, recipe.model):
                    raise ValueError(f'Invalid archived account: {name}/{stage}/{seed}')
                if seed in rows:
                    fz2.seed_zero(row, rows[seed])
                else:
                    rows[seed], origins[seed] = row, str(path)
        if expected is not None:
            fz2.seed_zero(rows['0'], expected)
        replayed_seeds = [0]
        if stage == 'pooled' or (stage in CROSS and name in (fz2.MODEL, 'Sa_C50', 'U-nb')):
            replayed_seeds.extend(seed for seed in FULL_SEEDS if str(seed) not in rows)
        for seed in replayed_seeds:
            row = sl5.inspect_account(runner, recipe, LEVELS[name], seed, None)
            if seed == 0:
                exact = fz2.seed_zero(row, rows['0'])
            else:
                rows[str(seed)], origins[str(seed)] = row, None
        cases[name] = dict(spec=spec, accounts=rows, origins=origins, seed_zero_check=exact)
    return dict(stage=stage, cases=cases, source_sha256=sources, guard_denied=runner.guard.denied)


def pin_profile(out, seal):
    source = sl5.FZ3/PROFILE
    path = out/PROFILE
    expected = seal['scoring_profile']['sha256']
    if sha256(source) != expected or expected != replay.PROFILE_SHA:
        raise ValueError('FZ3 scoring profile differs from the frozen runtime')
    if not path.exists():
        shutil.copyfile(source, path)
        path.chmod(0o400)
    if sha256(path) != expected or path.stat().st_mode & 0o222:
        raise ValueError('FZ4 pinned profile changed or is writable')
    return dict(path=path.name, source=str(source), sha256=expected)


def run(out, seal, guard):
    pin_profile(out, seal)
    replay.PROFILE = out/PROFILE
    runner = replay.Replay(out, guard)
    fz3.verify_inputs(runner, seal)
    assets = model_assets(seal)
    for stage in fz2.STAGES:
        evidence = replay_stage(runner, stage, seal, assets)
        sl6.save(out/f'{stage}.json', evidence)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('replay', 'seal', 'self-review'))
    parser.add_argument('--out', type=Path, default=OUT)
    parser.add_argument('--revision')
    args = parser.parse_args()
    out = args.out.resolve()
    if not out.is_relative_to(OUT) or not os.environ.get('RFLOW_LAB_OPEN_LOG'):
        parser.error('FZ4 requires an FZ4 output directory and file-open auditing')
    if args.command != 'replay' and not args.revision:
        parser.error('The committed revision is required')
    preflight_check(out, (out,))
    seal = locked_inputs()
    grids = [Path(asset['score_grid']) for asset in seal['model_assets'].values()]
    guard = install_guard(Path(seal['selection_inputs']['snapshot']), (out,), (L1, L2, cache.HARNESS, sl7.OUT),
                          (*grids, *replay.INDEX_FILES.values()))
    if args.command == 'replay':
        run(out, seal, guard)
    else:
        from . import fz4_report

        action = fz4_report.seal_package if args.command == 'seal' else fz4_report.self_review
        action(out, args.revision, seal)
    if guard.denied:
        raise ValueError('Selection guard intercepted an FZ4 command')


if __name__ == '__main__':
    main()
