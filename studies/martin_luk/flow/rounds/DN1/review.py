"""Reconstruct saved DN1 cash, stops and scores in a separate read-only replay audit."""
from collections import Counter, defaultdict
import gzip
import json
import math
from pathlib import Path
import statistics

from studies.martin_luk.flow import js_harness as H
from studies.trader_replication import funnel
from studies.trader_replication.contract import Manifest, compare
from studies.trader_replication.rflow.scoring import match_score

from .run import ARMS, OUT, SEEDS, STOPS, YEARS


def near(actual, expected):
    assert math.isclose(actual, expected, rel_tol=2e-8, abs_tol=2e-10), (actual, expected)


def price(A, key, d, j):
    return float(A[key][d, j])


def prior_atr(A, d, j):
    ranges = []
    for k in range(d-13, d+1):
        hi, lo, prev = (price(A, key, when, j) for key, when in
                        (('high', k), ('low', k), ('close', k-1)))
        if not all(math.isfinite(v) and v > 0 for v in (hi, lo, prev)) or hi < lo:
            return None
        ranges.append(max(hi, prev) - min(lo, prev))
    return statistics.fmean(ranges)


def cash_audit(ledger, row, x):
    trades, curve = ledger['trades'], ledger['curve']
    A, di, ci = x['A'], x['di'], x['ci']
    rules = row['settings']
    days = curve['days']
    all_events = defaultdict(list)
    shares, amounts, trade_cash = {}, {}, Counter()
    for i, trade in enumerate(trades):
        j = ci[trade['code']]
        for e in trade['executions']:
            all_events[e['time']].append((i, j, trade['side'], e))
    leg_days = {(g['code'], x['days'][d]) for g in x['snap']['legs']
                for d in range(g['first'], g['peak']+1)}
    cash, prior_equity, margin, error = 1., 1., 0., 0.
    total_long_weight, segment_weight = 0., 0.
    profits = Counter()
    for day, equity in zip(days, curve['equity'], strict=True):
        d = di[day]
        longs = sum(mark for mark in amounts.values() if mark > 0)
        finance = max(0., longs-prior_equity) * rules['margin_rate']/252
        margin += finance
        cash -= finance
        prev = amounts
        day_flows = Counter()
        for i, mark in prev.items():
            if mark < 0:
                fee = -mark * rules['borrow_rate']/252
                cash -= fee
                trade_cash[i] -= fee
                day_flows[i] -= fee
        for i, _, side, event in all_events[day]:
            action, quantity, fill = (event[k] for k in ('action', 'shares', 'price'))
            signed = side * quantity * (1 if action in ('entry', 'add') else -1)
            fee = rules['buy_cost'] if signed > 0 else rules['sell_cost']
            flow = -signed * fill - fee * abs(signed) * fill
            trade_cash[i] += flow
            if action != 'end':
                shares[i] = shares.get(i, 0.) + signed
                cash += flow
                day_flows[i] += flow
        shares = {i: q for i, q in shares.items() if abs(q) > 1e-10}
        amounts = {}
        for i, quantity in shares.items():
            code = trades[i]['code']
            j, k = ci[code], d
            mark = price(A, 'close', k, j)
            while not math.isfinite(mark) or mark <= 0:
                k -= 1
                mark = price(A, 'close', k, j)
            amounts[i] = quantity * mark
            if quantity > 0:
                weight = amounts[i] / equity
                total_long_weight += weight
                if (code, day) in leg_days:
                    segment_weight += weight
        for i in prev.keys() | amounts.keys() | day_flows.keys():
            t = trades[i]
            bucket = ('long_in_segment' if (t['code'], day) in leg_days else 'long_outside') if t['side'] > 0 else 'short'
            profits[bucket] += amounts.get(i, 0.) - prev.get(i, 0.) + day_flows.get(i, 0.)
        rebuilt = cash + sum(amounts.values())
        error = max(error, abs(rebuilt-equity))
        near(rebuilt, equity)
        prior_equity = rebuilt
    for i, t in enumerate(trades):
        near(trade_cash[i], t['pnl'])
        near(t['r'], trade_cash[i] / (t['executions'][0]['shares'] * abs(t['fill']-t['stop'])))
    near(total_long_weight, row['capital']['weight_days'])
    near(segment_weight, row['capital']['segment_weight_days'])
    near(margin, row['concentration']['account_costs']['margin_paid'])
    near(math.fsum(profits.values())-margin, curve['equity'][-1]-1)
    return error, {**profits, 'unassigned_margin': -margin}


def score_audit(ledger, row, x):
    trades, curve = ledger['trades'], ledger['curve']
    caps = funnel.effective_coverage(x['A'], ledger, x['snap']['legs'])
    assert {c['key']: c for c in caps} == row['captures']
    assert sum((c['capture'] or 0) >= .5 for c in caps) == row['capture_count']
    annual, previous = {}, 1.
    for year in YEARS:
        own = [t for t in trades if t['entry'].startswith(year)]
        stats = funnel.trade_stats(own, invested=True)
        ending = max((d, eq) for d, eq in zip(curve['days'], curve['equity']) if d.startswith(year))[1]
        annual[year] = dict(return_=ending/previous-1, segments=sum(c['key'].split(':')[1].startswith(year) for c in caps),
            effective_coverage=statistics.fmean(c['score'] for c in caps if c['key'].split(':')[1].startswith(year)),
            payoff_invested=stats['payoff_invested'], win=stats['win'],
            short_share=sum(t['side'] < 0 for t in own)/len(own))
        annual[year]['return'] = annual[year].pop('return_')
        previous = ending
    assert annual == row['annual']
    assert match_score({'annual': annual}, x['cfg'], YEARS, standard='v4') == row['score']


def behavior_audit(ledger, row, x):
    A, di, ci = x['A'], x['di'], x['ci']
    mode = ARMS[row['arm']]
    closed_longs = []
    for trade in ledger['trades']:
        d, j = di[trade['entry']], ci[trade['code']]
        assert trade['days'] == di[trade['exit']] - d
        if trade['side'] < 0:
            continue
        if trade['why'] != 'end':
            closed_longs.append(trade)
        fill, actual = trade['fill'], trade['stop']
        close, low = price(A, 'close', d, j), price(A, 'low', d, j)
        previous_low = price(A, 'low', d-1, j)
        prior_adr = price(A, 'adr', d-1, j) / 100
        near(fill, close)
        near(actual, min(low, previous_low) if mode else min(low, .99*fill))
        assert 0 < (fill-actual)/fill <= (prior_adr if mode else min(.03, prior_adr/2)) + 1e-12
        assert trade['why'] != 'stop_day0'
        if mode == 'ema':
            assert trade['why'] not in ('stop', 'gap_stop', 'trail', 'trail_open')
        if mode and trade['why'] in ('close_stop', 'trail_open'):
            close_day = di[trade['trail_signal']]
            exit_day = di[trade['exit']]
            assert close_day < exit_day
            assert all(not price(A, 'open', k, j) > 0 for k in range(close_day+1, exit_day))
            near(trade['executions'][-1]['price'], price(A, 'open', exit_day, j))
        if mode and 'risk_budget' in trade:
            size = trade['executions'][0]['shares']
            budget = trade['risk_budget']
            exposure = size*fill
            entry_equity = budget/.005
            settings = row['settings']
            assert size*(fill*(1+settings['buy_cost'])-actual*(1-settings['sell_cost'])) <= budget + 1e-10
            assert exposure <= .30*(entry_equity-exposure*settings['buy_cost']) + 1e-10
            for e in trade['executions']:
                if e['action'] == 'add':
                    assert e['risk_at_stop'] <= trade['risk_budget'] + 1e-10
    for label, side in (('all', 0), ('long', 1), ('short', -1)):
        group = [t for t in ledger['trades'] if not side or t['side'] == side]
        closed = [t for t in group if t['why'] != 'end']
        summary = row['daily_behavior'][label]
        assert len(closed) == summary['closed'] and len(group)-len(closed) == summary['censored']
        near(statistics.median(t['days'] for t in closed), summary['holding'][2])
        for k, actual in enumerate(summary['stop_rates']):
            count = sum(t['days'] <= k and t['why'] in STOPS for t in closed)
            near(count/len(closed), actual)
        widths, atr_widths = [], []
        for t in group:
            width = abs(t['fill']-t['stop'])
            widths.append(width/t['fill'])
            atr = prior_atr(A, di[t['entry']]-1, ci[t['code']])
            if atr:
                atr_widths.append(width/atr)
        near(statistics.fmean(widths), summary['width'])
        if atr_widths:
            near(statistics.fmean(atr_widths), summary['width_atr'])
        assert len(atr_widths) == summary['atr_count']
        assert sum(t['r'] >= 5 for t in closed) == summary['winners_5r']
    stops = [t for t in closed_longs if t['why'] in STOPS]
    return dict(
        stop_signal_3=sum(di[t.get('trail_signal', t['exit'])]-di[t['entry']] <= 3 for t in stops)/len(closed_longs),
        loss_r_under_1=sum(t['r'] < -1 for t in stops),
        loss_r_under_2=sum(t['r'] < -2 for t in stops),
        gap_losses=sum(t['why'] == 'gap_stop' and t['pnl'] < 0 for t in stops),
        trims=sum(e['action'] == 'trim' for t in closed_longs for e in t['executions']),
        adds=sum(e['action'] == 'add' for t in closed_longs for e in t['executions']))


def trace_audit(ledger, x):
    mode = ARMS[ledger['arm']]
    traces = defaultdict(list)
    for data in ledger['code_trace']:
        traces[(data['code'], data['entry'])].append(data)
    A, di, ci = x['A'], x['di'], x['ci']
    for t in ledger['trades']:
        key = t['code'], t['entry']
        if t['side'] < 0 or key not in traces:
            continue
        active, armed, j = t['stop'], False, ci[t['code']]
        records = traces[key]
        for data in records:
            d = di[data['day']]
            px, ema = price(A, 'close', d, j), price(A, 'e9', d, j)
            line = ema if mode == 'structure' else active
            if math.isfinite(line):
                near(data['active'], line)
            else:
                assert data['active'] is None
            assert data['signal'] == (px < line)
            if mode == 'ema' and not data['signal']:
                armed |= px >= t['fill'] + abs(t['fill']-t['stop'])
                atr = prior_atr(A, d, j)
                if armed and atr is not None and math.isfinite(ema):
                    active = max(active, ema - .5*atr)
            assert math.isclose(data['next'], active, rel_tol=2e-8, abs_tol=2e-10), (
                key, data, active, px, t['fill'], t['stop'], ema)
        if t.get('trail_signal'):
            assert records[-1]['signal'] and records[-1]['day'] == t['trail_signal']
    return traces


SAMPLES = {'DN0': ('gap_stop', 'stop', 'trail'),
           'DN-a': ('gap_stop', 'stop', 'trail_open'),
           'DN-b': ('close_stop_initial', 'close_stop_ema', 'trim', 'confirm')}


def first_sample(ledger, traces, label, x, used):
    for trade in sorted(ledger['trades'], key=lambda t: (t['entry'], t['code'])):
        identity = trade['code'], trade['entry']
        if trade['side'] < 0 or identity in used:
            continue
        trace = traces[trade['code'], trade['entry']]
        if label == 'trim':
            holds = any(e['action'] == 'trim' for e in trade['executions'])
        elif label == 'confirm':
            holds = trade['why'] != 'end' and bool(trace) and any(r['next'] > trade['stop'] for r in trace)
        elif label.startswith('close_stop_'):
            holds = trade['why'] == 'close_stop' and bool(trace) and (
                (trace[-1]['active'] > trade['stop']) == (label == 'close_stop_ema'))
        else:
            holds = trade['why'] == label
        if holds:
            used.add(identity)
            break
    else:
        raise ValueError((ledger['arm'], label))
    x_start, x_end = x['di'][trade['entry']], x['di'][trade['exit']]
    j = x['ci'][trade['code']]
    A = x['A']
    focus = set(range(x_start-1, min(x_start+4, x_end+1))) | {x_end}
    focus |= {x['di'][e['time']] for e in trade['executions']}
    if trade.get('trail_signal'):
        focus.add(x['di'][trade['trail_signal']])
    focus |= {x['di'][r['day']] for r in trace[:4]}
    bars = []
    for d in sorted(focus):
        values = [float(A[k][d, j]) for k in ('open', 'high', 'low', 'close', 'e9', 'adr')]
        bars.append([x['days'][d], *[v if math.isfinite(v) else None for v in values], prior_atr(A, d, j)])
    return dict(arm=ledger['arm'], label=label, trade=trade, trace=trace, bars=bars)


def main():
    rows = {}
    for row in map(json.loads, (OUT/'runs.jsonl').read_text().splitlines()):
        key = row['arm'], row['seed'], row['mode'], row['leverage']
        assert key not in rows
        rows[key] = row
    expected = {(a, s, mode, 'L2.8') for a in ARMS for s in SEEDS for mode in ('original', 'removed')}
    expected |= {(a, 0, 'original', 'L1') for a in ARMS}
    assert rows.keys() == expected
    final = json.loads((OUT/'results.json').read_text())
    assert final['accounts'] == 66
    max_error, verified, samples, trace_count, accounting = 0., set(), [], 0, []
    with gzip.open(OUT/'ledgers.jsonl.gz', 'rt') as ledgers, (OUT/'review.json').open('x') as output:
        x = H.load_context()
        for ledger in map(json.loads, ledgers):
            key = (ledger['arm'], ledger['seed'], 'removed' if ledger['excluded'] else 'original', ledger['leverage'])
            assert key not in verified
            verified.add(key)
            row = rows[key]
            assert H.J.Q.digest([ledger['trades'], ledger['curve']]) == row['ledger_sha256'] == ledger['sha256']
            error, buckets = cash_audit(ledger, row, x)
            max_error = max(max_error, error)
            score_audit(ledger, row, x)
            derived = behavior_audit(ledger, row, x)
            accounting.append(dict(arm=key[0], seed=key[1], mode=key[2], leverage=key[3], pnl=buckets, **derived))
            if key[1:] == (0, 'original', 'L2.8'):
                traces = trace_audit(ledger, x)
                trace_count += len(ledger['code_trace'])
                used = set()
                samples += [first_sample(ledger, traces, label, x, used) for label in SAMPLES[key[0]]]
        assert verified == expected and len(samples) == 10
        for mode, arms in final['comparisons'].items():
            for arm, result in arms.items():
                for seed, paired in zip(SEEDS, result['pairs'], strict=True):
                    current, base = (rows[a, seed, mode, 'L2.8'] for a in (arm, 'DN0'))
                    assert current['excluded'] == base['excluded']
                    new_pair = compare((Manifest.from_dict(current['manifest']), current),
                                       (Manifest.from_dict(base['manifest']), base), lambda r: r['score']['score'])
                    assert paired == new_pair
        payload = dict(accounts=len(verified), max_cash_error=max_error, trace_count=trace_count,
                       samples=samples, accounting=accounting, selection_end=max(x['days']))
        json.dump(payload, output, ensure_ascii=False, allow_nan=False)
        output.write('\n')
        print(f'{len(verified)} accounts, cash error {max_error:.3g}, {trace_count} close decisions, {len(samples)} trades')


if __name__ == '__main__':
    main()
