"""Recheck saved decisions with the exact code and configuration pinned in each round."""
import hashlib
import json
import subprocess

from .adopt import ROOT, trader_paths


def check():
    old, _ = trader_paths('martin_luk')
    path = 'studies/martin_luk/workflow/config.json'
    source = 'studies/trader_replication/pipeline.py'
    def git_file(name):
        return subprocess.check_output(['git', 'show', f'9112fc3:{name}'], cwd=ROOT)
    config_bytes, code_bytes = git_file(path), git_file(source)
    cfg = json.loads(config_bytes)
    namespace = {'__name__': 'studies.trader_replication._pinned_pipeline',
                 '__package__': 'studies.trader_replication'}
    exec(compile(code_bytes, 'git:9112fc3/pipeline.py', 'exec'), namespace)
    findings = []
    for name in ('WF01', 'WF02', 'WF03', 'WF05'):
        folder = old/'rounds'/name
        inputs = json.loads((folder/'accept_inputs.json').read_text())
        completion = json.loads((folder/'completion.json').read_text())
        fingerprints = completion['rule_fingerprints']
        # WF05 explicitly pins these same SHAs; WF01–03 use the stated historical revision.
        if name == 'WF05':
            pinned = fingerprints['before']['state']
            for filename, content in ((path, config_bytes), (source, code_bytes)):
                if pinned[filename]['expected'] != hashlib.sha256(content).hexdigest():
                    raise ValueError('WF05 pinned source differs from historical revision: '+filename)
        candidates = dict(inputs['candidates'])
        if name == 'WF05':
            candidates.update(inputs['ablations'])
        for label, value in candidates.items():
            if name == 'WF03':
                candidate, reference, expected, line = value['record'], inputs['compare'], value['accept'], 'trading'
            elif name == 'WF05':
                candidate, reference, expected, line = value['accept_record'], inputs['v1'], value['decision'], 'merge'
            else:
                candidate, reference, line = value, inputs['v1'], 'merge'
                record = completion['candidates'][label]
                expected = record.get('accept', record.get('decision', record))
            actual = namespace['accept'](line, candidate, reference, cfg)
            findings.append(dict(round=name, candidate=label, exact=actual == expected,
                                 verdict=actual['status'], mode='standard' if actual['status'] == 'accepted' else None))
    return findings
