"""Run the locked PS1 selection-period comparison and conditional stress checks."""
import argparse
from collections import Counter
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from statistics import fmean
from time import perf_counter

from . import cache, fz2
from .gt1 import BASES, SEAL, hard_lines, match_baseline, pair, paired_stats, segment_signals, weakened_segments
from .guard import JOBS, check_dates, read_json, sha256
from .regime_sizing import MODES, RegimeSizing, index_states, market_signals
from .replay import EVAL_YEAR, INDEX_FILES, digest

PS1 = JOBS / 'ps1'
FZ2_SHA = '8f90b0023a8c8dedaf8ed3422800a227550bf16ef0f815c07d50caafb8a147e8'
STRESSES = ('cross-forward', 'cross-reverse-warm', 'aud7', 'next-open')


def verify_locks():
    checksum, name = (PS1 / 'PREREG_CN.md.sha256').read_text().split()
    if name != 'PREREG_CN.md' or sha256(PS1 / name) != checksum:
        raise ValueError('PS1 preregistration changed')
    path = fz2.OUT / 'FREEZE.json'
    if sha256(path) != FZ2_SHA:
        raise ValueError('FZ2 manifest changed')
    frozen = read_json(path)
    for source, expected in frozen['archived_inputs'].items():
        if Path(source).is_relative_to(SEAL) and Path(source).name in ('spec.json', 'fits.json', 'experiment.json'):
            if sha256(source) != expected:
                raise ValueError(f'Frozen SEAL-V2 input changed: {source}')
    return checksum


def signal_sessions(runner, recipe):
    if recipe.fold == 'pooled':
        return runner.sessions
    year = EVAL_YEAR[recipe.fold]
    indices = [d for d in runner.sessions if runner.context['days'][d].startswith(year)]
    return range(indices[0], indices[-1]+1)


def signals_for(runner, recipes):
    indexes = index_states(INDEX_FILES, runner.context['days'])
    return {level: market_signals(runner, base if level == 'L2.8' else replace(base, model='PF1'),
                                  signal_sessions(runner, base), indexes) for level, base in recipes.items()}


def distribution(runner, recipe, states):
    counts = Counter(states.values())
    changes = sum(a != b for a, b in pairwise(states.values()))
    by_state = [segment_signals(runner, recipe, {d for d, s in states.items() if s == state})
                for state in range(1, 5)]
    return dict(days=[counts[s] for s in range(1, 5)], switches=changes,
                mean_run=len(states)/(changes+1), signals=by_state)


def monthly(tape):
    opening = previous = 1.
    results = {}
    for day, equity, item in zip(tape['curve']['days'], tape['curve']['equity'], tape['gate'], strict=True):
        month = day[:7]
        if month not in results:
            opening = previous
            results[month] = dict(days=[0]*4, state_pnl=[0.]*4)
        current = results[month]
        if state := item.get('ps1_state'):
            current['days'][state-1] += 1
            current['state_pnl'][state-1] += (equity-previous)/opening
        current.update(return_=equity/opening-1, nav=equity)
        previous = equity
    return results


def sized_recipe(base, mode):
    return replace(base, name=mode, gate=replace(base.gate, mode='none'))


def assess(runner, level, base, mode, seed, signals):
    recipe = sized_recipe(base, mode)
    row, tape = runner.evaluate(recipe, level, seed, regime=RegimeSizing(mode, level, signals))
    weights = [e['weight'] for e in tape['entries']]
    weights.extend(e['weight_after'] for trade in tape['trades'] for e in trade['executions'] if e['action'] == 'add')
    closed = [trade for trade in tape['trades'] if trade['pnl'] > 0 and trade['why'] != 'end']
    annual_tail, opening = {}, 1.
    for year, annual in row['summary']['annual'].items():
        wins = sorted((trade['pnl'] for trade in closed if trade['exit'].startswith(year)), reverse=True)
        profit = annual['return_'] * opening
        annual_tail[year] = dict(top3_net_share=sum(wins[:3])/profit if profit > 0. else None,
                                 return_without_max=annual['return_'] - max(wins, default=0.)/opening)
        opening += profit
    row['gt1'] = dict(max_active=max(weights, default=0.), top_three=sum(w['pnl'] for w in row['taste']))
    row['ps1'] = dict(confirmations=sum(item['ps1_confirmed'] for item in tape['gate']),
                      unlocks=sum(item['ps1_unlocked'] for item in tape['gate']),
                      annual_tail=annual_tail)
    print(f'{mode} {level} seed {seed}: v4 {row["summary"]["v4"]:.2f}', flush=True)
    return row, tape


def preflight(runner, base, tape, control):
    di = runner.context['di']
    assert tape['curve']['days'] == control['curve']['days']
    states = {di[t['day']]: t['ps1_state'] for t in tape['gate']}
    strict = {di[item['day']] for item, ref in zip(tape['gate'], control['gate'], strict=True)
              if item['max_gross'] < ref['max_gross'] or item['max_new'] < ref['max_new']
              or item['ps1_risk'] < base.queue.risk or item['ps1_max_open'] < 15}
    result = distribution(runner, base, states)
    weakened = weakened_segments(runner, strict, tape, control)
    defensive = weakened_segments(runner, {d for d in strict if states[d] >= 3}, tape, control)
    return dict(result, weakened=weakened, defensive_weakened=defensive,
                stop=len(weakened) > 5 or sum(result['days'][2:]) > len(states)/2)


def eligibility(mode_cases, bases):
    if any(len(case['rows']) != 11 for case in mode_cases):
        return dict(full_seeds=False)
    checks = {'full_seeds': True}
    for case in mode_cases:
        level, rows, stats = case['level'], case['rows'], case['full']
        reference = [bases[level][row['seed']] for row in rows]
        checks[f'{level} v4'] = stats['v4']['delta'] >= -1
        checks[f'{level} return'] = stats['compound']['candidate'] >= .85*stats['compound']['reference']
        checks[f'{level} top_three'] = fmean(row['gt1']['top_three'] for row in rows) >= .85*fmean(
            sum(w['pnl'] for w in row['taste']) for row in reference)
        checks[f'{level} mean_win'] = fmean(row['trade_stats']['mean_win'] for row in rows) >= .90*fmean(
            row['trade_stats']['mean_win'] for row in reference)
        checks[f'{level} hard_lines'] = all(map(hard_lines, rows))
        if level == 'L2.8':
            checks['L2.8 drawdown'] = stats['drawdown']['delta'] >= .03
        else:
            checks['L1 no_new_losing_seed'] = all(
                any(y['return_'] < 0 for y in ref['summary']['annual'].values())
                or all(y['return_'] >= 0 for y in row['summary']['annual'].values())
                for row, ref in zip(rows, reference, strict=True))
    return checks


def run_pooled(out):
    started = perf_counter()
    runner = fz2.pooled_replay(out)
    prereg = verify_locks()
    recipes = {level: fz2.recipe_for('pooled', name) for level, (_, name) in BASES.items()}
    signals = signals_for(runner, recipes)
    archives = {}
    bases = {level: fz2.archived_rows('pooled', base.name, level, archives) for level, base in recipes.items()}
    pf1 = fz2.archived_rows('pooled', 'PF1_C50', 'L2.8', archives)
    static = {level: distribution(runner, base, {d: row['ps1_raw'] for d, row in signals[level].items()})
              for level, base in recipes.items()}
    static_seconds = perf_counter()-started
    for level, stat in static.items():
        print(f'{level} raw states {stat["days"]} switches {stat["switches"]} mean_run {stat["mean_run"]:.2f} '
              f'first_half_days {[len(x["signal_days"]) for x in stat["signals"]]} at {static_seconds:.2f}s', flush=True)
    controls = {}
    for level, rows in bases.items():
        control = read_json(JOBS/'gt3/diagnosis'/f'{level}-seed0.json')
        check_dates(control['curve']['days'])
        if digest([control['trades'], control['curve']]) != control['sha256'] or control['sha256'] != rows[0]['ledger_sha256']:
            raise ValueError(f'Seed 0 control differs from SEAL-V2: {level}')
        controls[level] = control
    preflighted = {}
    cases = {}
    for mode in MODES:
        for level, base in recipes.items():
            row, tape = assess(runner, level, base, mode, 0, signals[level])
            details = preflight(runner, base, tape, controls[level])
            preflighted[f'{mode} {level}'] = dict(details, monthly=monthly(tape), trace=tape['gate'])
            print(f'{mode} {level} states {details["days"]} switches {details["switches"]} '
                  f'mean_run {details["mean_run"]:.2f} first_half_days {[len(x["signal_days"]) for x in details["signals"]]} '
                  f'weakened {len(details["weakened"])} passed {not details["stop"]} '
                  f'at {perf_counter()-started:.2f}s', flush=True)
            cases[mode, level] = dict(mode=mode, level=level, stop_preflight=details['stop'], rows=[row])
    cache.write_json(out/'preflight.json', dict(static=static, static_seconds=static_seconds, cases=preflighted,
                                               seconds=perf_counter()-started))

    def add_seeds(mode, seeds):
        for seed in seeds:
            for level, base in recipes.items():
                case = cases[mode, level]
                if not case['stop_preflight']:
                    row, _ = assess(runner, level, base, mode, seed, signals[level])
                    case['rows'].append(row)

    checks, winners = {}, []
    for mode in MODES:
        add_seeds(mode, (1, 2))
        group = [cases[mode, level] for level in recipes]
        for case in group:
            case['fast'] = paired_stats([pair(row, bases[case['level']][row['seed']]) for row in case['rows']])
        if any(not case['stop_preflight'] and case['fast']['drawdown']['delta'] > 0 for case in group):
            add_seeds(mode, range(3, 11))
        for case in group:
            reference = bases[case['level']]
            case['pairs'] = [pair(row, reference[row['seed']]) for row in case['rows']]
            if len(case['rows']) == 11:
                case['full'] = paired_stats(case['pairs'])
            if case['level'] == 'L2.8':
                case['pf1_pairs'] = [pair(row, pf1[row['seed']]) for row in case['rows']]
        checks[mode] = eligibility(group, bases)
        if all(checks[mode].values()):
            stats = cases[mode, 'L2.8']['full']
            winners.append((stats['drawdown']['delta'], stats['v4']['delta'], -MODES.index(mode), mode))
    cache.write_json(out/'pooled.json', dict(cases=list(cases.values()), bases=bases, pf1=pf1,
                                            base_monthly={k: monthly(tape) for k, tape in controls.items()},
                                            checks=checks, winner=max(winners)[-1] if winners else None,
                                            prereg_sha256=prereg, guards_denied=runner.guard.denied,
                                            seconds=perf_counter()-started))


def run_stress(out, stage):
    runner = fz2.cross_replay(out, stage) if stage.startswith('cross') else fz2.pooled_replay(out)
    verify_locks()
    mode = read_json(PS1/'run/pooled.json')['winner']
    if mode is None:
        raise ValueError('Stress requires a PS1 winner under the pooled criteria')
    recipes = {level: fz2.recipe_for(stage, name) for level, (_, name) in BASES.items()}
    signals = signals_for(runner, recipes)
    cases = []
    for level, base in recipes.items():
        reference, _ = runner.evaluate(base, level, 0)
        if stage != 'next-open':
            match_baseline(reference, fz2.archived_rows(stage, BASES[level][1], level, {})[0])
        own, _ = assess(runner, level, base, mode, 0, signals[level])
        matches = pair(own, reference)
        passed = all(matches[key]['candidate'] >= matches[key]['reference'] for key in ('v4', 'drawdown', 'compound'))
        cases.append(dict(level=level, own=own, base=reference, pair=matches, passed=passed))
    cache.write_json(out/'stress.json', dict(stage=stage, mode=mode, cases=cases, guards_denied=runner.guard.denied))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=('pooled', *STRESSES))
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    if args.stage == 'pooled':
        run_pooled(args.out.resolve())
    else:
        run_stress(args.out.resolve(), args.stage)


if __name__ == '__main__':
    main()
