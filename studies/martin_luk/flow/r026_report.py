"""R026 reference replays and report evidence; no candidate or parameter selection."""
import argparse
from collections import defaultdict
from copy import deepcopy
from dataclasses import asdict
import json
import math
from pathlib import Path
import resource
import subprocess
import sys

import numpy as np
from studies.martin_luk import rflow_bands as B, rflow_evaluator as E, rflow_shorts, rflow_credibility, wf02_joint, wf05_engine
from studies.martin_luk.flow import pref_bands as P
from studies.martin_luk.flow.r023_report import attribution
from studies.martin_luk.workflow import capital
from studies.trader_replication.rflow import profile, rounds, scoring, layers, diagnostics, worker

FLOW = P.FLOW
OUT = FLOW/'rounds/R027'
WORK = OUT/'work'


def write(path, obj):
    path.write_text(json.dumps(E.D.clean(obj),ensure_ascii=False,indent=2,allow_nan=False)+'\n')


def full_references():
    state, current = rounds.active(FLOW)
    cfg = profile.load(FLOW, selection_only=True)
    rounds.guard(FLOW,current,cfg)
    plan = P.read(WORK/'plan-expanded.json')
    reference = deepcopy(plan)
    reference['candidates'] = {'Full_'+k:v for k,v in P.read(OUT/'plan.json')['candidates'].items()}
    reference['bands_fit'] = 'full'
    reference.pop('credibility_checks',None)
    path = WORK/'plan-full-reference.json'
    if path.exists():
        if P.read(path) != reference:
            raise ValueError('reference plan changed')
    else:
        write(path,reference)
    for name in reference['candidates']:
        output = WORK/f'selection-{name}.json'
        if output.exists():
            print('existing reference',name,flush=True)
            continue
        print('full-sample reference',name,flush=True)
        subprocess.run(['systemd-run','--scope','-p','MemoryMax=850M','-q',sys.executable,'-B',
            '-m','studies.trader_replication.rflow.worker',str(FLOW),str(P.ROOT/'studies/martin_luk/rflow_evaluator.py'),
            str(path),name,'selection',str(output)],check=True,cwd=P.ROOT)


def available_lists(A, picks, observe):
    """Name membership before today's close trigger, including a consumed trigger day."""
    watching, result = {}, {}
    days, codes = list(map(str,A['days'])), list(map(str,A['codes']))
    ci={c:j for j,c in enumerate(codes)}
    for d in range(1,len(days)):
        for code in picks.get(days[d-1],[]):
            watching[code]=d-1
        watching={c:t for c,t in watching.items() if d-t<=observe}
        result[days[d]]=sorted(watching)
        for code,t in list(watching.items()):
            j=ci[code]
            inputs=[A[n][i,j] for n,i in (('open',d),('high',d),('low',d),('close',d),('high',d-1),('low',d-1),('adr',d-1))]
            if np.isfinite(inputs).all() and min(inputs)>0 and A['close'][d,j]>A['high'][d-1,j]:
                del watching[code]
    return result


def recognition(A, snapshot, account, picks, mode):
    days=list(map(str,A['days']));di={d:i for i,d in enumerate(days)}
    available=available_lists(A,picks,5 if mode in ('v5','ie47_bands') else 1)
    traded={(t['entry'],t['code']) for t in account['trades'] if t['side']>0}
    targets=P.read(P.OUT/'result.json')
    result={}
    for group, rows in [('buys',targets['target_buys']),('legs',targets['targets_legs'])]:
        details=[]
        for row in rows:
            day,code=row['day'],row['code']
            d=di[day]
            details.append(dict(id=row['id'],day=day,code=code,
                nominated=code in picks.get(days[d-1],[]),available=code in available.get(day,[]),
                same_day_fill=(day,code) in traded))
        result[group]=dict(total=len(details),nominated=sum(x['nominated'] for x in details),
            available=sum(x['available'] for x in details),same_day_fill=sum(x['same_day_fill'] for x in details),details=details)
    window=next(r for r in P.ledger_rows() if r['precision']=='window')
    possible=[d for d in days if window['window_lo']<=d<=window['window_hi']]
    flags={key:sum((window['code'] in picks.get(days[di[d]-1],[]) if key=='nominated' else
                   window['code'] in available.get(d,[]) if key=='available' else
                   (d,window['code']) in traded) for d in possible) for key in ('nominated','available','same_day_fill')}
    result['window']=dict(days=len(possible),counts=flags,
        bounds={key:[result['buys'][key]+int(n==len(possible)),result['buys'][key]+int(n>0)] for key,n in flags.items()})
    return result


def overlaps(A, account, fitted, fit):
    raw=np.load(P.WORK/'features.npy',mmap_mode='r')
    di={str(d):i for i,d in enumerate(A['days'])};ci={str(c):j for j,c in enumerate(A['codes'])}
    longs=[t for t in account['trades'] if t['side']>0]
    before=P.read(P.OUT/'result.json')
    def values(name,offset):
        return np.array([raw[di[t['entry']]+offset,ci[t['code']],P.FI[name]] for t in longs],float)
    rows=[]
    pure_names=set(B.SCORE_FIELDS+P.IE.INDICATORS+B.GATE_FIELDS+('ie47_kept_percentile',))
    selected=[r for r in before['distributions'] if r['name'] in pure_names]
    for item in selected:
        x=values(item['name'],item['offset'])
        lo,hi=item['his']['p25'],item['his']['p75']
        finite=np.isfinite(x)
        inside=finite & (x>=lo)&(x<=hi)
        rows.append(dict(id=item['id'],name=item['name'],offset=item['offset'],inside=int(inside.sum()),
                         complete=int(finite.sum()),total=len(x),low=lo,high=hi))
    top=[r for r in before['distributions'] if r['id'] in before['joint_top5']]
    flags=np.ones(len(longs),bool);complete=np.ones(len(longs),bool)
    for item in top:
        x=values(item['name'],item['offset'])
        complete &= np.isfinite(x)
        flags &= np.isfinite(x)&(x>=item['his']['p25'])&(x<=item['his']['p75'])
    by_fold=[]
    for year in ('2024','2025'):
        trades=[t for t in longs if t['entry'].startswith(year)]
        model=fitted[fit][year]['score']
        x=B.transform([[raw[di[t['entry']]-1,ci[t['code']],P.FI[n]] for n in B.SCORE_FIELDS] for t in trades], B.SCORE_FIELDS)
        inside=np.isfinite(x)&(x>=model['low'])&(x<=model['high'])
        by_fold.append(dict(year=year,total=len(trades),inside=inside.sum(0).tolist(),complete=np.isfinite(x).sum(0).tolist()))
    rank=values('ie47_kept_percentile',-1)
    return dict(dimensions=rows,joint=dict(inside=int(flags.sum()),complete=int(complete.sum()),total=len(longs)),
                ie47_prior_percentile=P.distribution(rank),fold_score_overlap=by_fold)


def evidence():
    plan=P.read(OUT/'plan.json');expanded=P.read(WORK/'plan-expanded.json')
    snapshot=P.read(Path(expanded['_rflow']['inputs'])/'selection-inputs.json')
    if snapshot['end']!='2025-12-31': raise ValueError('selection-only report required')
    cfg=profile.load(FLOW,selection_only=True)
    A=E.market(snapshot)
    base=wf05_engine.Rules(**{k:v for k,v in snapshot['merge_rules'].items() if k in E.RULE_FIELDS})
    base=capital.candidate_rules(base,cfg['capital'],'L2.8')
    result=P.read(OUT/'result.json')
    out={}
    baseline_reference=expanded['_rflow']['reference']
    for label in ['v5',*plan['candidates'],*('Full_'+n for n in plan['candidates']), 'P4__ablation_1']:
        print('report evidence',label,flush=True)
        if label=='v5':
            saved=P.read(P.ACCOUNT);change={};expected=baseline_reference
            picks={snapshot['calendar'][int(k)]:v for k,v in snapshot['picks'].items()}
        else:
            saved=P.read(WORK/f'selection-account-{label}.json')
            actual=P.read(WORK/f'selection-{label}.json')
            expected=actual['record']
            change=plan['candidates'][label.removeprefix('Full_')] if '__ablation_' not in label else {'selection':{'stop_band':[.02,.035]}}
            pp=WORK/f'selection-picks-{label}.json'
            selected=P.read(pp)['picks'] if pp.exists() else snapshot['picks']
            picks={snapshot['calendar'][int(k)]:v for k,v in selected.items()}
            if saved.get('baseline') is not None:
                from studies.martin_luk.flow.flowfix_20261113 import differences
                errors=list(differences(saved['baseline'],P.read(P.ACCOUNT)['candidate']))
                if errors: raise ValueError('v5 baseline replay differs: '+str(errors[:2]))
        mode=change.get('selection',{}).get('bands','v5')
        if mode=='v5':
            book,_,_,metadata=wf02_joint.build(A,picks,base)
            book=B.narrow_book(book,change.get('selection',{}).get('stop_band'))
        else:
            book,metadata=B.entry_book(A,picks,base,mode,change.get('selection',{}).get('stop_band'))
        rules=base
        A['_focus_picks']=picks
        if snapshot.get('short_mode'):
            book,rules=rflow_shorts.build(A,snapshot['panel'],book,rules,snapshot['short_mode'],max_daily=snapshot.get('short_daily_limit',1))
        account=saved['candidate']
        altered=dict(snapshot,picks={str(di):picks.get(str(day),[]) for di,day in enumerate(A['days'])})
        measured,_=E.measured_record(A,altered,picks,rules,book,account,snapshot['legs'],cfg)
        from studies.martin_luk.flow.flowfix_20261113 import differences
        if list(differences(measured['annual'],expected['annual'])):
            raise ValueError('saved L2.8 measurement changed: '+label)
        table=layers.measure(A,account,snapshot['legs'])
        fit='full' if label.startswith('Full_') else 'crossfit'
        item=dict(layers=table,measured=measured,score=scoring.match_score(measured,cfg),
            attribution=attribution(A,account,asdict(rules),snapshot['legs']),
            recognition=recognition(A,snapshot,account,picks,mode),
            preference=overlaps(A,account,plan['preference_bands'],fit),
            diagnostics=diagnostics.measure(saved,A=A,picks=picks,rules=asdict(rules)),profiles={})
        item['increment_without_top1']=rflow_credibility.without_top(account,P.read(P.ACCOUNT)['candidate'])
        item['top5_profit_increments']=rflow_credibility.increments(account,P.read(P.ACCOUNT)['candidate'])[:5]
        monthly={}
        prior=1.
        month_ends={day[:7]:eq for day,eq in zip(account['curve']['days'],account['curve']['equity'])}
        for month,eq in month_ends.items():
            monthly[month]=eq/prior-1
            prior=eq
        item['monthly_returns']=monthly
        for name in ('L1','L2'):
            policy=capital.candidate_rules(rules,cfg['capital'],name,'weakest_first')
            record,track=E.simulate(A,book,policy,metadata,snapshot['end'])
            measure,_=E.measured_record(A,altered,picks,policy,book,record,snapshot['legs'],cfg)
            item['profiles'][name]=dict(measured=measure,score=scoring.match_score(measure,cfg))
        out[label]=item
        write(OUT/'evidence.json',out)
    write(OUT/'verification.json',dict(selection_end=snapshot['end'],candidate_names=list(plan['candidates']),
        baseline_replays_match=True,measurement_recomputed=True,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024,
        frozen_inputs=rounds.input_fingerprints(Path(expanded['_rflow']['inputs'])),
        options_sha256=B.sha(WORK/'band-options.npy'),features=P.read(WORK/'band-features.json'),
        holdout_used=False,independent_g1=list(result['g1'])))


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['references','evidence'])
    args=parser.parse_args()
    {'references':full_references,'evidence':evidence}[args.action]()


if __name__=='__main__':main()
