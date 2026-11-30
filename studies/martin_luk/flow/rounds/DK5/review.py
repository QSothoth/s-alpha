"""Independently reconcile DK5 cash, add decisions, protection and scores."""
from collections import Counter, defaultdict
import gzip
import json
import math
import statistics

from studies.martin_luk.flow.rounds.DK4 import review as dk4_review, run as dk4_run
from studies.martin_luk.flow.rounds.DN1 import review as audit, run as dn
from studies.trader_data.symbols import match

from .run import ARMS, BASE, OUT, comparisons, dk2, prior_dk4


def quote(x, j, d, key='close'):
    return audit.price(x['A'], key, d, j)


def mark(x, j, d):
    p = quote(x, j, d)
    while not math.isfinite(p) or p <= 0:
        d -= 1
        p = quote(x, j, d)
    return p


def opening_audit(ledger, row, x):
    """Rebuild opening balances in DN-b event order before each proof fill."""
    days = ledger['curve']['days']
    sells = {'margin_call', 'gap_stop', 'day_trim_open', 'close_stop'}
    by_day = defaultdict(list)
    for i, t in enumerate(ledger['trades']):
        for e in t['executions']:
            if e['action'] != 'end':
                by_day[e['time']].append((i, e))
    cash, positions = 1., {}
    buy, sell, margin, borrow = (row['settings'][k] for k in ('buy_cost', 'sell_cost', 'margin_rate', 'borrow_rate'))
    assets = [(x['ci'][t['code']], t['side']) for t in ledger['trades']]
    error = 0.

    def book(i, event):
        nonlocal cash
        direction = 1 if event['action'] in ('entry', 'add') else -1
        qty = direction * assets[i][1] * event['shares']
        cash -= qty*event['price'] + abs(qty)*event['price']*(buy if qty > 0 else sell)
        held = positions.get(i, 0.) + qty
        if abs(held) > 1e-12:
            positions[i] = held
        else:
            positions.pop(i, None)

    for day, close_equity in zip(days, ledger['curve']['equity'], strict=True):
        d = x['di'][day]
        signed = [qty*mark(x, assets[i][0], d-1) for i, qty in positions.items()]
        equity = cash + sum(signed)
        cash -= (max(0., sum(p for p in signed if p > 0)-equity)*margin
                 - sum(p for p in signed if p < 0)*borrow)/252
        opening, proof, late = [], [], []
        for i, event in by_day[day]:
            action = event['action']
            if action == 'add' and 'proof_day' in event:
                proof.append((i, event))
            elif action in sells and (action != 'close_stop' or assets[i][1] > 0):
                opening.append((i, event))
            else:
                late.append((i, event))
        for i, event in opening:
            book(i, event)
        for i, event in sorted(proof, key=lambda item: (ledger['trades'][item[0]]['entry'],
                                                       ledger['trades'][item[0]]['code'])):
            values = []
            for k, qty in positions.items():
                j = assets[k][0]
                p = quote(x, j, d, 'open')
                values.append(qty*(p if math.isfinite(p) and p > 0 else mark(x, j, d-1)))
            equity = cash + sum(values)
            gross = sum(map(abs, values))
            error = max(error, abs(event['equity_before']-equity), abs(event['gross_before']-gross))
            audit.near(event['equity_before'], equity)
            audit.near(event['gross_before'], gross)
            audit.near(event['held_before'], positions[i])
            book(i, event)
            after = equity - event['shares']*event['price']*buy
            audit.near(event['equity_after'], after)
            audit.near(event['gross_after'], (gross+event['shares']*event['price'])/after)
            audit.near(event['weight_after'], positions[i]*event['price']/after)
            assert event['weight_after'] <= event['target'] + 1e-10
            assert event['gross_after'] <= row['settings']['max_gross'] + 1e-10
        for i, event in late:
            book(i, event)
        audit.near(cash + sum(qty*mark(x, assets[i][0], d) for i, qty in positions.items()), close_equity)
    return error


def trade_audit(t, row, x, equity, segments):
    A, di, ci = (x[k] for k in ('A', 'di', 'ci'))
    d0, d1, j = di[t['entry']], di[t['exit']], ci[t['code']]
    assert t['days'] == d1-d0
    fill, stop = t['fill'], t['stop']
    audit.near(fill, quote(x, j, d0))
    audit.near(stop, min(quote(x, j, d0, 'low'), quote(x, j, d0-1, 'low')))
    adr = quote(x, j, d0-1, 'adr')/100
    assert 0 < (fill-stop)/fill <= adr*row['policy']['width_adr'] + 1e-12
    assert t['why'] not in ('stop_day0', 'stop', 'gap_stop', 'trail', 'trail_open', 'make_room', 'yield_mature')
    if t['why'] == 'close_stop':
        signal = di[t['trail_signal']]
        assert d0 < signal < d1
        assert all(not quote(x, j, d, 'open') > 0 for d in range(signal+1, d1))
        audit.near(t['executions'][-1]['price'], quote(x, j, d1, 'open'))
    buy, sell = (row['settings'][key] for key in ('buy_cost', 'sell_cost'))
    risk = t['executions'][0]['shares']*(fill*(1+buy)-stop*(1-sell))
    assert risk <= t['risk_budget'] + 1e-10

    by_day = defaultdict(list)
    adds = []
    for event in t['executions']:
        by_day[di[event['time']]].append(event)
        if event['action'] == 'add':
            adds.append(event)

    day_weights, stage = {}, 0
    cash, shares, basis, active, armed = 0., 0., fill, stop, False
    proof = row['policy']['daily_proof']
    protection = []
    filled_proofs = set()
    for d in range(d0, d1+1):
        for event in by_day[d]:
            action, qty, price = (event[k] for k in ('action', 'shares', 'price'))
            if action == 'end':
                continue
            if action == 'add' and proof:
                stage += 1
                assert event['stage'] == stage <= 2
                k = di[event['proof_day']]
                assert d0 < k == d-1
                ema, close = quote(x, j, k, 'e9'), quote(x, j, k)
                assert close > ema and close >= fill+stage*(fill-stop)
                audit.near(price, quote(x, j, d, 'open'))
                audit.near(event['ema_floor'], ema - .5*audit.prior_atr(A, k, j))
                audit.near(event['basis_before'], basis)
                audit.near(event['held_before'], shares)
                audit.near(event['trade_cash_before'], cash)
                audit.near(event['stop_before'], active)
                prospective_basis = (shares*basis + qty*price)/(shares+qty)
                planned = max(active, prospective_basis, event['ema_floor'])
                audit.near(event['stop'], planned)
                assert price > planned
                modeled = -(cash - qty*price*(1+buy) + (shares+qty)*planned*(1-sell))
                audit.near(event['risk_at_stop'], modeled)
                audit.near(event['risk_budget'], .01*event['equity_after'])
                assert modeled <= event['risk_budget'] + 1e-10
                audit.near(event['target'], (.15, .30)[stage-1])
                day_weights[d] = event['weight_after']
                active = planned
                filled_proofs.add((t['code'], t['entry'], event['proof_day'], event['time'], stage))
            if action in ('entry', 'add'):
                basis = (shares*basis+qty*price)/(shares+qty)
                shares += qty
                cash -= qty*price*(1+buy)
            else:
                shares -= qty
                cash += qty*price*(1-sell)
        if shares <= 1e-12:
            continue
        day_weights[d] = max(day_weights.get(d, 0.), shares*mark(x, j, d)/equity[x['days'][d]])
        if not proof or d <= d0 or not math.isfinite(quote(x, j, d, 'open')):
            continue
        # DN-b tests the running line on the close, then ratchets it if the position survives.
        close, previous_line = quote(x, j, d), active
        stopped = close < active
        if stopped:
            assert t.get('trail_signal') == x['days'][d] or d == len(x['days'])-1
        else:
            armed |= close >= fill+(fill-stop)
            if armed:
                atr, ema = audit.prior_atr(A, d, j), quote(x, j, d, 'e9')
                if atr is not None and math.isfinite(ema):
                    active = max(active, ema-.5*atr)
        protection.append(dict(day=x['days'][d], active=previous_line, next=active, signal=stopped))
        if stopped:
            break
    weights = {key: max((w for d, w in day_weights.items() if start <= d <= end), default=0.)
               for key, start, end in segments[t['code']]}
    return adds, weights, filled_proofs, protection


def review_account(ledger, row, x, own):
    totals, top, stages = Counter(), {}, Counter()
    weights, timings, timely_added, examples = [], set(), set(), []
    by_code = defaultdict(list)
    for g in x['snap']['legs']:
        by_code[g['code']].append((g['key'], g['first'], g['peak']))
    equity = dict(zip(ledger['curve']['days'], ledger['curve']['equity'], strict=True))
    for t in ledger['trades']:
        if t['side'] < 0:
            continue
        adds, overlap, proofs, protection = trade_audit(t, row, x, equity, by_code)
        weights.extend([max(overlap.values())] if any(overlap.values()) else [])
        timings.update(proofs)
        totals['adds'] += len(adds)
        if not adds:
            continue
        if any(overlap.values()):
            totals['in_segment_add_trades'] += 1
        entry = x['di'][t['entry']]
        timely_added.update(key for key, first, peak in by_code[t['code']]
                            if first <= entry <= (first+peak)//2
                            and x['di'][adds[0]['time']] <= peak)
        for stage in range(1, len(adds)+1):
            stages[stage] += 1
        totals['added_trades'] += 1
        totals['closed_added'] += t['why'] != 'end'
        totals['win_added'] += t['why'] != 'end' and t['pnl'] > 0
        if row['policy']['daily_proof']:
            last = adds[-1]
            totals['miss_target'] += sum(e['weight_after'] < e['target']-1e-9 for e in adds)
            totals['gap_past_last_add_budget'] += (t['why'] == 'close_stop' and
                t['executions'][-1]['price'] < last['stop'] and t['pnl'] < -last['risk_budget'])
            if row['seed'] == 0 and row['mode'] == 'original' and row['leverage'] == 'L2.8':
                examples.append((t, protection))
    attempts = ledger['proof_attempts']
    assert dict(Counter(e['status'] for e in attempts)) == row['proof_attempts']
    received = {(e['code'], e['entry'], e['proof_day'], e['day'], e['stage'])
                for e in attempts if e['status'] == 'filled'}
    assert timings == received
    for e in attempts:
        assert x['di'][e['day']] == x['di'][e['proof_day']]+1
    if row['policy']['daily_proof']:
        assert len(timings) == totals['adds']
    for year in dn.YEARS:
        best = sorted((t for t in ledger['trades'] if t['entry'].startswith(year) and t['pnl'] > 0),
                      key=lambda t: (-t['pnl'], t['entry'], t['code']))[:3]
        top[year] = [dict(code=t['code'], entry=t['entry'], pnl=t['pnl'], archive=t['code'] in own[year],
                          in_segment=t['side'] > 0 and any(x['di'][t['entry']] <= end and x['di'][t['exit']] >= start
                                                         for _, start, end in by_code[t['code']]))
                     for t in best]
    return dict(counts=dict(totals), stages=dict(stages), top=top,
                mean_max_weight=statistics.fmean(weights) if weights else None,
                timely=dk4_review.timely_fills(ledger['trades'], x), timely_added=len(timely_added)), examples


def sample_trades(examples, x, used):
    ordered = sorted(examples, key=lambda pair: (pair[0]['entry'], pair[0]['code']))
    chosen = []
    for n, won in [(2, True), (2, False), (1, True), (1, False), (None, None)]:
        available = [(t, trail) for t, trail in ordered if (t['code'], t['entry']) not in used]
        eligible = [(t, trail) for t, trail in available if n is None or
                    (sum(e['action'] == 'add' for e in t['executions']) == n and (t['pnl'] > 0) == won)]
        t, trail = (eligible or available)[0]
        used.add((t['code'], t['entry']))
        j = x['ci'][t['code']]
        bars = []
        for d in range(x['di'][t['entry']], x['di'][t['exit']]+1):
            r = [quote(x, j, d, key) for key in ('open', 'high', 'low', 'close', 'e9')]
            bars.append([x['days'][d], *(v if math.isfinite(v) else None for v in r),
                         audit.prior_atr(x['A'], d, j)])
        chosen.append(dict(trade=t, protection=trail, bars=bars))
    return chosen


def main():
    dn.resources(OUT)
    q = dn.harness.J.Q
    results = json.loads((OUT/'results.json').read_text())
    assert results['dk2_sha256'] == q.sha(dk2.OUT/'runs.jsonl')
    assert results['dk4_sha256'] == q.sha(dk4_run.OUT/'runs.jsonl')
    assert all(q.sha(path) == sha for path, sha in results['sources'].items())
    previous = prior_dk4()
    with ((OUT/'review.json').open('x') as dest, (OUT/'runs.jsonl').open() as runs,
          gzip.open(OUT/'ledgers.jsonl.gz', 'rt') as ledgers):
        x = dk2.open_selection()
        assert x['pins'] == results['pins']
        own = {y: {c for r in x['rows'] if r['entry_date'] and r['entry_date'].startswith(y)
                   and (c := match(r['ticker'], x['codes'])) is not None} for y in dn.YEARS}
        rows, metrics, samples, attribution = {}, {}, {}, {}
        peak_close, peak_open, accounts, used = 0., 0., 0, set()
        for run_line, ledger_line in zip(runs, ledgers, strict=True):
            row, ledger = json.loads(run_line), json.loads(ledger_line)
            arm, seed, mode, lev = (row[k] for k in ('arm', 'seed', 'mode', 'leverage'))
            assert (arm, seed, lev) == (ledger['arm'], ledger['seed'], ledger['leverage'])
            assert row['excluded'] == ledger['excluded'] and all(
                row['excluded'].get(t['entry'][:4]) != t['code'] for t in ledger['trades'])
            assert ledger['sha256'] == row['ledger_sha256'] == q.digest([ledger['trades'], ledger['curve']])
            assert ledger['curve']['days'][0] == '2024-01-02' and ledger['curve']['days'][-1] == '2025-12-31'
            if arm == BASE:
                assert ledger['sha256'] == results['parity'][f'{seed}/{mode}/{lev}']
            error, pnl = audit.cash_audit(ledger, row, x)
            peak_close = max(peak_close, error)
            audit.score_audit(ledger, row, x)
            assert dn.period_results(ledger['curve']) == row['periods']
            behavior, examples = review_account(ledger, row, x, own)
            if row['policy']['daily_proof']:
                peak_open = max(peak_open, opening_audit(ledger, row, x))
            if lev == 'L2.8':
                rows[arm, seed, mode] = row
                metrics[f'{mode}/{arm}/{seed}'] = behavior
                if seed == 0 and mode == 'original':
                    attribution[arm] = pnl
                    if examples:
                        samples[arm] = sample_trades(examples, x, used)
            accounts += 1
        assert accounts == 69 and len(rows) == results['accounts'] == 66
        assert comparisons(rows, previous) == results['comparisons']
        assert sum(map(len, samples.values())) == 10
        dn.write_row(dest, dict(accounts=accounts, max_close_error=peak_close, max_open_error=peak_open,
                                metrics=metrics, attribution=attribution, samples=samples))
        print(f'{accounts} ledgers, {len(results["parity"])} baseline matches, '
              f'close/open reconciliation error {peak_close:.3g}/{peak_open:.3g}', flush=True)


if __name__ == '__main__':
    main()
