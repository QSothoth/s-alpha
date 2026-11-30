"""Apply the pre-registered budget before the session processes any fills."""
from collections import deque
from dataclasses import replace
from inspect import getsource
from math import isfinite

from studies.martin_luk.flow.rounds.AD1.engine import substitute
from studies.martin_luk.flow.rounds.E2E1 import run as ea

from .diagnose import feedback

ARMS = ('R-idx', 'R-fb', 'R-both')


def adapt(function, changes, **bindings):
    source = getsource(function)
    for old, new in changes:
        source = substitute(source, old, new)
    scope = {**function.__globals__, **bindings}
    namespace = {}
    exec(compile(source, f'{function.__code__.co_filename}:E2E2', 'exec'), scope, namespace)
    return namespace[function.__name__]


def replay_functions():
    # Keep the source fingerprints of the archived E2E1 report intact.
    factory = adapt(ea.engine, [('    namespace = {}', '    source = transform(source)\n    namespace = {}')],
                    transform=transform)
    orders = adapt(ea.orders, [
        ('supply, details):', 'supply, details, *, gate):'),
        ('min(5, 15-len(positions))', 'min(gate.daily_limit(d), 15-len(positions))'),
    ])
    run_case = adapt(ea.run_case, [
        ('case, mask, fingerprint):', 'case, mask, fingerprint, *, gate):'),
        ('mask, supplied, details)', 'mask, supplied, details, gate=gate)'),
        ("'e2e1_manage': manager(panel, features, trace)}",
         "'e2e1_manage': manager(panel, features, trace), 'e2e2_gate': gate}"),
        ('    digest = Q.digest([trades, curve])', "    gate.audit(ledger, track, rules, context['di'])\n"
                                                '    digest = Q.digest([trades, curve])'),
    ], orders=orders)
    return factory(), run_case


def transform(source):
    source = substitute(source, '    for d in range(d0, d1):',
                        """    gate = px['e2e2_gate']
    for d in range(d0, d1):
        day_rules = gate.start(d, trades, rules)""")
    source = substitute(source,
                        '        entry_gross = min(1., rules.max_gross) if rules.winner_only_leverage else rules.max_gross',
                        '        entry_gross = day_rules.max_gross')
    source = substitute(source, '        add_gross = rules.max_gross\n        if (rules.winner_only_leverage or rules.winner_margin) and q.cash + q.size * price * (1-rules.sell_cost) <= 0:\n            add_gross = min(1., add_gross)\n        room =',
                        '        add_gross = day_rules.max_gross\n        if (rules.winner_only_leverage or rules.winner_margin) and q.cash + q.size * price * (1-rules.sell_cost) <= 0:\n            add_gross = min(1., add_gross)\n        room =')
    source = substitute(source, 'allocation.daily_reason(rules, side, kind, new_by_kind, new_longs, new_all, year_new)',
                        'allocation.daily_reason(day_rules, side, kind, new_by_kind, new_longs, new_all, year_new)')
    return substitute(source, 'daily_proof_plan(q, price, equity, gross_open(d), ema_floor, rules,',
                      'daily_proof_plan(q, price, equity, gross_open(d), ema_floor, day_rules,')


class Gate:
    def __init__(self, arm, days, below):
        assert arm in ARMS
        self.arm, self.days, self.below = arm, days, below
        self.processed = 0
        self.recent = deque(maxlen=10)
        self.trace = {}

    def start(self, d, trades, rules):
        cutoff = self.days[d-1]
        for trade in trades[self.processed:]:
            assert trade['exit'] <= cutoff
            if trade['side'] == 1 and trade['why'] != 'end':
                self.recent.append(trade['pnl'])
        self.processed = len(trades)
        status, wins, pnl = feedback(self.recent)
        weak = status not in ('正常', '未满十笔')
        flags = [values[d-1] for values in self.below.values()]
        assert all(isfinite(flag) for flag in flags), cutoff
        n_below = sum(map(int, flags))
        cap, count = rules.max_gross, rules.max_new_all
        if self.arm in ('R-idx', 'R-both'):
            cap = min(cap, (2.8, 1.8, 1.)[n_below])
            if n_below == 2:
                count = rules.max_new_all // 2
        if self.arm in ('R-fb', 'R-both') and weak:
            cap = min(cap, 1.)
            count = rules.max_new_all // 2
        self.trace[d] = dict(day=self.days[d], cutoff=cutoff, index_below=n_below, feedback=status,
                             recent_trades=len(self.recent), wins=wins, feedback_pnl=pnl,
                             max_gross=cap, max_new=count,
                             tight=cap < rules.max_gross or count < rules.max_new_all)
        return replace(rules, max_gross=cap, max_new_long=count, max_new_all=count)

    def daily_limit(self, d):
        return self.trace[d]['max_new']

    def audit(self, ledger, track, rules, day_index):
        days = ledger['curve']['days']
        assert len(days) == len(self.trace) == len(track['gross']) == len(track['new'])
        for day, gross, count in zip(days, track['gross'], track['new'], strict=True):
            rule = self.trace[day_index[day]]
            assert count <= rule['max_new']
            rule.update(gross_close=float(gross), entries=count)
        closed = [t for t in ledger['trades'] if t['side'] == 1 and t['why'] != 'end']
        for d, rule in self.trace.items():
            recent = [t['pnl'] for t in closed if t['exit'] < rule['day']][-10:]
            status, wins, pnl = feedback(recent)
            assert (status, wins, pnl) == (rule['feedback'], rule['wins'], rule['feedback_pnl'])
        for attempt in track['entry_attempts']:
            if attempt['reason'] == 'filled':
                equity, amount = attempt['equity'], attempt['amount']
                gross = (attempt['gross'] + amount) / (equity - amount*rules.buy_cost)
                assert gross <= self.trace[day_index[attempt['day']]]['max_gross'] + 1e-9
        for trade in ledger['trades']:
            for e in trade['executions']:
                if e['action'] == 'add':
                    assert e['gross_after'] <= self.trace[day_index[e['time']]]['max_gross'] + 1e-9
