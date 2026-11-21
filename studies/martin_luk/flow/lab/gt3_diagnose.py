"""Attribute selection-period drawdowns to the events that changed marked NAV."""

from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from math import fsum, isclose, isnan
from statistics import fmean

from .cooldown import COOLDOWN, WINDOW, losing_stop


def segment_days(context):
    spans = defaultdict(set)
    assert len(context['snap']['legs']) == 28
    for leg in context['snap']['legs']:
        spans[leg['code']].update(range(leg['first'], leg['peak'] + 1))
    return spans


def repeat_stops(trades, day_index, spans):
    by_code = defaultdict(list)
    for index, trade in enumerate(trades):
        by_code[trade['code']].append((index, trade))
    repeats = {2: {}, 3: {}}
    for code, series in by_code.items():
        streak = deque()
        for current, (index, trade) in enumerate(series):
            if not losing_stop(trade):
                streak.clear()
                continue
            d = day_index[trade['exit']]
            while streak and d - streak[0] >= WINDOW:
                streak.popleft()
            streak.append(d)
            for minimum in repeats:
                if len(streak) < minimum:
                    continue
                reentry = None
                if current + 1 < len(series):
                    next_index, following = series[current+1]
                    entered = day_index[following['entry']]
                    reentry = dict(index=next_index, lag=entered-d, day=following['entry'],
                                   inside=entered in spans[code], pnl=following['pnl'])
                repeats[minimum][index] = dict(code=code, day=trade['exit'], pnl=trade['pnl'], reentry=reentry)
    return repeats


@dataclass
class MarkedTrade:
    trade: dict
    pnl: dict
    gap: dict


def mark_trade(trade, panel, context, settings, book):
    assert trade['side'] == 1
    code = trade['code']
    di, j = context['di'], context['ci'][code]
    start, last = di[trade['entry']], di[trade['exit']]
    close = panel['close'][:, j]
    changes, flows, gaps = Counter(), Counter(), {}
    buy, sell = settings['buy_cost'], settings['sell_cost']
    for event in trade['executions']:
        action = event['action']
        if action == 'end':
            continue
        d, size, price = di[event['time']], event['shares'], event['price']
        if action in ('entry', 'add'):
            changes[d] += size
            flows[d] -= size * price * (1+buy)
        else:
            changes[d] -= size
            flows[d] += size * price * (1-sell)
        if action == 'gap_stop':
            trigger = float(panel['low'][start, j])
            assert trigger >= price and d > start
            gaps[d] = size * (trigger-price), size * price * sell
    qty = previous = 0.
    pnl = {}
    for d in range(start, last+1):
        qty += changes[d]
        if abs(qty) <= 1e-12 * trade['executions'][0]['shares']:
            qty = 0.
        if qty:
            k = d
            while k > 0 and isnan(close[k]):
                k -= 1
            value = qty * float(close[k])
            book[d][code] += value
        else:
            value = 0.
        pnl[d] = flows[d] + value - previous
        previous = value
    if trade['why'] == 'end':
        final = trade['executions'][-1]
        previous = final['shares'] * final['price'] * sell
    assert isclose(fsum(pnl.values()), trade['pnl'] + previous, rel_tol=1e-10, abs_tol=1e-10)
    return MarkedTrade(trade, pnl, gaps)


def episodes(equity, days, first, threshold=.30):
    result = []
    peak = trough = first - 1

    def finish(recovered):
        loss = equity[peak] - equity[trough]
        if loss:
            result.append(dict(peak=days[peak], trough=days[trough],
                               recovered=days[recovered] if recovered is not None else None,
                               depth=equity[trough]/equity[peak]-1, loss=loss,
                               peak_equity=equity[peak], trough_equity=equity[trough]))

    for d in range(first, max(equity)+1):
        if equity[d] >= equity[peak]:
            finish(d)
            peak = trough = d
        elif equity[d] < equity[trough]:
            trough = d
    finish(None)
    if not result:
        return [], 0.
    worst = min(result, key=lambda episode: episode['depth'])
    return [x for x in result if x is worst or x['depth'] <= -threshold], worst['depth']


def episode_detail(episode, context, marked, repeats, spans, equity, book, margin, settings):
    start, end = (context['di'][episode[k]] for k in ('peak', 'trough'))
    losses, gains, buckets = Counter(), Counter(), Counter()
    per_trade = {}
    gap = gap_fees = 0.
    gap_n = 0
    for index, item in enumerate(marked):
        code, why = (item.trade[k] for k in ('code', 'why'))
        for d, pnl in item.pnl.items():
            if start < d <= end:
                per_trade[index] = per_trade.get(index, 0.) + pnl
                key = code, why, d in spans[code]
                buckets[key] += pnl
                if pnl < 0:
                    losses[key] -= pnl
                else:
                    gains[key] += pnl
        for d, (slippage, fee) in item.gap.items():
            if start < d <= end:
                gap += slippage
                gap_fees += fee
                gap_n += 1
    margin_cost = fsum(margin[d] for d in range(start+1, end+1))
    assert isclose(fsum(buckets.values()) - margin_cost, -episode['loss'], rel_tol=1e-10, abs_tol=1e-10)
    sources = {}
    for name in ('high_gross', 'concentrated', 'both'):
        selected = []
        for d in range(start+1, end+1):
            values = book[d-1].values()
            gross = fsum(values)
            high = gross >= .9 * settings['max_gross'] * equity[d-1]
            concentrated = bool(gross) and fsum(sorted(values, reverse=True)[:3]) >= .50*gross
            if {'high_gross': high, 'concentrated': concentrated, 'both': high and concentrated}[name]:
                selected.append(d)
        sources[name] = dict(days=len(selected), net_loss=fsum(equity[d-1]-equity[d] for d in selected))
    repeated = {}
    for minimum, events in repeats.items():
        hit = [i for i, e in events.items() if start < context['di'][e['day']] <= end]
        reentries = [e['reentry']['index'] for e in events.values()
                     if e['reentry'] and 0 < e['reentry']['lag'] <= COOLDOWN]
        repeated[minimum] = dict(
            events=len(hit), net_loss=-fsum(per_trade.get(i, 0.) for i in hit),
            gross_loss=fsum(max(0., -per_trade.get(i, 0.)) for i in hit),
            reentry_net_loss=-fsum(per_trade.get(i, 0.) for i in reentries))
    episode.update(days=end-start, margin=margin_cost, gap=dict(count=gap_n, slippage=gap, fees=gap_fees),
                   source_days=sources, repeats=repeated, detail=[
                        dict(code=code, exit_reason=why, inside=inside, pnl=buckets[code, why, inside],
                             gross_loss=losses[code, why, inside], gross_gain=gains[code, why, inside])
                        for code, why, inside in sorted(buckets)])


def diagnose(row, tape, panel, context):
    settings = row['settings']
    di = context['di']
    dates = tape['curve']['days']
    first = di[dates[0]]
    equity = {first-1: 1., **dict(zip(map(di.__getitem__, dates), tape['curve']['equity'], strict=True))}
    spans = segment_days(context)
    repeats = repeat_stops(tape['trades'], di, spans)
    book = defaultdict(Counter)
    marked = [mark_trade(t, panel, context, settings, book) for t in tape['trades']]
    daily = Counter()
    for item in marked:
        daily.update(item.pnl)
    margin = {}
    for d in range(first, di[dates[-1]]+1):
        margin[d] = settings['margin_rate'] / 252 * max(0., fsum(book[d-1].values()) - equity[d-1])
        assert isclose(daily[d] - margin[d], equity[d]-equity[d-1], rel_tol=1e-9, abs_tol=1e-10)
    assert isclose(fsum(margin.values()), tape['margin'], rel_tol=1e-10, abs_tol=1e-10)
    windows, worst = episodes(equity, context['days'], first)
    assert isclose(worst, row['summary']['drawdown'], abs_tol=1e-12)
    for episode in windows:
        episode_detail(episode, context, marked, repeats, spans, equity, book, margin, settings)
    return dict(ledger_sha256=tape['sha256'], worst=worst, episodes=windows,
                repeats={n: list(events.values()) for n, events in repeats.items()})


def branch_fraction(results):
    def share(result):
        worst = min(result['episodes'], key=lambda episode: episode['depth'])
        return worst['repeats'][2]['net_loss'] / worst['loss']

    return fmean(map(share, results))
