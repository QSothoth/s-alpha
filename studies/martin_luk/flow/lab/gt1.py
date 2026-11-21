"""Run the pre-registered GT1 selection-period tracks."""
import argparse
from collections import Counter
from dataclasses import replace
from itertools import groupby
from pathlib import Path
import shutil
from statistics import fmean, stdev

from . import cache
from .feedback_gate import MODES
from .fit import fit_candidates
from .guard import JOBS, L1, L2, install_guard, preflight_check, read_json, sha256
from .replay import INDEX_FILES, Replay, pairing
from .spec import Experiment, load_spec

GT1 = JOBS / 'gt1'
SEAL = JOBS / 'ft-campaign/seal-v2'
BASES = {'L2.8': ('lowdim', 'McInt65_Cuw50'), 'L1': ('highdim', 'Sa_C50')}
STRESSES = ('cross-forward', 'cross-reverse-warm', 'aud7')
METRICS = ('v4', 'drawdown', 'compound')


def verify_locks():
    for manifest, base in (('PREREG_CN.md.sha256', GT1), ('SEALED_SPECS.sha256', SEAL)):
        for line in (GT1 / manifest).read_text().splitlines():
            expected, path = line.split()
            if sha256(base / path) != expected:
                raise ValueError(f'Changed pre-registered input: {path}')


def sealed(source, name):
    return next(c for c in load_spec(SEAL / source / 'spec.json').candidates if c.name == name)


def with_feedback(base, mode):
    return replace(base, name=mode, gate=replace(base.gate, feedback_mode=mode))


def archived(source, name, level):
    rows = read_json(SEAL / source / 'experiment.json')['accounts']
    return {r['seed']: r for r in rows if r['name'] == name and r['leverage'] == level}


def match_baseline(row, expected):
    for key in ('ledger_sha256', 'mask_sha256', 'summary'):
        if row[key] != expected[key]:
            raise ValueError(f'SEAL-V2 baseline differs: {row["name"]} {row["leverage"]} {row["seed"]} {key}')


def pooled_replay(out):
    preflight_check(out, (out,))
    directory, _ = cache.selection_inputs()
    source = SEAL / 'lowdim'
    guard = install_guard(directory, (out,), (L1, L2, cache.HARNESS, source), INDEX_FILES.values())
    key = 'pooled/M-c-int-65m'
    fit = read_json(source / 'fits.json')[key]
    grid = out / fit['file']
    if not grid.is_file():
        with (source / grid.name).open('rb') as original, grid.with_suffix('.tmp').open('wb') as copy:
            shutil.copyfileobj(original, copy)
        grid.with_suffix('.tmp').replace(grid)
    if sha256(grid) != fit['sha256']:
        raise ValueError('Pooled grid differs from the SEAL-V2 fit')
    cache.write_json(out / 'fits.json', {key: fit})
    return Replay(out, guard)


def feedback_stats(tape):
    trace = tape['gate']
    intervals = []
    for tier, group in groupby(trace, lambda item: item.get('feedback_tier', 0)):
        days = [item['day'] for item in group]
        if tier:
            intervals.append((days[0], days[-1], tier, len(days)))
    counts = Counter(item.get('feedback_tier', 0) for item in trace)
    return dict(tiers=[counts[tier] for tier in range(3)], reduced=counts[1]+counts[2],
                recoveries=sum(item.get('feedback_recovered', False) for item in trace),
                gross_days=sum(item['max_gross'] < item.get('index_gross', item['max_gross'])
                               for item in trace), intervals=intervals)


def segment_signals(runner, recipe, reduced):
    pending, _, ep = runner.book(recipe.universe)
    context = runner.context
    dates, ci = context['days'], context['ci']
    signal_days, touched = set(), []
    legs = context['snap']['legs']
    assert len(legs) == 28
    for leg in legs:
        code, key = leg['code'], leg['key']
        j = ci[code]
        half = reduced.intersection(range(leg['first'], (leg['first']+leg['peak'])//2 + 1))
        signals = [d for d in half if j in pending.get(d, {})
                   and (runner.mask is None or not runner.mask[d, j])
                   and recipe.queue.orders(d, runner.panel, runner.features, pending, ep, None, {}, None,
                                           runner.mask, {j: float('inf')})]
        if signals:
            touched.append(key)
            signal_days.update(dates[d] for d in signals)
    return dict(signal_days=sorted(signal_days), touched=touched)


def weakened_segments(runner, reduced, tape, baseline):
    dates = runner.context['days']
    base, own = ({(e['day'], e['code']): e['weight'] for e in book['entries']} for book in (baseline, tape))
    weakened = []
    for leg in runner.context['snap']['legs']:
        half = reduced.intersection(range(leg['first'], (leg['first']+leg['peak'])//2 + 1))
        entries = [(dates[d], leg['code']) for d in half if (dates[d], leg['code']) in base]
        if any(own.get(entry, 0.) < base[entry] - 1e-10 for entry in entries):
            weakened.append(leg['key'])
    return weakened


def segment_impact(runner, recipe, tape, baseline):
    reduced = {runner.context['di'][t['day']] for t in tape['gate'] if t['feedback_tier']}
    return dict(segment_signals(runner, recipe, reduced),
                weakened=weakened_segments(runner, reduced, tape, baseline))


def evaluate(runner, recipe, level, seed):
    row, tape = runner.evaluate(recipe, level, seed)
    curve = tape['curve']
    ends = {day[:7]: equity for day, equity in zip(curve['days'], curve['equity'], strict=True)}
    active = [e['weight'] for e in tape['entries']]
    active.extend(e['weight_after'] for trade in tape['trades'] for e in trade['executions'] if e['action'] == 'add')
    row['gt1'] = dict(feedback=feedback_stats(tape), month_ends=ends, max_active=max(active, default=0.),
                      top_three=sum(w['pnl'] for w in row['taste']),
                      top_three_share=sum(w['pnl'] for w in row['taste']) /
                      sum((t['pnl'] for t in tape['trades'] if t['pnl'] > 0 and t['why'] != 'end'), start=1e-30))
    print(f'{recipe.name} {level} seed {seed} v4={row["summary"]["v4"]:.4f}', flush=True)
    return row, tape


def pair(row, base):
    assert row['mask_sha256'] == base['mask_sha256'] and row['leverage'] == base['leverage']
    return pairing(row, base)


def paired_stats(pairs):
    stats = {}
    for metric in METRICS:
        matched = [p[metric] for p in pairs]
        delta = [p['delta'] if p['delta'] is not None else p['candidate'] - p['reference'] for p in matched]
        stats[metric] = dict(delta=fmean(delta), se=stdev(delta)/len(delta)**.5 if len(delta) > 1 else None,
                             positive=sum(d > 0 for d in delta), candidate=fmean(p['candidate'] for p in matched),
                             reference=fmean(p['reference'] for p in matched))
    return stats


def hard_lines(row):
    return (row['max_holdings'] <= 15 and row['max_daily'] <= 5 and row['gt1']['max_active'] <= .30 + 1e-10
            and row['summary']['compound'] >= 0
            and all(year['entries'] >= 52 and year['win'] <= .35 for year in row['summary']['annual'].values()))


def passes_fast(stats):
    return (stats['drawdown']['delta'] > 0 and stats['v4']['delta'] >= -1.
            and stats['compound']['candidate'] >= .85 * stats['compound']['reference'])


def passes_full(level, stats, rows, bases):
    return (passes_fast(stats) and (level == 'L1' or stats['drawdown']['delta'] >= .03)
            and fmean(r['gt1']['top_three'] for r in rows) >= .85 * fmean(r['gt1']['top_three'] for r in bases)
            and fmean(r['trade_stats']['mean_win'] for r in rows) >= .90 * fmean(r['trade_stats']['mean_win'] for r in bases)
            and all(map(hard_lines, rows)))


def run_pooled(out):
    runner = pooled_replay(out)
    archive = {k: archived(*base, k) for k, base in BASES.items()}
    pf1 = sealed('highdim', 'PF1_C50')
    control_archive = archived('highdim', 'PF1_C50', 'L2.8')
    bases = {k: sealed(*base) for k, base in BASES.items()}
    base_rows, control, results = {}, {}, {}

    def run_base(level, seed):
        if (level, seed) not in base_rows:
            row, tape = evaluate(runner, bases[level], level, seed)
            match_baseline(row, archive[level][seed])
            base_rows[level, seed] = row
            if level == 'L2.8':
                control[seed], _ = evaluate(runner, pf1, level, seed)
                match_baseline(control[seed], control_archive[seed])
            return row, tape
        return base_rows[level, seed], None

    def run_arm(level, mode, seed):
        recipe = with_feedback(bases[level], mode)
        base, _ = run_base(level, seed)
        row, tape = evaluate(runner, recipe, level, seed)
        case = results[level, mode]
        case['rows'].append(row)
        case['pairs'].append(pair(row, base))
        if level == 'L2.8':
            case['pf1_pairs'].append(pair(row, control[seed]))
        return row, tape

    for level in bases:
        _, baseline = run_base(level, 0)
        for mode in MODES:
            case = results[level, mode] = dict(level=level, mode=mode, rows=[], pairs=[], pf1_pairs=[])
            row, tape = run_arm(level, mode, 0)
            impact = segment_impact(runner, bases[level], tape, baseline)
            feedback = row['gt1']['feedback']
            assert feedback['reduced'] > 0, (level, mode)
            stop = len(impact['weakened']) > 5 or feedback['reduced'] * 2 > sum(feedback['tiers'])
            case.update(preflight=dict(impact, **feedback), stop_preflight=stop, advance=False, stress=False)
            print(f'Preflight {level} {mode}: tiers={feedback["tiers"]}, recoveries={feedback["recoveries"]}, '
                  f'signal_days={len(impact["signal_days"])}, touched={len(impact["touched"])}, '
                  f'weakened={len(impact["weakened"])}, stop={stop}', flush=True)
    cache.write_json(out / 'preflight.json', [{k: case[k] for k in ('level', 'mode', 'preflight', 'stop_preflight')}
                                             for case in results.values()])
    for seed in (1, 2):
        for (level, mode), case in results.items():
            if not case['stop_preflight']:
                run_arm(level, mode, seed)
    for case in results.values():
        case['fast'] = paired_stats(case['pairs'])
        case['advance'] = not case['stop_preflight'] and passes_fast(case['fast'])
        print(f'Fast {case["level"]} {case["mode"]}: {case["fast"]}, advance={case["advance"]}', flush=True)
    for seed in range(3, 11):
        for (level, mode), case in results.items():
            if case['advance']:
                run_arm(level, mode, seed)
    for seed in range(11):
        for level in bases:
            if (level, seed) not in base_rows:
                row = archive[level][seed]
                base_rows[level, seed] = row
                if level == 'L2.8':
                    control[seed] = control_archive[seed]
    for (level, mode), case in results.items():
        if case['advance']:
            case['full'] = paired_stats(case['pairs'])
            case['stress'] = passes_full(level, case['full'], case['rows'], [base_rows[level, s] for s in range(11)])
    cache.write_json(out / 'pooled.json', dict(cases=list(results.values()), guard_denied=runner.guard.denied,
                                             bases={l: [base_rows[l, s] for s in range(11)] for l in bases},
                                             control=[control[s] for s in range(11)]))


def run_stress(out, source):
    survivors = [c for c in read_json(GT1 / 'pooled.json')['cases'] if c['stress']]
    if not survivors:
        return
    levels = sorted({c['level'] for c in survivors})
    suffix = '_AUD7' if source == 'aud7' else ''
    bases = {level: sealed(source, BASES[level][1] + suffix) for level in levels}
    if source == 'aud7':
        runner = pooled_replay(out)
        if 'L2.8' in levels:
            assert read_json(out / 'fits.json') == {
                k: v for k, v in read_json(SEAL / source / 'fits.json').items() if k == 'pooled/M-c-int-65m'}
    else:
        experiment = Experiment(source, tuple(bases.values()), tuple(levels), (0,), (0,), None)
        guard = fit_candidates(out, experiment)
        local = out / 'fits.json'
        if local.is_file():
            expected = read_json(SEAL / source / 'fits.json')
            for key, fit in read_json(local).items():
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
            row, _ = evaluate(runner, with_feedback(base, case['mode']), level, 0)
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
    parser.add_argument('--out', type=Path, default=GT1)
    args = parser.parse_args()
    verify_locks()
    if args.stage == 'pooled':
        run_pooled(args.out.resolve())
    else:
        run_stress(args.out.resolve(), args.stage)


if __name__ == '__main__':
    main()
