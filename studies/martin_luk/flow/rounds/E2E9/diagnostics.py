"""Measure order admission, prior-high orders and capital from one account at a time."""

from collections import Counter, defaultdict
from math import isclose, isfinite, log

import numpy as np

from studies.trader_replication.execution import notional_room


CAUSES = ('gross', 'slots', 'daily', 'rank', 'gate', 'other')
BUY = ('entry', 'add')


def segments_by_code(context):
    groups = defaultdict(list)
    for leg in context['snap']['legs']:
        groups[leg['code']].append(leg)
    return groups


def admission(attempt, first, cap, nominal, filled_before):
    """Test moving this order to the head of the same day's frozen queue."""
    raw = attempt['reason']
    if raw == 'filled':
        return 'filled', raw
    if attempt['same_code']:
        return 'other', 'same_code'
    if raw.startswith('daily_'):
        binding = 'daily'
    elif raw == 'max_open':
        binding = 'slots'
    elif raw == 'risk_or_gross' and 'rooms' in attempt:
        equity = attempt['equity']
        rooms = attempt['rooms']
        assert set(rooms) == {'entry_cap', 'entry_risk', 'gross'}
        binding = ('gross' if equity > 0 and rooms['gross'] <= .001*equity
                   and min(rooms['entry_cap'], rooms['entry_risk']) > .001*equity else 'other')
    else:
        return 'other', raw
    equity, gross = first['equity'], first['gross']
    room = notional_room(cap['max_gross'], equity, gross, .0005)
    if binding != 'other' and filled_before and first['positions'] < 15 and equity > 0 and room > .001*equity:
        return 'rank', raw
    if binding == 'gross' and cap['max_gross'] < nominal:
        equity, gross = attempt['equity'], attempt['gross']
        if notional_room(nominal, equity, gross, .0005) > .001*equity:
            return 'gate', raw
    if binding == 'daily' and cap['max_new'] < 5 and attempt['new_all'] < 5:
        return 'gate', raw
    return binding, raw


def rejections(ledger, book, attempts, mask, panel, features, context, decision_writer, segment_writer):
    date_index, codes = context['di'], context['codes']
    groups = segments_by_code(context)
    trades = defaultdict(list)
    for trade in ledger['trades']:
        trades[trade['code']].append((date_index[trade['entry']], date_index[trade['exit']]))
    outcomes = defaultdict(Counter)
    public = defaultdict(Counter)
    missed = {}
    for code, legs in groups.items():
        for leg in legs:
            first, peak = leg['first'], leg['peak']
            missed[leg['key']] = not any(entry <= peak and first <= end for entry, end in trades[code])
    queue = defaultdict(dict)
    for attempt in attempts:
        day = attempt['day']
        assert attempt['code'] not in queue[day]
        queue[day][attempt['code']] = attempt
    tags = dict(leverage=ledger['leverage'], seed=ledger['seed'])
    for cap in ledger['gate']:
        day = cap['day']
        d = date_index[day]
        current = queue[day]
        first = next(iter(current.values()), None)
        account_reasons = {}
        fill_count = 0
        for code, a in current.items():
            assert a['new_all'] == fill_count
            account_reasons[code] = admission(a, first, cap, float(ledger['leverage'][1:]), fill_count)
            fill_count += a['reason'] == 'filled'
        assert fill_count == cap['entries']
        for j, channel in book[d].items():
            code = codes[j]
            assert not (mask is not None and mask[d, j] and code in current)
            if code in current:
                cause, raw = account_reasons[code]
            elif mask is not None and mask[d, j]:
                cause, raw = 'other', 'masked'
            else:
                close, low = (float(panel[k][d, j]) for k in ('close', 'low'))
                stop = min(low, close-1.5*float(features.atr[d-1, j])) if channel == 'B' else low
                cause, raw = 'other', 'invalid_stop_or_price' if not 0 < stop < close else 'not_attempted'
            outcomes['full'][cause] += 1
            active = [leg for leg in groups[code] if leg['first'] <= d <= leg['peak']] if code in groups else []
            if active:
                outcomes['public'][cause] += 1
            early = [leg for leg in active if d <= (leg['first']+leg['peak'])//2]
            is_missed = any(missed[leg['key']] for leg in early)
            if is_missed:
                outcomes['missed'][cause] += 1
                assert cause != 'filled'
            for leg in early:
                public[leg['key']][cause] += 1
            assert raw != 'not_attempted', (day, code)
            a = current.get(code, {})
            decision_writer.writerow(dict(**tags, day=day, code=code, channel=channel, cause=cause, raw=raw,
                engine_reason=a.get('reason'),
                public=int(bool(active)), missed=int(is_missed), rank=a.get('priority', [None])[0],
                positions=a.get('positions'), earlier_fills=a.get('new_all'),
                equity=a.get('equity'), gross=a.get('gross'), gross_cap=cap['max_gross'], daily_cap=cap['max_new']))
    for leg in context['snap']['legs']:
        key = leg['key']
        counts = public[key]
        segment_writer.writerow(dict(**tags, segment=key, overlap=int(not missed[key]),
                                    signals=sum(counts.values()), **{c: counts[c] for c in ('filled', *CAUSES)}))
    return dict(outcomes)


def prior_orders(book, panel, features, context, stages, limits, writer):
    groups = segments_by_code(context)
    day = context['days']
    op, high, low, close = (panel[k] for k in ('open', 'high', 'low', 'close'))
    touch_only = Counter()
    for d, signals in book.signals.items():
        f = features.eligible(panel, context['regime_cache'], stages.market, d, limits)
        eligible = f['watch'] & f['near'] & f['shape'] & f['valid']
        previous = high[d-1]
        threshold = .75 if stages.market[d-1] == 0 else .6
        for j in np.flatnonzero(eligible & (high[d] >= previous)):
            code = context['codes'][j]
            leg = next((g for g in groups.get(code, ()) if g['first'] <= d <= g['peak']), None)
            if high[d, j] == previous[j]:
                touch_only['full'] += 1
                touch_only['public'] += leg is not None
                continue
            fill = max(float(op[d, j]), float(previous[j]))
            assert 0 < fill <= high[d, j]
            weak = not features.cloc[d, j] >= threshold
            current = signals.get(j)
            assert current == 'B' or (current == 'A') == (not weak)
            fee = (1-.0005)/(1+.0005)
            returns = {}
            for n in (5, 20):
                mark = float(close[d+n, j]) if d+n < len(day) else float('nan')
                returns[f'return{n}'] = mark/fill*fee-1 if isfinite(mark) and mark > 0 else None
            floor = float(low[d-1, j])
            closes = close[d+1:d+6, j]
            hit = (int(np.any(closes < floor)) if len(closes) == 5 and floor > 0
                   and np.isfinite(closes).all() else None)
            early, anchor, half_left = False, False, None
            if leg:
                first, peak = leg['first'], leg['peak']
                early, anchor = d <= (first+peak)//2, d == first
                base, top = float(close[first-1, j]), float(close[peak, j])
                if 0 < base < top:
                    half_left = int(log(top/fill) >= .5*log(top/base))
            writer.writerow(dict(day=day[d], code=code, segment=leg['key'] if leg else None,
                anchor=int(anchor), early=int(early), weak=int(weak), channel=current,
                fill=fill, gap=int(op[d, j] > previous[j]), stop=floor if isfinite(floor) else None,
                close_vs_fill=float(close[d, j])/fill-1, stop_close5=hit, half_left=half_left, **returns))
    return dict(touch_only)


def positions(ledger, row, panel, context, spans, attempts, writer):
    days, di, ci = (context[k] for k in ('days', 'di', 'ci'))
    equity = dict(zip(ledger['curve']['days'], ledger['curve']['equity'], strict=True))
    entries = {(e['day'], e['code']): e['weight'] for e in ledger['entries']}
    first_attempt = {}
    for attempt in attempts:
        first_attempt.setdefault((attempt['entry'], attempt['code']), attempt)
    buy_cost, sell_cost = (row['settings'][k] for k in ('buy_cost', 'sell_cost'))
    sums = Counter()
    for trade in ledger['trades']:
        code = trade['code']
        start, end = (di[trade[k]] for k in ('entry', 'exit'))
        close = panel['close'][:, ci[code]]
        scope = spans.get(code, ())
        events = defaultdict(list)
        adds = []
        for event in trade['executions']:
            events[di[event['time']]].append(event)
            if event['action'] == 'add':
                adds.append(event)
        assert len(adds) <= 1
        entry_weight = entries[trade['entry'], code]
        add = adds[0] if adds else None
        active = max(entry_weight, add['weight_after'] if add else 0.)
        shares, add_shares, add_pnl = 0., 0., 0.
        price = trade['fill']
        peak, inside_peak, inside_days, all_days = 0., 0., 0., 0.
        first_big = None
        for d in range(start, end+1):
            for e in events[d]:
                qty, fill, action = e['shares'], e['price'], e['action']
                if action in BUY:
                    shares += qty
                    if action == 'add':
                        add_shares += qty
                        add_pnl -= qty*fill*(1+buy_cost)
                        if e['weight_after'] >= .20 and first_big is None:
                            first_big = d
                else:
                    if add_shares > 0.:
                        sold = min(1., qty/shares)*add_shares
                        add_shares -= sold
                        add_pnl += sold*fill*(1-sell_cost)
                    if action != 'end':
                        shares -= qty
            mark = float(close[d])
            if isfinite(mark) and mark > 0:
                price = mark
            weight = max(0., shares)*price/equity[days[d]]
            peak = max(peak, weight)
            all_days += weight
            if weight >= .20 and first_big is None:
                first_big = d
            if d in scope:
                inside_days += weight
                inside_peak = max(inside_peak, weight)
        add_index = di[add['time']] if add else None
        proof = di[add['proof_day']] if add else None
        trial = first_attempt.get((trade['entry'], code))
        first_proof = di[trial['proof_day']] if trial else None
        assert not add or (first_proof is not None and first_proof <= proof)
        at_end = trade['why'] == 'end'
        last_close = end if at_end else end-1
        two_r = trade['fill'] + 2*(trade['fill']-trade['stop'])

        def after(k):
            if k is None:
                return None, None
            cleared = None if at_end and end-k < 5 else int(not at_end and end-k <= 5)
            later = int(np.any(close[k+1:last_close+1].astype(float) >= two_r))
            return cleared, later

        five_fill, two_fill = after(add_index)
        five_proof, two_proof = after(proof)
        five_attempt, two_attempt = after(first_proof)
        sums.update(total=all_days, inside=inside_days)
        writer.writerow(dict(leverage=ledger['leverage'], seed=ledger['seed'], code=code, entry=trade['entry'],
            exit=trade['exit'], end_mark=int(at_end), pnl=trade['pnl'], entry_weight=entry_weight, active=active,
            peak=peak, inside_peak=inside_peak, first_big=days[first_big] if first_big is not None else None,
            first_big_in_segment=int(first_big in scope), inside_weight_days=inside_days, weight_days=all_days,
            width=1-trade['stop']/trade['fill'], proof_lag=proof-start if add else None,
            add_lag=add_index-start if add else None, add_in_segment=int(add_index in scope),
            five_fill=five_fill, two_fill=two_fill, five_proof=five_proof, two_proof=two_proof,
            two_at_proof=int(float(close[proof]) >= two_r) if add else None,
            two_at_add_close=int(float(close[add_index]) >= two_r) if add and add_index <= last_close else None,
            add_pnl=add_pnl if add else None, first_proof_status=trial['status'] if trial else None,
            five_attempt=five_attempt, two_attempt=two_attempt))
    assert isclose(sums['total'], row['capital']['weight_days'], abs_tol=1e-8)
    assert isclose(sums['inside'], row['capital']['segment_weight_days'], abs_tol=1e-8)
