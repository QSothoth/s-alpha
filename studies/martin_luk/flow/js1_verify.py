"""Independent JS1 event arithmetic, protected prefixes and adapter contracts."""
from collections import defaultdict
from dataclasses import asdict
import argparse
import csv
import gc
import json
import math
from pathlib import Path
import statistics
import warnings

import numpy as np

from studies.martin_luk.flow import js1_system as J, js1_search as S, r035_values as V
from studies.martin_luk.flow.r029_verify import events
from studies.martin_luk.flow.r040_cash_check import cash_ledger

Q,F,P,R,OUT=J.Q,J.F,J.P,J.R,J.OUT


def adapter_check():
    """Compare all observable dated buys with the source reports, without refitting."""
    from studies.martin_luk.flow.r029_diagnose import inputs
    _,snap=inputs();days=snap['calendar']
    codes=list(map(str,np.load(Path(snap['panel'])/'codes.npy',mmap_mode='r')))
    di,ci={d:i for i,d in enumerate(days)},{c:j for j,c in enumerate(codes)}
    cap=J.CAPACITY/'studies/martin_luk/flow/rounds'
    check={}
    with np.load(OUT/'work/recognition.npz') as saved:
        for scorer,file in [('C063',cap/'CAP1/C063-crossfit-buys.tsv'),('CAP2_L010',cap/'CAP2/L010-crossfit-buys.tsv')]:
            checked=[]
            with file.open() as stream:rows=list(csv.DictReader(stream,delimiter='\t'))
            for row in rows:
                if row['code'] not in ci or not row.get('rank'):continue
                fold='2025' if row['day'].startswith('2024') else '2024'
                d,j=di[row['day']],ci[row['code']]
                scores=saved[fold+'-'+scorer][d];basic=saved[fold+'-basic'][d]
                if not basic[j]:actual=None
                else:
                    ids=np.flatnonzero(basic)
                    order=ids[np.lexsort((ids,-scores[ids]))]
                    actual=int(np.flatnonzero(order==j)[0])+1
                expected=int(row['rank'])
                assert actual==expected,(scorer,row['id'],actual,expected)
                checked.append(dict(id=row['id'],rank=actual))
            check[scorer]=dict(checked=len(checked),all_equal=True,rows=checked)
    return check


def prefix(context,t,fold,ac,cut):
    n=len(context['A']['days']);end=context['di'][cut]+1
    def trim(v):
        if isinstance(v,np.ndarray) and v.ndim and len(v)==n:return v[:end]
        if isinstance(v,dict):return {k:trim(a) for k,a in v.items()}
        return v
    x=dict(context,A={k:trim(v) for k,v in context['A'].items()},
        snap=dict(context['snap'],end=cut,calendar=context['snap']['calendar'][:end]),
        recognition=trim(context['recognition']),highs=trim(context['highs']),v20=context['v20'][:end],
        days=context['days'][:end],native=context['native'][:end],
        shorts={k:v[:end] for k,v in context['shorts'].items()})
    short,_,_,_,_=J.run(x,t,fold=fold)
    expected=[v for d,v in zip(ac['curve']['days'],ac['curve']['equity']) if d<=cut]
    np.testing.assert_allclose(short['curve']['equity'],expected,rtol=0,atol=1e-10)
    a,b=events(ac,cut),events(short,cut)
    assert not list(P.D.D.D.Q.differences(a,b)),cut
    return dict(cut=cut,events=len(a),all_equal=True)


def arithmetic(A,ac,rules,legs,cfg):
    with warnings.catch_warnings(),np.errstate(all='ignore'):
        warnings.simplefilter('ignore',RuntimeWarning)
        value=V.measure(A,ac,asdict(rules),legs,cfg)
    total,annual=F.C.score(ac,value,legs,cfg)
    cash=cash_ledger(A,ac,rules)
    raw=S.S.raw_captures(A,ac,legs)
    for key,row in value['captures'].items():F.C.close(row['capture'],min(1.,max(0.,raw[key])))
    adds=0
    for t in ac['trades']:
        if t['side']<=0:continue
        initial=t['executions'][0]['shares']*abs(t['fill']-t['stop'])
        if rules.joint_search:
            F.C.close(t['risk_budget'],rules.joint_budget_mult*initial)
        for e in t['executions']:
            if e['action']=='add':
                adds+=1
                assert e.get('risk_at_stop',0.)<=t.get('risk_budget',math.inf)+1e-9
        if rules.joint_search:
            assert sum(e['action']=='add' for e in t['executions'])<=rules.joint_add_steps
        if t['kind'].startswith('js1_') and rules.joint_search and (t['kind'].startswith('js1_pending') or rules.probe_hard_mult==0):
            d=list(map(str,A['days'])).index(t['entry']);j=list(map(str,A['codes'])).index(t['code'])
            if float(A['low'][d,j])<=float(t['stop']):
                assert t['why']=='stop_day0' and t['exit']==t['entry'],(t['code'],t['entry'],t['why'],t['exit'],t['stop'],float(A['low'][d,j]))
                F.C.close(t['executions'][-1]['price'],t['stop'])
    return dict(score=total,annual=annual,captures=value['captures'],attribution=value['annual'],
                cash=cash,adds=adds,all_risk_budgets_match=True)


def preflight():
    Q.OUT=OUT
    check=adapter_check()
    x=J.setup();t=dict(J.DEFAULT,enabled=True)
    ac,rules,book,elapsed,A=J.run(x,t)
    value=arithmetic(A,ac,rules,x['snap']['legs'],x['cfg'])
    cuts=[prefix(x,t,'2024',ac,c) for c in ('2024-09-30','2025-10-15')]
    Q.write('preflight.json',dict(adapters=check,default=value,prefixes=cuts,resources=J.resources(),
        account_sha256=Q.digest(ac),enabled_seconds=elapsed))


def reconcile():
    Q.OUT=OUT;plan=Q.read(OUT/'plan.json');sel=Q.read(OUT/'selections.json');val=Q.read(OUT/'validation.json')
    rows=[]
    with (OUT/'trials.jsonl').open() as stream:
        for line in stream:rows.append(json.loads(line))
    ids={r['id']:r for r in rows}
    assert len(ids)==len(rows)==plan['total_trials']
    assert len({Q.digest(r['theta']) for r in rows})==len(rows)
    for fold,weights in sel['selected'].items():
        own=[r for r in rows if r['fold']==fold]
        for name,candidates in weights.items():
            expected=sorted(own,key=lambda r:(-r['metric']['objectives'][name],sum(r['theta'][k]!=J.DEFAULT[k] for k in S.SPACE),r['id']))[:3]
            assert [c['id'] for c in candidates]==[c['id'] for c in expected]
    for r in rows:
        for name,(wc,wb,wr) in S.WEIGHTS.items():
            direct=(wc*sum(r['metric']['captures'].values())/max(1,len(r['metric']['captures']))-
                wb*statistics.fmean(r['metric']['terms'].values())+wr*r['metric']['log_growth'])
            F.C.close(direct,r['metric']['objectives'][name])
    for row in val['checks']:
        for name,passed in row['passed'].items():
            assert passed==(row['training']['objectives'][name]>plan['baseline'][row['fold']]['objectives'][name]+1e-9 and
                row['validation']['objectives'][name]>plan['baseline'][row['test']]['objectives'][name]+1e-9)
    Q.write('search_reconciliation.json',dict(trials=len(rows),unique=len(ids),validation=len(val['checks']),
        training_selections_match=True,objectives_match=True,validation_rules_match=True,
        trials_sha256=Q.sha(OUT/'trials.jsonl'),selections_sha256=Q.sha(OUT/'selections.json')))


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('action',choices=('preflight','reconcile'))
    globals()[p.parse_args().action]()
