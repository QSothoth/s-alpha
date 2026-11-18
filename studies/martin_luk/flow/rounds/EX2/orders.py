"""L0-only EX2 admission, with the EX1-A execution engine."""
from studies.martin_luk.flow import js1_system as js, r041_orders as pending
from studies.martin_luk.flow.rounds.DN1 import run as dn
from studies.martin_luk.flow.rounds.EX1.run import OpeningOrders

VARIANTS = {
    'R1': dict(retry_days=20, cooldown=1, retry_max=3, retry_trend=False),
    'R2': dict(retry_days=40, cooldown=1, retry_max=0, retry_trend=False),
    'R3': dict(retry_days=40, cooldown=1, retry_max=0, retry_trend=True),
}


def keep_shorts(close):
    def filtered(d, orders, positions, trades):
        ledger_shorts = [e for e in orders if e[2] < 0 and e[5] == 's_r036_close']
        return close(d, [e for e in orders if e[2] > 0], positions, trades) + ledger_shorts

    return filtered


class RetryOrders:
    def __init__(self, gate, mask):
        assert gate.level == 0 and gate.targets is not None and gate.regime is None
        self.gate = gate
        self.mask = mask
        self.opening = OpeningOrders(gate.A)
        self.signals = []
        # H is a rank-based supply fallback. It is independent of price confirmation.
        gate.t = dict(gate.t, H=False)
        gate.retries = self.retire_old_watch
        gate.retry_allowed = lambda d, j, night=False: j not in gate.watched
        self.pending = pending.OrderPolicy(enabled=gate.t['pending'], kind=gate.t['pending_kind'],
            n=gate.t['pending_n'], epsilon=gate.t['pending_epsilon'], gap=gate.t['pending_gap'],
            stop_mode='adr' if gate.t['stop_mode'] == 'adr' else 'percent',
            stop_pct=gate.t['stop_pct'], stop_adr=gate.t['stop_adr'])
        assert self.pending.kind == 'breakout'

    def retire_old_watch(self, d, positions, night):
        # A filled retry may still be open when its prior window expires.
        for j, stopped in list(self.gate.watched.items()):
            if d - stopped > self.gate.t['retry_days']:
                del self.gate.watched[j]
        return []

    def signal_sources(self, d, j):
        gate = self.gate
        sources = ['close_shape'] if gate.shape(d, [j]) else []
        plan = gate.pending(d, j, self.pending)
        if plan is not None:
            order, _ = pending.resolve(gate.A, d, plan, self.pending, gate.rules)
            if order is not None:
                sources.append('pending_breakout')
        return sources

    def close(self, d, orders, positions, trades):
        gate = self.gate
        t = gate.t
        fresh = []
        for j in gate.top(set(gate.watched), d):
            stopped = gate.watched[j]
            age, used = d - stopped, gate.chains[j]
            if j in positions or not t['cooldown'] <= age < t['retry_days']:
                continue
            if t['retry_max'] and used >= t['retry_max']:
                continue
            if t['retry_trend'] and not gate.A['e9'][d, j] > gate.A['e21'][d, j]:
                continue
            sources = self.signal_sources(d, j)
            if not sources:
                continue
            raw = gate.close_order(d, j, len(fresh), retry=True)
            order = dn.long_order(gate.A, d, raw, 'ema', 0, structure_adr_mult=None) if raw else None
            if order is not None:
                fresh.append(order)
                self.signals.append(dict(day=gate.days[d], code=gate.codes[j], stopped=gate.days[stopped],
                                         chain=used + 1, sources=sources))
            if len(fresh) == t['breadth']:
                break
        self.opening.close(d, fresh)
        return [e for e in orders if e[2] < 0 or e[1] not in gate.watched]

    def morning(self, d, orders, positions, trades):
        low = self.gate.A['low']
        fresh = self.opening.morning(d)
        if self.mask is not None:
            fresh = [e for e in fresh if not self.mask[d, e[1]]]
        # The account applies day-zero stop fills after opening admission.
        return [(*e[:6], e[4] if low[d, e[1]] <= e[4] else None, *e[7:]) for e in fresh] + orders
