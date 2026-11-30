"""Replay the E2E11 prior-high reference without sizing from the entry-day low."""
from math import isfinite
from unittest.mock import patch

from studies.martin_luk.flow.rounds.AD1.engine import substitute
from studies.martin_luk.flow.rounds.E2E2 import gate
from studies.martin_luk.flow.rounds.E2E5 import execution
from studies.martin_luk.flow.rounds.E2E8.policy import ScaledPolicy
from studies.martin_luk.flow.rounds.E2E11.measure import ea, stop_hit

WEAK_EXIT = 'weak_close'


def orders(panel, features, book, logits, arm, delayed, mask, supply, details, *, gate):
    opening, high, low, codes = (panel[k] for k in ('open', 'high', 'low', 'codes'))
    pending = ()

    def reserve(d, positions):
        nonlocal pending
        contenders = [j for j in book[d] if j not in positions and (mask is None or not mask[d, j])]
        room = min(gate.daily_limit(d), 15-len(positions))
        if len(contenders) > room:
            contenders.sort(key=lambda j: (-logits[d, j] if isfinite(logits[d, j]) else float('inf'), str(codes[j])))
        else:
            contenders.sort(key=lambda j: str(codes[j]))
        pending = contenders[:room]
        if details is not None:
            details[d] = dict(competition=len(contenders) > room, contenders=len(contenders), room=room)

    def provide(d, _, positions, trades):
        triggered = []
        for rank, j in enumerate(pending):
            op, pdh = float(opening[d, j]), float(high[d-1, j])
            if isfinite(op) and op > 0 and (op > pdh or high[d, j] > pdh):
                triggered.append(((op <= pdh, rank), j, 1, max(op, pdh), float(low[d-1, j]),
                                  'daily_signal_open', None, None, .30))
        supply[d] = {e[1]: (d, 'A') for e in triggered}
        return triggered

    provide.reserve = reserve
    return provide


def transform(source):
    source = execution.transform(source)
    source = substitute(source, '        deferred_top = []',
                        "        deferred_top = []\n        px['e2e13_prior_orders'].reserve(d, pos)")
    source = substitute(source, "return q.stop0 if daily_long == 'structure' else -np.inf",
                        'return float(l[q.d0, q.j]) if d > q.d0 else -np.inf')
    for prefix in ('pos[j].entry_phase = ', '                phase = '):
        source = substitute(source, prefix + "('open' if fill == o[d, j] else 'intraday') if early else 'close'",
                            prefix + "('open' if o[d, j] > h[d-1, j] else 'intraday') if early else 'close'")
    source = substitute(source, "phase='open' if early and fill == o[d, j] else 'intraday' if early else 'close'",
                        "phase='open' if early and o[d, j] > h[d-1, j] else 'intraday' if early else 'close'")
    return substitute(source, '                elif not top_exit.active:\n                    try_adds(q, d)',
                      '                elif not top_exit.active and q.d0 < d:\n                    try_adds(q, d)')


def replay_functions():
    adapt = gate.adapt
    check = adapt(ea.check_ledger, [
        ("        price = float(panel['open' if case['delayed'] else 'close'][d, j])",
         "        price = max(float(panel['open'][d, j]), float(panel['high'][d-1, j]))"),
        ("        stop = float(panel['low'][i, j])", "        stop = float(panel['low'][d-1, j])"),
        ("assert panel['close'][trigger, j] < stop", "assert panel['close'][trigger, j] < panel['low'][d, j]"),
    ])

    def bind(function, changes, **scope):
        if function is ea.run_case:
            changes = [*changes,
                ("'e2e2_gate': gate}", "'e2e2_gate': gate, 'e2e13_prior_orders': order_book}"),
                ('day_book_filter=order_book if delayed else None, close_book_filter=None if delayed else order_book)',
                 'day_book_filter=order_book)')]
            scope.update(orders=orders, check_ledger=check)
        return adapt(function, changes, **scope)

    with patch.object(gate, 'transform', transform), patch.object(gate, 'adapt', bind):
        return gate.replay_functions()


prior_manager = gate.adapt(ea.manager, [
    ('panel, features, trace):', 'panel, features, trace, policy):'),
    ('line = slow if position.daily_exit_ema21 else fast', 'line, line_reason = policy.line(position, fast, slow)'),
    ("reason = 'ema21' if position.daily_exit_ema21 else 'ema9'", 'reason = line_reason'),
    ('if price < position.stop0:', "if price < panel['low'][position.d0, j]:"),
])


class PriorPolicy(ScaledPolicy):
    def binding(self, simulate, panel, features):
        normal = prior_manager(panel, features, None, self)

        def manage(position, d):
            if d == position.d0:
                if not features.cloc[d, position.j] >= .6:
                    return WEAK_EXIT, 1.
                return None
            return normal(position, d)

        def run(market, *args, **kwargs):
            return simulate(dict(market, e2e1_manage=manage, e2e5_policy=self), *args, **kwargs)

        return run


def audit_fills(ledger, panel, features, context, book):
    di, ci = context['di'], context['ci']
    entries = {(e['day'], e['code']): e['phase'] for e in ledger['entries']}
    stats = dict(open=0, intraday=0, weak=0, resting=0)
    for trade in ledger['trades']:
        d, j = di[trade['entry']], ci[trade['code']]
        end = di[trade['exit']]
        op, pdh = float(panel['open'][d, j]), float(panel['high'][d-1, j])
        assert j in book[d] and panel['high'][d, j] > pdh and trade['fill'] == max(op, pdh)
        phase = 'open' if op > pdh else 'intraday'
        assert entries[trade['entry'], trade['code']] == phase
        stats[phase] += 1
        stop = float(panel['low'][d, j])
        assert 0 < stop <= trade['fill']
        hit = stop_hit(panel, j, d+1, end, stop)
        if trade['why'] in ('gap_stop', 'stop'):
            assert hit == (end, trade['executions'][-1]['price'], trade['why'] == 'gap_stop')
            stats['resting'] += 1
        elif hit:
            assert hit[0] == end and trade['executions'][-1]['price'] == float(panel['open'][end, j])
        if trade['why'] == WEAK_EXIT:
            assert not features.cloc[d, j] >= .6
            assert trade['executions'][-1]['signal_day'] == trade['entry']
            stats['weak'] += 1
    return stats
