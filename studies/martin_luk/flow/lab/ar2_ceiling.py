"""Estimate first-half reach on a fixed seed-zero ledger before candidate replays."""
from collections import defaultdict
from dataclasses import replace
from math import isfinite
from statistics import fmean
from types import SimpleNamespace

from .ar2_hooks import BufferedManager
from .engine import DRAWDOWN_EXIT, notional_room
from .replay import account_rules


def half_windows(legs):
    halves = defaultdict(set)
    for leg in legs:
        first, middle = leg['first'], (leg['first'] + leg['peak']) // 2
        for d in range(first, middle + 1):
            halves[d, leg['code']].add(leg['key'])
    return halves


def positions_and_events(tape, context):
    days, di, ci = (context[k] for k in ('days', 'di', 'ci'))
    equity = dict(zip(tape['curve']['days'], tape['curve']['equity'], strict=True))
    events, fills = defaultdict(list), defaultdict(dict)
    for t in tape['trades']:
        j = ci[t['code']]
        fills[di[t['entry']]][j] = t
        for e in t['executions']:
            is_buy = e['action'] in ('entry', 'add')
            events[di[e['time']]].append((j, e['shares'] if is_buy else -e['shares']))
    positions = {}
    for item in tape['gate']:
        d = di[item['day']]
        yield d, item, positions, equity.get(days[d-1], 1.), fills[d]
        for j, qty in events[d]:
            shares = positions.get(j, 0.) + qty
            if shares > 1e-12:
                positions[j] = shares
            else:
                positions.pop(j, None)


def entry_opportunities(runner, level, base, recipes, tape, halves):
    panel, context = runner.panel, runner.context
    close, codes = panel['close'], context['codes']
    scores, mask = runner.scores(base), runner.mask
    pending, _, ep = runner.book(base.universe)
    books = {name: (runner.book(r.universe)[0], r) for name, r in recipes.items() if name != 'X-buf'}
    results = {name: dict(triggers=0, raw_inside=set(), possible=[]) for name in books}
    rules = account_rules(level, risk=base.queue.risk)

    def marked(j, d):
        while d and not isfinite(close[d, j]):
            d -= 1
        return float(close[d, j])

    def rank(names, day, competing):
        return base.ranker.order(names, day, scores, codes, competing)

    for d, gate, pos, equity, fills in positions_and_events(tape, context):
        live = replace(rules, max_gross=gate['max_gross'], max_new_all=gate['max_new'], max_new_long=gate['max_new'])
        gross = sum(qty*marked(j, d-1) for j, qty in pos.items())
        baseline = base.queue.reserve(d, panel, pending, ep, rank, pos, equity, gross, live, mask)
        original = {o.j for o in base.queue.orders(d, panel, runner.features, pending, ep,
                                                    rank, pos, live, mask, baseline)}
        room = max(0, min(live.max_new_all-len(fills), live.max_open-len(pos)-len(fills)))
        spent = sum(t['fill']*t['executions'][0]['shares'] for t in fills.values())
        budget = notional_room(live.max_gross, equity, gross, live.buy_cost) - spent
        for name, (book, recipe) in books.items():
            reserved = recipe.queue.reserve(d, panel, book, ep, rank, pos, equity, gross, live, mask)
            orders = recipe.queue.orders(d, panel, runner.features, book, ep, rank, pos, live, mask, reserved)
            result = results[name]
            remaining, slots = budget, room
            for o in orders:
                if o.j in original or o.j in fills:
                    continue
                code = str(codes[o.j])
                result['triggers'] += 1
                result['raw_inside'].update(halves[d, code])
                width = (o.fill-o.stop + o.fill*live.buy_cost + o.stop*live.sell_cost)/o.fill
                amount = min(reserved[o.j], live.risk*equity/width,
                             notional_room(recipe.queue.trial_weight, equity, 0., live.buy_cost))
                if slots and min(amount, remaining) > recipe.queue.min_order_equity_frac*equity:
                    remaining -= min(remaining, amount)
                    slots -= 1
                    end = float(close[d+5, o.j]) if d+5 < len(close) else None
                    net = (end/o.fill*(1-live.sell_cost)/(1+live.buy_cost)-1
                           if end is not None and isfinite(end) and end > 0 else None)
                    result['possible'].append((d, code, net))

    return results


def exit_opportunities(runner, base, tape):
    panel, context, features = runner.panel, runner.context, runner.features
    op, lo, close, fast = (panel[k] for k in ('open', 'low', 'close', 'e9'))
    defending = {g['day'] for g in tape['gate'] if g['day'] in tape['active_days']}
    days, di, ci = (context[k] for k in ('days', 'di', 'ci'))
    manager = BufferedManager(**vars(base.manager))
    out = []
    for trade in tape['trades']:
        if trade['why'] not in ('weak_close', 'ema9', DRAWDOWN_EXIT):
            continue
        event = trade['executions'][-1]
        signal, exit_d, d0 = di[event['signal_day']], di[trade['exit']], di[trade['entry']]
        j = ci[trade['code']]
        q = SimpleNamespace(j=j, d0=d0, fill=trade['fill'], stop0=trade['stop'],
                            sig_trimmed=False, sig2_trimmed=False)
        gain = (close[d0+1:signal, j]-q.fill)/(q.fill-q.stop0)
        q.daily_exit_ema21 = any(gain >= manager.ema_switch_r)
        q.ema_stop_confirmed = any((gain >= manager.confirm_r) & (close[d0+1:signal, j] > fast[d0+1:signal, j]))
        alternative = manager.decision(q, signal, panel, features, days[signal] in defending, True)
        if alternative and alternative[1] == 1.:
            continue
        # Respect the original structural stop even on the old scheduled sale day.
        stop = float(lo[d0, j])
        pending, new_d, new_price = False, None, None
        horizon = exit_d + 5
        for d in range(exit_d, min(horizon+1, len(days))):
            opening = float(op[d, j])
            if not isfinite(opening) or opening <= 0:
                continue
            if pending or opening <= stop:
                new_d, new_price = d, opening
                break
            if lo[d, j] <= stop:
                new_d, new_price = d, stop
                break
            if not isfinite(close[d, j]):
                continue
            if d == horizon:
                new_d, new_price = d+1, float(close[d, j])  # Held through the horizon close.
                break
            decision = manager.decision(q, d, panel, features, days[d] in defending, True)
            pending = bool(decision and decision[1] == 1.)
        net = new_price/event['price'] - 1 if new_price is not None else None
        out.append((d0, exit_d, new_d, trade['code'], net))
    return out


def estimate(runner, level, base, recipes, tape):
    legs = runner.context['snap']['legs']
    halves = half_windows(legs)
    estimates = entry_opportunities(runner, level, base, recipes, tape, halves)
    exits = exit_opportunities(runner, base, tape)
    source = {(runner.context['di'][t['entry']], t['code']) for t in tape['trades']}
    baseline = set().union(*(halves[key] for key in source))
    result = {}
    for name in recipes:
        entries = estimates.get(name, dict(triggers=0, raw_inside=set(), possible=[]))
        extensions = exits if name in ('X-buf', 'ALL') else []
        possible = entries['possible']
        added = set().union(*(halves[d, code] for d, code, _ in possible))
        extended = {g['key'] for d0, old, new, code, _ in extensions if new is not None
                    for g in legs if g['key'] in halves[d0, code] and old <= (g['first']+g['peak'])//2 < new}
        outside_entries = [ret for d, code, ret in possible if d not in runner.spans.get(code, ())]
        outside_extensions = [ret for d0, old, new, code, ret in extensions if (new is None or new > old)
                              and d0 not in runner.spans.get(code, ())]
        result[name] = dict(
            baseline_first_half=sorted(baseline), new_first_half=sorted(added), extended_midpoint=sorted(extended),
            union=sorted(added | extended), previously_unentered=sorted((added | extended) - baseline),
            triggers=entries['triggers'], raw_first_half=sorted(entries['raw_inside']),
            possible=len(possible), canceled_exits=len(extensions),
            extended=sum(new is not None and new > old for _, old, new, _, _ in extensions),
            outside_entry=forward(outside_entries), outside_extension=forward(outside_extensions))
    return result


def forward(values):
    observed = [ret for ret in values if ret is not None]
    return dict(n=len(values), observed=len(observed), mean=fmean(observed) if observed else None)


def shape_funnel(runner, bases):
    """Locate the bottleneck without changing parameters or ranking."""
    from collections import Counter
    import numpy as np

    from .ar2_hooks import PullbackUniverse, pullback_21
    from .cache import prior_liquidity

    panel, features = runner.panel, runner.features
    close = panel['close']
    ema50 = np.full(close.shape[1], np.nan)
    stats = {level: Counter(dict.fromkeys(('shape', 'original_watch', 'liquidity', 'exclusive', 'breakout'), 0))
             for level in bases}
    universes = {level: PullbackUniverse(**vars(r.universe)) for level, (r, _) in bases.items()}
    books = {level: runner.book(universe)[0] for level, universe in universes.items()}
    for d in range(1, runner.sessions.stop):
        p = d-1
        valid = np.isfinite(close[p])
        prices = close[p, valid].astype(float)
        earlier = ema50[valid]
        ema50[valid] = np.where(np.isfinite(earlier), earlier + 2/51*(prices-earlier), prices)
        if d not in runner.sessions:
            continue
        shape = pullback_21(panel, features.adr, ema50, p)
        flags = features.eligible(panel, runner.context['regime_cache'], runner.market, d, runner.limits)
        watch = shape & flags['watch']
        for level, universe in universes.items():
            liquid = watch & prior_liquidity(panel['turnover'], d, universe.liquidity_floor)
            exclusive = liquid & ~(flags['near'] & flags['shape'])
            tickets = (j for j, channel in books[level][d].items() if channel == 'K-21')
            stats[level].update(shape=int(shape.sum()), original_watch=int(watch.sum()),
                                liquidity=int(liquid.sum()), exclusive=int(exclusive.sum()),
                                breakout=sum(bool(panel['high'][d, j] > panel['high'][p, j]) for j in tickets))
    return stats
