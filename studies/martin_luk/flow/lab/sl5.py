"""Run the locked SL5 normalization comparison on the selection snapshot."""
import argparse
from dataclasses import asdict, replace
from math import isfinite
import os
from pathlib import Path
from time import perf_counter

import numpy as np

from studies.martin_luk.flow.rounds.PFH1.replay import timely, upstream

from . import cache, fz2, replay, xsection
from .gt1 import evaluate, hard_lines, pair, paired_stats
from .guard import JOBS, L1, L2, check_dates, install_guard, preflight_check, read_json, sha256

OUT = JOBS / 'sl5'
FZ3 = JOBS / 'fz3'
PREREG_SHA = '7cc80883c05922acf92285cd91c864fb0cb043d42e8ddb85b74b04709280dc41'
FREEZE_SHA = 'ebf8e7ec4cbda83b24862e939517e8737b9a63a672f5ad8bb8d121c79d65f8fc'
CANDIDATES = {'X-a': fz2.MODEL, 'X-b': fz2.MODEL, 'X-c': 'Sa_C50'}
LEVEL = {fz2.MODEL: 'L2.8', 'Sa_C50': 'L1', 'PF1_C50': 'L2.8'}
COHORTS = ('2024', '2025')
FAST = range(3)
STAGES = fz2.STAGES


def locks():
    if sha256(OUT / 'PREREG_CN.md') != PREREG_SHA or sha256(FZ3 / 'FREEZE.json') != FREEZE_SHA:
        raise ValueError('SL5 preregistration or FZ3 seal changed')
    freeze = read_json(FZ3 / 'FREEZE.json')
    # The active worktree profile has local edits. Replay only checks the frozen profile hash.
    replay.PROFILE = FZ3 / freeze['scoring_profile']['path']
    assert freeze['scoring_profile']['sha256'] == replay.PROFILE_SHA
    return freeze


def setup(out, seal):
    preflight_check(out, (out,))
    directory = Path(seal['selection_inputs']['snapshot'])
    assets = {Path(v['score_grid']) for v in seal['model_assets'].values()}
    guard = install_guard(directory, (out,), (L1, L2, cache.HARNESS), (*assets, *replay.INDEX_FILES.values()))
    actual, snap = cache.selection_inputs()
    assert actual.resolve() == directory.resolve()
    for path, expected in seal['cache_manifests'].items():
        assert sha256(path) == expected
    full = cache.open_l1_cache()
    assert full.meta['pins'] == seal['selection_inputs']['selection']
    assert full.dates == snap['calendar']
    panel = Path(snap['panel'])
    path = panel/'turnover.npy'
    assert sha256(path) == full.meta['pins'][str(path.relative_to(directory))]
    turnover = np.load(path, mmap_mode='r', allow_pickle=False)
    eligible = cache.turnover_rows(full, turnover, xsection.FLOOR)
    return guard, directory, panel, full, turnover, eligible


def recipe(stage, base, seal):
    frozen = next(a for a in seal['candidates'] if a['name'] == base and a['leverage'] == LEVEL[base])
    result = fz2.recipe_for(stage, base)
    assert replay.digest(asdict(result)) == replay.digest(frozen['cases'][stage]['spec'])
    return result, frozen['cases'][stage]['seed_zero']


def fit(out, seal):
    started = perf_counter()
    guard, directory, panel, full, turnover, eligible = setup(out, seal)
    plan = {}
    for fold in cache.FOLDS:
        for name, base in CANDIDATES.items():
            model = 'S-a' if base == 'Sa_C50' else fz2.FIT_MODEL
            asset = seal['model_assets'][f'{fold}/{model}']
            names = asset['fit']['columns']
            modes = xsection.normalization(name, names)
            assert len(names) == (94 if name == 'X-c' else 37)
            assert asset['training_years'] == list(cache.FOLDS[fold])
            plan[f'{fold}/{name}'] = dict(zip(names, modes, strict=True))
            nonzero = [(i, value) for i, value in enumerate(asset['fit']['params']) if abs(value) > 1e-8]
            print(f'{fold}/{name} columns and transforms {plan[f"{fold}/{name}"]}; '
                  f'archived nonzero {nonzero}', flush=True)
    dates = xsection.check_days(full, turnover, eligible)
    evidence = dict(days=dates, seconds=perf_counter()-started, columns=plan, cache_sha256=full.manifest['sha256'],
                    cache_prefixes=full.meta['prefixes'], guard_denied=guard.denied)
    cache.write_json(out/'rank-audit.json', evidence)
    print(f'Rank and t-1 preflight in {evidence["seconds"]:.3f}s {dates}', flush=True)
    context = cache.context_data(directory, labels_only=True)
    path = out/'fits.json'
    fits = read_json(path) if path.exists() else {}
    for fold in cache.FOLDS:
        for name, base in CANDIDATES.items():
            key = f'{fold}/{name}'
            if key in fits:
                assert fits[key]['normalization'] == plan[key]
                assert sha256(out/fits[key]['file']) == fits[key]['sha256']
                continue
            model = 'S-a' if base == 'Sa_C50' else fz2.FIT_MODEL
            asset = seal['model_assets'][f'{fold}/{model}']
            fits[key] = xsection.fit_grid(out, full, context, panel, eligible, name, fold, asset)
            temp = path.with_suffix('.tmp')
            cache.write_json(temp, fits)
            temp.replace(path)
    assert not guard.denied


def feature_distribution(runner, observations):
    groups = {y: [] for y in (*COHORTS, 'pooled')}
    for day, code in observations:
        d, j = runner.context['di'][day]-1, runner.context['ci'].get(code)
        if j is None:
            metrics = (np.nan, np.nan, np.nan)
        else:
            adr = float(runner.features.adr[d, j])
            turnover = float(runner.features.tv20[d, j])
            close, ema = (float(runner.panel[n][d, j]) for n in ('close', 'e21'))
            ext = (close/ema-1)/adr if adr > 0 and ema > 0 else np.nan
            metrics = adr, turnover, ext
        groups[day[:4]].append(metrics)
        groups['pooled'].append(metrics)
    summary = {}
    for year, rows in groups.items():
        summary[year] = {}
        for i, name in enumerate(('adr', 'turnover', 'stock_ema21_adr')):
            values = [r[i] for r in rows if isfinite(r[i])]
            summary[year][name] = dict(total=len(rows), n=len(values), q=(
                np.quantile(values, [.25, .5, .75]).tolist() if values else None))
    return summary


def precheck(runner, full, eligible, cases, records):
    legs = runner.context['snap']['legs']
    assert len(legs) == 28
    days, ci = runner.context['days'], runner.context['ci']
    blocked = {}
    for leg in legs:
        j = ci[leg['code']]
        allowed = []
        for d in timely(leg):
            if d in full.sessions:
                i = full.lookup(d)[j]
                if i >= 0 and eligible[i]:
                    allowed.append(days[d])
        blocked[leg['key']] = allowed
    left_out = [key for key, dates in blocked.items() if not dates]
    results = {}
    for key, item in cases.items():
        grid = runner.scores(item)
        pending, _, _ = runner.book(item.universe)
        result = upstream(grid, records[key]['cut'], runner.sessions, legs, runner.context, runner.panel, pending)
        result.update({n: sum(bool(c[n]) for c in result['cases'].values())
                       for n in ('listed', 'pending', 'top4', 'touch4')})
        result['blocked_65m'] = len(left_out)
        results[key] = result
    for name, base in CANDIDATES.items():
        result = results[name]
        result['pass'] = not left_out and 2*result['top4'] >= results[base]['top4']
    return dict(results=results, eligibility=blocked, blocked=left_out)


def model_cases(runner, seal, stage, fits, names, bases):
    cases, records, expected = {}, {}, {}
    for base in bases:
        item, expected[base] = recipe(stage, base, seal)
        asset = seal['model_assets'][f'{item.fold}/{item.model}']
        path = Path(asset['score_grid'])
        assert sha256(path) == asset['score_grid_sha256']
        runner.grids[item.fold, item.model] = np.load(path, mmap_mode='r', allow_pickle=False)
        cases[base], records[base] = item, asset['fit']
    for name in names:
        base = cases[CANDIDATES[name]]
        key = f'{base.fold}/{name}'
        record = fits[key]
        cases[name] = replace(base, name=name, model=name, columns=tuple(record['columns'][:-len(cache.STAGES)]),
                              interactions=record['interactions'], liquidity_square=record['liquidity_square'])
        records[name] = record
    return cases, records, expected


def inspect_account(runner, item, level, seed, expected):
    row, tape = evaluate(runner, item, level, seed)
    if seed == 0 and expected:
        fz2.seed_zero(row, expected)
    row['sl5_buy_features'] = feature_distribution(runner, ((t['entry'], t['code']) for t in tape['trades']))
    row['sl5_hard_lines'] = hard_lines(row)
    if item.fold == 'forward':
        days, equity = (tape['curve'][k] for k in ('days', 'equity'))
        padded = dict(tape, curve=dict(days=['2024-12-31', *days], equity=[1., *equity]),
                      gate=[dict(gross_close=0.), *tape['gate']])
        row['attribution'] = replay.attribution(padded, row, runner.panel, runner.context, runner.spans)
    return row


def trader_features(runner):
    observations = []
    for trade in runner.context['rows']:
        day = trade['entry_date']
        if trade['side'] == 'long' and day and day[:4] in COHORTS:
            check_dates((day,))
            code = cache.pf0.match(trade['ticker'], runner.context['ci'])
            observations.append((day, code))
    return feature_distribution(runner, observations)


def stage_run(runner, seal, stage, fits, names, seeds):
    bases = list(dict.fromkeys(CANDIDATES[name] for name in names))
    if stage == 'pooled' and fz2.MODEL in bases:
        bases.append('PF1_C50')
    cases, _, expected = model_cases(runner, seal, stage, fits, names, bases)
    accounts = {name: {} for name in cases}
    paired = {name: {} for name in names}
    paired_pf1 = {name: {} for name in names if CANDIDATES[name] == fz2.MODEL and 'PF1_C50' in bases}
    for seed in seeds:
        for name, item in cases.items():
            base = CANDIDATES.get(name, name)
            accounts[name][seed] = inspect_account(runner, item, LEVEL[base], seed, expected.get(name))
            if name != base:
                paired[name][seed] = pair(accounts[name][seed], accounts[base][seed])
                if name in paired_pf1:
                    paired_pf1[name][seed] = pair(accounts[name][seed], accounts['PF1_C50'][seed])
    return dict(stage=stage, accounts=accounts, specs={k: asdict(v) for k, v in cases.items()},
                paired=paired, paired_pf1=paired_pf1, guard_denied=runner.guard.denied)


def gates(name, stages, preflight):
    stats = {stage: paired_stats(list(result['paired'][name].values())) for stage, result in stages.items()}
    forward, reverse = (stats[s] for s in STAGES[1:3])
    checks = dict(eligibility=preflight['results'][name]['blocked_65m'] == 0,
                  pooled=stats['pooled']['v4']['delta'] >= -1,
                  cross_both=all(s['v4']['delta'] >= 0 and s['compound']['delta'] >= 0 for s in (forward, reverse)),
                  cross_advantage=any(s['v4']['delta'] >= 1 and s['compound']['delta'] >= .10 for s in (forward, reverse)),
                  aud7=stats['aud7']['v4']['delta'] >= -1,
                  next_open=stats['next-open']['v4']['delta'] >= -1)
    return dict(passed=all(checks.values()), checks=checks, stats=stats)


def run(out, seal, track):
    started = perf_counter()
    guard, _, _, full, _, eligible = setup(out, seal)
    runner = replay.Replay(out, guard)
    fits = read_json(out/'fits.json')
    if track == 'fast':
        cases, records, _ = model_cases(runner, seal, 'pooled', fits, CANDIDATES, LEVEL)
        preflight = precheck(runner, full, eligible, cases, records)
        preflight['trader_features'] = trader_features(runner)
        preflight['seconds'] = perf_counter()-started
        cache.write_json(out/'preflight.json', preflight)
        print('Top4 / blocked', {n: (v['top4'], v['blocked_65m']) for n, v in preflight['results'].items()}, flush=True)
        names = [name for name in CANDIDATES if preflight['results'][name]['pass']]
    else:
        preflight = read_json(out/'preflight.json')
        fast = read_json(out/'fast-decision.json')
        names = [name for name in CANDIDATES if fast.get(name, {}).get('passed')]
    stages = {}
    for stage in STAGES if names else ():
        path = out/f'{track}-{stage}.json'
        stress = stage in STAGES[3:]
        if track == 'full' and stress:
            stages[stage] = read_json(out/f'fast-{stage}.json')
            continue
        seeds = (0,) if stress else FAST if track == 'fast' else range(3, 11)
        result = stage_run(runner, seal, stage, fits, names, seeds)
        if track == 'full':
            fast_stage = read_json(out/f'fast-{stage}.json')
            for key in ('accounts', 'paired', 'paired_pf1'):
                for name, rows in result[key].items():
                    result[key][name] = {**fast_stage[key][name], **rows}
        cache.write_json(path, result)
        stages[stage] = result
    decisions = {name: gates(name, stages, preflight) for name in names}
    cache.write_json(out/f'{track}-decision.json', decisions)
    print({name: d['checks'] for name, d in decisions.items()}, flush=True)
    assert not guard.denied


def check_empty_reference(out, seal):
    guard, _, _, full, _, eligible = setup(out, seal)
    columns = seal['model_assets']['pooled/S-a']['fit']['columns']
    affected = xsection.empty_reference_days(full, eligible, columns)
    print(f'S-a finite values with empty 65M references: {affected}', flush=True)
    cache.write_json(out/'empty-reference-audit.json', dict(affected=affected, guard_denied=guard.denied))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('fit', 'fast', 'full', 'verify-parity', 'check-empty-reference', 'test-full'))
    parser.add_argument('--out', type=Path, default=OUT)
    args = parser.parse_args()
    if os.environ.get('RFLOW_SELECTION_ONLY') != '1' or not os.environ.get('RFLOW_LAB_OPEN_LOG'):
        raise RuntimeError('SL5 requires selection-only mode and open auditing')
    seal = locks()
    out = args.out.resolve()
    if args.command == 'fit':
        fit(out, seal)
    elif args.command == 'check-empty-reference':
        check_empty_reference(out, seal)
    elif args.command == 'test-full':
        from . import test_runner

        test_runner.LAB = Path(__file__).with_name('sl5_site')
        return test_runner.test(out, 'full')
    elif args.command == 'verify-parity':
        from .report import finalize_parity
        from .verify_parity import run_parity

        result = finalize_parity(out, run_parity(out))
        return int(result['matched'] != result['expected'])
    else:
        run(out, seal, args.command)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
