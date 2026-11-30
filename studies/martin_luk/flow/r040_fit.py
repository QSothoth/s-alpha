"""Preregistered R040 random search: year-local objectives, sealed validation."""
from collections import defaultdict
from dataclasses import asdict, replace
import argparse
import gc
import math
import mmap
import json
import random
import resource
from pathlib import Path
import shutil
import statistics
import time

import numpy as np

from studies.martin_luk.flow import r040_search as Q, r035_values as V, r036_check as C
from studies.martin_luk import rflow_likelihood as LI

P, R, L, OUT = Q.P, Q.R, Q.L, Q.OUT
DEFAULT = dict(initial_mode='weight', initial_risk=.005, stop_floor=.01, stop_cap=.05,
               skip_width=1., skip_gap=100., proof_risk_cap=0., position_cap=.30,
               daily=4, open=11, gross=2.8, likelihood_k=5, native_quota=99,
               likelihood_quota=99, retry_days=20, retry_max=0)
WEIGHTS = dict(entries=1., win_rate=1., mean_win=1., mean_loss=2., single_peak=2., gross_peak=.5)


def distance(b, year, fraction=1.):
    targets = dict(entries=(423 if year=='2024' else 940)*fraction,
                   win_rate=.25 if year=='2024' else .22, mean_win=.15 if year=='2024' else .141,
                   mean_loss=.03 if year=='2024' else .021, single_peak=(.25,.30), gross_peak=2.8)
    terms = {}
    for key, target in targets.items():
        value = abs(b[key] or 0.)
        if isinstance(target, tuple):
            target = min(target[1], max(target[0], value))
        terms[key] = abs(math.log(max(value, 1e-12)/target))
    return sum(WEIGHTS[k]*v for k,v in terms.items())/sum(WEIGHTS.values()), terms


def order(A, d, e, rules, theta):
    if e[2] < 0:
        return e
    f, j = e[3], e[1]
    raw = max(0., (f-float(A['low'][d,j]))/f)
    prior = float(A['close'][d-1,j])
    gap = abs(float(A['open'][d,j])/prior-1) if prior > 0 else 0.
    if raw > theta['skip_width'] or gap > theta['skip_gap']:
        return None
    fields = list(e)
    if theta['stop_floor'] != .01 or theta['stop_cap'] != .05:
        adr = float(A['adr'][d-1,j])
        cap = min(theta['stop_cap'], adr/200) if math.isfinite(adr) else theta['stop_cap']
        if cap < theta['stop_floor']:
            return None
        width = max(theta['stop_floor'], min(cap, raw))
        fields[4] = f*(1-width)
    fields.extend([None]*max(0, 10-len(fields)))
    desired = (.25*abs(f-fields[4])/f if theta['initial_mode']=='weight' else theta['initial_risk'])
    fields[9] = desired/rules.risk/float(A['e8_scale'][d])
    fields[8] = min(fields[8] if fields[8] is not None else theta['position_cap'], theta['position_cap'])
    return tuple(fields)


class RetryGate(L.RetryList):
    """R039 memory, with cached indices and explicit supply-only limits."""
    def __init__(self, A, rules, theta=None, names=None, retention=20, window=None):
        super().__init__(A, rules, names, retention)
        self.theta, self.window, self.counts = theta, window, defaultdict(int)

    def __call__(self, d, orders, positions, trades):
        if self.window is not None and not self.window[0] <= self.days[d] <= self.window[1]:
            self.seen = len(trades)
            self.watched.clear()
            return list(orders)
        for t in trades[self.seen:]:
            if t['side'] <= 0 or (self.names is not None and t['code'] not in self.names):
                continue
            j = self.ci[t['code']]
            self.watched.pop(j, None)
            self.counts[j] = self.counts[j]+1 if t['kind']==L.KIND else 0
            if t['why'] in L.STOPS:
                self.watched[j] = dict(exit=self.di[t['exit']], entry=t['entry'], why=t['why'])
        self.seen = len(trades)
        result = list(orders)
        for j, previous in sorted(list(self.watched.items()), key=lambda kv: self.codes[kv[0]]):
            age = d-previous['exit']
            if self.retention is not None and (age > self.retention or not self.A['e9'][d,j] > self.A['e21'][d,j]):
                del self.watched[j]
                self.counts.pop(j, None)
                continue
            if age <= 0 or j in positions or not L.E.D.buy_points(self.A,d,j):
                continue
            if self.theta and self.theta['retry_max'] and self.counts[j] >= self.theta['retry_max']:
                continue
            if any(e[1]==j and e[2]>0 for e in result):
                continue
            f, low, adr = map(float, (self.A['close'][d,j], self.A['low'][d,j], self.A['adr'][d-1,j]))
            cap = min(.05, adr/200) if math.isfinite(adr) else .05
            width = max(.01,min(cap,abs(f-low)/f))
            e = ((0,(10**6,d,self.codes[j])),j,1,f,f*(1-width),L.KIND,None,None,.30,
                 .25*abs(f-f*(1-width))/f/self.rules.risk/float(self.A['e8_scale'][d]))
            if self.theta:
                e = order(self.A,d,e,self.rules,self.theta)
            if e is not None:
                result.append(e)
        result.sort(key=lambda e:e[0])
        self.resolved[d] = result
        return result


def prepare(context):
    """Rank one date at a time; release the 444 MiB mapped feature pages each date."""
    A, snap = context['A'], context['snap']
    cube = np.load(P.FLOW/'rounds/R028/work/likelihood-features.npy', mmap_mode='r')
    models = Q.read(P.FLOW/'rounds/R028/parameters.json')['models']
    codes = list(map(str,A['codes']))
    ranks = {}
    for d,day in enumerate(map(str,A['days'])):
        if not d or day[:4] not in Q.YEARS:
            continue
        scores = LI.score_rows(cube[d],cube[d-1],models['crossfit'][day[:4]]['10'])
        ids = np.flatnonzero(cube[d,:,LI.FI['basic']]==1)
        ranks[day] = [codes[j] for j in sorted(ids,key=lambda j:(-scores[j],codes[j]))[:20]]
        assert ranks[day][:5] == context['sources']['H4'][3].get(day,[]), day
        cube._mmap.madvise(mmap.MADV_DONTNEED)
    del cube
    expanded, metadata = LI.entry_book(A,ranks)
    context['ranked'] = ranks
    context['expanded'] = expanded
    context['expanded_meta'] = metadata
    context['native_keys'] = {(str(A['codes'][e[1]]),str(A['days'][d]))
                              for d,row in enumerate(context['sources']['v5'][0]) for e in row if e[2]>0}
    context['names'] = set(Q.read(P.FLOW/'rounds/R039/diagnosis_checks.json')['pool_names'])
    return context


def build(context, theta, lev, level, window=None):
    A, snap, cfg = (context[k] for k in ('A','snap','cfg'))
    source, metadata, base, picks = context['sources']['U']
    rules = R.capital.candidate_rules(L.X.policy(base,'PE'),cfg['capital'],lev)
    if theta:
        rules = replace(rules, max_position=theta['position_cap'], winner_target_weight=theta['position_cap'],
                        proof_risk_cap=theta['proof_risk_cap'],max_new_long=theta['daily'],
                        max_open=theta['open'],max_gross=min(rules.max_gross,theta['gross']))
        source, metadata, picks = [], dict(metadata), {}
        native = context['sources']['v5'][0]
        for d,day in enumerate(map(str,A['days'])):
            longs = sorted((e for e in native[d] if e[2]>0),key=lambda e:e[0])[:theta['native_quota']]
            own = {e[1] for e in longs}
            likelihood = [e for e in context['expanded'][d] if e[0][0]<theta['likelihood_k']]
            longs += [e for e in likelihood if e[1] not in own][:theta['likelihood_quota']]
            row = []
            for rank,e in enumerate(longs):
                e = ((0,(rank,d,str(A['codes'][e[1]]))),*e[1:])
                updated = order(A,d,e,rules,theta)
                if updated is not None:
                    row.append(updated)
                    key = str(A['codes'][e[1]]),day
                    if key not in metadata and key not in context['native_keys']:
                        metadata[key] = context['expanded_meta'][key]
            row += [e for e in native[d] if e[2]<0]
            source.append(row)
            picks[day] = [str(A['codes'][e[1]]) for e in row if e[2]>0]
    else:
        source = P.execution_book(A,source,rules,'D25')
    A['_focus_picks'] = picks
    book = []
    for day,row in zip(map(str,A['days']),source):
        if window is not None and not window[0] <= day <= window[1]:
            row = []
        if level==1:
            row = [e for e in row if str(A['codes'][e[1]]) in context['names']]
        book.append(row)
    gate = RetryGate(A,rules,theta,context['names'] if level==1 else None,
                     None if level==1 else theta['retry_days'] if theta else 20,window)
    return book, metadata, rules, gate


def run_account(context, theta=None, lev='L2.8', level=2, window=None):
    book, meta, rules, gate = build(context,theta,lev,level,window)
    started = time.perf_counter()
    ac, track = R.E.simulate(context['A'],book,rules,meta,window[1] if window else context['snap']['end'],
                           close_book_filter=gate)
    return ac, rules, [gate.resolved.get(d,[]) for d in range(len(book))], time.perf_counter()-started


def fold_metric(context, theta, fold):
    year = '2024' if fold=='2024' else '2025'
    windows = ([(year+'-01-01',year+'-12-31')] if fold not in ('cluster','held_cluster') else
               [('2025-01-01','2025-08-29'),('2025-11-04','2025-12-31')] if fold=='cluster' else
               [('2025-09-02','2025-11-03')])
    all_days = [str(d) for d in context['A']['days'] if str(d).startswith(year)]
    fraction = sum(any(lo<=d<=hi for lo,hi in windows) for d in all_days)/len(all_days)
    components = []
    captures = {}
    seconds = 0.
    for window in windows:
        # A segment crossing a fold boundary has no complete, unexposed target here.
        legs = [g for g in context['snap']['legs'] if window[0]<=g['first_date']<=g['peak_date']<=window[1]]
        ac,rules,book,elapsed = run_account(context,theta,window=window)
        visible_curve = {k:[v for day,v in zip(ac['curve']['days'],values) if window[0]<=day<=window[1]]
                         for k,values in ac['curve'].items()}
        b = Q.behavior(context['A'],dict(ac,curve=visible_curve),year)
        days = sum(window[0]<=d<=window[1] for d in all_days)
        components.append((b,days))
        del ac,book
        ac,_,book,elapsed1 = run_account(context,theta,level=1,window=window)
        captures.update({k:v['capture'] for k,v in V.captures(context['A'],ac,legs).items()})
        del ac,book
        seconds += elapsed+elapsed1
        gc.collect()
    b = dict(components[0][0])
    if len(components)>1:
        for k in ('entries','closed','long_entries'):
            b[k] = sum(a[k] for a,_ in components)
        for k in ('single_peak','gross_peak','concurrent_peak'):
            b[k] = max(a[k] for a,_ in components)
        for k in ('gross_mean','concurrent_mean'):
            b[k] = sum(a[k]*n for a,n in components)/sum(n for _,n in components)
        nw = [a['win_rate']*a['closed'] for a,_ in components]
        nl = [a['closed']-w for (a,_),w in zip(components,nw)]
        b['win_rate'] = sum(nw)/b['closed']
        for k,counts in (('mean_win',nw),('mean_loss',nl),('holding_win',nw),('holding_loss',nl)):
            b[k] = sum((a[k] or 0.)*n for (a,_),n in zip(components,counts))/sum(counts) if sum(counts) else None
    value, terms = distance(b,year,fraction)
    return dict(distance=value,terms=terms,behavior=b,capture_sum=sum(captures.values()),
                capture_count=sum(v>=.5 for v in captures.values()),captures=captures,
                fraction=fraction,replay_seconds=seconds)


def benchmark():
    context = prepare(Q.setup())
    checks = {}
    reference = Q.read(OUT/'diagnosis.json')
    for lev in ('L1','L2','L2.8'):
        ac,_,_,seconds = run_account(context,lev=lev)
        assert Q.digest(ac) == reference[lev]['reconstruction']['account_sha256'], lev
        checks[lev] = dict(seconds=seconds,account_sha256=Q.digest(ac),match=True)
        del ac
        gc.collect()
    ac,_,_,seconds = run_account(context,DEFAULT)
    if Q.digest(ac) != reference['L2.8']['reconstruction']['account_sha256']:
        original = Q.read(OUT/'work/RU-L2.8-level2.json')['account']
        differences = list(P.D.D.D.Q.differences(json.loads(json.dumps(ac)),original))
        Q.write('work/default-differences.json',dict(paths=differences[:30],account=ac))
        raise AssertionError(('parameter defaults',differences[:10]))
    checks['parameter_defaults'] = dict(seconds=seconds,match=True)
    del ac
    folds = {}
    for fold in ('2024','2025','cluster','held_cluster'):
        started = time.perf_counter()
        folds[fold] = fold_metric(context,None,fold)
        folds[fold]['wall_seconds'] = time.perf_counter()-started
        print('benchmark',fold,folds[fold]['wall_seconds'],folds[fold]['distance'],flush=True)
    Q.write('benchmark.json',dict(checks=checks,folds=folds,
            peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024,
            timing_note='One warm run per fold; wall includes simulation, behavior, coverage and collection; not a speed comparison'))


RANGES = dict(initial_risk=[.0025,.0125],stop_floor=[.005,.015],stop_cap=[.02,.05],
              skip_width=[.03,.15],skip_gap=[.03,.15],proof_risk_cap=[.001,.015],
              position_cap=[.20,.35],daily=[2,8],open=[6,18],gross=[1.5,2.8],
              likelihood_k=[3,20],native_quota=[1,6],likelihood_quota=[2,20],
              retry_days=[5,40],retry_max=[0,6])
GROUPS = (('initial_mode','initial_risk'),('stop_floor','stop_cap','skip_width','skip_gap'),
          ('proof_risk_cap','position_cap'),('daily','open','gross'),
          ('likelihood_k','native_quota','likelihood_quota'),('retry_days','retry_max'))
INTEGERS = {'daily','open','likelihood_k','native_quota','likelihood_quota','retry_days','retry_max'}


def preregister():
    bench = Q.read(OUT/'benchmark.json')
    pair = max(bench['folds'][f]['wall_seconds'] for f in ('2024','2025','cluster'))
    n = max(24,min(96,int(600/pair)))
    pools, seen = {}, set()
    for fold,seed in (('2024',4024),('2025',4025),('cluster',40910)):
        rng = random.Random(seed)
        pool = []
        while len(pool)<n:
            theta = dict(DEFAULT)
            active = rng.sample(list(GROUPS),2) if len(pool)<n//3 else GROUPS
            keys = {k for group in active for k in group}
            for k in sorted(keys):
                if k=='initial_mode':
                    theta[k] = 'risk'
                elif k in INTEGERS:
                    theta[k] = rng.randint(*RANGES[k])
                else:
                    lo,hi = RANGES[k]
                    theta[k] = round(math.exp(rng.uniform(math.log(lo),math.log(hi))),6)
            if theta['stop_floor']>=theta['stop_cap']:
                continue
            identity = Q.digest(theta)
            if identity in seen:
                continue
            seen.add(identity)
            pool.append(dict(id=f'{fold}-{len(pool)+1:03}',theta=theta))
        pools[fold] = pool
    plan = dict(protocol='R040-B-1',ranges=RANGES,defaults=DEFAULT,weights=WEIGHTS,
                fold_trials=n,total_candidate_configs=3*n,pools=pools,
                shortlist_per_fold=3,search_seconds_per_fold=900,
                validation='Seal each training shortlist; evaluate each selected config on its other year exactly once; no replacement',
                cluster='Train independent flat-start Jan-Aug and Nov4-Dec windows; hold Sep2-Nov3 including the final TSLA peak; purge crossing segments',
                capture_constraint='training level1 raw capture sum and count >= same-fold RU baseline; final continuous level1 also checked',
                selection='training distance ascending, then fewer changed knobs, then id; improvement >1e-9',
                final_order='normalized training improvement descending; retain first three whose other-year distance and capture pass; no validation reranking',
                budget_basis=dict(max_warm_fold_seconds=pair,target_seconds_per_fold=600),
                baseline=bench['folds'],source_sha256={str(p.relative_to(R.P.ROOT)):Q.sha(p) for p in
                    (Path(__file__),Path(Q.__file__),Path(R.wf05_engine.simulate.__code__.co_filename))})
    assert not (OUT/'plan.json').exists(), 'Registration is immutable'
    Q.write('plan.json',plan)
    print('registered',3*n,'candidate configurations',flush=True)


def append(row):
    assert shutil.disk_usage(OUT).free>=2*1024**3, 'Disk below 2 GiB'
    with (OUT/'trials.jsonl').open('a') as stream:
        stream.write(json.dumps(row,ensure_ascii=False,allow_nan=False,separators=(',',':'))+'\n')


def feasible(metric,base):
    return metric['capture_sum']+1e-9>=base['capture_sum'] and metric['capture_count']>=base['capture_count']


def search():
    plan = Q.read(OUT/'plan.json')
    assert not (OUT/'trials.jsonl').exists(), 'Search must not silently restart'
    for name,value in plan['source_sha256'].items():
        assert Q.sha(R.P.ROOT/name)==value,name
    context = prepare(Q.setup())
    selections = {}
    for fold,pool in plan['pools'].items():
        started = time.perf_counter()
        base = plan['baseline'][fold]
        completed = []
        for candidate in pool:
            if time.perf_counter()-started>plan['search_seconds_per_fold']:
                break
            tick = time.perf_counter()
            metric = fold_metric(context,candidate['theta'],fold)
            row = dict(**candidate,fold=fold,metric=metric,feasible=feasible(metric,base),
                       wall_seconds=time.perf_counter()-tick,
                       rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)
            append(row)
            completed.append(row)
            print('trial',candidate['id'],'seconds',round(row['wall_seconds'],2),'feasible',row['feasible'],flush=True)
        ranked = [r for r in completed if r['feasible'] and r['metric']['distance']<base['distance']-1e-9]
        ranked.sort(key=lambda r:(r['metric']['distance'],sum(r['theta'][k]!=DEFAULT[k] for k in DEFAULT),r['id']))
        selections[fold] = [dict(id=r['id'],theta=r['theta'],training=r['metric'],
            normalized_improvement=(base['distance']-r['metric']['distance'])/base['distance']) for r in ranked[:3]]
        Q.write(f'sealed-{fold}.json',dict(fold=fold,completed=len(completed),eligible=len(ranked),
                selected=selections[fold],trials_prefix_sha256=Q.sha(OUT/'trials.jsonl')))
    Q.write('selections.json',dict(selections=selections,trials_sha256=Q.sha(OUT/'trials.jsonl'),
                source_sha256=plan['source_sha256'],validation_started=False))


def validate():
    selected = Q.read(OUT/'selections.json')
    plan = Q.read(OUT/'plan.json')
    assert Q.sha(OUT/'trials.jsonl')==selected['trials_sha256']
    assert not (OUT/'validation.json').exists(), 'Validation is once only'
    context = prepare(Q.setup())
    checks, retained = [], []
    ordered = sorted((dict(r,train=fold) for fold,rows in selected['selections'].items() for r in rows),
                     key=lambda r:(-r['normalized_improvement'],r['id']))
    for candidate in ordered:
        train = candidate['train']
        test = '2025' if train=='2024' else '2024' if train=='2025' else 'held_cluster'
        metric = fold_metric(context,candidate['theta'],test)
        base = plan['baseline'][test]
        passed = feasible(metric,base) and metric['distance']<base['distance']-1e-9
        row = dict(**candidate,test=test,validation=metric,passed=passed)
        checks.append(row)
        if passed and train!='cluster':
            retained.append(row)
        print('validation',candidate['id'],test,passed,flush=True)
    Q.write('validation.json',dict(checks=checks,retained_order=[r['id'] for r in retained],
            selected_sha256=Q.sha(OUT/'selections.json'),trials_sha256=selected['trials_sha256']))


def detailed(A,snap,cfg,ac,rules,book):
    row = P.summarize(A,snap,cfg,ac,rules,book)
    value = V.measure(A,ac,asdict(rules),snap['legs'],cfg)
    total,annual = C.score(ac,value,snap['legs'],cfg)
    C.close(total,row['score']['score'])
    C.close(value['peak_gross'],row['peak_gross'])
    for y in Q.YEARS:
        for part,v in annual[y]['parts'].items():
            C.close(v,row['score']['annual'][y]['parts'][part]['score'])
        for k in ('inside','outside','return','inside_return','outside_return'):
            C.close(value['annual'][y][k],row['attribution'][y][k])
    for leg in row['layers']['segments']:
        C.close(value['captures'][leg['key']]['capture'],leg['capture'])
        C.close(value['captures'][leg['key']]['max_weight'],leg['max_weight'])
    row['behavior'] = {y:Q.behavior(A,ac,y) for y in Q.YEARS}
    row['account_sha256'] = Q.digest(ac)
    row['rules'] = asdict(rules)
    row['single_extremes'] = single_extremes(A,ac)
    row['independent'] = dict(score=total,parts=annual,all_captures_match=True,attribution_match=True)
    row['risk_checks'] = dict(adds=0,violations=0)
    for t in ac['trades']:
        if t['side']<=0:
            continue
        first = t['executions'][0]
        unit = first['shares']*abs(t['fill']-t['stop'])
        C.close(t['r'],t['pnl']/unit)
        for e in t['executions']:
            if e['action']=='add' and 'risk_at_stop' in e:
                row['risk_checks']['adds'] += 1
                assert e['risk_at_stop']<=e['risk_budget']+1e-9
    return row


def single_extremes(A,ac):
    di = {str(day):d for d,day in enumerate(A['days'])}
    ci = {str(code):j for j,code in enumerate(A['codes'])}
    eq = dict(zip(ac['curve']['days'],ac['curve']['equity']))
    peaks = {y:{s:dict(weight=0.) for s in ('long','short')} for y in Q.YEARS}
    for t in ac['trades']:
        lo,hi,j = di[t['entry']],di[t['exit']]+1,ci[t['code']]
        delta = np.zeros(hi-lo)
        for e in t['executions']:
            if e['action']!='end':
                delta[di[e['time']]-lo] += e['shares']*(1 if e['action'] in ('entry','add') else -1)
        held = np.cumsum(delta)
        last = t['fill']
        for k,d in enumerate(range(lo,hi)):
            price = float(A['close'][d,j])
            if math.isfinite(price):
                last = price
            day = str(A['days'][d])
            weight = max(0.,float(held[k]))*last/eq[day]
            key = 'long' if t['side']>0 else 'short'
            if weight>peaks[day[:4]][key]['weight']:
                peaks[day[:4]][key] = dict(weight=weight,day=day,code=t['code'])
    return peaks


def zero_account(context,theta,lev):
    A,snap,cfg = (context[k] for k in ('A','snap','cfg'))
    B = P.with_etf(A)
    B['_focus_picks'] = context['sources']['H4'][3]
    _,_,rules,_ = build(context,theta,lev,2)
    rules = P.close_short_rules(rules)
    native,meta,_,_ = context['sources']['H4']
    source,metadata = P.full_book(B,snap,native,meta,context['rows'])
    source = L.E.retry_book(B,source,snap['legs'],'PE')
    book = [[updated for e in row if (updated:=order(B,d,e,rules,theta)) is not None]
            for d,row in enumerate(source)]
    gate = L.E.RetryFilter(B,snap['legs'],'PE')
    ac,_ = R.E.simulate(B,book,rules,metadata,snap['end'],close_book_filter=gate)
    row = detailed(B,snap,cfg,ac,rules,[gate.resolved.get(d,[]) for d in range(len(book))])
    return row


def prefix(context,theta,ac,cut):
    from studies.martin_luk.flow.r029_verify import events
    stop = context['snap']['calendar'].index(cut)+1
    n = len(context['A']['days'])
    def truncate(value):
        if isinstance(value,np.ndarray) and value.ndim and len(value)==n:
            return value[:stop]
        if isinstance(value,dict):
            return {k:truncate(v) for k,v in value.items()}
        return value
    short = dict(context,A={k:truncate(v) for k,v in context['A'].items() if k!='_acceleration_cache'},
                 snap=dict(context['snap'],end=cut,calendar=context['snap']['calendar'][:stop]),
                 sources={label:(source[0][:stop],source[1],source[2],{k:v for k,v in source[3].items() if k<=cut})
                          for label,source in context['sources'].items()},
                 expanded=context['expanded'][:stop])
    # Bound every visible price/EMA length without duplicating the market in this 4 GiB VPS.
    replay,_,_,_ = run_account(short,theta)
    left,right = events(replay,cut),events(ac,cut)
    assert not list(P.D.D.D.Q.differences(left,right)),cut
    values = [v for d,v in zip(ac['curve']['days'],ac['curve']['equity']) if d<=cut]
    np.testing.assert_allclose(replay['curve']['equity'],values,rtol=0,atol=1e-10)
    return dict(cut=cut,events=len(left),equity_max_error=max(abs(a-b) for a,b in zip(values,replay['curve']['equity'])))


def finalize():
    validation = Q.read(OUT/'validation.json')
    context = prepare(Q.setup())
    Q.write('baseline_single_extremes.json',{lev:single_extremes(context['A'],
        Q.read(OUT/f'work/RU-{lev}-level2.json')['account']) for lev in ('L1','L2.8')})
    reference = Q.read(P.FLOW/'rounds/R039/execution.json')['RU']['L2.8']['1']
    base = {r['key']:r['capture'] for r in reference['layers']['segments']}
    checks = {r['id']:r for r in validation['checks']}
    cases,rejected,prefixes = {},{},[]
    for name in validation['retained_order']:
        theta = checks[name]['theta']
        ac,rules,book,_ = run_account(context,theta,level=1)
        captures = {k:v['capture'] for k,v in V.captures(context['A'],ac,context['snap']['legs']).items()}
        passes = sum(captures.values())+1e-9>=sum(base.values()) and sum(v>=.5 for v in captures.values())>=sum(v>=.5 for v in base.values())
        if not passes:
            rejected[name] = dict(reason='continuous level1 capture guard',capture_sum=sum(captures.values()),
                                  capture_count=sum(v>=.5 for v in captures.values()),baseline_sum=sum(base.values()))
            del ac,book
            continue
        one = detailed(context['A'],context['snap'],context['cfg'],ac,rules,book)
        del ac,book
        profiles = {}
        for lev in ('L1','L2','L2.8'):
            profiles[lev] = {}
            for level in (1,2):
                if lev=='L2.8' and level==1:
                    row = one
                else:
                    ac,rules,book,seconds = run_account(context,theta,lev,level)
                    row = detailed(context['A'],context['snap'],context['cfg'],ac,rules,book)
                    row['replay_seconds'] = seconds
                    if lev=='L2.8' and level==2:
                        for cut in ('2025-09-30','2025-10-15'):
                            prefixes.append(dict(candidate=name,**prefix(context,theta,ac,cut)))
                    del ac,book
                profiles[lev][str(level)] = row
            profiles[lev]['0'] = zero_account(context,theta,lev)
            gc.collect()
        cases[name] = dict(theta=theta,validation=checks[name],profiles=profiles)
        Q.write('results.json',dict(cases=cases,rejected=rejected,prefixes=prefixes))
        print('final',name,profiles['L2.8']['2']['score']['score'],flush=True)
        if len(cases)==3:
            break
    Q.write('results.json',dict(cases=cases,rejected=rejected,prefixes=prefixes,
              peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024,g1={},holdout=None))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action',choices=('benchmark','preregister','search','validate','finalize'))
    globals()[parser.parse_args().action]()
