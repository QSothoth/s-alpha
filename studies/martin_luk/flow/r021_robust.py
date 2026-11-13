"""Selection-only capital-profile report for a preregistered R021 candidate."""
import argparse
from pathlib import Path

from studies.martin_luk import rflow_evaluator as E, rflow_shorts, wf02_joint, wf05_engine
from studies.martin_luk.workflow import capital
from studies.trader_replication.rflow import profile, rounds, scoring, worker

FLOW = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('round')
    parser.add_argument('candidate')
    args = parser.parse_args()
    state, cfg = rounds.state(FLOW), profile.load(FLOW, selection_only=True)
    folder = FLOW/'rounds'/args.round
    plan = profile.read(folder/'plan.json')
    change = plan['candidates'][args.candidate]
    prepared = rounds.input_path(FLOW, state['rounds'][args.round])
    snapshot = profile.read(prepared/'selection-inputs.json')
    work = folder/'work'
    worker.install_guard(cfg, work, 'selection', FLOW, selection_reads=[prepared])
    A = E.market(snapshot)
    picks = A['_focus_picks']
    base = wf05_engine.Rules(**{k:v for k,v in snapshot['merge_rules'].items() if k in E.RULE_FIELDS})
    base = capital.candidate_rules(base, cfg['capital'], cfg['capital']['acceptance_profile'])
    longs, _, base, metadata = wf02_joint.build(A, picks, base)
    longs = E.watch_book(A, longs, picks, snapshot.get('merge_watch_retry'))
    longs, traces = E.rflow_daily.entry_overlays(A, longs, snapshot.get('merge_entry_overlay', {}), snapshot)
    if 'entry-extension' in traces:
        A['_entry_rank'] = traces['entry-extension']
    book, base = rflow_shorts.build(A, snapshot['panel'], longs, base, snapshot['short_mode'],
                                    max_daily=snapshot.get('short_daily_limit', 1))
    candidate = E.configured_rules(base, change)
    result = {}
    # Finish each configuration before the next so its causal sizing inputs can be reused.
    for label, rules in (('v5', base), (args.candidate, candidate)):
        result[label] = {}
        for name in ('L1', 'L2', 'L2.8'):
            policy = capital.candidate_rules(rules, cfg['capital'], name, 'weakest_first')
            account, _ = E.simulate(A, book, policy, metadata, snapshot['end'])
            measured, _ = E.measured_record(A, snapshot, picks, policy, book, account, snapshot['legs'], cfg)
            result[label][name] = {'record': measured, 'score': scoring.match_score(measured, cfg)}
            if name == 'L2.8':
                E.D.write(work/f'robust-account-{label}.json', {'candidate': account})
            print(label, name, result[label][name]['score']['score'], flush=True)
    profile.write(work/'robustness.json', result)


if __name__ == '__main__':
    main()
