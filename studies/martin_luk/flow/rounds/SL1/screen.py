"""Screen the 28 timely windows and original displaced first opens without trading."""
from math import fsum
from statistics import fmean

import numpy as np

from studies.martin_luk.flow.rounds.PFH1 import replay as pfh

from .fit import ARMS, BASE


def top_four(scores, candidates, codes):
    return tuple(sorted(candidates, key=lambda j: (-float(scores[j]) if np.isfinite(scores[j])
                                                    else float('inf'), codes[j]))[:4])


def list_snapshot(scores, cutoff, book, codes):
    result = {}
    for d, candidates in book.items():
        result[d] = (set(np.flatnonzero(scores[d] > cutoff)), top_four(scores[d], candidates, codes))
    return result


def windows(legs, days, columns, listing, book, floor):
    results = {}
    for leg in legs:
        j = columns[leg['code']]
        early = pfh.timely(leg)
        row = {}
        for name, test in (
            ('listed', lambda d: j in listing[d][0]),
            ('pending', lambda d: j in book[d]),
            ('top4', lambda d: j in listing[d][1]),
            ('floor50', lambda d: floor[d, j]),
        ):
            matching = [days[d] for d in early if d in listing and test(d)]
            row[name] = matching[0] if matching else None
            if name == 'floor50':
                row['floor50_days'] = len(matching)
        row['window'] = sum(d in listing for d in early)
        results[leg['key']] = row
    return results


def displaced(tape, reference, candidate, book, context, spans):
    equity = dict(zip(tape['curve']['days'], tape['curve']['equity'], strict=True))['2024-12-31']
    displaced = []
    for trade in tape['trades']:
        day, code, pnl = (trade[k] for k in ('entry', 'code', 'pnl'))
        d, j = context['di'][day], context['ci'][code]
        if not day.startswith('2025') or d in spans.get(code, ()):
            continue
        reason = None
        if j not in book[d]:
            reason = 'floor'
        elif j in reference[d][1] and j not in candidate[d][1]:
            reason = 'queue'
        if reason:
            displaced.append(dict(day=day, code=code, reason=reason, pnl=pnl, share=pnl/equity))
    values = [r['share'] for r in displaced]
    return dict(n=len(values), gains=fsum(v for v in values if v > 0),
                losses=fsum(v for v in values if v < 0), net=fsum(values), trades=displaced)


def screen(logits, cuts, books, context, floor, baseline_tapes):
    spans = pfh.qo.e19.segment_days(context)
    cases = {}
    listings = {arm: list_snapshot(logits[arm], cuts[arm], books[arm], context['codes'])
                for arm in (BASE, *ARMS)}
    legs = context['snap']['legs']
    assert len(legs) == 28
    for arm, listing in listings.items():
        details = windows(legs, context['days'], context['ci'], listing, books[arm], floor)
        row = dict(width=fmean(len(v[0]) for v in listing.values()), cases=details)
        row.update({name: sum(bool(v[name]) for v in details.values()) for name in ('listed', 'pending', 'top4')})
        reference = cases[BASE] if arm != BASE else row
        row['pass'] = all(row[name] >= reference[name] for name in ('listed', 'top4'))
        row['displaced'] = {level: displaced(tape, listings[BASE], listing, books[arm], context, spans)
                            for level, tape in baseline_tapes.items()}
        cases[arm] = row
    assert (cases[BASE]['listed'], cases[BASE]['pending'], cases[BASE]['top4']) == (26, 22, 18)
    return dict(arms=cases, segments=legs)
