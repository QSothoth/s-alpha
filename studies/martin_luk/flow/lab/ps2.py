"""Run the independently gated PS2 selection-period comparisons."""
import argparse
from pathlib import Path
from statistics import fmean
from time import perf_counter

from . import cache, fz2, ps1
from .gt1 import BASES, hard_lines, match_baseline, pair, paired_stats
from .guard import JOBS, check_dates, read_json, sha256
from .replay import digest

PS2 = JOBS / 'ps2'
PREREG_SHA = '3e52f82f84f080c5c4d054c0a1d681cf996538f61e42624bfc35904d0eed57b8'


def verify_locks():
    if sha256(PS2 / 'PREREG_CN.md') != PREREG_SHA:
        raise ValueError('PS2 preregistration changed')
    ps1.verify_locks()


def run_pooled(out):
    started = perf_counter()
    level, mode = 'L2.8', 'RS-d'
    runner = fz2.pooled_replay(out)
    verify_locks()
    base = fz2.recipe_for('pooled', BASES[level][1])
    signals = ps1.signals_for(runner, {level: base})[level]
    static = ps1.distribution(runner, base, {d: row['ps1_raw'] for d, row in signals.items()})
    static_seconds = perf_counter() - started
    print(f'RS-d raw states {static["days"]} at {static_seconds:.2f}s', flush=True)

    bases = fz2.archived_rows('pooled', base.name, level, {})
    control = read_json(JOBS / 'gt3/diagnosis/L2.8-seed0.json')
    check_dates(control['curve']['days'])
    if digest([control['trades'], control['curve']]) != bases[0]['ledger_sha256']:
        raise ValueError('Seed 0 control differs from SEAL-V2')
    row, tape = ps1.assess(runner, level, base, mode, 0, signals)
    preflight = ps1.preflight(runner, base, tape, control)
    seconds = perf_counter() - started
    print(f'RS-d seed 0 states {preflight["days"]}, weakened {len(preflight["weakened"])} '
          f'at {seconds:.2f}s, stop={preflight["stop"]}', flush=True)
    cache.write_json(out / 'preflight.json', dict(
        static=static, static_seconds=static_seconds, exact=preflight, seconds=seconds,
        trace=tape['gate'], monthly=ps1.monthly(tape), base_monthly=ps1.monthly(control)))
    del tape, control

    rows, pairs = [row], [pair(row, bases[0])]
    fast = full = None
    checks = {'full_seeds': False}
    if not preflight['stop']:
        for seed in range(1, 11):
            row, _ = ps1.assess(runner, level, base, mode, seed, signals)
            rows.append(row)
            pairs.append(pair(row, bases[seed]))
            if seed == 2:
                fast = paired_stats(pairs)
                if fast['drawdown']['delta'] <= 0:
                    break
        if len(rows) == 11:
            full = paired_stats(pairs)
            checks = dict(
                full_seeds=True,
                drawdown=full['drawdown']['delta'] >= .03,
                v4=full['v4']['delta'] >= -1.,
                compound=full['compound']['candidate'] >= .85*full['compound']['reference'],
                top_three=fmean(r['gt1']['top_three'] for r in rows) >= .85*fmean(
                    sum(w['pnl'] for w in bases[r['seed']]['taste']) for r in rows),
                hard_lines=all(map(hard_lines, rows)))
    cache.write_json(out / 'pooled.json', dict(
        level=level, mode=mode, rows=rows, pairs=pairs, bases={r['seed']: bases[r['seed']] for r in rows},
        fast=fast or paired_stats(pairs), full=full, stop_preflight=preflight['stop'],
        checks=checks, stress=all(checks.values()), prereg_sha256=PREREG_SHA, guards_denied=runner.guard.denied))


def stress_checks(stage, level, comparison):
    v4 = comparison['v4']
    if level == 'L1' and stage in ('aud7', 'next-open'):
        return {'v4': v4['candidate'] >= v4['reference'] - 1.}
    metrics = ('v4', 'compound') if level == 'L1' else ('v4', 'compound', 'drawdown')
    return {key: comparison[key]['candidate'] >= comparison[key]['reference'] for key in metrics}


def run_stress(out, stage):
    runner = fz2.cross_replay(out, stage) if stage.startswith('cross') else fz2.pooled_replay(out)
    verify_locks()
    pooled = read_json(PS2 / 'run/pooled.json')
    if pooled['prereg_sha256'] != PREREG_SHA:
        raise ValueError('PS2 pooled results use a different preregistration')
    modes = {'L1': 'RS-a'}
    if pooled['stress']:
        modes['L2.8'] = 'RS-d'
    recipes = {level: fz2.recipe_for(stage, BASES[level][1]) for level in modes}
    signals = ps1.signals_for(runner, recipes)
    cases = {}
    for level, base in recipes.items():
        control, _ = runner.evaluate(base, level, 0)
        if stage == 'next-open':
            archived = read_json(fz2.OUT / 'pooled/next-open.json')['accounts'][f'{base.name} {level}']['0']
        else:
            archived = fz2.archived_rows(stage, BASES[level][1], level, {})[0]
        match_baseline(control, archived)
        row, _ = ps1.assess(runner, level, base, modes[level], 0, signals[level])
        comparison = pair(row, control)
        checks = {} if stage == 'next-open' and level == 'L2.8' else stress_checks(stage, level, comparison)
        cases[level] = dict(own=row, base=control, pair=comparison, checks=checks,
                            passed=all(checks.values()) if checks else None)
    cache.write_json(out / 'stress.json', dict(
        stage=stage, cases=cases, guards_denied=runner.guard.denied, prereg_sha256=PREREG_SHA))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=('pooled', *ps1.STRESSES))
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    if args.stage == 'pooled':
        run_pooled(args.out.resolve())
    else:
        run_stress(args.out.resolve(), args.stage)


if __name__ == '__main__':
    main()
