"""Attribute C1's saved proof orders and follow their share lots without replay."""
from collections import Counter, defaultdict
import json
from math import isfinite
from pathlib import Path
from statistics import median, quantiles

from studies.martin_luk.flow.rounds.EX7 import accounts
from studies.martin_luk.flow.rounds.EX8.split import ledgers, read
from studies.trader_replication.execution import notional_room

OUT = Path('/root/replication-jobs/ex9')
JOBS = OUT.parent
Q = accounts.Q
near = accounts.accounting.near
BUY = {'entry', 'add'}


def order_loss(event, target, row, close_floor):
    price, equity, held, gross = (event[k] for k in ('price', 'equity', 'held', 'gross'))
    fee = row['settings']['buy_cost']
    status = event['status']
    rooms = event.get('rooms')
    if rooms is None:
        assert status == 'open_below_protection'
        rooms = dict(
            stage_target=notional_room(target, equity, held, fee),
            single_cap=notional_room(row['settings']['max_position'], equity, held, fee),
            gross=notional_room(row['settings']['max_gross'], equity, gross, fee))
    request = max(0., rooms['stage_target'])
    remaining = request
    losses = {}

    def cap(reason, allowance):
        nonlocal remaining
        allowed = max(0., min(remaining, allowance))
        if remaining > allowed + 1e-12:
            losses[reason] = remaining - allowed
        remaining = allowed

    cap('single_cap', rooms['single_cap'])
    cap('gross', rooms['gross'])
    gate = []
    if status == 'open_below_protection':
        if price <= close_floor:
            gate.append('protection')
        if price <= event['basis']:
            gate.append('average_cost')
        if price <= event['floor']:
            gate.append('frozen_floor')
        assert gate
        cap('protection' if 'protection' in gate else 'average_cost', 0.)
    elif remaining <= .001 * equity:
        cap('minimum', 0.)
    else:
        cap('add_risk', rooms['add_risk'])
        if status == 'risk_full':
            cap('minimum', 0.)
    near(event['amount'], remaining)
    near(request, event['amount'] + sum(losses.values()))
    return request, losses, gate, rooms


def trace_trade(trade, orders, stops, confirms, context, equity, row, segment):
    code, entry = (trade[k] for k in ('code', 'entry'))
    A, di, ci, days = (context[k] for k in ('A', 'di', 'ci', 'days'))
    j = ci[code]
    actions = defaultdict(list)
    for event in trade['executions']:
        actions[event['time']].append(event)
    opens = {e['day']: (e, next_e['day'] if next_e else None)
             for e, next_e in zip(orders, [*orders[1:], None], strict=True)}
    assert len(opens) == len(orders)
    sell, buy = (row['settings'][k] for k in ('sell_cost', 'buy_cost'))
    targets = row['proof_policy']['targets']
    initial_stop = stop = trade['stop']
    stop_source = 'initial_protection'
    fill = trade['fill']
    risk = fill - initial_stop
    shares = cash = 0.
    mark = fill
    open_gap = None
    armed = False
    lots = []
    results = {}
    path = []

    for d in range(di[entry], di[trade['exit']] + 1):
        day = str(days[d])
        pending = opens.get(day)
        if pending:
            event, next_open = pending
            opened = results[event['proof_day']]
            near(event['price'], float(A['open'][d, j]))
            near(event['held'], shares*event['price'])
            near(event['stop'], max(opened['pre_cost_floor'], event['basis']))
            request, losses, gate, rooms = order_loss(event, opened['target'], row, opened['pre_cost_floor'])
            actual = event['amount']
            opened.update(event, request=request, losses=losses, gate=gate, rooms=rooms,
                          weight_before=shares*event['price']/event['equity'],
                          weight_after=(event['held']+actual)/(event['equity']-actual*buy),
                          projected_losses={k: dict(amount=v, weight_days=0., segment_weight_days=0.)
                                            for k, v in losses.items()},
                          filled_shares=0., close_sessions=0, share_weighted_sessions=0., disposals=[])
            open_gap = (opened, next_open, 1.)
            if event['status'] == 'filled':
                near(actual, sum(e['shares']*e['price'] for e in actions[day] if e['action'] == 'add'))
                # The cost floor moves the risk bound outward when it raises protection.
                floor = opened['pre_cost_floor']
                f = row['proof_policy']['risk_fraction']
                old_room = ((f*event['equity'] + cash + shares*floor*(1-sell)) /
                            (1+buy - floor/event['price']*(1-sell) + f*buy))
                assert old_room <= rooms['add_risk'] + 1e-10
                opened['risk_room_without_cost_floor'] = old_room

        for event in actions[day]:
            action, amount, price = (event[k] for k in ('action', 'shares', 'price'))
            if action in BUY:
                shares += amount
                cash -= amount * price * (1+buy)
                if action == 'add':
                    assert pending and opened['status'] == 'filled' and opened['proof_day'] == event['proof_day']
                    near(event['weight_after'], opened['weight_after'])
                    near(event['stop_before'], stop)
                    if event['stop'] > stop + 1e-10:
                        stop_source = 'cost_protection'
                    stop = event['stop']
                    opened['filled_shares'] = amount
                    lots.append([opened, amount])
            elif action != 'end':
                ratio = min(1., amount / shares)
                shares -= amount
                cash += amount * price * (1-sell)
                if open_gap is not None:
                    change, until, left = open_gap
                    open_gap = (change, until, left * (1-ratio))
                for lot in lots:
                    event_result, left = lot
                    if left <= 1e-14:
                        continue
                    signal = stops.get(trade.get('trail_signal'))
                    reason = action
                    if action.startswith('close_stop') and signal:
                        reason = 'ema21' if signal['next'] is None else stop_source
                    removed = left * ratio
                    lot[1] -= removed
                    event_result['disposals'].append(dict(day=day, reason=reason, price=price,
                                                          shares=removed, amount=removed*price,
                                                          sessions=event_result['close_sessions']))

        closing = float(A['close'][d, j])
        if isfinite(closing) and closing > 0.:
            mark = closing
        trace = stops.get(day)
        if trace and not trace['signal']:
            armed |= closing >= fill + risk
        if trace and not trace['signal'] and armed:
            atr = accounts.accounting.prior_atr(A, d, j)
            if atr is not None:
                ema_floor = float(A['e9'][d, j]) - .5*atr
                if ema_floor > stop + 1e-10:
                    stop_source = 'ema9_atr_protection'
                stop = max(stop, ema_floor)
        if day in confirms:
            confirmation = confirms[day]
            ema_floor = float(A['e9'][d, j]) - .5*accounts.accounting.prior_atr(A, d, j)
            results[day] = dict(confirmation=confirmation, target=targets[confirmation['stage']-1],
                                pre_cost_floor=max(stop, ema_floor))
        if open_gap:
            change, until, left = open_gap
            assert until is None or day < until
            for loss in change['projected_losses'].values():
                weight = loss['amount'] / change['price'] * left * mark / equity[day]
                loss['weight_days'] += weight
                if (code, day) in segment:
                    loss['segment_weight_days'] += weight
        for result, left in lots:
            if left > 1e-14:
                result['close_sessions'] += 1
                result['share_weighted_sessions'] += left / result['filled_shares']
        path.append(dict(day=day, open=float(A['open'][d, j]), close=closing, shares=max(shares, 0.),
                         weight=max(shares, 0.)*mark/equity[day], line=trace, actions=actions[day],
                         added_left={result['proof_day']: left for result, left in lots}))

    for result, left in lots:
        result['remaining_shares'] = left
        near(result['filled_shares'], left + sum(e['shares'] for e in result['disposals']))
    assert len(results) == len(orders)
    for result in results.values():
        result['exit'], result['exit_signal'] = trade['exit'], trade.get('trail_signal')
        result['remaining_shares'] = result.get('remaining_shares', 0.)
    return list(results.values()), path


def distribution(weights):
    q25, _, q75 = quantiles(weights, n=4, method='inclusive')
    return dict(n=len(weights), p25=q25, median=median(weights), p75=q75,
                within_1_2=sum(.01 <= w <= .02 for w in weights))


def inspect(ledger, row, context):
    summary, exits = defaultdict(Counter), defaultdict(Counter)
    events, paths, entries = [], {}, []
    proof, traces, confirms = defaultdict(list), defaultdict(dict), defaultdict(dict)
    for e in ledger['proof_attempts']:
        proof[e['code'], e['entry']].append(e)
    for e in ledger['stop_trace']:
        traces[e['code'], e['entry']][e['day']] = e
    for e in ledger['capital_trace']:
        if e['status'] == 'queued':
            confirms[e['code'], e['entry']][e['day']] = e
    settings = row['settings']
    admissions = {(e['code'], e['day']): e for e in ledger['attempts']
                  if e['reason'] == 'filled' and e.get('side') == 1 and 'equity' in e}
    curve = ledger['curve']
    equity = dict(zip(curve['days'], curve['equity'], strict=True))
    segments = accounts.segment_days(context)
    for trade in ledger['trades']:
        if trade['side'] < 0:
            continue
        code, entry = ident = (trade['code'], trade['entry'])
        initial = trade['executions'][0]
        admission = admissions.pop(ident)
        value = initial['shares']*initial['price']
        near(value, admission['amount'])
        weight = value/(admission['equity']-value*settings['buy_cost'])
        entries.append(dict(code=code, entry=entry, kind=trade['kind'], phase=admission['phase'],
                            weight=weight, amount=value, equity=admission['equity'], stop_pct=trade['risk_pct'],
                            budget=trade['risk_budget']))
        orders = proof.pop(ident, [])
        if not orders:
            continue
        c = confirms.pop(ident)
        assert set(c) == {e['proof_day'] for e in orders}
        for e in orders:
            assert context['di'][e['day']] == context['di'][e['proof_day']] + 1
        results, paths[ident] = trace_trade(trade, orders, traces[ident], c, context, equity, row, segments)
        for item in results:
            item['leverage'] = row['leverage']
            for reason, loss in item['projected_losses'].items():
                summary[reason].update(loss)
                summary[reason]['events'] += 1
            for disposal in item['disposals']:
                exits[disposal['reason']].update({k: disposal[k] for k in ('shares', 'amount')})
                exits[disposal['reason']]['lots'] += 1
            if item['remaining_shares'] > 1e-14:
                exits['end_mark']['shares'] += item['remaining_shares']
                exits['end_mark']['lots'] += 1
            events.append(item)
    assert not admissions and not proof and not confirms
    assert len(events) == len(ledger['proof_attempts'])
    status = Counter(e['status'] for e in events)
    assert dict(status) == row['proof']
    filled = [e for e in events if e['status'] == 'filled']
    totals = dict(losses=dict(summary), exits=dict(exits), status=dict(status),
                  binding=dict(Counter(min(e['rooms'], key=e['rooms'].get) for e in filled)),
                  stages={stage: dict(Counter(e['status'] for e in events if e['stage'] == stage))
                          for stage in (1, 2)},
                  first=distribution([e['weight'] for e in entries]),
                  held_days=distribution([e['close_sessions'] for e in filled]),
                  share_weighted_median=median(e['share_weighted_sessions'] for e in filled),
                  queue_checks=dict(Counter(e['status'] for e in ledger['capital_trace'])))
    return totals, events, paths, entries


def main():
    baseline_path = JOBS/'ex6/baseline.json'
    original_path = JOBS/'ex5/ledgers.jsonl.gz'
    baseline = read(baseline_path)
    exact = {r['leverage']: r for r in ledgers(original_path, ('C1',)) if r['pool'] == 'L0'}
    context = accounts.dk2.open_selection()
    Q.OUT = OUT
    assert context['pins'] == baseline['pins']
    local = accounts.H.J.level_zero(context)
    local = dict(local, ci={str(code): j for j, code in enumerate(local['A']['codes'])})
    summary, combined, audit = {}, defaultdict(Counter), {}
    with ((OUT/'events.jsonl').open('x') as rows, (OUT/'entries.jsonl').open('x') as first):
        for lev, saved in baseline['baselines'].items():
            row, ledger = saved['row'], saved['ledger']
            assert row['ledger_sha256'] == ledger['sha256'] == exact[lev]['sha256']
            assert Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256']
            for key in ('proof_attempts', 'stop_trace'):
                ref = exact[lev][key]
                assert len(ref) == len(ledger[key])
                assert all(a == {k: b[k] for k in a} for a, b in zip(ref, ledger[key], strict=True))
            summary[lev], events, paths, entries = inspect(ledger, row, local)
            for reason, values in summary[lev]['losses'].items():
                combined[reason].update(values)
            results_sorted = sorted(events, key=lambda e: (e['proof_day'], e['code'], e['entry']))
            for e in results_sorted:
                accounts.dn.write_row(rows, e)
            for e in entries:
                accounts.dn.write_row(first, dict(e, leverage=lev))
            audit[lev] = (results_sorted, paths)
    target = max(combined, key=lambda k: (combined[k]['weight_days'], k))
    results = dict(by_leverage=summary, combined=combined, target=target, sources={
        str(baseline_path): Q.sha(baseline_path), str(original_path): Q.sha(original_path),
        str(Path(__file__).relative_to(Path.cwd())): Q.sha(__file__)},
        pins=baseline['pins'], rss_mib=accounts.ex5.resources(OUT))
    with (OUT/'funnel.json').open('x') as stream:
        accounts.dn.write_row(stream, results)
    from .self_review import write
    write(audit, OUT/'SELF_REVIEW_CN.md')
    print(target, {k: dict(v) for k, v in combined.items()}, results['rss_mib'], flush=True)


if __name__ == '__main__':
    main()
