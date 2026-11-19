"""Read the frozen E8-c trace and recover H-a's missing admission trace."""

import csv
import gzip
from itertools import groupby
from pathlib import Path
from unittest.mock import patch

from studies.martin_luk.flow.rounds.E2E2.diagnose import market_inputs
from studies.martin_luk.flow.rounds.E2E5.signals import SALE_REASONS
from studies.martin_luk.flow.rounds.E2E8.measure import OUT as E8, ea, pools, prepare
from studies.martin_luk.flow.rounds.E2E9.diagnostics import admission
from studies.martin_luk.flow.rounds.E2E11.run import supply_books
from studies.martin_luk.flow.rounds.E2E17 import policy

E9 = E8.with_name('e2e9')
H = E8.with_name('e2e17')
OUT = E8.with_name('fn1')
LEDGERS = 'ledgers.jsonl.gz'
ACCOUNTS = 'accounts.jsonl'
REJECTIONS = 'rejections.csv.gz'
WANTED = {(level, seed) for level in ea.LEVELS for seed in ea.SEEDS}


def identity(row):
    return row['leverage'], int(row['seed'])


def wanted(row, arm):
    return row['arm'] == arm and row['pool'] == 'full' and row['sort'] == 'PF1' and not row['delayed']


def seal(directory, *names):
    manifest = ea.reading(directory/'manifest.json')
    for name in names:
        path = directory/name
        assert ea.Q.sha(path) == manifest['outputs'][name], path
    return manifest


def sealed_accounts(directory, arm):
    return {identity(row): row for row in ea.read_rows(directory/ACCOUNTS) if wanted(row, arm)}


def verify(ledger, account):
    digest = ea.Q.digest([ledger['trades'], ledger['curve']])
    assert digest == ledger['sha256'] == account['ledger_sha256'], identity(ledger)


def e8_accounts():
    reference = sealed_accounts(E8, 'E8-c')
    seen = set()
    for book in ea.read_rows(E8/LEDGERS):
        if wanted(book, 'E8-c'):
            k = identity(book)
            assert k not in seen
            seen.add(k)
            verify(book, reference[k])
            yield book, reference[k]
    assert seen == reference.keys() == WANTED


def e8_trace(rows):
    for row in rows:
        if row['rank']:
            row.update(rank=int(row['rank']), positions=int(row['positions']),
                       new_all=int(row['earlier_fills']), equity=float(row['equity']), gross=float(row['gross']))
        else:
            row['rank'] = None
        yield row


def h_trace(attempts, ledger, context):
    gate = {row['day']: row for row in ledger['gate']}
    initial = None
    for a in attempts:
        day = a['day']
        if initial is None or day != initial['day']:
            initial = a
        cap = gate[day]
        # E2E9's legacy rank calculation uses the E8-c capacity of 15.
        # Translate H-a's occupancy to that capacity while preserving available slots.
        first = dict(initial, positions=initial['positions']+15-policy.RULES['H-a'][0])
        cause, raw = admission(a, first, cap, float(ledger['leverage'][1:]), a['new_all'])
        yield dict(day=day, code=a['code'], channel=a['kind'], raw=raw, cause=cause,
                   engine_reason=a['reason'], rank=a['priority'][0], positions=a['positions'],
                   new_all=a['new_all'], equity=a['equity'], gross=a['gross'],
                   gross_cap=cap['max_gross'], daily_cap=cap['max_new'], rooms=a.get('rooms'))


def load():
    manifests = {
        'e2e8': seal(E8, ACCOUNTS, LEDGERS),
        'e2e9': seal(E9, ACCOUNTS, LEDGERS, REJECTIONS),
        'e2e17': seal(H, ACCOUNTS, LEDGERS),
    }
    source = manifests['e2e8']
    assert all(m['pins'] == source['pins'] and m['masks'] == source['masks'] for m in manifests.values())
    context, stages, panel, features, flags, settings = prepare()
    assert context['pins'] == source['pins'] and settings['masks'] == source['masks']
    assert context['days'][-1] == ea.PERIOD[-1] == '2025-12-31'
    supply = supply_books(context, stages, panel, features, settings)['full']
    return manifests, context, panel, features, flags, supply


def accounts(manifests, context, panel, features, flags, supply, logits):
    source = manifests['e2e8']
    # The frozen E2E9 trace is in seed/level order, matching its own ledger stream.
    original = {identity(ledger): (ledger['sha256'], ea.Q.digest([ledger[k] for k in ('entries', 'gate', 'margin')]))
                for ledger, _ in e8_accounts()}
    e9_rows = {identity(row): row for row in ea.read_rows(E9/ACCOUNTS)
               if wanted(row, 'E8-c') and identity(row) in WANTED}
    seen = set()
    with gzip.open(E9/REJECTIONS, 'rt', newline='', encoding='utf-8') as stream:
        traces = groupby(csv.DictReader(stream), identity)
        for ledger in ea.read_rows(E9/LEDGERS):
            if not wanted(ledger, 'E8-c') or identity(ledger) not in WANTED:
                continue
            k = identity(ledger)
            trace_key, rows = next(traces)
            assert k == trace_key and k not in seen
            seen.add(k)
            verify(ledger, e9_rows[k])
            digest, checks = original[k]
            assert ledger['sha256'] == digest and e9_rows[k]['archived']
            assert ea.Q.digest([ledger[f] for f in ('entries', 'gate', 'margin')]) == checks
            yield ledger, e9_rows[k], e8_trace(rows), 'sealed E2E9'
        assert next(traces, None) is None and seen == WANTED

    _, below = market_inputs(context['days'])
    simulate, run_case = policy.replay_functions()
    reference = sealed_accounts(H, 'H-a')
    seen.clear()
    with patch.object(ea, 'SALE_REASONS', ea.SALE_REASONS | SALE_REASONS | {policy.EXIT}):
        for old in ea.read_rows(H/LEDGERS):
            if not wanted(old, 'H-a'):
                continue
            k = identity(old)
            assert k not in seen
            seen.add(k)
            level, seed = k
            ref = reference[k]
            verify(old, ref)
            mask = ea.mask_for(panel['close'].shape, seed)
            mask_hash = ea.mask_digest(mask)
            assert mask_hash == source['masks'][str(seed)] == ref['mask_sha256']
            budget = policy.Budget(context['days'], below, 'H-a')
            play = policy.Policy(context, flags, level, 'H-a').binding(simulate, panel, features)
            trace = {}

            def record(*args, **kwargs):
                result = play(*args, **kwargs)
                trace.update(kwargs['track'])
                return result

            case = dict(arm='E-a', pool='full', fold='pooled', delayed=False, leverage=level, seed=seed)
            row, ledger = run_case(context, panel, features, *supply, logits, record, case, mask,
                                   ref['manifest']['code'], gate=budget)
            ledger.update(arm='H-a', sort='PF1', gate=list(budget.trace.values()))
            for name in ('trades', 'curve', 'entries', 'gate', 'margin', 'sha256'):
                assert ledger[name] == old[name], (k, name)
            for name in ('settings', 'mask_sha256', 'ledger_sha256', 'reject', 'signal_count'):
                assert ea.Q.digest(row[name]) == ea.Q.digest(ref[name]), (k, name)
            yield ledger, ref, h_trace(trace['entry_attempts'], ledger, context), 'exact H-a replay'
    assert seen == reference.keys() == WANTED
