"""Split the saved O2 and EX5 ledgers without starting an account."""
from collections import Counter, defaultdict
import csv
import gzip
import json
from math import fsum, isclose, isfinite
from pathlib import Path

import numpy as np

from studies.martin_luk.flow.rounds.EX7.accounts import Q, ex5

OUT = Path('/root/replication-jobs/ex8')
JOBS = OUT.parent
LEVELS = ('L2.8', 'L1')
ARMS = ('R1', 'A1', 'X3', 'C1')
STOPS = {'stop', 'gap_stop', 'stop_day0', 'close_stop', 'close_stop_gap'}
PARTS = ('late', 'small', 'slow', 'pool', 'missing', 'B', 'C')


def read(path):
    with path.open() as stream:
        return json.load(stream)


def ledgers(path, arms):
    with gzip.open(path, 'rt') as stream:
        for row in map(json.loads, stream):
            if row['seed'] == 0 and row['arm'] in arms:
                assert Q.digest([row['trades'], row['curve']]) == row['sha256']
                yield row


class Bars:
    def __init__(self, oracle):
        pins = {Path(p).stem: (Path(p), h) for p, h in oracle['source_hashes'].items()
                if Path(p).suffix == '.npy'}
        assert set(pins) == {'days', 'codes', 'close', 'open'}
        arrays = {}
        for name, (path, digest) in pins.items():
            assert Q.sha(path) == digest
            arrays[name] = np.load(path, mmap_mode='r', allow_pickle=False)
        self.days = list(map(str, arrays['days']))
        self.di = {day: d for d, day in enumerate(self.days)}
        self.ci = {str(code): j for j, code in enumerate(arrays['codes'])}
        self.arrays = arrays
        assert self.days[-1] == oracle['cutoff'] == '2025-12-31'

    def price(self, code, d, field='close'):
        return float(self.arrays[field][d, self.ci[code]])


def trade_days(trade, bars, costs, scale=1.):
    entries = defaultdict(list)
    is_oracle = 'bucket' in trade
    end_fee = 0.
    for event in trade['executions']:
        d = bars.di[event['time']]
        action, shares, price = (event[k] for k in ('action', 'shares', 'price'))
        if action == 'end' and not is_oracle:
            end_fee += shares * price * costs['sell_cost']
            continue
        entries[d].append(event)
    qty = value = pnl = 0.
    mark = trade['fill'] if not is_oracle else trade['executions'][0]['price']
    for d in range(bars.di[trade['entry']], bars.di[trade['exit']] + 1):
        prior_qty, prior_value = qty, value
        cash = 0.
        for event in entries[d]:
            action, shares, price = (event[k] for k in ('action', 'shares', 'price'))
            change = shares if action in ('entry', 'add') else -shares
            qty += change
            fee = costs['buy_cost'] if change > 0. else costs['sell_cost']
            cash -= change * price + abs(change) * price * fee
        close = bars.price(trade['code'], d)
        if isfinite(close) and close > 0.:
            mark = close
        value = qty * mark
        amount = value - prior_value + cash
        pnl += amount
        yield d, dict(pnl=amount * scale, qty=qty * scale, value=value * scale,
                      prior_qty=prior_qty * scale, events=entries[d])
    assert isclose(pnl - end_fee, trade['pnl'], abs_tol=1e-10), (trade, pnl, end_fee)


def summarize(ledger, bars, legs, oracle, costs, audit=False):
    equity = dict(zip(ledger['curve']['days'], ledger['curve']['equity'], strict=True))
    year_base = {'2024': 1., '2025': equity['2024-12-31']}
    trades, attempts, proofs, stops = (defaultdict(list) for _ in range(4))
    codes = {leg['code'] for leg in legs}
    opened = {}
    for t in ledger['trades']:
        if t['side'] > 0 and t['code'] in codes:
            trades[t['code']].append(t)
    for e in ledger['attempts']:
        if e.get('side') == 1 and e.get('rooms'):
            attempts[e['code']].append(e)
            if e['reason'] == 'filled':
                opened[e['code'], e['day']] = e
    for e in ledger['proof_attempts']:
        proofs[e['code'], e['entry']].append(e)
    for e in ledger['stop_trace']:
        stops[e['code'], e['entry']].append(e)
    oracle_trades = {t['key']: t for t in oracle['trades'] if t['bucket'] == 'segment'}
    rows = []
    for leg in legs:
        key, code, start, peak = (leg[k] for k in ('key', 'code', 'start', 'peak'))
        first, top = bars.di[start], bars.di[peak]
        next_first = min((bars.di[g['start']] for g in legs if g['code'] == code and g['start'] > peak),
                         default=len(bars.days))
        base = year_base[start[:4]]
        anchor_equity = equity.get(bars.days[first-1], 1.)
        o2 = oracle_trades[key]
        scale = .30 * anchor_equity / o2['invested']
        assert o2['entry'] == start and o2['executions'][0]['field'] == 'open'
        ref = dict(trade_days(o2, bars, costs, scale))

        parts, weight_parts = Counter(), Counter()
        actual = defaultdict(list)
        interesting = []
        for t in trades[code]:
            if t['entry'] <= peak and t['exit'] >= start:
                path = dict(trade_days(t, bars, costs))
                proof = proofs[code, t['entry']]
                proof_day = min((e['proof_day'] for e in proof), default=None)
                interesting.append((t, path, proof_day))
                for d, p in path.items():
                    actual[d].append((t, p, proof_day))
        terminal = max((t for t, _, _ in interesting), key=lambda t: t['entry'], default=None)
        exit_day = (terminal['exit'] if terminal and start <= terminal['exit'] < peak
                    and terminal['why'] in STOPS else None)
        pool_order = {}
        for e in attempts[code]:
            d = bars.di[e['day']]
            if not first <= d <= top:
                continue
            rooms = e['rooms']
            if (e['reason'] == 'risk_or_gross' and 'trial_pool' in rooms
                    and rooms['trial_pool'] <= .001 * e['equity']
                    < min(room for k, room in rooms.items() if k != 'trial_pool')):
                if d not in pool_order or e['phase'] == 'open':
                    pool_order[d] = e
        daily = []
        pool_active = False
        for d in range(first, top + 1):
            day = bars.days[d]
            o, a = ref[d], actual[d]
            c_pnl = fsum(p['pnl'] for _, p, _ in a)
            value = fsum(p['value'] for _, p, _ in a)
            weight_gap = (o['value'] - value) / equity[day]
            gap = (o['pnl'] - c_pnl) / base
            detail = {}
            if a:
                t, p, proof_day = a[-1]
                group = 'slow' if proof_day is not None and day > proof_day else 'small'
                pool_active = False
                if t['entry'] == day and p['prior_qty'] == 0. and len(a) == 1:
                    ref_open = bars.price(code, d, 'open') if d == first else bars.price(code, d-1)
                    price = t['fill']
                    order = pool_order.get(d)
                    split = o['qty'] * (price - ref_open) / base
                    if order and order['phase'] == 'open' and opened.get((code, day), {}).get('phase') == 'close':
                        pool_split = o['qty'] * (price - order['price']) / base
                        detail['pool'] = pool_split
                        split -= pool_split
                    detail['late'] = split
                    gap -= fsum(detail.values())
            elif exit_day and day > exit_day:
                group = 'B'
            elif d in pool_order or pool_active:
                group = 'pool'
                if not pool_active and pool_order[d]['phase'] == 'close':
                    wait_group = 'late' if interesting else 'missing'
                    open_gap = o['qty'] * (pool_order[d]['price'] - (
                        bars.price(code, d, 'open') if d == first else bars.price(code, d - 1))) / base
                    if d == first:
                        open_gap -= o['qty'] * bars.price(code, d, 'open') * costs['buy_cost'] / base
                    detail[wait_group] = open_gap
                    gap -= open_gap
                pool_active = True
            else:
                group = 'late' if interesting else 'missing'
            detail[group] = gap
            parts.update(detail)
            weight_parts[group] += weight_gap
            daily.append(dict(day=day, group=group, gaps=detail, close=bars.price(code, d),
                              c1_pnl=c_pnl/base, o2_pnl=o['pnl']/base,
                              c1_weight=value/equity[day], o2_weight=o['value']/equity[day]))
        peak_trades = [(t, path) for t, path, _ in interesting
                       if top in path and path[top]['qty'] > 1e-12]
        post = fsum(p['pnl'] for _, path in peak_trades
                    for d, p in path.items() if top < d < next_first) / base
        post_o2 = fsum(p['pnl'] for d, p in ref.items() if top < d < next_first) / base
        parts['C'] = post_o2 - post
        pre = fsum(d['c1_pnl'] for d in daily)
        pre_o2 = fsum(d['o2_pnl'] for d in daily)
        assert isclose(sum(parts.values()), pre_o2 + post_o2 - pre - post, abs_tol=1e-10)
        peak_value = daily[-1]['c1_weight'] * equity[peak] / base
        row = dict(key=key, code=code, start=start, peak=peak, parts=dict(parts),
                   weights=dict(weight_parts), c1_pre=pre, o2_pre=pre_o2, c1_post=post,
                   o2_post=post_o2, c1_peak_value=peak_value, c1_peak_weight=daily[-1]['c1_weight'],
                   o2_peak_value=ref[top]['value']/base,
                   trades=[{k: t[k] for k in ('entry', 'exit', 'why', 'fill', 'kind')}
                           for t, _, _ in interesting], terminal_stop=exit_day,
                   first_proof=min((p for _, _, p in interesting if p), default=None),
                   pool_orders=list(pool_order.values()), post_exit=o2['exit'],
                   weight_c1=fsum(d['c1_weight'] for d in daily),
                   weight_o2=fsum(d['o2_weight'] for d in daily))
        if audit:
            row['daily'] = daily
            if (code, start) in {('US.QBTS', '2025-09-08'), ('US.RGTI', '2025-09-09')}:
                t, path, _ = next(item for item in interesting if item[0]['entry'] == start)
                trace = {e['day']: e for e in stops[code, start]}
                row['case_trade'] = t
                row['case_o2_trade'] = o2
                row['case_path'] = [dict(day=bars.days[d], open=bars.price(code, d, 'open'),
                    close=bars.price(code, d), shares=p['qty'], equity=equity[bars.days[d]],
                    weight=p['value']/equity[bars.days[d]], pnl=p['pnl']/base,
                    trace=trace.get(bars.days[d]), events=p['events'])
                    for d, p in path.items()]
        rows.append(row)
    return rows


def totals(rows):
    return {part: fsum(row['parts'].get(part, 0.) for row in rows) for part in PARTS}


def collect():
    ora_path = JOBS/'orc1/results.json'
    ex5_path = JOBS/'ex5/ledgers.jsonl.gz'
    ex6_path = JOBS/'ex6/baseline.json'
    orc = read(ora_path)
    bars = Bars(orc)
    legs = orc['prices']
    assert Counter(leg['start'][:4] for leg in legs) == {'2024': 9, '2025': 19}
    augmented = read(ex6_path)['baselines']
    result = {}
    for ledger in ledgers(ex5_path, ARMS):
        arm, pool, lev = (ledger[k] for k in ('arm', 'pool', 'leverage'))
        is_c1 = arm == 'C1' and pool == 'L0'
        if is_c1:
            traced = augmented[lev]['ledger']
            assert ledger['sha256'] == traced['sha256']
            ledger = traced
            with (JOBS/'ex7/risk-orders.csv').open() as stream:
                risk = {e['day'] for e in csv.DictReader(stream) if e['leverage'] == lev}
            assert risk <= {e['day'] for e in ledger['attempts']
                            if (e.get('rooms') and e['reason'] == 'risk_or_gross'
                                and min(e['rooms'], key=e['rooms'].get) == 'trial_pool')}
        rows = summarize(ledger, bars, legs, orc['arms']['2.8']['O2'],
                         orc['costs'], is_c1)
        result[f'{arm}/{pool}/{lev}'] = rows
    main = totals(result['C1/L0/L2.8'])
    blocks = {'A': sum(main[k] for k in PARTS[:5]), 'B': main['B'], 'C': main['C']}
    target = max(blocks, key=blocks.get)
    sub = max(PARTS[:5], key=main.get) if target == 'A' else None
    print('L0 L2.8', blocks, main, 'target', target, sub, flush=True)
    inputs = (ora_path, ex5_path, ex6_path, JOBS/'ex7/risk-orders.csv', JOBS/'ex7/risk-holdings.csv')
    return dict(segments=result, blocks=blocks, parts=main, target=target, sub=sub,
                inputs={str(path): Q.sha(path) for path in inputs},
                rules_sha=Q.sha(Path(__file__).with_name('SPLIT_CN.md')),
                rss_mib=ex5.resources(OUT))


if __name__ == '__main__':
    result = collect()
    with (OUT/'split.json').open('x') as stream:
        json.dump(result, stream, ensure_ascii=False, allow_nan=False)
