"""Independent fill formulas, cash ledger and bounded execution-prefix checks."""
from dataclasses import asdict
import argparse
from collections import defaultdict
import gc
import hashlib
import json
import math

import numpy as np

from studies.martin_luk.flow import r041_run as U
from studies.martin_luk.flow.r040_cash_check import cash_ledger
from studies.martin_luk.flow.r029_verify import events

Q,F,P,R,OUT = U.Q,U.F,U.P,U.R,U.OUT


def match(A,d,j,t):
    """Independent scalar path; never calls pending(), resolve() or the engine."""
    prev = float(A['close'][d-1,j])
    priorlow = float(A['low'][d-1,j])
    adr = prev*float(A['adr'][d-1,j])/100
    opening,high,low = (float(A[k][d,j]) for k in ('open','high','low'))
    if not all(math.isfinite(v) and v>0 for v in (prev,priorlow,adr,opening,high,low)):
        return None
    k = t['kind']
    if k=='breakout':
        values = [float(v) for v in A['high'][d-t['n']:d,j]]
        if not all(math.isfinite(v) and v>0 for v in values):
            return None
        level = max(values)*(1+t['epsilon'])
        if high<level or opening>level+t['gap_adr']*adr:
            return None
        fill = max(opening,level)
    elif k=='ep':
        volumes = [float(v) for v in A['_stage_panel']['volume'][d-21:d-1,j]]
        volume = float(A['_stage_panel']['volume'][d-1,j])
        if not all(math.isfinite(v) and v>=0 for v in volumes) or not math.isfinite(volume):
            return None
        if opening<prev*(1+t['gap']) or sum(volumes)<=0 or volume<t['volume_ratio']*sum(volumes)/20:
            return None
        fill = opening
    else:
        level = float(A['e9' if k=='ema9' else 'e21'][d-1,j])*(1+t['delta'])
        if not math.isfinite(level) or (opening>level and low>level):
            return None
        fill = min(opening,level)
        if t['reclaim']:
            fill = float(A['close'][d,j])
            if not math.isfinite(fill) or fill<level:
                return None
    stop = max(priorlow,fill*(1-t['stop_pct'])) if t['stop_mode']=='percent' else fill-t['stop_adr']*adr
    return (fill,stop,low<=stop) if 0<stop<fill else None


def fills(A,ac,theta):
    ci = {str(c):j for j,c in enumerate(A['codes'])}
    di = {str(s):d for d,s in enumerate(A['days'])}
    n,stopped = 0,0
    for trade in ac['trades']:
        if trade['side']<0 or not trade['kind'].startswith('r041_'):
            continue
        value = match(A,di[trade['entry']],ci[trade['code']],theta)
        assert value is not None,(trade['code'],trade['entry'])
        f,s,hit = value
        F.C.close(f,trade['fill'])
        F.C.close(s,trade['stop'])
        if hit:
            assert trade['why']=='stop_day0' and trade['exit']==trade['entry']
            F.C.close(trade['executions'][-1]['price'],s)
            stopped += 1
        n += 1
    return dict(checked=n,first_day_stops=stopped)


def cut_context(context,cut):
    stop = list(map(str,context['A']['days'])).index(cut)+1
    size = len(context['A']['days'])
    def shorter(v):
        if isinstance(v,np.ndarray) and v.ndim and len(v)==size:
            return v[:stop]
        if isinstance(v,dict):
            return {k:shorter(x) for k,x in v.items()}
        return v
    return dict(context,A={k:shorter(v) for k,v in context['A'].items() if k!='_acceleration_cache'},
        snap=dict(context['snap'],end=cut,calendar=context['snap']['calendar'][:stop]),
        sources={label:(b[:stop],m,r,{k:v for k,v in picks.items() if k<=cut})
                 for label,(b,m,r,picks) in context['sources'].items()},expanded=context['expanded'][:stop])


def prefixes(context,theta,ac):
    rows = []
    for cut in ('2025-09-30','2025-10-15'):
        short = cut_context(context,cut)
        actual,_,book,_,_,_ = U.run_account(short,theta)
        assert not list(P.D.D.D.Q.differences(events(actual,cut),events(ac,cut))),cut
        eq = [v for d,v in zip(ac['curve']['days'],ac['curve']['equity']) if d<=cut]
        np.testing.assert_allclose(eq,actual['curve']['equity'],atol=1e-9,rtol=0)
        rows.append(dict(cut=cut,events=len(events(actual,cut)),equity_error=max(abs(a-b) for a,b in zip(eq,actual['curve']['equity']))))
        del actual,book
    return rows


def diagnosis():
    context = U.setup()
    B = P.with_etf(context['A'])
    ci = {str(c):j for j,c in enumerate(B['codes'])}
    di = {str(s):d for d,s in enumerate(B['days'])}
    tickets = {(g['first_date'],g['code']) for g in context['snap']['legs']}
    tickets |= {(r['entry_date'],'US.'+r['ticker']) for r in context['rows'] if r['entry_date'] and r['side']=='long'}
    independent = {}
    for kind in ('breakout','ema9','ema21','ep'):
        theta = dict(U.DEFAULT,kind=kind)
        policy = U.O.OrderPolicy(**{k:theta[k] for k in U.POLICY_KEYS})
        evidence = []
        for day,code in sorted(tickets):
            d,j = di[day],ci[code]
            own = match(B,d,j,theta)
            plan = U.O.pending(B,d,j,policy)
            main,_ = U.O.resolve(B,d,plan,policy,R.wf05_engine.Rules()) if plan else (None,'missing')
            assert (own is None)==(main is None),(kind,day,code)
            if own:
                F.C.close(own[0],main[3]); F.C.close(own[1],main[4])
                assert own[2]==(main[6] is not None)
            evidence.append(dict(day=day,code=code,fill=own[0] if own else None,
                                 stop=own[1] if own else None,stop_day0=bool(own and own[2])))
        independent[kind] = evidence
    del B
    accounts = {}
    for kind in ('breakout','ema9','ema21','ep'):
        for level in (0,1,2):
            A = P.with_etf(context['A']) if level==0 else context['A']
            saved = Q.read(OUT/f'work/{kind}-L2.8-{level}.json')
            accounts[kind+'/'+str(level)] = fills(A,saved['account'],dict(U.DEFAULT,kind=kind))
            if level==2:
                accounts[kind+'/'+str(level)]['cash'] = cash_ledger(A,saved['account'],R.wf05_engine.Rules(**saved['rules']))
            del A,saved
            gc.collect()
    short = cut_context(context,'2025-09-30')
    d = len(short['A']['days'])
    n = 0
    for kind in ('breakout','ema9','ema21','ep'):
        theta = dict(U.DEFAULT,kind=kind)
        assert U.shortlist(context,d,theta)==U.shortlist(short,d,theta)
        policy = U.O.OrderPolicy(**{k:theta[k] for k in U.POLICY_KEYS})
        for code in U.shortlist(context,d,theta):
            j = ci[code]
            assert U.O.pending(context['A'],d,j,policy)==U.O.pending(short['A'],d,j,policy)
            n += 1
    Q.write('diagnosis_independent.json',dict(tickets=independent,accounts=accounts,real_plan_prefix_checks=n))


def final():
    context = U.setup()
    cases = Q.read(OUT/'results.json')['cases']
    checked = {}
    for name,case in cases.items():
        saved = Q.read(OUT/f'work/{name}-L2.8-2.json')
        ac = saved['account']
        assert Q.digest(ac)==case['profiles']['L2.8']['2']['account_sha256']
        checked[name] = dict(fills=fills(context['A'],ac,case['theta']),
            cash=cash_ledger(context['A'],ac,R.wf05_engine.Rules(**saved['rules'])),
            prefixes=prefixes(context,case['theta'],ac))
        Q.write('final_independent.json',checked)
        print('verified',name,flush=True)


def summaries():
    """Recalculate selection arithmetic without the search objective helpers."""
    Q.OUT = OUT
    plan = Q.read(OUT/'plan.json')
    for path,value in plan['source_sha256'].items():
        assert Q.sha(R.P.ROOT/path)==value,path
    lines = (OUT/'trials.jsonl').read_bytes().splitlines(keepends=True)
    samples = [json.loads(line) for line in lines]
    selected = Q.read(OUT/'selections.json')
    assert Q.sha(OUT/'trials.jsonl')==selected['trials_sha256']
    expected = {row['id']:row['theta'] for pool in plan['pools'].values() for row in pool}
    assert len({r['id'] for r in samples})==len(samples)

    def metric(m,fold):
        b = m['behavior']
        year = '2024' if fold=='2024' else '2025'
        targets = dict(entries=(423 if year=='2024' else 940)*m['fraction'],
                       win_rate=.25 if year=='2024' else .22,mean_win=.15 if year=='2024' else .141,
                       mean_loss=.03 if year=='2024' else .021,single_peak=0.,gross_peak=2.8)
        value = abs(b['single_peak'])
        targets['single_peak'] = .25 if value<.25 else .30 if value>.30 else value
        terms = {k:abs(math.log(max(abs(b[k] or 0.),1e-12)/target)) for k,target in targets.items()}
        behavior = sum(terms[k]*plan['behavior_weights'][k] for k in terms)/sum(plan['behavior_weights'].values())
        raw = sum(m['captures'].values())/len(m['captures']) if m['captures'] else 0.
        F.C.close(behavior,m['behavior_distance'])
        F.C.close((behavior+1-raw)/2,m['objective'])
        F.C.close(raw,m['capture_mean'])
        for key in terms:
            F.C.close(terms[key],m['terms'][key])

    active_vectors = set()
    for row in samples:
        assert row['theta']==expected[row['id']],row['id']
        metric(row['metric'],row['fold'])
        t = dict(row['theta'])
        for keys,enabled in ((('n','epsilon','gap_adr'),t['kind']=='breakout'),
                (('delta','reclaim'),t['kind'] in ('ema9','ema21')),
                (('gap','volume_ratio'),t['kind']=='ep'),
                (('stop_pct',),t['stop_mode']=='percent'),(('stop_adr',),t['stop_mode']=='adr'),
                (('retry_max',),t['retry_days']>0)):
            if not enabled:
                for key in keys:
                    t.pop(key,None)
        active_vectors.add(Q.digest(t))
    for fold,base in plan['baseline'].items():
        metric(base,fold)
    seen = 0
    for fold in plan['pools']:
        own = [r for r in samples if r['fold']==fold]
        ranked = sorted(own,key=lambda r:(r['metric']['objective'],
            sum(r['theta'][k]!=plan['defaults'][k] for k in plan['defaults']),r['id']))[:3]
        assert [r['id'] for r in ranked]==[r['id'] for r in selected['selections'][fold]]
        seen += len(own)
        seal = Q.read(OUT/f'sealed-{fold}.json')
        assert seal['trials_prefix_sha256']==hashlib.sha256(b''.join(lines[:seen])).hexdigest()
    validation = Q.read(OUT/'validation.json')
    assert validation['selections_sha256']==Q.sha(OUT/'selections.json')
    assert [r['id'] for r in validation['checks']]==[r['id'] for r in selected['ordered']]
    qualified = []
    for row in validation['checks']:
        metric(row['validation'],row['test'])
        passes = (row['training']['objective']<plan['baseline'][row['train']]['objective']-1e-9 and
                  row['validation']['objective']<plan['baseline'][row['test']]['objective']-1e-9)
        assert passes==row['passed']
        if passes and row['train']!='cluster':
            qualified.append(row['id'])
    Q.write('search_checks.json',dict(configs=len(samples),validation_configs=len(validation['checks']),
        active_parameter_vectors=len(active_vectors),
        active_vector_scope='Remove kind-specific fields, inactive stop mode, and retry_max when retry_days=0; further execution equivalences are not collapsed',
        fold_counts={fold:sum(r['fold']==fold for r in samples) for fold in plan['pools']},
        all_parameters_match_registration=True,all_objectives_recalculated=True,
        all_selection_ranks_and_seals_match=True,source_hashes_match=True,annual_qualified=qualified))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action',choices=('diagnosis','final','summaries'))
    globals()[parser.parse_args().action]()
