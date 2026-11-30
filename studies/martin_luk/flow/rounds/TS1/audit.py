"""Rebuild TS1 decisions from bars and reconcile the inherited G1 accounting."""
from collections import Counter, defaultdict
from itertools import groupby
import inspect
from math import isfinite
from statistics import fmean, median

from studies.martin_luk.flow.rounds.EX4.review import trade_marks
from studies.martin_luk.flow.rounds.EX5 import review as ex5
from studies.martin_luk.flow.rounds.LK1.likeness import annual_stats

from .engine import ADR_STAGES, NARROW, WINDOW, price_or_none, substitute

TIME_EXITS = {'time_open', 'trial_rotation'}


def proof_audit(verify):
    """Supply TS1's active line and thresholds to the independent G1 proof audit."""
    source = inspect.getsource(verify)
    source = substitute(source, '    counts = Counter()', '''    counts = Counter()
    trials = {(r['code'], r['entry']): r for r in ledger['trials']}''')
    source = substitute(source, '        j = ci[t[\'code\']]', '''        trial = trials[ident]
        j = ci[t['code']]''')
    source = substitute(source, '            if active is None:', '''            use_trial = (row['arm'] in NARROW and (trial['proof'] is None or day <= trial['proof']))
            entry_low = price_or_none(A['low'][di[t['entry']], j])
            if use_trial and entry_low is not None:
                active = entry_low
            if active is None:''')
    source = substitute(source, '                assert close >= fill + multiple * width and close > selected',
                        '''                threshold = fill + multiple * width
                if row['arm'] == 'TS-b':
                    adr = float(A['adr'][di[t['entry']]-1, j])
                    assert isfinite(adr) and adr > 0
                    threshold = fill + ADR_STAGES[stage] * (fill * adr / 100)
                assert close >= threshold and close > selected''')
    scope = dict(verify.__globals__, NARROW=NARROW, ADR_STAGES=ADR_STAGES,
                 isfinite=isfinite, price_or_none=price_or_none)
    exec(compile(source, __file__, 'exec'), scope)
    return scope[verify.__name__]


def order_audit(ledger, row, x):
    """Audit first proof, initial low, five-day evidence and first executable open."""
    A, days, di, ci = (x[key] for key in ('A', 'days', 'di', 'ci'))
    stop_days = defaultdict(list)
    for event in ledger['stop_trace']:
        stop_days[event['code'], event['entry']].append(event)
    trials = {(r['code'], r['entry']): r for r in ledger['trials']}
    long_trades = [t for t in ledger['trades'] if t['side'] > 0]
    actual = {(t['code'], t['entry']) for t in long_trades}
    assert trials.keys() == actual, (row['pool'], row['arm'], len(ledger['trials']), len(trials),
                                     len(actual), sorted(actual - trials.keys())[:10],
                                     sorted(trials.keys() - actual)[:10])
    exits, duration, unreached = [], [], []
    reasons = Counter()
    timed = defaultdict(list)
    winners = []
    equity = dict(zip(ledger['curve']['days'], ledger['curve']['equity'], strict=True))
    arm = row['arm']
    for trade in long_trades:
        code, entry = trade['code'], trade['entry']
        trial = trials[code, entry]
        j, start, end = ci[code], di[entry], di[trade['exit']]
        adr = price_or_none(A['adr'][start-1, j]) if start else None
        width = trade['fill'] * adr / 100 if adr is not None else None
        assert trial['low'] == price_or_none(A['low'][start, j])
        if width is None:
            assert trial['adr'] is None
        else:
            ex5.near(trial['adr'], width)
        last_close = end if trade['why'] == 'end' else end - (trade['why'] in TIME_EXITS | {'close_stop'})
        progress = next((str(days[d]) for d in range(start, min(start+WINDOW-1, last_close)+1)
                         if width is not None and A['close'][d, j] > trade['fill'] + .5*width), None)
        # G1 risk sells before recording close state, so a same-close closure can remove the observation.
        if progress != trial['progress']:
            assert trial['progress'] is None and progress == trade['exit']
        proof = None
        level = (trade['fill'] + (trade['fill'] - trade['stop']) if arm != 'TS-b' else
                 trade['fill'] + .5*width if width is not None else float('inf'))
        for trace in stop_days[code, entry]:
            d = di[trace['day']]
            if (not trace['signal'] and A['close'][d, j] >= level
                    and A['close'][d, j] > A['e9'][d, j]):
                proof = trace['day']
                break
        assert proof == trial['proof'], (arm, code, entry, proof, trial)
        length = (di[proof] if proof is not None else end) - start
        duration.append(length)
        if proof is None and trade['why'] != 'end':
            unreached.append(length)
        if proof is None and trade['why'] == 'end':
            reasons['censored'] += 1

        event = None
        if trial['narrow'] is not None:
            signal = di[trial['narrow']]
            assert arm in NARROW and proof is None and signal > start
            assert A['close'][signal, j] < A['low'][start, j]
            assert trade['trail_signal'] == trial['narrow']
            assert trade['why'] in ('close_stop', 'end', 'margin_call', 'gross')
            if trade['why'] == 'close_stop':
                event = ('narrow', signal)
        if trial['timeout'] is not None:
            signal = di[trial['timeout']]
            assert signal - start == WINDOW-1, (arm, trade, trial)
            assert proof is None or (arm == 'TS-c' and proof > trial['timeout'])
            if arm in NARROW:
                assert trial['progress'] is None and trade['trail_signal'] == trial['timeout']
            if trade['why'] in TIME_EXITS:
                event = ('time', signal)
        if event:
            reason, signal = event
            assert signal < end
            assert not any(price_or_none(o) is not None for o in A['open'][signal+1:end, j])
            price = trade['executions'][-1]['price']
            ex5.near(price, float(A['open'][end, j]))
            returns = []
            if reason == 'time':
                for d in range(end+1, end+11):
                    close = price_or_none(A['close'][d, j]) if d < len(days) else None
                    returns.append(close / price - 1 if close is not None else None)
                for horizon in (1, 5, 10):
                    if returns[horizon-1] is not None:
                        timed[horizon].append(returns[horizon-1])
            exits.append(dict(code=code, entry=entry, signal=str(days[signal]), exit=trade['exit'],
                              reason=reason, price=price, path=returns))
            reasons[reason] += 1
        if trade['why'] in TIME_EXITS:
            assert event is not None and event[0] == 'time'
        if trade['why'] != 'end' and trade['pnl'] > 0:
            weight = max(value / equity[str(days[d])] for d, value, _ in trade_marks(trade, x, row['settings']))
            winners.append(weight)

    # A segment only counts if the stop ended the last held interval before the peak.
    by_code = defaultdict(list)
    for t in long_trades:
        by_code[t['code']].append(t)
    lost = []
    for segment in x['snap']['legs']:
        code, first, peak = (segment[k] for k in ('code', 'first_date', 'peak_date'))
        eligible = [e for e in exits if e['reason'] == 'narrow' and e['code'] == code
                    and max(first, e['entry']) < e['exit'] < peak]
        if not eligible:
            continue
        last = max(eligible, key=lambda e: e['exit'])
        if not any(last['exit'] <= t['entry'] <= peak or t['exit'] > last['exit'] >= t['entry']
                   for t in by_code[code]):
            lost.append(dict(segment=segment['key'], **last))

    t_stats = annual_stats(ledger['trades'])
    trades = ledger['trades']
    positive = sorted((t for t in trades if t['pnl'] > 0 and t['why'] != 'end'), key=lambda t: -t['pnl'])
    concentration = {}
    for year, items in groupby(sorted(positive, key=lambda t: t['entry'][:4]), key=lambda t: t['entry'][:4]):
        pnl = [t['pnl'] for t in items]
        concentration[year] = sum(pnl[:3]) / sum(pnl)
    exposures = [e['weight_after'] for t in long_trades for e in t['executions'] if e['action'] == 'add']
    max_weight = max(exposures, default=0.)
    assert max_weight <= .30 + 1e-10
    day_counts = Counter(day[:4] for day in equity)
    concurrent = sum(row['behavior'][year]['concurrent_mean'] * n
                     for year, n in day_counts.items()) / len(equity)
    row['ts1'] = dict(concurrent=concurrent, n=len(duration), life=fmean(duration), unconfirmed_life=fmean(unreached) if unreached else None,
                      confirmed=sum(r['proof'] is not None for r in trials.values()),
                      reasons=dict(reasons), lost=lost, winner_weight=median(winners) if winners else None,
                      all_winners=len(winners), stats=t_stats, concentration=concentration,
                      max_add_weight=max_weight,
                      time_returns=dict(timed))
    ledger['trial_exits'] = exits
