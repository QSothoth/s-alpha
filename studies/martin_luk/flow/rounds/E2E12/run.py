"""Replay the eligible E2E12 entries on the sealed E8-c account configuration."""

from dataclasses import replace
import gzip
import os
from pathlib import Path
import shutil
from time import perf_counter

import numpy as np

from studies.martin_luk.flow.rounds.E2E2.diagnose import INDEX_FILES, market_inputs
from studies.martin_luk.flow.rounds.E2E2.gate import Gate
from studies.martin_luk.flow.rounds.E2E2.run import taste
from studies.martin_luk.flow.rounds.E2E5 import execution
from studies.martin_luk.flow.rounds.E2E5.attribution import attribution, segment_days
from studies.martin_luk.flow.rounds.E2E8.policy import ScaledPolicy
from studies.martin_luk.flow.rounds.E2E9.run import opening_policy_audit
from studies.martin_luk.flow.rounds.E2E11.measure import E9, archive, closed_returns, key
from studies.martin_luk.flow.rounds.E2E11.run import (
    ACCOUNTS, LEDGERS, MEASUREMENT, OUT as E11, archives, hard_lines, pair, states, supply_books,
)
from studies.trader_replication.contract import Manifest

from .preflight import BASE, E8, OUT, distance, ea, permitted, pools, prepare, qualified

REFERENCES = (
    ('L0', 'PF1', False, 'L0 给票和日期'),
    ('N1', 'PF1', False, 'N1 给票'),
    ('full', 'code', False, '撤 PF1'),
    ('full', 'CY1', False, 'CY1 跨年排序'),
    ('full', 'PF1', True, '次开成交'),
)


def cases(chosen):
    for seed in ea.SEEDS:
        for level in ea.LEVELS:
            for arm in chosen:
                yield arm, 'full', level, seed, 'PF1', False
                if seed == 0:
                    for pool, sort, delayed, _ in REFERENCES:
                        yield arm, pool, level, seed, sort, delayed


def filtered_book(book, counts, arm, delayed, close, low, opening, threshold):
    signals, totals = {}, {}
    for d, choices in book.items():
        row = {}
        for j, channel in choices.items():
            width = 0.
            if channel == 'A' and arm in ('N-tight', 'N-both'):
                if delayed and d+1 == len(close):
                    continue
                price = float(opening[d+1, j] if delayed else close[d, j])
                width = distance(price, float(low[d, j])) if price > 0 else 0.
            if permitted(arm, channel, width, threshold):
                row[j] = channel
        signals[d] = row
        a = sum(c == 'A' for c in row.values())
        totals[d] = dict(counts[d], a=a, b=len(row)-a)
    return signals, totals


def controls():
    old = archives(ea.reading(E11/MEASUREMENT))
    old.update((key(row), row) for row in ea.read_rows(E11/ACCOUNTS) if row['arm'] == BASE)
    assert len(old) == 32
    return old


def main():
    started = perf_counter()
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    assert shutil.disk_usage(OUT).free >= 3*1024**3
    assert not any((OUT/name).exists() for name in (ACCOUNTS, LEDGERS, 'manifest.json'))
    gate_path = OUT/'preflight.json'
    preflight = ea.reading(gate_path)
    assert preflight['chosen'] == qualified(preflight['counts'])
    seal = ea.reading(E8/'manifest.json')
    measurement = ea.reading(E11/MEASUREMENT)
    inputs = {**seal['inputs'], **ea.reading(E11/'manifest.json')['inputs'], **preflight['inputs']}
    assert all(ea.Q.sha(p) == digest for p, digest in inputs.items())
    assert ea.Q.sha(E11/MEASUREMENT) == ea.reading(E11/'manifest.json')['inputs'][str(E11/MEASUREMENT)]
    paths = (Path(__file__), gate_path, E11/MEASUREMENT, E11/'manifest.json', E9/'manifest.json',
             E8/'manifest.json', *(archive(directory, ACCOUNTS) for directory in (E8, E9, E11)),
             *INDEX_FILES.values())
    inputs.update({str(p): ea.Q.sha(p) for p in paths})
    fingerprint = ea.Q.digest(inputs)
    context, stages, panel, features, flags, original = prepare()
    ea.Q.OUT = OUT
    assert context['pins'] == seal['pins'] == preflight['pins'] == measurement['pins']
    assert {str(p): ea.Q.sha(p) for p in INDEX_FILES.values()} == original['benchmarks']
    _, below = market_inputs(context['days'])
    books = supply_books(context, stages, panel, features, original)
    preferences = ea.Preferences(context)
    ranks = dict(PF1=preferences.values[0], CY1=preferences.values[1])
    ranks['code'] = np.broadcast_to(np.float32(np.nan), ranks['PF1'].shape)
    spans = segment_days(context)
    _, (simulate, run_case) = execution.replay_functions()
    delayed_audit = opening_policy_audit()
    ea.SALE_REASONS |= execution.SALE_REASONS
    references = controls()
    main_rows, reproduced, filtered = {}, {}, {}
    previous_seed = None
    threshold = preflight['threshold']
    price_arrays = panel['close'], panel['low'], panel['open']

    def replay(arm, pool, level, seed, sort, delayed, book):
        policy = ScaledPolicy(context, flags, level)
        budget = Gate('R-idx', context['days'], below)
        case = dict(arm='E-a', fold='pooled', delayed=delayed, pool=pool, leverage=level, seed=seed)
        row, ledger = run_case(context, panel, features, *book, ranks[sort],
                               policy.binding(simulate, panel, features), case, mask, fingerprint, gate=budget)
        row.update(arm=arm, sort=sort, hard=hard_lines(row))
        ledger.update(arm=arm, sort=sort, gate=list(budget.trace.values()))
        manifest = Manifest.from_dict(row['manifest'])
        row['manifest'] = replace(manifest, tool='E2E12', pool=dict(manifest.pool, kind='hindsight')).to_dict()
        row['policy'] = (delayed_audit(policy, ledger, panel, context) if delayed
                         else policy.audit(ledger, panel, context))
        assert row['policy']['active_days'] == states(ledger['curve'], level)
        row['attribution'] = attribution(ledger, row, panel, context, spans)
        row['expectation'] = closed_returns(ledger, spans, context)
        if pool == 'full':
            row['taste'] = taste(ledger, features, context)
        for trade in ledger['trades']:
            assert permitted(arm, trade['channel'], distance(trade['fill'], trade['stop']), threshold)
        return row, ledger

    with ((OUT/ACCOUNTS).open('x', encoding='utf-8') as accounts,
          gzip.open(OUT/LEDGERS, 'xt', encoding='utf-8', compresslevel=3) as ledgers):
        for n, k in enumerate(cases(preflight['chosen']), 1):
            arm, pool, level, seed, sort, delayed = k
            if seed != previous_seed:
                mask = ea.mask_for(panel['close'].shape, seed)
                assert ea.mask_digest(mask) == original['masks'][str(seed)] == seal['masks'][str(seed)]
                previous_seed = seed
            ref = references[BASE, *k[1:]]
            if seed == 0 and pool == 'full' and sort == 'PF1' and not delayed and level not in reproduced:
                check, ledger = replay(BASE, pool, level, seed, sort, delayed, books[pool])
                assert check['ledger_sha256'] == ref['ledger_sha256']
                assert check['summary'] == ref['summary'] and check['expectation'] == ref['expectation']
                reproduced[level] = check['ledger_sha256']
            config = arm, pool, delayed
            if config not in filtered:
                filtered[config] = filtered_book(*books[pool], arm, delayed, *price_arrays, threshold)
            row, ledger = replay(*k, filtered[config])
            row['vs_base'] = pair(row, ref)
            if seed == 0:
                if pool == 'full' and sort == 'PF1' and not delayed:
                    main_rows[arm, level] = row
                else:
                    row['vs_main'] = pair(row, main_rows[arm, level])
            for field in ('stops', 'competition', 'attempts', 'proof_attempts'):
                ledger.pop(field, None)
            ea.dn.write_row(accounts, row)
            ea.dn.write_row(ledgers, ledger)
            print(f'{n} {k}: v4={row["summary"]["v4"]:.2f}, RSS={pools.peak_rss():.1f} MiB', flush=True)
    pools.DUMP(OUT/'manifest.json', dict(inputs=inputs, fingerprint=fingerprint, pins=context['pins'],
        masks=seal['masks'], chosen=preflight['chosen'], reproduced=reproduced, count=n,
        seconds=perf_counter()-started, peak_rss_mib=pools.peak_rss(),
        outputs={name: ea.Q.sha(OUT/name) for name in (ACCOUNTS, LEDGERS)}))


if __name__ == '__main__':
    main()
