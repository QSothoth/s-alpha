"""Screen the three trailing lines on the sealed K-pre selection-period book."""

from collections import Counter, defaultdict
from itertools import chain
from math import isfinite
from pathlib import Path
from time import perf_counter

import numpy as np

from studies.martin_luk.flow.rounds.E2E16.measure import Book, PositionChange, Segment, measure_gate, trade_from
from studies.martin_luk.flow.rounds.E2E20.measure import LEVELS, archived_ledgers, base, ea, references, segment_index

from .trail import ARMS, Lines

OUT = base.OUT.with_name('e2e21')
PREREG = Path(__file__).with_name('PREREG_CN.md')
TASK = OUT.parent/'task-e2e21-winner-trail.md'
PREFLIGHT = OUT/'preflight.json'
HORIZON = 20


def alternatives(trade, j, first, exit_day, final_signal, last, td, lines):
    """Freeze the funded trade and T-D schedule. Return changed signal/fill paths."""
    panel = lines.panel
    op, low, close, e9 = (panel[k][:, j] for k in ('open', 'low', 'close', 'e9'))
    reason = trade['why']
    # For a booked opening exit, its signal is the last close still managed.
    last_close = final_signal if final_signal is not None else exit_day-int(reason != 'end')
    days = slice(first+1, last_close+1)
    prices = close[days].astype(float)
    width = trade['fill']-trade['stop']
    armed_at = np.flatnonzero(((prices-trade['fill'])/width >= 2) & (op[days] > 0))
    if not armed_at.size:
        return
    armed_at = first+1+int(armed_at[0])
    floor = float(low[first])
    horizon = min(last, exit_day+HORIZON)
    for arm in ARMS:
        for d in range(armed_at, last_close+1):
            if (d not in td and 0 < op[d] < float('inf') and floor <= close[d] and
                    close[d] < lines.threshold(arm, d, j, d > armed_at)):
                yield arm, d, None, None
                break
        else:
            if reason != 'ema21':
                continue
            # Preserving the position past the original sale can expose its hard stop.
            # The prior signal has been withdrawn, so the old sale does not run at this open.
            signal = None
            trail_signal = None
            for d in range(exit_day, horizon+1):
                opening = float(op[d])
                if 0 < opening < float('inf'):
                    if signal is not None:
                        yield arm, trail_signal, d, opening
                        break
                    if opening <= floor or low[d] <= floor:
                        yield arm, None, d, min(opening, floor)
                        break
                    line = float(e9[d]) if d in td else lines.threshold(arm, d, j, True)
                    if 0 < close[d] < line:
                        signal = d
                        trail_signal = d if d not in td else None
            else:
                mark = float(close[horizon]) if horizon == exit_day+HORIZON else None
                yield arm, trail_signal, horizon+1, mark if mark is not None and 0 < mark < float('inf') else None


def displaced(book, changes, gates, locked_last):
    """Count baseline openings that cannot all coexist with the frozen carry."""
    added = defaultdict(set)
    for change in changes:
        for d in range(change.first, min(change.stop, locked_last)+1):
            if change.code not in book.holdings[d-1]:
                added[d].add(change.code)
    count = 0
    for d, extra in added.items():
        openings = book.openings[d]
        same = len(openings & extra)
        room = max(0, min(gates[d]['max_new'], 15-len(book.holdings[d-1] | extra)))
        count += same + max(0, len(openings)-same-room)
    return count


def screen(row, ledger, lines, context, by_code, segments):
    di, ci = context['di'], context['ci']
    start, last = (di[day] for day in ea.PERIOD)
    warmup = ({'gross_close': 0., 'max_gross': 1.} for _ in range(start))
    gates = {di[g['day']]: g for g in ledger['gate']}
    td = {di[day] for day in row['policy']['active_days']}
    trades = [trade_from(t, di) for t in ledger['trades']]
    book = Book.from_trades(trades, last+1, chain(warmup, ledger['gate']))
    stats = {arm: Counter() for arm in ARMS}
    changes = defaultdict(list)
    fee = row['settings']['sell_cost']
    for trade, raw in zip(trades, ledger['trades'], strict=True):
        first, end, j = trade.first, trade.exit, ci[trade.code]
        final = raw['executions'][-1]
        signal = di[final['signal_day']] if 'signal_day' in final else None
        groups = by_code.get(trade.code, ())
        outside = not any(s['first'] <= end and first <= s['peak'] for s in groups)
        for arm, observed, finish, mark in alternatives(raw, j, first, end, signal, last, td, lines):
            total = stats[arm]
            if observed is not None:
                for seg in groups:
                    peak = seg['peak']
                    if seg['first'] <= observed <= peak+10:
                        total['before' if observed < peak else 'after' if observed > peak else 'peak'] += 1
            if finish is None:
                total['same_signal' if observed == signal and raw['why'] == 'ema21' else 'earlier_signal'] += 1
                continue
            if not outside or (finish == end and mark == lines.panel['open'][end, j]):
                continue
            # A same-day intraday stop still consumes the slot at that day's reservation.
            total['extended'] += 1
            if mark is not None:
                invested = sum(e['price']*e['shares'] for e in raw['executions'] if e['action'] in ('entry', 'add'))
                total.update(priced=1, increment=(mark-final['price'])*final['shares']*(1-fee)/invested)
            changes[arm].append(PositionChange(trade.code, end, finish, 'hold', trade))
    for arm, proposed in changes.items():
        demand = measure_gate(book, segments, proposed)['scopes'].get('hold/outside', {})
        stats[arm].update({k: v for k, v in demand.items() if v is not None})
        stats[arm]['displaced_floor'] = displaced(book, proposed, gates, last)
    return stats


def main():
    started = perf_counter()
    base.require_systemd_limits()
    assert not PREFLIGHT.exists()
    assert PREREG.read_bytes() == (OUT/PREREG.name).read_bytes()
    context, _, panel, _, _, _ = base.prepare()
    ea.Q.OUT = OUT
    seal = ea.reading(base.OUT/'manifest.json')
    assert context['pins'] == seal['pins'] and context['days'][-1] == ea.PERIOD[-1]
    lines = Lines(context['days'], panel)
    by_code = segment_index(context)
    segments = {s['key']: Segment(s['code'], s['first'], (s['first']+s['peak'])//2, s['peak'])
                for group in by_code.values() for s in group}
    refs = {k: r for k, r in references().items() if r['arm'] == base.PRIOR}
    assert len(refs) == len(LEVELS)*len(ea.SEEDS)
    totals = {arm: {level: Counter() for level in LEVELS} for arm in ARMS}
    frozen_index = None
    for row, ledger in archived_ledgers(refs):
        index = [(g['day'], g['cutoff'], g['index_below']) for g in ledger['gate']]
        if frozen_index is None:
            frozen_index = index
        assert frozen_index == index
        for arm, values in screen(row, ledger, lines, context, by_code, segments).items():
            totals[arm][row['leverage']].update(values)
    decisions = {}
    for arm, levels in totals.items():
        before = sum(r['before'] for r in levels.values())
        not_before = sum(r['peak']+r['after'] for r in levels.values())
        outside_bad = all(r['priced'] and r['increment']/r['priced'] <= -.02
                          and r['additional_days_at_gross_cap'] for r in levels.values())
        decisions[arm] = dict(levels=levels, only_before=bool(before and not not_before),
                              outside_bad=bool(outside_bad), replay=not (before and not not_before or outside_bad))
    paths = (TASK, PREREG, Path(__file__), Path(__file__).with_name('trail.py'), base.OUT/'manifest.json')
    base.pools.DUMP(PREFLIGHT, dict(arms=decisions, pins=context['pins'], index_gate_sha256=ea.Q.digest(frozen_index),
                                  inputs={str(p): ea.Q.sha(p) for p in paths},
                                  seconds=perf_counter()-started, peak_rss_mib=base.pools.peak_rss()))
    print(decisions, f'{perf_counter()-started:.1f}s', flush=True)


if __name__ == '__main__':
    main()
