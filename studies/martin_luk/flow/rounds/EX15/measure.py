"""Measure EX15 proof dates on the immutable R05 trade lifetimes."""
from collections import Counter, defaultdict
from functools import lru_cache
import gzip
import json
from math import isfinite, log
from statistics import fmean, median

from studies.martin_luk.flow.rounds.EX10b import run as r05
from studies.martin_luk.flow.rounds.EX12.run import SEGMENTS
from studies.martin_luk.flow.rounds.PF0 import features as pf0

OUT = r05.OUT.with_name('ex15')
LEDGERS = r05.OUT / 'ledgers.jsonl.gz'
RUNS = r05.OUT / 'runs.jsonl'
PIN = r05.OUT / 'run_manifest.json'
Q, accounts = r05.Q, r05.accounts
DEFINITIONS = {'A1': (1., True), 'F1': (.5, True), 'P2': (0., False), 'P3': (0., True)}
ARMS = tuple(arm + suffix for arm in DEFINITIONS for suffix in ('', '+JS1'))


def hit(arm, close, ema9, fill, stop):
    multiple, require_ema = DEFINITIONS[arm]
    crosses = close >= fill + multiple * (fill - stop) if multiple else close > fill
    return crosses and (not require_ema or close > ema9)


def allowed(phase):
    return phase in (1, 2)


def identity(trade):
    return trade['code'], trade['entry']


def saved_rows():
    with RUNS.open() as stream:
        return {(r['pool'], r['leverage'], r['seed']): r for r in map(json.loads, stream) if r['arm'] == 'R05'}


def saved_ledgers():
    wanted = {'L0', 'full'}
    with gzip.open(LEDGERS, 'rt') as source:
        for line in source:
            row = json.loads(line)
            if (row['arm'], row['leverage'], row['seed']) == ('R05', 'L2.8', 0) and row['pool'] in wanted:
                wanted.remove(row['pool'])
                yield row
                if not wanted:
                    return
    raise ValueError(f'Missing R05 ledgers for {wanted}')


def probes(ledger, panel, di, ci):
    @lru_cache(maxsize=None)
    def phases(j):
        bars = tuple(panel[k][:, j] for k in ('close', 'high', 'low'))
        return pf0.states(pf0.stage(*bars)[0])

    traces = defaultdict(list)
    for trace in ledger['stop_trace']:
        if not trace['signal']:
            traces[identity(trace)].append(trace)
    first_attempt = {}
    for order in ledger['proof_attempts']:
        if order['stage'] == 1:
            first_attempt.setdefault(identity(order), order['proof_day'])

    cutoff = di[ledger['curve']['days'][-1]]
    result = {}
    for trade in ledger['trades']:
        if trade['side'] < 0:
            continue
        key = identity(trade)
        assert key not in result
        j, start, end = ci[key[0]], di[key[1]], di[trade['exit']]
        fill, stop = trade['fill'], trade['stop']
        assert 0 < stop < fill
        close, ema9 = panel['close'][:, j], panel['e9'][:, j]
        phase = phases(j)
        at_end = trade['why'] == 'end'
        two_r = fill + 2 * (fill - stop)
        last_held_close = end if at_end else end - 1
        assert end <= cutoff
        events = {}
        for trace in traces[key]:
            d = di[trace['day']]
            assert start <= d <= end
            if d > last_held_close or not isfinite(close[d]):
                continue
            for arm in DEFINITIONS:
                if not hit(arm, close[d], ema9[d], fill, stop):
                    continue
                gated = arm + '+JS1'
                if arm in events and (gated in events or not allowed(phase[d])):
                    continue
                cleared = None if at_end and cutoff - d < 5 else not at_end and end - d <= 5
                future = next((i for i in range(d + 1, last_held_close + 1) if close[i] >= two_r), None)
                event = dict(day=trace['day'], lag=d-start, close=float(close[d]),
                    phase=int(phase[d]) if isfinite(phase[d]) else None, cleared=cleared,
                    two_r_day=str(panel['days'][future]) if future is not None else None,
                    two_r_now=bool(close[d] >= two_r), marked_at_end=at_end)
                events.setdefault(arm, event)
                if allowed(phase[d]):
                    events.setdefault(gated, event)
            if len(events) == len(ARMS):
                break
        if key in first_attempt:
            assert events['A1']['day'] == first_attempt[key], (key, events['A1'], first_attempt[key])
        result[key] = dict(trade=trade, events=events)
    assert len(result) == len(ledger['entries'])
    return result, len(first_attempt)


def measured_segments(trials, segments, di):
    by_code = defaultdict(list)
    for (code, entry), trial in sorted(trials.items()):
        by_code[code].append((entry, trial))
    results = []
    for segment in segments:
        start, peak = segment['start'], segment['peak']
        first = next((trial for entry, trial in by_code[segment['code']] if start <= entry <= peak), None)
        entry = first['trade']['entry'] if first else None
        events = {}
        for arm, event in (first['events'].items() if first else ()):
            if event['day'] <= peak:
                progress = log(event['close'] / segment['prev_close']) / log(segment['peak_close'] / segment['prev_close'])
                events[arm] = dict(day=event['day'], lag=event['lag'], progress=progress)
        results.append(dict(segment, entry=entry, penalty=di[peak] - di[entry or start] + 1, events=events))
    return results


def summarize(segments, full_pool):
    summary = {}
    for arm in ARMS:
        reached = [s['events'][arm] for s in segments if arm in s['events']]
        events = [t['events'][arm] for t in full_pool if arm in t['events']]
        phases = defaultdict(Counter)
        for e in events:
            label = {True: 'cleared', False: 'survived', None: 'censored'}[e['cleared']]
            phases[str(e['phase'])][label] += 1
        summary[arm] = dict(segments=len(reached),
            lag_median=median(e['lag'] for e in reached) if reached else None,
            progress_median=median(e['progress'] for e in reached) if reached else None,
            lag_sum=sum(s['events'][arm]['lag'] if arm in s['events'] else s['penalty'] for s in segments),
            proofs=len(events), cleared=sum(e['cleared'] is True for e in events),
            known=sum(e['cleared'] is not None for e in events), phase_counts=phases,
            two_r=sum(e['two_r_day'] is not None for e in events),
            two_r_now=sum(e['two_r_now'] for e in events), marked_at_end=sum(e['marked_at_end'] for e in events))
    return summary


def select(summary):
    base = summary['A1']
    assert base['known']
    eligible = [arm for arm, r in summary.items() if r['known'] and r['lag_sum'] < base['lag_sum']
                and r['cleared'] * base['known'] <= base['cleared'] * r['known']]
    return min(eligible, key=lambda arm: (summary[arm]['lag_sum'], -summary[arm]['segments'],
        '+' in arm, ARMS.index(arm)), default=None)


def self_review(trials, arm, x):
    panel, di, ci = x['A'], x['di'], x['ci']
    candidates = sorted((t for t in trials if arm in t['events']),
        key=lambda t: (t['events'][arm]['day'], *identity(t['trade'])))
    sample = []
    for cleared in (False, True):
        group = [t for t in candidates if t['events'][arm]['cleared'] is cleared][:5]
        assert len(group) == 5
        for trial in group:
            t, e = trial['trade'], trial['events'][arm]
            start = di[t['entry']]
            end = min(di[t['exit']], di[e['day']] + 5)
            j = ci[t['code']]
            closes = panel['close'][:, j]
            states = pf0.states(pf0.stage(*(panel[k][:, j] for k in ('close', 'high', 'low')))[0])
            actions = defaultdict(list)
            for action in t['executions']:
                actions[action['time']].append(action)
            rows = []
            for d in range(start, end + 1):
                day = str(panel['days'][d])
                bars = {k: float(panel[k][d, j]) if isfinite(panel[k][d, j]) else None
                        for k in ('open', 'high', 'low', 'close', 'e9')}
                value_r = (float(closes[d]) - t['fill']) / (t['fill'] - t['stop']) if bars['close'] else None
                rows.append(dict(day=day, **bars, value_r=value_r, executions=actions[day],
                    phase=int(states[d]) if isfinite(states[d]) else None, confirmed=day == e['day']))
            sample.append(dict(code=t['code'], entry=t['entry'], fill=t['fill'], stop=t['stop'], kind=t['kind'],
                exit=t['exit'], exit_reason=t['why'], pnl=t['pnl'], event=e, rows=rows))
    return sample


def main():
    x = accounts.dk2.open_selection()
    Q.OUT = OUT
    expected = r05.ex1.read(PIN)
    segments = r05.ex1.read(SEGMENTS)
    assert x['pins'] == expected['pins'] and len(segments['prices']) == 28
    assert x['A']['close'].shape == (752, 3433) and segments['cutoff'] == '2025-12-31'
    rows, trials, checks = saved_rows(), {}, {}
    for ledger in saved_ledgers():
        pool = ledger['pool']
        actual = Q.digest([ledger['trades'], ledger['curve']])
        assert actual == ledger['sha256'] == rows[pool, 'L2.8', 0]['ledger_sha256']
        panel = accounts.H.J.level_zero(x)['A'] if pool == 'L0' else x['A']
        ci = {str(code): j for j, code in enumerate(panel['codes'])}
        trials[pool], checks[pool] = probes(ledger, panel, x['di'], ci)
    public = measured_segments(trials['L0'], segments['prices'], x['di'])
    full = list(trials['full'].values())
    summary = summarize(public, full)
    chosen = select(summary)
    sample = self_review(full, chosen or 'A1', x)
    inputs = {str(p): Q.sha(p) for p in (LEDGERS, RUNS, PIN, SEGMENTS)}
    sources = {str(path): Q.sha(path) for path in (__file__, pf0.__file__, pf0.js_regime.__file__)}
    with (OUT / 'measurement.json').open('x') as stream:
        r05.dn.write_row(stream, dict(selected=chosen, summary=summary, segments=public,
            trials=len(full), cases=[dict(code=t['trade']['code'], entry=t['trade']['entry'],
                exit=t['trade']['exit'], why=t['trade']['why'], events=t['events']) for t in full],
            sample=sample, a1_compared=checks, inputs=inputs, sources=sources, pins=x['pins'],
            rss_mib=r05.ex5.resources(OUT)))
    print('Selected:', chosen, 'A1 checked:', checks, 'R05 full-pool trials:', len(full), flush=True)
    for arm, stats in summary.items():
        print(arm, stats['lag_sum'], stats['segments'], stats['cleared'], stats['known'], stats['two_r'], flush=True)


if __name__ == '__main__':
    main()
