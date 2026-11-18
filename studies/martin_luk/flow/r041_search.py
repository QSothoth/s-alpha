"""Uncapped capture and behavior objective, training seals before any validation."""
from collections import Counter, defaultdict
import argparse
import csv
import gc
import json
import math
from pathlib import Path
import random
import resource
import shutil
import statistics
import time

from studies.martin_luk.flow import r041_run as U

Q,F,P,R,OUT = U.Q,U.F,U.P,U.R,U.OUT
SPACE = dict(kind=['breakout','ema9','ema21','ep'],n=[1,2,5,10,20],epsilon=[0.,.001,.0025,.005,.01],
             gap_adr=[0.,.25,.5,1.,2.],delta=[-.02,-.01,0.,.01,.02],gap=[.02,.05,.10,.15],
             volume_ratio=[.5,1.,1.5,2.],stop_mode=['percent','adr'],stop_pct=[.01,.015,.02,.025,.03,.05],
             stop_adr=[.1,.2,.25,.35,.5],source=['native','likelihood','union'],
             list_size=[3,5,10,15,20],reclaim=[False,True],retry_days=[0,5,10,20,40],retry_max=[0,1,2,3],
             trail=['e9','e21',''],trim_frac=[0.,.10,.15,.25],proof_add_max=[0,1,2])
GROUPS = (('kind','n','epsilon','gap_adr','delta','gap','volume_ratio','reclaim'),
          ('stop_mode','stop_pct','stop_adr'),('source','list_size'),('retry_days','retry_max'),
          ('trail','trim_frac','proof_add_max'))


def windows(fold):
    if fold == 'cluster':
        return [('2025-01-01','2025-08-29'),('2025-11-04','2025-12-31')]
    if fold == 'held_cluster':
        return [('2025-09-02','2025-11-03')]
    return [(fold+'-01-01',fold+'-12-31')]


def combine(components):
    """Merge disjoint flat-start accounts by counts, never by averaging medians."""
    b = dict(components[0][0])
    if len(components) == 1:
        return b
    for key in ('entries','closed','long_entries'):
        b[key] = sum(a[key] for a,_ in components)
    for key in ('single_peak','gross_peak','concurrent_peak'):
        b[key] = max(a[key] for a,_ in components)
    for key in ('gross_mean','concurrent_mean'):
        b[key] = sum(a[key]*n for a,n in components)/sum(n for _,n in components)
    nw = [round(a['win_rate']*a['closed']) for a,_ in components]
    nl = [a['closed']-w for (a,_),w in zip(components,nw)]
    b['win_rate'] = sum(nw)/b['closed'] if b['closed'] else 0.
    for key,counts in (('mean_win',nw),('mean_loss',nl),('holding_win',nw),('holding_loss',nl)):
        b[key] = sum((a[key] or 0.)*n for (a,_),n in zip(components,counts))/sum(counts) if sum(counts) else None
    b['attempts'] = dict(sum((Counter(a['attempts']) for a,_ in components),Counter()))
    b['loss_groups'] = {}
    for group in components[0][0]['loss_groups']:
        n = sum(a['loss_groups'][group]['n'] for a,_ in components)
        loss = sum(a['loss_groups'][group]['loss_sum'] for a,_ in components)
        b['loss_groups'][group] = dict(n=n,loss_sum=loss,mean_loss=loss/n if n else None)
    n = b['long_entries']
    b['stop_width_mean'] = sum((a['stop_width_mean'] or 0.)*a['long_entries'] for a,_ in components)/n if n else None
    b['stop_width_median'] = None
    return b


def raw_captures(A, ac, legs):
    """Same 10% holding clock as v4, but keep negative and greater-than-one capture."""
    days,codes = list(map(str,A['days'])),list(map(str,A['codes']))
    di,ci = {v:i for i,v in enumerate(days)},{v:i for i,v in enumerate(codes)}
    equity = dict(zip(ac['curve']['days'],ac['curve']['equity']))
    result = {}
    for leg in legs:
        bought,sold,buy_value,sell_value = ([0.]*len(days) for _ in range(4))
        for t in ac['trades']:
            if t['side']<0 or t['code']!=leg['code']:
                continue
            for e in t['executions']:
                if e['action']=='end':
                    continue
                d = di[e['time']]
                if e['action'] in ('entry','add'):
                    bought[d] += e['shares']; buy_value[d] += e['shares']*e['price']
                else:
                    sold[d] += e['shares']; sell_value[d] += e['shares']*e['price']
        held,total = [],0.
        for buy,sell in zip(bought,sold):
            total += buy-sell
            held.append(total)
        captured,j = 0.,ci[leg['code']]
        for d in range(leg['first'],leg['peak']+1):
            previous,current = float(A['close'][d-1,j]),float(A['close'][d,j])
            before,after = held[d-1]*previous/equity[days[d-1]],max(0.,held[d])*current/equity[days[d]]
            if before>=.1:
                if held[d]>1e-10:
                    captured += math.log(current/previous)
                elif sold[d]>0:
                    captured += math.log(sell_value[d]/sold[d]/previous)
            elif after>=.1 and bought[d]>0:
                captured += math.log(current/(buy_value[d]/bought[d]))
        gain = math.log(float(A['close'][leg['peak'],j])/float(A['close'][leg['first']-1,j]))
        result[leg['key']] = captured/gain
    return result


def fold_metric(context, theta, fold):
    year = '2024' if fold=='2024' else '2025'
    spans = windows(fold)
    days = [str(d) for d in context['A']['days'] if str(d).startswith(year)]
    fraction = sum(any(lo<=d<=hi for lo,hi in spans) for d in days)/len(days)
    components,captures,seconds = [],{},0.
    widths = []
    for span in spans:
        ac,rules,book,elapsed,A,stats = U.run_account(context,theta,window=span)
        visible = {k:[v for day,v in zip(ac['curve']['days'],values) if span[0]<=day<=span[1]]
                   for k,values in ac['curve'].items()}
        b = Q.behavior(A,dict(ac,curve=visible),year)
        widths += [(t['fill']-t['stop'])/t['fill'] for t in ac['trades'] if t['side']>0]
        components.append((b,sum(span[0]<=d<=span[1] for d in days)))
        legs = [g for g in context['snap']['legs'] if span[0]<=g['first_date']<=g['peak_date']<=span[1]]
        raw = raw_captures(A,ac,legs)
        for key,value in F.V.captures(A,ac,legs).items():
            F.C.close(min(1.,max(0.,raw[key])),value['capture'])
        captures.update(raw)
        seconds += elapsed
        del ac,book
        gc.collect()
    b = combine(components)
    b['stop_width_median'] = statistics.median(widths) if widths else None
    behavior,terms = F.distance(b,year,fraction)
    capture = statistics.fmean(captures.values()) if captures else 0.
    return dict(objective=(behavior+1-capture)/2,behavior_distance=behavior,terms=terms,behavior=b,
                capture_sum=sum(captures.values()),capture_mean=capture,capture_count=sum(v>=.5 for v in captures.values()),
                captures=captures,fraction=fraction,replay_seconds=seconds)


def benchmark():
    context = U.setup()
    disabled = {}
    reference = Q.read(OUT/'diagnosis.json')['close']
    for lev in ('L1','L2','L2.8'):
        ac,_,book,_,_,_ = U.run_account(context,dict(U.DEFAULT,enabled=False),lev)
        identity = Q.digest(ac)
        assert identity==reference[lev]['2']['account_sha256'],lev
        disabled[lev] = dict(account_sha256=identity,explicit_disabled_matches=True)
        del ac,book
    rows = {}
    for fold in ('2024','2025','cluster','held_cluster'):
        tick = time.perf_counter()
        metric = fold_metric(context,None,fold)
        rows[fold] = dict(metric,wall_seconds=time.perf_counter()-tick)
    # One real new-mechanism run sizes the budget; no performance comparison is claimed.
    tick = time.perf_counter()
    new = fold_metric(context,U.DEFAULT,'2025')
    Q.write('benchmark.json',dict(baseline=rows,new_default=dict(new,wall_seconds=time.perf_counter()-tick),
        disabled=disabled,rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


def preregister():
    Q.OUT = OUT
    bench = Q.read(OUT/'benchmark.json')
    scale = max(bench['baseline']['cluster']['wall_seconds'],2*bench['new_default']['wall_seconds'])
    n = max(24,min(72,int(900/scale)))
    pools,seen = {},set()
    for fold,seed in (('2024',4124),('2025',4125),('cluster',41910)):
        rng,pool = random.Random(seed),[]
        while len(pool)<n:
            theta = dict(U.DEFAULT)
            active = rng.sample(list(GROUPS),2) if len(pool)<n//3 else GROUPS
            for group in active:
                for key in group:
                    theta[key] = rng.choice(SPACE[key])
            identity = Q.digest(theta)
            if identity in seen or identity==Q.digest(U.DEFAULT):
                continue
            seen.add(identity)
            pool.append(dict(id=f'{fold}-{len(pool)+1:03}',theta=theta))
        pools[fold] = pool
    sources = [Path(U.__file__),Path(__file__),Path(U.O.__file__),Path(R.E.__file__),Path(R.wf05_engine.simulate.__code__.co_filename),
               Path(F.__file__),Path(Q.__file__)]
    plan = dict(protocol='R041-1',defaults=U.DEFAULT,space=SPACE,pools=pools,fold_trials=n,total_configs=3*n,
                objective='0.5 * (behavior log-distance + 1 - full-market mean raw capture); no v4 or account return',
                behavior_weights=F.WEIGHTS,baseline=bench['baseline'],shortlist_per_fold=3,
                selection='objective ascending, changed knobs ascending, id; seal three even if no improvement, mark failed diagnostics',
                validation='All training folds sealed first; each selected config tested once on opposite year or held cluster; no replacement',
                retain='training and validation objective both strictly below same-window RU; cluster never grants annual qualification',
                delivery='annual qualifiers in frozen descending training-improvement order, then failed diagnostics in that same order to fill three; no validation or v4 reranking',
                budget=dict(seconds_per_fold=1200,estimated_seconds=900,max_warm_trial_seconds=scale),
                source_sha256={str(p.relative_to(R.P.ROOT)):Q.sha(p) for p in sources})
    assert not (OUT/'plan.json').exists()
    Q.write('plan.json',plan)
    print('registered',3*n,flush=True)


def search():
    Q.OUT = OUT
    plan = Q.read(OUT/'plan.json')
    assert not (OUT/'trials.jsonl').exists()
    for path,value in plan['source_sha256'].items():
        assert Q.sha(R.P.ROOT/path)==value,path
    context,selections = U.setup(),{}
    for fold,pool in plan['pools'].items():
        completed,tick = [],time.perf_counter()
        for candidate in pool:
            if time.perf_counter()-tick>plan['budget']['seconds_per_fold']:
                break
            assert shutil.disk_usage(OUT).free>=2*1024**3
            start = time.perf_counter()
            row = dict(candidate,fold=fold,metric=fold_metric(context,candidate['theta'],fold))
            row.update(wall_seconds=time.perf_counter()-start,rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)
            with (OUT/'trials.jsonl').open('a') as stream:
                stream.write(json.dumps(row,ensure_ascii=False,allow_nan=False,separators=(',',':'))+'\n')
            completed.append(row)
            print('trial',candidate['id'],round(row['metric']['objective'],6),flush=True)
        ranked = sorted(completed,key=lambda r:(r['metric']['objective'],sum(r['theta'][k]!=U.DEFAULT[k] for k in U.DEFAULT),r['id']))
        base = plan['baseline'][fold]['objective']
        selections[fold] = [dict(id=r['id'],theta=r['theta'],training=r['metric'],
                                normalized_improvement=(base-r['metric']['objective'])/max(abs(base),1e-12)) for r in ranked[:3]]
        Q.write('sealed-'+fold+'.json',dict(fold=fold,completed=len(completed),selected=selections[fold],
                trials_prefix_sha256=Q.sha(OUT/'trials.jsonl')))
    ordered = sorted((dict(r,train=fold) for fold,rows in selections.items() for r in rows),
                     key=lambda r:(-r['normalized_improvement'],r['id']))
    Q.write('selections.json',dict(selections=selections,ordered=ordered,trials_sha256=Q.sha(OUT/'trials.jsonl'),
            source_sha256=plan['source_sha256'],validation_started=False))


def validate():
    Q.OUT = OUT
    plan,selected = Q.read(OUT/'plan.json'),Q.read(OUT/'selections.json')
    assert not (OUT/'validation.json').exists()
    assert Q.sha(OUT/'trials.jsonl')==selected['trials_sha256']
    context,checks = U.setup(),[]
    for candidate in selected['ordered']:
        train = candidate['train']
        test = '2025' if train=='2024' else '2024' if train=='2025' else 'held_cluster'
        metric = fold_metric(context,candidate['theta'],test)
        passed = (candidate['training']['objective']<plan['baseline'][train]['objective']-1e-9 and
                  metric['objective']<plan['baseline'][test]['objective']-1e-9)
        checks.append(dict(candidate,test=test,validation=metric,passed=passed))
        print('validate',candidate['id'],passed,flush=True)
    Q.write('validation.json',dict(checks=checks,selections_sha256=Q.sha(OUT/'selections.json')))


def finalize():
    Q.OUT = OUT
    selected = Q.read(OUT/'selections.json')
    checks = {r['id']:r for r in Q.read(OUT/'validation.json')['checks']}
    # This order was frozen before validation, including diagnostic filling.
    annual = [r for r in selected['ordered'] if r['train']!='cluster']
    delivered = ([r for r in annual if checks[r['id']]['passed']]+
                 [r for r in annual if not checks[r['id']]['passed']])[:3]
    context,cases = U.setup(),{}
    for candidate in delivered:
        profiles = {}
        for lev in ('L1','L2','L2.8'):
            profiles[lev] = {str(level):U.detailed(context,candidate['theta'],lev,level,
                candidate['id']+'-'+lev+'-'+str(level) if lev=='L2.8' else None) for level in (0,1,2)}
        cases[candidate['id']] = dict(theta=candidate['theta'],qualified=checks[candidate['id']]['passed'],
                                     validation=checks[candidate['id']],profiles=profiles)
        Q.write('results.json',dict(cases=cases,g1={},holdout=None))
        print('final',candidate['id'],profiles['L2.8']['2']['score']['score'],flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action',choices=('benchmark','preregister','search','validate','finalize'))
    globals()[parser.parse_args().action]()
