"""Replay the locked AR2 candidates against FZ4 and AR1b."""
import argparse
from dataclasses import asdict, replace
import os
from pathlib import Path
from shutil import disk_usage
import sys
from time import perf_counter

from . import ar1, ar1b, ar2_ceiling, ar2_hooks, cache, fz2, fz3, replay
from .ar2_hooks import BufferedManager, ObservedQueue, PullbackUniverse
from .gt1 import hard_lines, pair, paired_stats
from .guard import JOBS, check_dates, read_json, sha256
from .sl6 import coverage

OUT = JOBS / 'ar2'
PREREG_SHA = 'fd421e02a9169334696b48915c823295baf154106a734e6bc28ff3a361269c00'
AR1B_SHA = dict(zip(fz2.STAGES, (
    '1663856077b953800cb58f16ae53b45fd15a087cebd6548ff09028605c1fc870',
    'd9861cae3cb0691196f277ca88475c704de8b3e255d8599e49ffdbf9f9b1bc58',
    '8ffaa922d7e4d1e3e0c8f884a620fbb833c832d95290858e079e03f538351f4c',
    '8e99999e3b9fe1743c4b78d259606ad939a4d4656c9fdfe5755f2dd823794e5e',
    'fad735b3d123f975710d669cee23680abdc1463778c8b8f6001b6e1903b62ff5',
), strict=True))
BASES = {'L2.8': ar1.M, 'L1': ar1b.NAME}
CONTROL = 'L2.8 U-nb'
ARMS = ('K-21', 'X-buf', 'Q-2x', 'ALL')
AR2_COUNTERS = ('k21_triggers', 'k21_fills', 'q2x_triggers', 'q2x_fills', 'standby_reserved',
                'weak_close_buffered', 'ema9_buffered')


def disk(stage):
    free = disk_usage(OUT).free/1024**3
    print(f'{stage}: free={free:.3f} GiB', flush=True)
    if free < 3:
        raise RuntimeError('AR2 disk floor failed')
    return free


def inputs(runner, frozen, stage):
    base, ar1_recipes, accounts = ar1.stage_inputs(runner, frozen, stage)
    pinned = fz3.pinned_json(ar1b.OUT / f'{stage}.json', AR1B_SHA[stage])
    l1 = ar1_recipes[ar1b.NAME]
    assert not pinned['guard_denied'] and pinned['stage'] == stage
    assert replay.digest(pinned['spec']) == replay.digest(asdict(l1))
    return ({'L2.8': (base[ar1.M], accounts[ar1.M]), 'L1': (l1, pinned['rows'])},
            (base[ar1.U], accounts[ar1.U]))


def variant(base, name):
    universe = PullbackUniverse(**vars(base.universe)) if name in ('K-21', 'ALL') else base.universe
    queue = ObservedQueue(**vars(base.queue), widen=name in ('Q-2x', 'ALL'))
    manager = BufferedManager(**vars(base.manager)) if name in ('X-buf', 'ALL') else base.manager
    return replace(base, name=name, universe=universe, queue=queue, manager=manager)


def evaluate(runner, recipe, level, seed, baseline=None):
    tick = perf_counter()
    row, tape = runner.evaluate(recipe, level, seed)
    if baseline is not None:
        check_dates(baseline['manifest']['period'])
        assert (baseline['name'], baseline['leverage'], baseline['model'], baseline['fold'], baseline['seed']) == (
            recipe.name, level, recipe.model, recipe.fold, seed)
        fz2.seed_zero(row, baseline)
    elif recipe.name in ARMS:
        row['manifest']['code'] = replay.digest([row['manifest']['code'], sha256(ar2_hooks.__file__)])
    di, ci = (runner.context[k] for k in ('di', 'ci'))
    halves = ar2_ceiling.half_windows(runner.context['snap']['legs'])
    trades = tape['trades']
    timely = sum((di[t['entry']], t['code']) in halves for t in trades)
    matching_segments = {leg for t in trades for leg in halves.get((di[t['entry']], t['code']), ())}
    counts = dict.fromkeys(AR2_COUNTERS, 0)
    if isinstance(recipe.queue, ObservedQueue):
        counts.update(recipe.queue.counts)
        counts['k21_fills'] = sum(t['channel'] == 'K-21' for t in trades)
        counts['q2x_fills'] = sum(ci[t['code']] in recipe.queue.standby.get(di[t['entry']], ()) for t in trades)
    if isinstance(recipe.manager, BufferedManager):
        counts.update(recipe.manager.counts)
    active = [e['weight'] for e in tape['entries']]
    active.extend(e['weight_after'] for t in trades for e in t['executions'] if e['action'] == 'add')
    row['gt1'] = dict(max_active=max(active, default=0.))
    row['ar2'] = dict(half_entries=timely, timely_segments=len(matching_segments), coverage=coverage(row),
                      holding=row['daily_behavior']['long']['holding'][2], hard_lines=hard_lines(row),
                      **counts, seconds=perf_counter()-tick)
    return row, tape


def ceiling(runner, frozen):
    controls, _ = inputs(runner, frozen, 'pooled')
    results = {}
    for level, (base, archive) in controls.items():
        row, tape = evaluate(runner, base, level, 0, archive['0'])
        tape['active_days'] = set(row['active_days'])
        results[level] = ar2_ceiling.estimate(runner, level, base, {a: variant(base, a) for a in ARMS}, tape)
        print(f'{level} ceiling: ' + ', '.join(f'{a} {len(r["union"])}/28' for a, r in results[level].items()),
              flush=True)
    cache.write_json(OUT/'ceiling.json', dict(levels=results, free_gib=disk('ceiling'), guard_denied=runner.guard.denied))


def preflight(runner, frozen):
    assert not read_json(OUT/'ceiling.json')['guard_denied']
    tick = perf_counter()
    controls, _ = inputs(runner, frozen, 'pooled')
    results = {}
    for level, (base, archive) in controls.items():
        control, baseline = evaluate(runner, base, level, 0, archive['0'])
        # Cache the alternative book before timing each actual replay.
        runner.book(variant(base, 'K-21').universe)
        rows = {}
        for arm in ARMS:
            recipe = variant(base, arm)
            row, tape = evaluate(runner, recipe, level, 0)
            metrics = row['ar2']
            print(f'{level} {arm} {metrics["seconds"]:.3f}s: '
                  f'K21 {metrics["k21_triggers"]}/{metrics["k21_fills"]}, '
                  f'X {metrics["weak_close_buffered"]}/{metrics["ema9_buffered"]}, '
                  f'Q {metrics["q2x_triggers"]}/{metrics["q2x_fills"]}, '
                  f'hold {control["ar2"]["holding"]} -> {metrics["holding"]}', flush=True)
            rows[arm] = dict(row=row, audit=ar1.precheck(runner, recipe, tape, baseline))
        results[level] = dict(control=control, cases=rows)
    cache.write_json(OUT/'preflight.json', dict(levels=results, seconds=perf_counter()-tick,
                                               free_gib=disk('preflight'), guard_denied=runner.guard.denied))


def stage_run(runner, frozen, stage, arms, seeds, prior, pre):
    bases, reference = inputs(runner, frozen, stage)
    levels = {}
    for level, (base, archived) in bases.items():
        previous = prior.get('levels', {}).get(level, {})
        controls = dict(previous.get('controls', {}))
        if stage == 'pooled':
            if pre:
                controls['0'] = pre[level]['control']
        for seed in seeds:
            k = str(seed)
            if k not in controls:
                controls[k], _ = evaluate(runner, base, level, seed, archived[k])
        cases = {}
        for arm in arms[level]:
            rows = dict(previous.get('cases', {}).get(arm, {}).get('rows', {}))
            if stage == 'pooled' and pre:
                rows['0'] = pre[level]['cases'][arm]['row']
            for seed in seeds:
                k = str(seed)
                if k not in rows:
                    rows[k], _ = evaluate(runner, variant(base, arm), level, seed)
            if stage == 'next-open' and arm == 'Q-2x':
                fz2.seed_zero(rows['0'], controls['0'])
            matches = {k: pair(row, controls[k]) for k, row in rows.items()}
            assert all(m['v4']['kind'] == 'diagnostic' for m in matches.values())
            cases[arm] = dict(rows=rows, pairs=matches, spec=spec(base, arm))
            print(f'{stage} {level} {arm} seeds={len(rows)} '
                  f'dv4={paired_stats(matches.values())["v4"]["delta"]:+.3f}', flush=True)
        levels[level] = dict(controls=controls, cases=cases)
    recipe, archived = reference
    u_rows = dict(prior.get('reference', {}))
    for seed in seeds:
        k = str(seed)
        if k not in u_rows:
            u_rows[k], _ = evaluate(runner, recipe, 'L2.8', seed, archived[k])
    return dict(levels=levels, reference=u_rows, guard_denied=runner.guard.denied, free_gib=disk(stage))


def spec(base, arm):
    recipe = variant(base, arm)
    return dict(base=base.name, selection=asdict(base), k21=isinstance(recipe.universe, PullbackUniverse),
                xbuf=isinstance(recipe.manager, BufferedManager), q2x=recipe.queue.widen)


def decide(stages, arms):
    result = {}
    for level, group in arms.items():
        result[level] = {}
        for arm in group:
            summaries = {}
            for stage, data in stages.items():
                account = data['levels'][level]
                rows = account['cases'][arm]['rows']
                pairs = account['cases'][arm]['pairs']
                stats = paired_stats(pairs.values())
                for key in ('coverage', 'holding'):
                    vals = [row['ar2'][key]-account['controls'][k]['ar2'][key] for k, row in rows.items()]
                    stats[key] = dict(delta=sum(vals)/len(vals))
                summaries[stage] = stats
            pooled = summaries['pooled']
            delta = pooled['v4']['delta']
            checks = dict(pooled=delta >= 1 or (pooled['coverage']['delta'] >= 3 and delta >= -1),
                          drawdown=pooled['drawdown']['delta'] >= -.02, holding=pooled['holding']['delta'] > 0,
                          hard_lines=all(r['ar2']['hard_lines']
                                         for r in stages['pooled']['levels'][level]['cases'][arm]['rows'].values()))
            checks.update({stage: all(summaries[stage][k]['delta'] >= 0 for k in ('v4', 'compound'))
                           for stage in ar1.MAIN[1:]})
            checks.update({stage: summaries[stage]['v4']['delta'] >= -1 for stage in ar1.STRESS})
            result[level][arm] = dict(checks=checks, passed=all(checks.values()), stages=summaries)
    return result


def run(runner, frozen, phase):
    pre = read_json(OUT/'preflight.json')['levels']
    previous = read_json(OUT/'fast-decision.json') if phase == 'full' else None
    arms = {level: tuple(arm for arm in ARMS if (previous[level].get(arm, {}).get('passed')
                                                if previous else pre[level]['cases'][arm]['audit']['passed']))
            for level in BASES}
    if not any(arms.values()) and phase == 'full':
        return
    stages = {}
    for stage in fz2.STAGES:
        if previous and stage in ar1.STRESS:
            stages[stage] = read_json(OUT/f'fast-{stage}.json')
            continue
        seeds = range(3, 11) if previous else (0,) if stage in ar1.STRESS else range(3)
        prior = read_json(OUT/f'fast-{stage}.json') if previous else {}
        stages[stage] = stage_run(runner, frozen, stage, arms, seeds, prior, pre if not previous else None)
        cache.write_json(OUT/f'{phase}-{stage}.json', stages[stage])
    cache.write_json(OUT/f'{phase}-decision.json', decide(stages, arms))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('ceiling', 'preflight', 'fast', 'full', 'shape', 'verify-parity', 'tests'))
    phase = parser.parse_args().phase
    if os.environ.get('RFLOW_SELECTION_ONLY') != '1' or 'RFLOW_LAB_OPEN_LOG' not in os.environ:
        parser.error('AR2 requires selection-only mode and file-open auditing')
    if sha256(OUT/'PREREG_CN.md') != PREREG_SHA:
        raise ValueError('AR2 preregistration changed')
    if phase == 'tests':
        from . import __main__ as lab, test_runner
        test_runner.LAB = Path(test_runner.__file__).parent/'sl5_site'
        sys.argv[:] = ['lab', 'test', '--tier', 'full', '--out', str(OUT/'test-full')]
        return lab.main()
    frozen = ar1.load_inputs()
    if phase == 'verify-parity':
        from .report import finalize_parity
        from .verify_parity import run_parity

        out = OUT/'parity'
        result = run_parity(out)
        finalize_parity(out, result)
        if (result['matched'] != result['expected'] or result['frozen_files_verified'] != 350
                or result['guards_denied'] or result['disk_after_gib'] < 3):
            raise ValueError('Frozen account parity failed')
        return 0
    runner = ar1.start_runner(OUT, frozen)
    disk(phase)
    if phase == 'ceiling':
        ceiling(runner, frozen)
    elif phase == 'preflight':
        preflight(runner, frozen)
    elif phase == 'shape':
        bases, _ = inputs(runner, frozen, 'pooled')
        stats = ar2_ceiling.shape_funnel(runner, bases)
        cache.write_json(OUT/'shape-funnel.json', dict(stats=stats, guard_denied=runner.guard.denied,
                                                    free_gib=disk(phase)))
    else:
        run(runner, frozen, phase)
    if runner.guard.denied:
        raise RuntimeError('Selection guard denied an input')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
