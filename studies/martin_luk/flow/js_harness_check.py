"""Real-data cache equivalence, repeated timings and frozen RU regression."""
import argparse
import cProfile
import gc
import io
import json
from pathlib import Path
import pstats
import statistics
import time
import sys
from unittest.mock import patch
import warnings

from . import js_harness as H, js1_system as J, js1_verify as V


def slow_top(self,ids,d,night=False,limit=None):
    k=d-1 if night else d
    return sorted(set(ids),key=lambda j:(int(self.rank[k,j]) if j<self.rank.shape[1] else 10000,self.codes[j]))[:limit]


def full_zero(x):return dict(x,A=J.P.with_etf(x['A']))


def run():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repeats',type=int,default=5)
    parser.add_argument('--quick',action='store_true',help='Measure the actual adaptive path without the full-panel level-zero comparison')
    args=parser.parse_args()
    if args.repeats<1:parser.error('repeats must be positive')
    x=H.load_context();t=dict(J.DEFAULT,enabled=True)
    results={};timings={};references={}
    for lev in ('L1','L2','L2.8'):
        ac,_,_,elapsed,_=J.run(x,J.DEFAULT,lev)
        ref=J.Q.read('/root/replication-jobs/r039-audit/independent/B_RU-'+lev+'-2_account.json')
        ref=ref.get('account',ref)
        ref=json.loads(json.dumps(ref).replace('"audit_watch_retry"','"r039_retry"'))
        assert not list(J.P.D.D.D.Q.differences(ac,ref)),lev
        results['RU-'+lev]=dict(trades=len(ac['trades']),all_fields_equal=True,seconds=elapsed)
        del ref,ac;gc.collect()
    for level in (() if args.quick else (0,2)):
        timings[str(level)]={'original':[],'cached':[]}
        for repeat in range(args.repeats):
            for kind in ('original','cached'):
                tick=time.perf_counter()
                with (patch.object(J.Orders,'top',slow_top) if kind=='original' else patch.object(J.Orders,'top',J.Orders.top)), \
                     (patch.object(J,'level_zero',full_zero) if kind=='original' else patch.object(J,'level_zero',J.level_zero)):
                    ac,rules,book,_,A=J.run(x,t,level=level)
                    # Consume the actual account, including score and behavior, in the timed region.
                    digest=J.Q.digest(ac)
                    b={y:J.Q.behavior(A,ac,y) for y in ('2024','2025')}
                elapsed=time.perf_counter()-tick
                timings[str(level)][kind].append(elapsed)
                if (level,repeat) not in references:references[level,repeat]=digest
                else:assert digest==references[level,repeat],(level,repeat)
                if repeat==0 and kind=='cached':
                    with warnings.catch_warnings():
                        warnings.simplefilter('ignore',RuntimeWarning)
                        detail=J.F.detailed(A,x['snap'],x['cfg'],ac,rules,book)
                    compact=H.summary(x,t,level)
                    assert compact['account_sha256']==digest
                    J.F.C.close(compact['score']['score'],detail['score']['score'])
                    assert compact['capture_count']==detail['layers']['annual']['all']['counts']['capture']
                    for y in ('2024','2025'):
                        for k,part in compact['score']['annual'][y]['parts'].items():
                            J.F.C.close(part['score'],detail['score']['annual'][y]['parts'][k]['score'])
                    results[str(level)]=dict(score=compact['score']['score'],capture=compact['capture_count'],
                        summary_seconds=compact['seconds'],all_fields_equal=True,behavior=b)
                    if level==2:
                        results['independent']=V.arithmetic(A,ac,rules,x['snap']['legs'],x['cfg'])
                        results['prefixes']=[V.prefix(x,t,'2024',ac,c) for c in ('2024-09-30','2025-10-15')]
                del ac,book;gc.collect()
                print('timed',level,repeat,kind,round(elapsed,4),file=sys.stderr,flush=True)
    for kinds in timings.values():
        for kind,values in list(kinds.items()):
            kinds[kind]=dict(runs=values,median=statistics.median(values),min=min(values),max=max(values))
    regime_timings={str(level):[] for level in (0,2)}
    adapted=dict(t,regime_enabled=True)
    for repeat in range(args.repeats):
        for level in (0,2):
            row=H.summary(x,adapted,level)
            regime_timings[str(level)].append(row['seconds'])
            if repeat:
                assert row['account_sha256']==results['regime-'+str(level)]['account_sha256']
            if repeat==0:
                results['regime-'+str(level)]=row
                if level==2:
                    ac,rules,book,_,A=J.run(x,adapted)
                    results['regime-independent']=V.arithmetic(A,ac,rules,x['snap']['legs'],x['cfg'],x,adapted)
                    results['regime-prefixes']=[V.prefix(x,adapted,'2024',ac,c) for c in ('2024-09-30','2025-10-15')]
            print('regime timed',level,repeat,row['seconds'],file=sys.stderr,flush=True)
    profiler=cProfile.Profile();profiler.enable();H.summary(x,adapted);profiler.disable()
    stream=io.StringIO();pstats.Stats(profiler,stream=stream).sort_stats('cumulative').print_stats(15)
    J.Q.write('harness-profile.json',dict(profile=stream.getvalue(),excluded_from_timings=True))
    regime_timings={k:dict(runs=v,median=statistics.median(v),min=min(v),max=max(v)) for k,v in regime_timings.items()}
    if args.quick:timings={k:dict(cached=v) for k,v in regime_timings.items()}
    report=dict(results=results,timings=timings,regime_timings=regime_timings,errors=0,
        region='Warm account replay + account digest + both annual behavior tables; compact summary separately',
        resources=J.resources())
    J.Q.write('harness-checks.json',report)
    print(json.dumps(report,allow_nan=False,separators=(',',':')))


if __name__=='__main__':run()
