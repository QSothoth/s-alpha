"""Opt-in daily-bar entry, queue and exit rules for AR2."""
from collections import Counter
from dataclasses import dataclass, field
from math import isfinite

import numpy as np

from .engine import DRAWDOWN_EXIT, EntryQueueHook, ManagerHook, UniverseHook, notional_room


def pullback_21(panel, adr, ema50, p):
    high, low, close, fast, slow = (panel[k] for k in ('high', 'low', 'close', 'e9', 'e21'))
    with np.errstate(invalid='ignore', divide='ignore'):
        ranges = high[p-2:p+1] / low[p-2:p+1]
        return ((fast[p] > slow[p]) & (slow[p] > ema50) & (slow[p] > 0) & (adr[p] > 0)
                & (np.abs(close[p] / slow[p] - 1) <= .5 * adr[p])
                & (low[p-2] > 0) & (low[p-2] < low[p-1]) & (low[p-1] < low[p])
                & (ranges[0] > ranges[1]) & (ranges[1] > ranges[2]) & (ranges[2] > 1))


@dataclass(frozen=True)
class PullbackUniverse(UniverseHook):
    def build(self, panel, features, region, market, sessions, limits):
        extras = {}
        close = panel['close']
        ema50 = np.full(close.shape[1], np.nan)

        def update(day):
            prices = close[day]
            valid = np.isfinite(prices)
            previous = ema50[valid]
            prices = prices[valid].astype(float)
            ema50[valid] = np.where(np.isfinite(previous), previous + 2/51 * (prices-previous), prices)

        for day in range(sessions.start - 1):
            update(day)

        class WithPullback:
            atr = features.atr

            def eligible(self, *args):
                d = args[-2]
                update(d-1)
                base = features.eligible(*args)
                extra = pullback_21(panel, features.adr, ema50, d-1) & ~(base['near'] & base['shape'])
                extras[d] = np.flatnonzero(extra)
                complete = extra & base['valid'] & (panel['high'][d] > panel['high'][d-1])
                complete &= features.cloc[d] >= (.75 if market[d-1] == 0 else .60)
                base['near'] = base['near'] | extra
                base['shape'] = base['shape'] | extra
                base['a'] = base['a'] | (complete & ~base['ep'])
                return base

        pending, completed, ep = super().build(panel, WithPullback(), region, market, sessions, limits)
        for d, indices in extras.items():
            for j in map(int, indices):
                for book in (pending, completed):
                    if book[d].get(j) == 'A':
                        book[d][j] = 'K-21'
        return pending, completed, ep


@dataclass(frozen=True)
class ObservedQueue(EntryQueueHook):
    widen: bool = False
    counts: Counter = field(default_factory=Counter, compare=False, repr=False)
    standby: dict = field(default_factory=dict, compare=False, repr=False)

    def reserve(self, d, panel, book, ep, ranked, pos, equity, gross, rules, mask, blocked=frozenset()):
        if not self.widen:
            return super().reserve(d, panel, book, ep, ranked, pos, equity, gross, rules, mask, blocked)
        room = max(0, min(rules.max_new_all, rules.max_open-len(pos)))
        if not room or equity <= 0:
            return {}
        names = [j for j in book[d] if j not in pos and j not in blocked and (mask is None or not mask[d, j])]
        names = ranked(names, d, len(names) > room)[:2*room]
        budget = max(0., notional_room(rules.max_gross, equity, gross, rules.buy_cost))
        reserved = {}
        for j in names:
            if self.mode != 'funded_prefix':
                reserved[j] = float('inf')
                continue
            trigger, stop = (ep[d][j] if book[d][j] == 'B' else
                             (float(panel['high'][d-1, j]), float(panel['low'][d-1, j])))
            width = (trigger-stop + trigger*rules.buy_cost + stop*rules.sell_cost) / trigger
            amount = min(notional_room(self.trial_weight, equity, 0., rules.buy_cost), rules.risk*equity/width)
            if self.min_order_equity_frac*equity < amount <= budget:
                reserved[j] = amount
        self.standby[d] = set(names[room:]) & reserved.keys()
        self.counts['standby_reserved'] += len(self.standby[d])
        return reserved

    def orders(self, *args, **kwargs):
        orders = super().orders(*args, **kwargs)
        standby = self.standby.get(args[0], ())
        self.counts['q2x_triggers'] += sum(o.j in standby for o in orders)
        self.counts['k21_triggers'] += sum(o.channel == 'K-21' for o in orders)
        return orders


@dataclass(frozen=True)
class BufferedManager(ManagerHook):
    counts: Counter = field(default_factory=Counter, compare=False, repr=False)

    def decision(self, q, d, panel, features, defending, prior_entry):
        signal = super().decision(q, d, panel, features, defending, prior_entry)
        if signal is None:
            return None
        label, _ = signal
        j = q.j
        if label == 'weak_close' and features.cloc[d, j] >= .25:
            self.counts['weak_close_buffered'] += 1
            return None
        if label not in ('ema9', DRAWDOWN_EXIT):
            return signal
        price, fast = (float(panel[k][d, j]) for k in ('close', 'e9'))
        atr = float(features.atr[d, j])
        if not isfinite(atr) or price < fast - .5*atr:
            return signal

        self.counts['ema9_buffered'] += 1
        # Resume the rules below the EMA check on days the buffer suppresses it.
        if d-q.d0 >= self.stale_days and not q.ema_stop_confirmed and price <= q.fill:
            return 'stale', 1.
        gain = (price-q.fill)/(q.fill-q.stop0)
        if gain >= self.trim_r and not q.sig2_trimmed and (
                panel['volume'][d, j] >= self.climax_volume*features.v20[d-1, j]
                and panel['high'][d, j] > features.high20[d-1, j] and features.cloc[d, j] <= .4):
            q.sig2_trimmed = True
            return 'climax_trim', self.trim_fraction
        return None
