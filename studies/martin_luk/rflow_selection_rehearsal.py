"""Rejudge saved WF05 selection evidence in a copied, v1-rewound workflow."""
import json
import math
from pathlib import Path
import tempfile

from studies.martin_luk import rflow_adapter, rflow_rehearsal
from studies.trader_replication.rflow import profile, runner, scoring


ROOT = Path(__file__).resolve().parents[2]
FLOW = ROOT/'studies/martin_luk/flow'
OLD = ROOT/'studies/martin_luk/workflow'


def run(directory):
    journal = FLOW/'events.jsonl'
    before = rflow_rehearsal.sha(journal)
    state = rflow_rehearsal.make_copy(FLOW, directory)
    cfg = profile.load(directory)
    reference = rflow_adapter.reference(state, cfg, 'merge', directory=directory)
    saved_scores = profile.read(FLOW/'replays/WF05_SCORE.json')['candidates']
    old_inputs = profile.read(OLD/'rounds/WF05/accept_inputs.json')
    candidates, sources = {}, {}
    for name in ('J1', 'J2', 'J3'):
        source = ROOT/saved_scores[name]['source']
        digest = rflow_rehearsal.sha(source)
        if digest != saved_scores[name]['sha256']:
            raise ValueError('saved candidate SHA mismatch: '+name)
        saved = profile.read(source)
        annual = {}
        for year in map(str, cfg['selection_years']):
            row = saved['annual'][year]['common']
            legs = [leg for leg in saved['per_leg'] if leg['year'] == year]
            if any(leg['held'] not in (True, False) for leg in legs):
                raise ValueError('candidate has unknown completed-segment coverage: '+name+' '+year)
            held = sum(leg['held'] is True for leg in legs)
            old = old_inputs['candidates'][name]['accept_record']['annual'][year]
            if (held != row['peak_held'] or held != old['peak_held'] or len(legs) != row['segments'] or
                    not math.isclose(row['return'], old['return'], abs_tol=1e-12)):
                raise ValueError('candidate differs from saved selection evidence: '+name+' '+year)
            trades = [trade for trade in saved['record']['trades'] if trade['entry'].startswith(year)]
            stats = row['account']
            if len(trades) != stats['n'] or any(trade.get('side') not in (-1, 1) for trade in trades):
                raise ValueError('candidate direction evidence missing: '+name+' '+year)
            annual[year] = {'return': row['return'], 'peak_held': held, 'segments': len(legs),
                            'segment_ids': sorted(leg['key'] for leg in legs),
                            'peak_pending': saved_scores[name]['selection_evidence'][year]['peak_pending'],
                            'win': stats['win'], 'payoff': stats['payoff'], 'trades': stats['n'],
                            'closed': stats['closed'],
                            'short_share': sum(trade['side'] == -1 for trade in trades)/len(trades)}
        candidates[name] = {'record': {'annual': annual}, 'reference': reference}
        sources[str(source.relative_to(ROOT))] = digest
    proof_path = Path(directory)/'G1.json'
    proof = profile.read(proof_path)['v2']
    if not runner.g1_passed(proof):
        raise ValueError('saved J3 independent G1 did not pass')
    plan = {'line': 'joint', 'selection_rule': 'max_score_then_first'}
    provisional = runner.choose(plan, candidates, cfg, require_g1=False)
    selected = runner.choose(plan, candidates, cfg, proofs={'J3': {'passed': True}})
    decisions = {name: scoring.accept_by_score(item['record'], reference, cfg,
                 g1=True if name == 'J3' else None) for name, item in candidates.items()}
    if rflow_rehearsal.sha(journal) != before:
        raise ValueError('the real Martin event journal changed')
    return {'reference_version': state['current_version'], 'real_journal_sha256': before,
            'reference': reference, 'candidates': {name: {'record': item['record'],
                'decision': decisions[name]} for name, item in candidates.items()},
            'highest_eligible': provisional, 'selected_with_saved_g1': selected,
            'g1_source': 'studies/martin_luk/flow/G1.json', 'g1_sha256': rflow_rehearsal.sha(proof_path),
            'sources': sources}


if __name__ == '__main__':
    copy = Path(tempfile.mkdtemp(prefix='rflow-promotion-rehearsal-'))/'flow'
    print(json.dumps(run(copy), ensure_ascii=False, indent=2))
