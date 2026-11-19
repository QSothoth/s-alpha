"""Mark trade cash flows for the same 2025 segment attribution as E2E4."""

from collections import defaultdict
from math import fsum, isclose, isfinite


def segment_days(context):
    spans = defaultdict(set)
    for leg in context['snap']['legs']:
        spans[leg['code']].update(range(leg['first'], leg['peak']+1))
    return spans


def attribution(ledger, row, panel, context, spans):
    days, di, ci = (context[k] for k in ('days', 'di', 'ci'))
    date_2024 = '2024-12-31'
    dates = ledger['curve']['days']
    equity = dict(zip(dates, ledger['curve']['equity'], strict=True))
    start = di[date_2024]+1
    base = equity[date_2024]
    parts = []
    for trade in ledger['trades']:
        first, end = (di[trade[k]] for k in ('entry', 'exit'))
        if end < start:
            continue
        code = trade['code']
        j = ci[code]
        events = defaultdict(list)
        for event in trade['executions']:
            if event['action'] != 'end':
                events[di[event['time']]].append(event)
        overlap = spans.get(code, set())
        close, shares, prev = trade['fill'], 0., 0.
        running, inside = 0., 0.
        last_inside = None
        for d in range(first, end+1):
            price = float(panel['close'][d, j])
            if isfinite(price) and price > 0:
                close = price
            flow = 0.
            for event in events[d]:
                buy = event['action'] in ('entry', 'add')
                qty = event['shares'] if buy else -event['shares']
                cost = row['settings']['buy_cost' if buy else 'sell_cost']
                shares += qty
                flow -= (qty + abs(qty)*cost)*event['price']
            value = max(0., shares) * close
            if d >= start:
                pnl = flow + value - prev
                running += pnl
                if d in overlap:
                    inside += pnl
                    last_inside = running
            prev = value
        parts.append(dict(code=code, entry=trade['entry'], exit=trade['exit'], reason=trade['why'],
                          total=running/base, inside=inside/base,
                          after=(running-last_inside)/base if last_inside is not None else 0.))
    month_base = equity['2025-10-31']
    final = equity[dates[-1]]
    finance = 0.
    for i, day in enumerate(dates):
        if day < '2025':
            continue
        previous = equity[dates[i-1]]
        gross = ledger['gate'][i-1]['gross_close']
        finance += max(0., previous*gross - previous) * row['settings']['margin_rate']/252
    inside = fsum(p['inside'] for p in parts)
    total = fsum(p['total'] for p in parts)
    assert isclose(total-finance/base, final/base-1, abs_tol=1e-9)
    return dict(inside=inside, outside=total-inside, post_peak=fsum(p['after'] for p in parts),
                finance=finance/base, nov_dec_pp=(final-month_base)/base, nov_dec=final/month_base-1,
                top_post=sorted((p for p in parts if p['after']), key=lambda p: p['after'])[:8],
                half_2025=sum(g['first_date'][:4] == '2025' and
                              (row['captures'][g['key']]['capture'] or 0.) >= .5
                              for g in context['snap']['legs']))
