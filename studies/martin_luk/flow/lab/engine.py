"""Native daily-bar execution for the frozen K-pre and E8-c accounts."""
from collections import ChainMap, Counter, deque
from dataclasses import dataclass, replace
from math import isfinite
from typing import Callable

import numpy as np

from studies.martin_luk.flow.rounds.E2E1.signals import Features
from studies.martin_luk.flow.rounds.E2E2.diagnose import feedback
from studies.martin_luk.flow.rounds.E2E5.signals import Drawdown, DRAWDOWN_EXIT
from studies.martin_luk.wf05_engine import Rules as WorkflowRules
from studies.trader_replication import allocation
from studies.trader_replication.execution import notional_room
from studies.trader_replication.system import DailyProof, Pos, Rules, daily_atr, daily_proof_plan

from .cache import prior_liquidity
from .cooldown import Cooldown
from .feedback_gate import GROSS_CAPS, RISK_CAPS, FeedbackGate
from .reentry import CHANNEL as REENTRY_CHANNEL, ReentryState

ENTRY_STOP = 'entry_day_prior_low'
HALF_EXITS = {'ema9': 'ema9_half_trim', DRAWDOWN_EXIT: 'top_drawdown_half_trim'}
SALE_REASONS = {'weak_close', 'signal_low', 'ema9', 'ema21', 'stale',
                'climax_trim', 'extension_trim', DRAWDOWN_EXIT, *HALF_EXITS.values()}


@dataclass(frozen=True)
class GateHook:
    mode: str = 'R-idx'
    gross_caps: tuple = (2.8, 1.8, 1.)
    daily_caps: tuple = (5, 5, 2)
    deep_red_breadth: float = .30
    customize: Callable | None = None
    feedback_mode: str | None = None
    breadth_mode: str | None = None
    cooldown: bool = False


class GateSession:
    def __init__(self, hook, days, below, breadth, retreat=None):
        self.hook, self.days = hook, days
        self.below, self.breadth = below, breadth
        self.processed = 0
        self.recent = deque(maxlen=10)
        self.trace = {}
        self.feedback_gate = FeedbackGate(hook.feedback_mode) if hook.feedback_mode else None
        self.retreat = retreat

    def start(self, d, trades, rules, prior_equity=1.):
        cutoff = self.days[d-1]
        closed = []
        for trade in trades[self.processed:]:
            assert trade['exit'] <= cutoff
            if trade['side'] == 1 and trade['why'] != 'end':
                self.recent.append(trade['pnl'])
                closed.append(trade)
        self.processed = len(trades)
        status, wins, pnl = feedback(self.recent)
        flags = [values[d-1] for values in self.below.values()]
        assert all(isfinite(v) for v in flags), cutoff
        below = sum(map(int, flags))
        cap, count = rules.max_gross, rules.max_new_all
        hook = self.hook
        if hook.mode in ('R-idx', 'R-both', 'DR1'):
            cap = min(cap, hook.gross_caps[below])
            count = min(count, hook.daily_caps[below])
        if hook.mode in ('R-fb', 'R-both') and status not in ('正常', '未满十笔'):
            cap = min(cap, 1.)
            count = min(count, rules.max_new_all // 2)
        item = dict(day=self.days[d], cutoff=cutoff, index_below=below, feedback=status,
                    recent_trades=len(self.recent), wins=wins, feedback_pnl=pnl)
        if hook.mode == 'DR1':
            width = float(self.breadth[d-1])
            light = 'red' if below == 2 and width < .40 else 'green' if below == 0 and width >= .60 else 'yellow'
            deep_red = below == 2 and width < hook.deep_red_breadth
            item.update(breadth=width, light=light, deep_red=deep_red)
            if deep_red:
                count = 0
        if hook.customize is not None:
            cap, count = hook.customize(item, cap, count)
        risk = rules.risk
        if self.feedback_gate is not None:
            item.update(self.feedback_gate.update(closed, prior_equity))
            tier = self.feedback_gate.tier
            item.update(index_gross=cap, feedback_equity=prior_equity)
            if hook.feedback_mode != 'FB-RK':
                cap = min(cap, GROSS_CAPS[tier])
            risk = min(risk, RISK_CAPS[tier])
            item['feedback_risk'] = risk
        if hook.breadth_mode is not None:
            active = bool(self.retreat[d-1]) and (hook.breadth_mode != 'BR-b' or below == 0)
            item.update(breadth_active=active, breadth_retreat=bool(self.retreat[d-1]))
            if active:
                count //= 2
                cap = min(cap, 1.8)
                if rules.max_gross == 1.:
                    risk = min(risk, .0035)
            item['breadth_risk'] = risk
        item.update(max_gross=cap, max_new=count, tight=cap < rules.max_gross or count < rules.max_new_all)
        self.trace[d] = item
        return replace(rules, max_gross=cap, max_new_long=count, max_new_all=count, risk=risk)

    def audit(self, ledger, track, rules, day_index):
        days = ledger['curve']['days']
        assert len(days) == len(self.trace) == len(track['gross']) == len(track['new'])
        for day, gross, count in zip(days, track['gross'], track['new'], strict=True):
            item = self.trace[day_index[day]]
            assert count <= item['max_new']
            item.update(gross_close=float(gross), entries=count)
        closed = [t for t in ledger['trades'] if t['side'] == 1 and t['why'] != 'end']
        for item in self.trace.values():
            recent = [t['pnl'] for t in closed if t['exit'] < item['day']][-10:]
            assert feedback(recent) == (item['feedback'], item['wins'], item['feedback_pnl'])
        if self.feedback_gate is not None:
            by_exit = {}
            for trade in closed:
                by_exit.setdefault(trade['exit'], []).append(trade)
            expected = FeedbackGate(self.hook.feedback_mode)
            equity = 1.
            for day, ending in zip(days, ledger['curve']['equity'], strict=True):
                d = day_index[day]
                item = self.trace[d]
                cutoff = self.days[d-1]
                assert item['cutoff'] == cutoff and item['feedback_equity'] == equity
                fields = expected.update(by_exit.get(cutoff, ()), equity)
                assert all(item[key] == value for key, value in fields.items())
                assert item['feedback_risk'] == min(rules.risk, RISK_CAPS[expected.tier])
                limit = item['index_gross']
                if self.hook.feedback_mode != 'FB-RK':
                    limit = min(limit, GROSS_CAPS[expected.tier])
                assert item['max_gross'] == (min(limit, 1.8) if item.get('breadth_active') else limit)
                equity = ending
        if self.hook.breadth_mode is not None:
            for d, item in self.trace.items():
                below = sum(int(values[d-1]) for values in self.below.values())
                active = bool(self.retreat[d-1]) and (self.hook.breadth_mode != 'BR-b' or not below)
                count = min(rules.max_new_all, self.hook.daily_caps[below])
                cap = min(rules.max_gross, self.hook.gross_caps[below])
                risk = min(rules.risk, RISK_CAPS[item['feedback_tier']]) if self.feedback_gate else rules.risk
                if self.feedback_gate:
                    cap = min(cap, GROSS_CAPS[item['feedback_tier']])
                assert item['cutoff'] == self.days[d-1] and item['breadth_active'] == active
                assert item['max_new'] == (count // 2 if active else count)
                assert item['max_gross'] == (min(cap, 1.8) if active else cap)
                assert item['breadth_risk'] == (min(risk, .0035) if active and rules.max_gross == 1. else risk)
        for attempt in track['entry_attempts']:
            if attempt['reason'] == 'filled':
                equity, amount = attempt['equity'], attempt['amount']
                gross = (attempt['gross'] + amount) / (equity - amount*rules.buy_cost)
                item = self.trace[day_index[attempt['day']]]
                assert gross <= item['max_gross'] + 1e-9
                if self.feedback_gate is not None or self.hook.breadth_mode is not None or 'ps1_state' in item:
                    fill, stop = attempt['price'], attempt['stop']
                    buy, sell = (rules.buy_cost, rules.sell_cost) if attempt['side'] > 0 else (
                        rules.sell_cost, rules.buy_cost)
                    risk = amount / fill * (abs(fill-stop) + fill*buy + stop*sell)
                    limit = item.get('ps1_risk', item.get('breadth_risk', item.get('feedback_risk')))
                    assert risk <= limit*equity + 1e-10
                if 'ps1_state' in item:
                    assert attempt['open_before'] < item['ps1_max_open']
        for trade in ledger['trades']:
            for event in trade['executions']:
                if event['action'] == 'add':
                    assert event['gross_after'] <= self.trace[day_index[event['time']]]['max_gross'] + 1e-9


@dataclass(frozen=True)
class UniverseHook:
    liquidity_floor: float = 0.
    ep: bool = False
    short_orders: Callable | None = None

    def build(self, panel, features, region, market, sessions, limits, *, reentry_screens=None):
        pending, completed, ep = {}, {}, {}
        high, low, close = (panel[k] for k in ('high', 'low', 'close'))
        for d in sessions:
            p = d-1
            f = features.eligible(panel, region, market, d, limits)
            watch = f['watch']
            if self.liquidity_floor:
                watch = watch & prior_liquidity(panel['turnover'], d, self.liquidity_floor)
            structure = (low[p] > 0) & (high[p] > low[p])
            prior = watch & f['near'] & f['shape'] & structure
            pending[d] = {int(j): 'A' for j in np.flatnonzero(prior)}
            if reentry_screens is not None:
                reentry_screens[d] = dict(watch=watch, shape=f['shape'], structure=structure,
                                          near_outside=np.isfinite(f['extension']) & ~f['near'])
            completed[d] = {int(j): channel for channel, mask in (('A', watch & f['a']), ('B', watch & f['ep']))
                            for j in np.flatnonzero(mask)}
            if self.ep:
                ep[d+1] = {}
                for j in map(int, np.flatnonzero(watch & f['ep'])):
                    price = float(close[d, j])
                    stop = min(float(low[d, j]), price - 1.5 * float(features.atr[d-1, j]))
                    if 0 < stop < price:
                        ep[d+1][j] = price, stop
        for d, terms in ep.items():
            if d in pending:
                pending[d].update(dict.fromkeys(terms, 'B'))
        return pending, completed, ep


@dataclass(frozen=True)
class RankerHook:
    mode: str = 'score'

    def order(self, names, d, scores, codes, competing):
        if competing and self.mode == 'score':
            return sorted(names, key=lambda j: (-scores[d, j] if isfinite(scores[d, j]) else float('inf'),
                                                str(codes[j])))
        return sorted(names, key=lambda j: str(codes[j]))


@dataclass(frozen=True)
class Order:
    j: int
    fill: float
    stop: float
    phase: str
    signal: int
    channel: str
    side: int = 1

    @property
    def kind(self):
        return 'daily_signal_open' if self.side > 0 else 'daily_timed_short'


@dataclass(frozen=True)
class EntryQueueHook:
    mode: str = 'funded_prefix'
    trial_weight: float = .15
    risk: float = .005
    min_order_equity_frac: float = .001
    open_then_intraday: bool = True
    gap_adr: float | None = None
    entry_day_stop: bool = False

    def reserve(self, d, panel, book, ep, ranked, pos, equity, gross, rules, mask, blocked=frozenset()):
        names = [j for j in book[d] if j not in pos and j not in blocked and (mask is None or not mask[d, j])]
        room = max(0, min(rules.max_new_all, rules.max_open-len(pos)))
        names = ranked(names, d, len(names) > room)[:room]
        budget = max(0., notional_room(rules.max_gross, equity, gross, rules.buy_cost))
        reserved = {}
        for j in names:
            if self.mode != 'funded_prefix':
                reserved[j] = float('inf')
                continue
            trigger, stop = (ep[d][j] if book[d][j] == 'B' else
                             (float(panel['high'][d-1, j]), float(panel['low'][d-1, j])))
            width = (trigger-stop + trigger*rules.buy_cost + stop*rules.sell_cost) / trigger
            amount = min(notional_room(self.trial_weight, equity, 0., rules.buy_cost),
                         rules.risk * equity / width)
            if amount <= self.min_order_equity_frac * equity or amount > budget:
                break
            reserved[j] = amount
            budget -= amount
        return reserved

    def orders(self, d, panel, features, book, ep, ranked, pos, rules, mask, reserved, blocked=frozenset()):
        o, h, l, c = (panel[k] for k in ('open', 'high', 'low', 'close'))
        p = d-1
        if self.mode == 'next_open':
            proposed = {}
            for j, channel in book.get(p, {}).items():
                if j in blocked or (mask is not None and mask[p, j]):
                    continue
                stop = float(l[p, j])
                if channel == 'B':
                    stop = min(stop, float(c[p, j])-1.5*float(features.atr[p-1, j]))
                fill = float(o[d, j])
                if isfinite(fill) and 0 < stop < fill:
                    proposed[j] = Order(j, fill, stop, 'open', p, channel)
            room = min(rules.max_new_all, rules.max_open-len(pos))
            names = ranked(proposed, p, sum(j not in pos for j in proposed) > room)
            return [proposed[j] for j in names]

        proposed = []
        for j in reserved:
            op, pdh = float(o[d, j]), float(h[p, j])
            if not isfinite(op) or op <= 0:
                continue
            if self.gap_adr is not None and op > pdh * (1 + self.gap_adr * float(features.adr[p, j])):
                continue
            channel = book[d][j]
            if channel == 'B':
                _, stop = ep[d][j]
                if op > stop:
                    proposed.append(Order(j, op, stop, 'open', p, channel))
            elif op > pdh or h[d, j] > pdh:
                signal = p if channel == REENTRY_CHANNEL else d
                proposed.append(Order(j, max(op, pdh), float(l[p, j]), 'open' if op > pdh else 'intraday',
                                      signal, channel))
        return sorted(proposed, key=lambda order: order.phase != 'open') if self.open_then_intraday else proposed


@dataclass(frozen=True)
class ReentryQueue(EntryQueueHook):
    max_stop_hold: int | None = 3


@dataclass(frozen=True)
class ManagerHook:
    weak_close: str = 'C-50'
    weak_threshold: float | None = None
    ema_switch_r: float = 2.
    confirm_r: float = 1.
    stale_days: int = 5
    drawdown_defence: bool = True
    trim_r: float = 3.
    trim_fraction: float = .15
    climax_volume: float = 3.
    extension_adr: float = 3.
    proof_targets: tuple = (.25,)
    allow_entry_day_proof: bool = False
    freeze_proof_stop: bool = True

    def overnight_stop(self, q, entry_low, *, opening_day=None):
        return float(entry_low)

    def proof_r(self, stage):
        return stage

    def ema_exit(self, q, price, fast, slow, defending):
        line, label = ((fast, DRAWDOWN_EXIT) if defending else (slow, 'ema21')) if q.daily_exit_ema21 else (fast, 'ema9')
        return (label, 1.) if price < line else None

    def decision(self, q, d, panel, features, defending, prior_entry):
        j = q.j
        price, fast, slow = (float(panel[k][d, j]) for k in ('close', 'e9', 'e21'))
        if q.d0 == d and prior_entry:
            threshold = self.weak_threshold
            if threshold is None:
                threshold = .60 if self.weak_close == 'K-pre' else .50
            if (self.weak_close != 'off' and not features.cloc[d, j] >= threshold
                    and (self.weak_close != 'C-uw' or price < q.fill)):
                return 'weak_close', 1.
            return None
        stop = self.overnight_stop(q, panel['low'][q.d0, j]) if prior_entry else q.stop0
        gain = (price-q.fill)/(q.fill-q.stop0)
        q.daily_exit_ema21 |= gain >= self.ema_switch_r
        q.ema_stop_confirmed |= gain >= self.confirm_r and price > fast
        if price < stop:
            return 'signal_low', 1.
        ema = self.ema_exit(q, price, fast, slow, defending)
        if ema is not None:
            return ema
        if d-q.d0 >= self.stale_days and not q.ema_stop_confirmed and price <= q.fill:
            return 'stale', 1.
        if gain >= self.trim_r:
            if (not q.sig2_trimmed and panel['volume'][d, j] >= self.climax_volume * features.v20[d-1, j]
                    and panel['high'][d, j] > features.high20[d-1, j] and features.cloc[d, j] <= .4):
                q.sig2_trimmed = True
                return 'climax_trim', self.trim_fraction
            if not q.sig_trimmed and price >= fast*(1 + self.extension_adr * features.adr[d, j]):
                q.sig_trimmed = True
                return 'extension_trim', self.trim_fraction
        return None


class ScaledDrawdown(Drawdown):
    """Preserve the E2E8 leverage-scaled T-D condition."""

    def __init__(self, days, leverage):
        super().__init__(days)
        scale = leverage / 2.8
        self.drawdown = .15 * scale
        self.trailing = .50 * scale

    def close(self, curve):
        fixed, drawdown, trailing = super().close(curve)
        if self.drawdown == .15:
            return fixed
        reference = self.references[len(curve)-1]
        return bool(trailing is not None and curve[-1] <= (1-self.drawdown)*self.peak
                    and curve[-2] >= (1+self.trailing)*curve[reference])


def simulate(panel, features, book, ep, context, below, breadth, scores, mask, rules, period, *,
             gate_hook, universe, ranker, queue, manager, audit, retreat=None, regime=None, reentry_screens=None):
    """Settle account events in session order and expose the causal trace."""
    rules = WorkflowRules(**vars(rules))
    days, codes = context['days'], context['codes']
    first, last = map(context['di'].__getitem__, period)
    o, h, l, c = (panel[k] for k in ('open', 'high', 'low', 'close'))
    gate = GateSession(gate_hook, days, below, breadth, retreat)
    cooldown = Cooldown() if gate_hook.cooldown else None
    defence = ScaledDrawdown(days[context['di'].get('2024-01-02', first):], rules.max_gross)
    proof = DailyProof(targets=manager.proof_targets, risk_fraction=None, freeze_stop=manager.freeze_proof_stop)
    prior_entry = queue.mode != 'next_open'
    reentry = ReentryState(queue.max_stop_hold) if reentry_screens is not None else None
    reentry_signals, reentry_trace = {}, []
    cash, margin = 1., 0.
    positions, trades, curve, sales, adds = {}, [], [], [], []
    attempts, new, holdings, exposure, active_days = [], [], [], [], []
    supplied = {}
    margin_pending = False
    buy, sell = rules.buy_cost, rules.sell_cost
    audit.start()

    def mark(j, d):
        while d > 0 and np.isnan(c[d, j]):
            d -= 1
        return float(c[d, j])

    def at_open(j, d):
        price = float(o[d, j])
        return price if np.isfinite(price) and price > 0 else mark(j, d-1)

    def marked(d, price, *, absolute=False):
        return sum((1 if absolute else q.side) * q.size * price(q.j, d) for q in positions.values())

    def opening_gross(d):
        return sum(q.size * at_open(q.j, d) for q in positions.values())

    def stop_for(q, d, *, at_open=False):
        if q.side < 0:
            return q.stop
        if not prior_entry:
            return -np.inf
        if d > q.d0:
            return manager.overnight_stop(q, l[q.d0, q.j], opening_day=d if at_open else None)
        return q.stop0 if queue.entry_day_stop else -np.inf

    def sell_part(q, size, price, d, why, phase='close', known=None, known_day=None):
        nonlocal cash
        if why != 'end':
            if why in ('stop', 'gap_stop', 'stop_day0'):
                audit.stop(str(codes[q.j]), d, q.d0, q.entry_phase, False)
            action = 'exit' if size >= q.size else 'reduce'
            audit.record(str(codes[q.j]), action, d, phase, known or phase, known_day=known_day)
        price = float(price)
        size = min(size, q.size)
        if size <= 0:
            return
        state = None
        if why == 'end':
            state = dict(stop=float(q.stop), shares=float(q.size), shares0=float(q.size0), trims=q.trims,
                         armed=bool(q.armed), trail=rules.trail, stop_ema_only=rules.stop_ema_only,
                         next_trim=None, trim_frac=rules.trim_frac, next_add=None, day_trim_pending=False,
                         trim_day=rules.trim_day, trim_day_frac=rules.trim_day_frac, trim_day_profit=rules.trim_day_profit,
                         sig2_done=q.sig2_trimmed, max_days=rules.max_days if q.side > 0 else rules.short_max_days or rules.max_days,
                         short_trim_day_pending=False, short_trim_day=rules.short_trim_day,
                         short_trim_day_frac=rules.short_trim_day_frac, trim_signal='',
                         trim_signal_frac=rules.trim_signal_frac or rules.trim_frac, breakeven=None,
                         next_target=None, target_name='')
        flow = size * price * (1-sell) if q.side > 0 else -size * price * (1+buy)
        cash += flow
        q.cash += flow
        q.size -= size
        event = dict(time=days[d], action=why, price=price, shares=float(size))
        if why == 'margin_call':
            event['why'] = why
        if known_day is not None:
            event['signal_day'] = days[known_day]
        q.executions.append(event)
        if q.size <= 1e-12 * q.size0:
            positions.pop(q.j, None)
            risk = q.size0 * (q.risk_unit or abs(q.fill - q.stop0))
            gross0 = q.size0 * q.fill
            signal, channel = supplied[q.d0, q.j]
            trade = dict(code=str(codes[q.j]), side=q.side, kind=q.kind, entry=days[q.d0], exit=days[d],
                         days=d-q.d0, fill=q.fill, stop=q.stop0, risk_pct=abs(q.fill-q.stop0)/q.fill,
                         pnl=q.cash, r=q.cash/risk if risk > 0 else 0., ret=q.cash/gross0,
                         ret_invested=q.cash/q.invested, why=why, add_tries=q.adds,
                         executions=q.executions, signal_day=days[signal], channel=channel)
            if state is not None:
                trade['state'] = state
            trades.append(trade)
            if reentry is not None and why != 'end':
                reentry.close(panel, q.j, q.d0, d, q.side, why)

    def cover_margin(d):
        nonlocal margin_pending

        def excess():
            return opening_gross(d) - rules.max_gross * (cash + marked(d, at_open))

        if not positions or excess() <= 1e-12:
            margin_pending = False
            return
        available = [q for q in positions.values() if np.isfinite(o[d, q.j]) and o[d, q.j] > 0]
        def weakness(q):
            return (q.side * (float(o[d, q.j])-(q.avg or q.fill)) /
                    (q.risk_unit or abs(q.fill-q.stop0)), str(codes[q.j]))
        for q in sorted(available, key=weakness):
            amount = excess()
            if amount <= 1e-12:
                break
            fee = sell if q.side > 0 else buy
            sell_part(q, amount / (1-rules.max_gross*fee) / float(o[d, q.j]), o[d, q.j], d, 'margin_call', 'open')
        if not positions or excess() <= 1e-12:
            margin_pending = False

    def fill_adds(d, day_rules):
        nonlocal cash
        for q, signal, ema_floor, frozen_stop in sorted(adds, key=lambda e: (e[0].d0, str(codes[e[0].j]))):
            price = float(o[d, q.j])
            if positions.get(q.j) is not q or margin_pending or not isfinite(price) or price <= 0:
                continue
            equity = cash + marked(d, at_open)
            _, plan = daily_proof_plan(q, price, equity, opening_gross(d), ema_floor, day_rules, proof, frozen_stop)
            if plan is None:
                continue
            amount = min(plan['shares'] * price, notional_room(rules.max_position, equity, q.size*price, buy),
                         notional_room(day_rules.max_gross, equity, opening_gross(d), buy))
            if not amount > .001 * equity:
                raise AssertionError('Sizing and booking disagree on daily proof add')
            audit.record(str(codes[q.j]), 'add', d, 'open', 'close', known_day=signal)
            flow = -amount * (1+buy)
            cash += flow
            q.cash += flow
            q.avg = ((q.avg or q.fill)*q.size+amount)/(q.size+amount/price)
            q.size += amount/price
            q.invested += amount
            q.sig_adds += 1
            q.stop = max(q.stop, plan['stop'])
            shares = float(amount/price)
            after = plan['equity_before']-shares*price*buy
            event = dict(time=days[d], action='add', price=price, shares=shares)
            event.update({k: float(v) for k, v in plan.items() if k != 'shares'})
            event.update(proof_day=days[signal], stage=q.sig_adds, ema_floor=ema_floor, equity_after=float(after),
                         weight_after=float(q.size*price/after), gross_after=float(opening_gross(d)/after),
                         risk_budget=None, risk_at_stop=float(-(q.cash+q.size*q.stop*(1-sell))))
            q.executions.append(event)
        adds.clear()

    def enter(order, d, live_rules, reserved, filled):
        nonlocal cash
        j, fill, stop, side = order.j, order.fill, order.stop, order.side
        audit.entry(str(codes[j]), d, order.phase, previous_close=True)
        marks = [(q, q.fill if q.d0 == d else at_open(q.j, d)) for q in positions.values()]
        equity = cash + sum(q.side*q.size*price for q, price in marks)
        gross = sum(q.size*price for q, price in marks)
        attempt = dict(day=days[d], code=str(codes[j]), kind=order.kind, phase=order.phase, side=side,
                       equity=float(equity), gross=float(gross), price=fill, stop=stop)
        attempts.append(attempt)
        reason = allocation.daily_reason(live_rules, side, order.kind, {}, filled[1], sum(filled.values()), 0)
        if reason or live_rules.max_new_all == 0:
            attempt['reason'] = reason or 'daily_all'
            return
        if j in positions or allocation.slots_full(live_rules.max_open, positions) or margin_pending:
            attempt['reason'] = 'same_code' if j in positions else 'risk_or_gross'
            return
        width = abs(fill-stop)/fill
        cost, exit_cost = (buy, sell) if side > 0 else (sell, buy)
        fees = fill*cost + stop*exit_cost
        cap_room = notional_room(min(queue.trial_weight, rules.max_position), equity, 0, cost)
        gross_room = notional_room(live_rules.max_gross, equity, gross, cost)
        risk_room = live_rules.risk*equity/(width + fees/fill)
        amount = min(cap_room, gross_room, risk_room, reserved.get(j, float('inf')))
        attempt.update(equity=equity, gross=gross, amount=amount if amount > queue.min_order_equity_frac*equity else 0.)
        if amount <= queue.min_order_equity_frac*equity:
            attempt['reason'] = 'risk_or_gross'
            return
        size = amount/fill
        flow = -amount*(1+buy) if side > 0 else amount*(1-sell)
        cash += flow
        q = Pos(j, side, order.kind, d, fill, stop, stop, size, size, cash=flow, invested=amount,
                management=rules, cap=rules.max_position, entry_phase=order.phase)
        q.executions.append(dict(time=days[d], action='entry', price=float(fill), shares=float(size)))
        positions[j] = q
        if reentry is not None:
            reentry.stopped.pop(j, None)
        filled[side] += 1
        supplied[d, j] = order.signal, order.channel
        attempt['reason'] = 'filled'
        if regime is not None:
            attempt['open_before'] = len(positions) - 1

    def ranked(names, d, competing):
        return ranker.order(names, d, scores, codes, competing)

    for d in range(first, last+1):
        live = gate.start(d, trades, rules, curve[-1] if curve else 1.)
        if regime is not None:
            live, signal = regime.start(d, live, positions, c[d-1])
            gate.trace[d].update(signal, max_gross=live.max_gross, max_new=live.max_new_all,
                                 tight=(live.max_gross < rules.max_gross or live.max_new_all < rules.max_new_all
                                        or live.risk < rules.risk or live.max_open < rules.max_open))
        blocked = frozenset()
        if cooldown is not None:
            triggered = cooldown.start(d, trades, context['di'])
            gate.trace[d].update(cooldown_started=triggered, cooldown_active=sorted(cooldown.until))
            blocked = {context['ci'][code] for code in cooldown.until}
        day_book = book
        retries = {}
        if reentry_signals:
            key = d if prior_entry else d-1
            day_orders = dict(book.get(key, {}))
            for j, stopped in reentry_signals.items():
                screens = {name: bool(flags[j]) for name, flags in reentry_screens[d].items()}
                ordinary = j in day_orders
                masked = mask is not None and bool(mask[key, j])
                trace = dict(code=str(codes[j]), entry=days[stopped.entry], exit=days[stopped.exit],
                             signal=days[d-1], day=days[d], high=stopped.high, screens=screens,
                             ordinary=ordinary, masked=masked, cooldown=j in blocked,
                             reserved=False, submitted=False)
                reentry_trace.append(trace)
                if all(screens.values()) and not ordinary:
                    day_orders[j] = REENTRY_CHANNEL
                    retries[j] = trace
            day_book = ChainMap({key: day_orders}, book)
        reserved = (queue.reserve(d, panel, day_book, ep, ranked, positions, cash + marked(d-1, mark),
                                  marked(d-1, mark, absolute=True), live, mask, blocked) if prior_entry else {})
        for j in reserved.keys() & retries.keys():
            retries[j]['reserved'] = True
        equity = cash + marked(d-1, mark) if d > first else 1.
        longs = sum(q.size*mark(q.j, d-1) for q in positions.values() if q.side > 0)
        debit = rules.margin_rate / 252 * max(0., longs-equity)
        cash -= debit
        margin += debit
        for q in positions.values():
            if q.side < 0:
                debit = rules.borrow_rate / 252 * q.size * mark(q.j, d-1)
                cash -= debit
                q.cash -= debit
        if margin_pending:
            cover_margin(d)
        waiting, sales = sales, []
        for q, size, why, signal in waiting:
            if positions.get(q.j) is q:
                opening = o[d, q.j]
                if np.isfinite(opening) and opening > 0:
                    if why in HALF_EXITS.values():
                        size *= q.size
                    sell_part(q, min(size, q.size), opening, d, why, 'open', 'close', signal)
                else:
                    sales.append((q, size, why, signal))
        for q in list(positions.values()):
            opening = o[d, q.j]
            if np.isfinite(opening) and (opening-stop_for(q, d, at_open=True))*q.side <= 0:
                sell_part(q, q.size, opening, d, 'gap_stop', 'open', 'prior_close')
            elif q.side < 0 and np.isfinite(opening) and opening > 0:
                if d-q.d0 >= 2:
                    sell_part(q, q.size, opening, d, 'short_time_open', 'open', 'prior_close')
                elif d-q.d0 == 1:
                    sell_part(q, q.size0/2, opening, d, 'short_half_open', 'open', 'prior_close')
        if adds:
            fill_adds(d, live)

        filled = Counter()
        for order in queue.orders(d, panel, features, day_book, ep, ranked, positions, live, mask, reserved, blocked):
            if order.channel == REENTRY_CHANNEL:
                retries[order.j]['submitted'] = True
            enter(order, d, live, reserved, filled)
        if universe.short_orders is not None:
            for order in universe.short_orders(d, panel, positions):
                if order.j not in blocked:
                    enter(order, d, live, {}, filled)

        deferred = []
        for q in list(positions.values()):
            j = q.j
            if np.isnan(o[d, j]):
                continue
            stop = stop_for(q, d)
            worst = l[d, j] if q.side > 0 else h[d, j]
            if (worst-stop)*q.side <= 0:
                why = ENTRY_STOP if q.side > 0 and d == q.d0 else 'stop'
                sell_part(q, q.size, stop, d, why, 'intraday', 'prior_close')
            elif q.side > 0 and not any(sale[0] is q for sale in sales) and np.isfinite(c[d, j]) and c[d, j] > 0:
                deferred.append(q)

        curve.append(cash + marked(d, mark))
        defending = manager.drawdown_defence and defence.close(curve)
        if defending:
            active_days.append(days[d])
        for q in deferred:
            signal = manager.decision(q, d, panel, features, defending, prior_entry)
            if signal is not None:
                why, fraction = signal
                size = fraction if why in HALF_EXITS.values() else q.size*fraction
                sales.append((q, size, why, d))
            elif not defending and (d > q.d0 or manager.allow_entry_day_proof):
                j, stage = q.j, q.sig_adds+1
                if stage > len(proof.targets):
                    continue
                threshold = q.fill + manager.proof_r(stage)*(q.fill-q.stop0)
                if float(c[d, j]) >= threshold and c[d, j] > panel['e9'][d, j]:
                    atr = daily_atr(h, l, c, d, j)
                    if np.isfinite(atr):
                        ema_floor = float(panel['e9'][d, j] - .5*atr)
                        frozen = float(l[q.d0, j]) if prior_entry and q.d0 == d else float(q.stop0)
                        adds.append((q, d, ema_floor, frozen if proof.freeze_stop else None))

        gross = marked(d, mark, absolute=True)
        if rules.maintenance is not None and positions and gross*rules.maintenance > curve[-1]:
            margin_pending = True
        exposure.append(gross/curve[-1] if curve[-1] > 0 else float('inf'))
        holdings.append(len(positions))
        new.append(sum(filled.values()))
        if reentry is not None and d < last:
            reentry_signals = reentry.signal(panel, d)

    for q in list(positions.values()):
        sell_part(q, q.size, mark(q.j, last), last, 'end')
    audit.validate()
    track = dict(new=new, open=holdings, gross=exposure, margin=margin, entry_attempts=attempts, active_days=active_days)
    if reentry is not None:
        track['reentry'] = reentry_trace
    return dict(days=days[first:last+1], equity=[float(v) for v in curve]), trades, gate, track
