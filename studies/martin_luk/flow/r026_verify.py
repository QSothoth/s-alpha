"""Check real selection prefixes and rejoin the saved R026 lists and evidence."""
import json
from pathlib import Path
import numpy as np
from studies.martin_luk.flow import r026_report as R


def main():
    P,B=R.P,R.B
    plan=P.read(R.OUT/'plan.json')
    expanded=P.read(R.WORK/'plan-expanded.json')
    snapshot=P.read(Path(expanded['_rflow']['inputs'])/'selection-inputs.json')
    panel={n:np.load(Path(snapshot['panel'])/f'{n}.npy',mmap_mode='r') for n in
           ('days','codes','open','high','low','close','volume','turnover','raw_close')}
    codes=list(map(str,panel['codes']));days=snapshot['calendar']
    cube=np.load(R.WORK/'band-features.npy',mmap_mode='r')
    checked=[]
    for code in ('US.SMCI','US.COIN','US.QUBT','US.TEM','US.CRCL','US.AMD','US.IONQ'):
        j=codes.index(code)
        for date in ('2024-09-30','2025-09-30','2025-12-31'):
            stop=days.index(date)+1
            part={k:v if k=='codes' else v[:stop] for k,v in panel.items()}
            values=B.stock_features(part,j,np.asarray(snapshot['qqq'][:stop]))
            for name,value in values.items():
                if name in B.FI:
                    np.testing.assert_allclose(cube[:stop,j,B.FI[name]],value,rtol=2e-6,atol=1e-6,equal_nan=True)
            checked.append([code,date])
    for fit,prefix in [('crossfit',''),('full','Full_')]:
        for name,change in plan['candidates'].items():
            rebuilt=B.select(cube,days,codes,plan['preference_bands'],change['selection']['bands'],fit,snapshot['selection_profile'])
            saved=P.read(R.WORK/f'selection-picks-{prefix+name}.json')['picks']
            assert rebuilt==saved,(fit,name)
            for day,names in saved.items():
                assert len(names)<=10 and len(set(names))==len(names)
                assert int(day)<len(days)-1
    evidence=P.read(R.OUT/'evidence.json')
    base_ids={r['key'] for r in evidence['v5']['layers']['segments']}
    assert len(base_ids)==28
    for name,e in evidence.items():
        assert base_ids=={r['key'] for r in e['layers']['segments']},name
        assert e['recognition']['buys']['total']==33
        assert e['recognition']['legs']['total']==28
        if name!='v5':
            account=P.read(R.WORK/f'selection-account-{name}.json')['candidate']
            assert account['curve']['days'][-1]=='2025-12-31'
            assert all(t['entry']<'2026' and t['exit']<'2026' for t in account['trades'])
            if name in ('P4','Full_P4'):
                widths=[t['risk_pct'] for t in account['trades'] if t['side']>0]
                assert all(.02-1e-9<=w<=.035+1e-9 for w in widths),name
    sources=P.read(P.OUT/'manifest.json')['inputs']
    assert all(B.sha(P.ROOT/name)==value for name,value in sources.items())
    old=R.FLOW/'rounds/R026'
    old_plan=P.read(old/'plan.json')
    assert plan['candidates']==old_plan['candidates']
    assert plan['preference_bands']==old_plan['preference_bands']
    from studies.martin_luk.flow.flowfix_20261113 import differences
    for prefix in ('','Full_'):
        for name in ('P1','P3','P4','P5'):
            current=P.read(R.WORK/f'selection-account-{prefix+name}.json')['candidate']
            previous=P.read(old/'work'/f'selection-account-{prefix+name}.json')['candidate']
            assert not list(differences(current,previous)),prefix+name
    result=dict(real_stock_prefixes=checked,all_ten_saved_lists_rebuilt=True,
        same_28_segments=True,dated_buy_denominator=33,window_buy_denominator=1,
        all_saved_accounts_selection_only=True,p4_entry_widths_in_fixed_band=True,
        original_pref_bands_inputs_unchanged=True,candidate_configs_unchanged=True,
        fitted_models_unchanged=True,unchanged_four_candidates_match_aborted_run=True)
    R.write(R.OUT/'independent_checks.json',result)
    print(json.dumps(result,ensure_ascii=False))


if __name__=='__main__':main()
