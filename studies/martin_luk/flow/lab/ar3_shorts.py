"""Prior-close first-rebound signals and the independent AR3 short book."""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from math import fsum, isclose, isfinite

import numpy as np

from studies.trader_replication.contract import Timing
from studies.trader_replication.execution import ExecutionAudit, notional_room

from . import cache
from .replay import INDEX_FILES, account_rules

ARMS = ('SH-a', 'SH-b', 'SH-c')
WINDOW = 60
GROSS = .25
SLOTS = 4
MAX_AGE = 10


def signals(runner):
    panel = runner.panel
    days, codes = (runner.context[k] for k in ('days', 'codes'))
    close, high, low, fast, slow = (panel[k] for k in ('close', 'high', 'low', 'e9', 'e21'))
    weeks = [date.fromisoformat(day).isocalendar()[:2] for day in days]
    qqq, iwm = [cache.index_bars(INDEX_FILES[k], days)['close'] for k in ('QQQ', 'IWM')]
    width = len(codes)
    above, crossed, valid = (np.zeros((WINDOW, width), dtype=bool) for _ in range(3))
    above_n, cross_n, valid_n = (np.zeros(width, dtype=int) for _ in range(3))
    ema = np.full(width, np.nan)
    history = np.full((11, width), np.nan)
    bounced = np.zeros(width, dtype=bool)
    week_low = np.full(width, np.inf)
    prior_week_low = np.full(width, np.nan)
    week_break = np.zeros(width, dtype=bool)
    books = {arm: {} for arm in ARMS}
    funnel = defaultdict(Counter)

    with np.errstate(divide='ignore', invalid='ignore'):
        for p, price in enumerate(close):
            if p == len(days)-1:
                break
            d = p+1
            present = np.isfinite(price) & (price > 0)
            week_low = np.minimum(week_low, np.where(present & (low[p] > 0), low[p], np.nan))
            if weeks[d] != weeks[p]:
                week_break = np.isfinite(week_low) & (price < prior_week_low)
                prior_week_low = week_low
                week_low = np.full(width, np.inf)

            old = ema
            ema = np.where(present, np.where(np.isfinite(old), old + (2/51)*(price-old), price), old)
            crossing = present & (price < ema)
            if p:
                crossing &= (close[p-1] >= old) & np.isfinite(old)
            else:
                crossing[:] = False
            slot = p % WINDOW
            for ring, count, observation in (
                (above, above_n, present & (price > ema)), (crossed, cross_n, crossing),
                (valid, valid_n, present),
            ):
                count -= ring[slot]
                ring[slot] = observation
                count += observation

            gap = (ema-price)/price
            adr = runner.features.adr[p]
            bounced[crossing] = False
            previous = close[p-1] if p else price
            rebound = present & ~crossing & (cross_n > 0) & (price > previous) & (gap >= 0) & (gap <= .5*adr)
            first_rebound = rebound & ~bounced
            bounced |= rebound
            falling = ema < history[(p-10) % len(history)]
            history[p % len(history)] = ema
            if d <= runner.sessions.start:
                continue

            stats = funnel[days[p][:4]]
            setup = first_rebound & (valid_n == WINDOW) & (above_n >= 20) & (cross_n == 1)
            stats['first_rebound'] += int(setup.sum())
            setup &= falling & (fast[p] < slow[p]) & (fast[p] < fast[p-1]) & (slow[p] < slow[p-1])
            stats['falling_emas'] += int(setup.sum())
            setup &= (low[p] > 0) & (high[p] > low[p]) & np.isfinite(high[p])
            setup &= cache.prior_liquidity(panel['turnover'], d, 65_000_000)
            stats['liquid'] += int(setup.sum())
            weaker = iwm[p]/iwm[p-10] <= qqq[p]/qqq[p-10]
            index_weak = any(series[p] == 1 for series in runner.below.values())
            stats['weekly'] += int((setup & week_break).sum())
            stats['iwm_weaker'] += int(setup.sum()) if weaker else 0
            if not weaker:
                continue
            eligible = (setup & week_break if index_weak else None,
                        setup if index_weak else None, setup & week_break)
            for arm, choices in zip(ARMS, eligible, strict=True):
                if choices is not None and choices.any():
                    names = np.flatnonzero(choices).tolist()
                    books[arm][d] = tuple(sorted(names, key=lambda j: (float(gap[j]/adr[j]), codes[j])))
    return books, dict(funnel)


def positive(price):
    return isfinite(price) and price > 0


def trigger(opening, low, threshold):
    if not positive(opening):
        return None
    if opening < threshold:
        return opening, 'open'
    if positive(low) and low < threshold:
        return threshold, 'intraday'
    return None


@dataclass
class Short:
    j: int
    entry: int
    signal: int
    fill: float
    stop: float
    original: float
    shares: float
    cash: float
    mark: float
    borrow: float = 0.
    stop_day: int | None = None
    trimmed: bool = False
    events: list = field(default_factory=list)


def simulate(runner, recipe, level, tape, book, arm, stage, *, standalone=False):
    days, codes, di = (runner.context[k] for k in ('days', 'codes', 'di'))
    opening, high, low, close = (runner.panel[k] for k in ('open', 'high', 'low', 'close'))
    curve = tape['curve']
    dates, baseline = curve['days'], curve['equity']
    first, last = di[dates[0]], di[dates[-1]]
    rules = account_rules(level, recipe.queue.risk)
    buy, sell = rules.buy_cost, rules.sell_cost
    long_entries = Counter(t['entry'] for t in tape['trades'])
    assert all(t['side'] == 1 for t in tape['trades'])
    audit = ExecutionAudit(Timing(paths=(Timing('prior_close', 'prior_close', 'open'),
                                         Timing('prior_close', 'prior_close', 'intraday'))))
    audit.start()
    pos, trades, counts, monthly = {}, [], Counter(), defaultdict(Counter)
    contribution, exposures = [], []
    cash = 0.
    long_count = filled = holdings_peak = 0

    def record(action, j, d, price, shares):
        return dict(time=days[d], action=action, price=price, shares=shares, code=str(codes[j]))

    def cover(q, d, price, reason, fraction=1., phase='open', signal=None):
        nonlocal cash
        shares = q.shares*fraction
        if reason != 'unfillable':
            audit.record(str(codes[q.j]), 'exit' if fraction == 1 else 'reduce', d, phase,
                         'close' if signal is not None else 'prior_close', known_day=signal)
            assert low[d, q.j] <= price <= high[d, q.j]
        flow = -shares*price*(1+buy)
        cash += flow
        q.cash += flow
        q.shares -= shares
        event = record(reason, q.j, d, price, shares)
        if signal is not None:
            event['signal_day'] = days[signal]
        q.events.append(event)
        counts[reason] += 1
        if fraction == 1:
            del pos[q.j]
            amount = q.original*q.fill
            trades.append(dict(code=str(codes[q.j]), side=-1, kind='daily_timed_short', channel=arm,
                               entry=days[q.entry], exit=days[d], days=d-q.entry, signal_day=days[q.signal],
                               fill=q.fill, stop=q.stop, pnl=q.cash, borrow=q.borrow, ret=q.cash/amount,
                               ret_invested=q.cash/amount, r=q.cash/(q.original*(q.stop-q.fill)),
                               why=reason, executions=q.events))

    for d in range(first, last+1):
        p, k = d-1, d-first
        if k:
            long_count += long_entries[days[p]]
        nav = 1. if standalone or not k else baseline[k-1]
        for q in list(pos.values()):
            debit = rules.borrow_rate/252*q.shares*q.mark
            cash -= debit
            q.cash -= debit
            q.borrow += debit
            price = float(opening[d, q.j])
            age = d-q.entry
            if positive(price):
                if q.stop_day is not None:
                    cover(q, d, price, 'close_stop_open', signal=q.stop_day)
                elif age >= 5:
                    cover(q, d, price, 'time_open')
                elif age >= 2 and not q.trimmed and positive(float(close[p, q.j])) and (
                    q.cash > q.shares*q.mark*(1+buy)
                ):
                    cover(q, d, price, 'profit_half_open', .5, signal=p)
                    q.trimmed = True
            elif age >= MAX_AGE:
                cover(q, d, q.mark, 'unfillable', phase='close')

        source = p if stage == 'next-open' else d
        signal = source-1
        candidates = book.get(source, ()) if signal >= first else ()
        available = [j for j in candidates if j not in pos and
                     (runner.mask is None or not runner.mask[source, j])]
        room = min(SLOTS-len(pos), long_count//4-filled)
        orders = []
        for j in available[:room]:
            stop = float(high[signal, j])
            if stage == 'next-open':
                confirmed = trigger(float(opening[p, j]), float(low[p, j]), float(low[signal, j]))
                price = float(opening[d, j])
                order = (price, 'open') if (confirmed and positive(float(close[p, j])) and
                                             close[p, j] <= stop and 0 < price < stop) else None
            else:
                order = trigger(float(opening[d, j]), float(low[d, j]), float(low[signal, j]))
            if order is not None:
                orders.append((j, stop, *order))
        orders.sort(key=lambda item: item[-1] != 'open')
        marks = {j: float(opening[d, j]) if positive(float(opening[d, j])) else q.mark for j, q in pos.items()}
        entry_stops = []
        for j, stop, price, phase in orders:
            touched = stage == 'aud7' and high[d, j] >= stop
            if touched and phase == 'intraday':
                counts['stop_first_cancel'] += 1
                continue
            gross = fsum(q.shares*marks[q.j] for q in pos.values())
            equity = nav+cash-gross
            if equity <= 0:
                counts['capital_rejected'] += 1
                continue
            risk_unit = stop-price + price*sell + stop*buy
            amount = min(notional_room(min(recipe.queue.trial_weight, rules.max_position), equity, 0., sell),
                         notional_room(GROSS, equity, gross, sell), price*rules.risk*equity/risk_unit)
            if amount <= recipe.queue.min_order_equity_frac*equity:
                counts['capital_rejected'] += 1
                continue
            qty = amount/price
            assert stop > price and qty*risk_unit <= rules.risk*equity+1e-10
            assert (gross+amount)/(equity-amount*sell) <= GROSS+1e-10
            assert low[d, j] <= price <= high[d, j]
            assert signal < d <= last
            audit.entry(str(codes[j]), d, phase, previous_close=True)
            entry = record('entry', j, d, price, qty)
            entry.update(weight=amount/(equity-amount*sell), phase=phase)
            cash += amount*(1-sell)
            q = pos[j] = Short(j, d, signal, price, stop, qty, qty, amount*(1-sell), price, events=[entry])
            marks[j] = price
            filled += 1
            counts[phase] += 1
            monthly[days[d][:7]]['fills'] += 1
            if touched:
                entry_stops.append(q)
        holdings_peak = max(holdings_peak, len(pos))
        for q in entry_stops:
            cover(q, d, q.stop, 'entry_day_stop', phase='intraday')

        for q in list(pos.values()):
            price = float(close[d, q.j])
            if positive(price):
                q.mark = price
                if price > q.stop and q.stop_day is None:
                    q.stop_day = d
        gross = fsum(q.shares*q.mark for q in pos.values())
        equity = (1. if standalone else baseline[k])+cash-gross
        exposures.append(gross/equity if equity > 0 else float('inf'))
        if d == last:
            for q in list(pos.values()):
                reason = 'end' if positive(float(close[d, q.j])) else 'unfillable'
                cover(q, d, q.mark, reason, phase='close')
            gross = 0.
        contribution.append(cash-gross)
        assert filled <= long_count//4 and len(pos) <= SLOTS
    audit.validate()

    for t in trades:
        opened, *covers = t['executions']
        qty, price = opened['shares'], opened['price']
        assert isclose(qty, fsum(e['shares'] for e in covers), abs_tol=1e-10)
        received = qty*price*(1-sell)
        paid = fsum(e['shares']*e['price']*(1+buy) for e in covers)
        assert isclose(received-paid-t['borrow'], t['pnl'], abs_tol=1e-10)
        assert 0 <= t['days'] <= MAX_AGE and dates[0] <= t['signal_day'] < t['entry'] <= t['exit'] <= dates[-1]
    assert isclose(fsum(t['pnl'] for t in trades), contribution[-1], abs_tol=1e-9)
    assert all(decision.known.key < decision.fill.key for decision in audit.decisions)
    month_end, prior = dict(zip((day[:7] for day in dates), contribution, strict=True)), 0.
    for month, value in month_end.items():
        monthly[month]['pnl'] = value-prior
        prior = value
    return dict(pnl=contribution[-1], contribution=contribution, gross_peak=max(exposures),
                holdings_peak=holdings_peak, longest=max((t['days'] for t in trades), default=0),
                count=filled, long_count=len(tape['trades']), monthly=dict(monthly),
                fee_borrow=fsum(t['borrow'] for t in trades), trades=trades, actions=dict(counts),
                timing_decisions=len(audit.decisions))
