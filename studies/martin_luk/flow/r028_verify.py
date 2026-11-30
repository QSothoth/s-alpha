"""Independent input, fold, histogram, prefix and saved-order checks for R028."""
from pathlib import Path
import resource
import numpy as np
from studies.martin_luk.flow import r028_prepare as Q
from studies.martin_luk import rflow_likelihood as L, rflow_evaluator as E


def main():
    P=Q.P;B=Q.B;out=Q.OUT;work=Q.WORK
    for name,expected in P.read(P.OUT/'manifest.json')['inputs'].items():
        assert B.sha(P.ROOT/name)==expected,name
    snap=P.read(P.INPUTS/'selection-inputs.json');days=snap['calendar']
    panel={n:np.load(Path(snap['panel'])/f'{n}.npy',mmap_mode='r') for n in
        ('days','codes','open','high','low','close','volume','turnover','raw_close')}
    codes=list(map(str,panel['codes']));cube=L.build_features(snap,work)
    prefixes=[]
    for code in ('US.SMCI','US.COIN','US.QUBT','US.TEM','US.CRCL','US.AMD','US.IONQ'):
        j=codes.index(code)
        for day in ('2024-09-30','2025-09-30','2025-12-31'):
            stop=days.index(day)+1
            p={k:v if k=='codes' else v[:stop] for k,v in panel.items()}
            values=L.stock_features(p,j,np.asarray(snap['qqq'][:stop]))
            for name in L.FIELDS:
                if name not in ('h4_history','option_volume'):
                    np.testing.assert_allclose(values[name],cube[:stop,j,L.FI[name]],rtol=2e-6,atol=1e-6,equal_nan=True)
            prefixes.append([code,day])
    parameters=P.read(out/'parameters.json');fitted=parameters['models']
    lists=P.read(work/'recognition-lists.json');rebuilt=[]
    for fit in ('crossfit','full'):
        for mode in L.MODES:
            p=L.select(cube,days,codes,fitted,mode,fit)
            assert p==lists[fit+'/'+mode]
            stop=days.index('2025-09-30')+1
            assert L.select(cube[:stop],days[:stop],codes,fitted,mode,fit)=={k:v for k,v in p.items() if int(k)<stop}
            rebuilt.append(fit+'/'+mode)
    hist_checks=[]
    buys=[r for r in P.ledger_rows() if r['precision']!='window']
    for year,models in fitted['crossfit'].items():
        for bins,model in models.items():
            assert model['train_years']==B.training_years(year,'crossfit')
            dates=sorted({r['day'] for r in buys if r['day'][:4] in model['train_years']})
            for c in model['dimensions']:
                x=[]
                for day in dates:
                    d=days.index(day);ids=np.flatnonzero(cube[d,:,L.FI['basic']]==1)
                    values=cube[d+c['offset'],ids,L.FI[c['name']]]
                    x.extend(values[np.isfinite(values)].tolist())
                # np.histogram uses right-open bins: nextafter recreates the
                # production convention that assigns exact edges to the left.
                edges=np.r_[-np.inf,np.nextafter(np.array(c['edges']),np.inf),np.inf]
                counts=np.histogram(x,edges)[0]
                np.testing.assert_array_equal(counts,c['market'])
                hc=np.array(c['his']);mc=np.array(c['market'])
                np.testing.assert_allclose(c['ratio'],((hc+1)/(hc.sum()+len(hc)))/(mc/mc.sum()))
                hist_checks.append([year,bins,c['name'],c['offset']])
    result=dict(real_prefixes=prefixes,lists_rebuilt=rebuilt,histograms=hist_checks,
        inputs_unchanged=True,feature_sha256=B.sha(work/'likelihood-features.npy'),holdout_used=False)
    expanded_path=work/'plan-expanded.json'
    if expanded_path.exists():
        expanded=P.read(expanded_path);A=E.market(snap)
        for name,change in P.read(out/'plan.json')['candidates'].items():
            actual=P.read(work/f'selection-picks-{name}.json')['picks']
            assert actual==lists['crossfit/'+change['selection']['likelihood']]
            saved=P.read(work/f'selection-account-{name}.json')['candidate']
            assert max(saved['curve']['days'])=='2025-12-31'
            if name=='L5':
                widths=[t['risk_pct'] for t in saved['trades'] if t['side']>0]
                result['L5_width_range']=[min(widths),max(widths)]
                assert min(widths)>=.02-1e-10 and max(widths)<=.035+1e-10
        evidence=P.read(out/'evidence.json')
        ids={r['key'] for r in evidence['v5']['layers']['segments']}
        assert len(ids)==28
        assert all({r['key'] for r in e['layers']['segments']}==ids for e in evidence.values())
        result['same_28_legs']=True
    result['peak_rss_mib']=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024
    Q.write('independent_checks.json',result)
    print('R028 independent checks passed',len(prefixes),len(hist_checks))


if __name__=='__main__':main()
