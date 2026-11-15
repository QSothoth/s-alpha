"""Independent numeric review for R035, using bounded vector cash ledgers."""
from dataclasses import asdict
import argparse
import math
import resource

from studies.martin_luk.flow import r035_diagnose as P, r035_values as V

R, FLOW = P.R, P.FLOW


def close(a,b):
    assert math.isclose(a,b,abs_tol=1e-7,rel_tol=1e-7),(a,b)


def validate(value, reference):
    close(value['score'],reference['score']['score'])
    for y in ('2024','2025'):
        for k in ('inside','outside','inside_return','outside_return','return'):
            close(value['annual'][y][k],reference['attribution'][y][k])
        for k,v in value['score_annual'][y]['parts'].items():
            close(v,reference['score']['annual'][y]['parts'][k]['score'])
    for row in reference['layers']['segments']:
        close(value['captures'][row['key']]['capture'],row['capture'])
        close(value['captures'][row['key']]['max_weight'],row['max_weight'])


def diagnosis():
    P.D.OUT = P.OUT
    snap,cfg,pins = P.D.setup()
    A = R.E.market(snap)
    native = R.P.read(FLOW/'rounds/R033/work/selection-account-U.json')['baseline']
    likelihood = P.D.D.load('H4','L2.8')['account']
    maps = V.source_sets(native,likelihood)
    assert maps == P.source_maps(A,snap,cfg)
    evidence = R.P.read(P.OUT/'diagnosis.json')
    checked = {}
    for name in ('H4','v5'):
        saved=R.P.read(FLOW/f'rounds/R034_DIAG/work/{name}-L2.8-a.json')
        v=V.measure(A,saved['account'],saved['rules'],snap['legs'],cfg,maps)
        validate(v,evidence['upper'][name])
        checked['a-'+name]=v['score']
    for lev in P.LEVS:
        saved=R.P.read(P.OUT/f'work/N-{lev}.json')
        policy=saved['rules']
        v=V.measure(A,saved['account'],saved['rules'],snap['legs'],cfg,maps)
        validate(v,evidence['native_H4'][lev])
        checked['N-'+lev]=v['score']
        saved=R.P.read(FLOW/('rounds/R033/work/selection-account-U.json' if lev=='L2.8'
            else f'rounds/R033/work/report-account-U-{lev}.json'))
        ac=saved['candidate' if lev=='L2.8' else 'account']
        v=V.measure(A,ac,policy,snap['legs'],cfg,maps)
        for y,rows in evidence['U'][lev]['groups'].items():
            for arm,row in rows.items():
                for k in ('n','closed','wins','inside','outside','inside_r','outside_r','slot_days','capital_days','equity_days'):
                    close(v['sources'][y][arm][k],row[k])
        checked['U-'+lev] = v['score']
    R.write(P.OUT/'independent_values.json',dict(scores=checked,frozen_inputs=pins,
        source_membership_exact=True,source_cash_r_slots_and_capital_exact=True,holdout_used=False,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))
    print('independent diagnosis verified',checked,flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=('diagnosis',))
    args=parser.parse_args()
    diagnosis()
