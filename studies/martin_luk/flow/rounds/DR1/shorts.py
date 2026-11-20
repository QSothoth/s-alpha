"""Reuse E2E3's short book alongside an audited K-pre long path."""
from collections import Counter
from math import isclose

from studies.martin_luk.flow.rounds.E2E2.gate import adapt
from studies.martin_luk.flow.rounds.E2E3 import book, run, verify
from studies.martin_luk.flow.rounds.E2E21.run import SALE_REASONS
from studies.martin_luk.flow.rounds.EX11.signals import first_rallies

CAPS = {'DR-b': .25, 'DR-c': .40}
MAX_SHORTS = 4

# K-pre can enter at the open or later in the range, unlike the E2E3 long input.
# Use the saved entry phase, not equality to the opening price, to make the cut.
long_marks = adapt(book.long_marks, [
    ('    fills = defaultdict(list)', "    fills = defaultdict(list)\n"
     "    phases = {(e['day'], e['code']): e['phase'] for e in ledger['entries']}"),
    ("                fills[fill['time'], action == 'entry'].append((j, fill))",
     "                late = action == 'stop' or (action == 'entry'\n"
     "                    and phases[fill['time'], trade['code']] != 'open')\n"
     "                fills[fill['time'], late].append((j, fill))"),
    ("                assert price == float(panel['close' if close_phase else 'open'][d, j])",
     "                if close_phase:\n"
     "                    assert action in ('entry', 'stop') and panel['low'][d, j] <= price <= panel['high'][d, j]\n"
     "                else:\n"
     "                    assert price == float(panel['open'][d, j])"),
    ('                if buy:\n                    last_close.setdefault(j, price)',
     '                if buy:\n                    last_close.setdefault(j, price)\n'
     '                    at_open.setdefault(j, price)'),
    ("        assert len(fills[day, True]) == gate['entries'] <= days_max",
     "        assert sum(f['action'] == 'entry' for phase in (False, True) for _, f in fills[day, phase]) "
     "== gate['entries'] <= days_max"),
], SALE_REASONS=book.SALE_REASONS | SALE_REASONS | {'weak_close', 'stop'})

short_room = adapt(book.short_room, [], MAX_SHORTS=MAX_SHORTS)
replay = adapt(book.replay, [], CAPS=CAPS, MAX_SHORTS=MAX_SHORTS, short_room=short_room)
combine = adapt(run.combined, [], CAPS=CAPS)


def candidates(panel, context, deep):
    return sorted(
        (r for r in first_rallies(panel) if r.day + 1 in deep and r.eligible(True)),
        key=lambda r: (r.day, context['codes'][r.column]),
    )


def orders(rallies, mask, deep, context):
    return run.order_book(rallies, range(len(context['codes'])), mask, deep, 'S-25g', len(context['days']))


def audit(row, ledger, long_ledger, panel, context, deep, orders_by_day):
    totals = Counter()
    caps = row['settings']
    stop_by_key = {(d, j): stop for d, orders in orders_by_day.items() for j, stop in orders}
    short_trades = [t for t in ledger['trades'] if t['side'] == -1]
    by_key = {(t['entry'], t['code']): t for t in short_trades}
    assert len(by_key) == len(short_trades)
    assert [t for t in ledger['trades'] if t['side'] == 1] == long_ledger['trades']
    offset = context['di'][ledger['curve']['days'][0]]
    delta = [0.] * len(ledger['curve']['days'])
    end_fee = 0.
    for trade in short_trades:
        d, j = context['di'][trade['entry']], context['ci'][trade['code']]
        assert d in deep and stop_by_key[d, j] == trade['stop']
        end_fee += verify.check_short(trade, context, panel, caps, offset, delta)
        for event in trade['executions']:
            if event['action'] != 'end':
                k, price = context['di'][event['time']], event['price']
                assert 0 < panel['low'][k, j] <= price <= panel['high'][k, j]
                totals['executable'] += 1
            totals[event['action']] += 1
        # The stop is close-based. Track remaining high touches and stop overruns.
        for k in range(d, context['di'][trade['exit']]):
            if panel['high'][k, j] >= trade['stop'] >= panel['close'][k, j]:
                totals['intraday_only_touch_days'] += 1
        if trade['why'] == 'short_close_stop':
            last = trade['executions'][-1]
            totals['stop_covers_above_anchor'] += last['price'] > trade['stop']
    assert isclose(end_fee, ledger['short_end_fee'], abs_tol=1e-10)

    pnl, max_error = 0., 0.
    for info, expected, actual, change in zip(ledger['short_audit'], long_ledger['curve']['equity'],
                                              ledger['curve']['equity'], delta, strict=True):
        d = context['di'][info['day']]
        assert info['shorts'] <= MAX_SHORTS and len(info['accepted']) <= book.MAX_SHORT_NEW
        assert max(info['open_count'], info['count']) <= book.MAX_TOTAL
        assert isclose(info['short_pnl'], change, abs_tol=1e-10)
        pnl += change
        max_error = max(max_error, abs(actual - expected - pnl))
        totals['overlap_days'] += info['overlap'] > 0
        for entry in info['accepted']:
            t = by_key.pop((info['day'], entry['code']))
            assert d in deep
            risk = t['executions'][0]['shares'] * (
                t['stop'] * (1 + caps['buy_cost']) - t['fill'] * (1 - caps['sell_cost']))
            assert isclose(risk / entry['equity'], entry['risk'], abs_tol=1e-10)
            assert entry['risk'] <= book.RISK + 1e-10 and entry['weight'] <= .30 + 1e-10
            assert entry['gross'] <= CAPS[row['variant']] + 1e-10
            assert entry['total_gross'] <= caps['max_gross'] + 1e-10
    assert not by_key and max_error < 1e-9
    return dict(totals, max_equity_error=max_error)
