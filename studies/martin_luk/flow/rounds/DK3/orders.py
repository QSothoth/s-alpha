"""Keep DK2-a supply and route confirmed daily EP orders to the next open."""
from collections import Counter
from dataclasses import dataclass
import math
from unittest.mock import patch

from studies.martin_luk.flow.rounds.DK2.orders import Orders as StructureOrders
from studies.trader_replication.system import DAILY_EP_OPEN_KINDS


@dataclass(frozen=True)
class OpeningEP:
    order: tuple
    stop: float
    adr: float

    @classmethod
    def confirm(cls, panel, day, order):
        j = order[1]
        stop = float(panel['low'][day, j])
        adr = float(panel['adr'][day-1, j]) / 100
        if math.isfinite(stop) and stop > 0:
            return cls(order, stop, adr)
        return None

    def resolve(self, opening, cap):
        if not math.isfinite(opening) or opening <= self.stop:
            return None
        if math.isfinite(cap) and (not math.isfinite(self.adr) or
                                   not 0 < (opening-self.stop)/opening <= cap*self.adr + 1e-12):
            return None
        priority, j, side, _, _, kind = self.order[:6]
        ep_kind = 'daily_ep_open_retry' if kind.endswith('_retry') else 'daily_ep_open'
        return (priority, j, side, opening, self.stop, ep_kind, None, None, .30, *self.order[9:])


class Orders(StructureOrders):
    def __init__(self, gate, features, hits, cap, mask=None, excluded=None, *, diagnostic=False,
                 **kwargs):
        super().__init__(gate, features, hits, True, False, mask, excluded,
                         diagnostic=diagnostic, **kwargs)
        self.cap = cap
        self.plans = {}
        self.opening_plans = {}
        self.ep_counts = Counter()
        self.excluded = excluded or {}

    def morning(self, d, orders, positions, trades):
        confirmed, self.plans = self.plans, {}
        opened = []
        for j, plan in confirmed.items():
            code = self.gate.codes[j]
            if self.excluded.get(self.gate.days[d][:4]) == code:
                self.ep_counts['excluded_at_open'] += 1
                continue
            opening = float(self.gate.A['open'][d, j])
            order = plan.resolve(opening, self.cap)
            if order is not None:
                opened.append(order)
                self.opening_plans[self.gate.days[d], code] = plan
            else:
                reason = ('missing_open' if not math.isfinite(opening) or opening <= 0 else
                          'open_at_or_below_stop' if opening <= plan.stop else 'width')
                self.ep_counts[reason] += 1
        return opened + super().morning(d, orders, positions, trades)

    def close(self, d, orders, positions, trades):
        if self.cap is None:
            return super().close(d, orders, positions, trades)
        original_close = self.gate.close

        def route(*args):
            entries = original_close(*args)
            self.plans = {e[1]: OpeningEP.confirm(self.gate.A, d, e)
                          for e in entries if self.features['ep'][d, e[1]]}
            self.plans = {j: p for j, p in self.plans.items() if p is not None}
            self.ep_counts['queued'] += len(self.plans)
            return entries

        with patch.object(self.gate, 'close', route):
            return super().close(d, orders, positions, trades)
