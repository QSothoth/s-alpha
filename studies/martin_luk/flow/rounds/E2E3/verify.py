"""Reconcile saved short fills and daily equity independently of order replay."""

from collections import Counter, defaultdict
from math import isclose, isfinite
from statistics import fmean

from .book import CAPS
from .run import BASE, METRICS, compare_rows, identity
from studies.martin_luk.flow.rounds.E2E1 import run as ea


def check_short(trade, context, panel, settings, offset, delta):
    days, indices = context['days'], context['di']
    start, end = (indices[trade[key]] for key in ('entry', 'exit'))
    j = context['ci'][trade['code']]
    stop = float(panel['high'][start-1, j])
    assert stop == trade['stop']
    assert trade['signal_day'] == days[start-1]
    assert trade['fill'] == float(panel['open'][start, j]) < stop
    buy, sell, borrow = (settings[k] for k in ('buy_cost', 'sell_cost', 'borrow_rate'))
    events = defaultdict(list)
    for event in trade['executions']:
        events[indices[event['time']]].append(event)
    full = trade['executions'][0]['shares']
    shares = cash = short_value = 0.
    mark = trade['fill']
    stopped = None
    end_fee = 0.
    for d in range(start, end+1):
        opening, close = (float(panel[key][d, j]) for key in ('open', 'close'))
        flow = -shares * mark * borrow / 252
        if d == start:
            expected = ['entry']
        elif isfinite(opening) and opening > 0:
            if stopped is not None:
                expected = ['short_close_stop']
            else:
                expected = ['short_half_open' if d-start == 1 else 'short_time_open']
        else:
            expected = []
        fills = events[d]
        assert [e['action'] for e in fills if e['action'] != 'end'] == expected
        for event in fills:
            action, price, amount = (event[key] for key in ('action', 'price', 'shares'))
            if action == 'end':
                assert d == context['di']['2025-12-31']
                continue
            assert opening == price
            if action == 'entry':
                flow += amount * price * (1-sell)
                shares += amount
            else:
                assert amount == (full/2 if action == 'short_half_open' else shares)
                if action == 'short_close_stop':
                    assert event['signal_day'] == days[stopped]
                flow -= amount * price * (1+buy)
                shares -= amount
        if isfinite(close) and close > 0:
            mark = close
            if shares and close > stop and stopped is None:
                stopped = d
        cash += flow
        delta[d-offset] += flow + short_value - shares*mark
        short_value = shares*mark
    if trade['why'] == 'end':
        last = trade['executions'][-1]
        assert last['shares'] == shares and last['price'] == mark
        end_fee = short_value * buy
        cash -= short_value + end_fee
    else:
        assert shares == 0 and trade['why'] == expected[-1]
    assert isclose(cash, trade['pnl'], abs_tol=1e-10)
    return end_fee


def verify(out, rows, seal, context, panel):
    seen = set()
    counts = Counter()
    baseline_over = defaultdict(list)
    error = 0.
    offset = context['di']['2024-01-02']
    for ledger in ea.read_rows(out/'ledgers.jsonl.gz'):
        arm, key = ledger['arm'], identity(ledger)
        row = rows[arm, *key]
        assert (arm, *key) not in seen
        seen.add((arm, *key))
        curve = ledger['curve']
        assert ea.Q.digest([ledger['trades'], curve]) == ledger['sha256'] == row['ledger_sha256']
        assert ea.dn.period_results(curve) == row['periods']
        assert row['mask_sha256'] == seal['masks'][str(row['seed'])]
        if arm == BASE:
            reference = row
            baseline = ledger
            mask = ea.mask_for(panel['close'].shape, row['seed'])
            assert ea.mask_digest(mask) == row['mask_sha256']
            if row['pool'] == 'full':
                cap = row['settings']['max_gross']
                baseline_over[row['leverage']].append(sum(d['gross_close'] > cap+1e-10 for d in ledger['gate']))
            counts['reference'] += 1
            continue
        assert identity(baseline) == key
        assert baseline['sha256'] == ledger['reference_sha256']
        assert [t for t in ledger['trades'] if t['side'] > 0] == baseline['trades']
        assert row['vs_ridx'] == compare_rows(row, reference, dict(
            METRICS, short_score=lambda r: r['summary']['annual']['2025']['parts']['short'],
            weak_2025=lambda r: r['shorts']['2025']['weak_total']))
        delta = [0.] * len(curve['days'])
        short_trades = [t for t in ledger['trades'] if t['side'] < 0]
        fee = sum(check_short(t, context, panel, row['settings'], offset, delta) for t in short_trades)
        assert isclose(fee, ledger['short_end_fee'], abs_tol=1e-10)
        by_key = {(t['entry'], t['code']): t for t in short_trades}
        carry = 0.
        for a, daily, equity, original, gate in zip(
                ledger['short_audit'], delta, curve['equity'], baseline['curve']['equity'], ledger['gate'], strict=True):
            day = a['day']
            assert day == gate['day']
            carry += daily
            assert isclose(daily, a['short_pnl'], abs_tol=1e-10)
            error = max(error, abs(equity - original - carry))
            assert len(a['accepted']) <= 2 and a['shorts'] <= 3
            assert a['count'] <= 15 and a['open_count'] <= 15
            if arm == 'S-25g' and a['accepted']:
                assert gate['index_below'] == 2
            for fill in a['accepted']:
                t = by_key.pop((day, fill['code']))
                assert mask is None or not mask[context['di'][day], context['ci'][fill['code']]]
                shares = t['executions'][0]['shares']
                settings = row['settings']
                risk = shares * (t['stop']*(1+settings['buy_cost'])-t['fill']*(1-settings['sell_cost']))
                assert isclose(risk/fill['equity'], fill['risk'], abs_tol=1e-10)
                assert fill['risk'] <= .005+1e-10
                assert fill['gross'] <= CAPS[arm]+1e-10
                assert fill['total_gross'] <= settings['max_gross']+1e-10
                assert fill['weight'] <= .30+1e-10
        assert not by_key
        counts.update(candidate=1, short_trades=len(short_trades), account_days=len(delta))
    assert set(rows) == seen and len(seen) == seal['count']
    assert error < 1e-9
    result = dict(counts, max_equity_error=error,
                  baseline_over={level: fmean(days) for level, days in baseline_over.items()})
    print(result, flush=True)
    return result
