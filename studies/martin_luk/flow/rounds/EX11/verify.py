"""Check saved EX11 signals, open fills, covers, risk, cash and frozen scores."""
from collections import Counter, defaultdict
from datetime import date
import gzip
import json
import math

from . import signals
from .run import KIND, OUT, Q, accounting, dn, ex5, inputs, resources, trade_stats

near = accounting.near


def check_signal(panel, signal):
    j, cross, day = (signal[k] for k in ('column', 'break_day', 'day'))

    def bar(d):
        result = {k: float(panel[k][d, j]) for k in (*signals.BAR, 'e9', 'e21', 'e50')}
        return dict(day=str(panel['days'][d]),
                    **{k: x if math.isfinite(x) else None for k, x in result.items()})

    before, broken = bar(cross - 1), bar(cross)
    assert before['close'] >= before['e50'] and broken['close'] < broken['e50']
    for d in range(cross + 1, day):
        old = bar(d)
        atr = accounting.prior_atr(panel, d, j)
        assert old['close'] < old['e50']
        assert atr is None or old['high'] < old['e50'] - .5 * atr
    previous, current = bar(day - 1), bar(day)
    atr = accounting.prior_atr(panel, day, j)
    near(atr, signal['atr'])
    near(current['e50'], signal['e50'])
    near(current['high'], signal['high'])
    assert current['high'] >= current['e50'] - .5 * atr
    assert signal['ema9_down'] == (current['e9'] < previous['e9'])
    assert signal['ema21_down'] == (current['e21'] < previous['e21'])
    weeks = [date.fromisoformat(str(d)).isocalendar()[:2] for d in panel['days'][:day+1]]
    ends = [i for i, (a, b) in enumerate(zip(weeks, weeks[1:])) if a != b]
    week_close, week_sma = None, None
    if len(ends) >= 10:
        assert signal['week_day'] == ends[-1]
        closes = [bar(i)['close'] for i in ends[-10:]]
        if None not in closes:
            week_close = closes[-1]
            week_sma = math.fsum(closes) / 10
            near(week_close, signal['week_close'])
            near(week_sma, signal['week_sma'])
    weekly_ok = week_close is not None and week_close < week_sma
    assert weekly_ok == (signal['week_close'] is not None and signal['week_close'] < signal['week_sma'])
    return bar, weekly_ok


def check_trade(trade, row, attempt, signal, panel, states):
    arm = row['arm']
    weekly_required, buffer = signals.ARMS[arm]
    day, j = signal['day'], signal['column']
    bar, week_ok = check_signal(panel, signal)
    assert not weekly_required or week_ok
    assert signal['ema9_down'] and signal['ema21_down']
    atr, high, ema = (signal[k] for k in ('atr', 'high', 'e50'))
    assert abs(high - ema) <= .5 * atr
    stop = high + buffer * atr
    near(trade['stop'], stop)
    start = day + 1
    assert trade['entry'] == bar(start)['day']
    fill = bar(start)['open']
    assert 0 < fill < stop
    near(trade['fill'], fill)
    buy, sell = row['settings']['buy_cost'], row['settings']['sell_cost']
    trade_events = trade['executions']
    shares = trade_events[0]['shares']
    equity = attempt['equity']
    admission_equity = equity - shares * fill * sell
    risk = shares * (stop*(1+buy) - fill*(1-sell)) / equity
    short_weight = (attempt['short_gross'] + shares*fill) / admission_equity
    weight = shares*fill / admission_equity
    assert risk <= .005 + 1e-10 and short_weight <= .50 + 1e-10 and weight <= .20 + 1e-10
    assert (attempt['gross'] + shares*fill) / admission_equity <= row['settings']['max_gross'] + 1e-10
    close_ = []
    remaining = shares
    last = len(panel['days']) - 1
    for d in range(start, last + 1):
        candle = bar(d)
        opening, high = candle['open'], candle['high']
        age = d - start
        if age and opening is not None and opening >= stop:
            close_.append((candle['day'], 'gap_stop', opening, remaining))
            break
        if age >= 2 and opening is not None:
            close_.append((candle['day'], 'short_time_open', opening, remaining))
            break
        if age == 1 and opening is not None:
            close_.append((candle['day'], 'short_half_open', opening, shares/2))
            remaining -= shares/2
        if high is not None and high >= stop:
            close_.append((candle['day'], 'stop' if age else 'stop_day0', stop, remaining))
            break
        if d == last:
            mark = next(bar(k)['close'] for k in range(d, start-1, -1) if bar(k)['close'] is not None)
            close_.append((candle['day'], 'end', mark, remaining))
    for e, (when, action, fill, qty) in zip(trade_events[1:], close_, strict=True):
        assert (e['time'], e['action']) == (when, action)
        near(e['price'], fill)
        near(e['shares'], qty)
    exit_day = start + trade['days']
    assert bar(exit_day)['day'] == trade['exit']
    displayed = {signal['break_day'] - 1, signal['break_day'], day - 1, *range(day, exit_day + 1)}
    return dict(arm=arm, leverage=row['leverage'], code=trade['code'], signal=signal,
                week_ok=week_ok, state=states[trade['entry']], stop=stop, risk=risk,
                weight=weight, short_weight=short_weight, executions=trade_events, pnl=trade['pnl'],
                exit=trade['why'], bars=[bar(d) for d in sorted(displayed)])


def timing_layers(local, row, ledger):
    panel, columns = local['A'], local['ci']
    offered, fills = defaultdict(list), defaultdict(list)
    for order in ledger['attempts']:
        if order['side'] > 0:
            offered[order['code']].append((order['day'], order['price']))
    for trade in ledger['trades']:
        if trade['side'] > 0:
            fills[trade['code']].append((trade['entry'], trade['fill']))
    data = Counter()
    for leg in local['snap']['legs']:
        code, start, peak = (leg[k] for k in ('code', 'first', 'peak'))
        prices = panel['close'][:, columns[code]]
        half = float(prices[start - 1] * prices[peak]) ** .5
        data['daily_limit'] += bool(prices[start] <= half)
        lo, hi = local['days'][start], local['days'][peak]

        def timely(items):
            return any(lo <= day <= hi and price <= half for day, price in items)

        data['timely_offer'] += timely(offered[code])
        traded = timely(fills[code])
        data['timely_fill'] += traded
        data['timely_weight'] += traded and (row['captures'][leg['key']]['max_weight'] or 0.) >= .10
    return dict(data, half_segments=row['capture_count'])


def main(out=OUT):
    summary = json.loads((out / 'results.json').read_text())
    assert all(Q.sha(path) == sha for path, sha in summary['sources'].items())
    context, local, states, etf = inputs(out)
    assert context['pins'] == summary['panel_pins'] and etf == summary['etf_sha256']
    panel = local['A']
    with (out / 'signals.jsonl').open() as source:
        setups = {(s['code'], s['signal']): s for s in map(json.loads, source)}
    assert len(setups) > 0
    cases, refs, coverage, layers = {}, {}, {}, {}
    max_error, totals = 0., Counter()
    with (out / 'runs.jsonl').open() as runs, gzip.open(out / 'ledgers.jsonl.gz', 'rt') as saved:
        for a, b in zip(runs, saved, strict=True):
            row, ledger = json.loads(a), json.loads(b)
            identity = tuple(row[k] for k in ('arm', 'leverage', 'seed'))
            arm, lev, seed = identity
            assert identity == tuple(ledger[k] for k in ('arm', 'leverage', 'seed'))
            assert Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
            if arm == 'C1':
                refs[lev, seed] = row, {(t['code'], t['entry'], t['kind']) for t in ledger['trades'] if t['side'] > 0}
            baseline, ref_longs = refs[lev, seed]
            assert row['comparison'] == ex5.compare_diagnostic(row, baseline)
            close_error, pnl = accounting.cash_audit(ledger, row, local)
            accounting.score_audit(ledger, row, local)
            assert row['by_year'] == trade_stats(ledger, states) and row['cash_attribution'] == pnl
            max_error = max(max_error, close_error)
            orders = {(e['code'], e['day']): e['signal'] for e in ledger['short_orders'] if e['resolution'] == 'submitted'}
            attempts = {(e['code'], e['day']): e for e in ledger['attempts']
                        if e['kind'] == KIND and e['reason'] == 'filled'}
            longs = {(t['code'], t['entry'], t['kind']) for t in ledger['trades'] if t['side'] > 0}
            if seed == 0:
                coverage[lev, arm] = dict(same=len(longs & ref_longs), added=len(longs - ref_longs),
                                          omitted=len(ref_longs - longs))
                layers[lev, arm] = timing_layers(local, row, ledger)
            totals.update(accounts=1, trades=len(ledger['trades']), days=len(ledger['curve']['days']))
            for t in ledger['trades']:
                if t['kind'] != KIND:
                    continue
                key = t['code'], t['entry']
                when = orders[key]
                case = check_trade(t, row, attempts.pop(key), setups[t['code'], when], panel, states)
                totals.update(generated=1)
                if seed == 0 and lev == 'L2.8':
                    cases.setdefault((t['entry'], t['code'], when), case)
            assert not attempts
    assert totals['accounts'] == summary['account_count']
    selected = []
    for lo, hi in (('2024-01', '2024-07'), ('2024-07', '2025-01'),
                   ('2025-01', '2025-07'), ('2025-07', '2026-01')):
        eligible = [cases[k] for k in sorted(cases) if lo <= k[0] < hi]
        for exit_ in ('stop_day0', 'short_time_open'):
            choice = next((c for c in eligible if c['exit'] == exit_ and c not in selected), None)
            if choice is not None:
                selected.append(choice)
        for choice in eligible:
            count = sum(lo <= c['executions'][0]['time'] < hi for c in selected)
            if count == 2:
                break
            if choice not in selected:
                selected.append(choice)
    selected.extend(cases[k] for k in sorted(cases) if cases[k] not in selected and len(selected) < 8)
    assert len(selected) == 8
    with (out / 'verification.json').open('x') as output:
        dn.write_row(output, dict(checks=dict(totals), max_close_error=max_error, cases=selected,
                                  long_entries={'/'.join(k): v for k, v in coverage.items()},
                                  timing_layers={'/'.join(k): v for k, v in layers.items()},
                                  rss_mib=resources(out)))
    print(dict(totals), f'cash error {max_error:.3g}', 'eight samples')


if __name__ == '__main__':
    main()
