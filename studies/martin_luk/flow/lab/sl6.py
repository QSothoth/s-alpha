"""Run the preregistered SL6 preference comparison inside the selection lab."""
import argparse
from dataclasses import asdict, replace
import os
from pathlib import Path
from statistics import fmean

import numpy as np

from studies.martin_luk.flow.rounds.PFH1.replay import timely, upstream

from . import cache, fz2, replay, sl5, sl6_fit, xsection
from .gt1 import pair, paired_stats
from .guard import JOBS, read_json, sha256

OUT = JOBS / 'sl6'
PREREG_SHA = '7bcb8a2f7a1b73fb5de3363e86943d445dee0bede7928ebc4a42926314ec336d'
CANDIDATES = {'U-q': fz2.MODEL, 'U-nb': fz2.MODEL, 'U-q-L1': 'Sa_C50'}
STAGES = fz2.STAGES
MAIN = STAGES[:3]
STRESS = STAGES[3:]


def locks():
    if sha256(OUT/'PREREG_CN.md') != PREREG_SHA or sha256(sl5.FZ3/'FREEZE.json') != sl5.FREEZE_SHA:
        raise ValueError('SL6 preregistration or FZ3 seal changed')
    freeze = read_json(sl5.FZ3/'FREEZE.json')
    replay.PROFILE = sl5.FZ3 / freeze['scoring_profile']['path']
    assert freeze['scoring_profile']['sha256'] == replay.PROFILE_SHA
    return freeze


def save(path, data):
    temporary = path.with_suffix('.tmp')
    cache.write_json(temporary, data)
    temporary.replace(path)


def fit(out, seal):
    guard, directory, panel, full, turnover, eligible = sl5.setup(out, seal)
    data = cache.context_data(directory, labels_only=True)
    path = out/'fits.json'
    records = read_json(path) if path.exists() else {}
    for fold in cache.FOLDS:
        for name in CANDIDATES:
            model = 'S-a' if name == 'U-q-L1' else fz2.FIT_MODEL
            asset = seal['model_assets'][f'{fold}/{model}']
            names = asset['fit']['columns']
            assert len(names) == (94 if name == 'U-q-L1' else 37)
            print(f'{fold}/{name} frozen columns {names}', flush=True)
            key = f'{fold}/{name}'
            if key in records and (name != 'U-nb' or records[key].get('bin_boundaries') == sl6_fit.BIN_BOUNDARIES):
                assert sha256(out/records[key]['file']) == records[key]['sha256']
                continue
            previous = records.get(key)
            record = sl6_fit.fit_model(out, full, data, panel, fold, model, name,
                                      None if name == 'U-q-L1' else eligible, asset)
            if previous is not None:
                print(f'{key} bin boundary correction changed grid: {record["sha256"] != previous["sha256"]}',
                      flush=True)
            records[key] = record
            save(path, records)
    save(out/'input-audit.json', dict(days=xsection.check_days(full, turnover, eligible),
                                     cache_sha256=full.manifest['sha256'], guard_denied=guard.denied))
    assert not guard.denied


def definitions(runner, seal, stage, fits, names):
    bases = list(dict.fromkeys(CANDIDATES[name] for name in names))
    if stage == 'pooled' and fz2.MODEL in bases:
        bases.append('PF1_C50')
    cases, records, expected = sl5.model_cases(runner, seal, stage, fits, (), bases)
    for name in names:
        base = cases[CANDIDATES[name]]
        record = fits[f'{base.fold}/{name}']
        if name == 'U-nb':
            assert record['bin_boundaries'] == sl6_fit.BIN_BOUNDARIES
        cases[name] = replace(base, name=name, model=name, columns=tuple(record['columns'][:-len(cache.STAGES)]),
                              interactions=record['interactions'], liquidity_square=record['liquidity_square'])
        records[name] = record
    return cases, records, expected


def precheck(runner, cases, records):
    context = runner.context
    fold = next(iter(cases.values())).fold
    year = replay.EVAL_YEAR.get(fold)
    legs = [g for g in context['snap']['legs'] if year is None or
            g['first_date'].startswith(year) and g['peak_date'] <= year+'-12-31']
    sessions = [d for d in runner.sessions if year is None or context['days'][d].startswith(year)]
    in_scope = set(sessions)
    result = {}
    for name, item in cases.items():
        grid = runner.scores(item)
        pending, _, _ = runner.book(item.universe)
        entry = upstream(grid, records[name]['cut'], sessions, legs, context, runner.panel, pending)
        for leg in legs:
            j = context['ci'][leg['code']]
            entry['cases'][leg['key']]['qualified'] = [
                context['days'][d] for d in timely(leg) if d in in_scope and np.isfinite(grid[d, j])]
        entry.update({k: sum(bool(g[k]) for g in entry['cases'].values())
                      for k in ('listed', 'pending', 'top4', 'touch4', 'qualified')})
        entry['blocked'] = [key for key, g in entry['cases'].items() if not g['qualified']]
        result[name] = entry
    if year is None:
        assert len(legs) == 28
    for name in cases.keys() & CANDIDATES.keys():
        result[name]['half_top4'] = 2*result[name]['top4'] >= result[CANDIDATES[name]]['top4']
    return result


def coverage(row):
    count = sum(y['segments'] for y in row['annual'].values())
    return sum(annual['segments'] * row['summary']['annual'][y]['parts']['coverage']
               for y, annual in row['annual'].items()) / count


def overlap(row):
    return sum(w['known_leg'] for w in row['taste']) / len(row['taste'])


def stage_run(runner, cases, expected, seeds):
    accounts = {name: {} for name in cases}
    names = [name for name in cases if name in CANDIDATES]
    paired = {name: {} for name in names}
    pf1 = {name: {} for name in names if CANDIDATES[name] == fz2.MODEL and 'PF1_C50' in cases}
    for seed in seeds:
        for name, item in cases.items():
            base = CANDIDATES.get(name, name)
            row = sl5.inspect_account(runner, item, sl5.LEVEL[base], seed, expected.get(name))
            row['coverage_score'] = coverage(row)
            accounts[name][seed] = row
            if name in paired:
                paired[name][seed] = pair(row, accounts[base][seed])
            if name in pf1:
                pf1[name][seed] = pair(row, accounts['PF1_C50'][seed])
    return dict(accounts=accounts, paired=paired, paired_pf1=pf1, specs={k: asdict(v) for k, v in cases.items()},
                guard_denied=runner.guard.denied)


def decision(name, stages, preflight):
    pairs = {stage: paired_stats(list(data['paired'][name].values())) for stage, data in stages.items()}
    forward, reverse = (pairs[s] for s in MAIN[1:])
    books = stages['pooled']['accounts']
    candidate, base = books[name], books[CANDIDATES[name]]
    assert candidate.keys() == base.keys()
    cover = fmean(candidate[s]['coverage_score'] - base[s]['coverage_score'] for s in candidate)
    winners = fmean(overlap(candidate[s]) - overlap(base[s]) for s in candidate)
    checks = dict(
        eligibility=all(not preflight[s][name]['blocked'] for s in MAIN),
        half_top4=all(preflight[s][name]['half_top4'] for s in MAIN),
        pooled=pairs['pooled']['v4']['delta'] >= -1.,
        cross_both=all(r['v4']['delta'] >= 0. and r['compound']['delta'] >= 0. for r in (forward, reverse)),
        cross_advantage=any(r['v4']['delta'] >= 1. and r['compound']['delta'] >= .10 for r in (forward, reverse)),
        coverage=cover >= 3. or winners >= .10,
        aud7=pairs['aud7']['v4']['delta'] >= -1.,
        next_open=pairs['next-open']['v4']['delta'] >= -1.)
    return dict(passed=all(checks.values()), checks=checks, stats=pairs, coverage_delta=cover, overlap_delta=winners)


def run(out, seal, track):
    names = list(CANDIDATES)
    evidence = out/'preflight.json'
    guard, _, _, _, _, _ = sl5.setup(out, seal)
    if track == 'full':
        fast = read_json(out/'fast-decision.json')
        names = [name for name in names if fast[name]['passed']]
        if not names:
            save(out/'full-decision.json', {})
            print('No candidate reached the preregistered expansion gates', flush=True)
            return
        preflight = read_json(evidence)
    runner = replay.Replay(out, guard)
    fits = read_json(out/'fits.json')
    if track == 'fast':
        preflight = {'trader_features': sl5.trader_features(runner)}
    stages = {}
    for stage in STAGES:
        if stage in STRESS and track == 'full':
            stages[stage] = read_json(out/f'fast-{stage}.json')
            continue
        cases, records, expected = definitions(runner, seal, stage, fits, names)
        if track == 'fast' and stage in MAIN:
            preflight[stage] = precheck(runner, cases, records)
            save(evidence, preflight)
        seeds = (0,) if stage in STRESS else range(3) if track == 'fast' else range(3, 11)
        data = stage_run(runner, cases, expected, seeds)
        if track == 'full':
            early = read_json(out/f'fast-{stage}.json')
            for field in ('accounts', 'paired', 'paired_pf1'):
                for name, rows in data[field].items():
                    data[field][name] = {**early[field][name], **rows}
        save(out/f'{track}-{stage}.json', data)
        stages[stage] = data
    decisions = {name: decision(name, stages, preflight) for name in names}
    save(out/f'{track}-decision.json', decisions)
    print({name: d['checks'] for name, d in decisions.items()}, flush=True)
    assert not guard.denied


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('fit', 'fast', 'full', 'verify-parity', 'test'))
    parser.add_argument('--out', type=Path, default=OUT)
    parser.add_argument('--tier', choices=('full',))
    args = parser.parse_args()
    if os.environ.get('RFLOW_SELECTION_ONLY') != '1' or not os.environ.get('RFLOW_LAB_OPEN_LOG'):
        raise RuntimeError('SL6 requires selection-only mode and open auditing')
    if args.command == 'test' and args.tier is None:
        parser.error('test requires --tier full')
    seal = locks()
    out = args.out.resolve()
    if args.command == 'fit':
        fit(out, seal)
    elif args.command == 'verify-parity':
        from .report import finalize_parity
        from .verify_parity import run_parity

        result = finalize_parity(out, run_parity(out))
        return int(result['matched'] != result['expected'] or result['frozen_files_verified'] != 350)
    elif args.command == 'test':
        from . import test_runner

        sl6_fit.check_shapes()
        test_runner.LAB = Path(__file__).with_name('sl5_site')
        return test_runner.test(out, args.tier)
    else:
        run(out, seal, args.command)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
