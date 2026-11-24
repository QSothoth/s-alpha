"""Timing validation and post-fill notional limits for the shared stock account."""
from dataclasses import dataclass, field
from math import ceil, isfinite

from .contract.manifest import PHASES, Timing
from .contract.timing import Decision, Moment, check, same_bar_paths


def rank_before_fill(rank, fill):
    if PHASES.index(rank) >= PHASES.index(fill):
        raise ValueError(f'ranking read at {rank} cannot order fills at {fill}')


def prior_close_row(panel, day):
    if day <= 0:
        raise ValueError('ranking requires a completed prior session')
    row = panel[day - 1].view()
    row.flags.writeable = False
    return row


@dataclass
class ExecutionAudit:
    timing: Timing
    decisions: list[Decision] = field(default_factory=list, init=False)
    path_unknown: list[tuple[str, int]] = field(default_factory=list, init=False)

    def start(self):
        self.decisions.clear()
        self.path_unknown.clear()
        if problems := self.timing.problems():
            raise ValueError('; '.join(problems))

    def entry(self, code, day, phase, *, previous_close=False, known_day=None):
        """known_day: the close an order filled at a later open was confirmed on (default the prior session)."""
        scope = self.timing
        if scope.paths:
            scope = next((candidate for candidate in scope.paths if candidate.fill == phase), None)
            if scope is None:
                raise ValueError(f'No timing declared for {phase} entry')
        rank_before_fill('prior_close' if previous_close else scope.rank_inputs, phase)
        self.record(code, 'open', day, phase,
                    'close' if previous_close else 'prior_close' if phase != 'close' else scope.signal_inputs,
                    known_day=(day - 1 if known_day is None else known_day) if previous_close else None)

    def record(self, code, action, day, phase, known, *, known_day=None):
        signal = Moment(day if known_day is None else known_day, known)
        fill = Moment(day, phase)
        proxy = 'preclose' if signal == fill and phase == 'close' and self.timing.uses_preclose else ''
        self.decisions.append(Decision(code, action, signal, signal, fill, proxy))

    def stop(self, code, day, entry, phase, conservative_close):
        if same_bar_paths(entry, phase, [day]) or (day == entry and conservative_close):
            self.path_unknown.append((code, day))

    def validate(self):
        if violations := check(self.decisions):
            raise ValueError(f'Non-causal executions: {violations[:5]} ({len(violations)} total)')


def notional_room(weight, equity, held, cost):
    """Maximum extra notional when buying costs reduce the equity denominator."""
    return (weight * equity - held) / (1 + weight * cost)


@dataclass(frozen=True)
class RestingOrder:
    """A buy-stop (side 1) or sell-stop (side -1) resting for one session, decided at the prior close."""
    priority: object
    j: int
    side: int
    trigger: float
    stop: float
    kind: str
    size_risk: float | None = None
    max_position: float | None = None
    min_open: float | None = None
    max_open: float | None = None
    stop_ref: float | None = None
    max_stop: float | None = None
    min_stop: float = 0.

    @property
    def valid(self):
        return bool(self.side in (1, -1) and 0 < self.trigger < float('inf') and 0 < self.stop < float('inf')
                    and (self.trigger - self.stop) * self.side > 0)

    def fill(self, opening, high, low):
        """The price it fills at on this bar, or None.  An opening print at or through the trigger fills at that
        print, before any touch later in the day.  A session that opens under the stop and trades up to the trigger
        still fills; the engine's entry-day stop then takes it out, the order inside the bar being unknown."""
        if self.unfilled_reason(opening, high, low):
            return None
        if (opening - self.trigger) * self.side >= 0:
            return float(opening)
        return float(self.trigger)

    def unfilled_reason(self, opening, high, low):
        if not 0 < opening < float('inf'):
            return 'missing_open'
        if self.min_open is not None and opening < self.min_open:
            return 'open_below_minimum'
        if self.max_open is not None and opening > self.max_open:
            return 'opening_gap'
        if (opening - self.trigger) * self.side >= 0 or (high >= self.trigger if self.side > 0 else low <= self.trigger):
            return ''
        return 'not_touched'

    def entry(self, fill):
        stop = self.stop
        if self.max_stop is not None:
            floor = fill * (1 - self.max_stop)
            stop = min(max(self.stop_ref if self.stop_ref is not None else floor, floor), fill * (1 - self.min_stop))
        return (self.priority, self.j, self.side, fill, stop, self.kind, None, self.size_risk,
                self.max_position)


def reserve_funded_prefix(orders, held, *, equity, gross, gross_cap, max_open, max_new, weight, risk, position_cap,
                          buy_cost, sell_cost, min_order=.001, funded=True, overbook=1., top_k=0, extra_room=None,
                          trace=None):
    """[(order, amount)]: the night-before reservation on the account as of the prior close.

    The orders are read in priority order, one per name not held, down to the free slots.  With `funded` each one
    reserves what it would buy (the first-position weight, the risk at its stop with fees) until the first one the
    gross room cannot fund: nothing after it is submitted, and the money of an order that never triggers passes to
    no one. Overbooking extends the reservation budget and offer count, never the limits at the actual fill.
    `extra_room` is the independent winner-release notional limit before overbooking. Zero max_open means no
    limit; max_new None means no limit and 0 means none."""
    if isinstance(overbook, bool) or not isinstance(overbook, (int, float)) or not isfinite(overbook) or overbook < 1:
        raise ValueError('overbook: a finite multiple >= 1')
    if type(top_k) is not int or top_k < 0:
        raise ValueError('top_k: a nonnegative integer')
    if extra_room is not None and not isfinite(extra_room):
        raise ValueError('extra_room: a finite notional')
    names, seen = [], set(held)
    for order in sorted(orders, key=lambda o: o.priority):
        if order.valid and order.j not in seen:
            seen.add(order.j)
            names.append(order)
        elif trace is not None:
            trace[order.j, order.kind] = 'already_held' if order.j in held else (
                'duplicate_name' if order.valid else 'invalid_order')
    room = len(names)
    if max_open:
        room = min(room, max_open - len(held) if overbook == 1 else ceil((max_open - len(held)) * overbook))
    if max_new is not None:
        room = min(room, max_new if overbook == 1 else ceil(max_new * overbook))
    if top_k:
        room = min(room, top_k)
    if trace is not None:
        for i, order in enumerate(names):
            trace[order.j, order.kind] = ('top_k' if top_k and i >= top_k else 'reservation_slots' if i >= room
                                         else 'funded_prefix')
    out, used = [], 0.
    for order in names[:max(0, room)]:
        long = order.side > 0
        cost, back = (buy_cost, sell_cost) if long else (sell_cost, buy_cost)
        cap = position_cap if order.max_position is None else min(position_cap, order.max_position)
        if weight:
            cap = min(cap, weight)
        width = abs(order.trigger - order.stop) / order.trigger
        if order.size_risk is not None:
            width = max(width, order.size_risk)
        amount = min(notional_room(cap, equity, 0., cost),
                     risk * equity / (width + cost + order.stop / order.trigger * back))
        if not funded:
            out.append((order, float(amount)))
            continue
        capacity = notional_room(gross_cap, equity, gross, cost)
        if extra_room is not None:
            capacity = min(capacity, extra_room)
        if amount <= min_order * equity or amount > overbook * max(0., capacity) - used:
            if trace is not None:
                trace[order.j, order.kind] = 'minimum_order' if amount <= min_order * equity else 'reservation_room'
            break
        used += amount
        out.append((order, float(amount)))
    if trace is not None:
        for order, _ in out:
            trace[order.j, order.kind] = 'reserved'
    return out


@dataclass(frozen=True)
class CloseAction:
    why: str
    fraction: float = 1.        # of the shares held at that close


def winner_close(rules, q, d, age, price, lines, defending):
    """What AccountRules decide for a long at a completed close after its entry session: (action or None, the
    position's updated flags).  The stop in force that day was already applied; nothing here reads a later bar."""
    width = q.fill - q.stop0
    gain = (price - q.fill) / width
    proven, wide, trimmed = q.proven, q.wide_trail, q.winner_trimmed
    if rules.close_trail_wide:
        wide = wide or gain >= rules.close_trail_wide_r
    if rules.confirm_r:
        proven = proven or bool(gain >= rules.confirm_r and price > lines[rules.confirm_line][d, q.j])
    name, why = (rules.defence_line, 'defence') if defending and rules.defence_line else \
        (rules.close_trail_wide, 'trail_wide') if wide else (rules.close_trail, 'trail')
    if name and price < lines[name][d, q.j]:
        return CloseAction(why), (proven, wide, trimmed)
    if rules.stale_days and age >= rules.stale_days and not proven and price <= q.fill:
        return CloseAction('stale'), (proven, wide, trimmed)
    if rules.winner_trims and gain >= rules.winner_trim_r:
        for signal in rules.winner_trims:
            if signal not in trimmed and lines[signal][d, q.j]:
                return CloseAction('winner_trim', rules.winner_trim_frac), (proven, wide, (*trimmed, signal))
    return None, (proven, wide, trimmed)
