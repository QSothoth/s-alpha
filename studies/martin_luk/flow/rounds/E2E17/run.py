"""Run the E2E16 gate and replay the registered E2E17 accounts."""

from contextlib import ExitStack
import gzip
import os
from pathlib import Path
import shutil
from time import perf_counter
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.E2E2.diagnose import INDEX_FILES, market_inputs
from studies.martin_luk.flow.rounds.E2E2.run import compare_rows, taste
from studies.martin_luk.flow.rounds.E2E5.attribution import attribution, segment_days
from studies.martin_luk.flow.rounds.E2E5.run import METRICS as STANDARD, hard_lines
from studies.martin_luk.flow.rounds.E2E5.signals import SALE_REASONS
from studies.martin_luk.flow.rounds.E2E8.measure import OUT as E8, ea, pools, prepare, states
from studies.martin_luk.flow.rounds.E2E11.measure import archive
from studies.martin_luk.flow.rounds.E2E11.run import supply_books
from studies.martin_luk.flow.rounds.LK1.likeness import metrics

from . import exposure
from .exposure import gate
from .policy import BASE, EXIT, RULES, Budget, Policy, due, replay_functions

ROOT = Path(__file__).resolve().parent
OUT = E8.with_name('e2e17')
ARMS = tuple(RULES)[1:]
ACCOUNTS, LEDGERS, PREFLIGHT = 'accounts.jsonl', 'ledgers.jsonl.gz', 'preflight.json'
METRICS = {
    **STANDARD,
    **{f'lk1/{k}': (lambda r, k=k: r['likeness'][k]) for k, *_ in metrics()},
    **{k: (lambda r, k=k: r['realized'][k]) for k in ('winner_active', 'winner_peak')},
    **{f'{y}/{k}': (lambda r, y=y, k=k: r['summary']['annual'][y]['parts'][k])
       for y in ea.YEARS for k in ('return', 'coverage', 'payoff', 'win', 'short')},
    **{k: (lambda r, k=k: r['trade_stats'][k]) for k in ('win_rate', 'mean_win', 'mean_loss', 'payoff')},
    'top3_share': lambda r: r['top3_share'],
    'max_daily': lambda r: r['max_daily'],
}


def key(row):
    return tuple(row[k] for k in ('arm', 'pool', 'leverage', 'seed', 'sort'))


def identity(row):
    return key(row)[1:]


def archive_rows():
    return {identity(r): r for r in ea.read_rows(archive(E8, ACCOUNTS)) if r['arm'] == BASE}


def paired(row, reference):
    pairs = compare_rows(row, reference, METRICS)
    assert all(p['kind'] == 'diagnostic' and p['delta'] is None for p in pairs.values())
    assert all(p['reasons'][0].startswith('candidate: fed hindsight') for p in pairs.values())
    return pairs


def cases(chosen):
    for seed in ea.SEEDS:
        for level in ea.LEVELS:
            scopes = [('full', 'PF1')]
            if seed == 0:
                scopes += [('L0', 'PF1'), ('N1', 'PF1'), ('full', 'code')]
            for pool, sort in scopes:
                for arm in ((BASE, *chosen) if seed == 0 else chosen):
                    yield arm, pool, level, seed, sort


def preflight(path, books, context, panel, dates, segments, original):
    source = exposure.first_half_supply(books['full'][0], context, dates, segments)
    assert source['count'] == 20 and source['segments'] == 28
    # Capacity and position management consume the same unmodified A/B book in all arms.
    supply = dict.fromkeys(RULES, source)
    chosen = [arm for arm in ARMS if supply[arm]['count'] >= source['count']]
    results = {}
    offset = context['di'][next(iter(dates))]
    for ledger in gate.accounts(E8.parent, 'e2e8', LEDGERS, [BASE]):
        k = identity(ledger)
        assert ledger['curve']['days'] == list(dates)
        assert ea.Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == original[k]['ledger_sha256']
        book = exposure.book_from(ledger, dates)
        results[f'{k[1]}/{k[2]}'] = {
            arm: gate.measure_gate(book, segments, exposure.frozen_changes(ledger, book, arm, panel, context, offset))
            for arm in ARMS
        }
    assert len(results) == 22
    pools.DUMP(path, dict(supply=supply, chosen=chosen, accounts=results))
    print(f'Preflight 20/28, 22 frozen accounts, eligible {chosen}', flush=True)
    return chosen


def audit_exits(ledger, arm, panel, context):
    target = RULES[arm][2]
    exits = 0
    for trade in ledger['trades']:
        if trade['why'] != EXIT:
            continue
        event = trade['executions'][-1]
        first, signal, exit_day = (context['di'][day] for day in (trade['entry'], event['signal_day'], trade['exit']))
        j = context['ci'][trade['code']]
        close, op, ema9 = (panel[k][:, j] for k in ('close', 'open', 'e9'))
        proved = exposure.proved_on(close, ema9, first, signal, trade['fill'], trade['stop'])
        assert due(signal-first+1, target, proved, float(close[signal]), trade['fill'])
        assert not any(e['action'] == 'add' for e in trade['executions'])
        assert exposure.first_open(op, signal, exit_day) == exit_day
        assert event['price'] == float(op[exit_day]) and event['action'] == EXIT
        exits += 1
    return exits


def frozen_books(dates, original):
    books = {}
    for ledger in gate.accounts(E8.parent, 'e2e8', LEDGERS, [BASE]):
        k = identity(ledger)
        assert ledger['sha256'] == original[k]['ledger_sha256']
        books[k] = exposure.book_from(ledger, dates)
    return books


def run(chosen, context, panel, features, flags, books, dates, segments, source, original, fingerprint):
    days = context['days']
    _, below = market_inputs(days)
    logits = ea.Preferences(context).values[0]
    ranks = {'PF1': logits, 'code': np.broadcast_to(np.float32(np.nan), logits.shape)}
    spans = segment_days(context)
    simulate, run_case = replay_functions()
    wanted = list(cases(chosen))
    frozen = frozen_books(dates, original)
    previous_seed = None
    with (ExitStack() as stack,
          patch.object(ea, 'SALE_REASONS', ea.SALE_REASONS | SALE_REASONS | {EXIT})):
        accounts = stack.enter_context((OUT/ACCOUNTS).open('x', encoding='utf-8'))
        ledgers = stack.enter_context(gzip.open(OUT/LEDGERS, 'xt', encoding='utf-8', compresslevel=3))
        for n, (arm, pool, level, seed, sort) in enumerate(wanted, 1):
            if seed != previous_seed:
                mask = ea.mask_for(panel['close'].shape, seed)
                mask_hash = ea.mask_digest(mask)
                assert mask_hash == source['masks'][str(seed)]
                previous_seed = seed
            k = pool, level, seed, sort
            ref = original[k]
            budget = Budget(days, below, arm)
            policy = Policy(context, flags, level, arm)
            case = dict(arm='E-a', fold='pooled', delayed=False, pool=pool, leverage=level, seed=seed)
            row, ledger = run_case(context, panel, features, *books[pool], ranks[sort],
                                   policy.binding(simulate, panel, features), case, mask, fingerprint, gate=budget)
            assert row['mask_sha256'] == ref['mask_sha256'] == mask_hash
            assert row['max_holdings'] <= budget.slots and row['max_daily'] <= budget.entries
            assert all(g['max_new'] == (2 if g['index_below'] == 2 else budget.entries)
                       for g in budget.trace.values())
            ledger.update(arm=arm, sort=sort, gate=list(budget.trace.values()))
            row.update(arm=arm, sort=sort, hard=hard_lines(row), policy=policy.audit(ledger, panel, context),
                       probe_exits=audit_exits(ledger, arm, panel, context))
            row['manifest'] = dict(row['manifest'], tool='E2E17', pool=dict(row['manifest']['pool'], kind='hindsight'))
            assert row['policy']['active_days'] == states(ledger['curve'], level)
            row['attribution'] = attribution(ledger, row, panel, context, spans)
            if pool == 'full':
                row['taste'] = taste(ledger, features, context)
            if k in frozen and arm != BASE:
                observed = exposure.book_from(ledger, dates)
                row['effects'] = gate.measure_gate(frozen[k], segments, exposure.observed_changes(frozen[k], observed))
            row['comparison'] = paired(row, ref)
            if arm == BASE:
                for field in ('ledger_sha256', 'summary', 'policy', 'likeness', 'capital', 'attribution', 'realized'):
                    assert row[field] == ref[field], (k, field)
            for field in ('stops', 'competition', 'attempts', 'proof_attempts'):
                ledger.pop(field, None)
            ea.dn.write_row(accounts, row)
            ea.dn.write_row(ledgers, ledger)
            print(f'{n}/{len(wanted)} {key(row)} v4={row["summary"]["v4"]:.2f} '
                  f'cuts={row["probe_exits"]} RSS={pools.peak_rss():.1f} MiB', flush=True)
    return len(wanted)


def main():
    started = perf_counter()
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    assert shutil.disk_usage(OUT).free >= 3*1024**3
    assert not any((OUT/p).exists() for p in (ACCOUNTS, LEDGERS, PREFLIGHT, 'manifest.json'))
    prereg = ROOT/'PREREG_CN.md'
    assert prereg.read_bytes() == (OUT/prereg.name).read_bytes()
    source = ea.reading(E8/'manifest.json')
    inputs = dict(source['inputs'])
    assert all(ea.Q.sha(path) == sha for path, sha in inputs.items())
    paths = (prereg, Path(__file__), ROOT/'policy.py', ROOT/'exposure.py', Path(gate.__file__),
             OUT.parent/'task-e2e17-likeness.md', *INDEX_FILES.values(), E8/'manifest.json',
             archive(E8, ACCOUNTS), archive(E8, LEDGERS))
    inputs.update({str(path): ea.Q.sha(path) for path in paths})
    original = archive_rows()
    assert len(original) == 28
    context, stages, panel, features, flags, settings = prepare()
    ea.Q.OUT = OUT
    assert context['pins'] == source['pins'] and settings['masks'] == source['masks']
    assert {str(p): ea.Q.sha(p) for p in INDEX_FILES.values()} == settings['benchmarks']
    books = supply_books(context, stages, panel, features, settings)
    start, end = (context['di'][d] for d in ea.PERIOD)
    dates = {day: i for i, day in enumerate(context['days'][start:end+1])}
    segments = exposure.segment_index(context, dates)
    chosen = preflight(OUT/PREFLIGHT, books, context, panel, dates, segments, original)
    fingerprint = ea.Q.digest(inputs)
    count = run(chosen, context, panel, features, flags, books, dates, segments, source, original, fingerprint)
    pools.DUMP(OUT/'manifest.json', dict(chosen=chosen, count=count, inputs=inputs, masks=source['masks'],
               pins=source['pins'], peak_rss_mib=pools.peak_rss(), seconds=perf_counter()-started,
               outputs={p: ea.Q.sha(OUT/p) for p in (ACCOUNTS, LEDGERS, PREFLIGHT)}))


if __name__ == '__main__':
    main()
