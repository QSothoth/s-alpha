"""Run the locked GT2 breadth experiment on the selection snapshot."""
import argparse
from dataclasses import replace
from itertools import groupby
from pathlib import Path
from time import perf_counter

from . import cache
from .breadth_gate import MODES
from .fit import fit_candidates
from .gt1 import (BASES, GT1, SEAL, STRESSES, archived, evaluate, match_baseline, pair, paired_stats,
                  passes_fast, passes_full, pooled_replay, sealed, segment_signals, weakened_segments,
                  with_feedback)
from .guard import JOBS, read_json, sha256
from .replay import Replay, mask_for
from .spec import Experiment

GT2 = JOBS / 'gt2'
CONTROL = 'FB-DD'


def verify_locks():
    for manifest, base in (('PREREG_CN.md.sha256', GT2), ('SEALED_SPECS.sha256', SEAL)):
        for line in (GT2 / manifest).read_text().splitlines():
            expected, path = line.split()
            if sha256(base / path) != expected:
                raise ValueError(f'Changed GT2 input: {path}')


def candidate(base, mode):
    if mode in (CONTROL, 'BR-c'):
        base = with_feedback(base, CONTROL)
    return replace(base, name=mode, gate=replace(base.gate, breadth_mode=mode if mode in MODES else None))


def intervals(days, selected):
    blocks = []
    for on, group in groupby(days, key=selected.__contains__):
        if on:
            block = list(group)
            blocks.append((block[0], block[-1], len(block)))
    return blocks


def preflight(runner, bases, out):
    counts, retreat = runner.breadth_lists()
    dates = runner.context['days']
    runner.seed, runner.mask = 0, mask_for(runner.panel['close'].shape, 0)
    daily = [
        dict(day=dates[d], leaders=int(counts[d, 0]), laggards=int(counts[d, 1]),
             eligible=int(counts[d, 2]), retreat=bool(retreat[d]), next_open_reduced=bool(retreat[d-1]),
             index_below=sum(int(flags[d-1]) for flags in runner.below.values()))
        for d in runner.sessions
    ]
    cache.write_json(out / 'breadth.json', daily)
    periods = {}
    for mode in ('BR-a', 'BR-b'):
        reduced = {d for d, day in zip(runner.sessions, daily, strict=True) if day['next_open_reduced']
                   and (mode == 'BR-a' or day['index_below'] == 0)}
        spans = intervals(runner.sessions, reduced)
        periods[mode] = reduced, [(dates[first], dates[last], n) for first, last, n in spans]
    result = {}
    for level, recipe in bases.items():
        for mode in MODES:
            reduced, spans = periods['BR-a' if mode == 'BR-c' else mode]
            info = dict(segment_signals(runner, recipe, reduced), days=len(reduced), intervals=spans)
            print(f'Preflight signal {level} {mode}: retreat={len(reduced)}, '
                  f'first-half signal days={len(info["signal_days"])}, segments={len(info["touched"])}, '
                  f'intervals={spans}', flush=True)
            result[level, mode] = reduced, info
    return result


def run_pooled(out):
    started = perf_counter()
    runner = pooled_replay(out)
    bases = {level: sealed(*key) for level, key in BASES.items()}
    checks = preflight(runner, bases, out)
    signal_seconds = perf_counter() - started
    archive = {level: archived(*key, level) for level, key in BASES.items()}
    gt1_controls = {(case['level'], row['seed']): row
                    for case in read_json(GT1 / 'pooled.json')['cases'] if case['mode'] == CONTROL
                    for row in case['rows']}
    cases = {(level, mode): dict(level=level, mode=mode, rows=[], pairs=[], advance=False,
                                stop_preflight=False, stress=False)
             for level in bases for mode in (*MODES, CONTROL)}
    base_rows = {level: dict(rows) for level, rows in archive.items()}

    for seed in range(11):
        for level, recipe in bases.items():
            group = [case for (lev, _), case in cases.items() if lev == level
                     and (seed == 0 or seed < 3 and not case['stop_preflight'] or case['advance'])]
            if not group:
                continue
            baseline, base_tape = evaluate(runner, recipe, level, seed)
            match_baseline(baseline, archive[level][seed])
            base_rows[level][seed] = baseline
            control_tape = None
            for case in sorted(group, key=lambda c: c['mode'] != CONTROL):
                mode = case['mode']
                row, tape = evaluate(runner, candidate(recipe, mode), level, seed)
                case['rows'].append(row)
                case['pairs'].append(pair(row, baseline))
                if mode == CONTROL:
                    control_tape = tape
                    previous = gt1_controls.get((level, seed))
                    if previous is not None:
                        match_baseline(row, previous)
                    continue
                if seed == 0:
                    reduced, signals = checks[level, mode]
                    active = {runner.context['di'][item['day']] for item in tape['gate'] if item['breadth_active']}
                    assert active == reduced
                    weak = weakened_segments(runner, reduced, tape, base_tape)
                    case['preflight'] = dict(signals, weakened=weak)
                    if mode == 'BR-c':
                        case['preflight']['weakened_vs_feedback'] = weakened_segments(
                            runner, reduced, tape, control_tape)
                    case['stop_preflight'] = len(weak) > 5 or len(reduced) * 2 > len(runner.sessions)
                    print(f'Preflight exact {level} {mode}: weakened={len(weak)}, '
                          f'stop={case["stop_preflight"]}, elapsed={perf_counter()-started:.2f}s', flush=True)
        if seed == 0:
            cache.write_json(out / 'preflight.json', dict(signal_seconds=signal_seconds,
                exact_seconds=perf_counter()-started, cases=[
                    {k: c[k] for k in ('level', 'mode', 'preflight', 'stop_preflight')}
                    for c in cases.values() if c['mode'] != CONTROL]))
        if seed == 2:
            for case in cases.values():
                case['fast'] = paired_stats(case['pairs'])
                case['advance'] = (case['mode'] != CONTROL and not case['stop_preflight']
                                   and passes_fast(case['fast']))
                print(f'Fast {case["level"]} {case["mode"]}: {case["fast"]}, '
                      f'advance={case["advance"]}', flush=True)

    for case in cases.values():
        if case['advance']:
            level = case['level']
            case['full'] = paired_stats(case['pairs'])
            case['stress'] = passes_full(level, case['full'], case['rows'], list(base_rows[level].values()))
        if case['mode'] == 'BR-c':
            control = cases[case['level'], CONTROL]['rows']
            case['feedback_pairs'] = [pair(row, base) for row, base in zip(case['rows'][:len(control)], control)]
    cache.write_json(out / 'pooled.json', dict(cases=list(cases.values()), guard_denied=runner.guard.denied,
                                             bases={level: list(rows.values()) for level, rows in base_rows.items()}))


def run_stress(out, source):
    survivors = [case for case in read_json(GT2 / 'pooled.json')['cases'] if case['stress']]
    if not survivors:
        return
    levels = tuple(dict.fromkeys(case['level'] for case in survivors))
    suffix = '_AUD7' if source == 'aud7' else ''
    bases = {level: sealed(source, BASES[level][1] + suffix) for level in levels}
    if source == 'aud7':
        runner = pooled_replay(out)
    else:
        experiment = Experiment(source, tuple(bases.values()), levels, (0,), (0,), None)
        guard = fit_candidates(out, experiment)
        if (out / 'fits.json').is_file():
            expected = read_json(SEAL / source / 'fits.json')
            for key, fit in read_json(out / 'fits.json').items():
                if expected[key]['sha256'] != fit['sha256']:
                    raise ValueError(f'Cross-year grid differs from the sealed fit: {key}')
        runner = Replay(out, guard)
    result = []
    for level, base in bases.items():
        original, _ = evaluate(runner, base, level, 0)
        match_baseline(original, archived(source, base.name, level)[0])
        for case in survivors:
            if case['level'] != level:
                continue
            row, _ = evaluate(runner, candidate(base, case['mode']), level, 0)
            paired = pair(row, original)
            stats = paired_stats([paired])
            compound = stats['compound']
            passed = (stats['drawdown']['delta'] >= 0 and stats['v4']['delta'] >= -1
                      and compound['delta'] >= -.15 * abs(compound['reference']))
            result.append(dict(level=level, mode=case['mode'], passed=passed, base=original,
                               row=row, pair=paired, stats=stats))
    cache.write_json(out / 'stress.json', dict(cases=result, guard_denied=runner.guard.denied))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=('pooled', *STRESSES))
    parser.add_argument('--out', type=Path, default=GT2)
    args = parser.parse_args()
    verify_locks()
    if args.stage == 'pooled':
        run_pooled(args.out.resolve())
    else:
        run_stress(args.out.resolve(), args.stage)


if __name__ == '__main__':
    main()
