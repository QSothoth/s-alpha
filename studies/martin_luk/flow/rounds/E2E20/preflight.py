"""Apply the peak-timing and fixed-book screens before any portfolio replay."""

from collections import Counter, defaultdict
from itertools import chain
from math import isfinite
from time import perf_counter

from studies.martin_luk.flow.rounds.E2E11.measure import stop_hit
from studies.martin_luk.flow.rounds.E2E16.measure import Book, PositionChange, Segment, measure_gate, trade_from

from .measure import HORIZON, LEVELS, MEASUREMENT, OUT, WEAK, archived_ledgers, base, ea, references, segment_index

PREFLIGHT = OUT/'preflight.json'
ARMS = ('C-uw', 'C-50', 'C-off')


def weak_exit(arm, cloc, close, fill):
    # Keep K-pre's legacy treatment of an undefined CLoc in the threshold variants.
    if arm == 'C-off':
        return False
    threshold = .50 if arm == 'C-50' else .60
    return not cloc >= threshold and (arm != 'C-uw' or close < fill)


def screen_account(ledger, row, panel, features, context, arms):
    di, ci = context['di'], context['ci']
    day0, last = (di[day] for day in ea.PERIOD)
    warmup = ({'gross_close': 0., 'max_gross': 1.} for _ in range(day0))
    trades = [trade_from(t, di) for t in ledger['trades']]
    book = Book.from_trades(trades, last+1, chain(warmup, ledger['gate']))
    by_code = segment_index(context)
    segments = {s['key']: Segment(s['code'], s['first'], (s['first']+s['peak'])//2, s['peak'])
                for group in by_code.values() for s in group}
    changes = defaultdict(list)
    stats = {arm: Counter() for arm in arms}
    sell = row['settings']['sell_cost']
    for trade, raw in zip(trades, ledger['trades'], strict=True):
        if trade.reason != WEAK:
            continue
        d, end, j = trade.first, trade.exit, ci[trade.code]
        close, cloc = float(panel['close'][d, j]), features.cloc[d, j]
        assert not cloc >= .60
        skipped = [arm for arm in arms if not weak_exit(arm, cloc, close, raw['fill'])]
        if not skipped:
            continue
        related = by_code.get(trade.code, ())
        matching = [g for g in related if g['first'] <= d <= g['peak']+10]
        outside = not any(g['first'] <= end and d <= g['peak'] for g in related)
        horizon = end+HORIZON
        stop = float(panel['low'][d, j])
        hit = stop_hit(panel, j, end, min(last, horizon), stop)
        until = hit[0] if hit else min(last+1, horizon)
        mark = hit[1] if hit else float(panel['close'][horizon, j]) if horizon <= last else None
        if mark is not None and (not isfinite(mark) or mark <= 0):
            mark = None
        for arm in skipped:
            total = stats[arm]
            for seg in matching:
                total['before' if d < seg['peak'] else 'after' if d > seg['peak'] else 'peak'] += 1
            if outside:
                total.update(outside=1, original_pnl=trade.pnl)
                if not (hit and hit[0] == end and hit[2]):
                    total['continued'] += 1
                    if mark is not None:
                        increase = (mark-raw['executions'][-1]['price'])*(1-sell)/raw['fill']
                        total.update(extended_with_price=1, increment=increase)
            changes[arm].append(PositionChange(trade.code, end, until, 'hold', trade))
    return {arm: dict(stats[arm], demand=measure_gate(book, segments, changes[arm])['scopes']) for arm in arms}


def decisions(accounts, arms):
    result = {}
    for arm in arms:
        levels = {}
        for level in LEVELS:
            totals, demand = Counter(), Counter()
            for account in accounts:
                if account['leverage'] == level:
                    row = account['arms'][arm]
                    totals.update({k: v for k, v in row.items() if k != 'demand'})
                    demand.update({k: v for k, v in row['demand'].get('hold/outside', {}).items() if v is not None})
            levels[level] = dict(totals, demand=demand)
        before, post = (sum(s.get(k, 0) for s in levels.values()) for k in ('before', 'after'))
        post += sum(s.get('peak', 0) for s in levels.values())
        outside_bad = all(s.get('extended_with_price', 0) and s['increment']/s['extended_with_price'] <= -.02
                          and s['demand']['additional_days_at_gross_cap'] > 0 for s in levels.values())
        result[arm] = dict(levels=levels, only_before=bool(before and not post), outside_bad=outside_bad,
                           replay=not (before and not post) and not outside_bad)
    return result


def main():
    started = perf_counter()
    base.require_systemd_limits()
    assert not PREFLIGHT.exists()
    measurement = ea.reading(MEASUREMENT)
    assert all(ea.Q.sha(p) == sha for p, sha in measurement['inputs'].items())
    context, _, panel, features, _, _ = base.prepare()
    ea.Q.OUT = OUT
    assert context['pins'] == measurement['pins']
    arms = ARMS if measurement['expand'] else ARMS[:1]
    refs = {k: row for k, row in references().items() if row['arm'] == base.PRIOR}
    accounts = [dict(leverage=r['leverage'], seed=r['seed'],
                     arms=screen_account(ledger, r, panel, features, context, arms))
                for r, ledger in archived_ledgers(refs)]
    result = decisions(accounts, arms)
    base.pools.DUMP(PREFLIGHT, dict(arms=result, measurement=ea.Q.sha(MEASUREMENT),
                                  source=ea.Q.sha(__file__),
                                  seconds=perf_counter()-started, peak_rss_mib=base.pools.peak_rss()))
    print({arm: {k: v for k, v in d.items() if k != 'levels'} for arm, d in result.items()},
          f'{perf_counter()-started:.1f}s', flush=True)


if __name__ == '__main__':
    main()
