"""R036 bounded benchmark ladder; oracle labels never enter production selection."""
from collections import defaultdict
from copy import deepcopy
from dataclasses import asdict, replace
import argparse
import csv
import hashlib
import io
import math
import mmap
from pathlib import Path
import re
import resource
import shutil

import numpy as np

from studies.martin_luk.flow import r035_diagnose as D
from studies.martin_luk.flow.r033_render import table

R, FLOW = D.R, D.FLOW
OUT = FLOW / 'rounds/R036_EXEC'
YEARS = ('2024', '2025')
PARTS = ('return', 'coverage', 'payoff', 'win', 'short')
LEDGER = FLOW.parent / 'notes/trades.csv'
ETF = R.P.ROOT / 'data/martin-luk-etf-v1/US.TQQQ.csv'


def write(name, value):
    if shutil.disk_usage(OUT).free < 2 * 1024**3:
        raise RuntimeError('Disk free space below 2 GiB')
    R.write(OUT / name, value)


def ledger():
    # Match dated record headers before copying/decoding a row, including undated windows.
    with LEDGER.open('rb') as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
        header = data[:data.find(b'\n')].decode().strip().split(',')
        pattern = rb'(?m)^[^,\n]+,[^,\n]+,(?:long|short),(?:202[45]-|,202[45]-)'
        lines = [data[m.start():data.find(b'\n', m.start())].decode() for m in re.finditer(pattern, data)]
    rows = [dict(zip(header, next(csv.reader([line])))) for line in lines]
    assert len(rows) == 54 and sum(bool(r['entry_date']) for r in rows) == 37
    assert all((r['entry_date'] or r['window_lo'])[:4] in YEARS for r in rows)
    return rows, hashlib.sha256('\n'.join(lines).encode()).hexdigest()


def setup():
    OUT.mkdir(exist_ok=True)
    (OUT / 'work').mkdir(exist_ok=True)
    D.D.OUT = OUT
    snap, cfg, pins = D.D.setup(etf=True)
    A = R.E.market(snap)
    return A, snap, cfg, pins


def with_etf(A):
    """Append one existing ETF column; copy only the small selection-period arrays."""
    days = list(map(str, A['days']))
    with ETF.open('rb') as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
        head = data[:data.find(b'\n')].decode().strip().split(',')
        # Registered Futu CSV date follows code; select only requested calendar rows.
        lines = []
        for m in re.finditer(rb'(?m)^[^\n]*?202[345]-\d\d-\d\d', data):
            end = data.find(b'\n', m.start())
            line = data[m.start():end if end >= 0 else len(data)].decode()
            lines.append(line)
    rows = [dict(zip(head, next(csv.reader([line])))) for line in lines]
    byday = {r['time_key'][:10]: r for r in rows if r['time_key'][:10] in days}
    extra = {k: np.array([float(byday[d][k]) if d in byday else np.nan for d in days])[:, None]
             for k in ('open', 'high', 'low', 'close', 'volume', 'turnover')}
    B = dict(A, codes=np.concatenate((A['codes'], ['US.TQQQ'])))
    for k in ('open', 'high', 'low', 'close'):
        B[k] = np.column_stack((A[k], extra[k]))
    for k, n in (('e9', 9), ('e21', 21), ('e50', 50)):
        B[k] = np.column_stack((A[k], R.E.screens.ema(extra['close'], n)))
    with np.errstate(all='ignore'):
        adr = R.E.screens.rolling(extra['high'] / extra['low'] - 1, 20, 'mean') * 100
    B['adr'] = np.column_stack((A['adr'], adr))
    B['_stage_panel'] = {k: np.column_stack((A['_stage_panel'][k], extra[k])) for k in extra}
    return B


def forced(A, day, code, side=1, rank=-1):
    d, j = list(map(str, A['days'])).index(day), list(map(str, A['codes'])).index(code)
    fill, extreme, adr = float(A['close'][d, j]), float(A['low' if side > 0 else 'high'][d, j]), float(A['adr'][d-1, j])
    if not math.isfinite(fill + extreme) or min(fill, extreme) <= 0:
        raise ValueError('Missing frozen close for ' + code + ' ' + day)
    cap = min(.05, adr/200) if math.isfinite(adr) else .05
    width = max(.01, min(cap, abs(fill-extreme)/fill))
    kind = 'ie47_close_pdh' if side > 0 else 's_r036_close'
    return ((0, (rank, d, code)) if side > 0 else (1, rank), j, side, fill,
            fill*(1-side*width), kind, None, None, .30 if side > 0 else .50)


def close_short_rules(rules):
    return replace(rules, management_by_kind={**rules.management_by_kind,
        's_r036_close': deepcopy(rules.management_by_kind['s_Z15'])})


def full_book(A, snap, native, meta, rows):
    book, metadata = D.D.oracle_book(A, snap, native, meta, 'a')
    seen = {(d, e[1], e[2]) for d, row in enumerate(book) for e in row}
    wanted = [(g['first_date'], g['code'], 1) for g in snap['legs']]
    wanted += [(r['entry_date'], 'US.'+r['ticker'], 1 if r['side']=='long' else -1)
               for r in rows if r['entry_date']]
    for day, code, side in sorted(set(wanted)):
        order = forced(A, day, code, side)
        d = snap['calendar'].index(day)
        if (d, order[1], side) not in seen:
            book[d].append(order)
            seen.add((d, order[1], side))
        metadata[code, day] = dict(origin=day, observed=day, attempt=1)
    for row in book:
        row.sort(key=lambda e: e[0])
    return book, metadata


def summarize(A, snap, cfg, ac, rules, book=None):
    result = D.metrics(A, snap, cfg, ac, rules, book)
    result['peak_gross'] = max(r['gross'] for r in R.capital.daily_exposure(ac, A['days'], A['codes'], A['close']))
    return result


def unit_path(A, snap, rules, day, code, side):
    """One forced ticket's management, without account-level selection or feedback."""
    j = list(map(str, A['codes'])).index(code)
    small = {k: (v[:, j:j+1] if isinstance(v, np.ndarray) and v.ndim == 2 else v)
             for k, v in A.items() if k not in ('_stage_panel', '_acceleration_cache', '_entry_rank')}
    small['codes'] = np.array([code])
    small['_stage_panel'] = {k: v[:, j:j+1] for k, v in A['_stage_panel'].items()}
    small['_focus_picks'] = {}
    base = replace(rules, stage_accelerator=False, progressive_feedback='', max_gross=2.8,
                   margin_rate=0, maintenance=None, max_open=11)
    book = [[] for _ in A['days']]
    book[snap['calendar'].index(day)] = [forced(small, day, code, side)]
    ac, _ = R.E.simulate(small, book, base, {}, snap['end'])
    assert len(ac['trades']) == 1, (day, code)
    return ac['trades'][0]


def oracle(A, snap, rows, rules, mode, lev, full=True):
    """Small event account: future exit dates are explicit and diagnostic only."""
    days, codes = list(map(str, A['days'])), list(map(str, A['codes']))
    di, ci = {v:i for i,v in enumerate(days)}, {v:i for i,v in enumerate(codes)}
    starts, events, definitions = defaultdict(list), defaultdict(list), {}
    for g in snap['legs']:
        d, j = g['first'], ci[g['code']]
        end = g['peak'] if mode == 'peak' else next((k for k in range(g['peak']+1, len(days))
            if A['close'][k,j] < A['e9'][k,j]), len(days)-1)
        key = g['key']
        definitions[key] = dict(code=g['code'], day=days[d], side=1, end=end, segment=True,
                                order=forced(A, days[d], g['code']))
        starts[d].append(key)
    covered = {(g['first_date'], g['code']) for g in snap['legs']}
    if full:
        for r in rows:
            day, code = r['entry_date'], 'US.'+r['ticker']
            side = 1 if r['side']=='long' else -1
            if not day or (day, code) in covered:
                continue
            key = day+':'+code+':'+r['side']
            if key in definitions:
                continue
            t = unit_path(A, snap, rules, day, code, side)
            initial = t['executions'][0]['shares']
            definitions[key] = dict(code=code, day=day, side=side, end=di[t['exit']],
                                    segment=False, order=forced(A, day, code, side))
            starts[di[day]].append(key)
            for e in t['executions'][1:]:
                if e['action'] != 'end':
                    events[di[e['time']]].append((key, dict(e, shares=e['shares']/initial)))
    cash, held, trades, attempts, curve, curve_days = 1., {}, [], [], [], []
    costs = rules.buy_cost, rules.sell_cost
    def equity(d):
        return cash + sum(q['side']*q['size']*float(A['close'][d,ci[q['code']]]) for q in held.values())
    def gross(d):
        return sum(q['size']*float(A['close'][d,ci[q['code']]]) for q in held.values())
    def transact(q, d, shares, price, action):
        nonlocal cash
        buy = action in ('entry', 'add')
        fee = costs[0] if (q['side']>0)==buy else costs[1]
        flow = ((-q['side'] if buy else q['side'])-fee)*shares*price
        cash += flow
        q['cash'] += flow
        q['size'] += shares*(1 if buy else -1)
        if buy:
            q['invested'] += shares*price
        q['executions'].append(dict(time=days[d], action=action, price=price, shares=shares))
    def finish(key, d, price, why):
        q = held[key]
        transact(q, d, q['size'], price, why)
        q['exit'], q['why'], q['pnl'] = days[d], why, q['cash']
        q['days'] = d - di[q['entry']]
        q['ret'] = q['pnl']/q['initial_value']
        q['ret_invested'] = q['pnl']/q['invested']
        q['r'] = q['pnl']/q['unit']
        trades.append(q)
        del held[key]
    start_d = di['2024-01-02']
    for d in range(start_d, len(days)):
        if d > start_d:
            for q in held.values():
                if q['side'] < 0:
                    fee = q['size']*float(A['close'][d-1,ci[q['code']]])*rules.borrow_rate/252
                    cash -= fee
                    q['cash'] -= fee
            borrowing = max(0., sum(q['size']*float(A['close'][d-1,ci[q['code']]]) for q in held.values() if q['side']>0)-equity(d-1))
            cash -= borrowing*rules.margin_rate/252
        for key, e in events[d]:
            if key not in held:
                continue
            q = held[key]
            if e['action']=='add':
                continue  # extra unit paths are management only, no new capital allocation
            amount = min(q['size'], q['initial_shares']*e['shares'])
            if amount >= q['size']-1e-12:
                finish(key, d, e['price'], e['action'])
            else:
                transact(q, d, amount, e['price'], e['action'])
        for key in list(held):
            q, info = held[key], definitions[key]
            price = float(A['close'][d,ci[q['code']]])
            if not info['segment']:
                continue
            if d == info['end']:
                finish(key, d, price, 'oracle_'+mode)
            elif d > di[info['day']] and not q['added'] and q['cash']+q['size']*price*(1-rules.sell_cost)>0:
                eq = equity(d)
                amount = min(.30*eq/price-q['size'], (lev*eq-gross(d))/(price*(1+lev*rules.buy_cost)))
                if amount*price > .001*eq:
                    transact(q, d, amount, price, 'add')
                    q['added'] = True
        new_longs = 0
        for key in starts[d]:
            info = definitions[key]
            code, side = info['code'], info['side']
            reason = 'same_code' if any(q['code']==code for q in held.values()) else 'max_open' if len(held)>=11 else 'daily_long' if side>0 and new_longs>=4 else None
            eq, price, stop = equity(d), info['order'][3], info['order'][4]
            weight = .25 if info['segment'] else min(.30 if side>0 else .50, .005/(abs(price-stop)/price))
            fee = rules.buy_cost if side>0 else rules.sell_cost
            val = min(weight*eq, max(0., (lev*eq-gross(d))/(1+lev*fee)))
            if val <= .001*eq:
                reason = reason or 'risk_or_gross'
            attempts.append(dict(day=days[d], code=code, side=side, kind=info['order'][5], reason=reason or 'filled'))
            if reason:
                continue
            q = dict(code=code, side=side, kind=info['order'][5], entry=days[d], fill=price, stop=stop,
                     cash=0., size=0., invested=0., initial_value=val, initial_shares=val/price,
                     unit=val/price*abs(price-stop), executions=[], added=False)
            held[key] = q
            transact(q, d, val/price, price, 'entry')
            new_longs += side>0
        curve.append(equity(d))
        curve_days.append(days[d])
        assert curve[-1] > 0
    for key in list(held):
        q = held[key]
        # Engine-compatible final mark: virtual cost is in trade P&L, not the curve.
        finish(key, len(days)-1, float(A['close'][-1,ci[q['code']]]), 'end')
    return dict(curve=dict(days=curve_days,equity=curve),trades=trades,attempts=attempts)


def upper():
    A, snap, cfg, pins = setup()
    rows, ledger_sha = ledger()
    rules = close_short_rules(R.wf05_engine.Rules(**R.P.read(FLOW/'rounds/R034_DIAG/work/H4-L2.8-a.json')['rules']))
    B = with_etf(A)
    result = {}
    for full in (False, True):
        for mode in ('peak', 'post9'):
            for lev in (1., 2.8):
                key = ('complete' if full else 'segments')+'-'+mode+'-L'+str(lev).removesuffix('.0')
                ac = oracle(B, snap, rows, rules, mode, lev, full)
                record = summarize(B, snap, cfg, ac, rules)
                write('work/'+key+'.json', dict(account=ac,rules=asdict(rules)))
                result[key] = record
                print(key,record['score']['score'],record['layers']['annual']['all']['counts']['capture'],flush=True)
    write('upper.json', result)
    write('preflight.json',dict(frozen_inputs=pins,selection_ledger_sha256=ledger_sha,
        selection_rows=len(rows),dated_rows=sum(bool(r['entry_date']) for r in rows),
        holdout_replay=False,peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


CANDIDATES = ('E9', 'W25', 'W30', 'F30', 'D25')


def execution(rules, name):
    if name in ('H4', 'v5', 'B'):
        return rules
    result = replace(rules, trail='e9', stop_ema_only=False, stop_ema_buffer=-1.,
                     arm_trail_on_entry=True, proof_trail='', winner_ema_stop='', climax_exit=False)
    if name != 'E9':
        result = replace(result, winner_target_weight=.25 if name=='W25' else .30)
    if name in ('F30', 'D25'):
        result = replace(result, progressive_feedback='', stage_accelerator=False)
    return result


def execution_book(A, book, rules, name):
    if name not in ('F30', 'D25'):
        return book
    result = []
    for d, row in enumerate(book):
        orders = []
        for order in row:
            if order[2] > 0:
                fields = list(order)
                fields.extend([None] * max(0, 10-len(fields)))
                desired = .005 if name=='F30' else .25*abs(order[3]-order[4])/order[3]
                fields[9] = desired/rules.risk/float(A['e8_scale'][d])
                order = tuple(fields)
            orders.append(order)
        result.append(orders)
    return result


def candidates():
    A, snap, cfg, pins = setup()
    rows, digest = ledger()
    B = with_etf(A)
    evidence = {}
    refs = R.P.read(FLOW/'rounds/R034/evidence.json')
    for lev in ('L1', 'L2', 'L2.8'):
        rules = D.D.configuration(snap, cfg, 'H4', lev)
        native, meta, rules = D.D.native_book(A, snap, rules, 'H4')
        B['_focus_picks'] = A['_focus_picks']
        zero, zero_meta = full_book(B, snap, native, meta, rows)
        base0 = close_short_rules(rules)
        for name in ('H4', *CANDIDATES):
            evidence.setdefault(name, {})[lev] = {}
            for level, market, source, metadata, base in ((0, B, zero, zero_meta, base0), (2, A, native, meta, rules)):
                policy = execution(base, name)
                book = execution_book(market, source, policy, name)
                ac, track = R.E.simulate(market, book, policy, metadata, snap['end'])
                if name=='H4' and level==2:
                    assert not list(D.D.D.Q.differences(ac, D.D.D.load('H4', lev)['account']))
                row = summarize(market, snap, cfg, ac, policy, book)
                row['trigger_counts'] = {y: sum(len({e[1] for e in r if e[2]>0}) for d,r in enumerate(book)
                    if str(market['days'][d]).startswith(y)) for y in YEARS}
                row['trigger_daily'] = {str(market['days'][d]):len({e[1] for e in r if e[2]>0})
                    for d,r in enumerate(book) if str(market['days'][d])[:4] in YEARS}
                if level==2:
                    base_record = refs['v5'] if lev=='L2.8' else refs['v5']['profiles'][lev]
                    row['decision'] = R.scoring.accept_by_score(row['measured'], base_record['measured'], cfg)
                    row['increment_without_top1'] = R.rflow_credibility.without_top(ac, D.D.D.load('v5',lev)['account'])
                write(f'work/{name}-{lev}-level{level}.json', dict(account=ac,rules=asdict(policy)))
                evidence[name][lev][str(level)] = row
                print('execution',name,lev,level,row['score']['score'],row['layers']['annual']['all']['counts']['capture'],flush=True)
                del ac, track
    write('execution.json', evidence)
    write('candidate_checks.json', dict(frozen_inputs=pins,selection_ledger_sha256=digest,
        upper_80_reachable=True,level0_qualified=[n for n in CANDIDATES if evidence[n]['L2.8']['0']['score']['score']>=80],
        g1={},holdout=None,peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('upper', 'candidates'))
    globals()[parser.parse_args().action]()
