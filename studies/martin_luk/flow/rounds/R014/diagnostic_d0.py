"""Retrospective O3 plus doubled long risk; not eligible for promotion."""
import json
from pathlib import Path

from studies.martin_luk import rflow_evaluator as E, rflow_shorts, wf02_joint, wf05_engine
from studies.martin_luk.flow.rounds.R003.reconciliation.recalculate import compare
from studies.martin_luk.workflow import adapter as D, capital
from studies.trader_replication.rflow import profile, scoring

FLOW = Path('studies/martin_luk/flow')
OLD = FLOW/'rounds/R004_DIAGNOSE/work'
SNAP = FLOW/'rounds/R004/inputs/selection-inputs.json'
HERE = FLOW/'rounds/R014'
BLOCKED = {'2024-04', '2024-07', '2025-01', '2025-02', '2025-03', '2025-04', '2025-11', '2025-12'}


def main():
    cfg = profile.load(FLOW, selection_only=True)
    snapshot = profile.read(SNAP)
    A = E.market(snapshot)
    picks = {snapshot['calendar'][int(k)]: v for k, v in snapshot['picks'].items()}
    rules = wf05_engine.Rules(**{k: v for k, v in snapshot['merge_rules'].items() if k in E.RULE_FIELDS})
    rules = capital.candidate_rules(rules, cfg['capital'], cfg['capital']['acceptance_profile'])
    longs, _, rules, metadata = wf02_joint.build(A, picks, rules)
    longs = E.watch_book(A, longs, picks, snapshot.get('merge_watch_retry'))
    longs, traces = E.rflow_daily.entry_overlays(A, longs, snapshot.get('merge_entry_overlay', {}), snapshot)
    if 'entry-extension' in traces:
        A['_entry_rank'] = traces['entry-extension']
    book, rules = rflow_shorts.build(A, snapshot['panel'], longs, rules, snapshot['short_mode'],
                                     max_daily=snapshot.get('short_daily_limit', 1))
    if D.clean(book) != profile.read(OLD/'original-book.json'):
        raise ValueError('v4 book differs from the recorded independent G1 book')
    baseline, _ = E.simulate(A, book, rules, metadata, snapshot['end'])
    comparison = compare(profile.read(OLD/'original-account.json')['candidate'], baseline)
    if not comparison['matched']:
        raise ValueError('v4 account differs: '+str(comparison['differences'][:3]))
    chosen = []
    for day, orders in zip(snapshot['calendar'], book, strict=True):
        row = []
        for order in orders:
            if order[2] > 0:
                if day[:7] in BLOCKED:
                    continue
                order = list(order) + [None] * (10-len(order))
                order[9] = 2 * (order[9] if order[9] is not None else 1)
            row.append(order)
        chosen.append(row)
    account, track = E.simulate(A, chosen, rules, metadata, snapshot['end'])
    record, _ = E.measured_record(A, snapshot, picks, rules, chosen, account, snapshot['legs'], cfg)
    equity = account['curve']['equity']
    peak, dd = 1., 0.
    for value in equity:
        peak = max(peak, value)
        dd = max(dd, 1-value/peak)
    result = dict(record=record, score=scoring.match_score(record, cfg), max_drawdown=dd,
                  max_gross=max(track['gross']), baseline_reconciled=True)
    (HERE/'d0-result.json').write_text(json.dumps(D.clean(result), ensure_ascii=False, indent=2)+'\n')
    (HERE/'work/d0-account.json').write_text(json.dumps(account, ensure_ascii=False)+'\n')
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
