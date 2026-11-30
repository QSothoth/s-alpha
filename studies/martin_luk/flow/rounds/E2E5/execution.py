"""Apply the three pre-registered variants through the R-idx ledger."""

from collections import Counter
from math import isclose
from unittest.mock import patch

from studies.martin_luk.flow.rounds.AD1.engine import substitute
from studies.martin_luk.flow.rounds.E2E2 import gate
from studies.martin_luk.flow.rounds.E2E2.gate import transform as base_transform

from .inputs import ea
from .signals import DRAWDOWN_EXIT, EXTENSION_EXIT, EXTENSION_TRIM, SALE_REASONS, VOLUME_EXIT, Drawdown


def transform(source):
    source = base_transform(source)
    source = substitute(source, "    manage = px['e2e1_manage']",
                        "    manage = px['e2e1_manage']\n    top_exit = px['e2e5_policy']")
    source = substitute(source, '        day_rules = gate.start(d, trades, rules)',
                        '        day_rules = gate.start(d, trades, rules)\n        deferred_top = []')
    source = substitute(source, "                    close_part(q, min(size, q.size), opening, d, reason, 'open', 'close', signal_day)",
                        """                    if reason == 'top_extension_trim':
                        size = q.size / 3
                    close_part(q, min(size, q.size), opening, d, reason, 'open', 'close', signal_day)""")
    source = substitute(source, '                    decision = manage(q, d)',
                        """                    if top_exit.defence is not None:
                        deferred_top.append(q)
                        continue
                    decision = manage(q, d)""")
    return substitute(source, '        curve.append(cash + value(d))',
                      """        curve.append(cash + value(d))
        if top_exit.defence is not None:
            top_exit.close(d, curve)
            for q in deferred_top:
                if pos.get(q.j) is not q:
                    continue
                decision = manage(q, d)
                if decision is not None:
                    reason, fraction = decision
                    closing_sales.append((q, q.size*fraction, reason, d))
                elif not top_exit.active:
                    try_adds(q, d)""")


def replay_functions():
    control = gate.replay_functions()
    with patch.object(gate, 'transform', transform):
        candidate = gate.replay_functions()
    return control, candidate


manager = gate.adapt(ea.manager, [
    ('panel, features, trace):', 'panel, features, trace, policy):'),
    ('line = slow if position.daily_exit_ema21 else fast',
     'line, line_reason = policy.line(position, fast, slow)'),
    ("reason = 'ema21' if position.daily_exit_ema21 else 'ema9'", 'reason = line_reason'),
    ('        elif gain >= 3:', '''        elif (sale := policy.sale(position, d, gain)) is not None:
            reason, fraction = sale
        elif gain >= 3:'''),
])


def reduced(trade_executions):
    return any(e['action'] == EXTENSION_TRIM for e in trade_executions)


class Policy:
    def __init__(self, arm, context, flags):
        self.arm, self.flags = arm, flags
        self.defence = Drawdown(context['days'][context['di'][ea.PERIOD[0]]:]) if arm == 'T-D' else None
        self.active = False
        self.active_days = []

    def close(self, d, curve):
        self.active, _, _ = self.defence.close(curve)
        if self.active:
            self.active_days.append(d)

    def line(self, q, fast, slow):
        if not q.daily_exit_ema21:
            return fast, 'ema9'
        if self.active:
            return fast, DRAWDOWN_EXIT
        if self.arm == 'T-E' and reduced(q.executions):
            return fast, EXTENSION_EXIT
        return slow, 'ema21'

    def sale(self, q, d, gain):
        if gain >= 2:
            vol, ext = self.flags
            if self.arm == 'T-V' and vol[d, q.j]:
                return VOLUME_EXIT, 1.
            if self.arm == 'T-E' and ext[d, q.j] and not reduced(q.executions):
                return EXTENSION_TRIM, 1/3
        return None

    def binding(self, simulate, panel, features):
        def run(market, *args, **kwargs):
            return simulate(dict(market, e2e1_manage=manager(panel, features, None, self),
                                 e2e5_policy=self), *args, **kwargs)
        return run

    def audit(self, ledger, panel, context):
        hits = Counter()
        active = set(self.active_days)
        for trade in ledger['trades']:
            j = context['ci'][trade['code']]
            width = trade['fill'] - trade['stop']
            entry = context['di'][trade['entry']]
            remaining, trims = 0., 0
            for event in trade['executions']:
                action, qty = event['action'], event['shares']
                if action in ('entry', 'add'):
                    remaining += qty
                    if action == 'add':
                        assert context['di'][event['proof_day']] not in active
                    continue
                if action in SALE_REASONS:
                    signal, fill = (context['di'][event[k]] for k in ('signal_day', 'time'))
                    assert entry < signal < fill
                    assert all(not (0 < price < float('inf')) for price in panel['open'][signal+1:fill, j])
                    if action in (VOLUME_EXIT, EXTENSION_TRIM):
                        assert float(panel['close'][signal, j]) - trade['fill'] >= 2*width
                    if action == VOLUME_EXIT:
                        assert self.arm == 'T-V' and self.flags[0][signal, j]
                    elif action == EXTENSION_TRIM:
                        assert self.arm == 'T-E' and self.flags[1][signal, j] and trims == 0
                        assert isclose(qty, remaining/3, abs_tol=1e-12)
                        trims += 1
                    else:
                        assert any(float(close) - trade['fill'] >= 2*width
                                   for close in panel['close'][entry:signal+1, j])
                        assert panel['close'][signal, j] < panel['e9'][signal, j]
                        assert (self.arm == 'T-E' and trims == 1 if action == EXTENSION_EXIT
                                else self.arm == 'T-D' and signal in active)
                    if action != EXTENSION_TRIM:
                        assert isclose(qty, remaining, abs_tol=1e-12)
                    hits[action] += 1
                remaining -= qty
        return dict(fills=dict(hits), active_days=[context['days'][d] for d in self.active_days])
