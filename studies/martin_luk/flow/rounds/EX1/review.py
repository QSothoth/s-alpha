"""Check EX1 ledgers independently, then extract ten complete trade examples."""
from collections import Counter, defaultdict
import gzip
import json
import math

from studies.martin_luk.flow.rounds.DK4.review import timely_fills
from studies.martin_luk.flow.rounds.DK5.review import opening_audit
from studies.martin_luk.flow.rounds.DN1 import review as dn_review
from studies.martin_luk.flow.rounds.PF0 import accounts as pf0
from studies.martin_luk.flow.r039_ladder import STOPS

from .diagnose import bar, trade_weight
from .run import BASE, H, OPEN_ARMS, OUT, advances, compare_row, dk2, dn, frozen_rows, positive, read

price, near = dn_review.price, dn_review.near


def check_opening_orders(ledger, x):
    A, di, ci = (x[key] for key in ('A', 'di', 'ci'))
    submitted = {}
    for r in ledger['opening_orders']:
        d, j = di[r['signal']], ci[r['code']]
        k = di[r['day']]
        assert k == d+1
        near(r['stop'], min(price(A, 'low', d, j), price(A, 'low', d-1, j)))
        near(r['close'], price(A, 'close', d, j))
        opening = price(A, 'open', k, j)
        if positive(opening):
            near(r['price'], opening)
        else:
            assert r['price'] is None
        expected = ('missing_open' if not positive(opening) else
                    'open_at_or_below_stop' if opening <= r['stop'] else 'submitted')
        assert expected == r['reason']
        if expected == 'submitted':
            key = r['day'], r['code']
            assert key not in submitted
            submitted[key] = d
    return submitted


def check_entries_and_proof(ledger, row, x):
    A, di, ci = (x[key] for key in ('A', 'di', 'ci'))
    opened = check_opening_orders(ledger, x)
    trades = [t for t in ledger['trades'] if t['side'] > 0]
    buy, sell = (row['settings'][key] for key in ('buy_cost', 'sell_cost'))
    close_stops = {(r['day'], r['code'], r['entry']): r for r in ledger['code_trace'] if r['signal']}
    weights, events = [], set()
    for t in trades:
        entry, exit_ = di[t['entry']], di[t['exit']]
        j = ci[t['code']]
        key = t['entry'], t['code']
        signal = opened[key] if row['arm'] in OPEN_ARMS else entry
        fill, stop = t['fill'], t['stop']
        near(fill, price(A, 'open' if row['arm'] in OPEN_ARMS else 'close', entry, j))
        near(stop, min(price(A, 'low', signal, j), price(A, 'low', signal-1, j)))
        assert exit_-entry == t['days'] and 0 < stop < fill
        assert t['why'] not in ('gap_stop', 'stop', 'stop_day0', 'trail', 'trail_open')
        if t['why'] == 'close_stop':
            d = di[t['trail_signal']]
            assert entry <= d < exit_
            assert all(not positive(price(A, 'open', k, j)) for k in range(d+1, exit_))
            near(t['executions'][-1]['price'], price(A, 'open', exit_, j))
            if close_stops:
                check = close_stops[t['trail_signal'], t['code'], t['entry']]
                assert price(A, 'close', d, j) < check['active']
        initial = t['executions'][0]['shares']
        notional = initial*fill
        before = t['risk_budget']/.005
        weight = notional/(before-buy*notional)
        weights.append(weight)
        assert initial*(fill*(1+buy)-stop*(1-sell)) <= t['risk_budget'] + 1e-10
        assert weight <= (.015 if row['arm'] == 'EX1-C' else .30) + 1e-10
        stage, cash, shares, basis = 0, 0., 0., fill
        for e in t['executions']:
            action, qty, p = (e[k] for k in ('action', 'shares', 'price'))
            if action == 'add' and row['arm'] == 'EX1-C':
                stage += 1
                d, proof = di[e['time']], di[e['proof_day']]
                assert entry <= proof == d-1 and stage == e['stage'] <= 2
                c, ema = price(A, 'close', proof, j), price(A, 'e9', proof, j)
                assert c > ema and c >= fill+stage*(fill-stop)
                near(p, price(A, 'open', d, j))
                near(e['ema_floor'], ema-.5*dn_review.prior_atr(A, proof, j))
                near(e['held_before'], shares)
                near(e['trade_cash_before'], cash)
                near(e['basis_before'], basis)
                new_basis = (shares*basis+qty*p)/(shares+qty)
                near(e['stop'], max(e['stop_before'], e['ema_floor'], new_basis))
                risk = -(cash-qty*p*(1+buy)+(shares+qty)*e['stop']*(1-sell))
                near(e['risk_at_stop'], risk)
                near(e['risk_budget'], .01*e['equity_after'])
                assert risk <= e['risk_budget']+1e-10
                assert e['weight_after'] <= (.15, .30)[stage-1]+1e-10
                events.add((t['code'], t['entry'], e['proof_day'], e['time'], stage))
            if action in ('entry', 'add'):
                basis = (shares*basis+qty*p)/(shares+qty)
                shares += qty
                cash -= qty*p*(1+buy)
            else:
                shares -= qty
                cash += qty*p*(1-sell)
    assert events == {(e['code'], e['entry'], e['proof_day'], e['day'], e['stage'])
                      for e in ledger['proof_attempts'] if e['status'] == 'filled'}
    assert all(di[e['proof_day']]+1 == di[e['day']] for e in ledger['proof_attempts'])
    return opened, max(weights, default=0.), len(events)


def samples(ledger, row, x, opened):
    if row['leverage'] != 'L2.8' or row['seed'] != 0:
        return []
    longs = sorted((t for t in ledger['trades'] if t['side'] > 0), key=lambda t: (t['entry'], t['code']))
    has_add = lambda t: any(e['action'] == 'add' for e in t['executions'])
    if row['pool'] == 'L0' and row['arm'] == 'EX1-A':
        groups = ([t for t in longs if t['pnl'] > 0 and has_add(t)],
                  [t for t in longs if t['pnl'] <= 0 and has_add(t)],
                  [t for t in longs if t['pnl'] <= 0 and not has_add(t)])
        picks = [group[i] for group in groups for i in (0, -1)]
    elif row['arm'] == 'EX1-C':
        added = [t for t in longs if has_add(t)]
        picks = [added[0], added[-1]]
    else:
        return []
    A, di, ci = (x[key] for key in ('A', 'di', 'ci'))
    equity = dict(zip(ledger['curve']['days'], ledger['curve']['equity'], strict=True))
    output = []
    for t in picks:
        j, d = ci[t['code']], di[t['entry']]
        key = t['entry'], t['code']
        signal = opened.get(key, d)
        indexes = {signal-1, signal, d}
        indexes.update(di[e['time']] for e in t['executions'])
        indexes.update(di[e['proof_day']] for e in t['executions'] if 'proof_day' in e)
        if t.get('trail_signal'):
            indexes.add(di[t['trail_signal']])
        protection = [r for r in ledger['code_trace'] if r['code'] == t['code'] and r['entry'] == t['entry']]
        output.append(dict(arm=row['arm'], pool=row['pool'], trade=t, signal=x['days'][signal],
            bars=[dict(day=x['days'][k], **bar(A, k, j)) for k in sorted(indexes)],
            protection=protection, max_weight=trade_weight(t, A, equity, di, ci)))
    return output


def segment_stages(ledger, row, x, excluded):
    entries = defaultdict(list)
    for t in ledger['trades']:
        if t['side'] > 0:
            entries[t['code']].append(x['di'][t['entry']])
    stages = {}
    for g in x['snap']['legs']:
        before_peak = sorted(d for d in entries[g['code']] if g['first'] <= d <= g['peak'])
        cap = row['captures'][g['key']]
        stages[g['key']] = dict(timely=bool(before_peak and before_peak[0] <= (g['first']+g['peak'])//2),
            first=x['days'][before_peak[0]] if before_peak else None,
            capture=cap['capture'], max_weight=cap['max_weight'], daily_cost=g['key'] in excluded)
    return stages


def retries(trades, x):
    previous = {}
    retries = []
    for t in sorted(trades, key=lambda t: (t['entry'], t['code'])):
        if t['side'] < 0:
            continue
        code = t['code']
        old = previous.get(code)
        previous[code] = t
        assert not old or old['entry'] < t['entry']
        labelled = t['kind'].endswith('_retry')
        if not old or old['why'] not in STOPS | {'stop_day0'}:
            assert not labelled
            continue
        # A planned next-open exit can clear a slot for another order on that session.
        assert old['exit'] <= t['entry']
        legs = [g['key'] for g in x['snap']['legs'] if g['code'] == code and
                g['first_date'] <= old['exit'] <= t['entry'] <= g['peak_date']]
        retries.append(dict(code=code, stopped=old['exit'], prior_exit=old['why'], entry=t['entry'],
            days_after=x['di'][t['entry']]-x['di'][old['exit']], r=t['r'], pnl=t['pnl'],
            exit=t['exit'], why=t['why'], labelled=labelled, legs=legs))
    return retries


def loss_rows(trades, market):
    boxes = defaultdict(list)
    for t in trades:
        if t['pnl'] < 0:
            boxes[t['why'], market[t['entry']], market[t['exit']]].append(t['pnl'])
    return [dict(reason=why, entry_stage=entry, exit_stage=exit_, count=len(values), pnl=math.fsum(values))
            for (why, entry, exit_), values in sorted(boxes.items())]


def main():
    dn.resources(OUT)
    q = H.J.Q
    results = read(OUT/'results.json')
    diagnosis = read(OUT/'diagnosis.json')
    pf0_baseline = read(pf0.OUT/'accounts.json')
    frozen = frozen_rows()
    targets = {(r['day'], r['code']) for r in diagnosis['cases'] if r['target']}
    assert all(q.sha(path) == sha for path, sha in results['sources'].items())
    checks, evidence, draw = Counter(), {}, []
    error, opening_error = 0., 0.
    with ((OUT/'review.json').open('w') as out, (OUT/'runs.jsonl').open() as rows,
          gzip.open(OUT/'ledgers.jsonl.gz', 'rt') as ledgers):
        context = dk2.open_selection()
        small = H.J.level_zero(context)
        small = dict(small, ci={str(c): j for j, c in enumerate(small['A']['codes'])})
        for run_line, ledger_line in zip(rows, ledgers, strict=True):
            row, ledger = json.loads(run_line), json.loads(ledger_line)
            arm, pool, seed, lev = (row[k] for k in ('arm', 'pool', 'seed', 'leverage'))
            assert (arm, pool, seed, lev) == tuple(ledger[k] for k in ('arm', 'pool', 'seed', 'leverage'))
            x = small if pool == 'L0' else context
            base = pf0_baseline['arms']['L0'][lev] if pool == 'L0' else frozen[seed, lev]
            assert row['comparison'] == compare_row(row, base)
            digest = q.digest([ledger['trades'], ledger['curve']])
            assert digest == row['ledger_sha256'] == ledger['sha256']
            if arm == BASE:
                assert digest == base['ledger_sha256']
            e, pnl = dn_review.cash_audit(ledger, row, x)
            error = max(error, e)
            for trade in ledger['trades']:
                invested = math.fsum(e['price']*e['shares'] for e in trade['executions']
                                     if e['action'] in ('entry', 'add'))
                near(trade['ret_invested'], trade['pnl']/invested)
            dn_review.score_audit(ledger, row, x)
            assert dn.period_results(ledger['curve']) == row['periods']
            opened, weight, proofs = check_entries_and_proof(ledger, row, x)
            if arm == 'EX1-C':
                opening_error = max(opening_error, opening_audit(ledger, row, x))
            checks['accounts'] += 1
            checks['days'] += len(ledger['curve']['days'])
            checks['trades'] += len(ledger['trades'])
            checks['opening_orders'] += len(ledger['opening_orders'])
            checks['proof_fills'] += proofs
            if seed == 0 and lev == 'L2.8':
                matches = []
                for t in ledger['trades']:
                    if t['side'] > 0:
                        d = opened.get((t['entry'], t['code']), x['di'][t['entry']])
                        if (x['days'][d], t['code']) in targets:
                            matches.append([x['days'][d], t['code'], t['entry']])
                evidence[arm+' '+pool] = dict(pnl=pnl, timely=timely_fills(ledger['trades'], x),
                    max_initial_weight=weight, target_fills=matches, proof_fills=proofs,
                    attempts=dict(Counter(a['reason'] for a in ledger['attempts'])),
                    retries=retries(ledger['trades'], x) if pool == 'L0' else [],
                    losses=loss_rows(ledger['trades'], diagnosis['market']),
                    segments=segment_stages(ledger, row, x, results['daily_cost']))
            draw.extend(samples(ledger, row, x, opened))
            if pool == 'L0' and arm != BASE and lev == 'L2.8':
                assert (arm in results['expanded']) == advances(row, base, set(results['daily_cost']))
        assert checks['accounts'] == results['count']
        assert len(draw) == len({(s['arm'], s['pool'], s['trade']['code'], s['trade']['entry']) for s in draw}) == 10
        dn.write_row(out, dict(checks=dict(checks), max_equity_error=error, max_opening_error=opening_error,
                               evidence=evidence, samples=draw))
    print(dict(checks), error, opening_error, flush=True)


if __name__ == '__main__':
    main()
