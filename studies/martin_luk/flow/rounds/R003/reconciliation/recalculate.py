"""Recalculate R003 selection candidates using the repaired guarded preparation."""
import hashlib
import json
import math
from pathlib import Path

from studies.martin_luk import rflow_adapter
from studies.trader_replication.rflow import events, machine, profile, runner, scoring

ROOT = Path(__file__).resolve().parents[6]
FLOW = ROOT / 'studies/martin_luk/flow'
OLD = FLOW / 'rounds/R003'
RUN = FLOW / 'rounds/R003_RECONCILE'


def digest(path):
    sha = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            sha.update(chunk)
    return sha.hexdigest()


def compare(expected, actual):
    result = {'leaves': 0, 'numbers': 0, 'max_absolute_difference': 0.0, 'differences': []}

    def walk(a, b, path):
        if isinstance(a, dict) and isinstance(b, dict):
            if set(a) != set(b):
                result['differences'].append({'path': path, 'reason': 'keys differ'})
            for key in sorted(set(a) & set(b)):
                walk(a[key], b[key], path + '/' + key)
        elif isinstance(a, list) and isinstance(b, list):
            if len(a) != len(b):
                result['differences'].append({'path': path, 'reason': 'length differs'})
            for index, (x, y) in enumerate(zip(a, b)):
                walk(x, y, path + '/' + str(index))
        else:
            result['leaves'] += 1
            numeric = (isinstance(a, (int, float)) and not isinstance(a, bool)
                       and isinstance(b, (int, float)) and not isinstance(b, bool))
            if numeric:
                result['numbers'] += 1
                delta = abs(a - b)
                result['max_absolute_difference'] = max(result['max_absolute_difference'], delta)
                equal = math.isfinite(delta) and delta <= 1e-6
            else:
                equal = type(a) is type(b) and a == b
            if not equal and len(result['differences']) < 30:
                result['differences'].append({'path': path, 'expected': a, 'actual': b})
    walk(expected, actual, '')
    result['matched'] = not result['differences']
    return result


def recorded_candidates(path):
    # Stop at the candidates object: result.json also contains the holdout.
    with path.open('rb', buffering=0) as stream:
        marker = b'"candidates": '
        tail = b''
        while tail != marker:
            byte = stream.read(1)
            if not byte:
                raise ValueError('recorded candidates missing')
            tail = (tail + byte)[-len(marker):]
        data, depth, quoted, escaped = bytearray(), 0, False, False
        while True:
            byte = stream.read(1)
            if not byte:
                raise ValueError('incomplete recorded candidates')
            data.extend(byte)
            char = byte[0]
            if quoted:
                if escaped:
                    escaped = False
                elif char == 92:
                    escaped = True
                elif char == 34:
                    quoted = False
            elif char == 34:
                quoted = True
            elif char == 123:
                depth += 1
            elif char == 125:
                depth -= 1
                if depth == 0:
                    return json.loads(data)


def main():
    journal = events.read(FLOW / 'events.jsonl')
    index = next(i for i, event in enumerate(journal)
                 if event['type'] == 'round_opened' and event['data']['id'] == 'R003')
    state = machine.replay(journal[:index])
    if state['current_version'] != 'v3':
        raise ValueError('R003 baseline changed')
    state['rounds'] = machine.replay(journal)['rounds']
    cfg = profile.load(FLOW, selection_only=True)
    inputs, work = RUN / 'inputs', RUN / 'work'
    inputs.mkdir(parents=True, exist_ok=False)
    work.mkdir()
    rflow_adapter.prepare(state, cfg, inputs, 'selection')
    plan = profile.read(OLD / 'work/plan-expanded.json')
    plan['_rflow']['inputs'] = str(inputs)
    plan['_rflow']['work'] = str(work)
    expanded = work / 'plan-expanded.json'
    profile.write(expanded, plan, compact=True)
    current = {'id': RUN.name, 'plan_path': str(expanded.relative_to(FLOW)),
               'worker_path': 'studies/martin_luk/rflow_evaluator.py'}
    recorded = recorded_candidates(OLD / 'result.json')
    g1_pins = next(e['data']['g1_sha256'] for e in journal
                   if e['type'] == 'run_finished' and e['data']['round'] == 'R003')
    summary = {'selection_end': '2025-12-31', 'numeric_absolute_tolerance': 1e-6,
               'seed_guard': profile.read(inputs / 'selection-isolation.json'), 'candidates': {}}
    for name in ('S1', 'S2'):
        recalculated = runner.run_worker(FLOW, current, plan, cfg, name, 'selection')
        row = {}
        for label, filename in (('evaluation', f'selection-{name}.json'),
                                ('account', f'selection-account-{name}.json')):
            old, new = OLD / 'work' / filename, work / filename
            row[label] = compare(profile.read(old), profile.read(new))
            row[label]['original_sha256'] = digest(old)
            row[label]['recalculated_sha256'] = digest(new)
        proof = OLD / 'g1' / name / 'g1.json'
        if digest(proof) != g1_pins[name] or not runner.g1_passed(profile.read(proof)['candidate']):
            raise ValueError('recorded independent G1 differs or failed: ' + name)
        recalculated['decision'] = scoring.accept_by_score(recalculated['record'],
                                                          recalculated['reference'], cfg, g1=True)
        row['recorded_result'] = compare(recorded[name], recalculated)
        row['recorded_result']['g1_sha256'] = digest(proof)
        summary['candidates'][name] = row
    summary['matched'] = all(part['matched'] for row in summary['candidates'].values() for part in row.values())
    profile.write(Path(__file__).with_name('reconciliation.json'), summary)
    print(json.dumps({'matched': summary['matched'],
                      'candidates': {name: {label: {'matched': part['matched'],
                          'leaves': part['leaves'], 'max_absolute_difference': part['max_absolute_difference'],
                          'differences': part['differences'][:5]} for label, part in row.items()}
                          for name, row in summary['candidates'].items()}}, ensure_ascii=False))
    if not summary['matched']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
