"""Run the registered resting-stop replay against the sealed E8-c accounts."""

from collections import Counter
from dataclasses import replace
import gzip
from pathlib import Path
import os
import shutil
from time import perf_counter
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.AD1.engine import substitute
from studies.martin_luk.flow.rounds.E2E2 import gate
from studies.martin_luk.flow.rounds.E2E2.diagnose import INDEX_FILES, market_inputs
from studies.martin_luk.flow.rounds.E2E2.run import compare_rows, taste
from studies.martin_luk.flow.rounds.E2E5 import execution
from studies.martin_luk.flow.rounds.E2E5.attribution import attribution, segment_days
from studies.martin_luk.flow.rounds.E2E5.run import METRICS as STANDARD, hard_lines
from studies.martin_luk.flow.rounds.E2E6.pool import Book
from studies.martin_luk.flow.rounds.E2E8.measure import states
from studies.martin_luk.flow.rounds.E2E8.policy import ScaledPolicy
from studies.martin_luk.flow.rounds.E2E9.run import opening_policy_audit
from studies.trader_replication.contract import Manifest, Timing

from .measure import BASE, E8, E9, MIN_SEGMENTS, OUT, ROOT, closed_returns, ea, key, pools, prepare, stop_hit

ARM = 'K-rest'
ACCOUNTS, LEDGERS, MEASUREMENT = 'accounts.jsonl', 'ledgers.jsonl.gz', 'measurement.json'
METRICS = {**STANDARD, **{f'expectation_{k}': (lambda r, k=k: r['expectation']['all'][k])
                          for k in ('equal', 'entry_weight', 'deployed_weight', 'loss')}}


def transform(source):
    source = execution.transform(source)
    return substitute(source, "return q.stop0 if daily_long == 'structure' else -np.inf",
                      "return q.stop0 if daily_long == 'structure' or d > q.d0 else -np.inf")


def replay_functions():
    with patch.object(gate, 'transform', transform):
        simulate, run_case = gate.replay_functions()
    order_hook = gate.adapt(ea.orders, [
        ('supply, details):', 'supply, details, *, gate):'),
        ('min(5, 15-len(positions))', 'min(gate.daily_limit(d), 15-len(positions))'),
        ("            if channel == 'B':\n"
         "                stop = min(stop, float(close[signal, j])-1.5*float(features.atr[signal-1, j]))\n"
         "            elif arm == 'E-b':", "            if arm == 'E-b':"),
    ])
    audit_hook = gate.adapt(ea.check_ledger, [
        ("        if t['channel'] == 'B':\n"
         "            assert case['arm'] != 'E-c'\n"
         "            stop = min(stop, float(panel['close'][i, j])-1.5*float(features.atr[i-1, j]))\n"
         "        elif case['arm'] == 'E-b':", "        if case['arm'] == 'E-b':"),
    ])
    run_case.__globals__.update(orders=order_hook, check_ledger=audit_hook)
    return simulate, run_case


def audit_stops(ledger, panel, context):
    di, ci = (context[k] for k in ('di', 'ci'))
    exits = Counter()
    for trade in ledger['trades']:
        i, d, end = (di[trade[k]] for k in ('signal_day', 'entry', 'exit'))
        j = ci[trade['code']]
        assert float(panel['low'][i, j]) == trade['stop']
        hit = stop_hit(panel, j, d+1, end, trade['stop'])
        reason = trade['why']
        if reason in ('gap_stop', 'stop'):
            assert hit and hit == (end, trade['executions'][-1]['price'], reason == 'gap_stop')
            exits[reason] += 1
        elif hit:
            # A scheduled exit or liquidation can close the position at the open first.
            final = trade['executions'][-1]
            assert reason != 'end' and hit[0] == end and float(panel['open'][end, j]) == final['price']
    return dict(exits)


def supply_books(context, stages, panel, features, original):
    dates = range(context['di'][ea.PERIOD[0]], context['di'][ea.PERIOD[1]]+1)
    hints, roster = ea.scope(context)
    full = Book({}, {}, {})
    for d in dates:
        f = features.eligible(panel, context['regime_cache'], stages.market, d, original['limits'])
        full.add(d, f['watch'], f)
    names = full.restrict(roster, features.tv20 >= 100_000_000)
    hinted = ea.build_book(panel, features, stages, context['regime_cache'], dates, original['limits'], hints=hints)
    assert {context['days'][d]: v for d, v in full.counts.items()} == ea.reading(
        E8.with_name('e2e7')/'preflight.json')['daily']['R-idx']
    return {'full': (full.signals, full.counts), 'N1': (names.signals, names.counts), 'L0': hinted}


def archives(measurement):
    rows = {key(row): row for row in ea.read_rows(E8/ACCOUNTS) if row['arm'] == BASE}
    rows.update((key(row), row) for row in ea.read_rows(E9/ACCOUNTS)
                if row['leverage'] in ea.LEVELS and row['delayed'])
    assert len(rows) == 30
    for stats in measurement['accounts']:
        row = rows[BASE, 'full', stats['leverage'], stats['seed'], 'PF1', False]
        row['expectation'] = stats['expectation']
    return rows


def cases():
    for seed in ea.SEEDS:
        for level in ea.LEVELS:
            yield ARM, 'full', level, seed, 'PF1', False
            if seed == 0:
                yield ARM, 'L0', level, seed, 'PF1', False
                yield ARM, 'N1', level, seed, 'PF1', False
                yield ARM, 'full', level, seed, 'code', False
                yield ARM, 'full', level, seed, 'PF1', True
                yield BASE, 'full', level, seed, 'CY1', False
                yield ARM, 'full', level, seed, 'CY1', False


def pair(candidate, reference):
    metrics = METRICS if 'expectation' in reference else STANDARD
    result = compare_rows(candidate, reference, metrics)
    assert all(v['kind'] == 'diagnostic' and v['delta'] is None for v in result.values())
    return result


def main():
    started = perf_counter()
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    assert shutil.disk_usage(OUT).free >= 3*1024**3
    assert not any((OUT/name).exists() for name in (ACCOUNTS, LEDGERS, 'manifest.json'))
    prereg = ROOT/'PREREG_CN.md'
    assert prereg.read_bytes() == (OUT/prereg.name).read_bytes()
    measurement = ea.reading(OUT/MEASUREMENT)
    assert all(ea.Q.sha(p) == v for p, v in measurement['inputs'].items())
    assert ea.Q.sha(OUT/'losses.csv.gz') == measurement['losses_sha256']
    assert measurement['orders']['early'] < MIN_SEGMENTS
    seal = ea.reading(E8/'manifest.json')
    pins = {**seal['inputs'], **measurement['inputs']}
    paths = [prereg, Path(__file__), OUT/MEASUREMENT, OUT/'losses.csv.gz',
             E8.with_name('e2e7')/'preflight.json', *INDEX_FILES.values()]
    pins.update({str(p): ea.Q.sha(p) for p in paths})
    fingerprint = ea.Q.digest(pins)
    context, stages, panel, features, flags, original = prepare()
    ea.Q.OUT = OUT
    assert seal['pins'] == measurement['pins'] == context['pins']
    assert {str(p): ea.Q.sha(p) for p in INDEX_FILES.values()} == original['benchmarks']
    _, below = market_inputs(context['days'])
    books = supply_books(context, stages, panel, features, original)
    prefs = ea.Preferences(context)
    ranks = dict(PF1=prefs.values[0], CY1=prefs.values[1])
    ranks['code'] = np.broadcast_to(np.float32(np.nan), ranks['PF1'].shape)
    anchors = segment_days(context)
    _, base_replay = execution.replay_functions()
    resting_replay = replay_functions()
    delayed_audit = opening_policy_audit()
    ea.SALE_REASONS |= execution.SALE_REASONS
    old = archives(measurement)
    rows = {}
    previous_seed = None
    with ((OUT/ACCOUNTS).open('x', encoding='utf-8') as accounts,
          gzip.open(OUT/LEDGERS, 'xt', encoding='utf-8', compresslevel=3) as ledgers):
        for index, k in enumerate(cases(), 1):
            arm, pool, level, seed, sort, delayed = k
            if seed != previous_seed:
                mask = ea.mask_for(panel['close'].shape, seed)
                mask_hash = ea.mask_digest(mask)
                assert mask_hash == original['masks'][str(seed)] == seal['masks'][str(seed)]
                previous_seed = seed
            simulate, run_case = resting_replay if arm == ARM else base_replay
            policy = ScaledPolicy(context, flags, level)
            budget = gate.Gate('R-idx', context['days'], below)
            case = dict(arm='E-a', fold='pooled', delayed=delayed, pool=pool, leverage=level, seed=seed)
            row, ledger = run_case(context, panel, features, *books[pool], ranks[sort],
                                   policy.binding(simulate, panel, features), case, mask, fingerprint, gate=budget)
            row.update(arm=arm, sort=sort, hard=hard_lines(row))
            ledger.update(arm=arm, sort=sort, gate=list(budget.trace.values()))
            manifest = Manifest.from_dict(row['manifest'])
            timing = manifest.timing
            if arm == ARM:
                paths = timing.paths or (timing,)
                timing = Timing(paths=(*paths, Timing('prior_close', 'prior_close', 'open'),
                                       Timing('prior_close', 'prior_close', 'intraday')))
            row['manifest'] = replace(manifest, tool='E2E11', pool=dict(manifest.pool, kind='hindsight'),
                                      timing=timing).to_dict()
            row['policy'] = (delayed_audit(policy, ledger, panel, context) if delayed
                             else policy.audit(ledger, panel, context))
            assert row['policy']['active_days'] == states(ledger['curve'], level)
            row['attribution'] = attribution(ledger, row, panel, context, anchors)
            row['expectation'] = closed_returns(ledger, anchors, context)
            if pool == 'full':
                row['taste'] = taste(ledger, features, context)
            if arm == ARM:
                row['resting_stops'] = audit_stops(ledger, panel, context)
                reference = BASE, pool, level, seed, sort, delayed
                row['vs_base'] = pair(row, rows[reference] if sort == 'CY1' else old[reference])
                if sort != 'PF1' or delayed:
                    row['vs_main'] = pair(row, rows[ARM, 'full', level, 0, 'PF1', False])
            else:
                row['vs_main'] = pair(row, old[BASE, 'full', level, 0, 'PF1', False])
            rows[k] = row
            for field in ('stops', 'competition', 'attempts', 'proof_attempts'):
                ledger.pop(field, None)
            ea.dn.write_row(accounts, row)
            ea.dn.write_row(ledgers, ledger)
            print(f'{index} {k}: v4={row["summary"]["v4"]:.2f}, RSS={pools.peak_rss():.1f} MiB', flush=True)
    pools.DUMP(OUT/'manifest.json', dict(inputs=pins, fingerprint=fingerprint, pins=context['pins'],
        masks=seal['masks'], gate=dict(early=measurement['orders']['early'], required=MIN_SEGMENTS,
                                      stopped=['K-pre', 'K-both']), count=len(rows), seconds=perf_counter()-started,
        peak_rss_mib=pools.peak_rss(), outputs={name: ea.Q.sha(OUT/name) for name in (ACCOUNTS, LEDGERS)}))


if __name__ == '__main__':
    main()
