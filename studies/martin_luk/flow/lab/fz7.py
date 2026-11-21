"""Freeze the HL-stage handoff using only the guarded selection period."""
from argparse import ArgumentParser
from dataclasses import asdict, replace
import os
from pathlib import Path
import shutil
from statistics import median
import sys

from . import ar1, ar4, cache, fz3, fz5, fz6, hl1, hl2, replay, sl6, sl7
from .guard import JOBS, L1, L2, MARTIN, WRITE_FLAGS, check_dates, install_guard, preflight_check, sha256
from .open_audit import LOG_DIR

OUT = JOBS / 'fz7'
PARENT = fz6.OUT / 'FREEZE.json'
L1_BASE = fz5.L1_NAME
WC = hl2.L1_BASE
WC_ARCHIVE = f'{L1_BASE} / WC-off'
MW = ('MW-a', 'MW-b')
NAMES = (WC, L1_BASE, ar1.M, ar1.U, *MW, 'PF1_C50')
LEVELS = {name: 'L1' if name in (WC, L1_BASE) else 'L2.8' for name in NAMES}
STAGES = (*ar1.MAIN, *ar1.STRESS)
CAPTURE_FIELDS = ('eligible', 'captured', 'miss_rate', 'holding', 'touch', 'segments', 'segments_captured')


def seeds_for(stage):
    return (0,) if stage in ar1.STRESS else fz5.FULL


def pin_profile(frozen):
    source = fz6.OUT / frozen['scoring_profile']['path']
    expected = frozen['scoring_profile']['sha256']
    target = OUT / fz5.PROFILE
    if sha256(source) != expected or expected != replay.PROFILE_SHA or source.stat().st_mode & 0o222:
        raise ValueError('FZ6 scoring profile differs from its read-only pin')
    if not target.exists():
        with source.open('rb') as original, target.open('xb') as copy:
            shutil.copyfileobj(original, copy)
        target.chmod(0o400)
    if target.is_symlink() or sha256(target) != expected or target.stat().st_mode & 0o222:
        raise ValueError('FZ7 scoring profile differs from its read-only pin')
    replay.PROFILE = target
    return dict(path=target.name, source=str(source), sha256=expected)


def block_worktree_profile(event, args):
    if event == 'open' and not isinstance(args[0], int) and not args[2] & WRITE_FLAGS:
        path = Path(os.fsdecode(args[0])).resolve()
        if path in (MARTIN / 'flow/profile.json', Path('/opt/opend-us-options/studies/martin_luk/flow/profile.json')):
            raise PermissionError(f'FZ7 requires the pinned scoring profile: {path}')


def load_grid(runner, frozen, recipe):
    key = recipe.fold, recipe.model
    if key in runner.grids:
        return
    asset = dict(frozen['model_assets']['/'.join(key)])
    sessions = asset['fit']['fit_sessions']
    check_dates(sessions)
    training = tuple(asset['training_years'])
    if (asset.pop('asset_sha256') != replay.digest(asset) or training != cache.FOLDS[recipe.fold]
            or training != tuple(sorted({d[:4] for d in sessions})) or replay.EVAL_YEAR.get(recipe.fold) in training):
        raise ValueError(f'Frozen model asset differs: {key}')
    grid = sl7.frozen_grid(asset)
    if grid.shape != runner.panel['close'].shape or grid.flags.writeable:
        raise ValueError(f'Frozen score grid differs: {key}')
    runner.grids[key] = grid


def capture(runner, account, tape):
    stats, _ = hl1.capture_trades(runner, tape, keep_details=False)
    measured = {k: v for k, v in account['captures'].items() if v['capture'] is not None}
    return dict(eligible=stats['eligible'], captured=stats['captured'], miss_rate=stats['miss_rate'],
                holding=median(t['days'] for t in tape['trades'] if t['side'] == 1 and t['why'] != 'end'),
                touch=replay.coverage_counts(runner.context, tape, measured)['held'], segments=len(account['captures']),
                segments_captured=sum(v['capture'] >= .30 for v in measured.values()))


def stage_inputs(frozen, stage):
    fz6_path = fz6.OUT / f'{stage}.json'
    hl1_path = hl1.OUT / f'full-{stage}.json'
    ar4_path = ar4.OUT / f'fast-{stage}.json'
    sources = {fz6_path: frozen['replay_evidence'][str(fz6_path)], hl1_path: hl2.HL1_PINS[stage],
               ar4_path: fz6.AR4_FAST[stage]}
    prior, exits, budgets = (fz3.pinned_json(path, digest) for path, digest in sources.items())
    if prior['stage'] != stage or exits['stage'] != stage or any(d['guard_denied'] for d in (prior, exits, budgets)):
        raise ValueError(f'Invalid archived evidence: {stage}')
    locks = {item['name']: item['cases'][stage] for item in frozen['candidates']}
    needed = (L1_BASE, ar1.M, ar1.U, 'PF1_C50')
    recipes, references, origins = {}, {}, {}
    for name in needed:
        lock, case = locks[name], prior['cases'][name]
        recipe = recipes[name] = fz6.recipe_for(lock)
        if (replay.digest(case['spec']) != lock['spec_sha256'] or list(map(int, case['accounts'])) != lock['seeds']
                or recipe.fold != fz5.FOLDS[stage] or lock['model_asset'] != f'{recipe.fold}/{recipe.model}'):
            raise ValueError(f'FZ6 spec or seeds differ: {name}/{stage}')
        refs = references[name] = case['accounts']
        fz6.exact(refs['0'], lock['seed_zero'] | {'settings': lock['settings']})
        origins[name] = fz6_path
    l1 = recipes[L1_BASE]
    recipes[WC] = replace(l1, name=WC, manager=replace(l1.manager, weak_close='off'))
    references[WC], origins[WC] = exits['rows'][WC_ARCHIVE], hl1_path
    for name in MW:
        base = recipes[ar1.U]
        recipes[name] = replace(base, name=name, manager=replace(base.manager, proof_targets=(.30,)))
        references[name], origins[name] = budgets['rows'][name], ar4_path
    captures = ({WC: references[WC], **exits['controls']} if stage == 'pooled' else {})
    return recipes, references, origins, captures, sources


def run_stage(runner, frozen, stage):
    recipes, references, origins, captures, sources = stage_inputs(frozen, stage)
    cases = {}
    seeds = seeds_for(stage)
    for name in NAMES:
        recipe, refs, level = recipes[name], references[name], LEVELS[name]
        load_grid(runner, frozen, recipe)
        if '0' not in refs or not set(map(int, refs)) <= set(seeds):
            raise ValueError(f'Archive has unexpected seeds: {name}/{stage}')
        accounts, capture_rows, checks = {}, {}, {}
        for seed in seeds:
            fz5.disk(OUT)
            key = str(seed)
            archived = refs.get(key)
            capture_ref = captures.get(name, {}).get(key)
            row = archived
            if seed == 0 or archived is None or (stage == 'pooled' and capture_ref is None):
                if name in MW:
                    row, tape = ar4.evaluate(runner, recipe, name, seed, use_recipe_proof=True)
                else:
                    row, tape = runner.evaluate(recipe, level, seed)
                if archived is not None:
                    checks[key] = fz6.exact(row, archived)
                if stage == 'pooled':
                    capture_rows[key] = capture(runner, row, tape)
                del tape
            if capture_ref is not None:
                fz6.exact(archived or row, capture_ref)
                from_hl1 = {k: capture_ref['hl1'][k] for k in CAPTURE_FIELDS}
                if key in capture_rows and capture_rows[key] != from_hl1:
                    raise ValueError(f'HL1 capture differs: {name}/{seed}')
                capture_rows[key] = from_hl1
            fz5.check_account(row, recipe, level, seed)
            # Retain the archived account whenever a replay served only to verify or measure it.
            accounts[key] = {k: v for k, v in (archived or row).items() if k != 'hl1_trades'}
        spec = asdict(recipe)
        cases[name] = dict(spec=spec, spec_sha256=replay.digest(spec), accounts=accounts, capture=capture_rows,
                           archived_seeds=list(map(int, refs)), archived_from=str(origins[name]), exact=checks)
        print(f'{stage}/{name}: seed 0 exact, {len(refs)} archived, {len(seeds)-len(refs)} completed', flush=True)
    if runner.guard.denied:
        raise RuntimeError('Selection guard denied a replay input')
    sl6.save(OUT / f'{stage}.json', dict(stage=stage, cases=cases, guard_denied=runner.guard.denied,
                                       source_sha256={str(p): d for p, d in sources.items()}, free_gib=fz5.disk(OUT)))


def run(out, frozen):
    preflight_check(out, (out, OUT))
    assets = frozen['model_assets']
    guard = install_guard(frozen['selection_inputs']['snapshot'], (OUT,), (L1, L2, cache.HARNESS),
                          (*(Path(a['score_grid']) for a in assets.values()), *replay.INDEX_FILES.values()))
    runner = replay.Replay(out, guard)
    fz3.verify_inputs(runner, frozen)
    for stage in STAGES:
        run_stage(runner, frozen, stage)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('replay', 'verify-parity', 'test-full', 'seal', 'self-review'))
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--revision')
    args = parser.parse_args()
    out = args.out.resolve()
    if os.environ.get('RFLOW_SELECTION_ONLY') != '1' or not os.environ.get(LOG_DIR):
        parser.error('Selection-only mode and file-open auditing are required')
    if not out.is_relative_to(OUT):
        parser.error('Outputs must be inside the FZ7 job directory')
    fz5.disk(OUT)
    if args.command == 'test-full':
        from . import __main__ as lab_cli, test_runner

        test_runner.LAB = Path(test_runner.__file__).parent / 'sl5_site'
        sys.argv[1:] = ['test', '--tier', 'full', '--out', str(out)]
        return lab_cli.main()

    sys.addaudithook(block_worktree_profile)
    frozen = fz3.pinned_json(PARENT, hl1.FREEZE_SHA)
    profile = pin_profile(frozen)
    if args.command == 'verify-parity':
        from .ar3 import verify_parity

        verify_parity(out)
    elif args.command == 'replay':
        run(out, frozen)
    else:
        from . import fz7_report

        if not args.revision:
            parser.error('The committed revision is required')
        preflight_check(out, (out, OUT))
        guard = install_guard(frozen['selection_inputs']['snapshot'], (OUT,), ())
        action = fz7_report.seal if args.command == 'seal' else fz7_report.self_review
        action(args.revision, frozen, profile)
        if guard.denied:
            raise RuntimeError('Selection guard denied a handoff input')
    fz5.disk(OUT)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
