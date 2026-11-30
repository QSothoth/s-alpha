"""Independently reconcile the saved EX14 accounts and identify early exits."""
from collections import Counter, defaultdict
import gzip
import json
from math import isfinite

import numpy as np

from studies.martin_luk.flow.rounds.EX12 import verify as proof_audit

from .run import BASE, CANDIDATES, LEVELS, OUT, Q, RULES, SEEDS, accounts, dn, ex1, ex12, ex13, resources
from .self_review import render

audit = accounts.accounting


def trade_key(trade):
    return trade['code'], trade['entry']


def verify_long(trade, traces, orders, row, x):
    arm = row['arm']
    panel, di, ci = (x[k] for k in ('A', 'di', 'ci'))
    code, entry = trade_key(trade)
    j = ci[code]
    fill, initial = trade['fill'], trade['stop']
    width = fill - initial
    add, = [e for e in trade['executions'] if e['action'] == 'add'] or [None]
    risk_stop, alternate = initial, None
    armed = wide = False
    first_proof = add_risk = two_r_day = None
    breach_days = []
    for trace in traces:
        day = trace['day']
        d = di[day]
        if add and add['time'] == day:
            audit.near(add['stop_before'], risk_stop)
            risk_stop = add['stop']
            if arm == 'E1' and not wide:
                alternate = max(initial, audit.price(panel, 'low', d - 1, j))
                held = add['held_before'] + add['shares']
                sell = row['settings']['sell_cost']
                add_risk = (add['risk_at_stop'] + (risk_stop - alternate) * held * (1 - sell)) / add['equity_after']
        close = panel['close'][d, j]
        ema9 = audit.price(panel, 'e9', d, j)
        ema21 = audit.price(panel, 'e21', d, j)
        if two_r_day is None and close >= fill + 2 * width:
            two_r_day = day
        wide |= bool(close >= fill + RULES[arm].ema21_after_r * width)
        if wide:
            active = ema21
        elif alternate is not None:
            active = alternate
        else:
            active = initial if arm == 'E1' else risk_stop
        breach = bool(close < active)
        assert trace['signal'] == breach, (arm, code, entry, day, close, active, trace)
        if isfinite(active):
            audit.near(trace['active'], active)
        else:
            assert trace['active'] is None
        if breach:
            breach_days.append(day)
        else:
            armed |= bool(close >= fill + width)
            eligible = first_proof is None and bool(close > fill)
            atr = audit.prior_atr(panel, d, j) if armed or eligible else None
            if armed and atr is not None and isfinite(ema9):
                if arm == 'E2':
                    alternate = max(active, np.float64(ema9 - atr))
                risk_stop = max(risk_stop, np.float64(ema9 - .5 * atr))
            if eligible:
                first_proof = day, None if atr is None else max(risk_stop, fill, ema9 - .5 * atr)
        if wide:
            assert trace['next'] is None
        else:
            floor = alternate if alternate is not None else (initial if arm == 'E1' else risk_stop)
            audit.near(trace['next'], floor)

    expected_order = first_proof and first_proof[1] is not None and first_proof[0] < '2025-12-31'
    assert bool(orders) == bool(expected_order), (arm, code, entry, first_proof, orders)
    if orders:
        order, = orders
        day, stop = first_proof
        assert order['proof_day'] == day and di[order['day']] == di[day] + 1
        audit.near(order['stop'], stop)
        assert bool(add) == (order['status'] == 'filled')
    if add:
        assert add['time'] == order['day'] and add['proof_day'] == order['proof_day']
        audit.near(add['stop'], order['stop'])
        audit.near(add['price'], audit.price(panel, 'open', di[add['time']], j))
        buy, sell = (row['settings'][k] for k in ('buy_cost', 'sell_cost'))
        shares = add['shares']
        risk = -(add['trade_cash_before'] - shares * add['price'] * (1 + buy)
                 + (add['held_before'] + shares) * add['stop'] * (1 - sell))
        audit.near(add['risk_at_stop'], risk)
        audit.near(add['risk_budget'], .01 * add['equity_after'])
        assert add['price'] > add['stop'] and risk <= add['risk_budget'] + 1e-10
        assert add['weight_after'] <= .30 + 1e-10

    exited = trade['why'] == 'close_stop' and len(trade['executions']) > 1
    if exited:
        assert breach_days == [trade['trail_signal']], (arm, code, entry, breach_days, trade)
        start, end = di[trade['trail_signal']], di[trade['exit']]
        assert start < end
        for d in range(start + 1, end):
            opening = audit.price(panel, 'open', d, j)
            assert not isfinite(opening) or opening <= 0
        audit.near(trade['executions'][-1]['price'], audit.price(panel, 'open', end, j))
    return exited, two_r_day, add, add_risk


def early_exit_metrics(ledger, row, x):
    traces, orders, longs = defaultdict(list), defaultdict(list), defaultdict(list)
    for item in ledger['stop_trace']:
        traces[trade_key(item)].append(item)
    for item in ledger['proof_attempts']:
        orders[trade_key(item)].append(item)
    for trade in ledger['trades']:
        if trade['side'] > 0:
            longs[trade['code']].append(trade)

    segments = defaultdict(list)
    for segment in x['snap']['legs']:
        segments[segment['code']].append(segment)

    cases, risks = [], []
    early, added, reopened, late_or_other = Counter(), Counter(), Counter(), Counter()
    reentered_segments = defaultdict(set)
    at_target = 0
    for code, trades in longs.items():
        trades.sort(key=lambda t: t['entry'])
        for i, trade in enumerate(trades):
            key = trade_key(trade)
            protected, two_r_day, add, risk = verify_long(trade, traces.pop(key, []), orders.pop(key, []), row, x)
            if risk is not None:
                risks.append(risk)
            if not protected:
                continue
            exit_day = trade['exit']
            year = exit_day[:4]
            if two_r_day is None:
                early[year] += 1
                added[year] += add is not None
                at_target += bool(add and add['weight_after'] >= .295)
            else:
                late_or_other[year] += 1
            following = trades[i + 1] if i + 1 < len(trades) else None
            for segment in segments[code]:
                start, peak = segment['first_date'], segment['peak_date']
                if not start <= exit_day <= peak:
                    continue
                first_year = start[:4]
                reentry = following if following and exit_day <= following['entry'] <= peak else None
                if reentry and two_r_day is None:
                    reopened[first_year] += 1
                    reentered_segments[first_year].add(segment['key'])
                if exit_day < peak:
                    cases.append(dict(segment=segment['key'], entry=trade['entry'], exit=exit_day,
                                      signal=trade['trail_signal'], add_weight=add['weight_after'] if add else None,
                                      two_r_day=two_r_day, reentry=reentry['entry'] if reentry else None))
    assert not traces and not orders
    assert sum(early.values()) + sum(late_or_other.values()) == row['close_exits_checked']
    return dict(early=[early[y] for y in dn.YEARS], added_early=[added[y] for y in dn.YEARS],
                reentered=[reopened[y] for y in dn.YEARS],
                reopened_segments=[len(reentered_segments[y]) for y in dn.YEARS],
                early_after_weight_295=at_target,
                e1_add_actual_line_risk=dict(count=len(risks), above_1pct=sum(r > .0100000001 for r in risks),
                    median=float(np.median(risks)) if risks else None, maximum=max(risks, default=None)),
                early_cases=cases)


def verify():
    manifest = ex1.read(OUT/'run_manifest.json')
    for name in ('sources', 'inputs'):
        assert all(Q.sha(path) == sha for path, sha in manifest[name].items())
    book = accounts.Accounts()
    Q.OUT = OUT
    assert book.context['pins'] == manifest['pins']
    segments = ex1.read(ex12.SEGMENTS)['prices']
    assert len(segments) == 28
    rows, metrics, review_books = {}, {}, {}
    max_open_error = max_close_error = 0.
    mask_seed, mask = None, None
    with (OUT/'runs.jsonl').open() as runs, gzip.open(OUT/'ledgers.jsonl.gz', 'rt') as ledgers:
        for r, l in zip(runs, ledgers, strict=True):
            row, ledger = json.loads(r), json.loads(l)
            key = ex13.identity(row)
            arm, pool, leverage, seed = key
            assert key not in rows and key == ex13.identity(ledger)
            assert row['manifest']['code'] == manifest['fingerprint']
            assert row['manifest']['seeds'] == [seed]
            assert row['manifest']['period'] == ['2024-01-02', '2025-12-31']
            assert row['mask_sha256'] == manifest['mask_sha256'][str(seed)]
            assert row['ledger_sha256'] == ledger['sha256'] == Q.digest([ledger['trades'], ledger['curve']])
            x = book.local if pool == 'L0' else book.context
            if seed != mask_seed:
                mask_seed = seed
                mask = ex13.mask_for(book.context['A']['close'].shape, seed, row['mask_sha256'])
            if mask is not None:
                dates, columns = book.context['di'], book.context['ci']
                assert all(t['code'] not in columns or not mask[dates[t['entry']], columns[t['code']]]
                           for t in ledger['trades'])
            audit.score_audit(ledger, row, x)
            open_error = proof_audit.opening_audit(ledger, row, x)
            close_error, pnl = audit.cash_audit(ledger, row, x)
            max_open_error, max_close_error = max(max_open_error, open_error), max(max_close_error, close_error)
            model = early_exit_metrics(ledger, row, x)
            if (pool, leverage, seed) == ('L0', 'L2.8', 0):
                review_books[arm] = (row, ledger, model['early_cases'])
            model.pop('early_cases')
            numbers = proof_audit.metrics(row, ledger, x, segments, pnl)
            numbers.update(model, half_segments=row['half_segments'],
                           comparison=row['comparison'], arm=arm, pool=pool, leverage=leverage, seed=seed)
            rows[key], metrics[key] = row, numbers
            print(*key, f'{open_error:.3g}', f'{close_error:.3g}', numbers['early'], flush=True)

    expected = {(a, p, lev, 0) for p in ('L0', 'full') for lev in LEVELS for a in RULES}
    for seed in SEEDS[1:]:
        expected.update((a, 'full', 'L2.8', seed) for a in (BASE, manifest['best']))
        for lev, variants in manifest['expanded'].items():
            if variants:
                expected.update((a, 'L0', lev, seed) for a in (BASE, *variants))
    assert set(rows) == expected and len(rows) == manifest['count']
    for (arm, pool, lev, seed), row in rows.items():
        ref = rows[BASE, pool, lev, seed]
        assert ex1.compare_row(row, ref) == row['comparison']
    assert set(review_books) == {BASE, *CANDIDATES}
    markdown, cases = render(book.local, review_books)
    print(f'{len(rows)} accounts, {len(cases)} reviewed segments, max errors '
          f'{max_open_error:.3g}/{max_close_error:.3g}, {resources():.1f} MiB', flush=True)
    return dict(run=manifest, accounts=list(metrics.values()), cases=cases,
                open_error=max_open_error, close_error=max_close_error, rss_mib=resources()), markdown


if __name__ == '__main__':
    result, markdown = verify()
    with (OUT/'results.json').open('x') as out:
        dn.write_row(out, result)
    with (OUT/'SELF_REVIEW_CN.md').open('x') as out:
        out.write(markdown)
