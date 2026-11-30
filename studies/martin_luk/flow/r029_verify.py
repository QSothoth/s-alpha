"""Check fixed R028 inputs, actual R029 fills, and real selection prefixes."""
from collections import Counter, defaultdict
import math
from pathlib import Path
import resource

import numpy as np
from studies.martin_luk.flow import r029_diagnose as D
from studies.martin_luk.flow.flowfix_20261113 import differences

R, OUT, OLD = D.R, D.OUT, D.OLD


def events(account, cut):
    return sorted((t['code'],t['side'],t['entry'],e['time'],e['action'],e['price'],e['shares'])
        for t in account['trades'] for e in t['executions'] if e['time']<=cut and e['action']!='end')


def main():
    directory,snap=D.inputs();plan=R.P.read(OUT/'plan.json');oldplan=R.P.read(OLD/'plan.json')
    cfg=R.profile.load(R.FLOW,selection_only=True)
    result=R.P.read(OUT/'result.json');evidence=R.P.read(OUT/'evidence.json')
    pin=R.P.read(OLD/'work/likelihood-features.json')
    assert R.B.sha(OUT/'work/likelihood-features.npy')==pin['sha256']
    assert (OUT/'work/likelihood-features.npy').samefile(OLD/'work/likelihood-features.npy')
    D.guard(directory)
    assert plan['preference_likelihood']==oldplan['preference_likelihood']
    assert plan['likelihood_fit']==oldplan['likelihood_fit']=='crossfit'
    assert result['holdout'] is None
    checks=R.P.read(OLD/'verification.json')['frozen_inputs']
    for name,sha in checks.items():assert R.B.sha(directory/name)==sha,name
    assert R.B.sha(D.L.__file__)==pin['code']
    checked={};prefixes=[]
    for name,change in plan['candidates'].items():
        parent=change['selection']['likelihood']
        picks=R.P.read(OUT/f'work/selection-picks-{name}.json')['picks']
        assert picks==R.P.read(OLD/f'work/selection-picks-{parent}.json')['picks']
        saved=R.P.read(OUT/f'work/selection-account-{name}.json');account=saved['candidate']
        expected=R.P.read(OUT/'work/diagnostic-v5-L2.8.json')['account']
        assert not list(differences(saved['baseline'],expected))
        risks={(r['code'],r['day']):r['requested_risk'] for r in saved['risk_track']['long_risks']}
        long_count=hard_count=0
        for t in account['trades']:
            assert t['entry']<=t['exit']<=snap['end']
            if t['side']<0:continue
            long_count+=1
            req=risks[t['code'],t['entry']];eq=t['risk_budget']/(2*req)
            first=next(e for e in t['executions'] if e['action']=='entry')
            actual=first['shares']*first['price']/eq
            assert actual<=min(req/t['risk_pct'],.30)+1e-9,(name,t['code'])
            assert math.isclose(first['price'],t['fill'],rel_tol=0,abs_tol=1e-9)
            if name in ('H2','H4','C2') and not t['confirmed'] and t['why']=='stop':
                end=t['executions'][-1]
                assert math.isclose(end['price'],t['stop'],rel_tol=1e-6,abs_tol=1e-8)
                hard_count+=1
        if name=='C2':
            changes=defaultdict(list)
            for t in account['trades']:
                for e in t['executions']:
                    if e['action']!='end':changes[e['time']].append((t,e))
            held=Counter()
            for day in account['curve']['days']:
                for t,e in changes[day]:
                    held[t['code'],t['side']]+=e['shares']*(1 if e['action'] in ('entry','add') else -1)
                assert sum(s>1e-10 for s in held.values())<=4
        for lev in ('L1','L2','L2.8'):
            row=evidence[name] if lev=='L2.8' else evidence[name]['profiles'][lev]
            base=evidence['v5'] if lev=='L2.8' else evidence['v5']['profiles'][lev]
            for year in ('2024','2025'):
                assert row['measured']['annual'][year]['segment_ids']==base['measured']['annual'][year]['segment_ids']
            assert {s['key'] for s in row['layers']['segments']}=={s['key'] for s in base['layers']['segments']}
        checked[name]=dict(parent=parent,actual_lists_match=True,long_entries=long_count,
            one_r_stop_fills_checked=hard_count,one_r_entry_risk_bound=True)
        for cut in ('2024-09-30','2025-09-30'):
            stop=snap['calendar'].index(cut)+1
            prefix=dict(snap,**{k:snap[k][:stop] for k in ('calendar','counts','qqq')},end=cut)
            prefix['picks']={k:v for k,v in picks.items() if int(k)<stop}
            prefix['qqq_ohlcv']={k:v[:stop] if isinstance(v,list) else v for k,v in snap['qqq_ohlcv'].items()}
            A=R.E.market(prefix)
            selected={snap['calendar'][int(k)]:v for k,v in picks.items() if int(k)<stop}
            A['_focus_picks']=selected
            rules=R.wf05_engine.Rules(**{k:v for k,v in snap['merge_rules'].items() if k in R.E.RULE_FIELDS})
            rules=R.capital.candidate_rules(R.E.configured_rules(rules,change),cfg['capital'],'L2.8')
            book,metadata=D.L.entry_book(A,selected,rules)
            if snap.get('short_mode'):
                book,rules=R.rflow_shorts.build(A,snap['panel'],book,rules,snap['short_mode'],max_daily=snap.get('short_daily_limit',1))
            replay,track=R.E.simulate(A,book,rules,metadata,cut)
            assert not list(differences(events(replay,cut),events(account,cut))),(name,cut)
            full=[v for d,v in zip(account['curve']['days'],account['curve']['equity']) if d<=cut]
            np.testing.assert_allclose(replay['curve']['equity'],full,rtol=1e-8,atol=1e-9)
            prefixes.append([name,cut]);print('R029 real prefix passed',name,cut,flush=True)
            del A,book,replay,track
    D.write(OUT/'independent_checks.json',dict(frozen_input_files=len(checks),inputs_unchanged=True,
        models_equal_R028=True,holdout_used=False,candidates=checked,real_execution_prefixes=prefixes,
        same_28_legs_all_profiles=True,peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


if __name__=='__main__':main()
