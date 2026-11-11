"""Independently rebuild a Martin candidate for the workflow's G1 checks."""
import argparse
import json
from pathlib import Path

import numpy as np

from studies.martin_luk import rflow_adapter
from studies.martin_luk.workflow import adapter as D
from studies.trader_replication.rflow import g1_martin, profile, rounds


def execution(directory, candidate, destination, cut):
    state, current = rounds.active(directory)
    cfg = profile.load(directory)
    rounds.guard(directory, current, cfg)
    plan = json.loads(rounds.plan_bytes(directory, current))
    if plan['needs_code'] or plan.get('worker'):
        raise ValueError('independent G1 cannot verify a custom evaluator')
    components = state['components']
    if components['selection']['version'] != 'IE47':
        raise ValueError('independent G1 currently supports frozen IE47 selection')
    selected = json.loads((destination/f'selection-{cut}.json').read_text())
    frozen = rflow_adapter.frozen(cfg, 'selection', components['selection']['version'])['inputs.json']
    calendar = selected['days']
    if calendar != frozen['calendar'][:len(calendar)]:
        raise ValueError('independent G1 calendar differs from frozen selection')
    if any(selected['picks'].get(day, []) != frozen['source_picks'].get(str(i), [])
           for i, day in enumerate(calendar[:-1])):
        raise ValueError('independent G1 picks differ from the frozen selection')
    source = D.REPORTS/'e1_work/selection.npz'
    name = str(source.relative_to(D.ROOT))
    pins = {item['path']: item['sha256'] for item in cfg['datasets']['artifacts']}
    if name not in pins or D.sha(source) != pins[name]:
        raise ValueError('independent G1 pool source is not pinned')
    with np.load(source) as data:
        rows = data['row_t']
        counts = np.bincount(rows[rows < len(calendar)], minlength=len(calendar)).tolist()
    if counts[:-1] != selected['counts'][:-1]:
        raise ValueError('independent G1 pool counts differ from the frozen source')
    line = 'trading' if plan['line'] == 'trading' else 'merge'
    cache = rflow_adapter.frozen_input(directory, state, cfg, line)
    bench = cache['inputs.json'] if line == 'trading' else None
    g1_martin.execution(cut, destination, candidate=plan['candidates'][candidate],
                        base_rules=cache['account.json']['rules'], cfg=cfg, bench_inputs=bench)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('directory', type=Path)
    parser.add_argument('candidate')
    parser.add_argument('destination', type=Path)
    parser.add_argument('--cut', required=True)
    args = parser.parse_args()
    execution(args.directory, args.candidate, args.destination, args.cut)


if __name__ == '__main__':
    main()
