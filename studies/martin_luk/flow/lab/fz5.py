"""Replay the locked FZ5 accounts and assemble the selection-period handoff."""
import argparse
from dataclasses import asdict, replace
import os
from pathlib import Path
import shutil

from . import ar1, ar1b, ar2, cache, fz2, fz3, fz4, replay, sl6, sl7
from .guard import JOBS, ROOT, check_dates, install_guard, preflight_check, read_json, sha256
from .open_audit import LOG_DIR
from .spec import HOOKS, PYTHON_HOOKS, _candidate

OUT = JOBS / 'fz5'
L1_NAME = ar1b.NAME
PE = 'PE-u'
NAMES = (ar1.M, ar1.U, L1_NAME, ar1.S, 'PF1_C50', PE)
ROLES = ('L2.8 主候选', 'L2.8 泛化版并列候选', 'L1 主候选', 'L1 原主候选',
         'L2.8 对照', 'L2.8 参考')
LEVELS = {name: ar1.level(name) for name in NAMES}
FOLDS = dict(zip(ar1.MAIN, cache.FOLDS, strict=True))
FOLDS.update(dict.fromkeys(ar1.STRESS, 'pooled'))
FULL = tuple(range(11))
PROFILE = 'profile.pinned.json'


def disk(path):
    free = shutil.disk_usage(path).free / 1024**3
    if free < 3:
        raise RuntimeError(f'FZ5 disk floor failed: {free:.3f} GiB')
    return free


def pin_profile(out, frozen):
    source = ar1.FZ4 / frozen['scoring_profile']['path']
    expected = frozen['scoring_profile']['sha256']
    path = out / PROFILE
    if sha256(source) != expected or expected != replay.PROFILE_SHA:
        raise ValueError('FZ4 scoring profile differs from the frozen runtime')
    if not path.exists():
        shutil.copyfile(source, path)
        path.chmod(0o400)
    if path.is_symlink() or sha256(path) != expected or path.stat().st_mode & 0o222:
        raise ValueError('FZ5 pinned profile differs or is writable')
    replay.PROFILE = path
    return dict(path=PROFILE, source=str(source), sha256=expected)


def specs_for(frozen, stage):
    recipes = {}
    for candidate in frozen['candidates']:
        name = candidate['name']
        if name not in NAMES:
            continue
        case = candidate['cases'][stage]
        spec = case['spec']
        options = dict(spec)
        for hook in HOOKS:
            options[hook] = {key: value for key, value in spec[hook].items()
                             if key not in PYTHON_HOOKS or value is not None}
        recipe = _candidate(options)
        if (replay.digest(asdict(recipe)) != replay.digest(spec)
                or case['model_asset'] != f'{recipe.fold}/{recipe.model}'
                or candidate['leverage'] != LEVELS[name]):
            raise ValueError(f'FZ4 spec differs: {name}/{stage}')
        recipes[name] = recipe
    nb, baseline = recipes[ar1.U], recipes[ar1.S]
    recipes[L1_NAME] = replace(nb, name=L1_NAME, queue=baseline.queue, manager=baseline.manager, gate=baseline.gate)
    recipes[PE] = replace(nb, name=PE)
    return recipes


def assets_for(frozen):
    models = {key: asset for key, asset in frozen['model_assets'].items() if not key.endswith('/B-nb+stop')}
    if set(models) != {f'{fold}/{model}' for fold in cache.FOLDS
                       for model in ('PF1', 'S-a', fz2.FIT_MODEL, sl7.NB)}:
        raise ValueError('FZ5 model inventory differs')
    sources = {}
    for key, asset in models.items():
        fold = key.split('/')[0]
        days = asset['fit']['fit_sessions']
        check_dates(days)
        if (asset['training_years'] != list(cache.FOLDS[fold])
                or {day[:4] for day in days} != set(cache.FOLDS[fold])
                or replay.EVAL_YEAR.get(fold) in cache.FOLDS[fold]):
            raise ValueError(f'Training fold differs: {key}')
        for field in ('fit_source', 'grid_source'):
            if field in asset:
                path = asset[field]
                if path not in sources:
                    sources[path] = sha256(path)
                if sources[path] != asset[f'{field}_sha256']:
                    raise ValueError(f'Fit source differs: {path}')
        if 'binning' in asset:
            bins = asset['binning']
            if (replay.digest(bins) != asset['binning_sha256']
                    or asset['lr_asset'] not in models
                    or bins['edges'] != [-1., -.6, -.2, .2, .6, 1.]):
                raise ValueError(f'Frozen U-nb bins differ: {key}')
            for name, data in bins['columns'].items():
                peak = asset['fit']['peaks'][name]
                if data != fz4.bins_record(peak['positives'], peak['pool'], peak['log_ratio']):
                    raise ValueError(f'Frozen U-nb probabilities differ: {key}/{name}')
    return models


def seeds_for(stage, name):
    if stage == 'pooled' or (stage in ar1.MAIN and name not in (PE, 'PF1_C50')):
        return FULL
    if stage in ar1.MAIN and name == PE:
        return (0, 1, 2)
    return (0,)


def archives_for(frozen, stage):
    path = ar1.FZ4 / f'{stage}.json'
    base_sha = frozen['replay_evidence'][str(path)]
    base = fz3.pinned_json(path, base_sha)
    ar1_path = ar1.OUT / f'fast-{stage}.json'
    ar1b_path = ar1b.OUT / f'{stage}.json'
    pe = fz3.pinned_json(ar1_path, ar1b.AR1_SHA[stage])
    l1 = fz3.pinned_json(ar1b_path, ar2.AR1B_SHA[stage])
    if any(item['guard_denied'] for item in (base, pe, l1)) or base['stage'] != stage or l1['stage'] != stage:
        raise ValueError(f'Invalid selection archive: {stage}')
    refs = {name: (str(path), base['cases'][name]['spec'], base['cases'][name]['accounts'])
            for name in NAMES if name in base['cases']}
    refs[PE] = (str(ar1_path), pe['specs'][PE], pe['rows'][PE])
    refs[L1_NAME] = (str(ar1b_path), l1['spec'], l1['rows'])
    return refs, {str(path): base_sha, str(ar1_path): ar1b.AR1_SHA[stage], str(ar1b_path): ar2.AR1B_SHA[stage]}


def check_account(row, recipe, level, seed):
    periods = row['manifest']['period']
    check_dates(periods)
    years = ('2024', '2025') if recipe.fold == 'pooled' else (replay.EVAL_YEAR[recipe.fold],)
    if ((row['seed'], row['fold'], row['model'], row['leverage']) != (seed, recipe.fold, recipe.model, level)
            or tuple(sorted(row['summary']['annual'])) != years
            or (periods[0][:4], periods[-1][:4]) != (years[0], years[-1])):
        raise ValueError(f'Account identity differs: {recipe.name}/{recipe.fold}/{seed}')


def replay_stage(out, runner, frozen, stage):
    recipes = specs_for(frozen, stage)
    archives, sources = archives_for(frozen, stage)
    cases = {}
    for name in NAMES:
        recipe, level = recipes[name], LEVELS[name]
        source, archived_spec, archived_rows = archives[name]
        spec = asdict(recipe)
        if recipe.fold != FOLDS[stage] or replay.digest(spec) != replay.digest(archived_spec):
            raise ValueError(f'Archived spec differs: {name}/{stage}')
        case = cases[name] = dict(spec=spec, accounts={}, origins={})
        for seed in seeds_for(stage, name):
            key = str(seed)
            row = archived_rows.get(key)
            if seed == 0 or row is None:
                if row is None and (stage != 'pooled' or name != PE or seed < 3):
                    raise ValueError(f'Missing frozen account: {name}/{stage}/{seed}')
                if name in (PE, L1_NAME):
                    rebuilt, tape = ar1.evaluate(runner, recipe, seed)
                else:
                    rebuilt, tape = runner.evaluate(recipe, level, seed)
                del tape
                if seed == 0:
                    exact = fz2.seed_zero(rebuilt, row)
                    if replay.digest(rebuilt['settings']) != replay.digest(row['settings']):
                        raise ValueError(f'Account settings differ: {name}/{stage}')
                    case['seed_zero_check'] = exact
                else:
                    row = rebuilt
            check_account(row, recipe, level, seed)
            case['accounts'][key] = row
            case['origins'][key] = source if key in archived_rows else None
        print(f'{stage}/{name}: {len(case["accounts"])} seeds, seed 0 exact', flush=True)
    sl6.save(out / f'{stage}.json', dict(stage=stage, cases=cases, source_sha256=sources,
                                       guard_denied=runner.guard.denied, free_gib=disk(out)))


def run(out, frozen):
    pin_profile(out, frozen)
    runner = ar1.start_runner(out, frozen)
    for key, asset in assets_for(frozen).items():
        fold, model = key.split('/')
        grid = sl7.frozen_grid(asset)
        if grid.shape != runner.panel['close'].shape or grid.flags.writeable:
            raise ValueError(f'Invalid frozen model grid: {key}')
        runner.grids[fold, model] = grid
    for stage in fz2.STAGES:
        replay_stage(out, runner, frozen, stage)
    if runner.guard.denied:
        raise ValueError('FZ5 selection guard blocked a replay input')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('replay', 'verify-parity', 'test-full', 'seal', 'self-review'))
    parser.add_argument('--out', type=Path, default=OUT)
    parser.add_argument('--revision')
    args = parser.parse_args()
    out = args.out.resolve()
    if not out.is_relative_to(OUT) or os.environ.get('RFLOW_SELECTION_ONLY') != '1' or not os.environ.get(LOG_DIR):
        parser.error('FZ5 requires its own output directory, selection-only mode and file-open auditing')
    disk(out)
    frozen = ar1.load_inputs()
    if args.command == 'replay':
        run(out, frozen)
    elif args.command == 'verify-parity':
        from .ar3 import verify_parity

        if sha256(OUT / PROFILE) != replay.PROFILE_SHA:
            raise ValueError('FZ5 profile differs')
        replay.PROFILE = OUT / PROFILE
        verify_parity(out)
    elif args.command == 'test-full':
        from . import test_runner

        test_runner.LAB = Path(test_runner.__file__).parent / 'sl5_site'
        return test_runner.test(out, 'full')
    else:
        if not args.revision:
            parser.error('The committed revision is required')
        from . import fz5_report

        preflight_check(out, (out,))
        guard = install_guard(frozen['selection_inputs']['snapshot'], (out,), ())
        action = fz5_report.seal if args.command == 'seal' else fz5_report.self_review
        action(out, args.revision, frozen)
        if guard.denied:
            raise ValueError('FZ5 selection guard blocked a handoff input')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
