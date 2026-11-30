"""Independently rebuild a Martin candidate for the workflow's G1 checks."""
import argparse
import json
from pathlib import Path

from studies.martin_luk import rflow_adapter
from studies.martin_luk.workflow import adapter as D
from studies.trader_replication.rflow import g1_martin, profile, rounds, worker


def execution(directory, candidate, destination, cut):
    cfg = profile.load(directory, selection_only=True)
    manifest = profile.read(destination/'manifest.json')
    plan = manifest['plan']
    if plan.get('worker'):
        raise ValueError('independent G1 cannot verify a custom evaluator')
    selected = json.loads((destination/f'selection-{cut}.json').read_text())
    prepared = json.loads((rounds.input_path(directory, {'id': manifest['round'], 'input_path': manifest.get('input_path')})/'selection-inputs.json').read_text())
    if manifest['selection_version'] != 'IE47' and not prepared.get('selection_gate'):
        raise ValueError('independent G1 does not support this frozen selection')
    change = plan['candidates'][candidate]
    original_counts = prepared['counts']
    if change.get('selection', {}).get('gate') or change.get('selection', {}).get('bands') or change.get('selection', {}).get('likelihood'):
        replacement = json.loads((directory/'rounds'/manifest['round']/'work'/
                                  f'selection-picks-{candidate}.json').read_text())
        prepared = dict(prepared, **replacement)
    calendar = selected['days']
    if calendar != prepared['calendar'][:len(calendar)]:
        raise ValueError('independent G1 calendar differs from frozen selection')
    if any(selected['picks'].get(day, []) != prepared['picks'].get(str(i), [])
           for i, day in enumerate(calendar if change.get('selection', {}).get('likelihood') else calendar[:-1])):
        raise ValueError('independent G1 picks differ from the frozen selection')
    if prepared['counts'][:len(calendar)-1] != selected['counts'][:-1]:
        raise ValueError('independent G1 pool counts differ from the frozen source')
    if (change.get('selection', {}).get('breadth') == 'v4' and
            original_counts[:len(calendar)-1] != selected['risk_counts'][:-1]):
        raise ValueError('independent G1 original breadth differs from the frozen source')
    denied = rflow_adapter.guarded_sources(cfg, plan, 'selection')
    worker.install_guard(cfg, destination, 'selection', directory, denied)
    blocked = {}
    for name, path in {'IE9_order': D.REPORTS/'p2a_work/market/IE9_order.json',
                       'inside': D.REPORTS/'p3_work/market/inside.json'}.items():
        try:
            with path.open('rb'):
                pass
        except PermissionError:
            blocked[name] = True
        else:
            blocked[name] = False
    if not all(blocked.values()):
        raise ValueError('G1 worker can read a forbidden derived cache')
    g1_martin.execution(cut, destination, candidate=plan['candidates'][candidate],
                        base_rules=prepared['merge_rules'], cfg=cfg, panel_dir=destination/f'panel-{cut}',
                        short_mode=prepared.get('short_mode'), watch_retry=prepared.get('merge_watch_retry'),
                        short_daily_limit=prepared.get('short_daily_limit', 1),
                        entry_overlay=prepared.get('merge_entry_overlay', {}), blocked=blocked,
                        likelihood_settings=plan.get('preference_likelihood'))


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
