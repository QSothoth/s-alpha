"""Build R024 report evidence from selection accounts, one account at a time."""
import gc
import json
import math
from collections import Counter
from dataclasses import asdict
from pathlib import Path
import resource

from studies.martin_luk import rflow_evaluator as E, rflow_shorts, rflow_credibility, wf02_joint, wf05_engine
from studies.martin_luk.flow.flowfix_20261113 import FLOW, differences, guard, read
from studies.martin_luk.flow.r023_report import attribution
from studies.martin_luk.flow.rounds.R023_OCCUPANCY.audit import Bars, audit_account
from studies.martin_luk.workflow import capital
from studies.trader_replication.rflow import diagnostics, layers, profile, rounds, scoring

HERE = FLOW/'rounds/R025'


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)+'\n')


def trade_key(t):
    return t['code'], t['entry'], t['side']


def yield_ledger(saved, control, original):
    actual = saved['candidate']
    trades = {trade_key(t): t for t in actual['trades']}
    comparisons = [{trade_key(t): t for t in rec['trades']} for rec in (control, original)]
    rows = []
    for event in actual.get('mature_yields', []):
        sold = trades[event['evicted'], event['entry'], 1]
        bought = trades[event['incoming'], event['day'], 1]
        assert sold['why'] == 'yield_mature' and sold['exit'] == bought['entry'] == event['day']
        assert sold['executions'][-1]['price'] == event['price']
        assert bought['fill'] == event['incoming_price']
        row = dict(**event, sold_net_r=sold['r'], incoming_r=bought['r'], incoming_pnl=bought['pnl'],
                   incoming_exit=bought['exit'], incoming_why=bought['why'], comparisons={})
        for label, lookup in zip(('no_y1', 'original'), comparisons):
            prior = lookup.get(trade_key(sold))
            comparable = (prior is not None and prior['exit'] >= event['day'] and prior['kind'] == sold['kind']
                          and math.isclose(prior['fill'],sold['fill'],rel_tol=1e-6)
                          and math.isclose(prior['stop'],sold['stop'],rel_tol=1e-6))
            cost = prior['r']-sold['r'] if comparable else None
            row['comparisons'][label] = dict(comparable=comparable,
                original_final_r=prior['r'] if prior else None,
                original_exit=prior['exit'] if prior else None, original_why=prior['why'] if prior else None,
                mark_to_final_gap=prior['r']-event['mark_r'] if comparable else None,
                realized_r_cost=cost, net_new_less_cost=bought['r']-cost if cost is not None else None,
                net_new_less_mark_cost=bought['r']-(prior['r']-event['mark_r']) if comparable else None)
        rows.append(row)
    summary = {}
    for label in ('no_y1', 'original'):
        usable = [r for r in rows if r['comparisons'][label]['comparable']]
        summary[label] = dict(events=len(rows), paired=len(usable),
            mark_to_final_gap=sum(r['comparisons'][label]['mark_to_final_gap'] for r in usable),
            realized_r_cost=sum(r['comparisons'][label]['realized_r_cost'] for r in usable),
            incoming_r=sum(r['incoming_r'] for r in usable),
            net_new_less_cost=sum(r['comparisons'][label]['net_new_less_cost'] for r in usable),
            net_new_less_mark_cost=sum(r['comparisons'][label]['net_new_less_mark_cost'] for r in usable))
    return dict(rows=rows, summary=summary,
        account_net_effect=actual['curve']['equity'][-1]-control['curve']['equity'][-1],
        with_y1_end_equity=actual['curve']['equity'][-1], without_y1_end_equity=control['curve']['equity'][-1])


def occupancy_summary(audit, A):
    missed = [s for s in audit['segments'] if s['passed']['signal'] and not s['passed']['fill']]
    holders = [h for s in missed for a in s['first_attempts'] for h in a['holders']]
    def mature(h, day):
        return h['side'] > 0 and A.di[day]-A.di[h['entry']] >= 10 and h['float_r'] >= 10
    rows = []
    for s in missed:
        for a in s['first_attempts']:
            rows.append(dict(segment=s['key'], day=a['day'], reason=a['reason'], positions=a['positions'],
                new_longs=a['new_longs'], holders=a['holders'],
                mature_occupants=sum(mature(h,a['day']) for h in a['holders'])))
    return dict(missed=len(missed), total=len(holders),
        big=sum(h['result']=='big' for h in holders), small=sum(h['result']=='small' for h in holders),
        loss=sum(h['result']=='loss' for h in holders), target=sum(h['target_code'] for h in holders),
        mature=sum(r['mature_occupants'] for r in rows),
        same_day_displaced=len({x['segment'] for x in audit['bounds']['d']}), rows=rows,
        sources={kind:dict(total=sum(h['kind']==kind for h in holders),
            big=sum(h['kind']==kind and h['result']=='big' for h in holders),
            small=sum(h['kind']==kind and h['result']=='small' for h in holders),
            loss=sum(h['kind']==kind and h['result']=='loss' for h in holders),
            target=sum(h['kind']==kind and h['target_code'] for h in holders))
                 for kind in sorted({h['kind'] for h in holders})})


def compute():
    cfg = profile.load(FLOW, selection_only=True)
    state = rounds.state(FLOW)
    current = state['rounds']['R025']
    inputs = rounds.input_path(FLOW, current)
    guard(HERE, inputs, HERE/'report-evidence.json')
    snapshot = read(inputs/'selection-inputs.json')
    assert snapshot['end'] == '2025-12-31'
    plan, result = read(HERE/'plan.json'), read(HERE/'result.json')
    assert plan['selection_only'] is True and result.get('holdout') is None
    A = E.market(snapshot)
    picks = A['_focus_picks']
    base = capital.candidate_rules(wf05_engine.Rules(**snapshot['merge_rules']), cfg['capital'], 'L2.8')
    native, _, base, metadata = wf02_joint.build(A, picks, base)
    native = E.watch_book(A, native, picks, snapshot.get('merge_watch_retry'))
    assert not snapshot.get('merge_entry_overlay'), 'report setup must mirror configured entry overlays'
    bars = Bars(inputs, snapshot)
    segments = [dict(key=f"{g['code']}:{A['days'][g['first']]}:{A['days'][g['peak']]}") for g in snapshot['legs']]
    active = read(FLOW/'rounds/R023_OCCUPANCY/manifest.json')['active_months']
    original_paths = {'v5':FLOW/'rounds/R020/work/selection-account-M2.json',
                      'L4':FLOW/'rounds/R023/work/selection-account-L4.json'}
    baseline = read(original_paths['v5'])['candidate']
    l4 = read(original_paths['L4'])['candidate']
    controls = {}
    for name, change in plan['candidates'].items():
        if not change['trade'].get('yield_mature_winner'):
            continue
        without = json.loads(json.dumps(change))
        del without['trade']['yield_mature_winner']
        if not without['trade']: del without['trade']
        if without == read(FLOW/'rounds/R023/plan.json')['candidates']['L4']:
            controls[name] = ('R023/L4', original_paths['L4'])
        else:
            main = next((n for n,c in plan['candidates'].items() if c == without), None)
            expanded = read(HERE/'work/plan-expanded.json')['candidates']
            ablation = next((n for n in result['ablations'] if expanded[n] == without), None)
            selected = main or ablation
            if selected in result['ablations']:
                selected = result['ablations'][selected].get('reused_from', selected)
            if not selected: raise ValueError('missing no-Y1 control: '+name)
            controls[name] = (selected, HERE/'work'/f'selection-account-{selected}.json')
    facts = {}
    for name, change in [('v5', {}), ('L4', read(FLOW/'rounds/R023/plan.json')['candidates']['L4']), *plan['candidates'].items()]:
        path = original_paths.get(name, HERE/'work'/f'selection-account-{name}.json')
        saved = read(path)
        account = saved['candidate']
        rules = E.configured_rules(base, change)
        book, policy = native, rules
        if snapshot.get('short_mode'):
            book, policy = rflow_shorts.build(A, snapshot['panel'], native, rules, snapshot['short_mode'],
                                              max_daily=snapshot.get('short_daily_limit',1))
        audit = audit_account(name, account, baseline['trades'], bars, segments, active, asdict(policy))
        own_layers = audit['layers']
        own_facts = dict(account_sha256=rounds.digest(path), layers=own_layers,
            increment_without_top1=rflow_credibility.without_top(account, baseline),
            rates=diagnostics.measure(saved, A=A, picks=picks, rules=asdict(policy)),
            attribution=attribution(A, account, asdict(policy), snapshot['legs']),
            occupancy=occupancy_summary(audit, bars), profiles={},
            rejection_reasons=dict(Counter(a['reason'] for a in account['attempts'])))
        del audit
        if name in controls:
            label, control_path = controls[name]
            control = read(control_path)['candidate']
            own_facts['yield_ledger'] = yield_ledger(saved, control, baseline if name=='K5' else l4)
            own_facts['yield_ledger']['control'] = label
            del control
        for lev in ('L2.8', 'L1', 'L2'):
            trial_rules = capital.candidate_rules(policy, cfg['capital'], lev, 'weakest_first')
            if lev == 'L2.8':
                trial = account
            else:
                trial, _ = E.simulate(A, book, trial_rules, metadata, snapshot['end'])
            measured, _ = E.measured_record(A, snapshot, picks, trial_rules, book, trial, snapshot['legs'], cfg)
            if lev == 'L2.8' and name in result['candidates']:
                expected = result['candidates'][name]['record']['annual']
                if list(differences(measured['annual'],expected)):
                    raise AssertionError('report account differs from recorded metrics: '+name)
            own_facts['profiles'][lev] = dict(score=scoring.match_score(measured,cfg)['score'], annual=measured['annual'])
            del measured, trial
            gc.collect()
        facts[name] = own_facts
        dump(HERE/f'report-{name}.json',own_facts)
        print('report account complete:', name, flush=True)
        del account, saved
        gc.collect()
    outcome = dict(accounts=facts, resources=dict(peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024),
                   inputs=str(inputs), selection_only=True)
    outcome['stage5_stop'] = all(facts[n]['layers']['annual']['all']['counts']['fill'] < 12 for n in ('K3','K4'))
    dump(HERE/'report-evidence.json',outcome)
    return outcome


if __name__ == '__main__':
    compute()
