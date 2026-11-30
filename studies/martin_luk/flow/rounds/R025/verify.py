"""Independently check the saved R024 report against full selection ledgers."""
import json
import math
from pathlib import Path

import numpy as np

from studies.trader_replication.rflow import layers, rounds
from studies.martin_luk.flow.flowfix_20261113 import FLOW, guard, read

HERE = Path(__file__).resolve().parent


def main():
    state = rounds.state(FLOW)
    current = state['rounds']['R025']
    inputs = rounds.input_path(FLOW,current)
    output = HERE/'VERIFICATION.json'
    guard(HERE,inputs,output)
    before = rounds.input_fingerprints(inputs)
    assert before == current['input_sha256']
    result, evidence = read(HERE/'result.json'), read(HERE/'report-evidence.json')
    original_plan=read(FLOW/'rounds/R024/plan.json')
    current_plan=read(HERE/'plan.json')
    assert original_plan['candidates']==current_plan['candidates']
    assert original_plan['credibility_checks']==current_plan['credibility_checks']
    preflight=read(FLOW/'rounds/R024_ENGINE/replay.json')
    assert rounds.digest(FLOW/'rounds/R020/work/selection-account-M2.json')==preflight['R020']['saved_sha256']
    assert rounds.digest(FLOW/'rounds/R023/work/selection-account-L4.json')==preflight['R023']['saved_sha256']
    A = {k:np.load(inputs/'selection-panel'/f'{k}.npy',mmap_mode='r') for k in ('days','codes','close','open','high','low')}
    days, codes = list(map(str,A['days'])), list(map(str,A['codes']))
    di,ci = {d:i for i,d in enumerate(days)},{c:i for i,c in enumerate(codes)}
    assert days[-1] == '2025-12-31' and result['holdout'] is None and not current['holdout_used']
    checked = {}
    for name,facts in evidence['accounts'].items():
        source = (FLOW/'rounds/R020/work/selection-account-M2.json' if name=='v5' else
                  FLOW/'rounds/R023/work/selection-account-L4.json' if name=='L4' else HERE/'work'/f'selection-account-{name}.json')
        assert rounds.digest(source) == facts['account_sha256']
        saved = read(source)
        account = saved['candidate']
        for t in account['trades']:
            assert t['entry'] <= t['exit'] <= '2025-12-31'
        segments = [{'key':s['key']} for s in facts['layers']['segments']]
        assert layers.measure(A,account,segments) == facts['layers']
        curves = list(zip(account['curve']['days'],account['curve']['equity']))
        prior = 1.
        for year in ('2024','2025'):
            equity = [v for d,v in curves if d.startswith(year)][-1]
            attr = facts['attribution'][year]
            assert math.isclose(attr['inside']+attr['outside']+attr['financing_residual'],equity-prior,abs_tol=1e-9)
            assert math.isclose(attr['return'],equity/prior-1,abs_tol=1e-9)
            prior=equity
        by_key={(t['code'],t['entry'],t['side']):t for t in account['trades']}
        events = account.get('mature_yields',[])
        assert len({e['day'] for e in events}) == len(events)
        for event in events:
            sold=by_key[event['evicted'],event['entry'],1]
            bought=by_key[event['incoming'],event['day'],1]
            d,j=di[event['day']],ci[event['evicted']]
            assert d-di[event['entry']] >= 10
            assert event['mark_r'] >= 10
            assert math.isclose(event['mark_r'],(float(A['close'][d,j])-sold['fill'])/(sold['fill']-sold['stop']),abs_tol=1e-9)
            assert sold['why']=='yield_mature' and sold['exit']==bought['entry']==event['day']
            assert event['price']==float(A['close'][d,j])==sold['executions'][-1]['price']
            assert bought['fill']==event['incoming_price']==float(A['close'][d,ci[event['incoming']]])
        if 'yield_ledger' in facts:
            ledger=facts['yield_ledger']
            assert len(ledger['rows']) == len(events)
            control_name = ledger['control']
            control_path = (FLOW/'rounds/R023/work/selection-account-L4.json' if control_name=='R023/L4'
                            else HERE/'work'/f'selection-account-{control_name}.json')
            control_end=read(control_path)['candidate']['curve']['equity'][-1]
            assert ledger['without_y1_end_equity']==control_end
            assert ledger['with_y1_end_equity']==account['curve']['equity'][-1]
            assert math.isclose(ledger['account_net_effect'],account['curve']['equity'][-1]-control_end,abs_tol=1e-10)
            original_path = (FLOW/'rounds/R020/work/selection-account-M2.json' if name=='K5'
                             else FLOW/'rounds/R023/work/selection-account-L4.json')
            lookups = {label:{(t['code'],t['entry'],t['side']):t for t in read(path)['candidate']['trades']}
                       for label,path in [('no_y1',control_path),('original',original_path)]}
            for event,row in zip(events,ledger['rows']):
                assert all(row[k]==v for k,v in event.items())
                sold=by_key[event['evicted'],event['entry'],1]
                bought=by_key[event['incoming'],event['day'],1]
                assert row['sold_net_r']==sold['r'] and row['incoming_r']==bought['r']
                for label,lookup in lookups.items():
                    prior=lookup.get((sold['code'],sold['entry'],1))
                    expected=(prior is not None and prior['exit']>=event['day'] and prior['kind']==sold['kind']
                              and math.isclose(prior['fill'],sold['fill'],rel_tol=1e-6)
                              and math.isclose(prior['stop'],sold['stop'],rel_tol=1e-6))
                    comp=row['comparisons'][label]
                    assert comp['comparable']==expected
                    assert comp['original_final_r']==(prior['r'] if prior else None)
            for label in ('no_y1','original'):
                valid=[r for r in ledger['rows'] if r['comparisons'][label]['comparable']]
                summary=ledger['summary'][label]
                assert summary['paired']==len(valid)
                for r in valid:
                    row=r['comparisons'][label]
                    assert math.isclose(row['realized_r_cost'],row['original_final_r']-r['sold_net_r'],abs_tol=1e-9)
                    assert math.isclose(row['mark_to_final_gap'],row['original_final_r']-r['mark_r'],abs_tol=1e-9)
                    assert math.isclose(row['net_new_less_cost'],r['incoming_r']-row['realized_r_cost'],abs_tol=1e-9)
                    assert math.isclose(row['net_new_less_mark_cost'],r['incoming_r']-row['mark_to_final_gap'],abs_tol=1e-9)
                assert math.isclose(summary['net_new_less_cost'],sum(r['comparisons'][label]['net_new_less_cost'] for r in valid),abs_tol=1e-9)
                assert math.isclose(summary['net_new_less_mark_cost'],sum(r['comparisons'][label]['net_new_less_mark_cost'] for r in valid),abs_tol=1e-9)
        occ=facts['occupancy']
        assert occ['big']+occ['small']+occ['loss']==occ['total']
        assert len({r['segment'] for r in occ['rows']})==occ['missed']
        missed={g['key'] for g in facts['layers']['segments'] if g['passed']['signal'] and not g['passed']['fill']}
        assert missed=={r['segment'] for r in occ['rows']}
        targets={g['key'].split(':')[0] for g in facts['layers']['segments']}
        identity={(t['code'],t['kind'],t['entry']):t for t in account['trades']}
        counts=dict(total=0,big=0,small=0,loss=0,target=0,mature=0)
        for row in occ['rows']:
            code,first,peak=row['segment'].split(':')
            col=ci[code]
            gain=math.log(float(A['close'][di[peak],col])/float(A['close'][di[first]-1,col]))
            signals=[a for a in account['attempts']+account.get('lifecycle_signals',[]) if a['code']==code
                     and not a['kind'].startswith(('s_','short')) and first<=a['day']<=peak
                     and math.log(float(A['close'][di[peak],col])/float(A['close'][di[a['day']],col]))/gain>=.5]
            assert row['day']==min(a['day'] for a in signals)
            matching=[a for a in account['attempts'] if a['code']==code and a['day']==row['day']
                      and a['reason']==row['reason'] and not a['kind'].startswith(('s_','short'))]
            assert len(matching)==1
            raw=matching[0]
            assert raw['positions']==row['positions']==len(row['holders'])
            assert raw['new_longs']==row['new_longs']
            for actual,h in zip(raw['held'],row['holders']):
                assert all(h[k]==v for k,v in actual.items())
                t=identity[h['code'],h['kind'],h['entry']]
                float_r=t['side']*(float(A['close'][di[row['day']],ci[t['code']]])-t['fill'])/abs(t['fill']-t['stop'])
                assert math.isclose(h['float_r'],float_r,abs_tol=1e-9) and h['final_r']==t['r']
                counts['total']+=1
                counts['big' if t['r']>=5 else 'small' if t['r']>=0 else 'loss']+=1
                counts['target']+=t['code'] in targets
                counts['mature']+=t['side']>0 and di[row['day']]-di[t['entry']]>=10 and float_r>=10
        assert all(occ[k]==v for k,v in counts.items())
        checked[name]=dict(trades=len(account['trades']),yield_events=len(events),layers=facts['layers']['annual']['all']['counts'])
    assert evidence['stage5_stop'] == all(evidence['accounts'][n]['layers']['annual']['all']['counts']['fill']<12 for n in ('K3','K4'))
    assert before==rounds.input_fingerprints(inputs)
    output.write_text(json.dumps(dict(ok=True,selection_only=True,input_fingerprints_unchanged=True,candidates_unchanged_after_restart=True,accounts=checked,stage5_stop=evidence['stage5_stop'],
        sources={name:rounds.digest(HERE/name) for name in ('report.py','render.py','verify.py','REPORT_CN.md','report-evidence.json','result.json','plan.json','CONTEXT_CN.md')}),ensure_ascii=False,indent=2)+'\n')
    print('R024 saved-account verification passed')


if __name__=='__main__':main()
