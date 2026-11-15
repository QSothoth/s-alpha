"""Independent JS1 event arithmetic, protected prefixes and adapter contracts."""
from collections import defaultdict
from dataclasses import asdict, fields, is_dataclass, replace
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
        if is_dataclass(v) and not isinstance(v,type):
            return replace(v,**{f.name:trim(getattr(v,f.name)) for f in fields(v)})
        if isinstance(v,dict):return {k:trim(a) for k,a in v.items() if k!='_level_zero'}
        if isinstance(v,list):return [trim(a) for a in (v[:end] if len(v)==n else v)]
        if isinstance(v,tuple):return tuple(trim(a) for a in v)
        return v
    # Retain already prepared causal features; prepare() rereads the full raw panel.
    x=trim(context)
    x['snap']=dict(x['snap'],end=cut,calendar=context['snap']['calendar'][:end],
                   legs=[g for g in context['snap']['legs'] if g['first']<end])
    x['days']=context['days'][:end]
    x['di']={day:d for d,day in enumerate(x['days'])}
    x['rows']=[r for r in context['rows'] if not r['entry_date'] or r['entry_date']<=cut]
    if t.get('regime_enabled'):
        spans=S.S.windows(fold)
        mask=np.array([any(lo<=day<=hi for lo,hi in spans) for day in context['days']])
        fitted=context['regime_cache'].bind(t,mask)
        # Fit constants are frozen training outputs, not future execution features.
        x['_regime_fit']=dict(train_counts=fitted.train_counts.copy(),
                              lambdas=fitted.lambdas.copy(),table=fitted.table)
    short,_,_,_,_=J.run(x,t,fold=fold)
    expected=[v for d,v in zip(ac['curve']['days'],ac['curve']['equity']) if d<=cut]
    np.testing.assert_allclose(short['curve']['equity'],expected,rtol=0,atol=1e-10)
    a,b=events(ac,cut),events(short,cut)
    assert not list(P.D.D.D.Q.differences(a,b)),cut
    return dict(cut=cut,events=len(a),all_equal=True,frozen_training_fit=bool(t.get('regime_enabled')))


def arithmetic(A,ac,rules,legs,cfg,context=None,theta=None,fold='2024'):
    ac={k:v for k,v in ac.items() if k!='regime_report'}
    with warnings.catch_warnings(),np.errstate(all='ignore'):
        warnings.simplefilter('ignore',RuntimeWarning)
        value=V.measure(A,ac,asdict(rules),legs,cfg)
    total,annual=F.C.score(ac,value,legs,cfg)
    cash=cash_ledger(A,ac,rules)
    raw=S.S.raw_captures(A,ac,legs)
    for key,row in value['captures'].items():F.C.close(row['capture'],min(1.,max(0.,raw[key])))
    adds=0
    regime=None
    if theta and theta.get('regime_enabled'):
        if context is None:raise ValueError('Regime budget audit requires fitted context')
        spans=S.S.windows(fold)
        mask=np.array([any(lo<=day<=hi for lo,hi in spans) for day in context['days']])
        regime=context['regime_cache'].bind(theta,mask)
    di={str(day):d for d,day in enumerate(A['days'])}
    ci={str(code):j for j,code in enumerate(A['codes'])}
    for t in ac['trades']:
        if t['side']<=0:continue
        initial=t['executions'][0]['shares']*abs(t['fill']-t['stop'])
        if rules.joint_search:
            budget=regime.behavior(di[t['entry']],ci[t['code']],night=True)['budget_mult'] if regime else rules.joint_budget_mult
            F.C.close(t['risk_budget'],budget*initial)
        for e in t['executions']:
            if e['action']=='add':
                adds+=1
                assert e.get('risk_at_stop',0.)<=t.get('risk_budget',math.inf)+1e-9
        if rules.joint_search:
            assert sum(e['action']=='add' for e in t['executions'])<=rules.joint_add_steps
        if t['kind'].startswith('js1_') and rules.joint_search and (t['kind'].startswith('js1_pending') or rules.probe_hard_mult==0):
            d=di[t['entry']];j=ci[t['code']]
            if float(A['low'][d,j])<=float(t['stop']):
                assert t['why']=='stop_day0' and t['exit']==t['entry'],(t['code'],t['entry'],t['why'],t['exit'],t['stop'],float(A['low'][d,j]))
                F.C.close(t['executions'][-1]['price'],t['stop'])
    return dict(score=total,annual=annual,captures=value['captures'],attribution=value['annual'],
                cash=cash,adds=adds,all_risk_budgets_match=True)


def preflight():
    from . import js_harness as H
    Q.OUT=OUT;x=H.load_context()
    check=adapter_check()
    t=dict(J.DEFAULT,enabled=True)
    ac,rules,book,elapsed,A=J.run(x,t)
    value=arithmetic(A,ac,rules,x['snap']['legs'],x['cfg'])
    cuts=[prefix(x,t,'2024',ac,c) for c in ('2024-09-30','2025-10-15')]
    Q.write('preflight.json',dict(adapters=check,default=value,prefixes=cuts,resources=J.resources(),
        account_sha256=Q.digest(ac),enabled_seconds=elapsed))


def audit_hard_lines(training,validation,fold):
    """Independent eligibility reconstruction; never reuse the search predicate."""
    annual=fold in ('2024','2025')
    expected=dict(scope='annual' if annual else 'cluster_diagnostic',annual_eligible=annual)
    for name,metric in (('training',training),('validation',validation)):
        b=metric.get('behavior',{});minimum=52 if annual else 52*metric['fraction']
        win=b.get('win_rate')
        card=dict(valid=bool(metric.get('valid',False)),entries=b.get('entries',0)>=minimum,
                  win_rate=win is not None and win<=.35,minimum_entries=minimum)
        card['passed']=all(card[k] for k in ('valid','entries','win_rate'))
        expected[name]=card
    expected['behavior_passed']=all(expected[k]['passed'] for k in ('training','validation'))
    expected['passed']=annual and expected['behavior_passed']
    return expected


def reconcile():
    Q.OUT=OUT;plan=Q.read(OUT/S.PLAN);sel=Q.read(OUT/S.SELECTIONS);val=Q.read(OUT/S.VALIDATION)
    assert val['complete']
    assert Q.sha(OUT/S.TRIALS)==sel['trials_sha256']
    assert Q.sha(OUT/S.SELECTIONS)==val['selections_sha256']
    assert S.source_pins()==plan['source_sha256']
    assert S.input_pins()==plan['input_sha256']
    rows=[]
    with (OUT/S.TRIALS).open() as stream:
        for line in stream:rows.append(json.loads(line))
    ids={r['id']:r for r in rows}
    assert len(ids)==len(rows)==plan['total_trials']
    for fold in ('2024','2025','cluster'):
        own=[r for r in rows if r['fold']==fold]
        assert len(own)==plan['trials_per_fold'],fold
        assert len({Q.digest(r['theta']) for r in own})==len(own),fold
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
    assert len({(r['fold'],r['id']) for r in val['checks']})==len(val['checks'])
    selected_objectives=defaultdict(set)
    for fold,weights in sel['selected'].items():
        for objective,picks in weights.items():
            for candidate in picks:selected_objectives[fold,candidate['id']].add(objective)
    expected_checks=set(selected_objectives)
    assert {(r['fold'],r['id']) for r in val['checks']}==expected_checks
    for row in val['checks']:
        assert row['theta']==ids[row['id']]['theta']
        assert set(row['objectives'])==set(row['passed'])==selected_objectives[row['fold'],row['id']]
        assert row['training']==ids[row['id']]['metric']
        hard=audit_hard_lines(row['training'],row['validation'],row['fold'])
        assert row['hard_lines']==hard
        assert row['qualified']==(any(row['passed'].values()) and hard['passed'])
        for name,passed in row['passed'].items():
            assert passed==(row['training']['objectives'][name]>plan['baseline'][row['fold']]['objectives'][name]+1e-9 and
                row['validation']['objectives'][name]>plan['baseline'][row['test']]['objectives'][name]+1e-9)
    Q.write('search-reconciliation-regime.json',dict(trials=len(rows),unique=len(ids),validation=len(val['checks']),
        training_selections_match=True,objectives_match=True,validation_rules_match=True,hard_lines_match=True,
        annual_qualified=sum(r['qualified'] for r in val['checks'] if r['fold'] in ('2024','2025')),
        trials_sha256=Q.sha(OUT/S.TRIALS),selections_sha256=Q.sha(OUT/S.SELECTIONS)))


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('action',choices=('preflight','reconcile'))
    globals()[p.parse_args().action]()
