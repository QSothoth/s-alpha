"""Offline, selection-only R023 replay and descriptive audit."""
import argparse
import json
import math
from pathlib import Path
import tempfile

from .flowfix_20261113 import FLOW, differences, guard, read, resources


def distribution(values):
    import numpy as np
    from collections import Counter
    return dict(n=len(values), min=min(values), median=float(np.median(values)),
                p90=float(np.percentile(values, 90)), max=max(values),
                histogram=dict(sorted(Counter(values).items())))


def run(output):
    from studies.martin_luk import rflow_evaluator as E, rflow_lifecycle as L
    from studies.trader_replication.rflow import rounds, profile, scoring, versions
    cfg = profile.load(FLOW, selection_only=True)
    state = rounds.state(FLOW)
    if state['active_round'] or state['current_version'] != 'v5':
        raise ValueError('R023 preflight requires idle v5')
    inputs = rounds.input_path(FLOW, state['rounds']['R020'])
    with tempfile.TemporaryDirectory(prefix='r023-audit-') as tmp:
        scratch = Path(tmp).resolve()
        guard(scratch, inputs, output)
        plan = read(FLOW/'rounds/R020/work/plan-expanded.json')
        plan['_rflow'].update(inputs=str(inputs), work=str(scratch))
        actual = E.evaluate(plan, 'M2', 'selection', cfg)
        account_diff = list(differences(read(scratch/'selection-account-M2.json'),
                                       read(FLOW/'rounds/R020/work/selection-account-M2.json')))
        score = scoring.match_score(actual['record'], cfg)
        expected_score = versions.selection_score(next(v for v in state['versions'] if v['version'] == 'v5'), cfg, FLOW)
        if account_diff or list(differences(score, expected_score)):
            raise ValueError('v5 replay differs: '+str(account_diff[:10]))
        snapshot = read(inputs/'selection-inputs.json')
        A = E.market(snapshot)
        picks = A['_focus_picks']
        from studies.martin_luk import wf02_joint, wf05_engine
        from studies.martin_luk.workflow import capital
        base = wf05_engine.Rules(**snapshot['merge_rules'])
        base = capital.candidate_rules(base, cfg['capital'], 'L2.8')
        book, _, base, metadata = wf02_joint.build(A, picks, base)
        base = E.configured_rules(base, plan['candidates']['M2'])
        book = E.watch_book(A, book, picks, snapshot.get('merge_watch_retry'))
        if snapshot.get('short_mode'):
            from studies.martin_luk import rflow_shorts
            book, base = rflow_shorts.build(A, snapshot['panel'], book, base, snapshot['short_mode'],
                                           max_daily=snapshot.get('short_daily_limit', 1))
        description = {}
        for name, change, kind in (
            ('M1', dict(persistent_watch=True, reserve_native_slot=True, probe_stop_1r=True), L.WATCH),
            ('M7', dict(historical_roster=True), L.ROSTER)):
            rules = E.configured_rules(base, {'trade': change})
            record, track = E.simulate(A, book, rules, metadata, snapshot['end'])
            by_day = {}
            for row in record['lifecycle_signals']:
                if row['kind'] == kind:
                    by_day[row['day']] = by_day.get(row['day'], 0)+1
            signals = [r for r in record['lifecycle_signals'] if r['kind'] == kind]
            timely = []
            for leg in snapshot['legs']:
                first, peak, j = leg['first'], leg['peak'], list(map(str,A['codes'])).index(leg['code'])
                gain = math.log(A['close'][peak,j]/A['close'][first-1,j])
                dates = [r['day'] for r in signals if r['code'] == str(A['codes'][j])
                         and str(A['days'][first]) <= r['day'] <= str(A['days'][peak])
                         and math.log(A['close'][peak,j]/r['fill'])/gain >= .5]
                timely.append(dict(code=str(A['codes'][j]), first=str(A['days'][first]), timely=bool(dates)))
                native = any(e[1] == j and e[2] > 0 and math.log(A['close'][peak,j]/e[3])/gain >= .5
                             for d in range(first, peak+1) for e in book[d])
                timely[-1]['union_native'] = bool(dates) or native
            description[name] = dict(signals=len(signals),
                daily=distribution([by_day.get(day,0) for day in record['curve']['days']]),
                positions=distribution(track['open']), timely=timely,
                timely_count=sum(r['timely'] for r in timely),
                union_native_count=sum(r['union_native'] for r in timely))
        return dict(account_differences=account_diff, score=score, description=description,
                    resources=resources(), input_path=str(inputs))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    output = args.out.resolve()
    if output.exists():
        raise ValueError('audit output already exists')
    result = run(output)
    with output.open('x') as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2, allow_nan=False)
    print(json.dumps({k:v for k,v in result.items() if k not in ('description',)},ensure_ascii=False))


if __name__ == '__main__':
    main()
