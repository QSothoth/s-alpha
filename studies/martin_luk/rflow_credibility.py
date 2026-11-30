"""The two additional R021 owner checks, measured only on selection accounts."""
from collections import defaultdict

from studies.trader_replication.rflow import scoring


def increments(candidate, reference):
    values = defaultdict(float)
    for account, sign in ((candidate, 1), (reference, -1)):
        for trade in account['trades']:
            values[trade['code'], trade['entry'], trade['side']] += sign * trade['pnl']
    return sorted((dict(code=k[0], entry=k[1], side=k[2], increment=v)
                   for k, v in values.items()), key=lambda r: (-r['increment'], r['entry'], r['code']))


def without_top(candidate, reference, n=1):
    delta = candidate['curve']['equity'][-1] - reference['curve']['equity'][-1]
    return delta - sum(max(0., r['increment']) for r in increments(candidate, reference)[:n])


def check(evidence, cfg):
    profiles = evidence.get('profiles', {})
    deltas = {}
    for name in ('L1', 'L2', 'L2.8'):
        row = profiles.get(name, {})
        a = scoring.match_score(row.get('candidate', {}), cfg)['score']
        b = scoring.match_score(row.get('reference', {}), cfg)['score']
        deltas[name] = a-b if a is not None and b is not None else None
    positive = all(value is not None and value > 0 for value in deltas.values())
    top1 = evidence.get('increment_without_top1')
    return [dict(rule='credible_positive_profiles', deltas=deltas, ok=positive),
            dict(rule='credible_without_top1', value=top1,
                 ok=scoring._number(top1) and top1 > 0)]
