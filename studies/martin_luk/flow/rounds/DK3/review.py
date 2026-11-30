"""Recompute saved account results and audit EP orders from the frozen daily bars."""
from collections import Counter, defaultdict
import gzip
import json
import math
import statistics

import numpy as np

from studies.martin_luk.flow.rounds.DK2 import upstream as dk2
from studies.martin_luk.flow.rounds.DN1 import review as dn_review, run as dn

from .orders import DAILY_EP_OPEN_KINDS
from .run import comparisons, ep_metrics
from .upstream import ARMS, BASE, OUT

price, near = dn_review.price, dn_review.near


def inspect_ep(x, row, trade, order):
    A, days, di, ci = (x[k] for k in ('A', 'days', 'di', 'ci'))
    d, j = di[trade['entry']], ci[trade['code']]
    signal = d-1
    assert order['signal'] == days[signal]
    o, h, low, c = (price(A, k, signal, j) for k in ('open', 'high', 'low', 'close'))
    prev = price(A, 'close', signal-1, j)
    atr = dn_review.prior_atr(A, signal-1, j)
    high20 = float(A['high'][signal-20:signal, j].max())
    volume = A['_stage_panel']['volume']
    volume3 = statistics.fmean(volume[signal-2:signal+1, j])
    prior_volume20 = statistics.fmean(volume[signal-22:signal-2, j])
    assert o-prev >= 1.5*atr and high20-prev <= atr
    assert c >= o and h > low and c-low >= (h-low)*2/3
    assert volume3 >= prior_volume20
    near(order['stop'], low)
    near(trade['stop'], low)
    near(order['fill'], price(A, 'open', d, j))
    near(trade['fill'], order['fill'])
    adr = price(A, 'adr', signal-1, j)/100
    near(order['adr'], adr)
    width = (order['fill']-low)/order['fill']
    assert width > 0
    cap = ARMS[row['arm']]
    assert cap is not None and (not math.isfinite(cap) or width <= cap*adr + 1e-12)
    assert 1 <= order['rank'] <= 20
    fill = order['fill']
    shares = trade['executions'][0]['shares']
    near(shares, order['shares'])
    buy, sell = (row['settings'][k] for k in ('buy_cost', 'sell_cost'))
    spent = shares*fill
    post_fee_equity = order['equity'] - spent*buy
    risk = shares*(fill*(1+buy) - low*(1-sell))/order['equity']
    assert risk <= .005 + 1e-10 and spent/post_fee_equity <= .30 + 1e-10
    if 'risk_budget' in trade:
        near(trade['risk_budget'], .005*order['equity'])
    for event in trade['executions']:
        if event['action'] == 'add':
            assert event['risk_at_stop'] <= .005*order['equity'] + 1e-10
    entry_low = price(A, 'low', d, j)
    assert (entry_low <= low) == (trade['why'] == 'stop_day0')
    if trade['why'] == 'stop_day0':
        assert trade['days'] == 0
        near(trade['executions'][-1]['price'], low)
    end = di[trade['exit']]
    exit_confirmation = None
    if trade['why'] == 'close_stop':
        confirmation = di[trade['trail_signal']]
        assert d < confirmation < end
        assert all(not price(A, 'open', k, j) > 0 for k in range(confirmation+1, end))
        near(trade['executions'][-1]['price'], price(A, 'open', end, j))
        exit_confirmation = bar(A, confirmation, j)
    else:
        assert trade['why'] not in ('gap_stop', 'stop', 'trail', 'trail_open')
    return dict(arm=row['arm'], seed=row['seed'], trade=trade, order=order, previous=prev, atr=atr,
                signal_bar=(o, h, low, c), entry_bar=bar(A, d, j), exit_bar=bar(A, end, j),
                exit_confirmation=exit_confirmation,
                width=width, adr_width=width/adr, weight=spent/post_fee_equity, risk=risk,
                volume_ratio=volume3/prior_volume20)


def bar(A, d, j):
    return [float(A[k][d, j]) if np.isfinite(A[k][d, j]) else None
            for k in ('open', 'high', 'low', 'close')]


def sample_trades(by_run):
    picked, seen = [], set()

    def take(rows, count):
        for row in sorted(rows, key=lambda r: (r['trade']['entry'], r['trade']['code'])):
            key = row['trade']['entry'], row['trade']['code']
            if key not in seen and count:
                picked.append(row)
                seen.add(key)
                count -= 1

    for arm in ('DK3-a', 'DK3-b'):
        take(by_run[arm, 0], 5)
    for seed in dn.SEEDS:
        for arm in ('DK3-a', 'DK3-b'):
            take(by_run[arm, seed], 10-len(picked))
    assert len(picked) == 10
    return picked


def main():
    dn.resources(OUT)
    q = dn.harness.J.Q
    results = json.loads((OUT/'results.json').read_text())
    assert results['upstream_sha256'] == q.sha(OUT/'upstream.json')
    assert results['baseline_sha256'] == q.sha(dk2.OUT/'runs.jsonl')
    assert all(q.sha(path) == sha for path, sha in results['sources'].items())
    with ((OUT/'review.json').open('x') as dest, gzip.open(OUT/'ledgers.jsonl.gz', 'rt') as ledgers,
          (OUT/'runs.jsonl').open() as runs):
        x = dk2.open_selection()
        groups, by_run, attribution = {}, defaultdict(list), {}
        counts, phase_errors = Counter(), 0.
        removed = {}
        for ledger_line, row_line in zip(ledgers, runs, strict=True):
            ledger, row = json.loads(ledger_line), json.loads(row_line)
            arm, seed, mode, leverage = (row[k] for k in ('arm', 'seed', 'mode', 'leverage'))
            trades, curve = (ledger[k] for k in ('trades', 'curve'))
            assert ledger['sha256'] == row['ledger_sha256'] == q.digest([trades, curve])
            assert curve['days'][0] == '2024-01-02' and curve['days'][-1] == '2025-12-31'
            assert row['excluded'] == ledger['excluded']
            if mode == 'removed':
                assert row['excluded'] == removed.setdefault(seed, row['excluded'])
                assert all(row['excluded'].get(t['entry'][:4]) != t['code'] for t in trades)
            error, pnl = dn_review.cash_audit(ledger, row, x)
            phase_errors = max(phase_errors, error)
            dn_review.score_audit(ledger, row, x)
            assert dn.period_results(curve) == row['periods']
            assert sum(row['setup_mix'].values()) == len(trades)
            assert max(Counter(t['entry'] for t in trades).values()) == row['max_daily']
            group = [t for t in trades if t['kind'] in DAILY_EP_OPEN_KINDS]
            assert ep_metrics(group) == row['ep'] and row['setup_mix'].get('EP', 0) == len(group)
            assert all(t['days'] == x['di'][t['exit']]-x['di'][t['entry']] for t in trades)
            assert len(ledger['ep_entries']) == len(group)
            opening = {(item['day'], item['code']): item for item in ledger['ep_entries']}
            for t in group:
                sample = inspect_ep(x, row, t, opening[t['entry'], t['code']])
                counts['ep_entries'] += 1
                counts['ep_day0_stops'] += t['why'] == 'stop_day0'
                if leverage == 'L2.8' and mode == 'original':
                    by_run[arm, seed].append(sample)
            if arm == BASE:
                assert results['parity'][f'{seed}/{mode}/{leverage}'] == ledger['sha256']
            if leverage == 'L2.8':
                groups[arm, seed, mode] = row
                if mode == 'original' and seed == 0:
                    attribution[arm] = pnl
                    traces = dn_review.trace_audit({**ledger, 'arm': 'DN-b'}, x)
                    counts['line_decisions'] += sum(map(len, traces.values()))
            counts['accounts'] += 1
        assert counts['accounts'] == 69 and len(groups) == results['accounts'] == 66
        assert comparisons(groups) == results['comparisons']
        dn.write_row(dest, dict(checks=counts, max_equity_error=phase_errors,
                                attribution=attribution, samples=sample_trades(by_run)))
        print(counts, 'max equity error', phase_errors, flush=True)


if __name__ == '__main__':
    main()
