"""Replay winner management ablations on the guarded selection snapshot."""
from argparse import ArgumentParser
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
import os
from pathlib import Path
from statistics import fmean, median
from time import perf_counter

from . import ar1, ar4, cache, fz3, fz5, fz6, hl1, replay
from .engine import DRAWDOWN_EXIT, HALF_EXITS, ManagerHook
from .gt1 import hard_lines, pair, paired_stats
from .guard import JOBS, L1, L2, install_guard, preflight_check, read_json, sha256
from .open_audit import LOG_DIR

OUT = JOBS / 'hl2'
PREREG_SHA = 'e3997dc57c5c7248e38bac1b0d7ac78e78efc5621d8df82bba2aada65c7d90b0'
HL1_PINS = dict(zip((*ar1.MAIN, *ar1.STRESS), (
    'bdca8f0fbe0db1985195af949fbe4d3a2e503168ac66358cd2423c76329cfc80',
    '6918f16ae546ca180179e70ee4d68b76d6acd5a1176b5e5c42170d1b0591a4b9',
    '3ed376ac64197b1dc0d336b3d4e8a4298b68670d0cb13212263ecb1766f82e36',
    '7838a5f1125331698788256d2e55acd689b61f604ab1e59d2a20736d19e32741',
    '5e5112f52040af722fbb65fdbb9d96194ebb5b86afa9944403c73b8753c0c0f6',
), strict=True))
L1_BASE = 'U-nb-L1+WC-off'
BASES = {L1_BASE: 'L1', ar1.U: 'L2.8', hl1.MW: 'L2.8'}
KNOBS = {
    'E21-1R': dict(ema_switch_r=1.),
    'SPLIT-9/21': dict(half_exit='ema9'),
    'TD-half': dict(half_exit=DRAWDOWN_EXIT),
    'PYR-2': dict(proof_targets=(.18, .30), proof_multiples=(.5, 1.25)),
}
ARMS = {f'{base} / {arm}': (base, arm) for base in BASES for arm in KNOBS}
TARGET_TRIGGERS = {
    'E21-1R': ('early_ema21',),
    'SPLIT-9/21': (HALF_EXITS['ema9'],),
    'TD-half': (HALF_EXITS[DRAWDOWN_EXIT],),
    'PYR-2': ('early_add', 'add_2'),
}


@dataclass(frozen=True)
class WinnerManager(ManagerHook):
    half_exit: str | None = None
    proof_multiples: tuple = ()
    switches: Counter = field(default_factory=Counter, repr=False, compare=False)

    def proof_r(self, stage):
        return self.proof_multiples[stage-1] if self.proof_multiples else super().proof_r(stage)

    def ema_exit(self, q, price, fast, slow, defending):
        if self.half_exit and any(e['action'] == HALF_EXITS[self.half_exit] for e in q.executions):
            return ('ema21', 1.) if price < slow else None
        signal = super().ema_exit(q, price, fast, slow, defending)
        if signal is not None and signal[0] == self.half_exit:
            return HALF_EXITS[self.half_exit], .50
        return signal

    def decision(self, q, d, panel, features, defending, prior_entry):
        switched = q.daily_exit_ema21
        signal = super().decision(q, d, panel, features, defending, prior_entry)
        if q.daily_exit_ema21 and not switched:
            self.switches['ema21'] += 1
            if (float(panel['close'][d, q.j])-q.fill)/(q.fill-q.stop0) < 2.:
                self.switches['early_ema21'] += 1
        return signal


def load_freeze():
    if sha256(OUT / 'PREREG_CN.md') != PREREG_SHA:
        raise ValueError('HL2 preregistration changed')
    return hl1.load_freeze()


def start_runner(out, frozen):
    preflight_check(out, (out,))
    grids = (Path(asset['score_grid']) for asset in frozen['model_assets'].values())
    guard = install_guard(frozen['selection_inputs']['snapshot'], (OUT,), (L1, L2, cache.HARNESS),
                          (*grids, *replay.INDEX_FILES.values()))
    runner = replay.Replay(out, guard)
    fz3.verify_inputs(runner, frozen)
    return runner


def stage_inputs(runner, frozen, stage):
    recipes, archives = hl1.stage_inputs(runner, frozen, stage)
    l1 = recipes.pop('U-nb-L1')
    assert l1.manager.ema_switch_r == 2.
    recipes[L1_BASE] = replace(l1, manager=replace(l1.manager, weak_close='off'))
    del archives['U-nb-L1']
    saved = fz3.pinned_json(hl1.OUT / f'full-{stage}.json', HL1_PINS[stage])
    assert saved['stage'] == stage and not saved['guard_denied']
    archives[L1_BASE] = saved['rows']['U-nb-L1 / WC-off']
    assert set(recipes) == set(archives) == set(BASES)
    assert all(r.manager.ema_switch_r == 2. and len(r.manager.proof_targets) == 1 for r in recipes.values())
    return recipes, archives


def evaluate(runner, recipe, base, arm, seed, *, details):
    started = perf_counter()
    manager = WinnerManager(**(asdict(recipe.manager) | KNOBS.get(arm, {})))
    recipe = replace(recipe, manager=manager)
    if base == hl1.MW:
        row, tape = ar4.evaluate(runner, recipe, base, seed, use_recipe_proof=arm == 'PYR-2')
    else:
        row, tape = runner.evaluate(recipe, BASES[base], seed)
        weights = [e['weight'] for e in tape['entries']]
        weights.extend(e['weight_after'] for e in ar4.additions(tape))
        row['gt1'] = dict(max_active=max(weights, default=0.))
    fz5.check_account(row, recipe, BASES[base], seed)
    capture, trades = hl1.capture_trades(runner, tape, keep_details=details)
    held = [t['days'] for t in tape['trades'] if t['side'] == 1 and t['why'] != 'end']
    captures = {k: v for k, v in row['captures'].items() if v['capture'] is not None}
    touch = replay.coverage_counts(runner.context, tape, captures)
    assert len(row['captures']) == 28 or recipe.fold != 'pooled'
    events = Counter(e['action'] for t in tape['trades'] for e in t['executions'])
    adds, early_adds = Counter(), 0
    di, ci = (runner.context[k] for k in ('di', 'ci'))
    for trade in tape['trades']:
        for event in trade['executions']:
            if event['action'] == 'add':
                adds[event['stage']] += 1
                price = runner.panel['close'][di[event['proof_day']], ci[trade['code']]]
                early_adds += price < trade['fill'] + (trade['fill']-trade['stop'])
    capture.update(holding=median(held), touch=touch['held'], segments=len(row['captures']),
                   segments_captured=sum(s['capture'] >= .30 for s in captures.values()),
                   ema21=manager.switches['ema21'], early_ema21=manager.switches['early_ema21'],
                   add_1=adds[1], add_2=adds[2], early_add=int(early_adds),
                   **{reason: events[reason] for reason in HALF_EXITS.values()})
    row['name'] = f'{base} / {arm}' if arm else base
    row['hl2'] = dict(capture, hard_lines=hard_lines(row), seconds=perf_counter()-started)
    if details:
        row['hl2_trades'] = trades
    return row


def verify_trigger(label, arm, row, reference):
    own, ref = row['hl2'], reference['hl2']
    keys = ('ema21', 'early_ema21', *HALF_EXITS.values(), 'add_1', 'early_add', 'add_2', 'holding')
    print(f'{label}: ' + ', '.join(f'{k} {ref[k]} -> {own[k]}' for k in keys)
          + f', seconds {own["seconds"]:.3f}', flush=True)
    assert own['seconds'] <= 5.
    assert all(own[k] > 0 and ref[k] == 0 for k in TARGET_TRIGGERS[arm])


def run_stage(runner, frozen, stage, arms, seeds, prior):
    recipes, archives = stage_inputs(runner, frozen, stage)
    selected = tuple(dict.fromkeys(ARMS[label][0] for label in arms))
    data = prior or dict(controls={base: {} for base in selected},
                         rows={label: {} for label in arms}, pairs={label: {} for label in arms}, exact={})
    pooled = stage == 'pooled'
    for seed in seeds:
        key = str(seed)
        for base in selected:
            reference = evaluate(runner, recipes[base], base, None, seed, details=pooled)
            if key in archives[base]:
                data['exact'].setdefault(base, {})[key] = fz6.exact(reference, archives[base][key])
            data['controls'][base][key] = reference
            for label in arms:
                owner, arm = ARMS[label]
                if owner != base:
                    continue
                row = evaluate(runner, recipes[base], base, arm, seed, details=pooled)
                if pooled and seed == 0:
                    verify_trigger(label, arm, row, reference)
                match = pair(row, reference)
                assert all(d['kind'] == 'diagnostic' and not any(' differs:' in why for why in d['reasons'])
                           for d in match.values())
                data['rows'][label][key] = row
                data['pairs'][label][key] = match
        print(f'{stage} seed {seed}: paired', flush=True)
    assert not runner.guard.denied
    return dict(data, stage=stage, metric='hl2', code=source_digest(), free_gib=fz5.disk(OUT),
                guard_denied=runner.guard.denied)


def decide(stages, arms):
    results = {}
    for label in arms:
        base, _ = ARMS[label]
        own = {stage: d['rows'][label] for stage, d in stages.items()}
        stats = {stage: paired_stats(d['pairs'][label].values()) for stage, d in stages.items()}
        losing = {stage: sum(any(y['return_'] < 0 for y in row['summary']['annual'].values())
                             for row in rows.values()) for stage, rows in own.items()}
        pooled = own['pooled']
        refs = stages['pooled']['controls'][base]

        def delta(key):
            return fmean(pooled[s]['hl2'][key] - refs[s]['hl2'][key] for s in pooled)

        miss, segments = delta('miss_rate'), delta('segments_captured')
        checks = dict(capture=miss <= -.05 or segments > 0, v4=stats['pooled']['v4']['delta'] >= -1.,
                      drawdown=stats['pooled']['drawdown']['delta'] >= -.02,
                      behavior=all(r['hl2']['hard_lines'] for stage in ar1.MAIN for r in own[stage].values()))
        for stage in ar1.MAIN[1:]:
            checks[stage] = (losing[stage] == 0 and
                             all(stats[stage][key]['delta'] >= 0 for key in ('v4', 'compound')))
        for stage in ar1.STRESS:
            checks[stage] = stats[stage]['v4']['delta'] >= -1.
        results[label] = dict(passed=all(checks.values()), checks=checks, stats=stats, losing=losing,
                              miss_delta=miss, segments_captured_delta=segments)
    return results


def source_digest():
    return replay.digest([PREREG_SHA, *(sha256(mod.__file__) for mod in (replay.engine, replay, ar4, hl1)),
                          sha256(__file__)])


def run(out, frozen, phase):
    arms = tuple(ARMS)
    if phase == 'full':
        fast = read_json(OUT / 'fast-decision.json')
        arms = tuple(label for label in arms if fast[label]['passed'])
    if not arms:
        cache.write_json(OUT / 'full-decision.json', {})
        return
    runner, stages = start_runner(out, frozen), {}
    for stage in (*ar1.MAIN, *ar1.STRESS):
        stress = stage in ar1.STRESS
        prior = None
        seeds = (0,) if stress else range(3)
        if phase == 'full':
            prior = read_json(OUT / f'fast-{stage}.json')
            assert prior['code'] == source_digest()
            for key in ('rows', 'pairs'):
                prior[key] = {label: prior[key][label] for label in arms}
            seeds = () if stress else range(3, 11)
        stages[stage] = run_stage(runner, frozen, stage, arms, seeds, prior)
        cache.write_json(OUT / f'{phase}-{stage}.json', stages[stage])
    cache.write_json(OUT / f'{phase}-decision.json', decide(stages, arms))


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('fast', 'full', 'verify-parity', 'test-full', 'report'))
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--revision')
    args = parser.parse_args()
    if os.environ.get('RFLOW_SELECTION_ONLY') != '1' or not os.environ.get(LOG_DIR):
        parser.error('Selection-only mode and file-open auditing are required')
    if not args.out.resolve().is_relative_to(OUT):
        parser.error('Outputs must be in the HL2 job directory')
    fz5.disk(OUT)
    if args.phase == 'test-full':
        from . import test_runner

        test_runner.LAB = Path(test_runner.__file__).parent / 'sl5_site'
        return test_runner.test(args.out, 'full')
    frozen = load_freeze()
    if args.phase in ('fast', 'full'):
        run(args.out, frozen, args.phase)
    elif args.phase == 'verify-parity':
        from .ar3 import verify_parity

        verify_parity(args.out)
    else:
        from .hl2_report import render

        preflight_check(args.out, (args.out,))
        install_guard(frozen['selection_inputs']['snapshot'], (OUT,), ())
        render(frozen, args.revision)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
