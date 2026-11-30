"""Replay and freeze the FZ6 selection-period handoff."""
from argparse import ArgumentParser
from dataclasses import asdict, replace
import os
from pathlib import Path
import shutil

from . import ar1, ar4, cache, fz2, fz3, fz5, replay, sl6, sl7
from .gt1 import pair
from .guard import JOBS, check_dates, install_guard, preflight_check, sha256
from .open_audit import LOG_DIR
from .spec import HOOKS, PYTHON_HOOKS, _candidate

OUT = JOBS / 'fz6'
PARENT = fz5.OUT / 'FREEZE.json'
SMOOTH = ar4.SMOOTH
NAMES = (*fz5.NAMES, SMOOTH)
ROLES = (*fz5.ROLES, 'L2.8 AR4 参考')
LEVELS = {**fz5.LEVELS, SMOOTH: 'L2.8'}
LABELS = tuple(f'{LEVELS[name]} {name}' for name in NAMES)
AR4_FAST = dict(zip(fz2.STAGES, (
    '70a1655dc600ea561ab7b3e34078d54366d38c3ba2d232fb789116e6a7b67c4e',
    '71c919202a8ce8c198bd2d5d82c19e68fb0161ba24171e387f12ba4566d2e5d8',
    'bb040e4504ceaf4e454d2c532abb88d91c80c764c2abc6074b072f5b380b575a',
    '68b410f79ab2e61ef74959271f83c9295fcf0bc9a6e90104bc5494fe51d9bb6b',
    '28b03c7d65f6a948a5fe6bce67ba5791978a4ffdc5b421d8ede76f49c502e4ee',
), strict=True))


def disk():
    free = shutil.disk_usage(OUT).free / 1024**3
    if free < 3:
        raise RuntimeError(f'FZ6 disk floor failed: {free:.3f} GiB')
    return free


def pin_profile(frozen):
    source = fz5.OUT / frozen['scoring_profile']['path']
    expected = frozen['scoring_profile']['sha256']
    target = OUT / fz5.PROFILE
    if sha256(source) != expected or expected != replay.PROFILE_SHA:
        raise ValueError('FZ5 scoring profile changed')
    if not target.exists():
        with source.open('rb') as original, target.open('xb') as copy:
            shutil.copyfileobj(original, copy)
        target.chmod(0o400)
    if target.is_symlink() or sha256(target) != expected or target.stat().st_mode & 0o222:
        raise ValueError('FZ6 profile changed or is writable')
    replay.PROFILE = target
    return dict(path=target.name, source=str(source), sha256=expected)


def recipe_for(case):
    raw = case['spec']
    options = dict(raw)
    for hook in HOOKS:
        options[hook] = {k: v for k, v in raw[hook].items() if k not in PYTHON_HOOKS or v is not None}
    recipe = _candidate(options)
    if replay.digest(asdict(recipe)) != case['spec_sha256']:
        raise ValueError(f'Frozen spec differs: {recipe.name}/{recipe.fold}')
    return recipe


def smooth_seeds(stage):
    return (0,) if stage in ar1.STRESS else fz5.FULL


def exact(row, archived):
    check = fz2.seed_zero(row, archived)
    if replay.digest(row['settings']) != replay.digest(archived['settings']):
        raise ValueError(f'Account settings differ: {row["name"]}/{row["fold"]}/{row["seed"]}')
    return check


def replay_stage(runner, frozen, stage):
    path = fz5.OUT / f'{stage}.json'
    checksum = frozen['replay_evidence'][str(path)]
    saved = fz3.pinned_json(path, checksum)
    if saved['stage'] != stage or saved['guard_denied'] or tuple(saved['cases']) != fz5.NAMES:
        raise ValueError(f'Invalid FZ5 archive: {stage}')
    ar4_path = ar4.OUT / f'fast-{stage}.json'
    fast = fz3.pinned_json(ar4_path, AR4_FAST[stage])
    old_smooth = fast['rows'][SMOOTH]
    if fast['guard_denied'] or tuple(map(int, old_smooth)) != ((0,) if stage in ar1.STRESS else (0, 1, 2)):
        raise ValueError(f'Invalid AR4 archive: {stage}')

    cases, recipes = saved['cases'], {}
    for item in frozen['candidates']:
        name, level, lock = item['name'], item['leverage'], item['cases'][stage]
        case = cases[name]
        recipe = recipes[name] = recipe_for(lock)
        asset_key = f'{recipe.fold}/{recipe.model}'
        if (level != LEVELS[name] or recipe.fold != fz5.FOLDS[stage]
                or lock['model_asset'] != asset_key or replay.digest(case['spec']) != lock['spec_sha256']
                or lock['seeds'] != list(fz5.seeds_for(stage, name))
                or list(map(int, case['accounts'])) != lock['seeds']):
            raise ValueError(f'FZ5 case differs: {name}/{stage}')
        for key, archived in case['accounts'].items():
            fz5.check_account(archived, recipe, level, int(key))
        archived = case['accounts']['0']
        fz2.seed_zero(archived, lock['seed_zero'])
        if replay.digest(archived['settings']) != replay.digest(lock['settings']):
            raise ValueError(f'FZ5 archive settings differ: {name}/{stage}')
        if name in (fz5.PE, fz5.L1_NAME):
            row = ar1.evaluate(runner, recipe, 0)[0]
        else:
            row = runner.evaluate(recipe, level, 0)[0]
        fz5.check_account(row, recipe, level, 0)
        case['seed_zero_check'] = exact(row, archived)
        print(f'{stage}/{name}: seed 0 exact', flush=True)

    base = recipes[ar1.U]
    spec = asdict(replace(base, name=SMOOTH))
    accounts, overlap = {}, {}
    for seed in smooth_seeds(stage):
        row = ar4.evaluate(runner, base, SMOOTH, seed)[0]
        fz5.check_account(row, base, LEVELS[SMOOTH], seed)
        key = str(seed)
        if key in old_smooth:
            overlap[key] = exact(row, old_smooth[key])
        accounts[key] = row
    pairs = {key: pair(row, cases[ar1.U]['accounts'][key]) for key, row in accounts.items()}
    if any(match['v4']['kind'] != 'diagnostic' for match in pairs.values()):
        raise ValueError(f'Unexpected contract classification: {stage}')
    cases[SMOOTH] = dict(spec=spec, accounts=accounts, ar4_checks=overlap, pairs=pairs)
    if runner.guard.denied:
        raise RuntimeError('Selection guard denied a replay input')
    sl6.save(OUT / f'{stage}.json', dict(stage=stage, cases=cases, guard_denied=runner.guard.denied,
                                       source_sha256={str(path): checksum, str(ar4_path): AR4_FAST[stage]},
                                       free_gib=disk()))


def run(frozen):
    models = frozen['model_assets']
    runner = ar1.start_runner(OUT, frozen)
    for key, asset in models.items():
        raw = dict(asset)
        fold, model = key.split('/')
        days = asset['fit']['fit_sessions']
        check_dates(days)
        if (raw.pop('asset_sha256') != replay.digest(raw)
                or tuple(asset['training_years']) != cache.FOLDS[fold]
                or {day[:4] for day in days} != set(cache.FOLDS[fold])
                or replay.EVAL_YEAR.get(fold) in cache.FOLDS[fold]):
            raise ValueError(f'Invalid frozen model asset: {key}')
        grid = sl7.frozen_grid(asset)
        if grid.shape != runner.panel['close'].shape or grid.flags.writeable:
            raise ValueError(f'Invalid frozen model grid: {key}')
        runner.grids[fold, model] = grid
    for stage in fz2.STAGES:
        disk()
        replay_stage(runner, frozen, stage)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('replay', 'verify-parity', 'test-full', 'seal', 'self-review'))
    parser.add_argument('--out', type=Path, default=OUT)
    parser.add_argument('--revision')
    args = parser.parse_args()
    if os.environ.get('RFLOW_SELECTION_ONLY') != '1' or not os.environ.get(LOG_DIR):
        parser.error('FZ6 requires selection-only mode and file-open auditing')
    if not args.out.resolve().is_relative_to(OUT):
        parser.error('FZ6 outputs must be inside its job directory')
    disk()
    if args.command == 'test-full':
        from . import test_runner

        test_runner.LAB = Path(test_runner.__file__).parent / 'sl5_site'
        return test_runner.test(args.out, 'full')
    frozen = fz3.pinned_json(PARENT, ar4.FZ5_SHA)
    if args.command == 'replay':
        pin_profile(frozen)
        run(frozen)
    elif args.command == 'verify-parity':
        from .ar3 import verify_parity

        pin_profile(frozen)
        verify_parity(args.out)
    else:
        if not args.revision:
            parser.error('The committed revision is required')
        from . import fz6_report

        preflight_check(OUT, (OUT,))
        guard = install_guard(frozen['selection_inputs']['snapshot'], (OUT,), ())
        profile = pin_profile(frozen)
        if args.command == 'seal':
            fz6_report.seal(args.revision, frozen, profile)
        else:
            fz6_report.self_review(args.revision, frozen, profile)
        if guard.denied:
            raise RuntimeError('Selection guard denied a handoff input')
    disk()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
