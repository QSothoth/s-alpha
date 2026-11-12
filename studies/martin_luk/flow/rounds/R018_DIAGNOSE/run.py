"""Selection-only retrospective exit diagnostics; not a trading strategy."""
import inspect, json, math
from collections import defaultdict
from pathlib import Path
import numpy as np
from studies.martin_luk import rflow_evaluator as E, rflow_shorts, wf02_joint, wf05_engine
from studies.martin_luk.flow.rounds.R003.reconciliation.recalculate import compare
from studies.martin_luk.workflow import adapter as D, capital
from studies.trader_replication.rflow import profile, scoring

F=Path('studies/martin_luk/flow'); H=F/'rounds/R018_DIAGNOSE'
read=lambda p: json.loads(p.read_text())
snap=read(F/'rounds/R004/inputs/selection-inputs.json')
assert snap['end']=='2025-12-31' and max(snap['calendar']) <= snap['end']
cfg=profile.load(F,selection_only=True)
A=E.market(snap); days=list(map(str,A['days'])); codes=list(map(str,A['codes'])); di={v:i for i,v in enumerate(days)}; ci={v:i for i,v in enumerate(codes)}
picks={days[int(k)]:v for k,v in snap['picks'].items()}
rules=wf05_engine.Rules(**{k:v for k,v in snap['merge_rules'].items() if k in E.RULE_FIELDS})
rules=capital.candidate_rules(rules,cfg['capital'],cfg['capital']['acceptance_profile'])
longs,_,rules,meta=wf02_joint.build(A,picks,rules)
longs=E.watch_book(A,longs,picks,snap.get('merge_watch_retry'))
longs,traces=E.rflow_daily.entry_overlays(A,longs,snap.get('merge_entry_overlay',{}),snap)
if 'entry-extension' in traces: A['_entry_rank']=traces['entry-extension']
book,rules=rflow_shorts.build(A,snap['panel'],longs,rules,snap['short_mode'],max_daily=snap.get('short_daily_limit',1))
change=read(F/'rounds/R015/plan.json')['candidates']['B2']; rules=E.configured_rules(rules,change)
saved=read(F/'rounds/R015/work/selection-account-B2.json')['candidate']
base,_=E.simulate(A,book,rules,meta,snap['end'])
comparison=compare(saved,base)
if not comparison['matched']: raise ValueError(str(comparison['differences'][:5]))
print('B2 ledger verified',flush=True)
close=A['close']; turnover=A['_stage_panel']['turnover']; high=A['high']; low=A['low']
# Equity-unit accounting for a trade, one trading day at a time.
def timeline(t):
    j=ci[t['code']]; groups=defaultdict(list)
    for e in t['executions']:
        if e['action']!='end': groups[e['time']].append(e)
    size=cash=invested=0.; last=0.; out={}
    for d in range(di[t['entry']],di[t['exit']]+1):
        before=size; cashday=0.
        for e in groups[days[d]]:
            op=e['action'] in ('entry','add'); n=e['shares']; p=e['price']; size+=n if op else -n
            cost=rules.buy_cost if op else rules.sell_cost
            cashday+=(-1 if op else 1)*n*p-n*p*cost
            if op: invested+=n*p*(1+cost)
        cash+=cashday
        price=float(close[d,j]); mark=size*price if np.isfinite(price) else last
        out[d]={'before':before,'size':size,'cash':cash,'invested':invested,'pnl':cash+mark,'change':cashday+mark-last}
        last=mark
    return out
longs_t=[t for t in base['trades'] if t['side']==1 and t['code'] in ci]
times={(t['code'],t['entry']):timeline(t) for t in longs_t}
oracle={}
for t in longs_t:
    a,b=di[t['entry']],di[t['exit']]; vals=close[a:b+1,ci[t['code']]]
    if np.isfinite(vals).any(): oracle[(t['code'],t['entry'])]=a+int(np.nanargmax(vals))
top=set()
for y in ('2024','2025'):
    top.update((t['code'],t['entry']) for t in sorted((t for t in longs_t if t['exit'][:4]==y and t['why']!='end'),key=lambda t:t['pnl'],reverse=True)[:10])
curve=base['curve']; prev=1.; returns=[]
for day,v in zip(curve['days'],curve['equity']):
    returns.append((day,v/prev-1)); prev=v
worst=[]; crash={}
for y in ('2024','2025'):
  for day,ret in sorted((x for x in returns if x[0].startswith(y)),key=lambda x:x[1])[:10]:
    d=di[day]; choices=[]
    for t in longs_t:
      row=times[(t['code'],t['entry'])].get(d)
      if row and row['before']>1e-12: choices.append((row['change'],t))
    if not choices: worst.append({'day':day,'return':ret,'status':'no carried long'}); continue
    loss,t=min(choices,key=lambda x:x[0]); key=(t['code'],t['entry']); prior=times[key].get(d-1)
    executable=bool(prior and prior['size']>1e-12 and loss<0)
    if executable: crash[key]=min(crash.get(key,d-1),d-1)
    worst.append({'day':day,'return':ret,'code':t['code'],'entry':t['entry'],'loss':loss,'sale_day':days[d-1],'executable':executable})
source=inspect.getsource(wf05_engine.simulate)
needle='        if rules.climax_exit and (daily_close is None or daily_close[d]) and d >= 252:'
assert source.count(needle)==1
source=source.replace(needle,"""        for q in list(pos.values()):
            if q.side > 0 and oracle_exit.get((str(px['codes'][q.j]), str(dates[q.d0]))) == d and np.isfinite(c[d, q.j]):
                close_part(q, q.size, float(c[d, q.j]), d, 'oracle')
"""+needle)
ns=dict(wf05_engine.__dict__); ns['oracle_exit']={}; exec(compile(source,'<diagnostic>','exec'),ns); simulator=ns['simulate']
original=wf05_engine.simulate; wf05_engine.simulate=simulator
try:
 check,_=E.simulate(A,book,rules,meta,snap['end'])
 if not compare(base,check)['matched']: raise ValueError('disabled patch changes B2')
 results={}
 for name,mapping in [('O1',oracle),('O2',{k:v for k,v in oracle.items() if k in top}),('O3',crash)]:
    ns['oracle_exit']=mapping; account,_=E.simulate(A,book,rules,meta,snap['end'])
    record,_=E.measured_record(A,snap,picks,rules,book,account,snap['legs'],cfg)
    peak=1.; dd=0.
    for val in account['curve']['equity']: peak=max(peak,val); dd=max(dd,1-val/peak)
    results[name]={'record':record,'score':scoring.match_score(record,cfg)['score'],'max_drawdown':dd,'mapped':len(mapping),'triggered':sum(t['why']=='oracle' for t in account['trades'])}
    print(name,results[name]['score'],results[name]['triggered'],flush=True)
finally: wf05_engine.simulate=original
# O4: evaluate signal immediately before the day's sales; buys and adds are included.
o4=[]
for t in longs_t:
 j=ci[t['code']]; size=0.; cash=0.; invested=0.; by=defaultdict(list)
 for e in t['executions']:
    if e['action']!='end': by[e['time']].append(e)
 for d in range(di[t['entry']],di[t['exit']]+1):
    es=by[days[d]]
    for e in es:
      if e['action'] in ('entry','add'):
       size+=e['shares']; v=e['shares']*e['price']; cash-=v*(1+rules.buy_cost); invested+=v*(1+rules.buy_cost)
    if size>1e-12 and d>=252 and np.isfinite(turnover[d-252:d+1,j]).all() and turnover[d,j]>np.max(turnover[d-252:d,j]) and close[d,j]>=1.5*close[d-10,j]:
      p=float(close[d,j]); profit=cash+size*p*(1-rules.sell_cost); adr=float(A['adr'][d,j])/100
      future=[]
      for n in (10,20): future.append(float(close[d+n,j]/p-1) if d+n<len(days) and np.isfinite(close[d+n,j]) else None)
      following=close[d+1:,j]; finite=following[np.isfinite(following)]
      val=lambda x: float(x) if np.isfinite(x) else None
      o4.append(dict(day=days[d],code=t['code'],entry=t['entry'],held=d-di[t['entry']],profit_r=profit/t['risk_budget'] if t.get('risk_budget') else None,profit_pct=profit/invested if invested else None,ema9_adr=val((p/A['e9'][d,j]-1)/adr) if adr else None,ema21_adr=val((p/A['e21'][d,j]-1)/adr) if adr else None,low60=val(p/np.nanmin(low[max(0,d-59):d+1,j])-1),lower_half=bool(p<(high[d,j]+low[d,j])/2),ret10=future[0],ret20=future[1],new_high=bool(np.max(finite)>p) if len(finite) else None))
    for e in es:
      if e['action'] not in ('entry','add'):
       size-=e['shares']; cash+=e['shares']*e['price']*(1-rules.sell_cost)
print('O4 events',len(o4),flush=True)
# O5: identifiable full-sale events; compare entry matches to B2.
o5={}
for name in ('W1','W5'):
 a=read(F/f'rounds/R018/work/selection-account-{name}.json')['candidate']; eq=dict(zip(a['curve']['days'],a['curve']['equity'])); entries=defaultdict(list)
 for t in a['trades']:
  if t['side']==1: entries[t['code']].append(t)
 rows=[]
 for t in a['trades']:
  if t['side']!=1 or t['code'] not in ci: continue
  size=0.
  for e in t['executions']:
   op=e['action'] in ('entry','add'); before=size; size+=e['shares'] if op else -e['shares']
   kind=(name=='W5' and e['action']=='climax') or (name=='W1' and e['action'] in ('stop','gap_stop') and t.get('confirmed_day') and t['confirmed_day']<e['time'])
   if not kind or size>1e-9 or e['time'] not in di: continue
   d=di[e['time']]; candidates=[u for u in entries[t['code']] if 0<di[u['entry']]-d<=10]; rb=min(candidates,key=lambda u:u['entry']) if candidates else None
   sale=before*e['price']/eq.get(days[d-1],1); maxpos=None; rel=None
   if rb:
    rel=rb['fill']/e['price']-1; rt=timeline(rb); rd=di[rb['entry']]; positions=[v['size']*float(close[k,ci[t['code']]])/eq[days[k]] for k,v in rt.items() if rd<=k<=rd+5 and days[k] in eq and np.isfinite(close[k,ci[t['code']]])]; maxpos=max(positions,default=None)
   match=next((u for u in longs_t if u['code']==t['code'] and u['entry']==t['entry']),None)
   endret=float(close[di[match['exit']],ci[t['code']]]/e['price']-1) if match and match['exit']>e['time'] and np.isfinite(close[di[match['exit']],ci[t['code']]]) else None
   rows.append(dict(day=e['time'],code=t['code'],entry=t['entry'],sale_weight=sale,rebuy=rb['entry'] if rb else None,rebuy_price=rel,rebuy_max_weight=maxpos,b2_exit=match['exit'] if match else None,to_b2_exit=endret))
 o5[name]=rows
 print(name,'events',len(rows),flush=True)
output={'baseline_comparison':{'matched':True,'leaves':comparison['leaves']},'oracles':results,'worst_days':worst,'o4':o4,'o5':o5}
(H/'results.json').write_text(json.dumps(output,ensure_ascii=False,allow_nan=False,indent=2)+'\n')
