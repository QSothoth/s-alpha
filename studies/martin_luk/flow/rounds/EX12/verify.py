"""Reconcile every replay from its saved fills, daily prices and EX10 masks."""
from collections import Counter, defaultdict
from dataclasses import asdict
import gzip
import json
from math import isfinite
from statistics import fmean

import numpy as np

from studies.martin_luk.flow.rounds.DK5.review import opening_audit
from studies.martin_luk.flow.rounds.EX3.review import annual_concentration
from studies.martin_luk.flow.rounds.EX5.review import verify_proofs
from studies.martin_luk.flow.rounds.EX9.verify import segment_changes

from .run import (ARMS, CANDIDATES, EX10, IDENTITY, LEVELS, OUT, POLICIES, Q, SEEDS, SEGMENTS,
                  accounts, dn, ex1, ex5, full_history, mask_digest, paired, qualifies)

audit = accounts.accounting


def verify_first(ledger, row, x):
    """Rebuild the eligible close and frozen floor before consulting the fill."""
    panel, di, ci = (x[k] for k in ('A', 'di', 'ci'))
    require_ema = row['arm'] == 'P3'
    attempts, traces = defaultdict(list), defaultdict(list)
    for order in ledger['proof_attempts']:
        attempts[order['code'], order['entry']].append(order)
    for trace in ledger['stop_trace']:
        traces[trace['code'], trace['entry']].append(trace)

    counts = Counter()
    for trade in ledger['trades']:
        fills = [e for e in trade['executions'] if e['action'] == 'add']
        ident = trade['code'], trade['entry']
        if trade['side'] < 0:
            assert not fills
            continue
        orders, stops = attempts.pop(ident, []), traces.pop(ident, [])
        assert len(fills) <= 1 and len(orders) <= 1
        j = ci[trade['code']]
        entry, stop = trade['fill'], trade['stop']
        armed = wide = False
        first = None
        for trace in stops:
            day = trace['day']
            d = di[day]
            if fills and fills[0]['time'] == day:
                audit.near(stop, fills[0]['stop_before'])
                stop = fills[0]['stop']
            close, ema9, ema21 = (audit.price(panel, key, d, j) for key in ('close', 'e9', 'e21'))
            wide |= close >= entry + 2 * (entry - trade['stop'])
            active = ema21 if wide else stop
            if isfinite(active):
                audit.near(trace['active'], active)
            else:
                assert trace['active'] is None
            breach = close < active
            assert trace['signal'] == breach
            if not breach:
                armed |= close >= entry + entry - trade['stop']
                eligible = first is None and close > entry and (not require_ema or close > ema9)
                atr = audit.prior_atr(panel, d, j) if armed or eligible else None
                if armed and atr is not None and isfinite(ema9):
                    stop = max(stop, ema9 - .5 * atr)
                if eligible:
                    floor = None if atr is None else max(stop, entry, ema9 - .5 * atr)
                    first = (day, floor)
            if not wide:
                audit.near(trace['next'], stop)
        expected = first and first[1] is not None and first[0] < ledger['curve']['days'][-1]
        assert bool(orders) == bool(expected), (ident, first, orders)
        if not orders:
            assert not fills
            continue
        order, = orders
        day, floor = first
        assert order['proof_day'] == day and order['stage'] == 1
        audit.near(order['stop'], floor)
        assert di[order['day']] == di[day] + 1
        price = audit.price(panel, 'open', di[order['day']], j)
        counts[order['status']] += 1
        assert bool(fills) == (order['status'] == 'filled')
        if order['status'] == 'open_below_protection':
            assert 0 < price <= floor
        if order['status'] == 'missing_open':
            assert not (isfinite(price) and price > 0)
        if fills:
            fill, = fills
            assert fill['proof_day'] == day and fill['time'] == order['day'] and fill['stage'] == 1
            audit.near(fill['price'], price)
            audit.near(fill['stop'], floor)
            audit.near(fill['basis_before'], entry)
            audit.near(fill['target'], .30)
            assert price > floor
            buy, sell = (row['settings'][key] for key in ('buy_cost', 'sell_cost'))
            qty = fill['shares']
            realized_at_stop = (fill['trade_cash_before'] - qty * price * (1 + buy)
                                + (fill['held_before'] + qty) * floor * (1 - sell))
            audit.near(fill['risk_at_stop'], -realized_at_stop)
            if row['arm'] == 'P2':
                audit.near(fill['risk_budget'], .01 * fill['equity_after'])
                assert -realized_at_stop <= fill['risk_budget'] + 1e-10
            else:
                assert fill['risk_budget'] is None
    assert not attempts and not traces
    assert dict(counts) == row['proof']
    return counts


def metrics(row, ledger, x, segments, pnl):
    trades, di = ledger['trades'], x['di']
    longs = defaultdict(list)
    for trade in trades:
        if trade['side'] > 0:
            longs[trade['code']].append(trade)
    timely, at_weight = 0, 0
    for s in segments:
        threshold = (s['prev_close'] * s['peak_close'])**.5
        timely += any(s['start'] <= t['entry'] <= s['peak'] and t['fill'] <= threshold for t in longs[s['code']])
        at_weight += (row['captures'][s['key']]['max_weight'] or 0.) >= .10
    adds, cleared, fast = 0, 0, 0
    for t in trades:
        for e in t['executions']:
            if e['action'] != 'add':
                continue
            adds += 1
            if t['why'] != 'end':
                cleared += 1
                fast += di[t['exit']] - di[e['time']] <= 5
    assert adds == row['proof'].get('filled', 0)
    periods = dn.period_results(ledger['curve'])
    assert periods == row['periods']
    months = periods['returns']['month']
    month = min(months, key=months.get)
    concentration = annual_concentration(ledger)
    entry_counts = Counter(t['entry'][:4] for t in trades)
    annual = {
        year: dict(v4=scored['score'], ret=row['annual'][year]['return'], win=row['annual'][year]['win'],
                   trades=entry_counts[year], top3=concentration[year]['top3_share'],
                   parts={name: part['score'] for name, part in scored['parts'].items()})
        for year, scored in row['score']['annual'].items()
    }
    return dict(score=row['score']['score'], annual=annual, timely=timely, at_weight=at_weight,
                half=row['capture_count'], weights=row['capital']['segment_weight_days'],
                adds=adds, cleared=cleared, fast=fast, cleared_rate=cleared/adds, fast_rate=fast/adds,
                drawdown=periods['drawdown'], worst_month=months[month], worst_month_date=month,
                cumulative=periods['cumulative'], pnl_in=pnl.get('long_in_segment', 0.),
                pnl_out=pnl.get('long_outside', 0.), pnl_short=pnl.get('short', 0.),
                pnl_margin=pnl['unassigned_margin'], without_largest=row['concentration']['without_top1']['net_return'])


def average(records):
    result = {}
    for key, v in records[0].items():
        if isinstance(v, dict):
            result[key] = average([row[key] for row in records])
        elif v is None or isinstance(v, (int, float)):
            result[key] = None if v is None else fmean(row[key] for row in records)
    return result


def verify():
    seal = ex1.read(OUT/'results.json')
    assert all(Q.sha(p) == digest for p, digest in (seal['sources'] | seal['inputs']).items())
    assert seal['fingerprint'] == Q.digest(seal['sources'])
    oracle = ex1.read(SEGMENTS)
    assert oracle['cutoff'] == '2025-12-31' and len(oracle['prices']) == 28
    segments = oracle['prices']
    book = accounts.Accounts()
    Q.OUT = OUT
    assert book.context['pins'] == seal['pins'] == ex1.read(EX10/'run_manifest.json')['pins']
    expected_masks = ex1.read(EX10/'run_manifest.json')['mask_sha256']
    for seed in SEEDS:
        mask = None if seed == 0 else np.random.default_rng(1000 + seed).random(
            book.context['A']['close'].shape) < .02
        assert mask_digest(mask) == seal['mask_sha256'][str(seed)] == expected_masks[str(seed)]
    history = full_history()
    rows, totals, changes, base_l0 = {}, {}, {}, {}
    verified, fills = 0, 0
    max_open = max_close = 0.
    checks = ('score', 'ledger_sha256', 'annual', 'capital', 'captures', 'settings')
    with (OUT/'runs.jsonl').open() as runs, gzip.open(OUT/'ledgers.jsonl.gz', 'rt') as ledgers:
        for a, b in zip(runs, ledgers, strict=True):
            row, ledger = json.loads(a), json.loads(b)
            arm, pool, lev, seed = key = tuple(row[k] for k in IDENTITY)
            assert key == tuple(ledger[k] for k in IDENTITY) and key not in rows
            assert row['manifest']['seeds'] == [seed] and row['manifest']['code'] == seal['fingerprint']
            assert row['mask_sha256'] == expected_masks[str(seed)]
            assert Q.digest([ledger['trades'], ledger['curve']]) == row['ledger_sha256'] == ledger['sha256']
            assert Q.digest(row['proof_policy']) == Q.digest(asdict(POLICIES[arm]))
            x = book.local if pool == 'L0' else book.context
            if arm == 'C1':
                if pool == 'full' or seed == 0:
                    saved = history[seed] if pool == 'full' else book.c1[arm, pool, lev]
                    assert all(row[k] == saved[k] for k in checks)
                verify_proofs(ledger, row, x, row['proof_policy'])
            else:
                try:
                    verify_first(ledger, row, x)
                except AssertionError as error:
                    error.add_note(str(key))
                    raise
            rows[key] = {k: row[k] for k in ('score', 'manifest', 'comparison')}
            assert row['comparison'] == ex1.compare_row(row, rows['C1', pool, lev, seed])
            assert row['max_daily'] <= 6 and row['max_holdings'] <= 15
            audit.score_audit(ledger, row, x)
            close_error, pnl = audit.cash_audit(ledger, row, x)
            max_close = max(max_close, close_error)
            max_open = max(max_open, opening_audit(ledger, row, x))
            totals[key] = metrics(row, ledger, x, segments, pnl)
            fills += totals[key]['adds']
            verified += len(ledger['proof_attempts'])
            if pool == 'L0' and seed == 0:
                if arm == 'C1':
                    base_l0[lev] = row
                else:
                    changes[f'{lev}/{arm}'] = segment_changes(base_l0[lev], row, ledger, segments)
            ex5.resources(OUT)
    best = max(CANDIDATES, key=lambda arm: rows[arm, 'L0', 'L2.8', 0]['comparison']['candidate'])
    assert best == seal['best']
    expected = {(arm, 'L0', lev, 0) for arm in ARMS for lev in LEVELS}
    expected.update((arm, 'full', 'L2.8', seed) for arm in ('C1', best) for seed in SEEDS)
    aggregates = {f'{pool}/{lev}/{arm}': data
                  for (arm, pool, lev, seed), data in totals.items() if pool == 'L0' and seed == 0}
    for lev in LEVELS:
        selected = [arm for arm in CANDIDATES if qualifies(rows[arm, 'L0', lev, 0]['comparison'])]
        assert selected == seal['expanded'][lev]
        if selected:
            expected.update((arm, 'L0', lev, seed) for arm in ('C1', *selected) for seed in SEEDS)
            for arm in ('C1', *selected):
                aggregates[f'L0-paired/{lev}/{arm}'] = average([totals[arm, 'L0', lev, seed] for seed in SEEDS])
    for name, stats in seal['pair_stats'].items():
        pool, lev, arm = name.split('/')
        assert stats == paired([rows[arm, pool, lev, seed]['comparison'] for seed in SEEDS], pool)
    for arm in ('C1', best):
        aggregates[f'full/L2.8/{arm}'] = average([totals[arm, 'full', 'L2.8', seed] for seed in SEEDS])
    assert rows.keys() == expected and len(rows) == seal['account_count']
    return dict(accounts=len(rows), attempts=verified, fills=fills, max_open_error=max_open, max_close_error=max_close,
                metrics=aggregates, segment_changes=changes, rss_mib=ex5.resources(OUT))


if __name__ == '__main__':
    result = verify()
    with (OUT/'verification.json').open('x') as stream:
        dn.write_row(stream, result)
    print({k: v for k, v in result.items() if k not in ('metrics', 'segment_changes')})
