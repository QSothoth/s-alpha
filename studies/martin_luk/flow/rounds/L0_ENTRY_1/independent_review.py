"""Independently rebuild the four preregistered C1 paths from daily bars."""
import argparse
from collections import defaultdict
import json
import math
import os
from pathlib import Path
import statistics

OUT = Path('/root/replication-jobs/martin-l0-1')


def near(a, b):
    assert math.isclose(a, b, rel_tol=0, abs_tol=1e-9), (a, b)
    return abs(a-b)


def trade_key(trade):
    return trade['code'], trade['entry']


def initial_room(weight, equity, held, commission):
    return (weight*equity-held)/(1+weight*commission)


def ledger_context(data):
    """Build pre-transaction capital from chronological booked cash flows."""
    rules, account = data['rules'], data['account']
    buy, sell = rules['buy_cost'], rules['sell_cost']
    trades = {trade_key(t): t for t in account['trades']}
    assert len(trades) == len(account['trades']) and all(t['side'] == 1 for t in trades.values())
    order = {(r['code'], r['day']): i for i, r in enumerate(account['attempts']) if r['reason'] == 'filled'}
    assert order.keys() == trades.keys()
    days = {d: i for i, d in enumerate(data['days'])}
    by_day = defaultdict(list)
    for key, trade in trades.items():
        for i, event in enumerate(trade['executions']):
            action = event['action']
            if action != 'end':
                phase = 0 if action == 'gap_stop' else 2 if action == 'entry' else 1
                by_day[event['time']].append((phase, order[key], i, key, event))
    cash, prior_gross, prior_equity = 1., 0., 1.
    held, positions_cash, latest, before, management = {}, {}, {}, {}, {}
    confirmed = set()
    equity_error = 0.
    curve = dict(zip(account['curve']['days'], account['curve']['equity'], strict=True))

    def gross():
        return math.fsum(shares * latest[key[0]] for key, shares in held.items())

    def state():
        exposure = gross()
        trial_risk = math.fsum(shares*abs(trades[key]['fill']-trades[key]['stop']) for key, shares in held.items()
            if key not in confirmed or positions_cash[key]+shares*latest[key[0]]*(1-sell) <= 0)
        return cash+exposure, exposure, trial_risk

    for day, d in days.items():
        for code, price in data['marks'].items():
            if price[d] is not None:
                latest[code] = price[d]
        if day not in curve:
            continue
        cash -= max(0, prior_gross-prior_equity)*rules['margin_rate']/252
        for phase, _, _, key, event in sorted(by_day[day]):
            if phase == 2 and day not in management:
                management[day] = state()
            qty, price, action = event['shares'], event['price'], event['action']
            if action in ('entry', 'add'):
                near(price, latest[key[0]])
                before[key, day, action] = state()
                delta, flow = qty, -qty*price*(1+buy)
                if action == 'add':
                    confirmed.add(key)
            else:
                delta, flow = -qty, qty*price*(1-sell)
            cash += flow
            positions_cash[key] = positions_cash.get(key, 0.)+flow
            held[key] = held.get(key, 0.)+delta
            if held[key] < 1e-12:
                near(held.pop(key), 0.)
                near(positions_cash.pop(key), trades[key]['pnl'])
        prior_gross = gross()
        prior_equity = cash+prior_gross
        if day not in management:
            management[day] = state()
        equity_error = max(equity_error, near(prior_equity, curve[day]))
    return trades, before, management, equity_error


def replay_trade(data, key, before, management):
    code, entry = key
    r, days, bars = data['rules'], data['days'], data['bars'][code]
    start = days.index(entry)
    buy, sell = r['buy_cost'], r['sell_cost']
    assert r['joint_search'] and r['proof_risk'] and r['probe_hard_mult'] == 1
    assert r['trail'] == 'e9' and r['trail_confirm_days'] == 1 and r['stop_ema_buffer'] < 0
    assert not any(r[k] for k in ('breakeven_r','stop_slip_r','add_after_entries','trail_next_open',
                                  'climax_exit','max_days','nft_days','proof_trail','winner_ema_stop'))
    ema9 = []
    level = None
    for close in bars['close']:
        if close is not None:
            level = close if level is None else .2*close+.8*level
        ema9.append(level)

    history = [hi/lo-1 for hi, lo in zip(bars['high'][start-20:start], bars['low'][start-20:start], strict=True)
               if hi is not None and lo is not None and lo > 0]
    cap = min(.05, statistics.fmean(history)/2) if len(history) == 20 else .05
    entry_price = bars['close'][start]
    width = max(.01, min(cap, 1-bars['low'][start]/entry_price))
    stop0 = entry_price*(1-width)
    unit = entry_price-stop0
    equity, gross, trial_risk = before[key, entry, 'entry']
    target_notional = initial_room(.015, equity, 0, buy)
    size = min(target_notional, initial_room(r['max_gross'], equity, gross, buy),
               min(r['risk'], .005)*equity/(width + buy + stop0/entry_price*sell),
               (r['trial_pool_risk']*equity-trial_risk)/width)/entry_price
    admission_weight = size*entry_price/(equity-size*entry_price*buy)
    budget = min(r['joint_budget_mult']*size*unit, .005*equity)
    shares = cash = 0.
    stop = stop0
    levels = [entry_price + multiple*unit for multiple in r['trims']]
    added = 0
    armed = r['arm_trail_on_entry'] and entry_price > ema9[start]
    executions = []

    def transact(day, action, price, quantity):
        nonlocal cash, shares
        buy_order = action in ('entry', 'add')
        delta = quantity if buy_order else -quantity
        cash += -delta*price - quantity*price*(buy if buy_order else sell)
        shares += delta
        executions.append(dict(time=day, action=action, price=price, shares=quantity))
        if action == 'add':
            executions[-1]['stop'] = stop

    transact(entry, 'entry', entry_price, size)
    for d in range(start+1, len(days)):
        day = days[d]
        opening, high, low, close = (bars[k][d] for k in ('open', 'high', 'low', 'close'))
        if opening is None:
            continue
        assert all(v is not None for v in (high, low, close))
        if opening <= stop:
            transact(day, 'gap_stop', opening, shares)
            break
        reach = opening if low <= stop else high
        while levels and reach >= levels[0]:
            transact(day, 'trim', max(opening, levels.pop(0)), size*r['trim_frac'])
        if low <= stop:
            transact(day, 'stop', stop, shares)
            break
        if close < stop and (not added or r['confirmed_close_stop']):
            transact(day, 'close_stop', close, shares)
            break
        if close > ema9[d]:
            armed = True
        if armed and close < ema9[d]:
            transact(day, 'trail', close, shares)
            break
        required = r['joint_confirm_r'] + added*r['joint_add_spacing_r']
        location = (close-low)/(high-low) if high > low else 0.
        if (added < r['joint_add_steps'] and d-start >= r['joint_confirm_days'] and
                close >= entry_price + required*unit and location >= r['joint_confirm_position'] and
                cash + shares*close*(1-sell) > 0):
            equity, gross, _ = before.get((key, day, 'add'), management[day])
            stage = (added+1)/r['joint_add_steps']
            target = admission_weight+(r['winner_target_weight']-admission_weight)*stage
            value = min(initial_room(target, equity, shares*close, buy),
                        initial_room(r['max_position'], equity, shares*close, buy),
                        initial_room(r['max_gross'], equity, gross, buy))
            extra = value/close
            if value > .001*equity:
                next_stop = max(stop, (value*(1+buy)-cash-budget)/((shares+extra)*(1-sell)))
                if next_stop < close:
                    stop = next_stop
                    transact(day, 'add', close, extra)
                    added += 1
    near(shares, 0.)
    return dict(fill=entry_price, stop=stop0, why=executions[-1]['action'], exit=executions[-1]['time'],
                pnl=cash, r=cash/(size*unit), risk_budget=budget, executions=executions)


def verify(data):
    trades, before, management, equity_error = ledger_context(data)
    reviews = []
    for key in map(tuple, data['selected']):
        expected = trades[key]
        rebuilt = replay_trade(data, key, before, management)
        assert (rebuilt['exit'], rebuilt['why']) == (expected['exit'], expected['why'])
        errors = {field: near(rebuilt[field], expected[field]) for field in ('fill', 'stop', 'pnl', 'r', 'risk_budget')}
        for got, want in zip(rebuilt['executions'], expected['executions'], strict=True):
            assert (got['time'], got['action']) == (want['time'], want['action'])
            for field in ('price', 'shares', 'stop'):
                if field in got:
                    error = near(got[field], want[field])
                    name = 'execution_' + field
                    errors[name] = max(error, errors.get(name, 0.))
        reviews.append(dict(code=key[0], entry=key[1], errors=errors, **rebuilt))
    return dict(equity_max_error=equity_error, trades=reviews)


if __name__ == '__main__':
    if os.environ.get('RFLOW_SELECTION_ONLY') != '1':
        raise SystemExit('RFLOW_SELECTION_ONLY=1 is required')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, default=OUT)
    directory = parser.parse_args().directory
    data = json.loads((directory/'independent-inputs.json').read_text())
    assert data['days'][-1] <= '2025-12-31'
    review = verify(data)
    (directory/'independent-results.json').write_text(json.dumps(review, indent=2)+'\n')
    print(json.dumps(review))
