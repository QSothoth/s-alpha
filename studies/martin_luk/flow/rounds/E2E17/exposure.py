"""Use the E2E16 gate on raw supply and frozen or observed position intervals."""

from collections import defaultdict
from math import isfinite

from studies.martin_luk.flow.rounds.E2E16 import measure as gate

from .policy import BASE, RULES, due


def book_from(ledger, dates):
    return gate.Book.from_trades((gate.trade_from(t, dates) for t in ledger['trades']),
                                 len(dates), ledger['gate'])


def segment_index(context, dates):
    days = context['days']
    return {g['key']: gate.Segment(g['code'], dates[days[g['first']]],
                                   dates[days[(g['first']+g['peak'])//2]], dates[days[g['peak']]])
            for g in context['snap']['legs']}


def first_half_supply(books, context, dates, segments):
    empty = gate.Book.from_trades((), len(dates))
    index, columns = context['di'], context['ci']
    days = list(dates)
    changes = [gate.PositionChange(g.code, i, i+1, 'signal') for g in segments.values()
               for i in range(g.first, g.midpoint+1) if columns[g.code] in books[index[days[i]]]]
    result = gate.measure_gate(empty, segments, changes)
    covered = sorted(key for key, cell in result['segments'].items() if cell['signal_early'])
    return dict(covered=covered, count=len(covered), segments=len(segments))


def proved_on(close, ema9, first, last, fill, stop):
    width = fill - stop
    return any((price-fill)/width >= 1 and price > ema
               for price, ema in zip(close[first+1:last+1], ema9[first+1:last+1], strict=True))


def first_open(opens, signal, last):
    return next((d for d in range(signal+1, last+1) if isfinite(opens[d]) and opens[d] > 0), None)


def frozen_changes(ledger, book, arm, panel, context, offset):
    slots, entries, age = RULES[arm]
    dates = {day: d for d, day in enumerate(ledger['curve']['days'])}
    rows = {(t['code'], dates[t['entry']]): t for t in ledger['trades']}
    openings = defaultdict(list)
    for fill in ledger['entries']:
        day = dates[fill['day']]
        openings[day].append(book.trades[fill['code'], day])

    active = {}
    for day, openings_today in sorted(openings.items()):
        active = {code: end for code, end in active.items() if end > day}
        admitted = 0
        budget = min(entries, ledger['gate'][day]['max_new'])
        for trade in openings_today:
            if len(active) >= slots or admitted >= budget:
                kind = 'slot_cap' if len(active) >= slots else 'daily_cap'
                yield gate.PositionChange(trade.code, day, trade.stop, kind, trade)
                continue
            original = rows[trade.key]
            signal = day+age-1
            end = trade.stop
            if signal+1 < end:
                j = context['ci'][trade.code]
                close, op, ema9 = (panel[k][:, j] for k in ('close', 'open', 'e9'))
                i = signal+offset
                fill, stop = original['fill'], original['stop']
                if due(age, age, proved_on(close, ema9, day+offset, i, fill, stop), float(close[i]), fill):
                    cut = first_open(op, i, end-1+offset)
                    if cut is not None:
                        end = cut-offset
                        yield gate.PositionChange(trade.code, end, trade.stop, 'probe_cut', trade)
            active[trade.code] = end
            admitted += 1


def observed_changes(book, candidate):
    for key, trade in candidate.trades.items():
        original = book.trades.get(key)
        if original is None:
            yield gate.PositionChange(trade.code, trade.first, trade.stop, 'new')
        elif trade.stop > original.stop:
            yield gate.PositionChange(trade.code, original.stop, trade.stop, 'extended', original)
    for key, trade in book.trades.items():
        other = candidate.trades.get(key)
        if other is None:
            yield gate.PositionChange(trade.code, trade.first, trade.stop, 'removed', trade)
        elif other.stop < trade.stop:
            yield gate.PositionChange(trade.code, other.stop, trade.stop, 'shortened', trade)
