"""Independently audit saved R040 selection, arithmetic and immutable inputs."""
import hashlib
import json
import math
import shutil
import subprocess

from studies.martin_luk.flow import r040_search as Q, r029_diagnose as I

OUT = Q.OUT


def near(a,b):
    assert math.isclose(a,b,rel_tol=1e-9,abs_tol=1e-9),(a,b)


def metric(row,year):
    b = row['behavior']
    target = {'entries':(423 if year=='2024' else 940)*row['fraction'],
              'win_rate':.25 if year=='2024' else .22,'mean_win':.15 if year=='2024' else .141,
              'mean_loss':.03 if year=='2024' else .021,'gross_peak':2.8}
    w = {'entries':1.,'win_rate':1.,'mean_win':1.,'mean_loss':2.,'gross_peak':.5}
    values = {k:abs(math.log(max(abs(b[k] or 0.),1e-12)/t)) for k,t in target.items()}
    peak = max(abs(b['single_peak']),1e-12)
    values['single_peak'] = math.log(.25/peak) if peak<.25 else math.log(peak/.30) if peak>.30 else 0.
    near(row['distance'],(sum(w[k]*v for k,v in values.items() if k!='single_peak')+2*values['single_peak'])/7.5)
    near(row['capture_sum'],sum(row['captures'].values()))
    assert row['capture_count']==sum(v>=.5 for v in row['captures'].values())


def main():
    plan = Q.read(OUT/'plan.json')
    for name,value in plan['source_sha256'].items():
        assert Q.sha(Q.R.P.ROOT/name)==value,name
    expected = {r['id']:r['theta'] for pool in plan['pools'].values() for r in pool}
    raw = (OUT/'trials.jsonl').read_bytes().splitlines(keepends=True)
    rows = [json.loads(line) for line in raw]
    assert len({r['id'] for r in rows})==len(rows)
    seals = {}
    for fold in plan['pools']:
        actual = [r for r in rows if r['fold']==fold]
        base = plan['baseline'][fold]
        metric(base,'2024' if fold=='2024' else '2025')
        for r in actual:
            assert r['theta']==expected[r['id']]
            metric(r['metric'],'2024' if fold=='2024' else '2025')
            feasible = (r['metric']['capture_sum']+1e-9>=base['capture_sum'] and
                        r['metric']['capture_count']>=base['capture_count'])
            assert feasible==r['feasible']
        candidates = [r for r in actual if r['feasible'] and r['metric']['distance']<base['distance']-1e-9]
        candidates.sort(key=lambda r:(r['metric']['distance'],sum(r['theta'][k]!=plan['defaults'][k] for k in plan['defaults']),r['id']))
        sealed = Q.read(OUT/f'sealed-{fold}.json')
        assert [r['id'] for r in candidates[:3]]==[r['id'] for r in sealed['selected']]
        assert sealed['completed']==len(actual) and sealed['eligible']==len(candidates)
        count = next(i+1 for i,r in reversed(list(enumerate(rows))) if r['fold']==fold)
        assert hashlib.sha256(b''.join(raw[:count])).hexdigest()==sealed['trials_prefix_sha256']
        seals[fold] = dict(completed=len(actual),eligible=len(candidates),selected=[r['id'] for r in sealed['selected']])
    selections = Q.read(OUT/'selections.json')
    validation = Q.read(OUT/'validation.json')
    assert selections['trials_sha256']==validation['trials_sha256']==Q.sha(OUT/'trials.jsonl')
    assert validation['selected_sha256']==Q.sha(OUT/'selections.json')
    selected_ids = {r['id'] for rs in selections['selections'].values() for r in rs}
    assert {r['id'] for r in validation['checks']}==selected_ids
    assert len(validation['checks'])==len(selected_ids)
    for r in validation['checks']:
        metric(r['validation'],'2024' if r['test']=='2024' else '2025')
        base = plan['baseline'][r['test']]
        passed = (r['validation']['distance']<base['distance']-1e-9 and
                  r['validation']['capture_sum']+1e-9>=base['capture_sum'] and
                  r['validation']['capture_count']>=base['capture_count'])
        assert passed==r['passed']
    details = Q.read(OUT/'results.json')
    diagnostic = Q.read(OUT/'diagnostic_results.json')
    policy = Q.read(OUT/'policy_checks.json')['baseline']
    checked = []
    for group in (details['cases'],diagnostic['cases']):
        for name,case in group.items():
            assert name in selected_ids
            for lev,levels in case['profiles'].items():
                for level,row in levels.items():
                    rules = row['rules']
                    assert not rules['winner_margin'] and not rules['position_trim'] and not rules['gross_close']
                    assert all(rules[k]==policy[lev][k] for k in ('risk','borrow_rate','margin_rate'))
                    assert rules['management_by_kind']['s_Z15']==policy[lev]['s_Z15']
                    near(row['score']['score'],row['independent']['score'])
                    for y,a in row['attribution'].items():
                        near(a['inside_return']+a['outside_return']+a['residual_return'],a['return'])
                    assert row['independent']['all_captures_match'] and row['independent']['attribution_match']
                    assert row['risk_checks']['violations']==0
                    checked.append(name+'/'+lev+'/'+level)
    for row in details.get('prefixes',[])+diagnostic.get('prefixes',[]):
        assert row['equity_max_error']<=1e-10
    cash = Q.read(OUT/'cash_checks.json')
    assert len(cash['cases'])==3*(len(details['cases'])+len(diagnostic['cases']))
    for row in cash['cases'].values():
        assert row['curve_max_error']<1e-9 and row['trade_pnl_max_error']<1e-9
    tests = Q.read(OUT/'test_results.json')
    assert {k:v['exit_code'] for k,v in tests.items()}==dict(custody=0,watch=0,martin=1,trader_replication=0)
    assert len(tests['martin']['errors'])==1 and tests['martin']['errors'][0].startswith('test_report_contains_each_factor_and_candidate ')
    assert tests['martin']['exception_lines']==["KeyError: 'behaviour_card_files'"]
    directory,_ = I.inputs()
    pins = Q.read(OUT/'diagnosis_checks.json')['frozen_inputs']
    for name,value in pins.items():
        assert Q.sha(directory/name)==value,name
    ledger,digest = Q.P.ledger()
    assert digest==Q.read(OUT/'diagnosis_checks.json')['selection_ledger_sha256']
    protected = ['studies/martin_luk/ie47_e1.py','studies/trader_replication/rflow/scoring.py',
                 'studies/martin_luk/flow/events.jsonl','studies/martin_luk/workflow/frozen/selection/IE47',
                 'studies/martin_luk/notes']
    subprocess.run(['git','diff','--quiet','6101dbe','--',*protected],check=True)
    assert not subprocess.check_output(['git','diff','--diff-filter=D','--name-only','6101dbe'],text=True)
    Q.write('final_checks.json',dict(source_sha256=plan['source_sha256'],frozen_inputs=pins,
        selection_ledger_sha256=digest,selection_rows=len(ledger),dated_rows=sum(bool(r['entry_date']) for r in ledger),
        trials=len(rows),folds=seals,validation_count=len(selected_ids),detailed_cases=checked,
        trial_engine_replays=sum(4 if r['fold']=='cluster' else 2 for r in rows),
        protected_unchanged=protected,no_tracked_deletions=True,all_loss_values_recalculated=True,
        frozen_short_inputs=True,no_proportional_selling=True,
        independent_cash_accounts=len(cash['cases']),cash_check_engine_replays=cash['engine_replays'],
        cash_curve_max_error=max(r['curve_max_error'] for r in cash['cases'].values()),
        cash_trade_pnl_max_error=max(r['trade_pnl_max_error'] for r in cash['cases'].values()),
        tests={k:dict(exit_code=v['exit_code'],count=v['unittest_n'],log_sha256=v['log_sha256']) for k,v in tests.items()},
        independent_delivery_arithmetic=len(checked),g1={},holdout=None,disk_free_bytes=shutil.disk_usage(OUT).free))
    print('R040 saved-evidence checks passed',len(rows),'trials',len(checked),'accounts',flush=True)


if __name__=='__main__':
    main()
