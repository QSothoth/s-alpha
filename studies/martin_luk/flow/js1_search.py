"""JS1 deterministic multiobjective evolution; one summary per unique trial."""
from dataclasses import asdict
import argparse
import gc
import json
import math
import multiprocessing as mp
from pathlib import Path
import random
import statistics
import time

import numpy as np

from studies.martin_luk.flow import js1_system as J, r041_search as S, js_regime, js_harness as H

Q,F,P,R,OUT=J.Q,J.F,J.P,J.R,J.OUT
PLAN='plan-regime-fast.json'
TRIALS='trials-regime.jsonl'
SELECTIONS='selections-regime.json'
VALIDATION='validation-regime.json'
VALIDATION_STARTED='validation-regime-started.json'
BENCHMARK='benchmark-regime.json'
WEIGHTS=dict(capture=(2.,1.,.25),balanced=(1.,1.,.5),return_=(1.,.5,1.))
SPACE=dict(scorer=['likelihood','C063','CAP2_L010'],supply=['close','union','pending'],breadth=[5,10,20,40,80],
    V=[False,True],H=[False,True],P=[False,True],E=[False,True],EP=[False,True],I=[False,True],N=[False,True],
    n_days=[5,10,20],ep_adr=[.5,1.,1.5,2.],ep_volume=[1.,1.5,2.],
    pending_kind=['breakout','ema9','ema21','ep'],pending_n=[1,2,5,10,20],pending_epsilon=[0.,.001,.005],
    pending_gap_adr=[.25,.5,1.,2.],pending_delta=[-.01,0.,.01],pending_gap=[.02,.05,.10],
    pending_volume=[.5,1.,1.5],pending_fraction=[.25,.5,1.],
    initial_risk=[.0005,.001,.0025,.005],initial_cap=[.02,.035,.05,.075,.10],target=[.20,.25,.30,.35],
    confirm_r=[0.,.5,1.,2.],confirm_days=[1,2,3],confirm_position=[0.,.5,.75],add_steps=[1,2,3],
    add_spacing_r=[.5,1.,2.],budget_mult=[1.,2.,3.],trial_pool=[.005,.01,.02,.04],
    daily=[2,4,6,8,12],open=[7,9,11,13,15],gross=[1.5,2.,2.8],
    stop_mode=['e6c','prior_low','adr'],stop_pct=[.015,.02,.025,.03,.05],stop_adr=[.2,.35,.5,.75],
    retry_days=[3,5,10,20,40],retry_max=[1,2,3,5,0],cooldown=[1,2,3],retry_trend=[False,True],retry_boost=[0.,1.,3.],
    trail=['e9','e21'],trail_days=[1,2,3],trims=[[],[2,4],[3,5],[4,7]],trim_frac=[0.,.10,.15,.25],
    climax=[False,True],position_trim=[False],short_k=[1,2,4,8],short_shape=[0,1,2],
    short_risk=[.001,.0025,.005,.0075],short_cap=[.10,.20,.35],short_days=[2,3,5,10],
    short_trim_day=[1,2],short_trim_frac=[0.,.25,.5])

SPACE.update(js_regime.SPACE)


def distance(b,year,fraction):
    targets=dict(entries=(423 if year=='2024' else 940)*fraction,win_rate=.25 if year=='2024' else .22,
                 mean_loss=.03 if year=='2024' else .021,single_peak=(.25,.30))
    if year=='2025':targets['short_share']=.268
    terms={}
    for key,target in targets.items():
        value=abs(b[key] or 0.)
        if isinstance(target,tuple):target=min(target[1],max(target[0],value))
        terms[key]=abs(math.log(max(value,1e-12)/target))
    terms['holding_proxy']=max(0.,math.log(max(b['holding_loss'] or 0.,1e-12)/3.))
    return statistics.fmean(terms.values()),terms


def objectives(metric):
    return {k:w[0]*metric['capture_mean']-w[1]*metric['distance']+w[2]*metric['log_growth'] for k,w in WEIGHTS.items()}


def metric(context,t,fold,model_fold=None,spans_override=None,train_mask=None):
    spans=S.windows(fold) if spans_override is None else spans_override;year='2024' if fold=='2024' else '2025'
    all_days=[d for d in context['snap']['calendar'] if d.startswith(year)]
    fraction=sum(any(lo<=d<=hi for lo,hi in spans) for d in all_days)/len(all_days)
    if train_mask is None:
        training=S.windows(model_fold or fold)
        train_mask=np.array([any(lo<=d<=hi for lo,hi in training) for d in context['days']],dtype=bool)
    captures={};components=[];logs=seconds=0.;short_count=0
    for span in spans:
        ac,rules,book,elapsed,A=J.run(context,t,fold=model_fold or fold,window=span,train_mask=train_mask)
        if any(not math.isfinite(v) or v<=0 for v in ac['curve']['equity']):
            failed=dict(valid=False,reason='nonpositive_or_nonfinite_equity',distance=1e9,
                terms=dict(bankruptcy=1e9),behavior=dict(entries=len(ac['trades'])),captures={},
                capture_sum=0.,capture_mean=0.,capture_count=0,log_growth=-1e9,fraction=fraction,
                replay_seconds=seconds+elapsed)
            failed['objectives']=objectives(failed)
            return failed
        visible={k:[v for d,v in zip(ac['curve']['days'],values) if span[0]<=d<=span[1]]
                 for k,values in ac['curve'].items()}
        b=Q.behavior(A,dict(ac,curve=visible),year)
        components.append((b,len(visible['days'])))
        short_count+=sum(tr['side']<0 for tr in ac['trades'])
        legs=[g for g in context['snap']['legs'] if span[0]<=g['first_date']<=g['peak_date']<=span[1]]
        captures.update(S.raw_captures(A,ac,legs))
        ending=float(visible['equity'][-1]);logs+=math.log(max(ending,1e-12));seconds+=elapsed
        if ending<=0:raise ValueError('Nonpositive account equity')
        del ac,book
    b=S.combine(components);b['short_share']=short_count/b['entries'] if b['entries'] else 0.
    dist,terms=distance(b,year,fraction)
    result=dict(valid=True,distance=dist,terms=terms,behavior=b,captures=captures,capture_sum=sum(captures.values()),
        capture_mean=statistics.fmean(captures.values()) if captures else 0.,
        capture_count=sum(v>=.5 for v in captures.values()),log_growth=logs,
        fraction=fraction,replay_seconds=seconds)
    result['objectives']=objectives(result)
    return result


def benchmark():
    H.ensure_cache();x=H.load_context();checks={}
    for lev in ('L1','L2','L2.8'):
        ac,_,_,seconds,_=J.run(x,J.DEFAULT,lev)
        ref=Q.read('/root/replication-jobs/r039-audit/independent/B_RU-'+lev+'-2_account.json')
        ref=ref.get('account',ref)
        ref=json.loads(json.dumps(ref).replace('"audit_watch_retry"','"r039_retry"'))
        differences=list(P.D.D.D.Q.differences(json.loads(json.dumps(ac)),ref))
        assert not differences,(lev,differences[:5])
        checks[lev]=dict(account_sha256=Q.digest(ac),trades=len(ac['trades']),seconds=seconds,all_fields_equal=True)
        del ac;gc.collect()
    baseline={}
    for fold in ('2024','2025','cluster','held_cluster'):
        tick=time.perf_counter();baseline[fold]=metric(x,None,fold)
        baseline[fold]['wall_seconds']=time.perf_counter()-tick
        print('baseline',fold,baseline[fold]['wall_seconds'],flush=True)
    tick=time.perf_counter();trial=metric(x,dict(J.DEFAULT,enabled=True,regime_enabled=True),'2024')
    trial['wall_seconds']=time.perf_counter()-tick
    Q.write(BENCHMARK,dict(disabled=checks,baseline=baseline,new_default=trial,resources=J.resources(),
        timing='One warm full-market evaluation per window; budget estimate, not a speed comparison'))


def canonical(t):
    t=dict(t,regime_enabled=True)
    for state in range(5):
        if state>=t['regime_states'] or t['regime_shrinkage']==0:
            for key in js_regime.BEHAVIOR_KEYS:t[f'regime_{state}_{key}']=0.
    if t['regime_states']!=5:t['regime_extension']=J.DEFAULT['regime_extension']
    if t['regime_states']==2:t['regime_threshold']=J.DEFAULT['regime_threshold']
    t['trims']=list(t['trims'])
    if t['supply']=='close':
        for k in SPACE:
            if k.startswith('pending_'):t[k]=J.DEFAULT[k]
    if t['supply']=='pending':
        for k in (*J.FAMILIES,'n_days','ep_adr','ep_volume','retry_boost'):t[k]=J.DEFAULT[k]
    if t['pending_kind']!='breakout':
        for k in ('pending_n','pending_epsilon','pending_gap_adr'):t[k]=J.DEFAULT[k]
    if t['pending_kind'] not in ('ema9','ema21'):t['pending_delta']=J.DEFAULT['pending_delta']
    if t['pending_kind']!='ep':
        for k in ('pending_gap','pending_volume'):t[k]=J.DEFAULT[k]
    if t['stop_mode']!='adr':t['stop_adr']=J.DEFAULT['stop_adr']
    else:t['stop_pct']=J.DEFAULT['stop_pct']
    if t['stop_mode']=='e6c' and t['supply']=='close':t['stop_pct']=J.DEFAULT['stop_pct']
    if t['add_steps']==1:t['add_spacing_r']=J.DEFAULT['add_spacing_r']
    if not t['trims']:t['trim_frac']=0.
    if t['trim_frac']==0:t['trims']=list(J.DEFAULT['trims'])
    if not t['EP']:
        t['ep_adr']=J.DEFAULT['ep_adr'];t['ep_volume']=J.DEFAULT['ep_volume']
    if not t['N']:t['n_days']=J.DEFAULT['n_days']
    if t['short_trim_frac']==0:t['short_trim_day']=J.DEFAULT['short_trim_day']
    for state in range(5):
        prefix=f'regime_{state}_'
        if t['supply']=='pending':
            for family in J.FAMILIES:t[prefix+'family_'+family]=0.
        else:
            for family in J.FAMILIES:
                if not t[family]:t[prefix+'family_'+family]=0.
        if t['supply']=='close' or t['pending_kind']=='ep':t[prefix+'pending_level']=0.
        if t['stop_mode']!='adr':t[prefix+'stop_adr']=0.
        if t['stop_mode']=='adr' or (t['stop_mode']=='e6c' and t['supply']=='close'):t[prefix+'stop_pct']=0.
        if (t['trail']=='e9' and t[prefix+'trail_step']<0) or (t['trail']=='e21' and t[prefix+'trail_step']>0):
            t[prefix+'trail_step']=0.
        if t['confirm_r']==0:t[prefix+'confirm_r']=0.
        if t['confirm_position']==0:t[prefix+'confirm_position']=0.
        if not t['trim_frac']:
            t[prefix+'trim_frac']=0.;t[prefix+'trims_r']=0.
    return t


def source_pins():
    paths=[Path(__file__),Path(J.__file__),Path(J.js1_scores.__file__),Path(R.E.__file__),Path(R.wf05_engine.simulate.__code__.co_filename),
           Path(js_regime.__file__),Path(H.__file__),
           *(Path(__file__).with_name(k+'.py') for k in ('js1_regime_cv','js1_delivery','js1_verify','js_harness_check')),
           *sorted((Path(__file__).parents[1]/'tests').glob('test_js*.py')),Path(Q.__file__),Path(F.__file__),Path(P.__file__),Path(J.L.__file__),Path(J.U.O.__file__)]
    return {str(p):Q.sha(p) for p in paths}


def input_paths():
    cap=J.CAPACITY/'studies/martin_luk'
    files=[cap/'cap2_models.py',cap/'flow/rounds/CAP1/inputs.json',cap/'flow/rounds/CAP1/selected.json',
        cap/'flow/rounds/CAP1/selected-models.json',cap/'flow/rounds/CAP1/cluster-models.json',
        cap/'flow/rounds/CAP1/work/features.npy',cap/'flow/rounds/CAP1/work/membership.npy',
        cap/'flow/rounds/CAP2/inputs.json',cap/'flow/rounds/CAP2/selected.json',
        cap/'flow/rounds/CAP2/work/features.npy',cap/'flow/rounds/CAP2/work/L010-full-models.json',
        cap/'flow/rounds/CAP2/work/L010-cluster-model.json',cap/'flow/rounds/CAP2/work/B000-cluster-model.json',
        P.FLOW/'rounds/R028/parameters.json',P.FLOW/'rounds/R028/work/likelihood-features.npy',OUT/'work/recognition.npz',
        OUT/'work/selection-index-info.json']
    return files


def input_pins():
    return {str(p):Q.sha(p) for p in input_paths()}


def preregister():
    Q.OUT=OUT;assert not (OUT/PLAN).exists()
    speed=Q.read(OUT/'harness-checks.json')['regime_timings']
    if speed['0']['median']>1 or speed['2']['median']>10:
        raise RuntimeError('Warm harness speed target not yet met; no search registration')
    bench=Q.read(OUT/BENCHMARK)
    cost=max(bench['new_default']['wall_seconds'],max(v['wall_seconds'] for k,v in bench['baseline'].items() if k!='held_cluster'))
    n=720  # 2160 distinct vectors across three independently seeded evolutions
    plan=dict(protocol='JS1-regime-1',space=SPACE,defaults=dict(J.DEFAULT,enabled=True,regime_enabled=True),weights=WEIGHTS,seed=11524,
        trials_per_fold=n,total_trials=3*n,warmup=96,random_fraction=.25,elite=24,mutation_probability=.18,
        baseline=bench['baseline'],source_sha256=source_pins(),input_sha256=input_pins(),
        timing=dict(measured_max_seconds=cost,estimated_seconds=3*n*cost,wall_limit_seconds=12*3600),
        selection='Top 3 per objective per fold; descending objective, fewer active changed fields, trial id. Seal all before validation.',
        validation='One opposite-year replay per distinct sealed vector; same training model; train and test objective > RU + 1e-9; no replacement. Annual qualification also requires valid train/test metrics, each entries >= 52 and nonmissing win_rate <= .35, enforcing existing USER_DIRECTIVES requirements, not new parameter selection. Cluster entries threshold is 52 * window fraction, diagnostic only, never annual qualification.',
        cluster='Independent Jan-Aug / Nov4-Dec training; Sep2-Nov3 held; crossing segments purged.',
        delivery='All annual shortlisted vectors, qualified first in frozen relative-training-gain order; no validation reranking.',
        artifacts='One merged trial summary per vector; sealed temporary fold logs removed after exact merge. Save accounts only for first three annual qualifiers in frozen training order.',
        holding_proxy='max(0, log(mean losing holding sessions / 3)); invented research constraint, not a published trader mean',
        prohibited='No 2026, no new data, no score optimization, no G1 without qualification')
    plan['supersedes_sha256']=Q.sha(OUT/'plan.json')
    Q.write(PLAN,plan);print('registered',3*n,'trials',len(SPACE),'dimensions',flush=True)


def random_theta(rng):
    return canonical(dict(J.DEFAULT,enabled=True,**{k:rng.choice(v) for k,v in SPACE.items()}))


def propose(rng,rows,plan):
    if len(rows)<plan['warmup'] or rng.random()<plan['random_fraction']:return random_theta(rng)
    objective=rng.choice(list(WEIGHTS))
    elite=sorted(rows,key=lambda r:(-r['metric']['objectives'][objective],r['id']))[:plan['elite']]
    a,b=rng.sample(elite,2);t=dict(a['theta'])
    for k,values in SPACE.items():
        if rng.random()<.5:t[k]=b['theta'][k]
        if rng.random()<plan['mutation_probability']:t[k]=rng.choice(values)
    return canonical(t)


def fold_search(job):
    fi,fold,plan,started=job
    Q.OUT=OUT;x=H.load_context()
    path=OUT/f'trials-regime-{fold}.jsonl'
    prior=[]
    if path.exists():
        with path.open() as stream:prior=[json.loads(line) for line in stream if line.strip()]
    rng=random.Random(plan['seed']+fi);rows=[];seen=set()
    with path.open('a',encoding='utf-8') as stream:
        for i in range(plan['trials_per_fold']):
            while True:
                t=propose(rng,rows,plan);identity=Q.digest(t)
                if identity not in seen:break
            seen.add(identity)
            if i<len(prior):
                row=prior[i];assert row['theta']==t,(fold,i,'deterministic resume differs')
            else:
                J.resources();tick=time.perf_counter();m=metric(x,t,fold)
                row=dict(id=f'{fold}-{i+1:04}',fold=fold,theta=t,metric=m,
                         wall_seconds=time.perf_counter()-tick,resources=J.resources())
                stream.write(json.dumps(row,ensure_ascii=False,allow_nan=False,separators=(',',':'))+'\n')
                stream.flush()
                if (i+1)%10==0:print('trial',row['id'],round(row['wall_seconds'],2),flush=True)
            rows.append(row)
            if time.perf_counter()-started>plan['timing']['wall_limit_seconds']:raise RuntimeError('Wall budget reached')
    selected={w:[dict(id=r['id'],theta=r['theta'],training=r['metric']) for r in sorted(rows,
        key=lambda r:(-r['metric']['objectives'][w],sum(r['theta'][k]!=J.DEFAULT[k] for k in SPACE),r['id']))[:3]] for w in WEIGHTS}
    Q.write('sealed-regime-'+fold+'.json',dict(selected=selected,prefix_sha256=Q.sha(path),n=len(rows)))
    return fold,selected


def search(workers=1):
    Q.OUT=OUT;plan=Q.read(OUT/PLAN)
    assert not (OUT/SELECTIONS).exists()
    assert source_pins()==plan['source_sha256'],'Source drift'
    assert input_pins()==plan['input_sha256'],'Input drift'
    H.ensure_cache()  # Must precede any context guard or pool construction.
    started=time.perf_counter()
    jobs=[(fi,fold,plan,started) for fi,fold in enumerate(('2024','2025','cluster'))]
    if workers==2:
        with mp.get_context('fork').Pool(2) as pool:
            selected=dict(pool.imap(fold_search,jobs,chunksize=1))
    else:
        selected=dict(map(fold_search,jobs))
    # Only the parent writes the combined trial log, in deterministic fold order.
    with (OUT/TRIALS).open('w',encoding='utf-8') as target:
        for fold in ('2024','2025','cluster'):
            with (OUT/f'trials-regime-{fold}.jsonl').open() as source:
                for line in source:target.write(line)
    parts={fold:Q.sha(OUT/f'trials-regime-{fold}.jsonl') for fold in ('2024','2025','cluster')}
    Q.write(SELECTIONS,dict(selected=selected,trials_sha256=Q.sha(OUT/TRIALS),fold_sha256=parts,
                           source_sha256=source_pins(),validation_started=False))
    # Every byte is retained in TRIALS; validation and reconciliation use that file.
    for fold in parts:(OUT/f'trials-regime-{fold}.jsonl').unlink()


def hard_lines(training,validation,fold):
    annual=fold in ('2024','2025')
    result=dict(scope='annual' if annual else 'cluster_diagnostic',annual_eligible=annual)
    for name,value in (('training',training),('validation',validation)):
        behavior=value.get('behavior',{})
        threshold=52 if annual else 52*value['fraction']
        win=behavior.get('win_rate')
        checks=dict(valid=bool(value.get('valid',False)),entries=behavior.get('entries',0)>=threshold,
                    win_rate=win is not None and win<=.35,minimum_entries=threshold)
        checks['passed']=checks['valid'] and checks['entries'] and checks['win_rate']
        result[name]=checks
    result['behavior_passed']=result['training']['passed'] and result['validation']['passed']
    result['passed']=annual and result['behavior_passed']
    return result


def validate():
    Q.OUT=OUT;plan=Q.read(OUT/PLAN);selection=Q.read(OUT/SELECTIONS)
    assert source_pins()==plan['source_sha256']
    assert input_pins()==plan['input_sha256']
    assert Q.sha(OUT/TRIALS)==selection['trials_sha256']
    assert not (OUT/VALIDATION_STARTED).exists(),'Validation is single-use'
    Q.write(VALIDATION_STARTED,dict(selections_sha256=Q.sha(OUT/SELECTIONS)))
    H.ensure_cache();x=H.load_context();checks=[]
    for fold,weights in selection['selected'].items():
        unique={}
        for w,candidates in weights.items():
            for c in candidates:
                row=unique.setdefault(c['id'],dict(c,objectives=[]));row['objectives'].append(w)
        test='2025' if fold=='2024' else '2024' if fold=='2025' else 'held_cluster'
        for c in unique.values():
            m=metric(x,c['theta'],test,fold)
            passed={w:(c['training']['objectives'][w]>plan['baseline'][fold]['objectives'][w]+1e-9 and
                       m['objectives'][w]>plan['baseline'][test]['objectives'][w]+1e-9) for w in c['objectives']}
            lines=hard_lines(c['training'],m,fold)
            checks.append(dict(c,fold=fold,test=test,validation=m,passed=passed,hard_lines=lines,
                               qualified=any(passed.values()) and lines['passed']))
            Q.write(VALIDATION,dict(checks=checks,complete=False,selections_sha256=Q.sha(OUT/SELECTIONS)))
            print('validation',c['id'],passed,flush=True)
    Q.write(VALIDATION,dict(checks=checks,complete=True,selections_sha256=Q.sha(OUT/SELECTIONS)))


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=('benchmark','preregister','search','validate'))
    parser.add_argument('--workers',type=int,choices=(1,2),default=1)
    args=parser.parse_args()
    if args.action=='search':search(args.workers)
    else:globals()[args.action]()
