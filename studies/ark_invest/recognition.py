"""Pick a short rolling list and score exact-date coverage with shared fidelity metrics."""
from collections import Counter, defaultdict
from dataclasses import replace
from itertools import pairwise
from math import ceil

import numpy as np

from studies.trader_replication import fidelity

from .behaviour import LIQUIDITY_DAYS, distribution, returns
from .ledger import FUNDS, SIDES, identity

DISCLOSURE_DELAY = 2
VARIANTS = ('recent', 'recent_price')


def calibrate(rows, dates, past):
    if any(t.date[:4] != '2023' for t in rows) or any(d[:4] != '2023' for d in dates):
        raise ValueError('recognition calibration requires 2023 only')
    sessions = {day: d for d, day in enumerate(dates)}
    by_day = defaultdict(set)
    by_name = defaultdict(set)
    for t in rows:
        if t.date in sessions:
            by_day[t.fund, t.direction, t.date].add(identity(t))
            by_name[t.fund, t.direction, identity(t)].add(sessions[t.date])
    widths = {fund: {} for fund in FUNDS}
    width_samples = {fund: {} for fund in FUNDS}
    for fund in FUNDS:
        for side in SIDES:
            counts = [len(tickets) for (f, s, _), tickets in by_day.items() if (f, s) == (fund, side)]
            stats = distribution(counts)
            widths[fund][side] = ceil(stats.get('median', 0))
            width_samples[fund][side] = stats
    gaps = distribution([b - a for seq in by_name.values() for a, b in pairwise(sorted(seq))])
    lookback = next((x for x in (5, 20, 60) if x >= gaps.get('p75', 60)), 60)
    percentile = {side: past[side]['past_percentile']['20'] for side in SIDES}
    tilt = {side: int(np.sign(stats.get('median', .5) - .5)) for side, stats in percentile.items()}
    return {'lookback_sessions': lookback, 'widths': widths, 'price_tilt': tilt,
            'disclosure_delay_sessions': DISCLOSURE_DELAY, 'price_lookback_sessions': LIQUIDITY_DAYS,
            'evidence': {'widths': width_samples, 'lookback': gaps, 'price_tilt': percentile}}


def decision_inputs(p, liquidity):
    close = p['close']
    past = np.full(close.shape, np.nan)
    h = LIQUIDITY_DAYS
    past[h + 1:] = np.round(returns(close[:-h - 1], close[h:-1]), 4)
    return np.isfinite(liquidity) & np.isfinite(past), past


def daily_lists(history, pool, past, width, tilt, lookback, delay):
    """Apply delayed releases, then rank only the current day's known names."""
    due = defaultdict(set)
    for session, j in history:
        due[session + delay].add(j)
    last = {}
    for d, allowed in enumerate(pool):
        for j in due.get(d, ()):
            last[j] = d - delay
        candidates = [j for j, when in last.items() if d - when <= lookback and allowed[j]]
        if tilt:
            ranked = sorted(candidates, key=lambda j: (-tilt * past[d, j], -last[j], j))
        else:
            ranked = sorted(candidates, key=lambda j: (-last[j], j))
        yield candidates, ranked[:width]


def summarize(totals):
    n, hits = totals['located'], totals['hits']
    e, r = totals['expected_frozen'], totals['expected_rolling']
    return {**totals, 'recall': hits / n if n else None,
            'recall_all_rows': hits / totals['raw_rows'] if totals['raw_rows'] else None,
            'random_frozen': e / n if n else None, 'lift_frozen': hits / e if e else None,
            'random_rolling': r / n if n else None, 'lift_rolling': hits / r if r else None}


def score(rows, p, liquidity, year, config):
    if config['variant'] not in VARIANTS:
        raise ValueError(f"unregistered candidate: {config['variant']}")
    if str(p['days'][-1]) > f'{year}-12-31' or any(t.date > f'{year}-12-31' for t in rows):
        raise ValueError('recognition sees rows after its scoring year')
    if (config['price_lookback_sessions'], config['disclosure_delay_sessions']) != (LIQUIDITY_DAYS, DISCLOSURE_DELAY):
        raise ValueError('unregistered price window or disclosure delay')
    days, codes = p['days'], p['codes']
    sessions = {day: d for d, day in enumerate(days)}
    columns = {code: j for j, code in enumerate(codes)}
    pool, past = decision_inputs(p, liquidity)
    actual_bar = np.isfinite(p['raw_close']) & (p['raw_close'] > 0)
    streams = defaultdict(list)
    for t in rows:
        streams[t.fund, t.direction].append(t)
    totals = {s: Counter() for s in (*SIDES, 'all')}
    by_fund = {f: {} for f in FUNDS}
    first, last = f'{year}-01-01', f'{year}-12-31'
    for fund in FUNDS:
        for side in SIDES:
            events = streams[fund, side]
            history = [(sessions[t.date], columns[t.code]) for t in events if t.code in columns and t.date in sessions]
            tilt = config['price_tilt'][side] if config['variant'] == 'recent_price' else 0
            rolling, picks = np.zeros_like(pool), np.zeros_like(pool)
            for d, (available, selected) in enumerate(daily_lists(
                    history, pool, past, config['widths'][fund][side], tilt, config['lookback_sessions'],
                    config['disclosure_delay_sessions'])):
                rolling[d, available] = True
                picks[d, selected] = True
            actual = [t for t in events if first <= t.date <= last]
            checked = [replace(t, ticker=t.code) for t in actual if t.code and t.date in sessions]
            located, _ = fidelity.locate(checked, days, codes, prefix='', has=actual_bar)
            result = fidelity.recall(picks, located, pool)
            baseline = fidelity.recall(picks, located, rolling)
            # Exact dates also count upper bounds when no candidate is nominated.
            row = {'raw_rows': len(actual), 'located': len(located), 'hits': result['hits'],
                   'eligible': sum(bool(pool[d, j]) for _, j, d, _ in located),
                   'rolling': sum(bool(rolling[d, j]) for _, j, d, _ in located),
                   'expected_frozen': len(located) * result['random'] if located else 0.0,
                   'expected_rolling': len(located) * baseline['random'] if located else 0.0}
            for key in (side, 'all'):
                totals[key].update(row)
            by_fund[fund][side] = {**summarize(row), 'width': fidelity.width(picks, days, first, last, pool)}
    return {**{k: summarize(row) for k, row in totals.items()}, 'by_fund': by_fund}
