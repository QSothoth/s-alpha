"""Independent v5/L2.8 execution for the first three selection months.

The checker consumes the original daily order book and the stage flag. It
derives every fill and share count without using an account or engine helper.
"""
from collections import Counter
from dataclasses import dataclass, field
import math

import numpy as np

START = '2024-01-02'
END = '2024-03-28'


@dataclass
class Holding:
    column: int
    side: int
    start: int
    price: float
    initial_stop: float
    remaining: float
    initial_shares: float
    reference_shares: float
    loss_budget: float
    stop: float
    net: float = 0.
    armed: bool = False
    ema21: bool = False
    confirmation: int | None = None
    pyramided: bool = False
    trimmed: int = 0
    exits: list = field(default_factory=list)

    @property
    def unit(self):
        return abs(self.initial_stop - self.price)

    @property
    def intraday_stop(self):
        return self.price - 2*self.unit if self.side == 1 else self.stop


def replay(A, book, accelerated):
    days, codes = A['days'], A['codes']
    o, h, l, c = (A[k] for k in ('open', 'high', 'low', 'close'))
    turnover = A['_stage_panel']['turnover']
    positions, longs, events, curve = {}, [], [], []
    cash = 1.
    commission = .0005
    start = int(np.searchsorted(days, START))
    end = int(np.searchsorted(days, END, side='right'))

    def close_mark(j, day):
        while day > 0 and np.isnan(c[day, j]):
            day -= 1
        return float(c[day, j])

    def open_mark(j, day):
        value = float(o[day, j])
        return value if np.isfinite(value) and value > 0 else close_mark(j, day-1)

    def exposure(day, early=False, signed=False):
        mark = open_mark if early else close_mark
        return sum(q.remaining * mark(j, day) * (q.side if signed else 1)
                   for j, q in positions.items())

    def execute(q, day, action, price, amount):
        nonlocal cash
        purchase = action in ('entry', 'add')
        delta = amount if purchase else -min(amount, q.remaining)
        cashflow = (-q.side * delta - abs(delta)*commission) * price
        cash += cashflow
        q.net += cashflow
        q.remaining += delta
        events.append((str(days[day]), str(codes[q.column]), q.side, str(days[q.start]),
                       action, float(price), abs(delta)))
        if not purchase:
            q.exits.append((day, action))
            if q.remaining <= q.initial_shares * 1e-12:
                positions.pop(q.column)

    def enter(batch, day, early, limit):
        available_equity = cash + exposure(day, early, signed=True)
        admitted = 0
        day_stops = []
        for entry in sorted(batch, key=lambda e: e[0]):
            _, j, side, price, stop, kind, stop_day = entry[:7]
            if side == 1 and admitted >= limit:
                continue
            if side == 1 and not early and j not in positions:
                if len(positions) >= 11 or 2.8*available_equity - exposure(day) < .05*available_equity:
                    removable = [q for q in positions.values() if q.side == 1 and day-q.start >= 3
                                 and np.isfinite(c[day, q.column]) and
                                 (float(np.nanmax(c[q.start:day+1, q.column]))-q.price)/q.unit < 3]
                    if removable:
                        victim = min(removable, key=lambda q: ((float(c[day, q.column])-q.price)/q.unit,
                                                               q.start, str(codes[q.column])))
                        execute(victim, day, 'rotate', float(c[day, victim.column]), victim.remaining)
            if j in positions or len(positions) >= 11:
                continue
            price, stop = float(price), float(stop)
            width = abs(price-stop)/price
            if not 0 < width < 1 or (price-stop)*side <= 0:
                continue
            risk = .005
            if np.isfinite(A['e8_scale'][day]):
                risk *= A['e8_scale'][day]
            if side == 1:
                risk *= min(3., feedback * (2. if accelerated[day, j] else 1.))
            if len(entry) > 9 and entry[9] is not None:
                risk *= entry[9]
            cap = .30 if side == 1 else .50
            if len(entry) > 8 and entry[8] is not None:
                cap = min(cap, entry[8])
            stop_width = max(width, entry[7]) if len(entry) > 7 and entry[7] is not None else width
            if side == 1:
                stop_width = max(stop_width, 2*width)
            room = 2.8*available_equity - exposure(day, early)
            amount = min(risk*available_equity/stop_width, cap*available_equity, room)
            if amount <= .001*available_equity:
                continue
            shares = amount/price
            reference = min(risk*available_equity/width, .25*available_equity, room)/price
            position = Holding(j, side, day, price, stop, 0., shares, reference,
                               2*risk*available_equity, stop)
            positions[j] = position
            if side == 1:
                admitted += 1
                longs.append(position)
            execute(position, day, 'entry', price, shares)
            if stop_day is not None:
                day_stops.append((position, stop_day))
        for q, price in day_stops:
            execute(q, day, 'stop_day0', price, q.remaining)
        return admitted

    for d in range(start, end):
        mature = [q for q in longs if not q.remaining or d-q.start > 2]
        recent = mature[-5:]
        wins = sum(q.net > 0 if not q.remaining else c[d-1, q.column] >= q.price+q.unit for q in recent)
        stops = sum(any(day-q.start <= 2 and why in ('stop', 'gap_stop', 'close_stop', 'stop_day0')
                        for day, why in q.exits) for q in recent)
        feedback = 2. if wins >= 2 else .5 if stops >= 4 else 1.

        if d > start:
            cash -= .07/252 * max(0., sum(q.remaining * close_mark(j, d-1)
                                          for j, q in positions.items() if q.side == 1)-curve[-1])
            for j, q in positions.items():
                if q.side == -1:
                    borrow = .03/252 * q.remaining * close_mark(j, d-1)
                    cash -= borrow
                    q.net -= borrow

        for j, q in list(positions.items()):
            if np.isfinite(o[d, j]) and (o[d, j]-q.intraday_stop)*q.side <= 0:
                execute(q, d, 'gap_stop', o[d, j], q.remaining)

        early, late = [], []
        for entry in book[d]:
            (early if entry[5] == 's_Z15' or entry[3] != c[d, entry[1]] else late).append(entry)
        used = enter(early, d, True, 4)

        for j, q in list(positions.items()):
            if q.start == d or np.isnan(o[d, j]):
                continue
            opening, high, low, close = o[d, j], h[d, j], l[d, j], float(c[d, j])
            if q.side < 0:
                if high >= q.stop:
                    execute(q, d, 'stop', q.stop, q.remaining)
                    continue
                e9 = A['e9'][d, j]
                q.armed |= close < e9
                if q.armed and close >= e9:
                    execute(q, d, 'trail', close, q.remaining)
                else:
                    if d-q.start == 1 and close < q.price:
                        execute(q, d, 'day_trim', close, .5*q.initial_shares)
                    if d-q.start >= 5:
                        execute(q, d, 'time', close, q.remaining)
                continue

            stopped = low <= q.intraday_stop
            targets = (3, 5)
            for target in targets[q.trimmed:]:
                level = q.price + target*q.unit
                if (opening if stopped else high) < level:
                    break
                execute(q, d, 'trim', max(opening, level), .15*q.initial_shares)
                q.trimmed += 1
            if stopped:
                execute(q, d, 'stop', q.intraday_stop, q.remaining)
                continue
            if close < (q.stop if q.confirmation is not None else q.initial_stop):
                execute(q, d, 'close_stop', close, q.remaining)
                continue
            ema = A['e21' if q.ema21 else 'e9'][d, j]
            q.armed |= close > ema
            if q.armed and np.isfinite(ema):
                if q.ema21 and close < ema:
                    execute(q, d, 'trail', close, q.remaining)
                    continue
                if not q.ema21:
                    q.stop = max(q.stop, ema*.99)

            first = q.confirmation is None
            eligible = close > q.price if first else (
                q.confirmation != d and not q.pyramided and close > h[d-1, j] and close > A['e9'][d, j])
            if eligible:
                equity = cash+exposure(d, signed=True)
                desired = 4*q.reference_shares-q.remaining if first else q.reference_shares
                increment = min(desired, (.30*equity-q.remaining*close)/(close*(1+.30*commission)),
                                (2.8*equity-exposure(d))/(close*(1+2.8*commission)))
                protect = float(max(q.stop, q.initial_stop, q.price if first else low))
                if protect < close and increment*close > .001*equity:
                    affordable = (q.loss_budget+q.net+q.remaining*protect*(1-commission))/(
                        close*(1+commission)-protect*(1-commission))
                    increment = min(increment, max(0., affordable))
                    if increment*close > .001*equity:
                        execute(q, d, 'add', close, increment)
                        q.stop = protect
                        if first:
                            q.confirmation = d
                        else:
                            q.pyramided = True
            if q.confirmation is not None and (q.pyramided or close >= q.price+5*q.unit):
                q.armed = q.ema21 = True

        for j, q in list(positions.items()):
            history = turnover[d-252:d, j]
            if (q.side == 1 and d-q.start >= 10 and np.isfinite(history).all() and
                    np.isfinite(turnover[d, j]) and turnover[d, j] > np.max(history) and
                    c[d, j] >= 1.5*c[d-10, j]):
                execute(q, d, 'climax', c[d, j], q.remaining)

        enter(late, d, False, 4-used)
        equity = cash + exposure(d, signed=True)
        if equity < .30*exposure(d):
            raise ValueError('The sampled v5 quarter has an unimplemented maintenance liquidation')
        curve.append(equity)
    return sorted(events), curve


def compare(A, book, accelerated, account):
    events, curve = replay(A, book, accelerated)
    main_events = sorted((e['time'], t['code'], t['side'], t['entry'], e['action'], e['price'], e['shares'])
                         for t in account['trades'] for e in t['executions']
                         if START <= e['time'] <= END and e['action'] != 'end')
    original_curve = [v for d, v in zip(account['curve']['days'], account['curve']['equity'], strict=True)
                      if START <= d <= END]
    assert len(main_events) == len(events), (len(main_events), len(events))
    for left, right in zip(main_events, events, strict=True):
        assert left[:5] == right[:5], (left, right)
        assert all(math.isclose(a, b, abs_tol=1e-9, rel_tol=0)
                   for a, b in zip(left[5:], right[5:], strict=True)), (left, right)
    np.testing.assert_allclose(curve, original_curve, atol=1e-9, rtol=0)
    return dict(start=START, end=END, sessions=len(curve), fills=len(events),
                actions=dict(Counter(e[4] for e in events)),
                equity_max_error=float(np.max(np.abs(np.array(curve)-original_curve))),
                shares_max_error=max(abs(a[6]-b[6]) for a, b in zip(main_events, events)),
                price_max_error=max(abs(a[5]-b[5]) for a, b in zip(main_events, events)))


def main():
    import json
    import os
    from studies.martin_luk import r14_stage
    from studies.martin_luk.flow import r034_diagnose as fast

    if os.environ.get('RFLOW_SELECTION_ONLY') != '1':
        raise ValueError('RFLOW_SELECTION_ONLY=1 is mandatory')
    snapshot, config, _ = fast.setup()
    A = fast.R.E.market(snapshot)
    rules = fast.configuration(snapshot, config, 'v5', 'L2.8')
    book, _, _ = fast.native_book(A, snapshot, rules, 'v5')
    flags = r14_stage.acceleration(A, A['_stage_panel'], book)
    saved = fast.D.load('v5', 'L2.8')['account']
    print(json.dumps(compare(A, book, flags, saved), sort_keys=True))


if __name__ == '__main__':
    main()
