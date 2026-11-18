"""Trade-row statistics and same-day, same-liquidity comparisons for ARK."""
from collections import Counter, defaultdict
from itertools import groupby, pairwise

import numpy as np

from .ledger import SIDES, identity

HORIZONS = (5, 20, 60)
LIQUIDITY_DAYS = 20
LIQUIDITY_GROUPS = 10


def distribution(values):
    a = np.asarray(values, dtype=float)
    if not len(a):
        return {'n': 0}
    labels = ('min', 'p10', 'p25', 'median', 'p75', 'p90', 'p99', 'max')
    return {'n': len(a), 'mean': float(a.mean()),
            **dict(zip(labels, np.percentile(a, [0, 10, 25, 50, 75, 90, 99, 100]).tolist()))}


def trades_profile(rows):
    by_pair = defaultdict(list)
    weights = Counter()
    for t in rows:
        key = identity(t)
        by_pair[t.fund, key].append(t)
        weights[key] += t.etf_percent
    directions = Counter(t.direction for t in rows)
    n = len(rows)
    runs = {s: [] for s in SIDES}
    flips = repeated = both = dual_days = 0
    for events in by_pair.values():
        for side, run in groupby(events, key=lambda t: t.direction):
            runs[side].append(sum(1 for _ in run))
        flips += sum(a.direction != b.direction for a, b in pairwise(events))
        repeated += len(events) > 1
        both += len({t.direction for t in events}) == 2
        dual_days += sum(len({t.direction for t in day_rows}) == 2
                         for _, day_rows in groupby(events, key=lambda t: t.date))
    adjacent = n - len(by_pair)
    total = sum(weights.values())
    shares = sorted((float(w / total) for w in weights.values()), reverse=True) if total else []
    return {
        'activity': {'n': n, 'buy': directions['buy'], 'sell': directions['sell'],
                     'buy_share': directions['buy'] / n if n else None, 'sell_share': directions['sell'] / n if n else None},
        'runs': {s: distribution(runs[s]) for s in SIDES},
        'repeat': {'n': len(by_pair), 'repeated_pairs': repeated, 'both_directions_pairs': both,
                   'adjacent_trades': adjacent, 'same_direction_adjacencies': adjacent - flips,
                   'direction_changes': flips, 'same_day_both_directions': dual_days},
        'trade_weight': {s: distribution([t.etf_percent for t in rows if t.direction == s]) for s in SIDES}
        | {'all': distribution([t.etf_percent for t in rows])},
        'concentration': {'n': n, 'codes': len(weights), 'fund_code_pairs': len(by_pair),
                          'top1_share': shares[0] if shares else None, 'top5_share': sum(shares[:5]) if shares else None,
                          'top10_share': sum(shares[:10]) if shares else None,
                          'hhi': sum(x * x for x in shares) if shares else None,
                          'top5': [{'code': c, 'etf_percent': float(w)} for c, w in weights.most_common(5)]},
    }


def prior_liquidity(turnover):
    """At today's decision, only use the preceding 20 completed sessions."""
    out = np.full(turnover.shape, np.nan)
    total = np.zeros(turnover.shape[1])
    count = np.zeros(turnover.shape[1], dtype=int)
    for d, values in enumerate(turnover):
        if d >= LIQUIDITY_DAYS:
            out[d] = np.where(count == LIQUIDITY_DAYS, total / LIQUIDITY_DAYS, np.nan)
            dropped = turnover[d - LIQUIDITY_DAYS]
            valid = np.isfinite(dropped) & (dropped > 0)
            total -= np.where(valid, dropped, 0)
            count -= valid
        valid = np.isfinite(values) & (values > 0)
        total += np.where(valid, values, 0)
        count += valid
    return out


def returns(first, last):
    valid = np.isfinite(first) & np.isfinite(last) & (first > 0) & (last > 0)
    return np.divide(last, first, out=np.full(first.shape, np.nan), where=valid, dtype=float) - 1


def liquidity_groups(liquidity, current):
    valid = np.flatnonzero(np.isfinite(liquidity) & np.isfinite(current) & (current > 0))
    ordered = valid[np.argsort(liquidity[valid], kind='stable')]
    groups = np.array_split(ordered, LIQUIDITY_GROUPS)
    group_of = np.full(len(liquidity), -1, dtype=int)
    for index, group in enumerate(groups):
        group_of[group] = index
    return group_of, groups


def price_profile(rows, panel, liquidity):
    days = {day: d for d, day in enumerate(panel['days'])}
    codes = {code: j for j, code in enumerate(panel['codes'])}
    close = panel['close']
    samples, missing = defaultdict(list), defaultdict(Counter)
    for day, daily_rows in groupby(rows, key=lambda t: t.date):
        d = days.get(day)
        if d is not None:
            group_of, groups = liquidity_groups(liquidity[d], close[d])
        events = [(t, codes.get(t.code)) for t in daily_rows]
        for horizon in HORIZONS:
            for measure, other in (('past_percentile', -horizon), ('future_excess_pp', horizon)):
                in_range = d is not None and 0 <= d + other < len(close)
                if in_range:
                    first, last = sorted((d, d + other))
                    change = returns(close[first], close[last])
                for t, j in events:
                    key = (day[:4], t.direction, measure, horizon)
                    if j is None:
                        reason = 'unmatched'
                    elif d is None:
                        reason = 'no_market_session'
                    elif not in_range:
                        reason = 'outside_window'
                    elif not np.isfinite(change[j]):
                        reason = 'missing_stock_bar'
                    elif group_of[j] < 0:
                        reason = 'missing_prior_liquidity'
                    else:
                        peers = groups[group_of[j]]
                        peers = peers[(peers != j) & np.isfinite(change[peers])]
                        if len(peers):
                            x = change[j]
                            r = change[peers]
                            value = ((np.count_nonzero(r < x) + .5 * np.count_nonzero(r == x)) / len(r)
                                     if other < 0 else 100 * (x - r.mean()))
                            samples[key].append(value)
                            continue
                        reason = 'no_peer'
                    missing[key][reason] += 1
    result = {}
    for year in sorted({t.date[:4] for t in rows}):
        result[year] = {side: {} for side in SIDES}
        for side in SIDES:
            for name in ('past_percentile', 'future_excess_pp'):
                result[year][side][name] = {}
                for h in HORIZONS:
                    key = (year, side, name, h)
                    result[year][side][name][str(h)] = {**distribution(samples[key]), 'missing': dict(missing[key])}
    return result
