"""Run the preregistered AR3 selection-period short-book study."""
import argparse
from collections import Counter
from dataclasses import asdict
import os
from pathlib import Path
from statistics import fmean
from time import perf_counter

from . import ar1, ar2, ar3_shorts as shorts, cache, fz2, replay
from .gt1 import pair, paired_stats
from .guard import JOBS, preflight_check, read_json, sha256

OUT = JOBS/'ar3'
PREREG_SHA = '1f05550bf8647492d428f4eee17ff3e24fb558321ae202a2ac094ce81b705325'


def long_replay(runner, level, recipe, archive, seed):
    row, tape = runner.evaluate(recipe, level, seed)
    proof = fz2.seed_zero(row, archive[str(seed)])
    assert row['fold'] == recipe.fold
    return row, tape, proof


def combined_account(runner, base, tape, sleeve, arm):
    curve = tape['curve']
    days = curve['days']
    combo = dict(days=days, equity=[a+b for a, b in zip(curve['equity'], sleeve['contribution'], strict=True)])
    trades = [*tape['trades'], *sleeve['trades']]
    assert replay.digest([trades[:len(tape['trades'])], curve]) == tape['sha256'] == base['ledger_sha256']
    assert replay.dn.period_results(curve) == base['periods']
    years = tuple(base['annual'])
    ledger = dict(curve=combo, trades=trades, attempts=[])
    row = replay.score_account(runner.context, runner.panel, ledger, years)
    manifest = dict(base['manifest'])
    manifest['code'] = replay.digest([manifest['code'], sha256(__file__), sha256(shorts.__file__)])
    row.update(name=arm, leverage=base['leverage'], seed=base['seed'], manifest=manifest,
               mask_sha256=base['mask_sha256'], periods=replay.dn.period_results(combo),
               capital=replay.dn.capital(runner.panel, ledger, runner.context),
               max_daily=max(Counter(t['entry'] for t in trades).values(), default=0),
               daily_behavior=replay.dn.behavior(runner.panel, trades, runner.context['di'], runner.context['ci']))
    row['summary'] = replay.summarize(row)
    row['trade_stats'] = replay.annual_stats(trades)
    row['realized'] = replay.realized_weights(dict(tape, curve=combo), runner.panel, runner.context)
    if len(years) == 2:
        seal = replay.digest([trades, combo])
        ledger['sha256'] = row['ledger_sha256'] = seal
        row['likeness'] = replay.measure(ledger, row)
    return row


def audit_case(sleeve):
    return (sleeve['longest'] <= shorts.MAX_AGE and sleeve['count']*4 <= sleeve['long_count']
            and sleeve['holdings_peak'] <= shorts.SLOTS and sleeve['gross_peak'] <= shorts.GROSS+1e-10
            and not sleeve['actions'].get('unfillable'))


def slim(row):
    return {k: row[k] for k in ('summary', 'score', 'trade_stats', 'realized', 'likeness') if k in row}


def precheck(runner, frozen, books, funnel, out):
    controls, _ = ar2.inputs(runner, frozen, 'pooled')
    tick = perf_counter()
    records = {}
    days = runner.context['days']
    months = sorted({days[d][:7] for d in runner.sessions})
    for arm, book in books.items():
        monthly = dict.fromkeys(months, 0)
        for d, names in book.items():
            monthly[days[d-1][:7]] += len(names)
        records[arm] = dict(signals=sum(monthly.values()), monthly=monthly, fills={})
        print(f'{arm} signals={sum(monthly.values())} monthly={monthly}', flush=True)
    for level, (recipe, archive) in controls.items():
        _, tape, _ = long_replay(runner, level, recipe, archive, 0)
        for arm, book in books.items():
            sleeve = shorts.simulate(runner, recipe, level, tape, book, arm, 'pooled')
            records[arm]['fills'][level] = sleeve['count']
            print(f'{arm} {level} fills={sleeve["count"]}', flush=True)
    cache.write_json(out/'preflight.json', dict(arms=records, funnel=funnel, seconds=perf_counter()-tick,
                                              guard_denied=runner.guard.denied))


def run_stage(runner, frozen, books, stage, arms, seeds, previous):
    controls, _ = ar2.inputs(runner, frozen, stage)
    levels = {}
    for level, (recipe, archive) in controls.items():
        if not arms[level]:
            continue
        earlier = previous.get('levels', {}).get(level, {})
        baselines = dict(earlier.get('bases', {}))
        cases = {arm: dict(earlier.get('cases', {}).get(arm, {})) for arm in arms[level]}
        for seed in seeds:
            key = str(seed)
            base, tape, proof = long_replay(runner, level, recipe, archive, seed)
            baselines[key] = dict(slim(base), replay=proof)
            for arm in arms[level]:
                options = runner, recipe, level, tape, books[arm], arm, stage
                sleeve = shorts.simulate(*options)
                independent = shorts.simulate(*options, standalone=True)
                combo = combined_account(runner, base, tape, sleeve, arm)
                comparison = pair(combo, base)
                assert all(p['kind'] == 'diagnostic' for p in comparison.values())
                for account in (sleeve, independent):
                    del account['contribution']
                cases[arm][key] = dict(combined=slim(combo), sleeve=sleeve, independent=independent,
                                      delta=comparison, execution=audit_case(sleeve) and audit_case(independent))
        levels[level] = dict(bases=baselines, cases=cases, spec=asdict(recipe))
        for arm, rows in cases.items():
            paired = paired_stats([r['delta'] for r in rows.values()])
            print(f'{stage} {level} {arm} n={len(rows)} independent={fmean(r["independent"]["pnl"] for r in rows.values()):+.4%} '
                  f'dv4={paired["v4"]["delta"]:+.3f}', flush=True)
    return dict(levels=levels, guard_denied=runner.guard.denied, free_gib=preflight_check(
        runner.out, (runner.out,))[str(runner.out)])


def decide(stages, arms):
    decision = {}
    for level, names in arms.items():
        decision[level] = {}
        for arm in names:
            checks, stats = {}, {}
            for stage in fz2.STAGES:
                rows = list(stages[stage]['levels'][level]['cases'][arm].values())
                metrics = paired_stats([r['delta'] for r in rows])
                independent = [r['independent']['pnl'] for r in rows]
                attached = [r['sleeve']['pnl'] for r in rows]
                stats[stage] = dict(n=len(rows), independent=fmean(independent), attached=fmean(attached),
                                    loss_seeds=sum(v < 0 for v in independent), paired=metrics)
                checks[f'{stage}_execution'] = all(r['execution'] for r in rows)
                if stage in ar1.MAIN:
                    checks[f'{stage}_independent'] = fmean(independent) > 0.
                    checks[f'{stage}_combined_return'] = fmean(attached) >= 0.
                    checks[f'{stage}_combined_drawdown'] = all(
                        r['delta']['drawdown']['candidate']-r['delta']['drawdown']['reference'] >= -.01 for r in rows)
                else:
                    checks[f'{stage}_v4'] = metrics['v4']['delta'] >= -1
            checks['pooled_v4'] = stats['pooled']['paired']['v4']['delta'] >= 1.
            decision[level][arm] = dict(passed=all(checks.values()), checks=checks, stages=stats)
    return decision


def run(runner, frozen, books, phase, out):
    preflight = read_json(out/'preflight.json')
    assert preflight['guard_denied'] == 0
    if phase == 'fast':
        arms = {level: shorts.ARMS for level in ar2.BASES}
    else:
        prior = read_json(out/'fast-decision.json')
        arms = {level: tuple(arm for arm, row in cases.items() if row['passed']) for level, cases in prior.items()}
        if not any(arms.values()):
            cache.write_json(out/'full-decision.json', dict(expanded=False, arms=arms))
            return

    stages = {}
    for stage in fz2.STAGES:
        previous = read_json(out/f'fast-{stage}.json') if phase == 'full' else {}
        if phase == 'full' and stage in ar1.STRESS:
            stages[stage] = previous
            continue
        seeds = range(3, 11) if phase == 'full' else (0,) if stage in ar1.STRESS else range(3)
        stages[stage] = run_stage(runner, frozen, books, stage, arms, seeds, previous)
        cache.write_json(out/f'{phase}-{stage}.json', stages[stage])
    cache.write_json(out/f'{phase}-decision.json', decide(stages, arms))


def verify_parity(out):
    from .report import finalize_parity
    from .verify_parity import run_parity

    evidence = run_parity(out)
    finalize_parity(out, evidence)
    assert evidence['matched'] == evidence['expected'] == {'V3': 104, 'V4': 30}
    assert evidence['frozen_files_verified'] == 350
    assert not evidence['guards_denied'] and evidence['disk_after_gib'] >= 3.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('preflight', 'fast', 'full', 'verify-parity', 'tests'))
    parser.add_argument('--out', type=Path, default=OUT)
    args = parser.parse_args()
    phase, out = args.phase, args.out.resolve()
    if os.environ.get('RFLOW_SELECTION_ONLY') != '1' or not os.environ.get('RFLOW_LAB_OPEN_LOG'):
        parser.error('AR3 requires selection-only mode and file-open auditing')
    if sha256(out/'PREREG_CN.md') != PREREG_SHA:
        raise ValueError('AR3 preregistration changed')
    if phase == 'tests':
        from . import test_runner
        test_runner.LAB = Path(test_runner.__file__).parent/'sl5_site'
        return test_runner.test(out/'test-full', 'full')
    frozen = ar1.load_inputs()
    if phase == 'verify-parity':
        verify_parity(out/'parity')
        return 0
    runner = ar1.start_runner(out, frozen)
    books, funnel = shorts.signals(runner)
    if phase == 'preflight':
        precheck(runner, frozen, books, funnel, out)
    else:
        run(runner, frozen, books, phase, out)
    assert not runner.guard.denied
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
