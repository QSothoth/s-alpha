"""Trace the frozen PF0 and C2 books without changing their orders."""
from collections import Counter, defaultdict
import json
import math
from pathlib import Path
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.L0_ENTRY_1 import run as l0
from studies.martin_luk.flow.rounds.PF0 import accounts as pf0, features
from studies.martin_luk.flow.rounds.DN1 import run as dn
from studies.trader_data.symbols import match

OUT = Path('/root/replication-jobs/ex1')
H = dn.harness


def read(path):
    return json.loads(path.read_text())


def positive(value):
    return math.isfinite(value) and value > 0


def bar(A, d, j):
    keys = ('open', 'high', 'low', 'close', 'e9')
    return {k: v if positive(v := float(A[k][d, j])) else None for k in keys}


def trade_weight(trade, A, equity, di, ci):
    by_day = Counter()
    for e in trade['executions']:
        if e['action'] != 'end':
            by_day[e['time']] += e['shares'] * (1 if e['action'] in ('entry', 'add') else -1)
    shares, weight, price = 0., 0., trade['fill']
    for d in range(di[trade['entry']], di[trade['exit']] + 1):
        day = str(A['days'][d])
        shares += by_day[day]
        mark = float(A['close'][d, ci[trade['code']]])
        if positive(mark):
            price = mark
        weight = max(weight, shares * price / equity[day])
    return weight


class Trace:
    def __init__(self):
        self.paths = defaultdict(dict)
        self.orders = defaultdict(list)
        self.shorts = {}
        self.inputs = H.J.execution_inputs
        self.long_order = dn.long_order

    def setup(self, *args, **kwargs):
        result = self.inputs(*args, **kwargs)
        A, book, _, _, gate, _, _ = result
        self.A = A
        self.targets = {(gate.days[d], gate.codes[j]) for d, ids in gate.targets.items() for j in ids}
        for d, batch in enumerate(book):
            for _, j, side, fill, stop, kind, *_ in batch:
                assert side < 0
                self.shorts[gate.days[d], gate.codes[j]] = dict(fill=fill, stop=stop, kind=kind,
                    morning=False, at_close=False, from_gate_close=False)
        top, pending, close_order = gate.top, gate.pending, gate.close_order
        retry_allowed = gate.retry_allowed
        resolve = H.J.U.O.resolve

        def traced_top(ids, d, limit=None):
            ranked = top(ids, d, limit)
            for j in ids:
                selected = j in ranked
                if self.phase == 'pending':
                    self.paths[gate.days[d], gate.codes[j]]['pending_rank'] = ranked.index(j)+1 if selected else None
                else:
                    self.paths[gate.days[d], gate.codes[j]]['close_rank'] = ranked.index(j)+1 if selected else None
            return ranked

        def traced_pending(d, j, policy):
            plan = pending(d, j, policy)
            self.paths[gate.days[d], gate.codes[j]]['pending'] = 'planned' if plan else 'missing_plan'
            return plan

        def traced_resolve(panel, d, plan, policy, rules, rank):
            order, reason = resolve(panel, d, plan, policy, rules, rank)
            self.paths[gate.days[d], gate.codes[plan.j]]['pending'] = reason
            return order, reason

        def traced_close(d, j, rank, retry=False):
            order = close_order(d, j, rank, retry)
            c = float(A['close'][d, j])
            self.paths[gate.days[d], gate.codes[j]]['close'] = (
                'submitted' if order else 'invalid_old_stop' if positive(c) else 'missing_close')
            return order

        def traced_retry(d, j, night=False):
            valid = retry_allowed(d, j, night)
            if not valid:
                self.paths[gate.days[d], gate.codes[j]][self.phase + '_retry'] = 'cooldown_or_trend'
            return valid

        def wrap(method, phase):
            def traced(d, orders, *args):
                self.phase = phase
                if phase == 'close':
                    for order in orders:
                        if order[2] < 0:
                            self.shorts[gate.days[d], gate.codes[order[1]]]['at_close'] = True
                    for j in gate.targets.get(d, ()):
                        if j in gate.watched and not H.J.L.E.D.buy_points(A, d, j):
                            self.paths[gate.days[d], gate.codes[j]]['close_retry'] = 'missing_fresh_reclaim'
                with patch.object(H.J.U.O, 'resolve', traced_resolve):
                    result = method(d, orders, *args)
                for order in result:
                    if order[2] < 0:
                        field = 'morning' if phase == 'pending' else 'from_gate_close'
                        self.shorts[gate.days[d], gate.codes[order[1]]][field] = True
                return result
            return traced

        gate.top, gate.pending, gate.close_order = traced_top, traced_pending, traced_close
        gate.retry_allowed = traced_retry
        gate.morning, gate.close = wrap(gate.morning, 'pending'), wrap(gate.close, 'close')
        return result

    def translate(self, A, d, order, mode, group):
        entry = self.long_order(A, d, order, mode, group)
        j = order[1]
        close, low, prior, adr = (float(A[k][i, j]) for k, i in
                                   (('close', d), ('low', d), ('low', d-1), ('adr', d-1)))
        width = (close-min(low, prior))/close if all(positive(v) for v in (close, low, prior)) else None
        status = 'submitted'
        if entry is None:
            if width is None or low > close or not positive(adr):
                status = 'missing_structure'
            elif width <= 0:
                status = 'nonpositive_width'
            else:
                assert width > adr/100 + 1e-12
                status = 'width'
        key = str(A['days'][d]), str(A['codes'][j])
        self.orders[key].append(dict(batch='pending' if group == 0 else 'close', kind=order[5],
                                     status=status, width=width, adr=adr/100 if positive(adr) else None))
        return entry


def classify(key, targets, paths, translated, attempts, base):
    if key in base:
        return 'filled'
    if attempts:
        return '/'.join(sorted({r['reason'] for r in attempts}))
    if key not in targets and not translated and not paths.get('pending') and not paths.get('close'):
        return 'retry_path_absent'
    if translated and all(r['status'] == 'width' for r in translated):
        return 'width'
    if translated:
        return '/'.join(sorted({r['status'] for r in translated}))
    if paths.get('close') == 'invalid_old_stop':
        return 'invalid_old_stop'
    if paths.get('close') == 'missing_close' or paths.get('pending') == 'missing_ohlc':
        return 'missing_data'
    if paths.get('close_rank', -1) is None or paths.get('close_rank', -1) > 20:
        return 'close_slots'
    if paths.get('pending_rank', -1) is None:
        return 'pending_slots'
    if any(k.endswith('_retry') for k in paths):
        return 'retry_gate'
    if paths.get('pending'):
        return paths['pending']
    return 'no_order'


def market_states(days):
    scores = [features.stage(**features.etf_bars(features.INDEX_FILES[k], days))[0]
              for k in ('QQQ', 'SPY')]
    levels = features.states(np.mean(scores, axis=0))
    return {day: ('bearish', 'neutral', 'bullish')[int(level)]
            for day, level in zip(days[1:], levels[:-1], strict=True) if np.isfinite(level)}


def join(context, trace, base_report, base, other, ledger, digest, market):
    A, targets = trace.A, trace.targets
    di = context['di']
    ci = {str(c): j for j, c in enumerate(A['codes'])}
    assert ledger == context['rows'] and digest == context['ledger_sha']
    ledger_by_key = defaultdict(list)
    for r in ledger:
        code = match(r['ticker'], ci)
        if code and r['entry_date'] and r['side'] == 'long':
            ledger_by_key[r['entry_date'], code].append({k: r[k] for k in ('id', 'outcome', 'r_multiple', 'precision')})

    legs = {}
    for g in context['snap']['legs']:
        code, d, peak = g['code'], g['first'], g['peak']
        j = ci[code]
        prices = {name: float(A[k][i, j]) for name, k, i in
                  (('prior_close', 'close', d-1), ('first_close', 'close', d),
                   ('next_open', 'open', d+1), ('peak_close', 'close', peak))}
        assert all(positive(v) for v in prices.values())
        whole = math.log(prices['peak_close']/prices['prior_close'])
        remaining = {name: max(0., math.log(prices['peak_close']/prices[name])/whole)
                     for name in ('first_close', 'next_open')}
        legs[g['first_date'], code] = dict(key=g['key'], peak=g['peak_date'],
            whole_return=math.expm1(whole), prices=prices, remaining=remaining,
            daily_cost=remaining['first_close'] < .5 and remaining['next_open'] < .5,
            base_capture=base_report['captures'][g['key']]['capture'],
            c2_capture=other['summary']['captures'][g['key']]['capture'])

    def trades_by_key(account):
        result = {(t['entry'], t['code']): dict(t, max_close_weight=trade_weight(
            t, A, dict(zip(account['curve']['days'], account['curve']['equity'])), di, ci))
                  for t in account['trades'] if t['side'] > 0}
        assert len(result) == len(account['trades'])
        return result

    base_trades = trades_by_key(base)
    c2_trades = trades_by_key(other['account'])
    attempts = defaultdict(list)
    for r in base['attempts']:
        attempts[r['day'], r['code']].append(r)
    cases = []
    for key in sorted(targets | base_trades.keys() | c2_trades.keys()):
        d, code = key
        paths, translated = trace.paths.get(key, {}), trace.orders.get(key, [])
        tr, c2 = base_trades.get(key), c2_trades.get(key)
        classification = classify(key, targets, paths, translated, attempts[key], base_trades)
        leg = legs.get(key)
        cohort = ('日 K 固有代价' if leg and leg['daily_cost'] else
                  '持有或加仓不足' if tr or classification in ('retry_path_absent', 'same_code') else '规则错杀')
        cases.append(dict(day=d, code=code, market=market[d], target=key in targets,
                          ledger=ledger_by_key[key], leg=leg,
                          category=cohort, reason=classification, paths=paths, translations=translated,
                          attempts=attempts[key], base=tr, c2=c2, bars=[bar(A, i, ci[code]) for i in
                                                                    (di[d]-1, di[d], di[d]+1)]))
    assert len(targets) == 37
    assert sum(r['status'] != 'submitted' for batch in trace.orders.values() for r in batch) == 65
    shorts = [dict(day=day, code=code, market=market[day], **stages)
              for (day, code), stages in sorted(trace.shorts.items())]
    assert len(shorts) == 3
    assert all(s['morning'] and s['at_close'] and not s['from_gate_close']
               and not attempts[s['day'], s['code']] for s in shorts)
    rejections = [dict(day=day, code=code, market=market[day], **intent)
                  for (day, code), batch in trace.orders.items() for intent in batch
                  if intent['status'] != 'submitted']
    return dict(cases=cases, base=base_report, c2=other['summary'], ledger_digest=digest,
                market=market, shorts=shorts, translation_rejections=rejections,
                long_attempt_rejections=dict(Counter(r['status'] for batch in trace.orders.values()
                    for r in batch if r['status'] != 'submitted')),
                c2_behavior=dn.behavior(A, other['account']['trades'], di, ci),
                c2_capital=dn.capital(A, other['account'], dict(context, ci=ci)),
                base_behavior=dn.behavior(A, base['trades'], di, ci))


def main():
    dn.resources(OUT)
    frozen = read(pf0.OUT/'accounts.json')
    expected = read(l0.OUTPUT/'results.json')
    ledger, digest = H.J.P.ledger()
    _, snap = H.J.Q.INPUT.inputs()
    market = market_states(snap['calendar'])
    theta = H.config(expected['config'])
    assert H.J.Q.digest(theta) == H.J.Q.digest(frozen['theta'])
    with (OUT/'diagnosis.json').open('w') as output:
        context = H.load_context()
        assert context['pins'] == frozen['pins']
        trace = Trace()
        simulate = dn.evaluator.simulate
        captured = {}

        def record(*args, **kwargs):
            account, track = simulate(*args, **kwargs)
            captured['base'] = account
            return account, track

        base_report = frozen['arms']['L0']['L2.8']
        with (patch.object(H.J, 'execution_inputs', trace.setup), patch.object(dn, 'long_order', trace.translate),
              patch.object(dn.evaluator, 'simulate', record)):
            report, _ = pf0.replay(context, theta, 'L0', 'L2.8', base_report['settings'], {})
        assert report['ledger_sha256'] == base_report['ledger_sha256']
        assert report['account_sha256'] == base_report['account_sha256']
        c2 = l0.replay(context, theta, 'C2', 'L2.8', 0, None, expected['nominal']['C2']['manifest']['code'])
        assert c2['summary']['account_sha256'] == expected['nominal']['C2']['account_sha256']
        assert all(c2['summary'][k] == expected['nominal']['C2'][k] for k in ('score', 'annual', 'captures'))
        data = join(context, trace, report, captured['base'], c2, ledger, digest, market)
        dn.write_row(output, data)
    target = [r for r in data['cases'] if r['target']]
    print('Target:', Counter((r['category'], r['reason']) for r in target))
    print('C2-only:', Counter(r['reason'] for r in data['cases'] if r['c2'] and not r['base']))
    print('Translations:', data['long_attempt_rejections'])


if __name__ == '__main__':
    main()
