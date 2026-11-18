"""Run the selection-period R05 roster diagnostics with the frozen DK2-a supply."""

import ast
from collections import Counter, defaultdict
from dataclasses import replace
import gzip
from hashlib import sha256
import inspect
import json
import linecache
import math
from pathlib import Path
import subprocess
from unittest.mock import patch

from studies.martin_luk.flow.rounds.EX10 import verify as audit
from studies.martin_luk.flow.rounds.EX10b import run as r05, verify as sizing
from studies.trader_replication import funnel, system
from studies.trader_replication.contract import Manifest, compare
from studies.trader_replication.rflow.scoring import match_score

OUT = r05.OUT.with_name('ms2')
Q, accounts, ex1, dn = r05.Q, r05.accounts, r05.ex1, r05.dn
PF0 = ex1.pf0
START, END = '2024-01-02', '2025-12-31'
SYSTEM_PATH = 'studies/trader_replication/system.py'
SYSTEM_REVISION = 'fe5dbcd4b7d0321f2c22cf9ee63ae366f302d16c^'


def pinned_engine(expected):
    # EX14 added an opt-in exit after EX10b. Use the earlier simulate body
    # with the shared runtime types, without checking out files in this worktree.
    spec = f'{SYSTEM_REVISION}:{SYSTEM_PATH}'
    source = subprocess.check_output(['git', 'show', spec])
    assert sha256(source).hexdigest() == expected
    tree = ast.parse(source, filename=spec)
    simulate, = (node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'simulate')
    linecache.cache[spec] = (len(source), None, source.decode().splitlines(keepends=True), spec)
    namespace = {}
    exec(compile(ast.Module(body=[simulate], type_ignores=[]), spec, 'exec'), vars(system), namespace)
    with patch.object(system, 'simulate', namespace['simulate']):
        return r05.entry_engine('R05')


def replay(book, engine, leverage, source, activation=None, hindsight=False):
    signals = defaultdict(set)
    base_orders = ex1.DK2Orders

    class Orders(base_orders):
        def __init__(self, gate, *args, **kwargs):
            assert gate.targets is None
            if activation is not None:
                PF0.rolling_gate(gate, activation)
            super().__init__(gate, *args, **kwargs)

        def morning(self, d, *args):
            orders = super().morning(d, *args)
            signals[d].update(e[1] for e in self.gate.resolved.get(d, ()) if e[2] > 0)
            return orders

        def top(self, ids, d, limit=None):
            ranked = super().top(ids, d, limit)
            if limit is None:
                signals[d].update(ranked)
            return ranked

    with (patch.object(ex1, 'DK2Orders', Orders),
          patch.object(r05.ex10, 'TARGETS', r05.TARGETS)):
        row, ledger = r05.ex10.replay(book, 'R05', 'full', leverage, 0, None, source, engine)
    manifest = Manifest.from_dict(row['manifest'])
    if activation is not None:
        kind = 'hindsight' if hindsight else 'rolling_known'
        pool = dict(kind=kind, id=f'MS2-{kind}:{Q.digest(activation)}')
        manifest = replace(manifest, pool=pool, hints=dict(tickets=True, dates=False))
    row.update(manifest=replace(manifest, tool='MS2').to_dict(), opening_pool_cap=None, mask_sha256=None)
    context = book.context
    ci, days = context['ci'], context['days']
    if activation is not None:
        allowed = {ci[code]: date for code, date in activation.items()}
        assert all(j in allowed and allowed[j] <= days[d] for d, ids in signals.items() for j in ids)
        assert all(activation[t['code']] <= t['entry'] for t in ledger['trades'])
        assert all(activation[t['code']] <= t['day'] for t in ledger['sizing_attempts'])
    assert not any('trial_pool' in attempt['rooms'] for attempt in ledger['sizing_attempts'])
    return row, ledger, signals


def diagnose(row, ledger, signals, prices, context, activation):
    A, days, di, ci = (context[k] for k in ('A', 'days', 'di', 'ci'))
    trades = defaultdict(list)
    for t in ledger['trades']:
        if t['side'] > 0:
            trades[t['code']].append(t)
    cases = {}
    for s in prices:
        key, code, start, peak = (s[k] for k in ('key', 'code', 'start', 'peak'))
        first, last, j = di[start], di[peak], ci[code]
        limit = math.sqrt(s['prev_close'] * s['peak_close'])
        hit_days = [d for d in range(first, last + 1) if j in signals.get(d, ())]
        timely_days = [d for d in hit_days if 0 < A['close'][d, j] <= limit]
        fills = sorted((t for t in trades[code] if start <= t['entry'] <= peak), key=lambda t: t['entry'])
        timely = [t for t in fills if t['fill'] <= limit]
        cap = row['captures'][key]
        half = (cap['capture'] or 0.) >= .5
        if half:
            status = 'half'
        elif timely:
            status = 'timely_underweight' if (cap['max_weight'] or 0.) < .10 else 'timely_not_half'
        elif activation.get(code, '9999') > peak:
            status = 'not_disclosed'
        elif timely_days:
            status = 'timely_signal_no_timely_fill'
        elif hit_days:
            status = 'late_signal'
        else:
            status = 'no_signal'
        cases[key] = dict(status=status, activation=activation.get(code), first_signal=days[hit_days[0]] if hit_days else None,
                          timely_signal_days=[days[d] for d in timely_days], timely=bool(timely), half=half,
                          capture=cap, fills=[{k: t[k] for k in ('entry', 'exit', 'fill', 'why', 'kind')} for t in fills])
    assert sum(c['half'] for c in cases.values()) == row['capture_count']
    assert sum(c['timely'] for c in cases.values()) == audit.timely_entries(ledger['trades'], row['captures'], prices)[0]
    return cases


def verify(row, ledger, context, prices):
    assert Q.digest([ledger['trades'], ledger['curve']]) == row['ledger_sha256'] == ledger['sha256']
    assert (ledger['curve']['days'][0], ledger['curve']['days'][-1]) == (START, END)
    assert dn.period_results(ledger['curve']) == row['periods']
    assert {v['key']: v for v in funnel.effective_coverage(context['A'], ledger, context['snap']['legs'])} == row['captures']
    for year, annual in row['annual'].items():
        trades = [t for t in ledger['trades'] if t['entry'].startswith(year)]
        trade_stats = funnel.trade_stats(trades, invested=True)
        assert annual['payoff_invested'] == trade_stats['payoff_invested']
        assert annual['win'] == trade_stats['win']
        assert annual['short_share'] == (sum(t['side'] < 0 for t in trades) / len(trades) if trades else None)
        assert annual['return'] == row['periods']['returns']['year'][year]
    assert match_score(row, context['cfg'], dn.YEARS, standard='v4') == row['score']
    audit.check_prices(ledger['entries'], context, row['settings']['buy_cost'], row['settings']['sell_cost'])
    sizing.clips(row, ledger)
    proof = accounts.verify_proofs(ledger, row, context, row['proof_policy'])
    error, pnl = accounts.accounting.cash_audit(ledger, row, context)
    return dict(timely=audit.timely_entries(ledger['trades'], row['captures'], prices)[0], cash_error=error,
                pnl=pnl, proof_checks=proof, trades=dict(Counter(t['entry'][:4] for t in ledger['trades'])))


def contrasts(row, reference):
    manifests = (Manifest.from_dict(row['manifest']), Manifest.from_dict(reference['manifest']))
    pairs = ((manifests[0], row), (manifests[1], reference))
    results = {'total': compare(*pairs, lambda r: r['score']['score'])}
    results.update({year: compare(*pairs, lambda r: r['score']['annual'][year]['score']) for year in dn.YEARS})
    assert all(r['kind'] == 'diagnostic' and r['delta'] is None for r in results.values())
    return results


def main():
    seal_path = r05.OUT / 'run_manifest.json'
    baseline_path = r05.OUT / 'runs.jsonl'
    baseline_results = r05.OUT / 'results.json'
    segments_path = OUT.with_name('orc1') / 'results.json'
    roster_path = PF0.OUT / 'accounts.json'
    inputs = [seal_path, baseline_path, baseline_results, segments_path, roster_path, OUT / 'PREREG_CN.md']
    pins = {str(p): Q.sha(p) for p in inputs}
    seal = ex1.read(seal_path)
    assert seal['mask_sha256']['0'] is None
    sources = {p: Q.sha(p) for p in seal['sources'] if p != SYSTEM_PATH}
    assert sources == {p: digest for p, digest in seal['sources'].items() if p != SYSTEM_PATH}
    engine = pinned_engine(seal['sources'][SYSTEM_PATH])
    sources[SYSTEM_PATH] = seal['sources'][SYSTEM_PATH]
    for module in (ex1.DK2Orders, PF0, compare):
        path = Path(inspect.getfile(module)).resolve().relative_to(Path.cwd())
        sources[str(path)] = Q.sha(path)
    source_path = Path(__file__).resolve().relative_to(Path.cwd())
    sources[str(source_path)] = Q.sha(source_path)
    fingerprint = Q.digest(sources)
    with baseline_path.open() as stream:
        historical = {(r['pool'], r['leverage']): r for r in map(json.loads, stream)
                      if r['arm'] == 'R05' and r['seed'] == 0}
    assert round(historical['L0', 'L2.8']['score']['score'], 2) == 54.86
    prior = ex1.read(baseline_results)
    oracle = ex1.read(segments_path)
    prices = oracle['prices']
    assert oracle['cutoff'] == END and prior['segment_sha256'] == pins[str(segments_path)]
    book = accounts.Accounts()
    x = book.context
    public = ex1.read(roster_path)
    assert x['pins'] == seal['pins'] == public['pins']
    assert len(x['codes']) == 3433 and len(prices) == len(x['snap']['legs']) == 28
    assert {s['key'] for s in prices} == {s['key'] for s in x['snap']['legs']}
    codes = {s['code'] for s in x['snap']['legs']}
    assert len(codes) == 26 and codes <= x['ci'].keys()
    known, _ = PF0.roster(x)
    assert known == public['roster'] and all(START <= d <= END for d in known.values())
    rosters = {'N1': dict.fromkeys(sorted(codes), START),
               'N2': {code: day for code, day in sorted(known.items()) if code in codes}}
    Q.OUT = OUT
    book.full = accounts.dk2.prepare(x, None, saved_bands=book.upstream['bands'])[:2]
    parity, ledger, parity_signals = replay(book, engine, 'L2.8', fingerprint)
    r05.check_c1(parity, historical['full', 'L2.8'])
    parity_digest = ledger['sha256']
    del parity, ledger, parity_signals
    print('Full-pool L2.8 seed 0 parity', parity_digest, flush=True)

    references = {pool: {lev: dict(row=historical[pool, lev],
        metrics=prior['seeds'][f'R05/{pool}/{lev}/0']) for lev in r05.LEVELS} for pool in ('L0', 'full')}
    all_rows = {arm: {} for arm in rosters}
    with (OUT / 'ledgers.jsonl.gz').open('xb') as raw, gzip.open(raw, 'wt', compresslevel=3) as out:
        for arm, activation in rosters.items():
            for lev in r05.LEVELS:
                row, ledger, signals = replay(book, engine, lev, fingerprint, activation, arm == 'N1')
                for k in ('settings', 'exit_rule', 'proof_policy', 'layers', 'mask_sha256', 'first_target'):
                    assert Q.digest(row[k]) == Q.digest(historical['full', lev][k]), (arm, lev, k)
                cases = diagnose(row, ledger, signals, prices, x, activation)
                comparisons = {pool: contrasts(row, historical[pool, lev]) for pool in references}
                all_rows[arm][lev] = dict(row=row, cases=cases, comparisons=comparisons,
                                          metrics=verify(row, ledger, x, prices))
                dn.write_row(out, dict(ledger, arm=arm))
                print(arm, lev, row['score']['score'], Counter(c['status'] for c in cases.values()),
                      f'{r05.ex5.resources(OUT):.1f} MiB', flush=True)
    with (OUT / 'results.json').open('x') as out:
        dn.write_row(out, dict(accounts=all_rows, references=references, rosters=rosters, pins=x['pins'],
                               inputs=pins, sources=sources, system_revision=SYSTEM_REVISION,
                               fingerprint=fingerprint, full_parity=parity_digest,
                               full_seed_summary={lev: prior['groups'][f'full/{lev}/R05'] for lev in r05.LEVELS},
                               rss_mib=r05.ex5.resources(OUT)))


if __name__ == '__main__':
    main()
