"""Replay AR4 exposure budgets using the sealed FZ5 selection accounts."""
import argparse
from collections import Counter
from dataclasses import asdict, replace
from math import fsum, isfinite
import os
from pathlib import Path
from statistics import fmean
from time import perf_counter

from . import ar1, cache, fz2, fz3, fz5, replay, sl7
from .engine import EntryQueueHook
from .gt1 import hard_lines, pair, paired_stats
from .guard import JOBS, check_dates, read_json, sha256
from .open_audit import LOG_DIR
from .spec import HOOKS, PYTHON_HOOKS, _candidate

OUT = JOBS / 'ar4'
PREREG_SHA = 'f6c773b09937a5901a8ae5b00572d323662008ce98a1a7b13c681db469eba59e'
FZ5_SHA = '80981d4d9d2823ad3be175db3fc90d83273a29bf4300f05c11345261dc1eb320'
SMOOTH = 'PE-smooth'
PAIRS = {SMOOTH: ar1.U, 'MW-a': ar1.U, 'MW-b': ar1.U, 'MW-m': ar1.M, fz5.PE: ar1.U}


class SessionRules:
    """Expose proof rules outside the entry queue and entry rules while it settles."""

    def __init__(self, proof, entry, item, count_reservations):
        self.proof = self.current = proof
        self.entry = entry
        self.item = item
        self.count_reservations = count_reservations

    def __getattr__(self, key):
        return getattr(self.current, key)


class BudgetQueue(EntryQueueHook):
    def reserve(self, d, panel, book, ep, ranked, pos, equity, gross, rules, mask, blocked=frozenset()):
        reserve = super().reserve
        entry = rules.entry
        actual = reserve(d, panel, book, ep, ranked, pos, equity, gross, entry, mask, blocked)
        limit = max(0, min(entry.max_new_all, entry.max_open - len(pos)))
        if rules.count_reservations and len(actual) < limit and gross > 0 and equity > 0:
            empty = reserve(d, panel, book, ep, ranked, pos, equity, 0., entry, mask, blocked)
            rules.item['gross_blocked'] = len(empty) - len(actual)
        return actual

    def orders(self, d, panel, features, book, ep, ranked, pos, rules, mask, reserved, blocked=frozenset()):
        # The native engine consumes and books each yielded order before asking for the next.
        rules.current = rules.entry
        try:
            yield from super().orders(d, panel, features, book, ep, ranked, pos, rules, mask, reserved, blocked)
        finally:
            rules.current = rules.proof


class Exposure:
    def __init__(self, name, ema9, count_reservations=False):
        self.name = name
        self.ema9 = ema9
        self.count_reservations = count_reservations
        self.source_sha256 = sha256(__file__)
        self.item = None

    def observe_gate(self, item, cap, count):
        self.item = item
        return cap, count

    def start(self, day, rules, positions, previous_close):
        ema9 = self.ema9[day-1]
        confirmed = sum(q.side > 0 and isfinite(previous_close[j]) and isfinite(ema9[j])
                        and previous_close[j] >= q.fill + (q.fill - q.stop0) and previous_close[j] > ema9[j]
                        for j, q in positions.items())
        status = self.item['feedback']
        if self.name == SMOOTH:
            tier = 2 if confirmed >= 2 and rules.max_gross == 2.8 else min(confirmed, 1)
            gross, slots, daily = ar1.BUDGETS[tier]
            label = ('1.0x/5', '1.8x/8', '2.8x/11')[tier]
        elif self.name == 'MW-a' or status in ('正常', '未满十笔'):
            warm = self.name != 'MW-a' and confirmed and status == '正常'
            gross, slots, daily = (1.8, 8, 4) if warm else (1., 7, 3)
            tier, label = (1, '1.8x/8') if warm else (0, '1.0x/7')
        else:
            gross, slots, daily = 1., 5, 3
            tier, label = 0, '1.0x/5'
        entry_gross, daily, slots = min(gross, rules.max_gross), min(daily, rules.max_new_all), min(slots, rules.max_open)
        entry = replace(rules, max_gross=entry_gross, max_new_long=daily, max_new_all=daily, max_open=slots)
        proof = replace(entry, max_gross=rules.max_gross) if self.name != SMOOTH else entry
        self.item.update(confirmed=int(confirmed), budget_tier=label, entry_gross=entry_gross,
                         index_gross=rules.max_gross, entry_slots=slots, gross_blocked=0)
        return SessionRules(proof, entry, self.item, self.count_reservations), dict(
            ps1_state=tier, ps1_risk=entry.risk, ps1_max_open=slots)


def locked_freeze():
    if sha256(OUT / 'PREREG_CN.md') != PREREG_SHA:
        raise ValueError('AR4 preregistration changed')
    frozen = fz3.pinned_json(fz5.OUT / 'FREEZE.json', FZ5_SHA)
    replay.PROFILE = fz5.OUT / frozen['scoring_profile']['path']
    if sha256(replay.PROFILE) != replay.PROFILE_SHA:
        raise ValueError('FZ5 scoring profile changed')
    return frozen


def start_runner(frozen):
    parent = ar1.load_inputs()
    replay.PROFILE = fz5.OUT / frozen['scoring_profile']['path']
    for path, expected in frozen['lab_sha256'].items():
        if sha256(replay.ROOT / path) != expected:
            raise ValueError(f'FZ5 frozen lab file changed: {path}')
    return ar1.start_runner(OUT, parent)


def stage_inputs(runner, frozen, stage):
    path = fz5.OUT / f'{stage}.json'
    archived = fz3.pinned_json(path, frozen['replay_evidence'][str(path)])
    assert archived['stage'] == stage and not archived['guard_denied']
    recipes, controls = {}, {}
    for item in frozen['candidates']:
        name = item['name']
        if name not in (ar1.U, ar1.M, fz5.PE):
            continue
        case = item['cases'][stage]
        raw = case['spec']
        options = dict(raw)
        for hook in HOOKS:
            options[hook] = {k: v for k, v in raw[hook].items() if k not in PYTHON_HOOKS or v is not None}
        recipe = recipes[name] = _candidate(options)
        reference = archived['cases'][name]
        assert replay.digest(asdict(recipe)) == case['spec_sha256'] == replay.digest(reference['spec'])
        assert item['leverage'] == 'L2.8' and recipe.fold == fz5.FOLDS[stage]
        asset_key = f'{recipe.fold}/{recipe.model}'
        assert asset_key == case['model_asset']
        asset = dict(frozen['model_assets'][asset_key])
        assert asset.pop('asset_sha256') == replay.digest(asset)
        training = cache.FOLDS[recipe.fold]
        fit_days = asset['fit']['fit_sessions']
        check_dates(fit_days)
        assert tuple(asset['training_years']) == training and {d[:4] for d in fit_days} == set(training)
        assert replay.EVAL_YEAR.get(recipe.fold) not in training
        key = recipe.fold, recipe.model
        if key not in runner.grids:
            grid = sl7.frozen_grid(asset)
            assert grid.shape == runner.panel['close'].shape and not grid.flags.writeable
            runner.grids[key] = grid
        controls[name] = reference['accounts']
        fz2.seed_zero(controls[name]['0'], case['seed_zero'])
    return recipes, controls


def additions(tape):
    return [event for trade in tape['trades'] for event in trade['executions'] if event['action'] == 'add']


def evaluate(runner, base, name, seed, *, precheck=False, use_recipe_proof=False):
    exposure = Exposure(name, runner.panel['e9'], precheck)
    manager = base.manager
    if name != SMOOTH and not use_recipe_proof:
        manager = replace(manager, proof_targets=(.30,))
    recipe = replace(base, name=name, gate=replace(base.gate, customize=exposure.observe_gate),
                     queue=BudgetQueue(**asdict(base.queue)), manager=manager)
    row, tape = runner.evaluate(recipe, 'L2.8', seed, regime=exposure)
    trace = tape['gate']
    assert all(0 < item['entry_gross'] <= item['max_gross'] <= item['index_gross'] <= 2.8 for item in trace)
    caps = {item['day']: item for item in trace}
    adds = additions(tape)
    assert all(event['proof_day'] == caps[event['time']]['cutoff']
               and (manager.proof_r(event['stage']) < 1 or caps[event['time']]['confirmed'] > 0)
               and event['weight_after'] <= manager.proof_targets[event['stage']-1] + 1e-10 for event in adds)
    weights = [entry['weight'] for entry in tape['entries']] + [event['weight_after'] for event in adds]
    row['gt1'] = dict(max_active=max(weights, default=0.))
    assert row['gt1']['max_active'] <= .30 + 1e-10 and row['max_holdings'] <= 15 and row['max_daily'] <= 5
    row['ar4_hard_lines'] = hard_lines(row)
    amounts = [e['shares']*e['price'] for e in adds]
    row['ar4'] = dict(
        tiers=dict(Counter(i['budget_tier'] for i in trace)),
        effective_entry_gross_days=dict(Counter(str(i['entry_gross']) for i in trace)),
        reserve_gross_blocks=sum(i['gross_blocked'] for i in trace),
        zero_gross_days=sum(i['max_gross'] == 0 for i in trace),
        proof_adds=len(adds), proof_notional_initial_nav=fsum(amounts),
        proof_notional_prior_fill_nav=fsum(a/e['equity_before'] for a, e in zip(amounts, adds, strict=True)),
        adds_above_entry_cap=sum(e['gross_after'] > caps[e['time']]['entry_gross'] + 1e-9 for e in adds),
    )
    print(f'{name}/{base.fold} seed={seed}: v4={row["summary"]["v4"]:.3f}', flush=True)
    return row, tape


def preflight(runner, frozen):
    recipes, archived = stage_inputs(runner, frozen, 'pooled')
    controls = {}
    for base in (ar1.U, ar1.M):
        row, controls[base] = runner.evaluate(recipes[base], 'L2.8', 0)
        fz2.seed_zero(row, archived[base]['0'])
    rows, details = {}, {}
    started = perf_counter()
    for name, base in PAIRS.items():
        if name == fz5.PE:
            continue
        rows[name], tape = evaluate(runner, recipes[base], name, 0, precheck=True)
        details[name] = ar1.precheck(runner, recipes[base], tape, controls[base])
        print(f'{name}: {rows[name]["ar4"]}, blocked={len(details[name]["blocked"])}, '
              f'weakened={len(details[name]["weakened"])} passed={details[name]["passed"]}', flush=True)
    cache.write_json(OUT / 'preflight.json', dict(rows=rows, details=details, guard_denied=runner.guard.denied,
                                                 candidate_seconds=perf_counter() - started, free_gib=fz5.disk(OUT)))


def stage_run(runner, frozen, stage, names, seeds, prior):
    recipes, accounts = stage_inputs(runner, frozen, stage)
    rows, pairs, controls = {}, {}, {}
    for name in names:
        base = PAIRS[name]
        rows[name] = dict(prior.get(name, {}))
        for seed in seeds:
            key = str(seed)
            if key not in rows[name]:
                row = accounts[name][key] if name == fz5.PE else evaluate(runner, recipes[base], name, seed)[0]
                rows[name][key] = row
            fz5.check_account(rows[name][key], recipes[base], 'L2.8', seed)
        refs = controls.setdefault(base, {})
        refs.update({k: accounts[base][k] for k in rows[name]})
        pairs[name] = {k: pair(row, refs[k]) for k, row in rows[name].items()}
    return dict(rows=rows, controls=controls, pairs=pairs, guard_denied=runner.guard.denied, free_gib=fz5.disk(OUT))


def moves_toward(own, base, lo, hi):
    a, b = (ar1.distance(value, lo, hi) for value in (own, base))
    return a < b or a == b == 0


def decide(stages, names):
    result = {}
    for name in names:
        summaries, losing = {}, {}
        for stage, data in stages.items():
            rows = data['rows'][name]
            refs = data['controls'][PAIRS[name]]
            summaries[stage] = paired_stats(data['pairs'][name].values())
            losing[stage] = [sum(any(y['return_'] < 0 for y in row['summary']['annual'].values()) for row in group)
                             for group in (rows.values(), (refs[k] for k in rows))]
        pooled = stages['pooled']
        rows = pooled['rows'][name]
        refs = pooled['controls'][PAIRS[name]]
        holdings, peaks = ([fmean(row['likeness_scale'][key] for row in group)
                            for group in (rows.values(), [refs[k] for k in rows])]
                           for key in ('holdings', 'winner_peak'))
        summary = summaries['pooled']
        checks = dict(
            drawdown=summary['drawdown']['delta'] >= .03,
            v4=summary['v4']['delta'] >= -1,
            return_ratio=summary['compound']['candidate'] >= .85 * summary['compound']['reference'],
            holdings=moves_toward(*holdings, 4, 6),
            winner_peak=moves_toward(*peaks, .20, .30),
            hard_lines=all(row['ar4_hard_lines'] for row in rows.values()),
        )
        for stage in ar1.MAIN[1:]:
            checks[stage] = (not losing[stage][0] and
                             all(summaries[stage][key]['delta'] >= 0 for key in ('compound', 'v4')))
        checks.update({stage: summaries[stage]['v4']['delta'] >= -1 for stage in ar1.STRESS})
        result[name] = dict(passed=all(checks.values()), checks=checks, summaries=summaries, losing=losing,
                            holdings=holdings, winner_peak=peaks)
    return result


def run(runner, frozen, phase):
    pre = read_json(OUT / 'preflight.json')
    if phase == 'fast':
        names = [name for name in PAIRS if name != fz5.PE and pre['details'][name]['passed']]
        prior = {'pooled': {'rows': {name: {'0': pre['rows'][name]} for name in names}}}
    else:
        fast = read_json(OUT / 'fast-decision.json')
        names = [name for name, decision in fast.items() if decision['passed']]
        prior = {stage: read_json(OUT / f'fast-{stage}.json') for stage in fz2.STAGES} if names else {}
    stages = {}
    if phase == 'fast' or names:
        for stage in fz2.STAGES:
            if phase == 'full' and stage in ar1.STRESS:
                stages[stage] = prior[stage]
                continue
            arms = [*names, fz5.PE] if phase == 'fast' else names
            seeds = (0,) if stage in ar1.STRESS else range(3) if phase == 'fast' else range(3, 11)
            data = stages[stage] = stage_run(runner, frozen, stage, arms, seeds, prior.get(stage, {}).get('rows', {}))
            cache.write_json(OUT / f'{phase}-{stage}.json', data)
    cache.write_json(OUT / f'{phase}-decision.json', decide(stages, names))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('preflight', 'fast', 'full', 'verify-parity', 'tests'))
    args = parser.parse_args()
    if os.environ.get('RFLOW_SELECTION_ONLY') != '1' or not os.environ.get(LOG_DIR):
        parser.error('AR4 requires selection-only mode and open auditing')
    assert fz5.disk(OUT) >= 3
    frozen = locked_freeze()
    if args.phase == 'tests':
        from . import test_runner

        test_runner.LAB = Path(test_runner.__file__).parent / 'sl5_site'
        return test_runner.test(OUT / 'test-full', 'full')
    if args.phase == 'verify-parity':
        from .ar3 import verify_parity

        verify_parity(OUT / 'parity')
        return 0
    runner = start_runner(frozen)
    if args.phase == 'preflight':
        preflight(runner, frozen)
    else:
        run(runner, frozen, args.phase)
    assert not runner.guard.denied and fz5.disk(OUT) >= 3
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
