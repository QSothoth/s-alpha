"""Diagnose removing both account caps and the Z15 one-order-per-day cap."""
from collections import Counter
from dataclasses import replace
import json
import os
from pathlib import Path

from studies.martin_luk import rflow_adapter, rflow_evaluator as E, rflow_shorts as S, wf02_joint, wf05_engine
from studies.martin_luk.workflow import adapter as D, capital
from studies.trader_replication.rflow import profile, rounds, worker

ROOT = Path.cwd()
FLOW = ROOT/'studies/martin_luk/flow'
RUN = os.environ.get('R004_DIAGNOSTIC_RUN', 'R004_DIAGNOSE')
if not RUN.replace('_', '').isalnum():
    raise ValueError('invalid diagnostic run name')
BASE = FLOW/'rounds'/RUN
INPUTS, WORK = BASE/'inputs', BASE/'work'


def main():
    cfg = profile.load(FLOW, selection_only=True)
    denied = rflow_adapter.guarded_sources(cfg, {'candidates': {'diagnostic': {}}}, 'selection')
    worker.install_guard(cfg, WORK, 'selection', FLOW, denied,
                         [INPUTS/'selection-inputs.json', INPUTS/'selection-panel', INPUTS/'selection-bench'])
    snapshot = profile.read(INPUTS/'selection-inputs.json')
    if snapshot['short_mode'] != 'Z15':
        raise ValueError('unexpected baseline short setup')
    A = E.market(snapshot)
    picks = {snapshot['calendar'][int(key)]: value for key, value in snapshot['picks'].items()}
    base = wf05_engine.Rules(**{k: v for k, v in snapshot['merge_rules'].items() if k in E.RULE_FIELDS})
    base = capital.candidate_rules(base, cfg['capital'], cfg['capital']['acceptance_profile'])
    longs, _, base, metadata = wf02_joint.build(A, picks, base)
    capped, rules = S.build(A, snapshot['panel'], longs, base, 'Z15')
    if D.clean(capped) != profile.read(WORK/'original-book.json'):
        raise ValueError('baseline order book differs from recorded G1')
    B = S.features(A, snapshot['panel'])
    pool = S.replicate.pool_for(B, S.SHORT_CONFIG['pool'])
    setup = S.level_z15(B, pool)
    armed = setup['armed'] & S.shorts.gate_days(B, S.SHORT_CONFIG['gate'])[:, None]
    shorts = S.shorts.short_entries(B, {'Z15': dict(setup, armed=armed)}, S.SHORT_CONFIG)
    book = S.shorts.combine(longs, [sorted(row, key=lambda entry: entry[0]) for row in shorts])
    del B, pool, setup, armed
    rules = replace(rules, max_open=0, max_new_long=0, max_new_all=0, max_new_by_kind={})
    account, _ = E.simulate(A, book, rules, metadata, snapshot['end'])
    record, _ = E.measured_record(A, snapshot, picks, rules, book, account, snapshot['legs'], cfg)
    original = profile.read(WORK/'original-account.json')['candidate']
    exposure = S.diagnostics(A, original, account)
    daily = []
    for day, a, s in zip(snapshot['calendar'], longs, shorts):
        if day.startswith('2025'):
            daily.append({'day': day, 'long': len(a), 'short_before_daily_cap': len(s)})
    attempts = [row for row in account['attempts'] if row['day'].startswith('2025')]
    trades = [row for row in account['trades'] if row['entry'].startswith('2025')]
    raw_shorts = sum(len(row) for day, row in zip(snapshot['calendar'], shorts) if day.startswith('2025'))
    capped_shorts = sum(sum(e[2] < 0 for e in row) for day, row in zip(snapshot['calendar'], capped)
                        if day.startswith('2025'))
    result = {'short_signals_before_daily_cap': raw_shorts, 'short_signals_after_daily_cap': capped_shorts,
              'short_orders_removed_by_daily_cap': raw_shorts-capped_shorts,
              'all_signals_before_daily_caps': sum(row['long']+row['short_before_daily_cap'] for row in daily),
              'entries': len(trades), 'long_entries': sum(row['side'] > 0 for row in trades),
              'short_entries': sum(row['side'] < 0 for row in trades),
              'attempt_reasons': dict(Counter(row['reason'] for row in attempts)),
              'annual': record['annual'], 'exposure_2025': exposure['2025'], 'daily': daily}
    profile.write(WORK/'uncapped-all.json', result, compact=True)
    profile.write(WORK/'uncapped-all-account.json', account, compact=True)
    print(json.dumps({k: v for k, v in result.items() if k not in ('daily', 'annual')}, ensure_ascii=False))
    print(json.dumps({'2025_annual': record['annual']['2025']}, ensure_ascii=False))


if __name__ == '__main__':
    main()
