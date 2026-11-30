"""R035 bounded profile replays, source accounts and diagnostic oracle supply."""
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import asdict
import argparse
import mmap
import os
import resource

import numpy as np

from studies.martin_luk import rflow_coverage as C
from studies.martin_luk.flow import r035_diagnose as D
from studies.martin_luk.flow.r033_render import table, number

R,FLOW=D.R,D.FLOW
OUT=FLOW/'rounds/R035'
EXEC=FLOW/'rounds/R035_EXEC'
LEVS=D.LEVS


def build(A,snap,cfg,plan,change,lev,cube):
    base=D.D.configuration(snap,cfg,'v5',lev)
    native_picks={snap['calendar'][int(k)]:v for k,v in snap['picks'].items()}
    native,_,base,metadata=R.wf02_joint.build(A,native_picks,base)
    native=R.E.watch_book(A,native,native_picks,snap.get('merge_watch_retry'))
    overlay=snap.get('merge_entry_overlay',{})
    native,_=R.E.rflow_daily.entry_overlays(A,native,overlay,snap)
    mode=change.get('selection',{}).get('likelihood')
    if mode:
        selected=C.select(cube,A,plan['preference_likelihood'],mode,native)
        picks={snap['calendar'][int(k)]:v for k,v in selected.items()}
        book,metadata=C.information_book(A,picks,native,metadata,cube,plan['preference_likelihood'],mode)
    else:
        selected,picks,book=snap['picks'],native_picks,native
    book,traces=R.E.rflow_daily.entry_overlays(A,book,overlay,snap)
    if 'entry-extension' in traces:
        A['_entry_rank']=traces['entry-extension']
    rules=R.E.configured_rules(base,change)
    A['_focus_picks']=picks
    if snap.get('short_mode'):
        book,rules=R.rflow_shorts.build(A,snap['panel'],book,rules,snap['short_mode'],
            max_daily=snap.get('short_daily_limit',1))
    cube._mmap.madvise(mmap.MADV_DONTNEED)
    return book,metadata,rules,selected


def setup(out=OUT):
    D.D.OUT=out
    return D.D.setup()


def prepare():
    snap,cfg,pins=setup(EXEC)
    A=R.E.market(snap)
    checked=[]
    for label in ('v5','H4'):
        rules=D.D.configuration(snap,cfg,label,'L2.8')
        book,meta,rules=D.D.native_book(A,snap,rules,label)
        ac,_=R.E.simulate(A,book,rules,meta,snap['end'])
        expected=D.D.D.load(label,'L2.8')['account']
        assert not list(D.D.D.Q.differences(ac,expected))
        checked.append(label)
    R.write(EXEC/'preflight.json',dict(default_off_exact=checked,frozen_inputs=pins,
        holdout_used=False,peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


def link_features():
    source=D.D.D.FEATURES.parent
    target=OUT/'work'
    target.mkdir(exist_ok=True)
    pin=R.P.read(source/'likelihood-features.json')
    assert R.B.sha(source/'likelihood-features.npy')==pin['sha256']
    assert R.B.sha(D.D.D.L.__file__)==pin['code']
    for name in ('likelihood-features.npy','likelihood-features.json'):
        if not (target/name).exists():
            os.link(source/name,target/name)
        assert (target/name).samefile(source/name)
    print('R035 pinned features linked',flush=True)


def account(name,lev):
    if name=='N':
        return R.P.read(D.OUT/f'work/N-{lev}.json')['account']
    if name in ('v5','H4'):
        return D.D.D.load(name,lev)['account']
    saved=R.P.read(OUT/(f'work/selection-account-{name}.json' if lev=='L2.8'
        else f'work/report-account-{name}-{lev}.json'))
    return saved['candidate' if lev=='L2.8' else 'account']


def evidence():
    snap,cfg,pins=setup()
    A=R.E.market(snap)
    plan=R.P.read(OUT/'plan.json')
    cube=np.load(D.D.D.FEATURES,mmap_mode='r')
    maps=D.source_maps(A,snap,cfg)
    historic=R.P.read(FLOW/'rounds/R034/evidence.json')
    diag=R.P.read(D.OUT/'diagnosis.json')
    e,sources,capital,winners={},{},{},{}
    names=['v5','H4','N',*plan['candidates']]
    for n in names:
        e[n],sources[n],capital[n]={},{},{}
        if n in plan['candidates']:
            winners[n]={}
        for lev in LEVS:
            if n in ('v5','H4'):
                row=deepcopy(historic[n] if lev=='L2.8' else historic[n]['profiles'][lev])
                row.pop('profiles',None)
                rules=R.wf05_engine.Rules(**R.P.read(FLOW/f'rounds/R034_DIAG/work/{n}-{lev}-native.json')['rules']) if lev!='L2' else None
                if rules is None:
                    _,_,rules=D.D.native_book(A,snap,D.D.configuration(snap,cfg,n,lev),n)
            elif n=='N':
                row=deepcopy(diag['native_H4'][lev])
                rules=R.wf05_engine.Rules(**R.P.read(D.OUT/f'work/N-{lev}.json')['rules'])
            else:
                book,meta,rules,selected=build(A,snap,cfg,plan,plan['candidates'][n],lev,cube)
                if lev=='L2.8':
                    saved=R.P.read(OUT/f'work/selection-account-{n}.json')
                    ac,track=saved['candidate'],saved['risk_track']
                    assert selected==R.P.read(OUT/f'work/selection-picks-{n}.json')['picks']
                else:
                    ac,track=R.E.simulate(A,book,rules,meta,snap['end'])
                    R.write(OUT/f'work/report-account-{n}-{lev}.json',dict(account=ac,track=track,rules=asdict(rules)))
                row=D.metrics(A,snap,cfg,ac,rules,book)
                if lev=='L2.8':
                    original=R.P.read(OUT/f'work/selection-{n}.json')['record']['annual']
                    assert not list(D.D.D.Q.differences(row['measured']['annual'],original))
            ac=account(n,lev)
            row['losses']={y:D.D.D.Q.distribution([t['r'] for t in ac['trades'] if t['side']>0 and t['r']<0
                and (y=='all' or t['entry'].startswith(y))]) for y in ('2024','2025','all')}
            row['increment_without_top1']=R.rflow_credibility.without_top(ac,account('v5',lev))
            row['peak_gross']=max(r['gross'] for r in D.D.D.Q.D.daily_rows(A,ac,asdict(rules)))
            ends={d[:7]:eq for d,eq in zip(ac['curve']['days'],ac['curve']['equity'])}
            last=1.
            row['monthly_returns']={}
            for month,eq in ends.items():
                row['monthly_returns'][month]=eq/last-1
                last=eq
            if n in plan['candidates']:
                sources[n][lev]=D.source_accounting(A,ac,asdict(rules),snap['legs'],maps,allow_memory=True)
                track=R.P.read(OUT/f'work/selection-account-{n}.json')['risk_track'] if lev=='L2.8' else track
                row['requested_risk']=D.D.D.Q.distribution([r['requested_risk'] for r in track.get('long_risks',[])])
                winners[n][lev]={}
                for ref in ('v5','H4','N'):
                    old,new=({D.D.D.Q.S.identity(t):t for t in a['trades'] if t['side']>0}
                        for a in (account(ref,lev),ac))
                    keys=sorted(k for k in old.keys()|new.keys() if old.get(k,{}).get('r',0)>=10 or new.get(k,{}).get('r',0)>=10)
                    winners[n][lev][ref]=[dict(identity=k,old_r=old.get(k,{}).get('r'),new_r=new.get(k,{}).get('r'),
                        old_pnl=old.get(k,{}).get('pnl',0.),new_pnl=new.get(k,{}).get('pnl',0.),
                        old_exit=old.get(k,{}).get('exit'),new_exit=new.get(k,{}).get('exit'),
                        old_why=old.get(k,{}).get('why'),new_why=new.get(k,{}).get('why'),
                        earlier=bool(k in old and k in new and new[k]['exit']<old[k]['exit'])) for k in keys]
            daily=defaultdict(lambda:dict.fromkeys(D.D.D.CATEGORIES,0.))
            lots=[]
            for t in ac['trades']:
                values,records=D.D.D.lot_attribution(A,t,asdict(rules))
                lots.extend(records)
                for day,cats in values.items():
                    for cat,value in cats.items():
                        daily[day][cat]+=value
            capital[n][lev]={cat:dict(pnl=sum(r['pnl'] for r in lots if r['category']==cat),
                net_r=sum(r['net_r'] for r in lots if r['category']==cat),
                mean_gross=sum(daily[day][cat]/eq for day,eq in zip(ac['curve']['days'],ac['curve']['equity']))/len(ac['curve']['days']))
                for cat in D.D.D.CATEGORIES}
            e[n][lev]=row
            print('evidence',n,lev,row['score']['score'],flush=True)
    for f,value in [('evidence.json',e),('sources.json',sources),('capital.json',capital),('winners.json',winners)]:
        R.write(OUT/f,value)
    R.write(OUT/'report_checks.json',dict(frozen_inputs=pins,holdout_used=False,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


def oracle(name,lev,mode,prepared=None):
    if prepared is None:
        snap,cfg,_=setup()
        A=R.E.market(snap)
        plan=R.P.read(OUT/'plan.json')
        cube=np.load(D.D.D.FEATURES,mmap_mode='r')
    else:
        snap,cfg,A,plan,cube=prepared
    book,meta,rules,_=build(A,snap,cfg,plan,plan['candidates'][name],lev,cube)
    original=book
    book,meta=D.D.oracle_book(A,snap,book,meta,mode)
    if mode=='a':
        # Injected first entries use the risk boost only if a real native trigger had it.
        for d,row in enumerate(book):
            for i,e in enumerate(row):
                offered=next((x for x in original[d] if x[1]==e[1] and x[2]>0),None)
                if offered and len(offered)>9 and offered[9] is not None:
                    row[i]=(*e[:9],offered[9],*e[10:]) if len(e)>9 else (*e,offered[9])
    ac,track=R.E.simulate(A,book,rules,meta,snap['end'])
    rows=D.segments(A,snap,ac,rules)
    R.write(OUT/f'work/oracle-{name}-{lev}-{mode}.json',dict(account=ac,track=track,segments=rows,rules=asdict(rules)))
    print('oracle',name,lev,mode,sum(r['passed']['capture'] for r in rows),flush=True)


def oracle_all():
    snap,cfg,pins=setup()
    A=R.E.market(snap)
    plan=R.P.read(OUT/'plan.json')
    cube=np.load(D.D.D.FEATURES,mmap_mode='r')
    for name in plan['candidates']:
        for lev in ('L1','L2.8'):
            for mode in ('a','b'):
                oracle(name,lev,mode,(snap,cfg,A,plan,cube))
    R.write(OUT/'oracle_checks.json',dict(frozen_inputs=pins,holdout_used=False,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=('prepare','link','evidence','oracle','oracle-all'))
    parser.add_argument('--name')
    parser.add_argument('--lev',choices=('L1','L2.8'))
    parser.add_argument('--mode',choices=('a','b'))
    args=parser.parse_args()
    if args.action=='oracle':
        oracle(args.name,args.lev,args.mode)
    else:
        {'prepare':prepare,'link':link_features,'evidence':evidence,'oracle-all':oracle_all}[args.action]()
