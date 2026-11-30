"""Recompute the fixed 104 hard and 36 extended archive accounts."""
from dataclasses import dataclass, replace
from itertools import product
import shutil
from time import perf_counter

from studies.martin_luk.flow.rounds.LK1.likeness import read_rows

from . import cache
from .engine import EntryQueueHook, GateHook, ManagerHook, RankerHook, UniverseHook
from .guard import JOBS, L2, ROOT, cgroup, check_dates, sha256
from .replay import Candidate, FREEZE_SHA, PROFILE_SHA, Replay, digest, likeness_scale, pairing

LEVELS = ('L2.8', 'L1')
FAST = (0, 1, 2)
FULL = tuple(range(11))
FLOOR = UniverseHook(liquidity_floor=50_000_000)
UNCUT = EntryQueueHook(mode='uncut')
K_PRE = ManagerHook(weak_close='K-pre')


@dataclass
class Case:
    suite: str
    recipe: Candidate
    level: str
    seed: int
    account: str
    fields: dict

    @property
    def key(self):
        return self.suite, self.recipe.name, self.recipe.fold, self.level, self.seed


def cases():
    def rows(suite, account, recipe, levels, seeds, **fields):
        return (Case(suite, recipe, level, seed, account, fields) for level, seed in product(levels, seeds))

    yield from rows('V3', 'qo1/accounts.jsonl', Candidate('QO1'), ('L2.8',), FULL, arm='C-50')
    yield from rows('V3', 'sl3/accounts.jsonl', Candidate('S-a', 'S-a'), LEVELS, FULL, model='S-a', path='written')
    yield from rows('V3', 'sl3/accounts.jsonl', Candidate('PF1'), ('L1',), FULL, model='PF1', path='written')
    for model in ('M-b', 'M-c', 'M-c2'):
        universe = FLOOR if model in cache.FLOORED else UniverseHook()
        yield from rows('V3', 'sl4/accounts-pooled.jsonl', Candidate(model, model, universe=universe),
                        LEVELS, FAST, model=model)
    for fold, model in product(('forward', 'reverse-warm'), cache.MODELS):
        universe = FLOOR if model in cache.FLOORED else UniverseHook()
        yield from rows('V3', f'sl4/accounts-{fold}.jsonl', Candidate(model, model, fold, universe=universe),
                        LEVELS, (0,), model=model)
    yield from rows('V3', 'vr1/accounts.jsonl', Candidate('VR1 C-50', queue=UNCUT),
                    LEVELS, (0,), arm='C-50', path='written')
    prior = Candidate('E2E19 K-pre', queue=UNCUT, manager=K_PRE)
    yield from rows('V3', 'e2e19/accounts.jsonl', prior, LEVELS, (0,), arm='K-pre', sort='PF1', delayed=False)
    yield from rows('V3', 'e2e19/accounts.jsonl', replace(prior, name='E2E19 code', ranker=RankerHook('code_order')),
                    LEVELS, (0,), arm='K-pre', sort='code', delayed=False)
    opening = Candidate('E2E19 next open', queue=EntryQueueHook(mode='next_open'),
                        manager=ManagerHook(allow_entry_day_proof=True))
    yield from rows('V3', 'e2e19/accounts.jsonl', opening, LEVELS, (0,), arm='E8-c', sort='PF1', delayed=True)
    for level, model in zip(LEVELS, ('PF1', 'S-a'), strict=True):
        protected = Candidate('SL3 AUD7', model, queue=EntryQueueHook(entry_day_stop=True))
        yield from rows('V3', 'sl3/accounts.jsonl', protected, (level,), (0,), model=model, path='AUD7')
    for level, mode in product(LEVELS, ('written', 'entry-day-stop')):
        yield Case('V3', replace(prior, name=f'AUD7 {mode}', queue=replace(UNCUT, entry_day_stop=mode != 'written')),
                   level, 0, f'aud7/{level}-{mode}-reconciled.json', {})
    for model, target in (('W-d0', .25), ('W-d0s', .30)):
        for level, upstream in zip(LEVELS, ('PF1', 'S-a'), strict=True):
            recipe = Candidate(model, upstream,
                               manager=ManagerHook(proof_targets=(target,), allow_entry_day_proof=True))
            yield from rows('V4', 'ws1/accounts.jsonl', recipe, (level,), FAST, model=model, path='written')
    recipe = Candidate('S-a+F-a', 'S-a',
                       manager=ManagerHook(weak_close='C-uw', weak_threshold=.60, allow_entry_day_proof=True))
    yield from rows('V4', 'sl3/accounts.jsonl', recipe, LEVELS, FAST, model='S-a+F-a', path='written')
    for model in ('S-b+', 'S-c+'):
        recipe = Candidate(model, model, universe=FLOOR if model == 'S-c+' else UniverseHook())
        yield from rows('V4', 'sl2/accounts-pooled.jsonl', recipe, LEVELS, FAST, model=model)
    for level, model in zip(LEVELS, ('PF1', 'S-a'), strict=True):
        yield from rows('V4', 'dr1/accounts.jsonl', Candidate('DR-a', model, gate=GateHook('DR1')),
                        (level,), FAST, variant='DR-a', model=model)


def archived(path):
    for row in read_rows(path):
        check_dates(row['manifest']['period'])
        yield row


def select_archive(case, rows):
    found = [r for r in rows if r['leverage'] == case.level and r['seed'] == case.seed
             and all(r.get(k) == v for k, v in case.fields.items())]
    if not found and case.account == 'sl2/accounts-pooled.jsonl' and case.recipe.model == 'S-b+':
        return None
    if len(found) != 1:
        raise ValueError(f'Archive identity is ambiguous: {case.key} ({len(found)})')
    return found[0]


def numeric_delta(actual, expected):
    if isinstance(expected, dict):
        if actual.keys() != expected.keys():
            return float('inf')
        return max((numeric_delta(actual[k], v) for k, v in expected.items()), default=0.)
    if isinstance(expected, (tuple, list)):
        if len(actual) != len(expected):
            return float('inf')
        return max((numeric_delta(a, b) for a, b in zip(actual, expected, strict=True)), default=0.)
    if isinstance(expected, (float, int)):
        return abs(actual-expected) if actual is not None else float('inf')
    return 0. if actual == expected else float('inf')


def run_parity(out, *, sample=False, skip_aud7=False):
    started = perf_counter()
    replay = Replay(out)
    freeze = replay.freeze
    frozen_checks = {name: sha256(ROOT / name) for name in freeze['code_sha256']}
    differences = [name for name, expected in freeze['code_sha256'].items() if frozen_checks[name] != expected]
    if differences:
        raise ValueError(f'Frozen code has changed: {differences}')
    rows, results = {}, []
    selected = list(cases())
    expected_counts = {'V3': 104, 'V4': 30}
    total_counts = {suite: sum(c.suite == suite for c in selected) for suite in ('V3', 'V4')}
    assert total_counts == {'V3': 104, 'V4': 36}
    assert len({c.key for c in selected}) == len(selected)
    group = set()
    for case in selected:
        if skip_aud7 and case.account.startswith('aud7/'):
            continue
        representative = (case.recipe.name, case.recipe.fold, case.level)
        if sample and representative in group:
            continue
        group.add(representative)
        tick = perf_counter()
        if case.account.startswith('aud7/'):
            from .aud7 import verify as verify_aud7
            result = verify_aud7(replay, case)
        else:
            if case.account not in rows:
                rows[case.account] = tuple(archived(JOBS / case.account))
            ref = select_archive(case, rows[case.account])
            row, tape = replay.evaluate(case.recipe, case.level, case.seed)
            if ref is None:
                results.append(dict(suite=case.suite, name=case.recipe.name, model=case.recipe.model,
                                    fold=case.recipe.fold, leverage=case.level, seed=case.seed, archive=case.account,
                                    ledger_sha256=row['ledger_sha256'], expected_ledger_sha256=None, match=False,
                                    applicable=False, status='not_applicable',
                                    mask_sha256=row['mask_sha256'], v4=row['summary']['v4'],
                                    elapsed_s=perf_counter()-tick, archive_missing=True,
                                    reason='SL2 pooled S-b+ stopped at preflight: 8/28 (no historical archive)'))
                print(f'{case.suite}/{case.recipe.name}/{case.recipe.fold}/{case.level}/{case.seed}: not_applicable',
                      flush=True)
                continue
            result = dict(ledger_sha256=row['ledger_sha256'], expected_ledger_sha256=ref['ledger_sha256'],
                          summary_equal=row['summary'] == ref['summary'],
                          summary_max_delta=numeric_delta(row['summary'], ref['summary']),
                          mask_equal=row['mask_sha256'] == ref['mask_sha256'],
                          mask_sha256=row['mask_sha256'], v4=row['summary']['v4'])
            if 'likeness' in ref:
                result['lk1_max_delta'] = numeric_delta(row['likeness'], ref['likeness'])
                result['likeness_scale_max_delta'] = numeric_delta(likeness_scale(row), likeness_scale(ref))
            anchor_model = case.recipe.model == 'M-c' and case.account == 'sl4/accounts-pooled.jsonl'
            main_model = (case.recipe.name, case.level) in (('QO1', 'L2.8'), ('S-a', 'L1'))
            if case.seed == 0 and case.recipe.fold == 'pooled' and (main_model or anchor_model):
                expected = next(c['seed_zero'] for c in freeze['candidates']
                                if (c['model'], c['leverage']) == (case.recipe.model, case.level))
                result['freeze_equal'] = (row['summary'] == expected['summary']
                                          and row['ledger_sha256'] == expected['ledger_sha256'])
            comparison = pairing(row, ref)
            result['comparison'] = {name: dict(kind=r['kind'], reasons=r['reasons'], delta=r['delta'])
                                    for name, r in comparison.items()}
            del tape
        match = (result['ledger_sha256'] == result['expected_ledger_sha256'] and result['summary_equal']
                 and result['mask_equal'] and result.get('freeze_equal', True))
        result.update(suite=case.suite, name=case.recipe.name, model=case.recipe.model, fold=case.recipe.fold,
                      leverage=case.level, seed=case.seed, archive=case.account, match=match,
                      applicable=True, status='exact' if match else 'diff',
                      elapsed_s=perf_counter()-tick)
        results.append(result)
        print(f'{case.suite}/{case.recipe.name}/{case.recipe.fold}/{case.level}/{case.seed}: '
              f'{"exact" if match else "DIFF"}', flush=True)
    count = {suite: sum(r['match'] and r.get('applicable', True) and r['suite'] == suite for r in results)
             for suite in expected_counts}
    not_applicable = sum(not r.get('applicable', True) for r in results)
    snapshot = dict(profile_sha256=PROFILE_SHA, freeze_sha256=FREEZE_SHA,
                    l2_manifest_sha256=sha256(L2 / 'MANIFEST.json'), frozen_files_verified=len(frozen_checks),
                    expected=expected_counts, matched=count, total_replayed=len(results),
                    not_applicable=not_applicable, accounts=results,
                    disk_before_gib=min(replay.disk_before.values()), disk_after_gib=shutil.disk_usage(out).free/1024**3,
                    guards_denied=replay.guard.denied, elapsed_s=perf_counter()-started,
                    cgroup_peak_mib=int((cgroup()/'memory.peak').read_text())/1024**2)
    cache.write_json(out / ('account-sample.json' if sample else 'account-checks.json'), snapshot)
    return snapshot
