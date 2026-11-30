"""Trade-only weight accounting, with uncovered sales exposed in the journal."""
from collections import Counter, defaultdict
from decimal import Decimal
from math import isfinite

ZERO = Decimal(0)
STARTING_CASH = Decimal(100)


def replay(rows, bars):
    holdings = defaultdict(lambda: ZERO)
    cash = defaultdict(lambda: STARTING_CASH)
    requested_balance = defaultdict(lambda: ZERO)
    opening_needed = defaultdict(lambda: ZERO)
    stats = Counter()
    journal = []
    for t in rows:
        bar = bars.get((t.code, t.date))
        if t.code is None:
            status = 'unmatched'
        elif bar is None or not all(isfinite(x) and x > 0 for x in bar):
            status = 'missing_bar'
        elif not bar[1] <= bar[0] <= bar[2]:
            status = 'outside_raw_range'
        else:
            status = 'priced'
        stats[status] += 1
        stats[f'{status}_etf_percent'] += t.etf_percent
        requested = t.etf_percent if t.direction == 'buy' else -t.etf_percent
        key = (t.fund, t.code)
        before = holdings[key] if t.code else ZERO
        booked = uncovered = ZERO
        if status == 'priced':
            requested_balance[key] += requested
            opening_needed[key] = max(opening_needed[key], -requested_balance[key])
            booked = max(requested, -before)
            uncovered = booked - requested
            holdings[key] += booked
            cash[t.fund] -= booked
            stats['priced_buy' if t.direction == 'buy' else 'priced_sell'] += 1
            stats['uncovered_sale_rows'] += uncovered > 0
            stats['uncovered_sale_etf_percent'] += uncovered
            stats['booked_buy_etf_percent'] += max(booked, ZERO)
            stats['booked_sell_etf_percent'] += max(-booked, ZERO)
            stats['fund_cash_below_zero_events'] += cash[t.fund] < 0
        journal.append({'id': t.id, 'date': t.date, 'fund': t.fund, 'code': t.code,
                        'direction': t.direction, 'status': status, 'close': bar[0] if bar else None,
                        'low': bar[1] if bar else None, 'high': bar[2] if bar else None,
                        'requested_delta': requested, 'booked_delta': booked, 'uncovered_sale': uncovered,
                        'weight_before': before, 'weight_after': before + booked})
    per_fund = {t.fund: {'cash': cash[t.fund], 'weight': ZERO, 'minimum_opening_etf_percent': ZERO}
                for t in rows}
    for (fund, _), weight in holdings.items():
        per_fund[fund]['weight'] += weight
    for (fund, _), required in opening_needed.items():
        per_fund[fund]['minimum_opening_etf_percent'] += required
    result = {**stats, 'rows': len(rows), 'funds': per_fund,
              'fund_code_pairs_requiring_opening': sum(v > 0 for v in opening_needed.values())}
    result['checks'] = verify(journal, result)
    return result, journal


def verify(journal, result):
    """Reconcile the exported journal separately against requested and booked movements."""
    balances = defaultdict(lambda: ZERO)
    deficits = defaultdict(lambda: ZERO)
    priced_sum = defaultdict(lambda: ZERO)
    problems = Counter()
    for row in journal:
        key = (row['fund'], row['code'])
        requested, booked, shortage = (row[k] for k in ('requested_delta', 'booked_delta', 'uncovered_sale'))
        if row['status'] == 'priced':
            problems['fill_range'] += not (row['low'] <= row['close'] <= row['high'])
            problems['requested_delta'] += booked - shortage != requested or shortage < 0
            problems['wrong_side'] += booked < 0 if row['direction'] == 'buy' else booked > 0
            priced_sum[key] += requested
            deficits[key] = min(deficits[key], priced_sum[key])
        else:
            problems['unpriced_movement'] += booked != 0 or shortage != 0
        problems['before_weight'] += row['weight_before'] != balances[key]
        balances[key] += booked
        problems['after_weight'] += row['weight_after'] != balances[key] or balances[key] < 0
    problems['min_opening_weight'] += (sum(-x for x in deficits.values())
                                      != result.get('uncovered_sale_etf_percent', ZERO))
    problems['fund_conservation'] += sum(f['weight'] + f['cash'] != STARTING_CASH for f in result['funds'].values())
    return {**problems, 'passed': not any(problems.values())}
