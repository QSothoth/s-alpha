"""Offline v5 flow checks; write only new evidence and explicitly requested views."""
import argparse
import json
import os
from pathlib import Path
import resource
import re
import sys
import tempfile

for _name in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[_name] = '1'
sys.dont_write_bytecode = True

FLOW = Path(__file__).resolve().parent
ROOT = FLOW.parents[2]


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def resources():
    threads = int(next(line.split(':')[1] for line in Path('/proc/self/status').read_text().splitlines()
                       if line.startswith('Threads:')))
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024
    if threads != 1 or rss >= 900:
        raise RuntimeError(f'resource boundary: {threads} threads, {rss:.2f} MiB')
    return dict(threads=threads, peak_rss_mib=rss, python=sys.executable)


def differences(a, b, prefix=''):
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(a.keys() | b.keys()):
            if key not in a or key not in b:
                yield prefix+'/'+str(key)
            else:
                yield from differences(a[key], b[key], prefix+'/'+str(key))
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            yield prefix+'/length'
        for i, (left, right) in enumerate(zip(a, b)):
            yield from differences(left, right, prefix+'/'+str(i))
    elif a != b:
        yield prefix


def guard(scratch, inputs, output):
    """Deny network, child processes and any full-period market array reads."""
    allowed_arrays = [(inputs/name).resolve() for name in ('selection-panel', 'selection-bench')]

    def audit(event, args):
        if event in ('socket.connect', 'socket.bind', 'socket.getaddrinfo', 'subprocess.Popen',
                     'os.system', 'os.fork', 'os.posix_spawn'):
            raise PermissionError('flowfix is offline and single-process')
        if event != 'open' or isinstance(args[0], int):
            return
        path = Path(os.fsdecode(args[0])).resolve()
        writing = args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        if writing and not path.is_relative_to(scratch) and path != output:
            raise PermissionError('flowfix replay writes only scratch files: '+str(path))
        if not writing and path.suffix in ('.npy', '.npz') and path.is_relative_to(ROOT):
            if not any(path.is_relative_to(folder) for folder in allowed_arrays):
                raise PermissionError('flowfix only reads selection arrays: '+str(path))
    sys.addaudithook(audit)


def run(destination):
    from studies.martin_luk import rflow_adapter, rflow_evaluator
    from studies.trader_replication.rflow import layers, profile, rounds, scoring, versions

    cfg = profile.load(FLOW, selection_only=True)
    state = rounds.state(FLOW)
    if state['current_version'] != 'v5' or state['active_round']:
        raise ValueError('this fixed verification requires idle registered v5')
    before = resources()
    inputs = rounds.input_path(FLOW, state['rounds']['R020'])
    with tempfile.TemporaryDirectory(prefix='flowfix-20261113-') as tmp:
        scratch = Path(tmp).resolve()
        guard(scratch, inputs, destination)
        evidence = rflow_adapter.process_evidence(FLOW, state, cfg)
        expected = dict(zip(layers.LABELS, (26, 11, 9, 7, 4)))
        if evidence['layers']['annual']['all']['counts'] != expected:
            raise ValueError('REVIEW 2.1 timing counts differ; inspect segment evidence')
        # Independently compare each segment against the read-only ceil.py output.
        ceiling = read('/root/replication-jobs/ceil.json')
        per_segment = []
        by_key = {row['key']: row for row in ceiling}
        for row in evidence['layers']['segments']:
            old = by_key[row['key']]
            checks = {'daily': old['rem0'] >= .5, 'signal': (old['rs'] or 0) >= .5,
                      'fill': (old['rf'] or 0) >= .5,
                      'weight': (old['rf'] or 0) >= .5 and (old['w'] or 0) >= 10,
                      'capture': (old['cap'] or 0) >= 50}
            if row['passed'] != checks:
                per_segment.append(dict(key=row['key'], repository=row['passed'], ceil=checks))
        if per_segment:
            raise ValueError('ceil segment differences: '+str(per_segment))
        plan = read(FLOW/'rounds/R020/work/plan-expanded.json')
        plan['_rflow'].update(inputs=str(inputs), work=str(scratch))
        actual = rflow_evaluator.evaluate(plan, 'M2', 'selection', cfg)
        account = read(scratch/'selection-account-M2.json')
        saved_account = read(FLOW/'rounds/R020/work/selection-account-M2.json')
        account_diff = list(differences(account, saved_account))
        # All saved selection fields, including segment diagnostics, remain exact.
        saved_result = read(FLOW/'rounds/R020/work/selection-M2.json')
        result_diff = list(differences(actual, saved_result))
        # R020 was recorded before v4. The immutable result lacks these later report fields.
        additions = []
        for path in result_diff:
            if re.search(r'/annual/\d{4}/(capture_full_count|effective_coverage|payoff_invested)$', path) or re.search(
                    r'/per_leg_diagnostic/\d+/(capture|gain|max_weight|score)$', path) or re.fullmatch(
                    r'/frozen_cache/(merge|trading)/rules/(focus_pullback|nominated_pullback)', path):
                old, new = saved_result, actual
                parts = path.strip('/').split('/')
                for part in parts[:-1]:
                    old = old[int(part)] if isinstance(old, list) else old[part]
                    new = new[int(part)] if isinstance(new, list) else new[part]
                if parts[-1] not in old and parts[-1] in new and (
                        '/rules/' not in path or new[parts[-1]] is False):
                    additions.append(path)
        result_diff = [p for p in result_diff if p not in additions]
        version = next(v for v in state['versions'] if v['version'] == 'v5')
        expected_score = versions.selection_score(version, cfg, FLOW)
        actual_score = scoring.match_score(actual['record'], cfg)
        score_diff = list(differences(actual_score, expected_score))
        matching = read(FLOW/'matching-v4.json')['versions']['v5']
        annual = {year: {key: actual['record']['annual'][year][key] for key in facts}
                  for year, facts in matching['annual'].items()}
        coverage = [{key: row[key] for key in matching['segments'][0]}
                    for row in actual['record']['per_leg_diagnostic']]
        matching_diff = list(differences({'annual': annual, 'segments': coverage},
                                         {key: matching[key] for key in ('annual', 'segments')}))
        outcome = dict(account_differences=account_diff, result_differences=result_diff,
                       score_differences=score_diff, matching_evidence_differences=matching_diff, score=actual_score,
                       result_sha256=rounds.digest(FLOW/'rounds/R020/work/selection-M2.json'),
                       historical_result_v4_additions=additions,
                       ceil_segment_differences=per_segment, resources_before=before,
                       resources_after=resources(), **evidence)
        if account_diff or result_diff or score_diff or matching_diff:
            (scratch/'differences.json').write_text(json.dumps(outcome, ensure_ascii=False, indent=2))
            print(json.dumps({k: v[:20] for k, v in outcome.items() if k.endswith('differences')}, ensure_ascii=False))
            raise ValueError('v5 replay differs')
        return outcome


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    destination = args.out.resolve()
    if destination.exists():
        raise ValueError('output already exists')
    output = run(destination)
    with destination.open('x', encoding='utf-8') as stream:
        json.dump(output, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')
    print(json.dumps({'score': output['score']['score'], **output['resources_after']}, ensure_ascii=False))


if __name__ == '__main__':
    main()
