"""Run the locked GT3 drawdown diagnosis and cooldown study."""

import argparse
from dataclasses import replace
from pathlib import Path
from time import perf_counter

from . import cache
from .cooldown import Cooldown
from .gt1 import BASES, archived, evaluate, match_baseline, pair, paired_stats, pooled_replay, sealed, weakened_segments
from .gt3_diagnose import branch_fraction, diagnose, segment_days
from .guard import JOBS, check_dates, read_json, sha256

GT3 = JOBS / 'gt3'


def verify_lock():
    expected, name = (GT3 / 'PREREG_CN.md.sha256').read_text().split()
    assert name == 'PREREG_CN.md' and sha256(GT3 / name) == expected


def run_diagnosis(out):
    started = perf_counter()
    runner = pooled_replay(out)
    results = {level: [] for level in BASES}
    bases = {level: sealed(*key) for level, key in BASES.items()}
    archive = {level: archived(*key, level) for level, key in BASES.items()}
    for seed in range(11):
        for level, base in bases.items():
            row, tape = evaluate(runner, base, level, seed)
            match_baseline(row, archive[level][seed])
            result = diagnose(row, tape, runner.panel, runner.context)
            results[level].append(dict(result, seed=seed))
            if seed == 0:
                cache.write_json(out / f'{level}-seed0.json', tape)
    fraction = branch_fraction(results['L2.8'])
    cache.write_json(out / 'diagnosis.json', dict(
        levels=results, repeated_stop_share=fraction, seed_zero_only=fraction < .10,
        guards_denied=runner.guard.denied, seconds=perf_counter()-started))
    print(f'L2.8 repeated-stop share={fraction:.4%}, seconds={perf_counter()-started:.2f}', flush=True)


def blocked_entries(tape, trace, day_index, spans):
    result = []
    for trade in tape['trades']:
        day, code = trade['entry'], trade['code']
        if code in trace[day]['active']:
            result.append(dict(day=day, code=code, inside=day_index[day] in spans.get(code, ()),
                               pnl=trade['pnl'], why=trade['why']))
    return result


def cooldown_probe(tape, spans):
    days = tape['curve']['days']
    day_index = {day: d for d, day in enumerate(days)}
    state = Cooldown()
    trace = {}
    for day, d in day_index.items():
        triggered = state.start(d, tape['trades'], day_index)
        trace[day] = dict(started=triggered, active=sorted(state.until))
    return dict(trace=trace, blocked=blocked_entries(tape, trace, day_index, spans),
                triggers=sum(len(item['started']) for item in trace.values()))


def run_evidence(out):
    runner = pooled_replay(out)
    source = GT3 / 'diagnosis'
    if not read_json(source / 'diagnosis.json')['seed_zero_only']:
        raise ValueError('Seed-zero evidence requires repeated stops below the pre-registered 10% line')
    level = 'L2.8'
    base_tape = read_json(source / f'{level}-seed0.json')
    start = runner.context['di'][base_tape['curve']['days'][0]]
    spans = {code: {d-start for d in sessions} for code, sessions in segment_days(runner.context).items()}
    tick = perf_counter()
    estimate = cooldown_probe(base_tape, spans)
    estimate['seconds'] = perf_counter()-tick
    estimate['inside'] = sum(fill['inside'] for fill in estimate['blocked'])
    cache.write_json(out / 'preflight.json', estimate)
    print(f'CD-2 preflight: triggers={estimate["triggers"]}, blocked={len(estimate["blocked"])}, '
          f'inside={estimate["inside"]}, seconds={estimate["seconds"]:.4f}', flush=True)

    source_key = BASES[level]
    original = archived(*source_key, level)[0]
    assert original['ledger_sha256'] == base_tape['sha256']
    base = sealed(*source_key)
    recipe = replace(base, name='CD-2', gate=replace(base.gate, cooldown=True))
    row, tape = evaluate(runner, recipe, level, 0)
    actual = cooldown_probe(tape, spans)
    assert not actual['blocked']
    for item in tape['gate']:
        trace = actual['trace'][item['day']]
        assert item['cooldown_started'] == trace['started'] and item['cooldown_active'] == trace['active']
    days = base_tape['curve']['days']
    directly_blocked = blocked_entries(base_tape, actual['trace'], {day: d for d, day in enumerate(days)}, spans)
    controls = {
        base.name: original,
        'PF1_C50': archived('highdim', 'PF1_C50', level)[0],
        'BR-c': next(r for case in read_json(JOBS / 'gt2' / 'pooled.json')['cases']
                     if case['level'] == level and case['mode'] == 'BR-c'
                     for r in case['rows'] if r['seed'] == 0),
    }
    for control in controls.values():
        check_dates(control['manifest']['period'])
    pairs = {name: pair(row, control) for name, control in controls.items()}
    weakened = weakened_segments(runner, set(runner.sessions), tape, base_tape)
    cache.write_json(out / 'evidence.json', dict(
        level=level, row=row, controls=controls, pairs=pairs,
        stats={name: paired_stats([metrics]) for name, metrics in pairs.items()},
        weakened=weakened, directly_blocked=directly_blocked,
        estimated_triggers=estimate['triggers'], actual_triggers=actual['triggers'],
        guard_denied=runner.guard.denied))
    cache.write_json(out / 'CD-2-seed0.json', tape)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=('diagnosis', 'evidence'))
    parser.add_argument('--out', type=Path, default=GT3)
    args = parser.parse_args()
    verify_lock()
    stage = run_diagnosis if args.stage == 'diagnosis' else run_evidence
    stage(args.out.resolve())


if __name__ == '__main__':
    main()
