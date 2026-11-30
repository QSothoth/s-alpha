"""Replay gated E2E8 variants and preserve the paired contract results."""

import gzip
from itertools import product
import os
from pathlib import Path
import shutil

import numpy as np

from studies.martin_luk.flow.rounds.E2E2.diagnose import INDEX_FILES, market_inputs
from studies.martin_luk.flow.rounds.E2E2.gate import Gate
from studies.martin_luk.flow.rounds.E2E2.run import compare_rows, taste
from studies.martin_luk.flow.rounds.E2E5.attribution import attribution, segment_days
from studies.martin_luk.flow.rounds.E2E5.execution import replay_functions
from studies.martin_luk.flow.rounds.E2E5.run import METRICS, hard_lines
from studies.martin_luk.flow.rounds.E2E5.signals import SALE_REASONS
from studies.martin_luk.flow.rounds.E2E7.pool import build

from .measure import ANCHOR, BASE, CLEAN, OUT, PATHS, ROOT, archived, ea, pools, prepare, qualified, states
from .policy import ScaledPolicy

DUMP, key, read_rows = pools.DUMP, pools.key, pools.read_rows
LEVELS, SEEDS, YEARS = ea.LEVELS, ea.SEEDS, ea.YEARS
TASK = OUT.parent/'task-e2e8-combo.md'
OUTPUTS = ('accounts.jsonl', 'ledgers.jsonl.gz', 'controls.jsonl')


def cases(chosen):
    for pool in ('full', 'L0', 'N1'):
        for seed, level in product(SEEDS if pool == 'full' else (0,), LEVELS):
            for sort in ('PF1', 'code') if pool == 'full' and seed == 0 else ('PF1',):
                for arm in chosen:
                    yield arm, pool, level, seed, sort


def with_hindsight(row):
    return dict(row['manifest'], pool=dict(row['manifest']['pool'], kind='hindsight'))


def load_controls():
    controls = {key(row): row for arm in (BASE, CLEAN)
                for row in read_rows(archived(arm, 'accounts.jsonl')) if row['arm'] == arm}
    e5 = OUT.with_name('e2e5')
    e5_seal = ea.reading(e5/'manifest.json')
    assert ea.Q.sha(e5/'accounts.jsonl') == e5_seal['outputs']['accounts.jsonl']
    historical = {}
    for row in read_rows(e5/'accounts.jsonl'):
        row['sort'] = 'PF1'
        if row['arm'] == 'T-D':
            historical[key(row)] = row
        if row['arm'] == BASE:
            control = controls[key(row)]
            assert row['ledger_sha256'] == control['ledger_sha256'] and row['summary'] == control['summary']
            control['attribution'] = row['attribution']
    for level in LEVELS:
        control = controls[BASE, 'L0', level, 0, 'PF1']
        controls[CLEAN, 'L0', level, 0, 'PF1'] = dict(control, arm=CLEAN)
    assert len(controls) == 56
    return controls, historical


def run_accounts(seal, context, stages, panel, features, flags, original):
    days = context['days']
    _, below = market_inputs(days)
    dates = range(context['di'][ea.PERIOD[0]], context['di'][ea.PERIOD[1]]+1)
    hints, roster = ea.scope(context)
    raw, *_ = build(panel, features, context, stages, dates, original['limits'])
    books = {arm: raw[arm] for arm in (BASE, CLEAN)}
    del raw
    previous = ea.reading(PATHS[CLEAN]/'preflight.json')
    assert all({days[d]: value for d, value in book.counts.items()} == previous['daily'][arm]
               for arm, book in books.items())
    hints_book = ea.build_book(panel, features, stages, context['regime_cache'], dates,
                               original['limits'], hints=hints)
    clean_names = books[CLEAN].restrict(roster, np.broadcast_to(True, panel['close'].shape))
    base_names = books[BASE].restrict(roster, features.tv20 >= 100_000_000)
    supply = {'full': {arm: (book.signals, book.counts) for arm, book in books.items()},
              'N1': {BASE: (base_names.signals, base_names.counts),
                     CLEAN: (clean_names.signals, clean_names.counts)},
              'L0': dict.fromkeys((BASE, CLEAN), hints_book)}
    logits = ea.Preferences(context).values[0]
    ranks = {'PF1': logits, 'code': np.broadcast_to(np.float32(np.nan), logits.shape)}
    spans = segment_days(context)
    controls, historical = load_controls()
    fingerprint = seal['fingerprint']
    (control_sim, control_run), (candidate_sim, candidate_run) = replay_functions()
    checked, fixed_checks = set(), 0
    ea.SALE_REASONS = ea.SALE_REASONS | SALE_REASONS
    trial_cases = list(cases(seal['chosen']))
    mask, previous_seed = None, None

    def account(arm, pool, level, seed, sort, policy):
        watch = ANCHOR.get(arm, arm)
        book, counts = supply[pool][watch]
        gate = Gate(BASE, days, below)
        case = dict(arm='E-a', fold='pooled', delayed=False, pool=pool, leverage=level, seed=seed)
        simulate = policy.binding(candidate_sim, panel, features) if policy else control_sim
        runner = candidate_run if policy else control_run
        row, ledger = runner(context, panel, features, book, counts, ranks[sort],
                             simulate, case, mask, fingerprint, gate=gate)
        row.update(arm=arm, sort=sort, hard=hard_lines(row))
        ledger.update(arm=arm, sort=sort, gate=list(gate.trace.values()))
        row['manifest'] = dict(with_hindsight(row), tool='E2E8')
        row['attribution'] = attribution(ledger, row, panel, context, spans)
        if pool == 'full':
            row['taste'] = taste(ledger, features, context)
        for field in ('stops', 'competition', 'attempts', 'proof_attempts'):
            ledger.pop(field, None)
        return row, ledger

    with ((OUT/OUTPUTS[0]).open('x', encoding='utf-8') as accounts,
          gzip.open(OUT/OUTPUTS[1], 'xt', encoding='utf-8', compresslevel=3) as ledgers,
          (OUT/OUTPUTS[2]).open('x', encoding='utf-8') as baseline):
        for count, (arm, pool, level, seed, sort) in enumerate(trial_cases, 1):
            if seed != previous_seed:
                mask = ea.mask_for(panel['close'].shape, seed)
                previous_seed = seed
            mask_hash = ea.mask_digest(mask)
            assert mask_hash == original['masks'][str(seed)]
            references = (BASE, CLEAN)
            for ref in references:
                k = ref, pool, level, seed, sort
                archived_row = controls[k]
                assert archived_row['mask_sha256'] == mask_hash
                if k in checked:
                    continue
                if seed == 0:
                    replayed, _ = account(ref, pool, level, seed, sort, None)
                    assert replayed['ledger_sha256'] == archived_row['ledger_sha256'], k
                    assert replayed['summary'] == archived_row['summary'], k
                    if 'attribution' in archived_row:
                        assert replayed['attribution'] == archived_row['attribution'], k
                    else:
                        archived_row['attribution'] = replayed['attribution']
                checked.add(k)
                ea.dn.write_row(baseline, archived_row)
            policy = ScaledPolicy(context, flags, level)
            row, ledger = account(arm, pool, level, seed, sort, policy)
            row['policy'] = policy.audit(ledger, panel, context)
            assert row['policy']['active_days'] == states(ledger['curve'], level)
            row['pairs'] = {ref: compare_rows(row, controls[ref, pool, level, seed, sort], METRICS)
                            for ref in references}
            if arm == 'E8-c' and level == 'L2.8' and sort == 'PF1':
                same = historical['T-D', pool, level, seed, sort]
                assert same['ledger_sha256'] == row['ledger_sha256'] and same['policy'] == row['policy']
                fixed_checks += 1
            if not row['policy']['active_days']:
                assert row['ledger_sha256'] == controls[ANCHOR[arm], pool, level, seed, sort]['ledger_sha256']
            ea.dn.write_row(accounts, row)
            ea.dn.write_row(ledgers, ledger)
            print(f'{count}/{len(trial_cases)} {arm} {pool} {level} {seed} {sort} '
                  f'v4={row["summary"]["v4"]:.2f} D={len(row["policy"]["active_days"])} '
                  f'RSS={pools.peak_rss():.1f} MiB', flush=True)
    return dict(count=len(trial_cases), controls=len(checked), e2e5_l28=fixed_checks)


def main():
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    assert shutil.disk_usage(OUT).free >= 3*1024**3
    assert not any((OUT/name).exists() for name in (*OUTPUTS, 'manifest.json'))
    preflight = OUT/'preflight.json'
    seal = ea.reading(preflight)
    assert seal['chosen'] == qualified(seal['exposures'])
    assert 'E8-b' not in seal['chosen'], 'The frozen E8-b gate must be closed for the D-only replay.'
    assert all(ea.Q.sha(p) == digest for p, digest in seal['inputs'].items())
    context, stages, panel, features, flags, original = prepare()
    assert original['pins'] == seal['pins']
    assert {str(p): ea.Q.sha(p) for p in INDEX_FILES.values()} == original['benchmarks']
    previous = ea.reading(PATHS[CLEAN]/'manifest.json')
    assert original['masks'] == previous['masks']
    e5 = OUT.with_name('e2e5')
    inputs = [Path(__file__), TASK, preflight, e5/'accounts.jsonl', e5/'manifest.json',
              PATHS[CLEAN]/'preflight.json', PATHS[CLEAN]/'manifest.json',
              PATHS[BASE]/'manifest.json', ea.OUT/'manifest.json', *INDEX_FILES.values()]
    inherited = {**original['sources'], **previous['inputs']}
    sources = [p for p in inherited if p.endswith(('.py', '.npy'))]
    execution = Path(ea.system.__file__).parents[1]/'martin_luk'/'flow'/'rounds'/'E2E5'
    inputs.extend(sorted(execution.glob('*.py')))
    hashes = {str(p): ea.Q.sha(p) for p in inputs}
    hashes.update({p: ea.Q.sha(p) for p in sources})
    assert all(hashes[p] == digest for p, digest in inherited.items() if p in hashes)
    manifest = dict(seal, masks=original['masks'], fingerprint=ea.Q.digest(hashes))
    counts = run_accounts(manifest, context, stages, panel, features, flags, original)
    manifest.update(counts, inputs={**seal['inputs'], **hashes}, peak_rss_mib=pools.peak_rss(),
                    outputs={name: ea.Q.sha(OUT/name) for name in OUTPUTS})
    DUMP(OUT/'manifest.json', manifest)


if __name__ == '__main__':
    main()
