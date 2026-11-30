"""Replay short cash and holdings alongside frozen, priority long fills."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from math import fsum, isclose, isfinite

from studies.martin_luk.flow.rounds.E2E1.run import SALE_REASONS
from studies.trader_replication.execution import notional_room

CAPS = {'S-25': .25, 'S-25g': .25, 'S-40': .40}
RISK = .005
MAX_SHORTS = 3
MAX_SHORT_NEW = 2
MAX_TOTAL = 15
MAX_LONG_NEW = 5


def valid(price):
    return isfinite(price) and price > 0


def marked(panel, d, j, phase, fallback):
    price = float(panel[phase][d, j])
    return price if valid(price) else fallback


def long_marks(ledger, panel, context, settings):
    """Reconstruct the long side at each open and close, in fill order."""
    fills = defaultdict(list)
    for trade in ledger['trades']:
        assert trade['side'] == 1
        j = context['ci'][trade['code']]
        for fill in trade['executions']:
            action = fill['action']
            if action != 'end':
                assert action in SALE_REASONS | {'entry', 'add', 'gap_stop', 'margin_call'}, fill
                fills[fill['time'], action == 'entry'].append((j, fill))
    held, last_close = {}, {}
    equity = 1.
    total_margin = 0.
    for day, expected, gate in zip(ledger['curve']['days'], ledger['curve']['equity'], ledger['gate'], strict=True):
        d = context['di'][day]
        prev_gross = fsum(size * last_close[j] for j, size in held.items())
        margin = settings['margin_rate'] / 252 * max(0., prev_gross - equity)
        total_margin += margin
        cash = equity - prev_gross - margin
        at_open = {j: marked(panel, d, j, 'open', last_close[j]) for j in held}
        for close_phase in (False, True):
            for j, fill in fills[day, close_phase]:
                action, price, quantity = (fill[k] for k in ('action', 'price', 'shares'))
                buy = action in ('entry', 'add')
                assert price == float(panel['close' if close_phase else 'open'][d, j])
                cost = settings['buy_cost' if buy else 'sell_cost']
                cash += quantity * price * (-1-cost if buy else 1-cost)
                shares = held.get(j, 0.) + (quantity if buy else -quantity)
                assert shares >= -1e-10
                if shares > 1e-12:
                    held[j] = shares
                else:
                    held.pop(j, None)
                if buy:
                    last_close.setdefault(j, price)
            if not close_phase:
                opening = {j: size * at_open[j] for j, size in held.items()}
                open_equity = cash + fsum(opening.values())
        closing = {}
        for j, size in held.items():
            last_close[j] = marked(panel, d, j, 'close', last_close[j])
            closing[j] = size * last_close[j]
        assert isclose(cash + fsum(closing.values()), expected, abs_tol=1e-9), day
        assert isclose(fsum(closing.values()) / expected, gate['gross_close'], abs_tol=1e-9), day
        days_max = gate['max_new']
        assert len(fills[day, True]) == gate['entries'] <= days_max
        yield d, opening, open_equity, closing, expected, days_max
        equity = expected
    assert isclose(total_margin, ledger['margin'], abs_tol=1e-10)


@dataclass
class Short:
    d: int
    j: int
    fill: float
    stop: float
    initial: float
    risk_per_share: float
    shares: float
    cash: float
    last_close: float
    fills: list = field(default_factory=list)
    stop_day: int | None = None

    def cover(self, d, shares, price, action, cost):
        self.cash -= shares * price * (1 + cost)
        self.shares -= shares
        self.fills.append(dict(d=d, shares=shares, price=price, action=action))

    def trade(self, days, code):
        assert self.shares == 0.
        end = self.fills[-1]
        ret = self.cash / (self.initial * self.fill)
        events = [dict(time=days[e['d']], shares=e['shares'], price=e['price'], action=e['action'])
                  for e in self.fills]
        if end['action'] == 'short_close_stop':
            events[-1]['signal_day'] = days[self.stop_day]
        return dict(code=code, side=-1, kind='daily_rally_short', channel='S', entry=days[self.d],
                    signal_day=days[self.d-1], exit=days[end['d']], days=end['d']-self.d, fill=self.fill,
                    stop=self.stop, risk_pct=(self.stop-self.fill)/self.fill, pnl=self.cash, ret=ret,
                    ret_invested=ret, r=self.cash/(self.initial*self.risk_per_share),
                    why=end['action'], executions=events)


def short_room(long_count, long_new, held):
    """Reserve today's and tomorrow's long orders through the scheduled covers."""
    return max(0, min(MAX_SHORTS - held, MAX_TOTAL-long_count-long_new-MAX_LONG_NEW-held))


def replay(arm, panel, context, long_days, orders, settings):
    """Keep long executions fixed and accrue short P&L against combined equity."""
    cap = CAPS[arm]
    buy, sell, borrow = (settings[k] for k in ('buy_cost', 'sell_cost', 'borrow_rate'))
    leverage = settings['max_gross']
    days, codes = context['days'], context['codes']
    positions, trades, curve, audit = {}, [], [], []
    realized = 0.
    prior_pnl = 0.
    for d, at_open, open_equity, at_close, close_equity, max_long_new in long_days:
        opening = {}
        for j, q in list(positions.items()):
            q.cash -= q.shares * q.last_close * borrow / 252
            price = float(panel['open'][d, j])
            if valid(price):
                age = d-q.d
                if q.stop_day is not None or age >= 2:
                    q.cover(d, q.shares, price, 'short_close_stop' if q.stop_day is not None else 'short_time_open', buy)
                    realized += q.cash
                    trades.append(q.trade(days, codes[j]))
                    del positions[j]
                    continue
                if age == 1:
                    q.cover(d, q.initial/2, price, 'short_half_open', buy)
            opening[j] = q.shares * (price if valid(price) else q.last_close)

        reasons = Counter()
        accepted = []
        long_gross = fsum(at_open.values())
        limit = short_room(len(at_open), max_long_new, len(positions))
        for j, stop in orders.get(d, ()):
            price = float(panel['open'][d, j])
            if not valid(price):
                reasons['missing_open'] += 1
                continue
            if price >= stop:
                reasons['open_at_or_above_stop'] += 1
                continue
            if j in positions or j in at_open:
                reasons['same_symbol'] += 1
                continue
            if len(accepted) >= MAX_SHORT_NEW:
                reasons['daily_limit'] += 1
                continue
            if len(accepted) >= limit:
                reasons['short_slots' if len(positions) >= MAX_SHORTS else 'long_reserve'] += 1
                continue
            short_gross = fsum(opening.values())
            equity = open_equity + realized + fsum(q.cash for q in positions.values()) - short_gross
            unit = stop * (1 + buy) - price * (1 - sell)
            amount = min(RISK * equity * price / unit, notional_room(.30, equity, 0., sell),
                         notional_room(cap, equity, short_gross, sell),
                         notional_room(leverage, equity, long_gross + short_gross, sell))
            if amount <= 1e-12:
                reasons['gross_limit'] += 1
                continue
            size = amount / price
            assert size * unit <= RISK * equity + 1e-10
            post = equity - amount * sell
            assert (short_gross + amount) / post <= cap + 1e-10
            assert (long_gross + short_gross + amount) / post <= leverage + 1e-10
            assert amount / post <= .30 + 1e-10
            positions[j] = Short(d, j, price, stop, size, unit, size, amount * (1-sell), price,
                                 [dict(d=d, shares=size, price=price, action='entry')])
            opening[j] = amount
            accepted.append(dict(code=codes[j], equity=equity, weight=amount/post, risk=size*unit/equity,
                                 gross=(short_gross+amount)/post, total_gross=(long_gross+short_gross+amount)/post))

        closing = {}
        for j, q in positions.items():
            price = float(panel['close'][d, j])
            if valid(price):
                q.last_close = price
                if price > q.stop and q.stop_day is None:
                    q.stop_day = d
            closing[j] = q.shares * q.last_close
        short_gross = fsum(closing.values())
        pnl = realized + fsum(q.cash for q in positions.values()) - short_gross
        equity = close_equity + pnl
        assert equity > 0, (days[d], equity)
        assert len(positions) <= MAX_SHORTS and len(accepted) <= MAX_SHORT_NEW
        overlap = len(at_close.keys() & closing.keys())
        audit.append(dict(day=days[d], accepted=accepted, rejects=dict(reasons), shorts=len(positions),
                          long_open=len(at_open), long_close=len(at_close), max_long_new=max_long_new,
                          count=len(at_close)+len(positions), open_count=len(at_open)+len(positions),
                          overlap=overlap, short_gross=short_gross/equity,
                          gross=(short_gross+fsum(at_close.values()))/equity, short_pnl=pnl-prior_pnl,
                          single_peak=max((*at_close.values(), *closing.values()), default=0.)/equity))
        curve.append(equity)
        prior_pnl = pnl

    end_fee = 0.
    for j, q in positions.items():
        end_fee += q.shares * q.last_close * buy
        q.cover(d, q.shares, q.last_close, 'end', buy)
        trades.append(q.trade(days, codes[j]))
    assert isclose(fsum(t['pnl'] for t in trades) + end_fee, prior_pnl, abs_tol=1e-9)
    return trades, curve, audit, end_fee
