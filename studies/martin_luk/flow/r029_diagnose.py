"""Replay frozen R028 policies with read-only Python-frame sizing observation."""
import argparse
from collections import Counter, defaultdict
from dataclasses import asdict
import inspect
import json
import math
import os
from pathlib import Path
import resource
import shutil
import sys

import numpy as np
from studies.martin_luk.flow import r026_report as R
from studies.martin_luk import rflow_likelihood as L

FLOW = R.FLOW
OUT = FLOW/'rounds/R029'
OLD = FLOW/'rounds/R028'


def write(path, value):
    if shutil.disk_usage(OUT).free < 2*1024**3:
        raise RuntimeError('Disk free space is below 2 GiB')
    R.write(path, value)


def inputs():
    expanded = R.P.read(OLD/'work/plan-expanded.json')
    directory = Path(expanded['_rflow']['inputs'])
    snap = R.P.read(directory/'selection-inputs.json')
    assert snap['end'] == '2025-12-31' and snap['calendar'][-1] == snap['end']
    return directory, snap


def guard(directory):
    """No network, full-period data, or writes outside the new diagnostic output."""
    def check(event, args):
        if event in ('socket.connect', 'socket.bind', 'socket.getaddrinfo', 'subprocess.Popen', 'os.system'):
            raise PermissionError('Offline single-process diagnostic')
        if event != 'open' or isinstance(args[0], int):
            return
        path = Path(os.fsdecode(args[0])).resolve()
        writing = args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        if writing and not path.is_relative_to(OUT):
            raise PermissionError('Only R029 outputs are writable')
        if not writing and ('holdout' in str(path).lower() or path.is_relative_to(R.P.ROOT/'data')):
            raise PermissionError('Only selection-period copies are readable')
        if not writing and path.suffix in ('.npy', '.npz') and not path.is_relative_to(directory):
            raise PermissionError('Only pinned selection arrays are readable')
    sys.addaudithook(check)


class SizingObserver:
    """Observe locals without modifying orders, risk arithmetic, or engine source."""
    def __init__(self, A):
        self.A, self.opens, self.adds = A, [], []
        source, start = inspect.getsourcelines(R.wf05_engine.simulate)
        self.before_caps = start + next(i for i,s in enumerate(source) if 'shares = min(shares, (q.management.max_position' in s)
        self.before_risk = start + next(i for i,s in enumerate(source) if "status, stop = 'budget_rejected'" in s)
        self.pending = {}

    def __call__(self, frame, event, arg):
        if frame.f_code.co_filename != R.wf05_engine.simulate.__code__.co_filename:
            return None
        name = frame.f_code.co_name
        if name not in ('open_pos', 'try_proof'):
            return None
        v = frame.f_locals
        if name == 'open_pos' and event == 'return':
            row = dict(day=str(self.A['days'][v['d']]), code=str(self.A['codes'][v['j']]),
                       side=v['side'], filled=bool(arg), return_line=frame.f_lineno)
            for key in ('equity', 'frac', 'risk', 'width', 'cap', 'room', 'val', 'size_risk'):
                if key in v: row[key] = v[key]
            if 'frac' in v:
                eq = v['equity']
                limits = dict(risk_sizing=v['frac']*eq/v['width'], single_cap=v['cap']*eq,
                              gross_limit=v['room'])
                row.update(limits=limits, binding=[k for k,x in limits.items() if math.isclose(x,v['val'],abs_tol=1e-10)],
                    e8=float(self.A['e8_scale'][v['d']]), initial_fraction=v['val']/eq,
                    one_r_fraction=v['frac']/v['risk'], two_width=v['width']>v['risk']+1e-12,
                    feedback=v.get('feedback'), stage=v.get('stage_factor'))
            self.opens.append(row)
        if name == 'try_proof':
            key = id(frame)
            if event == 'line' and frame.f_lineno == self.before_caps:
                q, price, eq = v['q'], v['price'], v['eq']
                self.pending[key] = dict(day=str(self.A['days'][v['d']]),code=str(self.A['codes'][q.j]),
                    entry=str(self.A['days'][q.d0]), phase='confirm' if v['first'] else 'pyramid',
                    desired=v['shares'], price=price, equity=eq,
                    single_cap=(q.management.max_position*eq-q.size*price)/(price*(1+q.management.max_position*v['rules'].buy_cost)),
                    gross_limit=(v['rules'].max_gross*eq-v['gross'](v['d']))/(price*(1+v['rules'].max_gross*v['rules'].buy_cost)),
                    risk_budget=q.risk_budget)
            if event == 'line' and frame.f_lineno == self.before_risk and key in self.pending:
                self.pending[key]['before_risk'] = v['shares']
            if event == 'return' and key in self.pending:
                row = self.pending.pop(key)
                row.update(shares=v['shares'],status=v['status'],stop=v['stop'])
                row['binding'] = [k for k in ('single_cap','gross_limit')
                    if row[k] < row['desired']-1e-10 and math.isclose(row[k],row['before_risk'],abs_tol=1e-10)]
                if row['shares'] < row['before_risk']-1e-10: row['binding'].append('risk_budget')
                self.adds.append(row)
        return self


def replay(label, leverage):
    directory, snap = inputs()
    cfg = R.profile.load(FLOW, selection_only=True)
    guard(directory)
    A = R.E.market(snap)
    base = R.wf05_engine.Rules(**{k:v for k,v in snap['merge_rules'].items() if k in R.E.RULE_FIELDS})
    base = R.capital.candidate_rules(base,cfg['capital'],leverage)
    selected = snap['picks'] if label == 'v5' else R.P.read(OLD/f'work/selection-picks-{label}.json')['picks']
    picks = {snap['calendar'][int(k)]:v for k,v in selected.items()}
    if label == 'v5': book,_,base,metadata = R.wf02_joint.build(A,picks,base)
    else: book,metadata = L.entry_book(A,picks,base)
    A['_focus_picks'] = picks
    if snap.get('short_mode'):
        book,base = R.rflow_shorts.build(A,snap['panel'],book,base,snap['short_mode'],max_daily=snap.get('short_daily_limit',1))
    observer = SizingObserver(A)
    sys.settrace(observer)
    try: account,track = R.E.simulate(A,book,base,metadata,snap['end'])
    finally: sys.settrace(None)
    measured,_ = R.E.measured_record(A,dict(snap,picks=selected),picks,base,book,account,snap['legs'],cfg)
    expected = R.P.read(OLD/'evidence.json')[label]
    if leverage != 'L2.8': expected = expected['profiles'][leverage]
    from studies.martin_luk.flow.flowfix_20261113 import differences
    assert not list(differences(expected['measured']['annual'],measured['annual']))
    if leverage == 'L2.8':
        original = R.P.read(R.P.ACCOUNT)['candidate'] if label=='v5' else R.P.read(OLD/f'work/selection-account-{label}.json')['candidate']
        assert not list(differences(original,account))
    write(OUT/f'work/diagnostic-{label}-{leverage}.json',dict(account=account,track=track,
        opens=observer.opens,adds=observer.adds,rules=asdict(base),measured=measured,
        score=R.scoring.match_score(measured,cfg),source_sha256=R.B.sha(__file__),engine_sha256=R.B.sha(R.wf05_engine.simulate.__code__.co_filename),
        matching_previous=True,peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))
    print(label,leverage,'replay matches; opens/adds',len(observer.opens),len(observer.adds),flush=True)


def daily_rows(A, account, rules):
    events = defaultdict(list)
    for t in account['trades']:
        for e in t['executions']:
            if e['action']!='end': events[e['time']].append((t,e))
    di={str(d):i for i,d in enumerate(A['days'])};ci={str(c):j for j,c in enumerate(A['codes'])}
    held=defaultdict(float); rows=[]
    for day,eq in zip(account['curve']['days'],account['curve']['equity']):
        for t,e in events[day]: held[t['code'],t['side']]+=e['shares']*(1 if e['action'] in ('entry','add') else -1)
        held={k:s for k,s in held.items() if abs(s)>1e-10};held=defaultdict(float,held)
        gross=net=0.
        for (code,side),shares in held.items():
            d,j=di[day],ci[code]
            while not np.isfinite(A['close'][d,j]): d-=1
            value=shares*float(A['close'][d,j]);gross+=value;net+=side*value
        rows.append(dict(day=day,equity=eq,gross=gross/eq,positions=len(held),
            free_slots=max(0,rules['max_open']-len(held)),cash=eq-net,cash_fraction=(eq-net)/eq,
            leverage_headroom=rules['max_gross']-gross/eq,e8=float(A['e8_scale'][di[day]])))
    return rows


def trade_parts(A,t,rules,legs):
    di={str(d):i for i,d in enumerate(A['days'])};j=list(map(str,A['codes'])).index(t['code'])
    events=defaultdict(list)
    for e in t['executions']:
        if e['action']!='end': events[e['time']].append(e)
    shares=last_mark=0.;last_price=None;parts=defaultdict(float)
    for d in range(di[t['entry']],di[t['exit']]+1):
        day=str(A['days'][d]);cash=0.
        if t['side']<0 and shares: cash-=rules['borrow_rate']/252*shares*last_price
        for e in events[day]:
            buy=e['action'] in ('entry','add');shares+=e['shares']*(1 if buy else -1)
            fee=rules['buy_cost'] if (t['side']>0)==buy else rules['sell_cost']
            cash+=(-t['side'] if buy else t['side'])*e['shares']*e['price']-fee*e['shares']*e['price']
        if abs(shares)<1e-10:shares=0.
        price=float(A['close'][d,j])
        if math.isfinite(price):last_price=price
        mark=t['side']*shares*last_price if shares else 0.
        pnl=cash+mark-last_mark;last_mark=mark
        leg=next((g for g in legs if g['code']==t['code'] and g['first']<=d<=g['peak']),None) if t['side']>0 else None
        parts[leg['key'] if leg else 'outside']+=pnl
    fee=sum(e['shares']*e['price']*(rules['sell_cost'] if t['side']>0 else rules['buy_cost']) for e in t['executions'] if e['action']=='end')
    parts['outside']-=fee
    assert math.isclose(sum(parts.values()),t['pnl'],abs_tol=1e-8,rel_tol=1e-7)
    return parts


def analyse():
    directory,snap=inputs();guard(directory);A=R.E.market(snap)
    di={str(d):i for i,d in enumerate(A['days'])};summary={};details={};shared=[]
    for label in ('v5','L1','L2','L4'):
        summary[label]={}
        for lev in ('L1','L2','L2.8'):
            saved=R.P.read(OUT/f'work/diagnostic-{label}-{lev}.json');account=saved['account'];rules=saved['rules']
            daily=daily_rows(A,account,rules)
            np.testing.assert_allclose([r['gross'] for r in daily],saved['track']['gross'],atol=1e-8,rtol=1e-8)
            sizing={(r['day'],r['code'],r['side']):r for r in saved['opens'] if r['filled']}
            groups={k:defaultdict(lambda:dict(n=0,net_r=0.,outside_pnl=0.)) for k in ('rank','e8','month','side')}
            segment=defaultdict(list)
            for t in account['trades']:
                p=trade_parts(A,t,rules,snap['legs']);row=sizing[t['entry'],t['code'],t['side']]
                for key,value in p.items():
                    if key!='outside': segment[key].append(dict(trade=t,sizing=row,segment_pnl=value))
                unit=t['pnl']/t['r'] if abs(t['r'])>1e-12 else next(e['shares']*e['price']*t['risk_pct'] for e in t['executions'] if e['action']=='entry')
                attempt=next(a for a in account['attempts'] if a['day']==t['entry'] and a['code']==t['code'] and a['kind']==t['kind'] and a['reason']=='filled')
                rank=attempt['priority'][1][0]+1 if label!='v5' and t['side']>0 else 'v5_native' if t['side']>0 else 'short'
                for key,value in [('rank',str(rank)),('e8',str(row['e8'])),('month',t['entry'][:7]),('side',str(t['side']))]:
                    g=groups[key][value];g['n']+=1;g['net_r']+=p['outside']/unit;g['outside_pnl']+=p['outside']
            annual={}
            for year in ('2024','2025'):
                days=[r for r in daily if r['day'].startswith(year)]
                opens=[r for r in saved['opens'] if r['day'].startswith(year)]
                adds=[r for r in saved['adds'] if r['day'].startswith(year)]
                annual[year]=dict(daily={k:float(np.mean([r[k] for r in days])) for k in ('gross','positions','free_slots','cash','cash_fraction')},
                    peak_gross=max(r['gross'] for r in days),e8_days=dict(Counter(r['e8'] for r in days)),
                    attempts=dict(Counter(a['reason'] for a in account['attempts'] if a['day'].startswith(year))),
                    entries=dict(Counter(k for r in opens if r['filled'] for k in r['binding'])),
                    two_width=sum(r.get('two_width',False) for r in opens if r['filled'] and r['side']>0),
                    long_fills=sum(r['filled'] and r['side']>0 for r in opens),
                    mean_requested_risk=float(np.mean([r['frac'] for r in opens if r['filled'] and r['side']>0])),
                    adds=dict(Counter(k for r in adds for k in r['binding'])),add_status=dict(Counter(r['status'] for r in adds)))
            summary[label][lev]=dict(annual=annual,outside=groups,score=saved['score'],measured=saved['measured'])
            details[label,lev]=segment
            write(OUT/f'daily-{label}-{lev}.json',daily)
        print('analysed',label,flush=True)
    for label in ('L1','L2','L4'):
        for lev in ('L1','L2','L2.8'):
            for leg in snap['legs']:
                key=leg['key'];base=details['v5',lev].get(key,[]);other=details[label,lev].get(key,[])
                if not base or not other: continue
                cells={}
                for name,rows in [('v5',base),(label,other)]:
                    trades=[r['trade'] for r in rows]
                    eq=dict(zip(R.P.read(OUT/f'work/diagnostic-{name}-{lev}.json')['account']['curve']['days'],R.P.read(OUT/f'work/diagnostic-{name}-{lev}.json')['account']['curve']['equity']))
                    peak=0.
                    for r in rows:
                        t=r['trade'];shares=0.;events=defaultdict(list)
                        for e in t['executions']:events[e['time']].append(e)
                        for d in range(di[t['entry']],di[t['exit']]+1):
                            day=str(A['days'][d])
                            for e in events[day]:
                                if e['action']!='end':shares+=e['shares']*(1 if e['action'] in ('entry','add') else -1)
                            if leg['first']<=d<=leg['peak']:
                                peak=max(peak,shares*float(A['close'][d,list(map(str,A['codes'])).index(t['code'])])/eq[day])
                    cells[name]=dict(entries=[t['entry'] for t in trades],initial=[r['sizing']['initial_fraction'] for r in rows],
                        adds=sum(e['action']=='add' for t in trades for e in t['executions']),max_fraction=peak,
                        exits=[t['exit'] for t in trades],r=[t['r'] for t in trades],segment_pnl=sum(r['segment_pnl'] for r in rows))
                shared.append(dict(candidate=label,leverage=lev,key=key,accounts=cells))
    write(OUT/'diagnosis.json',dict(summary=summary,shared_segments=shared,holdout_used=False,
        engine_unchanged=True,peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=['replay','analyse'])
    parser.add_argument('--label');parser.add_argument('--leverage');args=parser.parse_args()
    if args.action=='replay':replay(args.label,args.leverage)
    else:analyse()
