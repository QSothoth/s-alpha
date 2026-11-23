"""The engineering gate every replicated system passes before a person looks at its results.  The checks know
nothing about how the trader trades; they only ask whether the numbers can be trusted:

    data       the run used the common data layer (panels.TAG, its fingerprint) over the common window
    lookahead  what the system decides on days <= a cut day (entries, the arrays its exits read, its placebo pool) is
               the same when the bars after the cut are removed
    fills      every execution price lies inside that day's low..high
    win_rate   at most MAX_WIN over the run's closed trades (with at least MIN_TRADES; fewer is 'unchecked'): a
               higher one on these traders' kind of system means a bug or a leak, not an edge.  A trader whose own
               style wins more often (his profile's scoring.hard_lines.win_rate_max, e.g. Minervini's 40-50%) is
               checked against that ceiling instead (max_win_for); MAX_WIN stays the default

How good a system is (returns against his published years, behaviour, placebo) is for a person to judge; this gate
only says "fit to be judged".
"""
from __future__ import annotations

import numpy as np

from .contract import hard_lines

MAX_WIN = hard_lines.DEFAULT_WIN_RATE
MIN_TRADES = hard_lines.MIN_CLOSED
CUTS = ('2024-09-30', '2025-09-30')
TOL = 1e-6


def closed(trades):
    """Trades the system closed itself; 'end' rows only mark open positions at the window's last close."""
    return [t for t in trades if t['why'] != 'end']


LEGACY_SUFFIXES = ('_r0b', '_r15', '_r11', '_r74', '_r6', '_r1')   # versions made before the profiles: 0.35 as before


def max_win_for(trader, system_id=None):
    """Centralized user-approved stock win-rate limit (contract/hard_lines.py); legacy suffixes keep 0.35."""
    if system_id and system_id.endswith(LEGACY_SUFFIXES):
        return MAX_WIN
    return hard_lines.win_rate_limit(trader)


def check_win(trades, max_win=MAX_WIN):
    """Win rate of closed trades (ret > 0) against max_win.  A non-finite return fails; fewer than MIN_TRADES is
    'unchecked'."""
    tr = closed(trades)
    ret = np.array([t['ret'] for t in tr], float)
    if len(ret) and not np.all(np.isfinite(ret)):
        return dict(ok=False, status='failed', win=None, trades=len(tr), max_win=max_win, note='non-finite return')
    if len(ret) < MIN_TRADES:
        return dict(ok=True, status='unchecked', win=float((ret > 0).mean()) if len(ret) else None, trades=len(tr),
                    max_win=max_win, note=f'fewer than {MIN_TRADES} closed trades')
    win = float((ret > 0).mean())
    return dict(ok=win <= max_win, status='checked', win=win, trades=len(tr), max_win=max_win, note='')


def check_fills(A, trades):
    """Every trade carries its executions (engine audit) and every execution price lies inside that day's
    low..high; 'end' marks are valuations at the last close and are not executions."""
    di = {str(d): i for i, d in enumerate(A['days'])}
    ci = {str(c): j for j, c in enumerate(A['codes'])}
    bad, n = [], 0
    for t in trades:
        ex = t.get('executions')
        if not ex:
            bad.append(dict(code=t.get('code'), problem='no executions recorded'))
            continue
        j = ci[t['code']]
        for e in ex:
            if e['action'] == 'end':
                continue
            n += 1
            d = di[e['time'][:10]]
            lo, hi, p = A['low'][d, j], A['high'][d, j], e['price']
            if not (np.isfinite(lo) and np.isfinite(p) and lo * (1 - TOL) <= p <= hi * (1 + TOL)):
                bad.append(dict(code=t['code'], day=e['time'][:10], action=e['action'], price=p,
                                low=float(lo), high=float(hi)))
    return dict(ok=not bad and n > 0, executions=n, bad=bad[:20], n_bad=len(bad))


def _same(a, b):
    a, b = np.asarray(a), np.asarray(b)
    if a.shape != b.shape:
        return False
    if a.dtype == bool or b.dtype == bool or a.dtype.kind in 'OUS' or b.dtype.kind in 'OUS':
        return bool(np.array_equal(a, b))
    return bool(np.allclose(a, b, rtol=1e-9, atol=1e-12, equal_nan=True))


def _norm(x):
    if x is None or isinstance(x, (str, bool)):
        return x
    if isinstance(x, (int, np.integer)):
        return int(x)
    if isinstance(x, (float, np.floating)):
        return 'nan' if np.isnan(x) else round(float(x), 9)
    if isinstance(x, (tuple, list)):
        return tuple(_norm(v) for v in x)
    if isinstance(x, dict):
        return tuple(sorted((k, _norm(v)) for k, v in x.items()))
    return repr(x)


def decisions(study, A, cfg, k):
    """Everything the engine consumes up to row k: the entries in their order with every field, the account
    rules, the arrays the rules read by name, the signal mask and the placebo pools (the whole and each kind's)."""
    import dataclasses
    from . import systems as SY
    tid = getattr(study, 'id', '') or getattr(getattr(study, 'long', None), 'id', '')
    origin_root = SY.study_origin_root(study)
    with SY.source_only_trader(tid, root=origin_root):
        study = SY.ensure_fresh_study(study)
        trace = {}
        entries, rules, mask, pool = study.build(A, cfg, trace)
        ema = study.ema_inputs(A, pool, rules)
    ent = [[_norm(tuple(e)) for e in lst] for lst in entries[:k + 1]]
    kinds = A.get('kind_pools') or {}
    ema = dict(ema, **{f'kind_pool:{n}': v for n, v in kinds.items()})      # each kind's placebo pool
    if 'picks' in trace:
        ema['signal_order'] = np.array([repr(trace['picks'][d]) for d in range(len(A['days']))])
    return ent, _norm(dataclasses.asdict(rules)), {n: v[:k + 1] for n, v in ema.items()}, mask[:k + 1], pool[:k + 1]


def differences(days, first, second):
    """What differs between two decisions() results of the same rows, [] when nothing does."""
    (e1, r1, x1, m1, p1), (e2, r2, x2, m2, p2) = first, second
    diff = []
    at = next((d for d in range(len(e1)) if e1[d] != e2[d]), None)
    if at is not None:
        diff.append(f'entries differ from {days[at]}')
    if r1 != r2:
        diff.append('rules differ')
    diff += [f'array {n} differs' for n in x1 if n not in x2 or not _same(x1[n], x2[n])]
    diff += [f'array {n} only with the cut panel' for n in x2 if n not in x1]
    if not _same(m1, m2):
        diff.append('signal mask differs')
    if not _same(p1, p2):
        diff.append('placebo pool differs')
    return diff


def check_lookahead(study, cfg, market, full=None, cuts=CUTS):
    """Compare decisions with the full panel and the study's `upto` panel.

    With the shared daily loader, `upto` slices after forward adjustment; this does not test
    whether later corporate actions change earlier adjusted prices or decisions.
    """
    from . import systems as SY
    tid = getattr(study, 'id', '') or getattr(getattr(study, 'long', None), 'id', '')
    origin_root = SY.study_origin_root(study)
    with SY.source_only_trader(tid, root=origin_root):
        fresh_study = SY.ensure_fresh_study(study)
        cur_key = SY.study_load_key(fresh_study)
        study = fresh_study
        full_ok = (
            full is not None
            and (cur_key is None or (isinstance(full, dict) and full.get('_study_load_key') == cur_key))
        )
        A = full if full_ok else study.arrays(market)
        out = []
        for cut in cuts:
            k = int(np.searchsorted(A['days'], cut, side='right')) - 1
            e1, r1, x1, m1, p1 = decisions(study, A, cfg, k)
            B = study.arrays(market, upto=cut)
            e2, r2, x2, m2, p2 = decisions(study, B, cfg, k)
            del B
            diff = differences(A['days'], (e1, r1, x1, m1, p1), (e2, r2, x2, m2, p2))
            out.append(dict(cut=cut, ok=not diff, diff=diff))
        return dict(ok=all(x['ok'] for x in out), cuts=out)


def check_data(tag, digest, span, expect_tag, expect_digest, window, days):
    """The run read the pinned dataset (the digest the loaded panel carries) and its equity curve covers exactly
    the market's trading days of the common window."""
    why = []
    if tag != expect_tag:
        why.append(f'data {tag} != {expect_tag}')
    if not expect_digest or digest != expect_digest:
        why.append('loaded panel digest is not the pinned one')
    inside = [str(d) for d in days if window[0] <= str(d) <= window[1]]
    want = [inside[0], inside[-1]] if inside else None
    if list(span) != want:
        why.append(f'run covers {list(span)}, window trading days {want}')
    return dict(ok=not why, why=why, span=list(span))


def verdict(checks):
    return dict(ok=all(c['ok'] for c in checks.values()), **checks)


# ----- G4/G5 success checks (success.py)
MIN_PER_YEAR = hard_lines.MIN_TRADES_PER_YEAR
BEHAVIOUR_TOL, YEAR_TOL = .2, .3


def _deviation(value, target):
    if value is None or not np.isfinite(value):
        return float('inf')
    if isinstance(target, (list, tuple)):
        low, high = target
        target = low if value < low else high if value > high else value
    return abs(value/target-1) if target and value*target > 0 else (0. if value == target else float('inf'))


def _source(card, key):
    return card.get('sources', {}).get(key) or card.get('source')


def judge(card, ours):
    """[(rule, ok, why)]; missing required facts fail, unpublished targets are skipped."""
    out = []
    g = ours.get('gate', {})
    win, closed = ours.get('win'), ours.get('closed', 0)
    bad = [k for k in ('data', 'lookahead', 'fills') if g.get(k) is not True]
    win_ok = win is not None and np.isfinite(win) and closed >= MIN_TRADES and 0 <= win <= MAX_WIN
    out.append(('gate', not bad and win_ok,
                f"win {win if win is None else round(win, 3)} over {closed} closed"
                + (f"; not passed or unchecked: {', '.join(bad)}" if bad else '')))

    years, counts = ours.get('years', {}), ours.get('counts', {})
    bad_counts = {y: counts.get(y) for y in years if counts.get(y) is None or
                  not np.isfinite(counts[y]) or counts[y] < MIN_PER_YEAR}
    count_devs = {}
    for y in years:
        target = card.get('counts', {}).get(y, card.get('per_year'))
        if target is not None and _source(card, 'counts.'+y if y in card.get('counts', {}) else 'per_year'):
            count_devs[y] = _deviation(counts.get(y), target)
    far_counts = {y: v for y, v in count_devs.items() if v > BEHAVIOUR_TOL+1e-12}
    out.append(('count', bool(years) and not bad_counts and not far_counts,
                f'under 52 or missing: {bad_counts}; outside +-20%: {far_counts}'))

    his, behaviour = dict(card.get('behaviour', {})), dict(ours.get('behaviour', {}))
    for values in (his, behaviour):
        if 'payoff' not in values and values.get('avg_win') is not None and values.get('avg_loss', 0):
            values['payoff'] = abs(values['avg_win']/values['avg_loss'])
    devs = {k: _deviation(behaviour.get(k), h) for k, h in his.items()
            if k in ('payoff', 'days', 'days_win', 'days_loss', 'days_mean', 'median_days_win',
                     'median_days_loss', 'max_days') and h is not None and _source(card, k)}
    far = {k: round(v, 2) for k, v in devs.items() if v > BEHAVIOUR_TOL+1e-12}
    out.append(('behaviour', not far, f'outside +-20% or missing: {far}' if far else
                f'{len(devs)} sourced payoff / holding measures within +-20%'))

    gaps = {}
    for y, h in card.get('years', {}).items():
        if h is None:
            continue
        if years and not min(years) <= y <= max(years):
            continue
        if not _source(card, 'years.'+y):
            continue
        o = ours.get('years', {}).get(y)
        gaps[y] = abs(float(np.log((1 + o) / (1 + h)))) if (
            o is not None and np.isfinite(o) and np.isfinite(h) and 1 + o > 0 and 1 + h > 0) else float('inf')
    far = {y: round(v, 2) for y, v in gaps.items() if v > YEAR_TOL+1e-12}
    out.append(('years', not far, f'log gap over {YEAR_TOL}: {far}' if far else f'{len(gaps)} of his years within'))

    losing = {y: r for y, r in years.items() if r is None or not np.isfinite(r) or r < 0}
    out.append(('nonnegative', bool(years) and not losing, f'negative / missing years: {losing}'))
    return out


def passed(rows):
    return all(ok for _, ok, _ in rows)


def drop_top(A, entries, trades, k=2):
    """Diagnostic only: remove the k best closed trades' entries (same name and entry day)."""
    best = sorted((t for t in trades if t['why'] != 'end'), key=lambda t: -t['ret'])[:k]
    di = {str(d): i for i, d in enumerate(A['days'])}
    ci = {str(c): j for j, c in enumerate(A['codes'])}
    gone = {(di[t['entry']], ci[t['code']]) for t in best}
    return [[e for e in lst if (d, e[1]) not in gone] for d, lst in enumerate(entries)]
