"""Independent prefix, funding and stop-budget observation on actual R034 runs."""
from copy import deepcopy
import mmap
import resource
import sys

import numpy as np

from studies.martin_luk.flow import r034_diagnose as D
from studies.martin_luk.flow.r029_verify import events

R,FLOW=D.R,D.FLOW
OUT=FLOW/'rounds/R034_EXEC'
ROUND=FLOW/'rounds/R034'


class Observer:
    def __init__(self):
        self.pending,self.entries,self.adds={},0,0
        self.max_trial=0.

    def __call__(self,frame,event,arg):
        if frame.f_code.co_filename!=R.wf05_engine.simulate.__code__.co_filename:
            return
        name,v=frame.f_code.co_name,frame.f_locals
        if name=='open_pos' and event=='return' and arg:
            rules,d,early=v['rules'],v['d'],v['early']
            if rules.winner_margin and rules.max_gross>1:
                mark=lambda q:v['at_open'](q.j,d) if early else v['last'](q.j,d)
                eq=v['cash']+sum(q.side*q.size*mark(q) for q in v['pos'].values())
                gross=sum(q.size*mark(q) for q in v['pos'].values())
                trial=sum(q.size*mark(q) for q in v['pos'].values() if not q.confirmed)
                assert gross<=rules.max_gross*eq+1e-8
                assert trial<=eq+1e-8
                self.max_trial=max(self.max_trial,trial/eq)
            self.entries+=1
        if name!='add_pos':
            return
        q,price,d,rules=v['q'],v['price'],v['d'],v['rules']
        if event=='call':
            self.pending[id(frame)]=(len(q.executions),q.cash+q.size*price*(1-rules.sell_cost),q.stop)
        elif event=='return':
            n,pnl,old_stop=self.pending.pop(id(frame))
            if len(q.executions)>n and q.executions[-1]['action']=='add':
                eq=v['cash']+v['value'](d)
                if rules.winner_margin and v['gross'](d)>eq+1e-9:
                    assert pnl>0
                if rules.winner_target_weight:
                    assert pnl>0 and q.stop>=old_stop
                    e=q.executions[-1]
                    assert e['risk_at_stop']<=q.risk_budget+1e-8
                self.adds+=1


def main():
    D.OUT=OUT
    directory,snap=D.D.Q.D.inputs()
    cfg=R.profile.load(FLOW,selection_only=True)
    D.D.OUT=OUT
    D.D.guard(directory)
    plan=R.P.read(ROUND/'plan.json')
    cube=np.load(D.D.FEATURES,mmap_mode='r')
    pin=R.P.read(D.D.FEATURES.with_suffix('.json'))
    assert R.B.sha(D.D.FEATURES)==pin['sha256']
    assert R.B.sha(D.D.L.__file__)==pin['code']
    frozen=R.P.read(OUT/'preflight.json')['frozen_inputs']
    for name,digest in frozen.items():
        assert R.B.sha(directory/name)==digest
    expected=R.P.read(FLOW/'rounds/R029/work/selection-picks-H4.json')['picks']
    for n in plan['candidates']:
        assert R.P.read(ROUND/f'work/selection-picks-{n}.json')['picks']==expected
    checked,allocations=[],{}
    for cut in ('2024-09-30','2025-09-30','2025-12-31'):
        stop=snap['calendar'].index(cut)+1
        short=dict(snap,**{k:snap[k][:stop] for k in ('calendar','counts','qqq')},end=cut)
        short['picks']={k:v for k,v in snap['picks'].items() if int(k)<stop}
        short['qqq_ohlcv']={k:v[:stop] if isinstance(v,list) else v for k,v in snap['qqq_ohlcv'].items()}
        A=R.E.market(short)
        selected=D.D.L.select(cube[:stop],short['calendar'],list(map(str,A['codes'])),plan['preference_likelihood'],'L4')
        assert selected=={k:v for k,v in expected.items() if int(k)<stop}
        cube._mmap.madvise(mmap.MADV_DONTNEED)
        for n,change in plan['candidates'].items():
            picks={short['calendar'][int(k)]:v for k,v in selected.items()}
            A['_focus_picks']=picks
            base=D.configuration(short,cfg,'v5','L2.8')
            rules=R.E.configured_rules(base,change)
            book,meta=D.D.L.entry_book(A,picks,rules)
            if short.get('short_mode'):
                book,rules=R.rflow_shorts.build(A,short['panel'],book,rules,short['short_mode'],max_daily=short.get('short_daily_limit',1))
            observer=Observer()
            sys.setprofile(observer)
            try:
                ac,_=R.E.simulate(A,book,rules,meta,cut)
            finally:
                sys.setprofile(None)
            saved=R.P.read(ROUND/f'work/selection-account-{n}.json')['candidate']
            assert not list(D.D.Q.differences(events(ac,cut),events(saved,cut))),(n,cut)
            np.testing.assert_allclose(ac['curve']['equity'],[v for d,v in zip(saved['curve']['days'],saved['curve']['equity']) if d<=cut],rtol=1e-8,atol=1e-9)
            checked.append([n,cut])
            allocations[n+'/'+cut]=dict(entries=observer.entries,adds=observer.adds,max_trial=observer.max_trial)
            print('prefix and funding',n,cut,flush=True)
    low=R.P.read(ROUND/'work/report-account-L-L1.json')['account']
    assert not list(D.D.Q.differences(low,D.D.load('H4','L1')['account']))
    R.write(OUT/'independent_checks.json',dict(prefixes=checked,allocations=allocations,
        L_L1_identical_H4=True,frozen_inputs=frozen,feature_sha256=pin['sha256'],holdout_used=False,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


if __name__=='__main__':
    main()
