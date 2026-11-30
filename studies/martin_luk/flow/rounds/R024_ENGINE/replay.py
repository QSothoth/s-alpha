"""Replay registered v5 and R023 L4 with all R024 switches disabled."""
import gc
import json
from pathlib import Path
import tempfile

from studies.martin_luk.flow.flowfix_20261113 import FLOW, differences, guard, read, resources


def main():
    from studies.martin_luk import rflow_evaluator as E
    from studies.trader_replication.rflow import profile, rounds, scoring, versions
    cfg = profile.load(FLOW, selection_only=True)
    state = rounds.state(FLOW)
    output = Path(__file__).with_name('replay.json')
    inputs = rounds.input_path(FLOW, state['rounds']['R023'])
    result = {}
    with tempfile.TemporaryDirectory(prefix='r024-replay-') as tmp:
        scratch = Path(tmp).resolve()
        guard(scratch, inputs, output)
        for round_id, name in (('R020', 'M2'), ('R023', 'L4')):
            source = FLOW/'rounds'/round_id/'work'
            plan = read(FLOW/'rounds/R023/work/plan-expanded.json')
            if round_id == 'R020':
                plan['candidates'][name] = {}
            plan['_rflow'].update(inputs=str(inputs), work=str(scratch))
            actual = E.evaluate(plan, name, 'selection', cfg)
            saved = read(source/f'selection-account-{name}.json')
            account = read(scratch/f'selection-account-{name}.json')
            keys = ('candidate', 'risk_track') if round_id == 'R020' else tuple(saved)
            delta = list(differences({k: account[k] for k in keys}, {k: saved[k] for k in keys}))
            before = read(source/f'selection-{name}.json')
            expected = (versions.selection_score(next(v for v in state['versions'] if v['version'] == 'v5'), cfg, FLOW)
                        if round_id == 'R020' else scoring.match_score(before['record'], cfg))
            score_delta = list(differences(scoring.match_score(actual['record'], cfg), expected))
            if delta or score_delta:
                raise AssertionError((round_id, delta[:10], score_delta[:10]))
            result[round_id] = dict(account_differences=delta, score_differences=score_delta,
                compared_sections=list(keys),
                trades=len(account['candidate']['trades']), score=scoring.match_score(actual['record'], cfg)['score'],
                saved_sha256=rounds.digest(source/f'selection-account-{name}.json'),
                actual_sha256=rounds.digest(scratch/f'selection-account-{name}.json'))
            del actual, account, saved, before
            gc.collect()
        result['resources'] = resources()
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
