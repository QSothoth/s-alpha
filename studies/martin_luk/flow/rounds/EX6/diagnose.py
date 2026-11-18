"""Attribute 2025 equity and audit constrained C1 orders on frozen daily bars."""
from collections import Counter, defaultdict
import csv
from datetime import date
from math import fsum, isfinite
from statistics import fmean, median

from studies.martin_luk.flow.rounds.DN1 import review as accounting
from studies.martin_luk.flow.rounds.EX5.review import verify_proofs
from studies.trader_data.symbols import match

from .replay import H, OUT, dk2, dn, ex1, ex5


def mark(x, code, day, field='close'):
    return float(x['A'][field][x['di'][day], x['ci'][code]])


def account_days(x, row, ledger, legs):
    settings = row['settings']
    buys, sells = settings['buy_cost'], settings['sell_cost']
    segment_days = {(g['code'], str(x['days'][d])): g['key'] for g in legs
                    for d in range(g['first'], g['peak'] + 1)}
    events = defaultdict(list)
    for trade in ledger['trades']:
        for event in trade['executions']:
            if event['action'] != 'end':
                events[event['time']].append((trade['code'], trade['side'], event))
    cash, prior, shares, marks = 1., 1., {}, {}
    daily, annual = {}, Counter()
    for day, equity, observed_gross, held, opened in zip(
            ledger['curve']['days'], ledger['curve']['equity'],
            ledger['gross'], ledger['open'], ledger['new'], strict=True):
        opening_shares = shares.copy()
        finance = max(0., fsum(v for v in marks.values() if v > 0) - prior) * settings['margin_rate'] / 252
        flows = Counter({code: value*settings['borrow_rate']/252 for code, value in marks.items() if value < 0})
        traded = defaultdict(list)
        for code, side, event in events[day]:
            action, amount, price = (event[k] for k in ('action', 'shares', 'price'))
            delta = side * amount * (1 if action in ('entry', 'add') else -1)
            fee = buys if delta > 0 else sells
            flows[code] -= delta * price + abs(delta) * price * fee
            shares[code] = shares.get(code, 0.) + delta
            traded[code].append(dict(action=action, side=side, price=price))
        shares = {code: qty for code, qty in shares.items() if abs(qty) > 1e-12}
        values = {}
        for code, qty in shares.items():
            price = mark(x, code, day)
            if not isfinite(price) or price <= 0:
                price = marks[code] / opening_shares[code]
            values[code] = price * qty
        cash += fsum(flows.values()) - finance
        accounting.near(cash + fsum(values.values()), equity)
        accounting.near(fsum(map(abs, values.values())) / equity, observed_gross)
        assert len(shares) == held
        pnl = {}
        categories = Counter(financing=-finance)
        for code in marks.keys() | values.keys() | flows.keys():
            from_short = min(0., opening_shares.get(code, 0.), shares.get(code, 0.)) < 0
            side = traded[code][0]['side'] if traded[code] else (-1 if from_short else 1)
            amount = values.get(code, 0.) - marks.get(code, 0.) + flows[code]
            pnl[code] = amount
            segment = segment_days.get((code, day))
            bucket = ('short' if side < 0 else 'outside' if not segment else
                      'segment_2025' if segment.split(':')[1].startswith('2025') else 'carry_2024_segment')
            categories[bucket] += amount
        if day.startswith('2025'):
            annual.update(categories)
            daily[day] = dict(day=day, prior=prior, equity=equity, gross=observed_gross,
                              utilization=observed_gross/settings['max_gross'], held=held, opened=opened,
                              weights={code: v/equity for code, v in values.items()},
                              prior_shares=opening_shares, trades=dict(traded), pnl=pnl, categories=dict(categories))
        prior, marks = equity, values
    base = next(iter(daily.values()))['prior']
    accounting.near(fsum(annual.values()) / base, row['annual']['2025']['return'])
    return daily, {k: v/base for k, v in annual.items()}, base


def sizing(ledger, settings):
    counts, reason_by_day = Counter(), defaultdict(list)
    attempts = defaultdict(list)
    additions = {(t['code'], e['time'], t['entry']): e for t in ledger['trades']
                 for e in t['executions'] if e['action'] == 'add'}
    entries = {(t['code'], t['entry']): t['executions'][0] for t in ledger['trades']}
    for group, source, status in (('entry', 'attempts', 'reason'), ('add', 'proof_attempts', 'status')):
        for e in ledger[source]:
            if not e['day'].startswith('2025'):
                continue
            rooms = e.get('rooms')
            actual = e.get('amount', 0.)
            result = e[status]
            binding = min(rooms, key=rooms.get) if rooms else result
            if binding == 'entry_cap':
                binding = 'single_cap' if e['side'] > 0 else 'short_trial_cap'
            if group == 'add' and rooms and rooms['single_cap'] == rooms['stage_target']:
                if binding == 'stage_target':
                    binding = 'single_cap'
            if result == 'filled':
                assert rooms and actual > .001*e['equity']
                event = (entries[e['code'], e['day']] if group == 'entry' else
                         additions[e['code'], e['day'], e['entry']])
                accounting.near(actual, event['price'] * event['shares'])
                accounting.near(actual, min(rooms.values()))
            elif rooms:
                assert min(rooms.values()) <= .001*e['equity']
            counts[group, result, binding] += 1
            reason_by_day[e['code'], e['day']].append(dict(action=group, status=result, limit=binding))
            if group == 'entry' and e['side'] < 0:
                continue
            if rooms:
                # For a tie, removing just one input leaves the other input in place.
                room_without = min(v for k, v in rooms.items() if k != min(rooms, key=rooms.get))
                extra = max(0., room_without - actual) if room_without > .001*e['equity'] else 0.
                if binding == 'single_cap':
                    extra = 0.  # The requested 30% ceiling is binding even in the diagnostic.
                if extra > 0:
                    attempts[e['code']].append(dict(day=e['day'], phase=e.get('phase', 'open'),
                                                    price=e['price'], extra=extra, limit=binding,
                                                    status=result))
    for e in ledger['openings']:
        if e['day'].startswith('2025') and e['reason'] != 'submitted':
            reason_by_day[e['code'], e['day']].append(dict(action='entry', status=e['reason']))
            counts['entry', e['reason'], e['reason']] += 1
    for e in ledger['invalid_stops']:
        if e['day'].startswith('2025'):
            reason_by_day[e['code'], e['day']].append(dict(action='entry', status=e['reason']))
            counts['entry', e['reason'], e['reason']] += 1
    for e in ledger['capital_trace']:
        if e['day'].startswith('2025'):
            reason_by_day[e['code'], e['day']].append(dict(action='confirm', status=e['status'], stage=e['stage']))
            counts['confirm', e['status'], e['status']] += 1
    return attempts, reason_by_day, [dict(action=k[0], status=k[1], limit=k[2], count=v)
                                     for k, v in sorted(counts.items())]


def measure_segments(x, legs, daily, base, ledger, attempts, reasons, row):
    results = []
    last_exits = defaultdict(list)
    for trade in ledger['trades']:
        if trade['side'] > 0 and trade['why'] != 'end':
            last_exits[trade['code']].append((trade['exit'], trade['why']))
    for leg in legs:
        code, start, peak = (leg[k] for k in ('code', 'first_date', 'peak_date'))
        anchor = mark(x, code, start)
        previous = str(x['days'][leg['first']-1])
        prev_anchor = mark(x, code, previous)
        peak_price = mark(x, code, peak)
        full_weight = .30 * daily[start]['prior'] / base
        year_path = []
        positive_flat, after_exit, held_shortfall = 0., 0., 0.
        for d in range(leg['first'], leg['peak']+1):
            day = str(x['days'][d])
            old_day = str(x['days'][d-1])
            record = daily[day]
            before = mark(x, code, old_day)
            close = mark(x, code, day)
            actual_qty = max(0., record['prior_shares'].get(code, 0.))
            weight = max(0., record['weights'].get(code, 0.))
            actions = [e for e in record['trades'].get(code, ()) if e['side'] > 0]
            flat = actual_qty == 0 and not actions and weight == 0
            previous_exit = max(((when, why) for when, why in last_exits[code] if when < day), default=None)
            positive = max(close - before, 0.) / base
            cap_shares = .30*record['prior']/before
            if day > start:
                if flat:
                    positive_flat += cap_shares * positive
                    if previous_exit and previous_exit[0] >= start and not any(
                            previous_exit[0] < e['day'] <= day and e['status'] != 'filled'
                            for e in attempts[code]):
                        after_exit += cap_shares * positive
                elif actual_qty > 0:
                    held_shortfall += max(0., cap_shares - actual_qty) * positive
            year_path.append(dict(day=day, weight=weight, flat=flat, close=close,
                                  prior_weight=actual_qty*before/record['prior'], utilization=record['utilization'],
                                  actions=actions, reasons=reasons.get((code, day), []),
                                  previous_exit=previous_exit, pnl=record['pnl'].get(code, 0.)/base))
        upper, events = {}, {}
        for key in sorted({e['limit'] for e in attempts[code]}):
            best_by_order = {}
            for e in attempts[code]:
                if not start <= e['day'] <= peak or e['limit'] != key:
                    continue
                gain = max(0., peak_price / e['price'] - 1) * e['extra'] / base
                identity = e['day'], e['phase']
                if gain > best_by_order.get(identity, {}).get('gain', 0.):
                    best_by_order[identity] = dict(e, gain=gain)
            if best_by_order:
                upper[key] = fsum(e['gain'] for e in best_by_order.values())
                events[key] = max(best_by_order.values(), key=lambda e: e['gain'])
        weights = [d['weight'] for d in year_path]
        results.append(dict(key=leg['key'], code=code, start=start, peak=peak, days=year_path,
                            max_weight=max(weights), mean_weight=fmean(weights),
                            weighted_days=sum(w > 0. for w in weights), flat_days=sum(d['flat'] for d in year_path),
                            capture=row['captures'][leg['key']]['capture'],
                            pnl=fsum(d['pnl'] for d in year_path),
                            cap_from_anchor=full_weight*(peak_price/anchor-1),
                            day_bar_proxy=full_weight*max(0., peak_price/prev_anchor-peak_price/anchor),
                            flat_proxy=positive_flat, flat_after_exit=after_exit, held_proxy=held_shortfall,
                            bound=upper, best_order=events))
    return results


def write_csv(stream, rows):
    writer = csv.DictWriter(stream, rows[0])
    writer.writeheader()
    writer.writerows(rows)


def diagnose(reference, x):
    legs = [g for g in x['snap']['legs'] if g['first_date'].startswith('2025')]
    assert len(legs) == 19
    levels = {}
    for leverage, data in reference['baselines'].items():
        row, ledger = data['row'], data['ledger']
        accounting.score_audit(ledger, row, x)
        curve_error, _ = accounting.cash_audit(ledger, row, x)
        proofs = verify_proofs(ledger, row, x, row['proof_policy'])
        daily, pnl, base = account_days(x, row, ledger, x['snap']['legs'])
        attempts, reasons, counts = sizing(ledger, row['settings'])
        segments = measure_segments(x, legs, daily, base, ledger, attempts, reasons, row)
        for day in daily.values():
            day['segment_weight'] = fsum(p['weight'] for g in segments for p in g['days'] if p['day'] == day['day'])
            day['long_weight'] = fsum(w for w in day['weights'].values() if w > 0)
        gross = [d['gross'] for d in daily.values()]
        upper = Counter()
        for g in segments:
            upper.update(g['bound'])
        known = [t for t in x['rows'] if str(t.get('entry_date', '')).startswith('2025')]
        wins = [t for t in known if t.get('outcome') == 'win']
        missing_names = sorted({t['ticker'] for t in known if not match(t['ticker'], x['ci'])})
        levels[leverage] = dict(
            counts=counts, daily=list(daily.values()), pnl=pnl, segments=segments, upper=dict(upper),
            max_gross=max(gross), mean_gross=fmean(gross), median_gross=median(gross), gross_cap=row['settings']['max_gross'],
            max_positions=max(d['held'] for d in daily.values()), max_new=max(d['opened'] for d in daily.values()),
            days_at_cap=sum(g >= row['settings']['max_gross'] - 1e-9 for g in gross),
            weight_days=fsum(d['segment_weight'] for d in daily.values()),
            long_weight_days=fsum(d['long_weight'] for d in daily.values()),
            score=row['score'], annual=row['annual'], behavior=row['daily_behavior'],
            curve_error=curve_error, proofs=proofs, published=dict(
                dated=len(known), wins=len(wins), missing_symbols=missing_names,
                wins_with_reported_r=sum(str(t.get('r_multiple') or '').strip() != '' for t in wins)))
    return levels


def main():
    baseline = ex1.read(OUT/'baseline.json')
    q = H.J.Q
    assert all(q.sha(p) == h for p, h in baseline['sources'].items())
    with ((OUT/'diagnosis.json').open('x') as out, (OUT/'daily.csv').open('x') as daily_file,
          (OUT/'segments.csv').open('x') as segment_file):
        x = dk2.open_selection()
        ex5.resources(OUT)
        assert x['pins'] == baseline['pins']
        local = H.J.level_zero(x)
        x = dict(local, ci={str(code): j for j, code in enumerate(local['A']['codes'])})
        result = diagnose(baseline, x)
        write_csv(daily_file, [dict(leverage=leverage, **{k: d[k] for k in (
            'day', 'equity', 'gross', 'utilization', 'held', 'opened', 'segment_weight', 'long_weight')})
            for leverage, level in result.items() for d in level['daily']])
        write_csv(segment_file, [dict(leverage=leverage, segment=g['key'], day=d['day'], close=d['close'],
            weight=d['weight'], prior_weight=d['prior_weight'], utilization=d['utilization'], pnl=d['pnl'],
            flat=d['flat'], previous_exit=d['previous_exit'], actions=d['actions'], reasons=d['reasons'])
            for leverage, level in result.items() for g in level['segments'] for d in g['days']])
        dn.write_row(out, dict(source=q.sha(__file__), baseline_sha=q.sha(OUT/'baseline.json'),
                               rss_mib=ex5.resources(OUT), levels=result))


if __name__ == '__main__':
    main()
