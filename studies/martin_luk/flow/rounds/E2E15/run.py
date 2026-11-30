"""Replay and seal the E2E15 N1 gate, then run its eligible account cases."""

import argparse
from collections import Counter
from contextlib import ExitStack
import gzip
from math import isclose
import os
from pathlib import Path
import resource
from time import perf_counter

import numpy as np

from studies.martin_luk.flow.rounds.E2E2.diagnose import INDEX_FILES, market_inputs
from studies.martin_luk.flow.rounds.E2E2.gate import Gate
from studies.martin_luk.flow.rounds.E2E2.run import compare_rows, taste
from studies.martin_luk.flow.rounds.E2E5 import execution as baseline_execution
from studies.martin_luk.flow.rounds.E2E5.run import hard_lines
from studies.martin_luk.flow.rounds.E2E8.measure import OUT as E8, ea, pools, prepare, states
from studies.martin_luk.flow.rounds.E2E8.policy import ScaledPolicy
from studies.martin_luk.flow.rounds.E2E9.run import OUT as E9, opening_policy_audit
from studies.martin_luk.flow.rounds.E2E11.measure import archive, key
from studies.martin_luk.flow.rounds.E2E11.run import ACCOUNTS, LEDGERS, supply_books

from . import execution
from .policy import REUP, WINDOW, Reentry, SoftPolicy

BASE, REOPEN, SOFT, BOTH = 'E8-c', 'U-reup', 'U-tdsoft', 'U-both'
ARMS = (REOPEN, SOFT, BOTH)
ROOT = Path(__file__).resolve().parent
OUT = E8.with_name('e2e15')
MIN_HALF = 13
MAIN = ('full', 'PF1', False)
REFERENCES = (
    ('L0', 'PF1', False, 'L0 给票和日期'),
    ('N1', 'PF1', False, 'N1 给票'),
    ('full', 'code', False, '撤 PF1'),
    ('full', 'PF1', True, '普通买单次开'),
)
METRICS = {
    **{name: (lambda r, name=name: r['summary'][name]) for name in ea.METRICS},
    **{f'{year}_{name}': (lambda r, y=year, n=name: r['summary']['annual'][y][n])
       for year in ea.YEARS for name in ('return_',)},
    **{f'{year}_coverage': (lambda r, y=year: r['summary']['annual'][y]['parts']['coverage']) for year in ea.YEARS},
}


def qualified(rows):
    return [r['arm'] for r in rows if r['arm'] in ARMS and r['summary']['half'] >= MIN_HALF]


def cases(chosen):
    for seed in ea.SEEDS:
        for level in ea.LEVELS:
            for arm in (BASE, *chosen):
                if arm != BASE or seed == 0:
                    yield arm, 'full', level, seed, 'PF1', False
                if seed == 0:
                    for pool, sort, delayed, _ in REFERENCES:
                        if not (pool == 'N1' and level == 'L2.8'):
                            yield arm, pool, level, seed, sort, delayed


def controls():
    return {key(row): row for directory in (E8, E9)
            for row in ea.read_rows(archive(directory, ACCOUNTS))
            if row['arm'] == BASE and row['leverage'] in ea.LEVELS and (directory == E8 or row['delayed'])}


def seal_inputs():
    prereg = ROOT/'PREREG_CN.md'
    assert prereg.read_bytes() == (OUT/prereg.name).read_bytes()
    source = ea.reading(E8/'manifest.json')
    assert all(ea.Q.sha(path) == digest for path, digest in source['inputs'].items())
    paths = (prereg, Path(__file__), ROOT/'policy.py', ROOT/'execution.py', *INDEX_FILES.values(),
             OUT.parent/'task-e2e15-reup.md', *(r/'manifest.json' for r in (E8, E9)),
             *(archive(r, ACCOUNTS) for r in (E8, E9)))
    return source, dict(source['inputs'], **{str(p): ea.Q.sha(p) for p in paths})


def compare(candidate, reference):
    result = compare_rows(candidate, reference, METRICS)
    assert all(value['kind'] == 'diagnostic' and value['delta'] is None for value in result.values())
    return result


def audit_reentry(ledger, reup, context, panel, budget):
    trades = {(t['entry'], t['code']): t for t in ledger['trades']}
    weights = {(e['day'], e['code']): e['weight'] for e in ledger['entries']}
    fills = list(reup.fills.values())
    assert len(fills) == sum(t['kind'] == REUP for t in trades.values())
    for fill in fills:
        code = fill['code']
        d, signal, sold = (context['di'][fill[field]] for field in ('entry', 'signal', 'sold'))
        j = context['ci'][code]
        old, new = (trades[fill[field], code] for field in ('old_entry', 'entry'))
        last_sale = old['executions'][-1]
        assert old['exit'] == fill['sold'] and old['why'] == fill['sale_reason']
        assert last_sale['price'] == fill['sale_price'] and new['kind'] == REUP
        assert sold <= signal < d == signal+1 <= sold+WINDOW
        price = float(panel['close'][signal, j])
        assert price > max(panel['e9'][signal, j], fill['sale_price'])
        assert new['stop'] == float(panel['low'][signal, j]) and new['fill'] == float(panel['open'][d, j])
        proof_start = context['di'][old['entry']] + int(old['kind'] not in (REUP, 'daily_signal_open'))
        proof_end = context['di'][last_sale['signal_day']]
        assert any((float(panel['close'][k, j])-old['fill'])/(old['fill']-old['stop']) >= 1
                   and panel['close'][k, j] > panel['e9'][k, j] for k in range(proof_start, proof_end+1))
        cap = fill['target']
        assert cap == min(fill['old_weight'], .30) and 0 < cap <= .30
        eq, gross, amount = (fill[field] for field in ('equity', 'gross', 'amount'))
        gross_cap = budget.trace[d]['max_gross']
        expected = min(ea.system.notional_room(cap, eq, 0., .0005),
                       ea.system.notional_room(gross_cap, eq, gross, .0005))
        assert isclose(amount, expected, abs_tol=1e-12)
        weight = weights[fill['entry'], code]
        fill.update(weight=weight, clipped=weight < cap-1e-10, exit=new['exit'],
                    exit_reason=new['why'], ret=new['ret_invested'], pnl=new['pnl'], days=new['days'])
    ledger['reentries'] = fills
    return dict(reup.counts)


def main(phase):
    started = perf_counter()
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    source, inputs = seal_inputs()
    gate_path = OUT/'preflight.json'
    if phase == 'preflight':
        wanted = [(arm, 'N1', 'L2.8', 0, 'PF1', False) for arm in (BASE, *ARMS)]
    else:
        preflight = ea.reading(gate_path)
        assert all(ea.Q.sha(OUT/name) == digest for name, digest in preflight['outputs'].items())
        assert preflight['inputs'] == inputs
        gate_rows = list(ea.read_rows(OUT/'gate-accounts.jsonl'))
        assert preflight['chosen'] == qualified(gate_rows)
        wanted = list(cases(preflight['chosen']))
        inputs[str(gate_path)] = ea.Q.sha(gate_path)
    fingerprint = ea.Q.digest(inputs)
    old = controls()
    context, stages, panel, features, flags, original = prepare()
    ea.Q.OUT = OUT
    assert context['pins'] == source['pins'] and original['masks'] == source['masks']
    assert {str(p): ea.Q.sha(p) for p in INDEX_FILES.values()} == original['benchmarks']
    days = context['days']
    _, below = market_inputs(days)
    books = supply_books(context, stages, panel, features, original)
    logits = ea.Preferences(context).values[0]
    ranks = {'PF1': logits, 'code': np.broadcast_to(np.float32(np.nan), logits.shape)}
    ea.SALE_REASONS |= baseline_execution.SALE_REASONS
    _, (simulate, run_case) = baseline_execution.replay_functions()
    simulate_reup, run_reup = execution.replay_functions()
    policy_audit = opening_policy_audit()
    gate_rows, checked = [], []
    mask, previous_seed = None, None
    prefix = 'gate-' if phase == 'preflight' else ''
    outputs = (prefix+ACCOUNTS, prefix+LEDGERS)
    with ExitStack() as stack:
        accounts = stack.enter_context((OUT/outputs[0]).open('x', encoding='utf-8'))
        ledgers = stack.enter_context(gzip.open(OUT/outputs[1], 'xt', encoding='utf-8', compresslevel=3))
        for n, (arm, pool, level, seed, sort, delayed) in enumerate(wanted, 1):
            if seed != previous_seed:
                mask = ea.mask_for(panel['close'].shape, seed)
                mask_hash = ea.mask_digest(mask)
                assert mask_hash == source['masks'][str(seed)]
                previous_seed = seed
            ref = old[BASE, pool, level, seed, sort, delayed]
            assert mask_hash == ref['mask_sha256']
            policy = (SoftPolicy(context, flags, level, panel) if arm in (SOFT, BOTH)
                      else ScaledPolicy(context, flags, level))
            budget = Gate('R-idx', days, below)
            args = (context, panel, features, *books[pool], ranks[sort])
            case = dict(arm='E-a', fold='pooled', delayed=delayed, pool=pool, leverage=level, seed=seed)
            if arm in (REOPEN, BOTH):
                reup = Reentry(panel, mask)
                row, ledger = run_reup(*args, policy.binding(simulate_reup, panel, features),
                                      case, mask, fingerprint, gate=budget, reup=reup)
                reentries = audit_reentry(ledger, reup, context, panel, budget)
            else:
                row, ledger = run_case(*args, policy.binding(simulate, panel, features),
                                      case, mask, fingerprint, gate=budget)
                ledger['reentries'] = []
                reentries = {}
            row['policy'] = policy_audit(policy, ledger, panel, context)
            assert row['policy']['active_days'] == states(ledger['curve'], level)
            ledger.update(arm=arm, sort=sort, gate=list(budget.trace.values()))
            row.update(arm=arm, sort=sort, hard=hard_lines(row), reentries=reentries)
            saved = getattr(policy, 'saved', ())
            public = Counter()
            for d, j in saved:
                for leg in context['snap']['legs']:
                    if context['ci'][leg['code']] == j and leg['first'] <= d <= leg['peak']+10:
                        public['before' if d < leg['peak'] else 'after' if d > leg['peak'] else 'peak'] += 1
            row['soft_days'] = dict(total=len(saved), public=dict(public))
            row['manifest'] = dict(row['manifest'], tool='E2E15', pool=dict(row['manifest']['pool'], kind='hindsight'))
            if pool == 'full':
                row['taste'] = taste(ledger, features, context)
            row['vs_base'] = compare(row, ref)
            if arm == BASE:
                for field in ('ledger_sha256', 'summary', 'policy', 'likeness'):
                    assert row[field] == ref[field], (key(row), field)
                checked.append(list(key(row)))
                if phase == 'preflight':
                    assert row['summary']['half'] == MIN_HALF
            if phase == 'preflight':
                gate_rows.append(row)
            for field in ('stops', 'competition', 'attempts', 'proof_attempts'):
                ledger.pop(field, None)
            ea.dn.write_row(accounts, row)
            ea.dn.write_row(ledgers, ledger)
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024
            assert rss <= 850
            print(f'{n}/{len(wanted)} {key(row)} half={row["summary"]["half"]} '
                  f'v4={row["summary"]["v4"]:.2f} reup={reentries.get("filled", 0)} RSS={rss:.1f} MiB', flush=True)
    seal = dict(inputs=inputs, pins=context['pins'], masks=source['masks'], checked=checked,
                count=n, peak_rss_mib=rss, seconds=perf_counter()-started,
                outputs={name: ea.Q.sha(OUT/name) for name in outputs})
    if phase == 'preflight':
        seal['chosen'] = qualified(gate_rows)
        print(f'N1 gate selected {seal["chosen"]}', flush=True)
    else:
        seal['chosen'] = preflight['chosen']
    pools.DUMP(OUT/('preflight.json' if phase == 'preflight' else 'manifest.json'), seal)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('preflight', 'run'))
    main(parser.parse_args().phase)
