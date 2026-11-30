"""Second arithmetic path and real truncated execution for R037."""
from collections import defaultdict
from collections import Counter
from dataclasses import asdict
import argparse
import math
import resource
import sys
import warnings

import numpy as np

from studies.martin_luk.flow import r037_execute as X, r035_values as V, r036_check as C
from studies.martin_luk.flow.r029_verify import events

D,P,R,OUT=X.D,X.P,X.R,X.OUT


def numbers():
    A,snap,cfg,pins=D.setup()
    B=P.with_etf(A)
    evidence=R.P.read(OUT/'execution.json')
    result={}
    for name,profiles in evidence.items():
        for lev,levels in profiles.items():
            for level,row in levels.items():
                key=f'{name}-{lev}-level{level}'
                saved=R.P.read(OUT/f'work/{key}.json')
                market=B if level=='0' else A
                with warnings.catch_warnings(),np.errstate(all='ignore'):
                    warnings.simplefilter('ignore',RuntimeWarning)
                    value=V.measure(market,saved['account'],saved['rules'],snap['legs'],cfg)
                score,annual=C.score(saved['account'],value,snap['legs'],cfg)
                C.close(score,row['score']['score'])
                for y in P.YEARS:
                    for k in ('inside','outside','return','inside_return','outside_return'):
                        C.close(value['annual'][y][k],row['attribution'][y][k])
                    for k,v in annual[y]['parts'].items():
                        C.close(v,row['score']['annual'][y]['parts'][k]['score'])
                for g in row['layers']['segments']:
                    C.close(value['captures'][g['key']]['capture'],g['capture'])
                caught=sum(g['capture']>=.5 for g in value['captures'].values())
                assert caught==row['layers']['annual']['all']['counts']['capture']
                old=R.P.read(D.BASE/f'work/D25-{lev}-level{level}.json')['rules']
                for field in ('management_by_kind','risk','risk_scale','short_trims','short_max_days',
                              'short_trim_day','short_trim_day_frac','borrow_rate','winner_margin'):
                    assert saved['rules'][field]==old[field],(key,field)
                result[key]=dict(score=score,annual=annual,capture=caught,values=value['annual'])
                print('independent',key,score,caught,flush=True)
    P.write('independent_values.json',dict(cases=result,frozen_inputs=pins,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


def accounting():
    A,snap,cfg,pins=D.setup()
    A=P.with_etf(A)
    ledger,_=P.ledger()
    losses={(r['entry_date'],'US.'+r['ticker']) for r in ledger
            if r['entry_date'] and r['side']=='long' and
            (r['r_multiple'].startswith('-') or any(word in r['note'] for word in ('loss','(-10%)','stopped')))
            and sum(s['entry_date']==r['entry_date'] and s['ticker']==r['ticker'] for s in ledger)==1}
    days=list(map(str,A['days']))
    di={d:i for i,d in enumerate(days)}
    ci={c:j for j,c in enumerate(map(str,A['codes']))}
    diagnostic=R.P.read(OUT/'diagnosis.json')['cases']
    checked={}
    for name in ('H4','D25'):
        saved=R.P.read(D.BASE/f'work/{name}-L2.8-level0.json')
        ac,rules=saved['account'],saved['rules']
        expected=diagnostic[name]['accounting']
        details=[]
        fees=defaultdict(float)
        short_fees=defaultdict(float)
        for i,t in enumerate(ac['trades']):
            lo,hi=di[t['entry']],di[t['exit']]+1
            delta,cash,cost=(np.zeros(hi-lo) for _ in range(3))
            for e in t['executions']:
                if e['action']=='end':
                    continue
                k=di[e['time']]-lo
                buy=e['action'] in ('entry','add')
                delta[k]+=e['shares']*(1 if buy else -1)
                cash[k]+=e['shares']*e['price']*(-t['side'] if buy else t['side'])
                rate=rules['buy_cost'] if (t['side']>0)==buy else rules['sell_cost']
                cost[k]+=e['shares']*e['price']*rate
            held=np.cumsum(delta)
            held[np.abs(held)<1e-10]=0.
            close=np.array(A['close'][lo:hi,ci[t['code']]],float)
            for k in range(1,len(close)):
                if not np.isfinite(close[k]):
                    close[k]=close[k-1]
            gross_changes=np.diff(np.r_[0.,np.cumsum(cash)+t['side']*held*close])
            unit=t['executions'][0]['shares']*abs(t['fill']-t['stop'])
            buckets=defaultdict(float)
            for k,pnl in enumerate(gross_changes):
                d=lo+k
                y=days[d][:4]
                if y not in P.YEARS:
                    continue
                if t['side']<0 and k:
                    short_fees[y]+=held[k-1]*close[k-1]*rules['borrow_rate']/252
                legs=[g for g in snap['legs'] if t['side']>0 and g['code']==t['code']]
                if any(g['first']<=d<=g['peak'] for g in legs):
                    continue
                fees[y]+=cost[k]
                if t['side']<0:
                    arm='e'
                elif (t['entry'],t['code']) in losses:
                    arm='d'
                elif any(g['peak']<d for g in legs):
                    peak=max(g['peak'] for g in legs if g['peak']<d)
                    arm='a' if lo<=peak else 'b'
                else:
                    arm='c' if legs else 'other'
                buckets[y,arm]+=float(pnl)
            for (y,arm),amount in buckets.items():
                details.append(dict(id=i,year=y,category=arm,amount=amount,r=amount/unit))
        assert len(details)==len(expected['trades'])
        for t in details:
            other=next(e for e in expected['trades'] if all(e[k]==t[k] for k in ('id','year','category')))
            C.close(t['amount'],other['amount'])
            C.close(t['r'],other['r'])
        for y,a in expected['annual'].items():
            C.close(fees[y],a['fees_outside'])
            C.close(short_fees[y],a['borrow'])
            for arm,g in a['groups'].items():
                ts=[t for t in details if t['year']==y and t['category']==arm]
                assert len(ts)==g['n']
                C.close(sum(t['amount'] for t in ts),g['amount'])
                C.close(sum(t['r'] for t in ts)/len(ts),g['mean_r'])
        checked[name]=dict(checked_details=len(details),fees=dict(fees),borrow=dict(short_fees))
    P.write('independent_accounting.json',dict(cases=checked,frozen_inputs=pins,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


def prefixes():
    A,snap,cfg,pins=D.setup()
    del A
    rows,_=P.ledger()
    results=[]
    for cut in ('2024-09-30','2025-09-30'):
        stop=snap['calendar'].index(cut)+1
        short=dict(snap,calendar=snap['calendar'][:stop],counts=snap['counts'][:stop],
            qqq=snap['qqq'][:stop],end=cut,picks={k:v for k,v in snap['picks'].items() if int(k)<stop},
            legs=[dict(g,peak=min(g['peak'],stop-1)) for g in snap['legs'] if g['first']<stop])
        short['qqq_ohlcv']={k:v[:stop] if isinstance(v,list) else v for k,v in snap['qqq_ohlcv'].items()}
        A=R.E.market(short)
        A.update(X.rflow_strength.signals(A))
        B=P.with_etf(A)
        B.update(X.rflow_strength.signals(B))
        rules=P.D.D.configuration(short,cfg,'H4','L2.8')
        selected=R.P.read(P.FLOW/'rounds/R029/work/selection-picks-H4.json')['picks']
        picks={short['calendar'][int(k)]:v for k,v in selected.items() if int(k)<stop}
        native,metadata=P.D.D.D.L.entry_book(A,picks,rules)
        A['_focus_picks']=B['_focus_picks']=picks
        native,rules=R.rflow_shorts.build(A,short['panel'],native,rules,short['short_mode'],
                                        max_daily=short.get('short_daily_limit',1))
        dated=[r for r in rows if not r['entry_date'] or r['entry_date']<=cut]
        zero,zero_meta=P.full_book(B,short,native,metadata,dated)
        for name in X.CANDIDATES:
            for level,market,source,meta,base in (
                ('0',B,zero,zero_meta,P.close_short_rules(rules)),('2',A,native,metadata,rules)):
                management=X.policy(base,name)
                book=P.execution_book(market,source,management,'D25')
                ac,_=R.E.simulate(market,book,management,meta,cut)
                full=R.P.read(OUT/f'work/{name}-L2.8-level{level}.json')['account']
                assert not list(P.D.D.D.Q.differences(events(ac,cut),events(full,cut))),(name,cut,level)
                np.testing.assert_allclose(ac['curve']['equity'],[v for d,v in zip(full['curve']['days'],full['curve']['equity']) if d<=cut],rtol=1e-8,atol=1e-9)
                results.append([name,cut,level])
                print('prefix',name,cut,level,flush=True)
        del A,B
    P.write('prefix_checks.json',dict(cases=results,frozen_inputs=pins,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


def constraints():
    A,snap,cfg,pins=D.setup()
    B=P.with_etf(A)
    ledger,_=P.ledger()
    rules=P.D.D.configuration(snap,cfg,'H4','L2.8')
    native,meta,rules=P.D.D.native_book(A,snap,rules,'H4')
    B['_focus_picks']=A['_focus_picks']
    book,metadata=P.full_book(B,snap,native,meta,ledger)
    checked={}
    for name in ('H4','D25'):
        management=P.execution(P.close_short_rules(rules),name)
        offered=P.execution_book(B,book,management,name)
        observer=(P.D.WObserver if name=='D25' else P.D.D.Observer)(B)
        sys.setprofile(observer)
        try:
            ac,_=R.E.simulate(B,offered,management,metadata,snap['end'])
        finally:
            sys.setprofile(None)
        expected=R.P.read(D.BASE/f'work/{name}-L2.8-level0.json')['account']
        assert not list(P.D.D.D.Q.differences(ac,expected)),name
        checked[name]=dict(rows=observer.rows,annual={y:dict(
            calls=sum(r['day'].startswith(y) for r in observer.rows),
            filled=sum(r['day'].startswith(y) and r['status']=='filled' for r in observer.rows),
            bindings=dict(Counter(k for r in observer.rows if r['day'].startswith(y) for k in r['binding']))) for y in P.YEARS})
    P.write('constraint_checks.json',dict(cases=checked,frozen_inputs=pins,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=('numbers','accounting','prefixes','constraints'))
    globals()[parser.parse_args().action]()
