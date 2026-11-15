"""Five preregistered long-only exit changes on the fixed R036 D25 account."""
from dataclasses import asdict,replace
import argparse
import gc
import resource

from studies.martin_luk import rflow_strength
from studies.martin_luk.flow import r037_diagnose as D

P,R,OUT=D.P,D.R,D.OUT
CANDIDATES=('C','T','V','CT','TV')


def policy(base,name):
    result=P.execution(base,'D25')
    if name in ('C','CT'):
        result=replace(result,climax_exit=True)
    if name in ('T','CT','TV'):
        result=replace(result,trim_signal='strength_stretch',trim_signal_frac=.15,trim_signal_max=1)
    if name in ('V','TV'):
        result=replace(result,exit_signal='strength_volume',exit_signal_cancel_add=True)
    return result


def run():
    A,snap,cfg,pins=D.setup()
    A.update(rflow_strength.signals(A))
    B=P.with_etf(A)
    B.update(rflow_strength.signals(B))
    rows,digest=P.ledger()
    refs=R.P.read(P.FLOW/'rounds/R034/evidence.json')
    baseline=R.P.read(D.BASE/'execution.json')
    evidence={}
    sources={str(p.relative_to(R.P.ROOT)):R.B.sha(p) for p in (
        R.P.ROOT/'studies/martin_luk/rflow_strength.py',
        R.P.ROOT/'studies/martin_luk/rflow_evaluator.py',
        R.P.ROOT/'studies/martin_luk/flow/r037_execute.py')}
    for lev in ('L1','L2','L2.8'):
        rules=P.D.D.configuration(snap,cfg,'H4',lev)
        native,meta,rules=P.D.D.native_book(A,snap,rules,'H4')
        B['_focus_picks']=A['_focus_picks']
        zero,zero_meta=P.full_book(B,snap,native,meta,rows)
        for name in ('D25',*CANDIDATES):
            evidence.setdefault(name,{})[lev]={}
            for level,market,book,metadata,base in (
                ('0',B,zero,zero_meta,P.close_short_rules(rules)),('2',A,native,meta,rules)):
                management=policy(base,name)
                offered=P.execution_book(market,book,management,'D25')
                account,track=R.E.simulate(market,offered,management,metadata,snap['end'])
                if name=='D25':
                    expected=R.P.read(D.BASE/f'work/D25-{lev}-level{level}.json')['account']
                    assert not list(P.D.D.D.Q.differences(account,expected)),(lev,level)
                measured=P.summarize(market,snap,cfg,account,management,offered)
                measured['trigger_counts']={y:sum(len({e[1] for e in line if e[2]>0})
                    for d,line in enumerate(offered) if str(market['days'][d]).startswith(y)) for y in P.YEARS}
                if level=='2':
                    reference=refs['v5'] if lev=='L2.8' else refs['v5']['profiles'][lev]
                    measured['decision']=R.scoring.accept_by_score(measured['measured'],reference['measured'],cfg)
                    measured['increment_without_top1']=R.rflow_credibility.without_top(account,P.D.D.D.load('v5',lev)['account'])
                evidence[name][lev][level]=measured
                P.write(f'work/{name}-{lev}-level{level}.json',dict(account=account,rules=asdict(management)))
                print(name,lev,level,measured['score']['score'],measured['layers']['annual']['all']['counts']['capture'],flush=True)
                del account,track
                gc.collect()
    assert all(R.B.sha(R.P.ROOT/p)==digest for p,digest in sources.items())
    P.write('execution.json',evidence)
    P.write('execution_checks.json',dict(frozen_inputs=pins,selection_ledger_sha256=digest,
        source_sha256=sources,level0_qualified=[n for n in CANDIDATES if evidence[n]['L2.8']['0']['score']['score']>=80],
        credibility_checks=['positive_all_profiles','positive_without_top1'],
        g1={},holdout=None,peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


if __name__=='__main__':
    run()
