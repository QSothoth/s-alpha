"""Selection-only capacity and completed-segment diagnosis for R004."""
from collections import Counter
import json
import os
from pathlib import Path
import shutil
import statistics

import numpy as np

from studies.martin_luk import rflow_adapter, wf05_engine
from studies.martin_luk.workflow import adapter as D
from studies.trader_replication import funnel
from studies.trader_replication.rflow import events, machine, profile, rounds, runner, worker

ROOT = Path.cwd()
FLOW = ROOT/'studies/martin_luk/flow'
OLD = FLOW/'rounds/R003'
RUN = os.environ.get('R004_DIAGNOSTIC_RUN', 'R004_DIAGNOSE')
if not RUN.replace('_', '').isalnum():
    raise ValueError('invalid diagnostic run name')
BASE = FLOW/'rounds'/RUN


def main():
    journal = events.read(FLOW/'events.jsonl')
    index = next((i for i, event in enumerate(journal) if event['type'] == 'round_opened'
                  and event['data']['id'] == 'R004'), len(journal))
    state = machine.replay(journal[:index])
    if state['current_version'] != 'v4' or state['active_round']:
        raise ValueError('R004 diagnosis requires the complete v4 baseline')
    cfg = profile.load(FLOW, selection_only=True)
    inputs, work = BASE/'inputs', BASE/'work'
    if BASE.exists():
        raise ValueError('diagnostic scratch exists; choose a new R004_DIAGNOSTIC_RUN')
    inputs.mkdir(parents=True, exist_ok=False)
    work.mkdir()
    rflow_adapter.prepare(state, cfg, inputs, 'selection')
    reference = rounds.reference(FLOW, state, cfg, 'merge')
    plan = {'line': 'conversion', 'candidates': {'UNLIMITED': {'allocate': {'max_open': 0, 'max_new_long': 0}}},
            '_rflow': {'round': BASE.name, 'version': 'diagnostic', 'reference': reference,
                       'components': {k: v['version'] for k, v in state['components'].items()},
                       'work': str(work), 'inputs': str(inputs)}}
    profile.write(work/'plan-expanded.json', plan, compact=True)
    for src, dst in ((OLD/'work/selection-account-S1.json', work/'original-account.json'),
                     (OLD/'g1/S1/execution-2025-12-31/book.json', work/'original-book.json')):
        shutil.copyfile(src, dst)
    current = {'id': BASE.name, 'plan_path': str((work/'plan-expanded.json').relative_to(FLOW)),
               'worker_path': 'studies/martin_luk/rflow_evaluator.py'}
    result = runner.run_worker(FLOW, current, plan, cfg, 'UNLIMITED', 'selection')
    baseline_plan = dict(plan, candidates={'BASELINE': {'allocate': {}}})
    profile.write(work/'plan-baseline.json', baseline_plan, compact=True)
    baseline_current = dict(current, plan_path=str((work/'plan-baseline.json').relative_to(FLOW)))
    runner.run_worker(FLOW, baseline_current, baseline_plan, cfg, 'BASELINE', 'selection')
    worker.install_guard(cfg, work, 'selection', FLOW,
        rflow_adapter.guarded_sources(cfg, plan, 'selection'),
        [inputs/'selection-inputs.json', inputs/'selection-panel', inputs/'selection-bench'])
    snapshot = profile.read(inputs/'selection-inputs.json')
    saved = profile.read(work/'original-account.json')['candidate']
    unbounded = profile.read(work/'selection-account-UNLIMITED.json')
    book = profile.read(work/'original-book.json')
    days = snapshot['calendar']
    A = {key: np.load(Path(snapshot['panel'])/(key+'.npy'), mmap_mode='r', allow_pickle=False)
         for key in ('days', 'codes', 'open', 'high', 'low', 'close')}
    rules = wf05_engine.Rules(**{k: v for k, v in snapshot['merge_rules'].items()
                                 if k in wf05_engine.Rules.__dataclass_fields__})
    picks = {int(k): v for k, v in snapshot['picks'].items()}
    eligible = {int(k): v for k, v in snapshot['upstream_order'].items()}
    pool = D.CandidatePool(A['codes'], eligible)
    legs = [leg for leg in snapshot['legs'] if days[leg['first']].startswith('2025')]
    measured = funnel.measure(A, saved, rules, picks, legs, pool=pool, raw=book, filtered=book, offered=book,
                              states=np.asarray(snapshot['states']), cards=cfg['behaviour_card'],
                              tolerance=cfg['hard_lines']['behaviour_tolerance'], entry_delay=1)
    rows = measured['per_leg']
    if len(rows) != 19 or sum(row['coverage']['peak_held'] is True for row in rows) != 10:
        raise ValueError('the completed-segment comparison differs from v4')
    missing = []
    for row in rows:
        if row['coverage']['peak_held']:
            continue
        nights = row['nights']
        checks = [check for night in nights if night['nominated'] for check in night['checks']]
        reasons = Counter(reason for check in checks for reason in check['reasons'].split(',') if reason)
        missing.append({'key': row['key'], 'layer': row['layer'], 'reason': row['reason'],
                        'first_trade': row['first_trade'],
                        'eligible_nights': sum(n['in_pool'] for n in nights),
                        'nominated_nights': sum(n['nominated'] for n in nights),
                        'triggered_checks': sum(c['trigger'] for c in checks), 'reasons': dict(reasons)})
    attempts = [item for item in saved['attempts'] if item['day'].startswith('2025')]
    daily = []
    for day, entries in zip(days, book):
        if day.startswith('2025'):
            parts = Counter(item['reason'] for item in attempts if item['day'] == day)
            daily.append({'day': day, 'long': sum(e[2] > 0 for e in entries),
                          'short': sum(e[2] < 0 for e in entries), 'reasons': dict(parts)})
    lengths = [r['long']+r['short'] for r in daily]
    if sum(lengths) != len(attempts):
        raise ValueError('attempts differ from fixed upstream orders')
    counts = Counter(row['reason'] for row in attempts)
    actual = [t for t in saved['trades'] if t['entry'].startswith('2025')]
    released = [t for t in unbounded['candidate']['trades'] if t['entry'].startswith('2025')]
    summary = {'year': '2025', 'trading_days': len(daily), 'signals': sum(lengths),
               'long_signals': sum(r['long'] for r in daily), 'short_signals': sum(r['short'] for r in daily),
               'signals_mean': statistics.mean(lengths), 'signals_median': statistics.median(lengths),
               'signals_max': max(lengths), 'zero_signal_days': lengths.count(0),
               'signal_histogram': dict(sorted(Counter(lengths).items())),
               'initial_block_reasons': dict(counts),
               'baseline_entries': len(actual), 'baseline_longs': sum(t['side'] > 0 for t in actual),
               'unlimited_entries': len(released), 'unlimited_longs': sum(t['side'] > 0 for t in released),
               'unlimited_record': result['record']['annual'],
               'unlimited_reasons': dict(Counter(t['reason'] for t in unbounded['candidate']['attempts']
                                                 if t['day'].startswith('2025'))),
               'unlimited_exposure': result['diagnostics']['2025'],
               'missing_segments': missing, 'daily': daily,
               'original_account_sha256': rounds.digest(work/'original-account.json'),
               'original_book_sha256': rounds.digest(work/'original-book.json'),
               'selection_inputs_sha256': rounds.digest(inputs/'selection-inputs.json')}
    profile.write(work/'diagnosis.json', summary)
    print(json.dumps({k: v for k, v in summary.items() if k not in ('daily', 'missing_segments')}, ensure_ascii=False))
    print(json.dumps({'missing_segments': missing}, ensure_ascii=False))


if __name__ == '__main__':
    main()
