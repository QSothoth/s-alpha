"""E8-c management and next-open orders for previously confirmed positions."""

from collections import Counter
from dataclasses import dataclass
from math import isfinite

from studies.martin_luk.flow.rounds.E2E5.signals import DRAWDOWN_EXIT
from studies.martin_luk.flow.rounds.E2E8.policy import ScaledPolicy

REUP = 'daily_signal_open_retry'
EXIT_REASONS = {DRAWDOWN_EXIT, 'signal_low'}
WINDOW = 10


@dataclass(frozen=True)
class SoldPosition:
    entry: int
    day: int
    price: float
    weight: float
    reason: str


class Reentry:
    def __init__(self, panel, mask):
        self.panel, self.mask = panel, mask
        self.watch = {}
        self.queued = {}
        self.fills = {}
        self.counts = Counter()

    def sold(self, q, day, price, equity, reason):
        if equity > 0:
            self.watch[q.j] = SoldPosition(q.d0, day, price, q.size * price / equity, reason)
            self.counts['eligible_' + reason] += 1

    def at_close(self, d, positions):
        self.queued.clear()
        for j, sold in list(self.watch.items()):
            if j in positions or d - sold.day >= WINDOW:
                del self.watch[j]
                continue
            close, fast, low = (float(self.panel[k][d, j]) for k in ('close', 'e9', 'low'))
            if not (all(map(isfinite, (close, fast, low))) and close > max(fast, sold.price) and 0 < low < close):
                continue
            if self.mask is not None and self.mask[d, j]:
                self.counts['masked'] += 1
                continue
            self.queued[j] = low
            self.counts['queued'] += 1

    def orders(self, d):
        orders = []
        codes = self.panel['codes']
        for rank, j in enumerate(sorted(self.queued, key=lambda j: str(codes[j]))):
            stop = self.queued[j]
            price = float(self.panel['open'][d, j])
            if not isfinite(price) or price <= stop:
                self.counts['invalid_open'] += 1
                continue
            target = min(self.watch[j].weight, .30)
            orders.append(((rank,), j, 1, price, stop, REUP, None, None, target))
        return orders

    def filled(self, d, j, attempt):
        old = self.watch.pop(j)
        days, codes = self.panel['days'], self.panel['codes']
        self.fills[d, j] = dict(code=str(codes[j]), entry=days[d], signal=days[d-1],
            old_entry=days[old.entry], sold=days[old.day], sale_price=old.price, old_weight=old.weight,
            sale_reason=old.reason, target=min(old.weight, .30), equity=attempt['equity'],
            gross=attempt['gross'], amount=attempt['amount'])
        self.counts['filled'] += 1


class SoftPolicy(ScaledPolicy):
    def __init__(self, context, flags, level, panel):
        super().__init__(context, flags, level)
        self.prices = panel['close']
        self.saved = []

    def close(self, d, curve):
        super().close(d, curve)
        self.day = d

    def line(self, q, fast, slow):
        if self.active:
            price = float(self.prices[self.day, q.j])
            if (price - q.fill) / (q.fill - q.stop0) >= 2:
                if max(q.stop0, slow) <= price < fast:
                    self.saved.append((self.day, q.j))
                return slow, 'ema21'
        return super().line(q, fast, slow)
