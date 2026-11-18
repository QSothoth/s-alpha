"""Reconcile EX3 ledgers against the frozen bars without rerunning the strategy."""
from collections import Counter, defaultdict
import gzip
import json
import math
import statistics

from studies.martin_luk.flow.rounds.DK5.review import opening_audit
from studies.martin_luk.flow.rounds.DN1 import review as accounting
from studies.martin_luk.flow.rounds.EX1 import review as prior
from studies.martin_luk.flow.rounds.EX1.diagnose import bar
from studies.martin_luk.flow.rounds.EX2 import review as retry_review
from studies.trader_data.symbols import match

from .run import H, OUT, VARIANTS, dk2, dn, ex1, ex2, seed_rows

near, price = accounting.near, accounting.price


def check_proof(ledger, row, x):
    A, di, ci = (x[k] for k in ('A', 'di', 'ci'))
    settings, policy = row['settings'], row['proof_policy']
    buy, sell = settings['buy_cost'], settings['sell_cost']
    attempts = defaultdict(list)
    protection = {}
    for event in ledger['protection']:
        protection[event['code'], event['entry'], event['day']] = event
    for event in ledger['proof_attempts']:
        attempts[event['code'], event['entry']].append(event)
    result, reasons = [], Counter()
    audited = 0
    for t in ledger['trades']:
        code, entry = t['code'], t['entry']
        j = ci[code]
        if t['side'] < 0:
            assert all(e['action'] != 'add' for e in t['executions'])
            continue
        events = t['executions']
        additions = [e for e in events if e['action'] == 'add']
        stage, cash, shares, basis = 0, 0., 0., t['fill']
        for e in events:
            action, qty, fill = (e[k] for k in ('action', 'shares', 'price'))
            if action == 'add':
                stage += 1
                assert stage == e['stage'] <= len(policy['targets'])
                d, p = di[e['time']], di[e['proof_day']]
                assert p == d-1
                expected_floor = price(A, 'e9', p, j) - .5 * accounting.prior_atr(A, p, j)
                active = protection[code, entry, e['proof_day']]
                near(e['stop_before'], active['next'])
                near(e['ema_floor'], expected_floor)
                near(e['held_before'], shares)
                near(e['basis_before'], basis)
                near(e['trade_cash_before'], cash)
                near(e['stop'], max(active['next'], basis, expected_floor))
                near(fill, price(A, 'open', d, j))
                modeled = -(cash - qty*fill*(1+buy) + (shares+qty)*e['stop']*(1-sell))
                near(e['risk_at_stop'], modeled)
                near(e['risk_budget'], policy['risk_fraction']*e['equity_after'])
                cap = policy['targets'][stage-1]
                near(e['target'], cap)
                assert fill > e['stop'] and qty > 0 and modeled <= e['risk_budget'] + 1e-10
                assert e['weight_after'] <= min(cap, .30) + 1e-10
                if math.isclose(modeled, e['risk_budget'], rel_tol=1e-8, abs_tol=1e-10):
                    reasons['fills_risk_limited'] += 1
                if math.isclose(e['weight_after'], cap, rel_tol=1e-8, abs_tol=1e-10):
                    reasons['fills_at_target'] += 1
            if action in ('entry', 'add'):
                basis = (shares*basis + qty*fill)/(shares+qty)
                shares += qty
                cash -= qty*fill*(1+buy)
            else:
                shares -= qty
                cash += qty*fill*(1-sell)

        stage = 1
        for attempt in attempts.pop((code, entry), []):
            p, d = di[attempt['proof_day']], di[attempt['day']]
            assert di[entry] <= p == d-1 and stage == attempt['stage']
            close, ema = price(A, 'close', p, j), price(A, 'e9', p, j)
            assert close >= t['fill'] + stage*(t['fill']-t['stop']) and close > ema
            traced = protection[code, entry, attempt['proof_day']]
            assert not traced['signal']
            opened = price(A, 'open', d, j)
            if attempt['status'] == 'open_below_protection':
                assert opened <= attempt['stop']
            if attempt['status'] == 'filled':
                event = additions[stage-1]
                assert (attempt['proof_day'], attempt['day']) == (event['proof_day'], event['time'])
                near(attempt['stop'], event['stop'])
                stage += 1
            audited += 1
        assert stage-1 == len(additions)

        exit_check = None
        if t['why'] == 'close_stop':
            stop_day, exit_day = di[t['trail_signal']], di[t['exit']]
            exit_check = protection[code, entry, t['trail_signal']]
            assert exit_check['signal'] and price(A, 'close', stop_day, j) < exit_check['active']
            assert stop_day < exit_day
            assert all(not price(A, 'open', p, j) > 0 for p in range(stop_day+1, exit_day))
            near(events[-1]['price'], price(A, 'open', exit_day, j))
        if additions:
            if exit_check and events[-1]['price'] < additions[-1]['stop'] and t['pnl'] < -additions[-1]['risk_budget']:
                reasons['loss_past_last_budget'] += 1
            result.append(dict(trade=t, adds=additions, protection_exit=exit_check))
    assert not attempts and audited == len(ledger['proof_attempts'])
    assert row['proof'] == dict(Counter(e['status'] for e in ledger['proof_attempts']))
    return result, dict(reasons)


def sample_trades(added, x):
    ordered = sorted(added, key=lambda r: (r['adds'][0]['time'], r['trade']['code']))
    assert len(ordered) >= 10
    result = []
    for i in range(10):
        item = ordered[i*(len(ordered)-1)//9]
        t = item['trade']
        days = {t['entry'], t['exit'], *(e['time'] for e in t['executions']),
                *(e['proof_day'] for e in item['adds'])}
        if t.get('trail_signal'):
            days.add(t['trail_signal'])
        j = x['ci'][t['code']]
        result.append(dict(item, bars=[dict(day=day, **bar(x['A'], x['di'][day], j)) for day in sorted(days)]))
    return result


def segment_review(ledger, row, x, excluded, nominal):
    stages = prior.segment_stages(ledger, row, x, excluded)
    attempts, trades = defaultdict(list), defaultdict(list)
    for event in ledger.get('proof_attempts', ()):
        attempts[event['code']].append(event)
    for t in ledger['trades']:
        if t['side'] > 0:
            trades[t['code']].append(t)
    for g in x['snap']['legs']:
        trace = stages[g['key']]
        j = x['ci'].get(g['code'])
        if j is None:
            continue
        A = x['A']
        start, peak = g['first'], g['peak']
        base, top = price(A, 'close', start-1, j), price(A, 'close', peak, j)
        threshold = math.sqrt(base * top)
        own = [t for t in trades[g['code']] if g['first_date'] <= t['entry'] <= g['peak_date']]
        within = [e for e in attempts[g['code']] if g['first_date'] <= e['proof_day'] <= g['peak_date']]
        timely_signal = any(day <= peak and price(A, 'close', day, j) <= threshold for day in
                            nominal.get(g['code'], ()) if day >= start)
        trace.update(timely_signal=timely_signal, timely_fill=any(t['fill'] <= threshold for t in own),
                     fills_in_segment=len(own), proof=dict(Counter(
                         e['status'] if e['day'] <= g['peak_date'] else 'next_open_after_peak' for e in within
                     )))
    return stages


def nominal_days(ledger, x, pool):
    result = defaultdict(set)
    if pool == 'L0':
        for g in x['snap']['legs']:
            result[g['code']].add(g['first'])
        for t in x['rows']:
            if t['side'] == 'long' and t['entry_date'] in x['di'] and (code := match(t['ticker'], x['ci'])):
                result[code].add(x['di'][t['entry_date']])
        for e in ledger['signals']:
            result[e['code']].add(x['di'][e['day']])
    return result


def annual_concentration(ledger):
    trades = ledger['trades']
    result = {}
    for year in dn.YEARS:
        own = [t for t in trades if t['entry'].startswith(year)]
        ranked = sorted((t for t in own if t['pnl'] > 0), key=lambda t: -t['pnl'])
        profits = [t['pnl'] for t in ranked]
        best = ranked[0]
        result[year] = dict(top3_share=math.fsum(profits[:3])/math.fsum(profits),
                            largest={k: best[k] for k in ('code', 'entry', 'pnl')},
                            without_largest=math.fsum(t['pnl'] for t in own)-best['pnl'])
    return result


def main():
    dn.resources(OUT)
    q = H.J.Q
    final = ex1.read(OUT/'results.json')
    diagnosis = ex1.read(ex1.OUT/'diagnosis.json')
    excluded = {r['leg']['key'] for r in diagnosis['cases'] if r['leg'] and r['leg']['daily_cost']}
    assert len(excluded) == 2 and all(q.sha(path) == sha for path, sha in final['sources'].items())
    rows = seed_rows(OUT)
    checks, detail, samples = Counter(), {}, []
    max_close_error = max_open_error = 0.
    with ((OUT/'runs.jsonl').open() as runs, gzip.open(OUT/'ledgers.jsonl.gz', 'rt') as ledgers,
          (OUT/'review.json').open('w') as file):
        context = dk2.open_selection()
        assert context['pins'] == final['pins']
        local = H.J.level_zero(context)
        small = dict(local, ci={str(c): i for i, c in enumerate(local['A']['codes'])})
        for run_line, ledger_line in zip(runs, ledgers, strict=True):
            row, ledger = json.loads(run_line), json.loads(ledger_line)
            arm, pool, lev, seed = key = tuple(row[k] for k in ('arm', 'pool', 'leverage', 'seed'))
            assert key == tuple(ledger[k] for k in ('arm', 'pool', 'leverage', 'seed'))
            assert q.digest([ledger['trades'], ledger['curve']]) == row['ledger_sha256'] == ledger['sha256']
            if arm in VARIANTS and seed == 0:
                baseline = rows['R1' if pool == 'L0' else ex2.OLD, pool, lev]
                assert row['comparison'] == ex1.compare_row(row, baseline)
            x = small if pool == 'L0' else context
            close_error, pnl = accounting.cash_audit(ledger, row, x)
            max_close_error = max(max_close_error, close_error)
            accounting.score_audit(ledger, row, x)
            assert dn.period_results(ledger['curve']) == row['periods']
            added, proof = [], {}
            if arm in VARIANTS:
                added, proof = check_proof(ledger, row, x)
                max_open_error = max(max_open_error, opening_audit(ledger, row, x))
            checked = retry_review.check_retries(ledger, row, small) if pool == 'L0' else []
            assert row['settings']['max_open'] == 15 and row['settings']['max_new_all'] == 6
            assert not {'make_room', 'yield_mature'} & {t['why'] for t in ledger['trades']}
            checks.update(accounts=1, trades=len(ledger['trades']), days=len(ledger['curve']['days']),
                          added_trades=len(added), attempts=len(ledger.get('proof_attempts', ())),
                          adds=sum(len(item['adds']) for item in added), new_retries=len(checked))
            if not seed:
                trades = ledger['trades']
                closed_adds = [r for r in added if r['trade']['why'] != 'end']
                detail[' '.join((pool, arm, lev))] = dict(pnl=pnl,
                    stages=segment_review(ledger, row, x, excluded, nominal_days(ledger, x, pool)),
                    market=retry_review.market_pnl(trades, diagnosis['market']),
                    retries=retry_review.retry_totals(prior.retries(trades, x)) if pool == 'L0' else None,
                    concentration=annual_concentration(ledger), proof=proof, add_trades=len(added),
                    closed_adds=len(closed_adds), winners_after_add=sum(r['trade']['pnl'] > 0 for r in closed_adds),
                    max_add_weight=max((e['weight_after'] for t in added for e in t['adds']), default=None),
                    new_retry_max=max((r['signal']['chain'] for r in checked), default=0))
            if key == (final['best'], 'L0', 'L2.8', 0):
                samples = sample_trades(added, x)
        assert checks['accounts'] == final['count'] and len(samples) == 10
        dn.write_row(file, dict(checks=dict(checks), max_close_error=max_close_error,
            max_open_error=max_open_error, detail=detail, samples=samples, daily_cost=sorted(excluded)))
    print(dict(checks), 'close equity', max_close_error, 'opening', max_open_error, flush=True)


if __name__ == '__main__':
    main()
