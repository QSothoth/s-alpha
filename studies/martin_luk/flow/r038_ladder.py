"""R038 bounded holding ladder; future segment windows are diagnostic only."""
from collections import Counter, defaultdict
from dataclasses import asdict
import math
import resource

import numpy as np

from studies.martin_luk.flow import r036_benchmark as P

R = P.R
BASE = P.FLOW / 'rounds/R036_EXEC'
OUT = P.FLOW / 'rounds/R038'


def setup():
    P.OUT = OUT
    return P.setup()


def buy_points(A, d, j):
    """Completed daily bars: prior-high breakout or EMA touch and reclaim."""
    if d < 1:
        return []
    c, low = float(A['close'][d, j]), float(A['low'][d, j])
    if not math.isfinite(c + low) or min(c, low) <= 0:
        return []
    points = []
    if c > A['high'][d - 1, j]:
        points.append('pdh')
    for name in ('e9', 'e21'):
        if low <= A[name][d, j] < c:
            points.append(name)
    return points


def entry_days(account, legs):
    output = {}
    for g in legs:
        own = [t for t in account['trades'] if t['side'] > 0 and t['code'] == g['code']
               and t['entry'] <= g['peak_date'] and t['exit'] >= g['first_date']]
        assert own, g['key']
        output[g['key']] = min(t['entry'] for t in own)
    return output


def account(A, snap, rows, rules, level, actual=None, retry=False):
    """Keep R036 oracle resources/top-up fixed while adding exactly named exits.

    Levels 1-3 use the original E6c stop, never a proof/budget-raised stop.
    D25's add/stop feedback and ranked retries enter only at level 4 (saved).
    """
    days, codes = list(map(str, A['days'])), list(map(str, A['codes']))
    di, ci = {v: i for i, v in enumerate(days)}, {v: i for i, v in enumerate(codes)}
    starts, events, definitions = defaultdict(list), defaultdict(list), {}
    for g in snap['legs']:
        day = actual[g['key']] if actual else g['first_date']
        j = ci[g['code']]
        end = next((k for k in range(g['peak'] + 1, len(days))
                    if A['close'][k, j] < A['e9'][k, j]), len(days) - 1)
        definitions[g['key']] = dict(code=g['code'], day=day, side=1, end=end,
            peak=g['peak'], segment=True, order=P.forced(A, day, g['code']))
        starts[di[day]].append(g['key'])
    covered = {(g['first_date'], g['code']) for g in snap['legs']}
    for row in rows:
        day, code = row['entry_date'], 'US.' + row['ticker']
        if not day or (day, code) in covered:
            continue
        side = 1 if row['side'] == 'long' else -1
        key = day + ':' + code + ':' + row['side']
        if key in definitions:
            continue
        trade = P.unit_path(A, snap, rules, day, code, side)
        remaining = trade['executions'][0]['shares']
        definitions[key] = dict(code=code, day=day, side=side, end=di[trade['exit']],
            segment=False, order=P.forced(A, day, code, side))
        starts[di[day]].append(key)
        for event in trade['executions'][1:]:
            if event['action'] == 'add':
                remaining += event['shares']
            elif event['action'] != 'end':
                events[di[event['time']]].append((key, dict(event,
                    fraction=min(1., event['shares'] / remaining))))
                remaining -= event['shares']
    cash, held, trades, attempts, curve = 1., {}, [], [], []
    stopped = {}

    def equity(d):
        return cash + sum(q['side'] * q['size'] * float(A['close'][d, ci[q['code']]])
                          for q in held.values())

    def gross(d):
        return sum(q['size'] * float(A['close'][d, ci[q['code']]]) for q in held.values())

    def transact(q, d, shares, price, action):
        nonlocal cash
        buy = action in ('entry', 'add')
        fee = rules.buy_cost if (q['side'] > 0) == buy else rules.sell_cost
        flow = ((-q['side'] if buy else q['side']) - fee) * shares * price
        cash += flow
        q['cash'] += flow
        q['size'] += shares * (1 if buy else -1)
        if buy:
            q['invested'] += shares * price
        q['executions'].append(dict(time=days[d], action=action, price=float(price), shares=shares))

    def finish(key, d, price, why):
        q = held[key]
        transact(q, d, q['size'], price, why)
        q.update(exit=days[d], why=why, pnl=q['cash'], days=d - di[q['entry']],
                 ret=q['cash'] / q['initial_value'], ret_invested=q['cash'] / q['invested'],
                 r=q['cash'] / q['unit'])
        trades.append(q)
        stopped[key] = d
        del held[key]

    start_d = di['2024-01-02']
    for d in range(start_d, len(days)):
        if d > start_d:
            for q in held.values():
                if q['side'] < 0:
                    fee = q['size'] * float(A['close'][d - 1, ci[q['code']]]) * rules.borrow_rate / 252
                    cash -= fee
                    q['cash'] -= fee
            borrowing = max(0., sum(q['size'] * float(A['close'][d - 1, ci[q['code']]])
                                   for q in held.values() if q['side'] > 0) - equity(d - 1))
            cash -= borrowing * rules.margin_rate / 252
        for key, event in events[d]:
            if key not in held:
                continue
            q = held[key]
            amount = q['size'] * event['fraction']
            if amount >= q['size'] - 1e-12:
                finish(key, d, event['price'], event['action'])
            else:
                transact(q, d, amount, event['price'], event['action'])
        for key in list(held):
            q, info = held[key], definitions[key]
            j = ci[q['code']]
            price = float(A['close'][d, j])
            if info['segment'] and d > di[q['entry']]:
                opening, low = float(A['open'][d, j]), float(A['low'][d, j])
                stopped_now = level >= 1 and low <= q['stop']
                if level >= 1 and opening <= q['stop']:
                    finish(key, d, opening, 'gap_stop')
                    continue
                if level >= 3:
                    for r in (3, 5):
                        target = q['fill'] + r * (q['fill'] - q['stop'])
                        if r not in q['trimmed'] and (opening if stopped_now else A['high'][d, j]) >= target:
                            transact(q, d, .15 * q['initial_shares'], max(opening, target), 'trim')
                            q['trimmed'].append(r)
                if stopped_now:
                    finish(key, d, q['stop'], 'stop')
                    continue
                if level >= 2:
                    if price > A['e9'][d, j]:
                        q['armed'] = True
                    elif q['armed'] and price < A['e9'][d, j]:
                        finish(key, d, price, 'trail')
                        continue
            if info['segment'] and d == info['end']:
                finish(key, d, price, 'oracle_post9')
            elif q['side'] > 0 and d > di[q['entry']] and not q['added'] and q['cash'] + q['size'] * price * (1 - rules.sell_cost) > 0:
                eq = equity(d)
                amount = min(.30 * eq / price - q['size'], (2.8 * eq - gross(d)) / (price * (1 + 2.8 * rules.buy_cost)))
                if amount * price > .001 * eq:
                    transact(q, d, amount, price, 'add')
                    q['added'] = True
        offered = list(starts[d])
        if retry:
            offered += [key for key, exit_d in stopped.items() if key not in held and
                        definitions[key]['segment'] and d > exit_d and d <= definitions[key]['peak']
                        and buy_points(A, d, ci[definitions[key]['code']])]
        new_longs = 0
        for key in offered:
            info = definitions[key]
            code, side = info['code'], info['side']
            order = P.forced(A, days[d], code, side) if key in stopped else info['order']
            reason = ('same_code' if any(q['code'] == code for q in held.values()) else
                      'max_open' if len(held) >= 11 else 'daily_long' if side > 0 and new_longs >= 4 else None)
            eq, price, stop = equity(d), order[3], order[4]
            weight = .25 if side > 0 else min(.50, .005 / (abs(price - stop) / price))
            fee = rules.buy_cost if side > 0 else rules.sell_cost
            val = min(weight * eq, max(0., (2.8 * eq - gross(d)) / (1 + 2.8 * fee)))
            if val <= .001 * eq:
                reason = reason or 'risk_or_gross'
            attempts.append(dict(day=days[d], code=code, side=side, kind=order[5], reason=reason or 'filled'))
            if reason:
                continue
            q = dict(code=code, side=side, kind=order[5], entry=days[d], fill=price, stop=stop,
                cash=0., size=0., invested=0., initial_value=val, initial_shares=val / price,
                unit=val / price * abs(price - stop), executions=[], added=False, trimmed=[],
                armed=price > A['e9'][d, ci[code]])
            held[key] = q
            transact(q, d, val / price, price, 'entry')
            new_longs += side > 0
        curve.append(equity(d))
        assert curve[-1] > 0
    for key in list(held):
        finish(key, len(days) - 1, float(A['close'][-1, ci[held[key]['code']]]), 'end')
    return dict(curve=dict(days=days[start_d:], equity=curve), trades=trades, attempts=attempts)


def segment_amounts(A, account, rules, legs):
    result = {g['key']: dict.fromkeys(P.YEARS, 0.) for g in legs}
    for trade in account['trades']:
        if trade['side'] < 0:
            continue
        own = [g for g in legs if g['code'] == trade['code']]
        for d, day, pnl, _ in P.D.daily_trade(A, trade, rules):
            for g in own:
                if g['first'] <= d <= g['peak']:
                    result[g['key']][day[:4]] += pnl
    return result


def retries(A, snap, d25, native):
    from studies.martin_luk import rflow_likelihood as likelihood
    cube = np.load(P.FLOW / 'rounds/R028/work/likelihood-features.npy', mmap_mode='r')
    ci = {str(c): j for j, c in enumerate(A['codes'])}
    di = {str(d): i for i, d in enumerate(A['days'])}
    entries = {(t['entry'], t['code']) for t in d25['trades'] if t['side'] > 0}
    offered = {(d, e[1]) for d, row in enumerate(native) for e in row if e[2] > 0}
    details, exits = [], []
    for g in snap['legs']:
        own = [t for t in d25['trades'] if t['side'] > 0 and t['code'] == g['code'] and
               g['first_date'] <= t['exit'] < g['peak_date'] and t['why'] in ('stop', 'gap_stop', 'close_stop', 'trail')]
        for trade in own:
            exits.append(dict(key=g['key'], entry=trade['entry'], exit=trade['exit'], why=trade['why']))
        for d in range(g['first'] + 1, g['peak'] + 1):
            prior = [t for t in own if t['exit'] < str(A['days'][d])]
            points = buy_points(A, d, ci[g['code']])
            if not prior or not points:
                continue
            day = str(A['days'][d])
            holding = any(t['side'] > 0 and t['code'] == g['code'] and t['entry'] < day < t['exit']
                          for t in d25['trades'])
            details.append(dict(key=g['key'], day=day, points=points, holding=holding,
                last_exit=max(t['exit'] for t in prior), h4_top5=g['code'] in A['_focus_picks'].get(day, []),
                h4_basic=bool(cube[d, ci[g['code']], likelihood.FI['basic']] == 1),
                offered=(d, ci[g['code']]) in offered, filled=(day, g['code']) in entries))
    return dict(exits=exits, signals=details, counts=dict(
        exits=len(exits), signals=len(details), flat_signals=sum(not x['holding'] for x in details),
        flat_not_top5=sum(not x['holding'] and not x['h4_top5'] for x in details),
        flat_eligible_ranked_out=sum(not x['holding'] and x['h4_basic'] and not x['h4_top5'] for x in details),
        flat_ineligible=sum(not x['holding'] and not x['h4_basic'] for x in details),
        flat_filled=sum(not x['holding'] and x['filled'] for x in details)))


def run():
    A, snap, cfg, pins = setup()
    B = P.with_etf(A)
    rows, digest = P.ledger()
    saved = R.P.read(BASE / 'work/D25-L2.8-level0.json')
    d25, rules = saved['account'], R.wf05_engine.Rules(**saved['rules'])
    native, _, _ = P.D.D.native_book(A, snap, P.D.D.configuration(snap, cfg, 'H4', 'L2.8'), 'H4')
    actual = entry_days(d25, snap['legs'])
    entries = [dict(key=g['key'], segment_first=g['first_date'], d25_first=actual[g['key']],
                    different=g['first_date'] != actual[g['key']]) for g in snap['legs']]
    upper_rules = R.wf05_engine.Rules(**R.P.read(BASE / 'work/complete-post9-L2.8.json')['rules'])
    cases = {}
    for name, level, dates, retry in [('0', 0, None, False), ('0p', 0, actual, False)] + [
            (str(n) + ('r' if retry else ''), n, actual, retry) for n in (1, 2, 3) for retry in (False, True)]:
        ac = account(B, snap, rows, upper_rules, level, dates, retry)
        if name == '0':
            expected = R.P.read(BASE / 'work/complete-post9-L2.8.json')['account']
            np.testing.assert_allclose(ac['curve']['equity'], expected['curve']['equity'], atol=1e-10)
        cases[name] = P.summarize(B, snap, cfg, ac, upper_rules)
        P.write(f'work/ladder-{name}.json', dict(account=ac, rules=asdict(upper_rules)))
        print('ladder', name, cases[name]['score']['score'], cases[name]['layers']['annual']['all']['counts']['capture'], flush=True)
    cases['4'] = R.P.read(BASE / 'execution.json')['D25']['L2.8']['0']
    upper = R.P.read(BASE / 'work/complete-post9-L2.8.json')['account']
    amounts = [segment_amounts(B, ac, asdict(upper_rules) if i == 0 else saved['rules'], snap['legs'])
               for i, ac in enumerate((upper, d25))]
    captures = [{g['key']: g['capture'] for g in row['layers']['segments']}
                for row in (cases['0'], cases['4'])]
    gaps = [dict(key=g['key'], year=g['first_date'][:4], upper_amount=amounts[0][g['key']],
        d25_amount=amounts[1][g['key']], amount_gap={y: amounts[0][g['key']][y] - amounts[1][g['key']][y] for y in P.YEARS},
        upper_capture=captures[0][g['key']], d25_capture=captures[1][g['key']],
        capture_gap=captures[0][g['key']] - captures[1][g['key']]) for g in snap['legs']]
    gaps.sort(key=lambda x: sum(x['amount_gap'].values()), reverse=True)
    retry_result = retries(A, snap, d25, native)
    P.write('diagnosis.json', dict(cases=cases, entries=entries, segment_gaps=gaps, retries=retry_result,
        frozen_inputs=pins, selection_ledger_sha256=digest, holdout=None,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024))


if __name__ == '__main__':
    run()
