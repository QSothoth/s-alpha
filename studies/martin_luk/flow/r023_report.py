"""Selection-only R023 report evidence, streamed by trade and capital profile."""
import argparse
from collections import defaultdict
from dataclasses import asdict
import json
import math
from pathlib import Path
import resource

import numpy as np

from studies.martin_luk import rflow_evaluator as E, rflow_lifecycle as L, rflow_shorts, wf02_joint, wf05_engine
from studies.martin_luk.workflow import capital
from studies.trader_replication.rflow import profile, rounds, scoring
from .r023_audit import distribution

FLOW = Path(__file__).resolve().parent


def attribution(A, account, rules, legs):
    """Daily cash flows and marks; financing remains an explicit account residual."""
    days = list(map(str,A['days']))
    di = {d:i for i,d in enumerate(days)}
    ci = {str(c):j for j,c in enumerate(A['codes'])}
    segments = defaultdict(list)
    for leg in legs:
        segments[leg['code']].append((leg['first'],leg['peak']))
    contributions = {y:[] for y in ('2024','2025')}
    parts = {y:dict(inside=0.,outside=0.) for y in contributions}
    for t in account['trades']:
        events = defaultdict(list)
        for e in t['executions']:
            if e['action'] != 'end': events[e['time']].append(e)
        shares, last_mark, last_price = 0.,0.,None
        annual = dict.fromkeys(contributions,0.)
        j,side = ci[t['code']],t['side']
        for d in range(di[t['entry']],di[t['exit']]+1):
            day,cash = days[d],0.
            if side < 0 and shares:
                cash -= rules.get('borrow_rate',0.)/252*shares*last_price
            for e in events[day]:
                buy = e['action'] in ('entry','add')
                shares += e['shares'] if buy else -e['shares']
                fee = rules['buy_cost'] if (side > 0) == buy else rules['sell_cost']
                cash += (-side if buy else side)*e['shares']*e['price'] - fee*e['shares']*e['price']
            if abs(shares)<1e-10: shares=0.
            price = float(A['close'][d,j])
            if math.isfinite(price): last_price=price
            mark = side*shares*last_price if shares else 0.
            pnl = cash+mark-last_mark
            annual[day[:4]] += pnl
            inside = side > 0 and any(a<=d<=b for a,b in segments[t['code']])
            parts[day[:4]]['inside' if inside else 'outside'] += pnl
            last_mark=mark
        end_fee=sum(e['shares']*e['price']*(rules['sell_cost'] if side>0 else rules['buy_cost'])
                    for e in t['executions'] if e['action']=='end')
        if not math.isclose(sum(annual.values()),t['pnl']+end_fee,abs_tol=1e-8,rel_tol=1e-7):
            raise ValueError('trade attribution mismatch')
        for y,value in annual.items():
            contributions[y].append(dict(code=t['code'],entry=t['entry'],side=side,pnl=value))
    prior=1.
    for y,row in parts.items():
        eq=[v for day,v in zip(account['curve']['days'],account['curve']['equity']) if day.startswith(y)]
        net=eq[-1]-prior
        row['financing_residual']=net-row['inside']-row['outside']
        row['return']=net/prior
        row['inside_return']=row['inside']/prior
        row['outside_return']=row['outside']/prior
        row['residual_return']=row['financing_residual']/prior
        row['outside_share']=row['outside']/(row['inside']+row['outside']) if row['inside']+row['outside'] else None
        ordered=sorted(contributions[y],key=lambda t:-t['pnl'])
        row['top3_share']=sum(t['pnl'] for t in ordered[:3])/net if net else None
        row['without_top1_return']=(net-max(0.,ordered[0]['pnl']))/prior
        row['top3']=ordered[:3]
        prior=eq[-1]
    return parts


def behaviour(saved,A):
    rec=saved['candidate']
    risks={(r['code'],r['day']):r['requested_risk'] for r in saved['risk_track']['long_risks']}
    longs=[t for t in rec['trades'] if t['side']>0]
    fractions=defaultdict(list)
    for t in longs:
        risk=risks[t['code'],t['entry']]
        eq=t['risk_budget']/(2*risk)
        entry=next(e for e in t['executions'] if e['action']=='entry')
        fractions[t['entry'][:4]].append(entry['shares']*entry['price']/eq)
    by_code=defaultdict(list)
    for t in longs: by_code[t['code']].append(t)
    di={str(d):i for i,d in enumerate(A['days'])}
    rebuys,within10=0,0
    for trades in by_code.values():
        trades.sort(key=lambda t:(t['entry'],t['exit']))
        for i,t in enumerate(trades):
            if t['why'] not in ('stop','gap_stop','close_stop'): continue
            later=next((u for u in trades[i+1:] if u['entry']>t['exit']),None)
            if later:
                rebuys+=1
                within10+=di[later['entry']]-di[t['exit']]<=10
    profitable,rotated=0,0
    for t in longs:
        if t['why']!='rotate': continue
        rotated+=1
        size,avg=0.,0.
        for e in t['executions']:
            if e['action'] in ('entry','add'):
                avg=(size*avg+e['shares']*e['price'])/(size+e['shares'])
                size+=e['shares']
            elif e['action']=='rotate': profitable+=e['price']>avg
            else: size-=e['shares']
    return dict(initial={y:distribution(v) for y,v in fractions.items()},
        stop_then_rebuy=rebuys,stop_then_rebuy_10=within10,
        rotated=rotated,currently_profitable_rotate=profitable,
        attempts=dict((reason,sum(a['reason']==reason for a in rec['attempts']))
                      for reason in sorted({a['reason'] for a in rec['attempts']})),
        native_max_open={y:sum(a['day'].startswith(y) and a['kind'].startswith('ie47') and a['reason']=='max_open'
                               for a in rec['attempts']) for y in ('2024','2025')})


def roster_economics(A,base,legs):
    eligible=A['_roster'] if '_roster' in A else L.roster(A)
    A['_roster']=eligible
    empty=[[] for _ in A['days']]
    rules=E.configured_rules(base,{'trade':{'historical_roster':True}})
    book=L.build(A,empty,{},rules)
    rows=defaultdict(list)
    for d,orders in enumerate(book):
        if not str(A['days'][d]).startswith(('2024','2025')): continue
        for e in orders:
            j,fill,stop=e[1],e[3],e[4]
            price,why=float(A['close'][-1,j]),'end'
            for k in range(d+1,len(A['days'])):
                if A['low'][k,j]<=stop:
                    price,why=min(float(A['open'][k,j]),stop),'stop';break
                if A['close'][k,j]<A['e9'][k,j]:
                    price,why=float(A['close'][k,j]),'ema9';break
            if not math.isfinite(price):
                raise ValueError('unpriced roster trial')
            gross=(price-fill)/(fill-stop)
            net=(price*(1-base.sell_cost)-fill*(1+base.buy_cost))/(fill-stop)
            rows[str(A['days'][d])[:4]].append(dict(r=gross,net_r=net,why=why))
    facts={}
    for y,items in rows.items():
        closed=[r for r in items if r['why']!='end']
        n=max(1,math.ceil(len(closed)*.01))
        ranked=sorted(closed,key=lambda r:-r['net_r'])
        facts[y]=dict(signals=len(items),closed=len(closed),end=len(items)-len(closed),
            mean_r=float(np.mean([r['r'] for r in closed])),
            net_mean_r=float(np.mean([r['net_r'] for r in closed])),
            removed_top1pct=n,net_mean_without_top1pct=float(np.mean([r['net_r'] for r in ranked[n:]])))
    coverage=[]
    for leg in legs:
        j=list(map(str,A['codes'])).index(leg['code'])
        coverage.append(dict(key=leg['key'],in_roster=bool(eligible[leg['first'],j])))
    return dict(size=distribution([int(eligible[d].sum()) for d,day in enumerate(A['days'])
                                  if str(day).startswith(('2024','2025'))]),
                coverage=coverage,covered=sum(r['in_roster'] for r in coverage),trials=facts)


def run(rid):
    folder=FLOW/'rounds'/rid
    state=rounds.state(FLOW)
    cfg=profile.load(FLOW,selection_only=True)
    plan=profile.read(folder/'plan.json')
    snapshot=profile.read(rounds.input_path(FLOW,state['rounds'][rid])/'selection-inputs.json')
    if snapshot['end']!='2025-12-31' or not plan.get('selection_only'):
        raise ValueError('R023 evidence requires selection-only inputs')
    A=E.market(snapshot)
    picks=A['_focus_picks']
    base=capital.candidate_rules(wf05_engine.Rules(**snapshot['merge_rules']),cfg['capital'],'L2.8')
    native,_,base,metadata=wf02_joint.build(A,picks,base)
    native=E.watch_book(A,native,picks,snapshot.get('merge_watch_retry'))
    result=profile.read(folder/'result.json')
    accounts={}
    baseline_path=FLOW/'rounds/R020/work/selection-account-M2.json'
    for name,change in [('v5',{}),*plan['candidates'].items()]:
        saved=profile.read(baseline_path if name=='v5' else folder/'work'/f'selection-account-{name}.json')
        rules=E.configured_rules(base,change)
        book,policy=native,rules
        if snapshot.get('short_mode'):
            book,policy=rflow_shorts.build(A,snapshot['panel'],native,rules,snapshot['short_mode'],
                                            max_daily=snapshot.get('short_daily_limit',1))
        facts=dict(attribution=attribution(A,saved['candidate'],asdict(policy),snapshot['legs']),
                   behaviour=behaviour(saved,A),profiles={})
        for lev in ('L1','L2','L2.8'):
            if lev=='L2.8':
                measured=(result['candidates'][name]['record'] if name!='v5' else result['candidates']['L1']['reference'])
            else:
                trial_rules=capital.candidate_rules(policy,cfg['capital'],lev,'weakest_first')
                account,_=E.simulate(A,book,trial_rules,metadata,snapshot['end'])
                measured,_=E.measured_record(A,snapshot,picks,trial_rules,book,account,snapshot['legs'],cfg)
            facts['profiles'][lev]=dict(score=scoring.match_score(measured,cfg)['score'],annual=measured['annual'])
        accounts[name]=facts
        print('measured',name,flush=True)
    return dict(accounts=accounts,roster=roster_economics(A,base,snapshot['legs']),
                peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)


def main():
    parser=argparse.ArgumentParser();parser.add_argument('round');args=parser.parse_args()
    out=FLOW/'rounds'/args.round/'report-evidence.json'
    if out.exists(): raise ValueError('report evidence already exists')
    value=run(args.round)
    profile.write(out,value)
    print('wrote',out,flush=True)


if __name__=='__main__':main()
