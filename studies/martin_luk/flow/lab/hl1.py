"""Replay the HL1 exit ablations on the guarded selection snapshot."""
from argparse import ArgumentParser
from dataclasses import asdict, dataclass, field, replace
import os
from pathlib import Path
from statistics import fmean, median
from time import perf_counter

import numpy as np

from . import ar1, ar4, cache, fz3, fz5, fz6, replay, sl7
from .engine import ManagerHook
from .gt1 import hard_lines, pair, paired_stats
from .guard import JOBS, L1, L2, check_dates, install_guard, preflight_check, read_json, sha256
from .open_audit import LOG_DIR

OUT = JOBS / 'hl1'
PREREG_SHA = 'e0256e92880c4d7adb4f58e4d1b2ce1d4640f66b7d933efcc1180b4c5596a43b'
FREEZE_SHA = 'e0abd266b7ea84dd0af945814ee644e706a9089890217d79b5f8c34325a3d13f'
MW = 'MW-b'
LEVELS = {'U-nb-L1': 'L1', MW: 'L2.8', ar1.U: 'L2.8'}
VARIANTS = ('S-keep', 'WC-off', 'SK+WC', 'WC-uw')
ARMS = {f'{base} / {arm}': (base, arm) for base in LEVELS
        for arm in (VARIANTS if base == 'U-nb-L1' else VARIANTS[:3])}


@dataclass(frozen=True)
class StopManager(ManagerHook):
    keep_planned_stop: bool = False
    raise_days: dict = field(default_factory=dict, repr=False, compare=False)

    def overnight_stop(self, q, entry_low, *, opening_day=None):
        if self.keep_planned_stop:
            stop = max(q.stop0, float(entry_low)) if q.ema_stop_confirmed else q.stop0
        else:
            stop = super().overnight_stop(q, entry_low, opening_day=opening_day)
        if opening_day is not None and stop > q.stop0:
            self.raise_days.setdefault((q.j, q.d0), opening_day - q.d0)
        return stop


def load_freeze():
    if sha256(OUT / 'PREREG_CN.md') != PREREG_SHA:
        raise ValueError('HL1 preregistration changed')
    frozen = fz3.pinned_json(fz6.OUT / 'FREEZE.json', FREEZE_SHA)
    profile = frozen['scoring_profile']
    replay.PROFILE = fz6.OUT / profile['path']
    if sha256(replay.PROFILE) != profile['sha256'] or replay.PROFILE.stat().st_mode & 0o222:
        raise ValueError('FZ6 scoring profile changed')
    return frozen


def start_runner(out, frozen):
    preflight_check(out, (out,))
    assets = frozen['model_assets']
    guard = install_guard(frozen['selection_inputs']['snapshot'], (out, OUT), (L1, L2, cache.HARNESS),
                          (*(Path(a['score_grid']) for a in assets.values()), *replay.INDEX_FILES.values()))
    runner = replay.Replay(out, guard)
    fz3.verify_inputs(runner, frozen)
    return runner


def stage_inputs(runner, frozen, stage):
    path = fz6.OUT / f'{stage}.json'
    record = fz3.pinned_json(path, frozen['replay_evidence'][str(path)])
    ar4_path = fz3.pinned_json(ar4.OUT / f'fast-{stage}.json', fz6.AR4_FAST[stage])
    assert record['stage'] == stage and not record['guard_denied'] and not ar4_path['guard_denied']
    assert tuple(ar4_path['rows'][MW]) == (('0',) if stage in ar1.STRESS else ('0', '1', '2'))
    recipes, references = {}, {MW: ar4_path['rows'][MW]}
    for item in frozen['candidates']:
        name = item['name']
        if name not in LEVELS:
            continue
        case = item['cases'][stage]
        recipe = recipes[name] = fz6.recipe_for(case)
        assert item['leverage'] == LEVELS[name] and recipe.fold == fz5.FOLDS[stage]
        assert recipe.manager.confirm_r == 1
        archive = record['cases'][name]
        assert replay.digest(archive['spec']) == case['spec_sha256']
        references[name] = archive['accounts']
        fz6.exact(references[name]['0'], case['seed_zero'] | {'settings': case['settings']})
        key = recipe.fold, recipe.model
        asset_key = '/'.join(key)
        assert asset_key == case['model_asset']
        if key not in runner.grids:
            asset = dict(frozen['model_assets'][asset_key])
            assert asset.pop('asset_sha256') == replay.digest(asset)
            sessions = asset['fit']['fit_sessions']
            check_dates(sessions)
            training = cache.FOLDS[recipe.fold]
            assert tuple(asset['training_years']) == training == tuple(sorted({d[:4] for d in sessions}))
            assert replay.EVAL_YEAR.get(recipe.fold) not in training
            grid = sl7.frozen_grid(asset)
            assert grid.shape == runner.panel['close'].shape and not grid.flags.writeable
            runner.grids[key] = grid
    assert set(recipes) == set(LEVELS) - {MW}
    recipes[MW] = recipes[ar1.U]
    return recipes, references


def capture_trades(runner, tape, *, keep_details):
    ctx = runner.context
    end = ctx['di'][tape['curve']['days'][-1]]
    high = runner.panel['high']
    result = dict(entries=0, censored=0, marked=0, eligible=0, captured=0, clipped_eligible=0,
                  clipped_missed=0, weak_close=0, weak_mfe=0, day1_stops=0, day1_stop_mfe=0)
    details = []
    for trade in tape['trades']:
        if trade['side'] != 1:
            continue
        d, j = ctx['di'][trade['entry']], ctx['ci'][trade['code']]
        window = high[d+1:min(end, d+40)+1, j]
        valid = window[np.isfinite(window) & (window > 0)]
        mfe = float(valid.max()) / trade['fill'] - 1 if valid.size else None
        observed = d+40 <= end and mfe is not None
        marked = trade['why'] == 'end'
        captured = trade['ret_invested'] >= .15
        strong = mfe is not None and mfe >= .30
        weak_close = trade['why'] == 'weak_close'
        day1_stop = trade['days'] == 1 and trade['why'] in ('stop', 'gap_stop')
        result['entries'] += 1
        result['censored'] += not observed
        result['marked'] += marked
        result['eligible'] += observed and not marked and strong
        result['captured'] += observed and not marked and strong and captured
        result['clipped_eligible'] += strong
        result['clipped_missed'] += strong and not captured
        result['weak_close'] += weak_close
        result['weak_mfe'] += weak_close and strong
        result['day1_stops'] += day1_stop
        result['day1_stop_mfe'] += day1_stop and strong
        if keep_details:
            details.append(dict(code=trade['code'], entry=trade['entry'], exit=trade['exit'],
                                mfe40=mfe, full_window=observed, marked=marked, why=trade['why'],
                                fill=trade['fill'], ret=trade['ret_invested']))
    result['miss_rate'] = 1 - result['captured']/result['eligible'] if result['eligible'] else None
    return result, details


def evaluate(runner, recipe, base, arm, seed, *, keep_details, code):
    start = perf_counter()
    manager = StopManager(**asdict(recipe.manager), keep_planned_stop=arm in ('S-keep', 'SK+WC'))
    if arm in ('WC-off', 'SK+WC'):
        manager = replace(manager, weak_close='off')
    elif arm == 'WC-uw':
        assert recipe.manager.weak_close == 'C-50'
        manager = replace(manager, weak_close='C-uw', weak_threshold=.50)
    recipe = replace(recipe, manager=manager)
    if base == MW:
        row, tape = ar4.evaluate(runner, recipe, MW, seed)
    else:
        row, tape = runner.evaluate(recipe, LEVELS[base], seed)
        weights = [e['weight'] for e in tape['entries']]
        weights.extend(e['weight_after'] for e in ar4.additions(tape))
        row['gt1'] = dict(max_active=max(weights, default=0.))
    fz5.check_account(row, recipe, LEVELS[base], seed)
    capture, details = capture_trades(runner, tape, keep_details=keep_details)
    holding = [t['days'] for t in tape['trades'] if t['side'] == 1 and t['why'] != 'end']
    touch = replay.coverage_counts(runner.context, tape, {k: v for k, v in row['captures'].items()
                                                          if v['capture'] is not None})
    assert len(row['captures']) == 28 or recipe.fold != 'pooled'
    capture.update(holding=median(holding), touch=touch['held'], segments=len(row['captures']),
                   segments_measured=touch['n'],
                   segments_captured=sum(s['capture'] is not None and s['capture'] >= .30
                                         for s in row['captures'].values()),
                   stop_raises=len(manager.raise_days),
                   next_day_raises=sum(d == 1 for d in manager.raise_days.values()))
    if manager.keep_planned_stop:
        assert capture['next_day_raises'] == 0
    if manager.weak_close == 'off':
        assert capture['weak_close'] == 0
    row['name'] = f'{base} / {arm}' if arm else base
    row['hl1'] = dict(capture, hard_lines=hard_lines(row), code=code, seconds=perf_counter()-start)
    if keep_details:
        row['hl1_trades'] = details
    return row


def run_stage(runner, frozen, stage, arms, seeds, code, prior=None):
    recipes, archives = stage_inputs(runner, frozen, stage)
    data = prior or dict(controls={}, rows={}, pairs={}, exact={})
    pooled = stage == 'pooled'
    selected = tuple(dict.fromkeys(ARMS[arm][0] for arm in arms))
    if not prior:
        data['controls'] = {base: {} for base in selected}
        data['rows'] = {arm: {} for arm in arms}
        data['pairs'] = {arm: {} for arm in arms}
    for seed in seeds:
        key = str(seed)
        for base in selected:
            reference = evaluate(runner, recipes[base], base, None, seed, keep_details=pooled, code=code)
            if key in archives[base]:
                data['exact'].setdefault(base, {})[key] = fz6.exact(reference, archives[base][key])
            data['controls'][base][key] = reference
            for label in arms:
                owner, arm = ARMS[label]
                if owner != base:
                    continue
                row = evaluate(runner, recipes[base], base, arm, seed, keep_details=pooled, code=code)
                if stage == 'next-open':
                    fz6.exact(row, reference)
                data['rows'][label][key] = row
                match = pair(row, reference)
                assert all(diff['kind'] == 'diagnostic' and not any(' differs:' in why for why in diff['reasons'])
                           for diff in match.values())
                data['pairs'][label][key] = match
                if pooled and seed == 0:
                    a, b = row['hl1'], reference['hl1']
                    print(f"{label}: raises {b['stop_raises']} -> {a['stop_raises']}, "
                          f"next-day {b['next_day_raises']} -> {a['next_day_raises']}, "
                          f"weak_close {b['weak_close']} -> {a['weak_close']}, "
                          f"median {b['holding']} -> {a['holding']}, seconds {a['seconds']:.3f}", flush=True)
                    assert a['seconds'] <= 5.
    assert not runner.guard.denied
    return dict(data, stage=stage, code=code, free_gib=fz5.disk(OUT), guard_denied=runner.guard.denied)


def decide(stages, arms):
    results = {}
    for label in arms:
        base, _ = ARMS[label]
        stats = {stage: paired_stats(d['pairs'][label].values()) for stage, d in stages.items()}
        own = {stage: d['rows'][label] for stage, d in stages.items()}
        losing = {stage: sum(any(y['return_'] < 0 for y in row['summary']['annual'].values())
                             for row in rows.values()) for stage, rows in own.items()}
        pooled = own['pooled']
        reference = stages['pooled']['controls'][base]
        miss = fmean(pooled[k]['hl1']['miss_rate'] - reference[k]['hl1']['miss_rate'] for k in pooled)
        segments = fmean(pooled[k]['hl1']['segments_captured'] - reference[k]['hl1']['segments_captured']
                         for k in pooled)
        checks = dict(capture=miss <= -.05 or segments > 0, v4=stats['pooled']['v4']['delta'] >= -1.,
                      drawdown=stats['pooled']['drawdown']['delta'] >= -.02,
                      behavior=all(r['hl1']['hard_lines'] for stage in ar1.MAIN for r in own[stage].values()))
        for stage in ar1.MAIN[1:]:
            checks[stage] = (losing[stage] == 0 and
                             all(stats[stage][k]['delta'] >= 0 for k in ('v4', 'compound')))
        for stage in ar1.STRESS:
            checks[stage] = stats[stage]['v4']['delta'] >= -1.
        results[label] = dict(passed=all(checks.values()), checks=checks, stats=stats, losing=losing,
                              miss_delta=miss, segments_captured_delta=segments)
    return results


def run(out, frozen, phase):
    code = replay.digest([sha256(replay.engine.__file__), sha256(__file__), sha256(ar4.__file__), PREREG_SHA])
    stages, arms = {}, tuple(ARMS)
    if phase == 'full':
        decision = read_json(OUT / 'fast-decision.json')
        arms = tuple(name for name in arms if decision[name]['passed'])
        if not arms:
            raise ValueError('No fast-track candidate qualified')
    runner = start_runner(out, frozen)
    for stage in (*ar1.MAIN, *ar1.STRESS):
        seeds = (0,) if stage in ar1.STRESS else range(3)
        prior = None
        if phase == 'full':
            prior = read_json(OUT / f'fast-{stage}.json')
            assert prior['code'] == code
            for key in ('rows', 'pairs'):
                prior[key] = {name: prior[key][name] for name in arms}
            seeds = () if stage in ar1.STRESS else range(3, 11)
        stages[stage] = run_stage(runner, frozen, stage, arms, seeds, code, prior)
        cache.write_json(OUT / f'{phase}-{stage}.json', stages[stage])
    cache.write_json(OUT / f'{phase}-decision.json', decide(stages, arms))


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('fast', 'full', 'verify-parity', 'test-full', 'report'))
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--revision')
    args = parser.parse_args()
    if os.environ.get('RFLOW_SELECTION_ONLY') != '1' or not os.environ.get(LOG_DIR):
        parser.error('Selection-only mode and file-open auditing are required')
    if not args.out.resolve().is_relative_to(OUT):
        parser.error('Outputs must be in the HL1 job directory')
    fz5.disk(OUT)
    if args.phase == 'test-full':
        from . import test_runner

        test_runner.LAB = Path(test_runner.__file__).parent / 'sl5_site'
        return test_runner.test(args.out, 'full')
    frozen = load_freeze()
    if args.phase in ('fast', 'full'):
        run(args.out, frozen, args.phase)
    elif args.phase == 'verify-parity':
        from .ar3 import verify_parity

        verify_parity(args.out)
    else:
        from .hl1_report import render

        preflight_check(args.out, (args.out,))
        install_guard(frozen['selection_inputs']['snapshot'], (OUT,), ())
        render(frozen, args.revision)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
