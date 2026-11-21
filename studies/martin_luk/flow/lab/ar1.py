"""Replay AR1 using the FZ4 selection snapshot and account controls."""
import argparse
from collections import Counter, defaultdict
from dataclasses import asdict, replace
from itertools import pairwise
from math import isfinite
from pathlib import Path
from shutil import disk_usage
from statistics import fmean
from time import perf_counter

from . import cache, fz2, fz3, replay, sl7
from .gt1 import hard_lines, pair, paired_stats, segment_signals
from .guard import JOBS, L1, L2, check_dates, install_guard, preflight_check, read_json, sha256
from .spec import HOOKS, PYTHON_HOOKS, _candidate

OUT = JOBS / 'ar1'
FZ4 = JOBS / 'fz4'
FREEZE_SHA = 'fa90363eff62e3f4894d0c6b3ddd4d5c774b655654214b5a83f60f8bd3d93e3d'
PREREG_SHA = '52a1e8bc8c23987f5e694726842e88f2a167d3c439de4b8b8c91361b27c3c15b'
MAIN = fz2.STAGES[:3]
STRESS = fz2.STAGES[3:]
M, U, S = fz2.MODEL, 'U-nb', 'Sa_C50'
PAIRS = {'PE-a': M, 'PE-b': M, 'PE-u': U, 'U-nb-L1': S}
BUDGETS = ((1., 5, 3), (1.8, 8, 4), (2.8, 11, 5))


class ProgressiveExposure:
    def __init__(self, ema9, max_holdings):
        self.ema9 = ema9
        self.max_holdings = max_holdings
        self.previous = 0
        self.source_sha256 = sha256(__file__)

    def start(self, day, rules, positions, previous_close):
        ema9 = self.ema9[day-1]
        confirmed = sum(1 for j, q in positions.items()
                        if q.side > 0 and isfinite(previous_close[j]) and isfinite(ema9[j])
                        and previous_close[j] >= q.fill + (q.fill-q.stop0) and previous_close[j] > ema9[j])
        green = rules.max_gross == 2.8  # The frozen R-idx hook's green ceiling.
        tier = 2 if confirmed >= 2 and green else min(confirmed, 1)
        gross, slots, daily = BUDGETS[tier]
        slots = min(slots, self.max_holdings)
        paused = tier < self.previous or len(positions) > slots
        self.previous = tier
        # Zero new gross room stops proof adds as well as new entries. The
        # frozen engine continues exits and maintenance against its base rules.
        live = replace(rules, max_gross=0. if paused else gross, max_open=slots,
                       max_new_all=0 if paused else daily, max_new_long=0 if paused else daily)
        return live, dict(ar1_tier=tier, ar1_confirmed=confirmed, ar1_paused=paused,
                          ar1_gross=gross, ar1_daily=daily, ar1_slots=slots,
                          ps1_state=tier, ps1_risk=live.risk, ps1_max_open=slots)


def load_inputs():
    if sha256(OUT/'PREREG_CN.md') != PREREG_SHA:
        raise ValueError('AR1 preregistration changed')
    frozen = fz3.pinned_json(FZ4/'FREEZE.json', FREEZE_SHA)
    profiles = FZ4/frozen['scoring_profile']['path']
    if sha256(profiles) != frozen['scoring_profile']['sha256']:
        raise ValueError('FZ4 scoring profile changed')
    replay.PROFILE = profiles
    return frozen


def start_runner(out, frozen):
    preflight_check(out, (out,))
    frozen_code = frozen['lab_sha256']
    if any(sha256(replay.ROOT / path) != digest for path, digest in frozen_code.items()):
        raise ValueError('FZ4 lab changed')
    assets = frozen['model_assets']
    directory = Path(frozen['selection_inputs']['snapshot'])
    guard = install_guard(directory, (out,), (L1, L2, cache.HARNESS),
                          (*(Path(a['score_grid']) for a in assets.values()), *replay.INDEX_FILES.values()))
    runner = replay.Replay(out, guard)
    fz3.verify_inputs(runner, frozen)
    return runner


def stage_inputs(runner, frozen, stage):
    path = FZ4/f'{stage}.json'
    archived = fz3.pinned_json(path, frozen['replay_evidence'][str(path)])
    if archived['guard_denied'] or archived['stage'] != stage:
        raise ValueError(f'Invalid FZ4 archive: {stage}')
    cases = {c['name']: c['cases'][stage] for c in frozen['candidates'] if c['name'] in (M, U, S)}
    bases = {}
    for name, case in cases.items():
        raw = case['spec']
        settings = dict(raw)
        for hook in HOOKS:
            settings[hook] = {k: v for k, v in raw[hook].items() if k not in PYTHON_HOOKS or v is not None}
        recipe = bases[name] = _candidate(settings)
        assert replay.digest(asdict(recipe)) == replay.digest(raw)
        assert case['model_asset'] == f'{recipe.fold}/{recipe.model}'
        asset = frozen['model_assets'][case['model_asset']]
        training = cache.FOLDS[recipe.fold]
        fit_days = asset['fit']['fit_sessions']
        check_dates(fit_days)
        assert tuple(asset['training_years']) == training
        assert set(d[:4] for d in fit_days) == set(training)
        if recipe.fold != 'pooled':
            assert replay.EVAL_YEAR[recipe.fold] not in training
        key = recipe.fold, recipe.model
        if key not in runner.grids:
            grid = sl7.frozen_grid(asset)
            assert grid.shape == runner.panel['close'].shape and not grid.flags.writeable
            runner.grids[key] = grid
        saved = archived['cases'][name]
        assert replay.digest(saved['spec']) == replay.digest(raw)
        fz2.seed_zero(saved['accounts']['0'], case['seed_zero'])

    own = {
        'PE-a': replace(bases[M], name='PE-a'),
        'PE-b': replace(bases[M], name='PE-b', queue=replace(bases[M].queue, risk=.0075)),
        'PE-u': replace(bases[U], name='PE-u'),
        'U-nb-L1': replace(bases[U], name='U-nb-L1', queue=bases[S].queue, manager=bases[S].manager,
                           gate=bases[S].gate),
    }
    return bases, own, {name: archived['cases'][name]['accounts'] for name in cases}


def level(name):
    return 'L1' if PAIRS.get(name, name) == S else 'L2.8'


def audit_ladder(tape, context, panel, cap):
    """Reconstruct prior-close holdings independently from the settled ledger."""
    starts, ends, active = defaultdict(list), defaultdict(list), {}
    additions = Counter(e['time'] for t in tape['trades'] for e in t['executions'] if e['action'] == 'add')
    for trade in tape['trades']:
        starts[trade['entry']].append(trade)
        if trade['why'] != 'end':
            ends[trade['exit']].append(trade)
    previous = 0
    for item in tape['gate']:
        day, d = item['day'], context['di'][item['cutoff']]
        confirmed = sum(t['side'] == 1 and
                        panel['close'][d, j] >= (t['fill'] + (t['fill']-t['stop'])) and
                        panel['close'][d, j] > panel['e9'][d, j]
                        for j, t in active.items())
        tier = 2 if confirmed >= 2 and not item['index_below'] else min(confirmed, 1)
        gross, slots, daily = BUDGETS[tier]
        paused = tier < previous or len(active) > min(cap, slots)
        assert (item['ar1_tier'], item['ar1_confirmed'], item['ar1_paused']) == (tier, confirmed, paused)
        assert (item['ar1_gross'], item['ar1_daily'], item['ar1_slots']) == (gross, daily, min(cap, slots))
        assert item['max_gross'] == (0. if paused else gross)
        assert item['max_new'] == (0 if paused else daily)
        if paused:
            assert not item['entries'] and not additions[day]
        previous = tier
        active.update((context['ci'][t['code']], t) for t in starts[day])
        for trade in ends[day]:
            j = context['ci'][trade['code']]
            if active.get(j) is trade:
                del active[j]


def evaluate(runner, recipe, seed):
    cap = 8 if recipe.name == 'PE-b' else 11
    regime = ProgressiveExposure(runner.panel['e9'], cap) if recipe.name.startswith('PE-') else None
    row, tape = runner.evaluate(recipe, level(recipe.name), seed, regime=regime)
    if regime is not None:
        audit_ladder(tape, runner.context, runner.panel, cap)
    weights = [e['weight'] for e in tape['entries']]
    weights.extend(e['weight_after'] for t in tape['trades'] for e in t['executions'] if e['action'] == 'add')
    row['gt1'] = dict(max_active=max(weights, default=0.))
    row['ar1_hard_lines'] = hard_lines(row)
    print(f'{recipe.name}/{recipe.fold} seed={seed}: v4={row["summary"]["v4"]:.3f}', flush=True)
    return row, tape


def precheck(runner, recipe, tape, baseline):
    grid = runner.scores(recipe)
    legs = runner.context['snap']['legs']
    assert len(legs) == 28
    dates, codes = runner.context['days'], runner.context['ci']
    entrants = [{(e['day'], e['code']): e['weight'] for e in t['entries']} for t in (baseline, tape)]
    blocked, weakened = [], {}
    for leg in legs:
        code = leg['code']
        half = range(leg['first'], (leg['first']+leg['peak'])//2+1)
        if not any(isfinite(grid[d, codes[code]]) for d in half):
            blocked.append(leg['key'])
        ref, own = (max((entry.get((dates[d], code), 0.) for d in half), default=0.) for entry in entrants)
        if own < .8*ref:
            weakened[leg['key']] = dict(base=ref, own=own)
    result = dict(blocked=blocked, weakened=weakened, passed=not blocked and len(weakened) <= 5)
    if recipe.name.startswith('PE-'):
        trace = tape['gate']
        tiers = [item['ar1_tier'] for item in trace]
        days = {runner.context['di'][item['day']] for item in trace if item['ar1_tier'] == 0}
        signals = segment_signals(runner, recipe, days)
        total = segment_signals(runner, recipe, set(runner.sessions))
        counts = Counter(tiers)
        result.update(tiers=[counts[tier] for tier in range(3)], switches=sum(a != b for a, b in pairwise(tiers)),
                      signals_l1=signals, signals_total=total,
                      paused=sum(item['ar1_paused'] for item in trace))
        print(f'{recipe.name}: days={result["tiers"]}, switches={result["switches"]}, '
              f'first-half 1.0x dates={len(signals["signal_days"])}/{len(total["signal_days"])}, '
              f'paused={result["paused"]}', flush=True)
    return result


def preflight(runner, frozen, out):
    started = perf_counter()
    bases, recipes, accounts = stage_inputs(runner, frozen, 'pooled')
    controls = {}
    for name, recipe in bases.items():
        row, controls[name] = evaluate(runner, recipe, 0)
        fz2.seed_zero(row, accounts[name]['0'])
    details, rows = {}, {}
    for name, recipe in recipes.items():
        rows[name], tape = evaluate(runner, recipe, 0)
        details[name] = precheck(runner, recipe, tape, controls[PAIRS[name]])
        print(f'{name}: blocked={len(details[name]["blocked"])}, weakened={len(details[name]["weakened"])} '
              f'passed={details[name]["passed"]}', flush=True)
    cache.write_json(out/'preflight.json', dict(details=details, rows=rows,
                                               seconds=perf_counter()-started, guard_denied=runner.guard.denied))
    return details, rows


def run_stage(runner, frozen, stage, names, seeds, prior):
    _, recipes, archived = stage_inputs(runner, frozen, stage)
    rows, controls, matches = {}, {}, {}
    for name in names:
        rows[name] = dict(prior.get(name, {}))
        ref = PAIRS[name]
        for seed in seeds:
            if str(seed) not in rows[name]:
                rows[name][str(seed)], _ = evaluate(runner, recipes[name], seed)
        controls[ref] = {seed: archived[ref][seed] for seed in rows[name]}
        matches[name] = {seed: pair(row, controls[ref][seed]) for seed, row in rows[name].items()}
    return dict(rows=rows, controls=controls, pairs=matches,
                specs={name: asdict(recipes[name]) for name in names}, guard_denied=runner.guard.denied)


def distance(value, lo, hi):
    return max(lo-value, value-hi, 0.)


def decide(data, names):
    result = {}
    for name in names:
        summary, losing = {}, {}
        for stage, record in data.items():
            rows = record['rows'][name]
            controls = record['controls'][PAIRS[name]]
            summary[stage] = paired_stats(record['pairs'][name].values())
            losing[stage] = [sum(row['summary']['compound'] < 0 for row in group.values())
                             for group in (rows, controls)]
        pooled = data['pooled']
        groups = pooled['rows'][name].values(), pooled['controls'][PAIRS[name]].values()
        holdings = [fmean(row['likeness_scale']['holdings'] for row in group) for group in groups]
        peak = [fmean(row['likeness_scale']['winner_peak'] for row in group) for group in groups]
        checks = dict(v4=summary['pooled']['v4']['delta'] >= -1,
                      hard_lines=all(r['ar1_hard_lines'] for r in pooled['rows'][name].values()),
                      **{stage: summary[stage]['v4']['delta'] >= -1 for stage in STRESS})
        if level(name) == 'L1':
            checks.update({stage: losing[stage][0] < losing[stage][1] for stage in MAIN[1:]})
        else:
            drawdown, compound = (summary['pooled'][metric] for metric in ('drawdown', 'compound'))
            checks.update(drawdown=drawdown['delta'] >= .03,
                          return_ratio=compound['candidate'] >= .85*compound['reference'],
                          concentration=(distance(holdings[1], 3, 4)-distance(holdings[0], 3, 4) >= 1. or
                                         distance(peak[1], .2, .3)-distance(peak[0], .2, .3) >= .02))
            checks.update({stage: all(summary[stage][m]['delta'] >= 0 for m in ('v4', 'compound'))
                           for stage in MAIN[1:]})
        result[name] = dict(passed=all(checks.values()), checks=checks, summary=summary, losing=losing,
                            holdings=holdings, winner_peak=peak)
    return result


def run(runner, frozen, out, phase):
    details = read_json(out/'preflight.json')
    if phase == 'fast':
        names = [name for name, audit in details['details'].items() if audit['passed']]
        prior = {'pooled': {'rows': {name: {'0': details['rows'][name]} for name in names}}}
        seeds = (0, 1, 2)
    else:
        fast = read_json(out/'fast-decision.json')
        names = [name for name, audit in fast.items() if audit['passed']]
        prior = {stage: read_json(out/f'fast-{stage}.json') for stage in fz2.STAGES}
        seeds = range(3, 11)
    print(f'{phase}: {names}', flush=True)
    data = {}
    for stage in fz2.STAGES:
        if phase == 'full' and stage in STRESS:
            data[stage] = prior[stage]
            continue
        initial = prior.get(stage, {}).get('rows', {})
        data[stage] = run_stage(runner, frozen, stage, names, (0,) if stage in STRESS else seeds, initial)
        cache.write_json(out/f'{phase}-{stage}.json', data[stage])
        print(f'{phase}/{stage}: free={disk_usage(out).free / 1024**3:.3f} GiB', flush=True)
    cache.write_json(out/f'{phase}-decision.json', decide(data, names))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('preflight', 'fast', 'full', 'verify-parity'))
    args = parser.parse_args()
    out = OUT
    frozen = load_inputs()
    if args.phase == 'verify-parity':
        from .report import finalize_parity
        from .verify_parity import run_parity

        result = run_parity(out/'parity')
        finalize_parity(out/'parity', result)
        if (result['matched'] != result['expected'] or result['frozen_files_verified'] != 350
                or result['guards_denied'] or result['disk_after_gib'] < 3):
            raise ValueError('Frozen account parity failed')
        return
    runner = start_runner(out, frozen)
    print(f'{args.phase}: free={disk_usage(out).free / 1024**3:.3f} GiB', flush=True)
    if args.phase == 'preflight':
        preflight(runner, frozen, out)
    else:
        run(runner, frozen, out, args.phase)
    if runner.guard.denied or disk_usage(out).free < 3*1024**3:
        raise ValueError('AR1 guard or disk check failed')


if __name__ == '__main__':
    main()
