"""Replay four fixed leverage tiers and their sealed E8-c timing references."""

from collections import Counter
from dataclasses import replace
import gzip
from itertools import product
from math import isfinite
from pathlib import Path
from time import perf_counter

import numpy as np

from studies.martin_luk.flow.rounds.E2E2.diagnose import INDEX_FILES, market_inputs
from studies.martin_luk.flow.rounds.E2E2.gate import Gate
from studies.martin_luk.flow.rounds.E2E2.run import taste
from studies.martin_luk.flow.rounds.E2E5 import execution
from studies.martin_luk.flow.rounds.E2E5.attribution import attribution, segment_days
from studies.martin_luk.flow.rounds.E2E8.policy import ScaledPolicy
from studies.martin_luk.flow.rounds.E2E9.run import opening_policy_audit
from studies.martin_luk.flow.rounds.E2E11.measure import E9, closed_returns, key
from studies.martin_luk.flow.rounds.E2E11.run import hard_lines, pair, states
from studies.trader_replication.contract import Manifest, Timing

from .preflight import (
    ACCOUNTS, BASE, E8, LEDGERS, LEVELS, OUT, PRIOR, ROOT, archive, ea, pools, prepare,
    prior, require_systemd_limits, supply,
)

E13 = E8.with_name('e2e13')
VARIANTS = ((BASE, False), (BASE, True), (PRIOR, False))
OUTPUTS = (ACCOUNTS, LEDGERS, 'comparisons.jsonl')
PREFLIGHT = OUT/'preflight.json'


def cases():
    for seed, level, (arm, delayed) in product(ea.SEEDS, LEVELS, VARIANTS):
        yield arm, 'full', level, seed, 'PF1', delayed
        if seed == 0:
            yield arm, 'full', level, seed, 'code', delayed


def read_archives():
    for directory, delayed in ((E8, False), (E9, True)):
        path = archive(directory, ACCOUNTS)
        rows = {key(r): r for r in ea.read_rows(path)
                if r['pool'] == 'full' and r['arm'] == BASE and r['delayed'] == delayed
                and r['leverage'] in LEVELS}
        assert len(rows) == (2 if delayed else 24)
        for ledger in ea.read_rows(archive(directory, LEDGERS)):
            row = rows.pop(key(ledger), None)
            if row is None:
                continue
            assert ea.Q.digest([ledger['trades'], ledger['curve']]) == row['ledger_sha256'] == ledger['sha256']
            yield row, ledger, directory.name
        assert not rows


def audit_prices(ledger, panel, context):
    result = Counter()
    bounds_fail = []
    di, ci = context['di'], context['ci']
    for trade in ledger['trades']:
        d, j = di[trade['entry']], ci[trade['code']]
        assert trade['signal_day'] == trade['entry']
        assert trade['stop'] == float(panel['low'][d-1, j]) < trade['fill']
        for event in trade['executions']:
            action = event['action']
            k, price = di[event['time']], event['price']
            if action == 'end':
                result['terminal_mark'] += 1
                assert event['time'] == ea.PERIOD[1]
                continue
            result['executable_events'] += 1
            low, high = (float(panel[name][k, j]) for name in ('low', 'high'))
            if not (isfinite(low) and 0 < low <= price <= high < float('inf')):
                bounds_fail.append(dict(code=trade['code'], entry=trade['entry'], action=action,
                                        day=event['time'], price=price, low=low if isfinite(low) else None,
                                        high=high if isfinite(high) else None))
            if action != 'entry':
                assert k > d
            if action == 'add':
                assert d < di[event['proof_day']] < k
    return dict(result, outside_bar=bounds_fail)


def comparisons(rows):
    for level, seed in product(LEVELS, ea.SEEDS):
        for arm, delayed in ((BASE, False), (BASE, True)):
            left, right = (PRIOR, 'full', level, seed, 'PF1', False), (arm, 'full', level, seed, 'PF1', delayed)
            yield dict(candidate=left, reference=right, metrics=pair(rows[left], rows[right]))
    for level, (arm, delayed) in product(LEVELS, VARIANTS):
        left, right = (arm, 'full', level, 0, 'code', delayed), (arm, 'full', level, 0, 'PF1', delayed)
        yield dict(candidate=left, reference=right, metrics=pair(rows[left], rows[right]))


def main():
    started = perf_counter()
    require_systemd_limits()
    assert not any((OUT/name).exists() for name in (*OUTPUTS, 'manifest.json'))
    gate_result = ea.reading(PREFLIGHT)
    assert gate_result['pass_gate']
    prior_accounts = archive(E13, ACCOUNTS)
    sealed_prior = {key(r): r for r in ea.read_rows(prior_accounts) if r['arm'] == PRIOR}
    assert len(sealed_prior) == 2
    seal = ea.reading(E8/'manifest.json')
    paths = (Path(__file__), PREFLIGHT, E9/'manifest.json', E13/'manifest.json', prior_accounts, *INDEX_FILES.values(),
             *(directory/name for directory in (E8, E9) for name in (ACCOUNTS, LEDGERS)))
    inputs = {**seal['inputs'], **gate_result['inputs']}
    assert all(ea.Q.sha(p) == digest for p, digest in inputs.items())
    inputs.update({str(p): ea.Q.sha(p) for p in paths})
    fingerprint = ea.Q.digest(inputs)
    context, stages, panel, features, flags, original = prepare()
    ea.Q.OUT = OUT
    assert context['pins'] == seal['pins'] == gate_result['pins']
    assert {str(p): ea.Q.sha(p) for p in INDEX_FILES.values()} == original['benchmarks']
    _, below = market_inputs(context['days'])
    _, book, resting = supply(context, stages, panel, features, original)
    regular = book.signals, book.counts
    logits = ea.Preferences(context).values[0]
    ranks = {'PF1': logits, 'code': np.broadcast_to(np.float32(np.nan), logits.shape)}
    spans = segment_days(context)
    _, standard = execution.replay_functions()
    prior_replay = prior.replay_functions()
    delayed_audit = opening_policy_audit()
    ea.SALE_REASONS |= execution.SALE_REASONS | {prior.WEAK_EXIT}
    prior_timing = Timing(paths=(Timing('prior_close', 'prior_close', 'open'),
                                 Timing('prior_close', 'prior_close', 'intraday'),
                                 Timing('close', 'prior_close', 'next_open')))
    rows, reproduced = {}, {}
    previous_seed = None

    with ((OUT/ACCOUNTS).open('x', encoding='utf-8') as accounts,
          gzip.open(OUT/LEDGERS, 'xt', encoding='utf-8', compresslevel=3) as ledgers):
        def save(row, ledger, source):
            k = key(row)
            assert k not in rows and k == key(ledger)
            assert ea.PERIOD == (ledger['curve']['days'][0], ledger['curve']['days'][-1])
            assert row['mask_sha256'] == seal['masks'][str(row['seed'])]
            row['source'] = source
            row['expectation'] = closed_returns(ledger, spans, context)
            rows[k] = row
            for name in ('stops', 'competition', 'attempts', 'proof_attempts'):
                ledger.pop(name, None)
            ea.dn.write_row(accounts, row)
            ea.dn.write_row(ledgers, ledger)

        for row, ledger, source in read_archives():
            save(row, ledger, source)
        print(f'Reused {len(rows)} sealed references.', flush=True)
        planned = tuple(cases())
        for k in planned:
            if k in rows:
                continue
            arm, pool, level, seed, sort, delayed = k
            if seed != previous_seed:
                mask = ea.mask_for(panel['close'].shape, seed)
                assert ea.mask_digest(mask) == seal['masks'][str(seed)] == original['masks'][str(seed)]
                previous_seed = seed
            simulate, run_case = prior_replay if arm == PRIOR else standard
            policy = (prior.PriorPolicy if arm == PRIOR else ScaledPolicy)(context, flags, level)
            signals, counts = resting if arm == PRIOR else regular
            budget = Gate('R-idx', context['days'], below)
            case = dict(arm='E-a', fold='pooled', delayed=delayed, pool=pool, leverage=level, seed=seed)
            row, ledger = run_case(context, panel, features, signals, counts, ranks[sort],
                                   policy.binding(simulate, panel, features), case, mask, fingerprint, gate=budget)
            row.update(arm=arm, sort=sort, hard=hard_lines(row))
            ledger.update(arm=arm, sort=sort, gate=list(budget.trace.values()))
            manifest = Manifest.from_dict(row['manifest'])
            row['manifest'] = replace(manifest, tool='E2E19', pool=dict(manifest.pool, kind='hindsight'),
                                      timing=prior_timing if arm == PRIOR else manifest.timing).to_dict()
            row['policy'] = (delayed_audit(policy, ledger, panel, context) if delayed
                             else policy.audit(ledger, panel, context))
            assert row['policy']['active_days'] == states(ledger['curve'], level)
            row['attribution'] = attribution(ledger, row, panel, context, spans)
            row['taste'] = taste(ledger, features, context)
            if arm == PRIOR:
                row['prior_fills'] = prior.audit_fills(ledger, panel, features, context, signals)
                row['price_audit'] = audit_prices(ledger, panel, context)
                if k in sealed_prior:
                    archived = sealed_prior[k]
                    assert all(row[name] == archived[name] for name in ('ledger_sha256', 'summary', 'prior_fills'))
                    reproduced[level] = row['ledger_sha256']
            save(row, ledger, 'e2e19')
            print(f'{len(rows)}/{len(planned)} {k}: v4={row["summary"]["v4"]:.2f}, RSS={pools.peak_rss():.1f} MiB',
                  flush=True)
    assert rows.keys() == set(planned) and reproduced.keys() == set(ea.LEVELS)
    with (OUT/'comparisons.jsonl').open('x', encoding='utf-8') as stream:
        for comparison in comparisons(rows):
            ea.dn.write_row(stream, comparison)
    pools.DUMP(OUT/'manifest.json', dict(inputs=inputs, fingerprint=fingerprint, pins=context['pins'],
        masks=seal['masks'], count=len(rows), sources=dict(Counter(row['source'] for row in rows.values())),
        reproduced=reproduced, seconds=perf_counter()-started, peak_rss_mib=pools.peak_rss(),
        outputs={name: ea.Q.sha(OUT/name) for name in OUTPUTS}))


if __name__ == '__main__':
    main()
