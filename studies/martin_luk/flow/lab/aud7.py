"""AUD7's independent reconciliation arithmetic and serialized ledger schema."""

from bisect import bisect_right
from collections import Counter
from math import fsum, isfinite
from statistics import fmean, median

import numpy as np

from studies.martin_luk.flow.r040_search import digest
from studies.martin_luk.flow.rounds.E2E1.signals import strong
from studies.martin_luk.flow.rounds.E2E5.signals import three_months_before
from studies.trader_replication import funnel
from studies.trader_replication.execution import notional_room
from studies.trader_replication.rflow.scoring import match_score
from studies.trader_replication.system import Pos, Rules, daily_atr

from .guard import JOBS, check_dates, read_json, sha256
from .replay import PERIOD

FEE = .0005
YEARS = ('2024', '2025')


def positive(price):
    return isfinite(price) and price > 0


def prepare(context, panel, features, ranks, below, limits):
    days, start = context['days'], context['di'][PERIOD[0]]
    high, low, close, ema = (panel[name] for name in ('high', 'low', 'close', 'e9'))
    scores = context['regime_cache']
    candidates, caps, raw_touches = {}, {}, 0
    for d in range(start, len(days)):
        p = d - 1
        with np.errstate(all='ignore'):
            adr, v20, tv = features.adr[p], features.v20[p], features.tv20[p]
            active = ((features.v5[p] >= 1.2*v20) & (v20 > 0) &
                      ((scores.stock_score[p] >= -.5) | (scores.theme_score[p] >= -.5)))
            watch = ((tv >= 30_000_000) & (adr >= limits['adr_low']) &
                     (adr <= limits['adr_high']) & (active | strong(close, p, limits['strength'])))
            extension = (close[p]/ema[p]-1)/adr
            known = (watch & (extension >= -.8) & (extension <= .6) & features.recent_setup[p] &
                     np.isfinite(high[p]+low[p]+close[p]) & (close[p] > 0) &
                     (low[p] > 0) & (high[p] > low[p]))
        values = [series[p] for series in below.values()]
        assert all(isfinite(x) for x in values)
        caps[d] = int(sum(values))
        names = np.flatnonzero(known).tolist()
        names.sort(key=lambda j: (-float(ranks[d, j]) if isfinite(ranks[d, j]) else float('inf'),
                                  context['codes'][j]))
        # The tuple is frozen before any D OHLC is consulted.
        candidates[d] = tuple(names)
        raw_touches += sum(bool(high[d, j] > high[p, j]) for j in names)
    return candidates, caps, raw_touches


def triggered(opening, high, trigger):
    if not positive(opening) or not positive(high) or high < opening or high <= trigger:
        return None
    return (opening, 'open') if opening > trigger else (trigger, 'intraday')


def manage(q, d, panel, features, defence):
    j = q.j
    c, fast, slow, high, volume = (
        float(panel[name][d, j]) for name in ('close', 'e9', 'e21', 'high', 'volume'))
    r = (c - q.fill)/(q.fill - q.stop0)
    q.daily_exit_ema21 |= r >= 2
    q.ema_stop_confirmed |= r >= 1 and c > fast
    line = slow if q.daily_exit_ema21 and not defence else fast
    if c < line:
        reason = ('top_drawdown_ema9' if defence else 'ema21') if q.daily_exit_ema21 else 'ema9'
        return reason, 1.
    if d-q.d0 >= 5 and not q.ema_stop_confirmed and c <= q.fill:
        return 'stale', 1.
    if r >= 3:
        if (not q.sig2_trimmed and volume >= 3*features.v20[d-1, j] and
                high > features.high20[d-1, j] and features.cloc[d, j] <= .4):
            q.sig2_trimmed = True
            return 'climax_trim', .15
        if not q.sig_trimmed and c >= fast*(1+3*features.adr[d, j]):
            q.sig_trimmed = 1
            return 'extension_trim', .15
    return None


def run(context, panel, features, candidates, caps, level, mode):
    days, codes = context['days'], context['codes']
    op, high, low, close = (panel[name] for name in ('open', 'high', 'low', 'close'))
    start, end = context['di'][PERIOD[0]], context['di'][PERIOD[1]]
    rules = Rules(max_position=.30, max_gross=float(level[1:]), buy_cost=FEE, sell_cost=FEE)
    scale = rules.max_gross/2.8
    entry_stop = mode in ('entry-day-stop', 'both-conservative')
    stops_first = mode in ('stops-first', 'both-conservative')
    pos, trades, curve, sales, adds = {}, [], [], [], []
    queue, active, counts, overlap, flags = {}, [], Counter(), [], {}
    cash, margin, peak, margin_pending = 1., 0., 1., False
    close_holdings, max_entries = [], 0

    def mark(j, d):
        while d > 0 and np.isnan(close[d, j]):
            d -= 1
        return float(close[d, j])

    def opening(j, d):
        price = float(op[d, j])
        return price if positive(price) else mark(j, d-1)

    def gross(d, phase):
        return sum(q.size*(mark(q.j, d) if phase == 'close' else
                           q.fill if q.d0 == d else opening(q.j, d)) for q in pos.values())

    def sell(q, shares, price, d, reason, signal=None):
        nonlocal cash
        shares = min(shares, q.size)
        flow = shares*price*(1-FEE)
        cash += flow
        q.cash += flow
        q.size -= shares
        event = dict(time=days[d], action=reason, price=price, shares=shares)
        if signal is not None:
            event['signal_day'] = days[signal]
        q.executions.append(event)
        if q.size <= 1e-12*q.size0:
            del pos[q.j]
            trades.append(dict(code=codes[q.j], side=1, entry=days[q.d0], exit=days[d],
                               days=d-q.d0, fill=q.fill, stop=q.stop0, pnl=q.cash,
                               r=q.cash/(q.size0*(q.fill-q.stop0)), ret=q.cash/(q.size0*q.fill),
                               ret_invested=q.cash/q.invested, why=reason, executions=q.executions))

    for d in range(start, end+1):
        p = d-1
        max_new = 2 if caps[d] == 2 else 5
        cap = min(rules.max_gross, (2.8, 1.8, 1.)[caps[d]])
        room = min(max_new, 15-len(pos))
        eligible = (j for j in candidates[d] if j not in pos)
        reserved = []
        for j in eligible:
            if len(reserved) == room:
                break
            reserved.append(j)
        queue[days[d]] = [codes[j] for j in reserved]
        counts['reserved'] += len(reserved)

        debit = .07/252*max(0., -cash)
        cash -= debit
        margin += debit
        if margin_pending:
            for q in sorted(pos.values(), key=lambda q: (
                    (opening(q.j, d)-(q.avg or q.fill))/(q.fill-q.stop0), codes[q.j])):
                total = gross(d, 'open')
                excess = total-rules.max_gross*(cash+total)
                if excess <= 1e-12:
                    break
                price = float(op[d, q.j])
                if positive(price):
                    sell(q, excess/(1-rules.max_gross*FEE)/price, price, d, 'margin_call')
            total = gross(d, 'open')
            margin_pending = total-rules.max_gross*(cash+total) > 1e-12

        waiting, sales = sales, []
        for q, shares, reason, signal in waiting:
            if pos.get(q.j) is not q:
                continue
            price = float(op[d, q.j])
            if positive(price):
                sell(q, shares, price, d, reason, signal)
            else:
                sales.append((q, shares, reason, signal))
        for q in list(pos.values()):
            price = float(op[d, q.j])
            if positive(price) and price <= q.stop:
                sell(q, q.size, price, d, 'gap_stop')
        for q, signal in sorted(adds, key=lambda item: (item[0].d0, codes[item[0].j])):
            price = float(op[d, q.j])
            if pos.get(q.j) is not q or margin_pending or not positive(price):
                continue
            total = gross(d, 'open')
            equity = cash+total
            if price <= max(q.avg or q.fill, q.stop0):
                continue
            amount = min(notional_room(.25, equity, q.size*price, FEE),
                         notional_room(cap, equity, total, FEE))
            if amount <= .001*equity:
                continue
            amount = (amount/price)*price
            shares = amount/price
            q.avg = (q.fill*q.size+amount)/(q.size+shares)
            q.size += shares
            q.invested += amount
            q.sig_adds += 1
            flow = -amount*(1+FEE)
            q.cash += flow
            cash += flow
            q.executions.append(dict(time=days[d], action='add', price=price, shares=shares,
                                     proof_day=days[signal]))
        adds.clear()

        fills, immediate_stops = [], []
        for j in reserved:
            order = triggered(float(op[d, j]), float(high[d, j]), float(high[p, j]))
            if order is not None:
                fills.append((j, *order))

        def enter(j, fill, phase):
            nonlocal cash
            stop = float(low[p, j])
            total = gross(d, 'open')
            equity = cash+total
            if equity <= 0 or margin_pending:
                return
            amount = min(notional_room(.15, equity, 0, FEE), notional_room(cap, equity, total, FEE),
                         .005*equity/((fill-stop)/fill + (fill*FEE+stop*FEE)/fill))
            if amount <= .001*equity:
                counts['capital_rejected'] += 1
                return
            shares = amount/fill
            flow = -amount*(1+FEE)
            cash += flow
            q = Pos(j, 1, 'K-pre', d, fill, stop, stop, shares, shares, cash=flow, invested=amount,
                    management=rules, cap=.30, entry_phase=phase)
            q.executions.append(dict(time=days[d], action='entry', price=fill, shares=shares))
            pos[j] = q
            counts[phase] += 1
            day_low, day_close = float(low[d, j]), float(close[d, j])
            if day_low <= stop:
                status = ('known_after_entry' if phase == 'open' or day_close <= stop else 'unknown')
                counts['entry_low_'+status] += 1
                flags[f'{days[d]} {codes[j]}'] = status
                if entry_stop:
                    immediate_stops.append(q)

        def resting_stops():
            for q in list(pos.values()):
                if q.d0 < d and positive(float(op[d, q.j])) and low[d, q.j] <= q.stop:
                    sell(q, q.size, q.stop, d, 'stop')

        for j, price, phase in fills:
            if phase == 'open':
                enter(j, price, phase)
        old_stops = [codes[q.j] for q in pos.values() if q.d0 < d
                     and positive(float(op[d, q.j])) and low[d, q.j] <= q.stop]
        intraday = [(j, price, phase) for j, price, phase in fills if phase == 'intraday']
        if old_stops and intraday:
            overlap.append(dict(day=days[d], stop_codes=old_stops, entry_codes=[codes[j] for j, *_ in intraday]))
        if stops_first:
            resting_stops()
        for j, price, phase in intraday:
            enter(j, price, phase)
        if not stops_first:
            resting_stops()

        max_entries = max(max_entries, sum(q.d0 == d for q in pos.values()))
        for q in immediate_stops:
            sell(q, q.size, q.stop0, d, 'entry_day_prior_low')
            counts['stress_exits'] += 1

        curve.append(cash+gross(d, 'close'))
        close_holdings.append(len(pos))
        peak = max(peak, curve[-1])
        reference = bisect_right(days, three_months_before(days[p]), lo=start, hi=d)-1
        defence = (reference >= start and curve[reference-start] > 0 and
                   curve[-1] <= (1-.15*scale)*peak and
                   curve[-2] >= (1+.50*scale)*curve[reference-start])
        if defence:
            active.append(days[d])
        for q in pos.values():
            j = q.j
            if q.d0 == d:
                protection = float(low[d, j])
                if positive(protection):
                    q.stop = protection
                if float(features.cloc[d, j]) < .60:
                    sales.append((q, q.size, 'weak_close', d))
                continue
            price = float(close[d, j])
            if not positive(price) or not positive(float(op[d, j])) or any(s[0] is q for s in sales):
                continue
            decision = manage(q, d, panel, features, defence)
            if decision:
                reason, fraction = decision
                sales.append((q, q.size*fraction, reason, d))
            elif not defence and not q.sig_adds and price >= q.fill+(q.fill-q.stop0) and price > panel['e9'][d, j]:
                atr = daily_atr(high, low, close, d, j)
                if isfinite(atr):
                    adds.append((q, d))
        if pos and gross(d, 'close')*.30 > curve[-1]:
            margin_pending = True

    for q in list(pos.values()):
        sell(q, q.size, mark(q.j, end), end, 'end')
    end_fee = fsum(t['executions'][-1]['price']*t['executions'][-1]['shares']*FEE
                   for t in trades if t['why'] == 'end')
    assert abs(fsum(t['pnl'] for t in trades)+end_fee-margin-curve[-1]+1) < 1e-9
    return dict(trades=trades, curve=dict(days=days[start:end+1], equity=curve), level=level, mode=mode,
                counts=dict(counts), queue=queue, td=active, overlap=overlap, prior_low_hits=flags,
                max_entries=max_entries, close_holdings=close_holdings, margin=margin)


def score(ledger, context):
    curve = ledger['curve']
    days, equity = curve['days'], curve['equity']
    prior_session = context['days'][context['di'][days[0]]-1]
    anchor = dict(days=[prior_session, *days], equity=[1., *equity])
    legs = context['snap']['legs']
    captures = funnel.effective_coverage(context['A'], dict(ledger, curve=anchor), legs)
    annual, by_year, prior, peak, drawdown = {}, {}, 1., 1., 0.
    for value in equity:
        peak = max(peak, value)
        drawdown = min(drawdown, value/peak-1)
    for year in YEARS:
        trades = [t for t in ledger['trades'] if t['entry'].startswith(year)]
        stat = funnel.trade_stats(trades, invested=True)
        ending = next(value for day, value in reversed(list(zip(days, equity))) if day.startswith(year))
        selected = [c for c, g in zip(captures, legs, strict=True) if g['first_date'].startswith(year)]
        annual[year] = {'return': ending/prior-1, 'segments': len(selected),
                        'effective_coverage': fmean(c['score'] for c in selected),
                        'payoff_invested': stat['payoff_invested'], 'win': stat['win'], 'short_share': 0.}
        prior = ending
        closed = [t['ret_invested'] for t in trades if t['why'] != 'end']
        by_year[year] = dict(entries=len(trades), win=stat['win'],
                             avg_win=fmean(r for r in closed if r > 0),
                             avg_loss=fmean(r for r in closed if r <= 0))
    return dict(score=match_score(dict(annual=annual), context['cfg'], YEARS, standard='v4'),
                annual=annual, by_year=by_year, compound=equity[-1]-1, drawdown=drawdown,
                half=sum(c['capture'] >= .5 for c in captures), mean_holdings=fmean(ledger['close_holdings']),
                median_holding=median(t['days'] for t in ledger['trades'] if t['why'] != 'end'))


def verify(replay, case):
    """The reconciled archive predates ledger_sha256. Hash its exact schema."""
    from .verify_parity import numeric_delta

    path = JOBS / case.account
    seal = read_json(path.with_name('reconciled-seal.json'))
    if sha256(path) != seal['output_sha256'][path.name]:
        raise ValueError(f'AUD7 archive checksum differs: {path}')
    ref = read_json(path)
    check_dates(ref['curve']['days'])
    assert (ref['curve']['days'][0], ref['curve']['days'][-1]) == PERIOD
    for row in ref['trades']:
        check_dates((row['entry'], row['exit']))
    scores = replay.scores(case.recipe)
    candidates, caps, touches = prepare(replay.context, replay.panel, replay.features, scores, replay.below, replay.limits)
    assert touches == seal['raw_touches']
    mode = 'entry-day-stop' if case.recipe.queue.entry_day_stop else 'written'
    actual = run(replay.context, replay.panel, replay.features, candidates, caps, case.level, mode)
    summary = score(actual, replay.context)
    delta = numeric_delta(summary, {key: ref[key] for key in summary})
    return dict(ledger_sha256=digest([actual['trades'], actual['curve']]),
                expected_ledger_sha256=digest([ref['trades'], ref['curve']]),
                summary_equal=delta == 0., summary_max_delta=delta, mask_sha256=None,
                mask_equal=True, v4=summary['score']['score'],
                archive_schema='AUD7 reconciled')
