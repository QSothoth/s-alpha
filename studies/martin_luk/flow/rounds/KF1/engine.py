"""Apply KF1's three registered variants on the funded QO1 replay."""
from math import isfinite
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.E2E13 import prior
from studies.martin_luk.flow.rounds.QO1 import run as qo

vr, ea = qo.vr, qo.ea
BASE = 'QO1'
ARMS = ('F-a', 'F-b', 'F-c')
PROOF = ('F-a', 'F-b')
ENTRY = ('F-b', 'F-c')
ATR_MULTIPLE = 1.5
GAP_ADR = 1


def ep_terms(panel, features, context, stages, limits, dates):
    for d in dates:
        p = d - 1
        flags = features.eligible(panel, context['regime_cache'], stages.market, p, limits)
        terms = {}
        for j in map(int, np.flatnonzero(flags['ep'] & flags['watch'])):
            price = float(panel['close'][p, j])
            stop = min(float(panel['low'][p, j]), price - ATR_MULTIPLE * float(features.atr[p-1, j]))
            if 0 < stop < price:
                terms[j] = price, stop
        yield d, terms


def entry(panel, features, d, j, channel, ep, cap):
    p = d - 1
    opening, prior_high = float(panel['open'][d, j]), float(panel['high'][p, j])
    if not 0 < opening < float('inf'):
        return None
    if cap and opening > prior_high * (1 + GAP_ADR * float(features.adr[p, j])):
        return None
    if channel == 'B':
        _, stop = ep[d][j]
        return (opening, stop, True) if opening > stop else None
    if opening <= prior_high and not panel['high'][d, j] > prior_high:
        return None
    return max(opening, prior_high), float(panel['low'][p, j]), opening > prior_high


def orders(panel, features, book, logits, arm, delayed, mask, supply, details, *, gate, ep, cap):
    codes, high, low = (panel[k] for k in ('codes', 'high', 'low'))
    plans, open_fills = {}, set()

    def reserve(d, positions, equity, gross, rules, weight):
        contenders = [j for j in book[d] if j not in positions and (mask is None or not mask[d, j])]
        room = min(gate.daily_limit(d), 15-len(positions))
        competition = len(contenders) > room
        if competition:
            contenders.sort(key=lambda j: (-logits[d, j] if isfinite(logits[d, j]) else float('inf'), str(codes[j])))
        else:
            contenders.sort(key=lambda j: str(codes[j]))
        terms = ((j, *(ep[d][j] if book[d][j] == 'B' else (float(high[d-1, j]), float(low[d-1, j]))))
                 for j in contenders[:room])
        budget, reserved = qo.funded_prefix(terms, equity, gross, rules.max_gross,
                                            rules.buy_cost, rules.sell_cost, weight)
        provide.reserved = reserved
        plans[d] = dict(room=room, equity=equity, budget=budget, reserved=sum(reserved.values()),
                        submitted=len(reserved), orders=reserved)
        if details is not None:
            details[d] = dict(competition=competition, contenders=len(contenders), room=room)

    def provide(d, _, positions, trades):
        triggered, supplied = [], {}
        open_fills.clear()
        for rank, j in enumerate(provide.reserved):
            channel = book[d][j]
            terms = entry(panel, features, d, j, channel, ep, cap)
            if terms is None:
                continue
            fill, stop, at_open = terms
            if at_open:
                open_fills.add(j)
            supplied[j] = d - int(channel == 'B'), channel
            triggered.append(((not at_open, rank), j, 1, fill, stop, 'daily_signal_open', None, None, .30))
        supply[d] = supplied
        plans[d]['triggers'] = len(triggered)
        return triggered

    provide.reserve = reserve
    provide.plans = plans
    provide.at_open = open_fills.__contains__
    return provide


def replay_engine(variant, ep, stress):
    proof = variant in PROOF
    original = prior.transform
    providers = []

    def orders_for_case(*args, **kwargs):
        provider = orders(*args, **kwargs, ep=ep, cap=variant in ENTRY)
        providers.append(provider)
        return provider

    def transform(source):
        source = original(source)
        source = prior.substitute(source, '.reserve(d, pos)',
                                  '.reserve(d, pos, cash + value(d-1), gross(d-1), day_rules, trial_weight)')
        source = prior.substitute(source, '            val = min(cap_room, gross_room, risk_room)',
                                  "            val = min(cap_room, gross_room, risk_room, px['e2e13_prior_orders'].reserved[j])")
        old = 'o[d, j] > h[d-1, j]'
        assert source.count(old) == 3
        source = source.replace(old, "px['e2e13_prior_orders'].at_open(j)")
        if proof:
            source = prior.substitute(source, 'elif not top_exit.active and q.d0 < d:', 'elif not top_exit.active:')
            source = prior.substitute(source, 'frozen_stop = float(q.stop0)',
                                      'frozen_stop = float(l[q.d0, j]) if q.d0 == d else float(q.stop0)')
        if stress:
            source = prior.substitute(source, 'return float(l[q.d0, q.j]) if d > q.d0 else -np.inf',
                                      'return float(l[q.d0, q.j]) if d > q.d0 else q.stop0')
            source = prior.substitute(source, "slipped(q, stop_now, d), d, 'stop', 'intraday', 'prior_close')",
                                      "slipped(q, stop_now, d), d, 'entry_day_prior_low' if d == q.d0 else 'stop', "
                                      "'intraday', 'prior_close')")
        return source

    check = qo.adapt(ea.check_ledger, [
        ("        i = d - int(case['delayed'])", "        i = d - int(t['channel'] == 'B')"),
        ("        price = float(panel['open' if case['delayed'] else 'close'][d, j])",
         "        price, stop, _ = entry(panel, features, d, j, t['channel'], ep, cap)"),
        ("        stop = float(panel['low'][i, j])\n"
         "        if t['channel'] == 'B':\n"
         "            assert case['arm'] != 'E-c'\n"
         "            stop = min(stop, float(panel['close'][i, j])-1.5*float(features.atr[i-1, j]))\n"
         "        elif case['arm'] == 'E-b':\n"
         "            stop = min(stop, float(panel['low'][i-1, j]))\n", ""),
        ("assert proof_price >= price+(price-stop)-1e-10 and e['stop'] == stop",
         "assert d <= proof < k and proof_price >= price+(price-stop)-1e-10\n"
         "                assert proof > d or allow_proof\n"
         "                assert e['stop'] == (float(panel['low'][d, j]) if proof == d else stop)"),
        ("assert panel['close'][trigger, j] < stop", "assert panel['close'][trigger, j] < panel['low'][d, j]"),
    ], entry=entry, ep=ep, cap=variant in ENTRY, allow_proof=proof)

    with patch.object(prior, 'transform', transform):
        simulate, run_case = prior.replay_functions()
    run_case.__globals__.update(orders=orders_for_case, check_ledger=check)
    return simulate, run_case, providers
