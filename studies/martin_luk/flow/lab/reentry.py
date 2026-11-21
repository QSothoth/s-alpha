"""A daily-bar reclaim after a completed long stop."""
from dataclasses import dataclass
from math import isfinite

import numpy as np

STOP_EXITS = frozenset(('stop', 'gap_stop', 'entry_day_prior_low', 'signal_low'))
CHANNEL = 'RE'
WINDOW = 5


@dataclass(frozen=True)
class StoppedLong:
    entry: int
    exit: int
    high: float

    @classmethod
    def from_bars(cls, panel, j, entry, exit):
        highs = panel['high'][min(entry, exit - 1):exit, j]
        return cls(entry, exit, float(np.fmax.reduce(highs, initial=-np.inf)))

    def reclaim(self, panel, j, d):
        close = panel['close'][d, j]
        return (0 < d - self.exit <= WINDOW and isfinite(self.high) and self.high > 0
                and isfinite(close) and close > self.high and close > panel['e21'][d, j])


class ReentryState:
    def __init__(self, max_hold):
        self.max_hold = max_hold
        self.stopped = {}

    def close(self, panel, j, entry, d, side, reason):
        self.stopped.pop(j, None)
        if side == 1 and reason in STOP_EXITS and (self.max_hold is None or d-entry <= self.max_hold):
            self.stopped[j] = StoppedLong.from_bars(panel, j, entry, d)

    def signal(self, panel, d):
        signals = {}
        for j, stop in list(self.stopped.items()):
            reclaimed = stop.reclaim(panel, j, d)
            if reclaimed or d-stop.exit >= WINDOW:
                del self.stopped[j]
            if reclaimed:
                signals[j] = stop
        return signals


def forward_trade(panel, j, d, end, gap_adr, adr, buy, sell):
    """Fixed-stop, costed K-pre counterfactual on the next 20 sessions."""
    o, h, l, c = (panel[key] for key in ('open', 'high', 'low', 'close'))
    op, trigger, stop = map(float, (o[d, j], h[d-1, j], l[d-1, j]))
    if (not all(map(isfinite, (op, trigger, stop))) or not 0 < stop < trigger or op <= 0
            or (gap_adr is not None and op > trigger * (1 + gap_adr * adr))
            or not (op > trigger or h[d, j] > trigger)):
        return dict(status='unfilled')
    fill = max(op, trigger)
    if d + 19 > end:
        return dict(status='censored', fill=fill, stop=stop)
    for k in range(d, d + 20):
        opening, low = map(float, (o[k, j], l[k, j]))
        if not all(map(isfinite, (opening, low))) or min(opening, low) <= 0:
            return dict(status='censored', fill=fill, stop=stop)
        if k > d and opening <= stop:
            price = opening
            break
        if low <= stop:
            price = stop
            break
    else:
        price = float(c[d+19, j])
        if not isfinite(price) or price <= 0:
            return dict(status='censored', fill=fill, stop=stop)
    net = price * (1-sell) - fill * (1+buy)
    return dict(status='measured', fill=fill, stop=stop, ret=net / (fill * (1+buy)), r=net / (fill-stop))
