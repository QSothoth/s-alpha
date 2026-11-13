"""Reconcile unchanged v5 and describe K1 on its saved selection-only account path."""
from collections import defaultdict
from dataclasses import replace
import json
from pathlib import Path

import numpy as np

from studies.martin_luk import rflow_evaluator as E, rflow_focus as F, rflow_shorts, wf02_joint, wf05_engine
from studies.martin_luk.flow.rescore_v4 import inputs, read_account, sha
from studies.martin_luk.flow.rounds.R003.reconciliation.recalculate import compare
from studies.martin_luk.workflow import capital
from studies.trader_replication.rflow import profile, rounds, worker

FLOW = Path(__file__).resolve().parent
HERE = FLOW/'preflight-r021'


def distribution(values):
    x = np.asarray(values, dtype=float)
    return dict(n=len(x), mean=float(x.mean()) if len(x) else None,
                **{key: float(np.quantile(x, q)) if len(x) else None for key, q in
                   (('min', 0), ('p25', .25), ('median', .5), ('p75', .75), ('max', 1))})


def main():
    HERE.mkdir(exist_ok=True)
    state, cfg = rounds.state(FLOW), profile.load(FLOW, selection_only=True)
    if state['active_round'] or state['current_version'] != 'v5':
        raise ValueError('preflight requires v5 without an active round')
    snapshot, _ = inputs(state)
    source = FLOW/'rounds/R020/work/selection-account-M2.json'
    source_sha256 = sha(source)
    old = read_account(source, 'candidate')
    rules = wf05_engine.Rules(**profile.read(FLOW/'frozen/merge/R020_M2.json')['rules'])
    rules = capital.candidate_rules(rules, cfg['capital'], cfg['capital']['acceptance_profile'])
    input_folder = Path(snapshot['panel']).parent
    worker.install_guard(cfg, HERE, 'selection', FLOW, selection_reads=[input_folder])
    A = E.market(snapshot)
    picks = A['_focus_picks']
    book, _, rules, metadata = wf02_joint.build(A, picks, rules)
    book = E.watch_book(A, book, picks, snapshot.get('merge_watch_retry'))
    book, traces = E.rflow_daily.entry_overlays(A, book, snapshot.get('merge_entry_overlay', {}), snapshot)
    if 'entry-extension' in traces:
        A['_entry_rank'] = traces['entry-extension']
    book, rules = rflow_shorts.build(A, snapshot['panel'], book, rules, snapshot['short_mode'],
                                    max_daily=snapshot.get('short_daily_limit', 1))
    actual, _ = E.simulate(A, book, rules, metadata, snapshot['end'])
    reconciliation = compare(old, actual)
    if not reconciliation['matched']:
        raise ValueError('v5 differs: '+str(reconciliation['differences'][:3]))
    del actual
    calendar, codes = list(map(str, A['days'])), list(map(str, A['codes']))
    dates, columns = {v:i for i,v in enumerate(calendar)}, {v:i for i,v in enumerate(codes)}
    fills = defaultdict(set)
    for trade in old['trades']:
        if trade['side'] > 0:
            for ex in trade['executions']:
                if ex['action'] in ('entry', 'add'):
                    fills[dates[ex['time']]].add(columns[trade['code']])
    prepared = F.build(A, book, picks, replace(rules, focus_pullback=True))
    recent, signals = {}, []
    for d, orders in enumerate(prepared):
        for e in F.resolve(orders, d, recent):
            if e[5] != F.K1 or calendar[d][:4] not in ('2024', '2025'):
                continue
            code = codes[e[1]]
            held = any(t['side'] > 0 and t['code'] == code and t['entry'] < calendar[d]
                       and (t['exit'] > calendar[d] or t['why'] == 'end' and t['exit'] == calendar[d])
                       for t in old['trades'])
            row = dict(day=calendar[d], code=code, held=held)
            for lag in (10, 20):
                price = A['close'][d+lag, e[1]] if d+lag < len(calendar) else np.nan
                row[f'fwd{lag}'] = float(price/e[3]-1) if np.isfinite(price) else None
            signals.append(row)
        recent.update({j:d for j in fills[d]})
    stats = {}
    for year in ('2024', '2025'):
        part = [r for r in signals if r['day'].startswith(year)]
        original = [t for t in old['trades'] if t['side'] > 0 and t['kind'] == 'ie47_close_pdh'
                    and t['entry'].startswith(year)]
        stats[year] = dict(signals=len(part), codes=len({r['code'] for r in part}),
            held=sum(r['held'] for r in part), after_exit=sum(not r['held'] for r in part),
            forward={str(lag): distribution([r[f'fwd{lag}'] for r in part if r[f'fwd{lag}'] is not None])
                     for lag in (10, 20)}, original={})
        for lag in (10, 20):
            values = []
            for t in original:
                d, j = dates[t['entry']], columns[t['code']]
                p = A['close'][d+lag, j] if d+lag < len(calendar) else np.nan
                if np.isfinite(p):
                    values.append(float(p/t['fill']-1))
            stats[year]['original'][str(lag)] = distribution(values)
    result = dict(source=str(source.relative_to(FLOW)), source_sha256=source_sha256,
                  cutoff=snapshot['end'], reconciliation=reconciliation, statistics=stats)
    profile.write(HERE/'results.json', result)
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
