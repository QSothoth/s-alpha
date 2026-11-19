"""Replay the KN1 watchlists as a supplement to the KN2 full-pool account."""
from collections import Counter
from dataclasses import replace
import gzip
from itertools import takewhile
from math import fsum, inf, isfinite
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from studies.martin_luk import wf05_engine
from studies.martin_luk.flow.rounds.DK2.orders import Orders
from studies.martin_luk.flow.rounds.EX5 import review as proof_audit
from studies.martin_luk.flow.rounds.KN1 import run as kn1
from studies.martin_luk.flow.rounds.KN2 import run as kn2, verify as kn2_audit
from studies.trader_replication.contract import Manifest

ROOT = Path(__file__).resolve().parent
OUT = kn1.OUT.with_name('kn3')
FOLDS = ('pooled', '2024', '2025')
ARMS = {'U0': 'K10', 'U1': 'K10', 'U2': 'K20'}
BASELINES = ('T15n', 'R05', 'DK2-a')
SOURCES = ('dk2_only', 'preference_only', 'both', 'short')
Q, dn, ex1, ex5, ex10 = kn2.Q, kn2.dn, kn2.ex1, kn2.r05.ex5, kn2.ex10


def watch_orders(arm, members):
    class UnionOrders(Orders):
        def __init__(self, gate, features, hits, rank_filter, union, mask, omitted, **kwargs):
            assert gate.targets is None and gate.regime is None and not gate.t['retry_boost']
            assert rank_filter and not union and not omitted
            assert gate.rules.max_new_all == gate.rules.max_new_long == 6 and gate.rules.max_open == 15
            self.dk2_hits = hits
            self.preference = {}
            super().__init__(gate, features, np.empty_like(hits), rank_filter, union, mask, omitted, **kwargs)

        def morning(self, d, *args):
            self.preference = {self.gate.ci[c]: value for c, value in members[d].items()}
            self.hits[d] = self.dk2_hits[d] if arm != 'U0' else 0
            self.hits[d, list(self.preference)] = 15
            return super().morning(d, *args)

        def top(self, ids, d, limit=None):
            ranked = super().top(ids, d)
            room = self.gate.t['breadth'] if limit is None else limit
            if len(ranked) > room and self.preference:
                ranked.sort(key=lambda j: -self.preference.get(j, -inf))
            return ranked[:limit]

        def close(self, d, orders, positions, trades):
            entries = super().close(d, orders, positions, trades)
            self.gate.resolved.pop(d, None)
            assert all(e[2] > 0 and self.hits[d, e[1]] == 15 for e in entries)
            if not self.preference:
                return entries
            day = self.gate.days[d]
            exited_today = takewhile(lambda trade: trade['exit'] == day, reversed(trades))
            opened = sum(trade['entry'] == day for trade in exited_today)
            opened += sum(position.d0 == d for position in positions.values())
            rules = self.gate.rules
            room = min(rules.max_new_all - opened, rules.max_open - len(positions))
            incoming = {e[1] for e in entries if e[1] not in positions}
            if len(incoming) <= room or incoming.isdisjoint(self.preference):
                return entries
            ranked = sorted(entries, key=lambda e: (-self.preference.get(e[1], -inf), e[0]))
            return [((0, (rank, *e[0][1])), *e[1:]) for rank, e in enumerate(ranked)]

    return UnionOrders


def replay(book, arm, seed, mask, levy, fingerprint, period, years, members, execute):
    summarize = kn1.H.summary
    sized = []

    def summary(*args, **kwargs):
        original = kn1.H.J.run

        def run(x, theta, lev, level, fold, window):
            return original(x, theta, lev, level, fold, None)

        with patch.object(kn1.H.J, 'run', run):
            return summarize(*args, **kwargs, years=years)

    def engine(panel, ema, rules, entries, start, end, **kwargs):
        track = kwargs['track']
        track.setdefault('capital_trace', [])
        result = execute(panel, ema, rules, entries, *period, **kwargs)
        for order in track['entry_attempts']:
            if 'rooms' in order and order['side'] > 0:
                rooms = {key: value for key, value in order['rooms'].items() if key != 'entry_risk'}
                sized.append(dict(order, rooms=rooms))
        return result

    adapter = ex1.DK2Orders if members is None else watch_orders(arm, members)
    with (patch.object(kn1.H, 'summary', summary), patch.object(wf05_engine, 'simulate', engine),
          patch.object(ex1, 'DK2Orders', adapter), kn1.coverage_origin(book.context, period[0])):
        row, ledger = ex5.replay_with_rules(lambda: ex1.play(
            book.context, book.theta, kn2.accounts.ex2.OLD, 2, seed, mask, levy,
            fingerprint, *book.full, book.frozen[0, levy]), 'C1')
    manifest = Manifest.from_dict(row['manifest'])
    timing = replace(manifest.timing, paths=(*manifest.timing.paths, kn2.accounts.ex3.PROOF_PATH))
    row.update(arm='T15n', manifest=replace(manifest, timing=timing, tool='KN3').to_dict(),
               mask_sha256=ex10.mask_digest(mask), first_target=kn2.TARGETS['T15n'], opening_pool_cap=None)
    ledger.update(sizing_attempts=sized)
    ledger['entries'], row['entry_limits'] = kn2.check_entries(ledger, row)
    ledger = {k: ledger[k] for k in ('trades', 'curve', 'sha256', 'stop_trace', 'proof_attempts',
                                     'sizing_attempts', 'entries')}
    row['arm'] = arm
    return row, ledger


def attribution(trades, flags, indexes, members, context, years):
    pnl = {year: {label: dict(trades=0, gains=0., losses=0., net=0.) for label in SOURCES}
           for year in (*years, 'total')}
    for trade in trades:
        code, day, amount = (trade[k] for k in ('code', 'entry', 'pnl'))
        label = 'short'
        if trade['side'] > 0:
            d, j = context['di'][day], context['ci'][code]
            assert indexes[code, day] == 'close'
            dk2 = flags[d, j] == 15
            preferred = members is not None and code in members[d]
            assert dk2 or preferred
            label = 'both' if dk2 and preferred else 'preference_only' if preferred else 'dk2_only'
        for year in (day[:4], 'total'):
            record = pnl[year][label]
            record['trades'] += 1
            record['gains' if amount > 0 else 'losses'] += amount
            record['net'] += amount
    return pnl


def verify(row, ledger, book, years, mask, members, prices):
    context = book.context
    bars = proof_audit.exits.bars

    def market_bar(x, j, d):
        market = bars(x, j, d)
        # The pinned engine compares the panel scalar against the R threshold.
        if market['close'] is not None:
            market['close'] = x['A']['close'][d, j]
        return market

    with patch.object(proof_audit.exits, 'bars', market_bar):
        checked = kn1.verify(row, ledger, context, years, mask, None, (), prices)
    capital = row['capital']
    kn1.audit.near(capital['money_share'], capital['segment_weight_days'] / capital['weight_days'])
    timely_sizing = kn2_audit.timely_at_sizing(ledger, [p for p in prices if p['key'] in row['captures']])
    assert timely_sizing >= checked['timely']
    indexes = {(e['code'], e['day']): e['phase'] for e in ledger['entries']}
    assert len(indexes) == len(ledger['entries'])
    if row['arm'] == 'U0':
        assert all(code in members[context['di'][day]] for code, day in indexes)
    pnl = attribution(ledger['trades'], book.full[1], indexes, members, context, years)
    end_fees = fsum(e['shares'] * e['price'] * row['settings']['sell_cost' if t['side'] > 0 else 'buy_cost']
                    for t in ledger['trades'] if (e := t['executions'][-1])['action'] == 'end')
    kn1.audit.near(fsum(r['net'] for r in pnl['total'].values())
                   + checked['attribution']['unassigned_margin'] + end_fees, row['periods']['cumulative'])
    assert sum(r['trades'] for r in pnl['total'].values()) == len(ledger['trades'])
    concentration = {}
    for year in years:
        profits = sorted((t['pnl'] for t in ledger['trades'] if t['pnl'] > 0
                          and t['entry'].startswith(year)), reverse=True)
        concentration[year] = fsum(profits[:3]) / fsum(profits)
    return dict(checked, pnl=pnl, end_fees=end_fees, timely_sizing=timely_sizing,
                concentration=concentration)


def references(fold, prior):
    old_path = kn1.OUT / f'accounts-{fold}.jsonl'
    old = {(row['arm'], row['leverage'], row['seed']): row for row in kn1.jsonl(old_path)
           if row['arm'] in BASELINES}
    if fold == 'pooled':
        for row in kn1.jsonl(kn2.OUT / 'runs.jsonl'):
            if row['arm'] == 'T15n' and row['pool'] == 'full':
                case = prior[f"T15n/full/{row['leverage']}/{row['seed']}"]
                assert case['ledger_sha256'] == row['ledger_sha256'] and case['manifest'] == row['manifest']
                row.update(fold=fold, summary=kn1.summarize(row), measures={
                    'attribution': dict(long_in_segment=case['pnl_in'], long_outside=case['pnl_out']),
                    'timely': case['timely'], 'timely_weight': case['timely_at_weight'],
                    'timely_sizing': case['timely_sizing'], 'cash_error': case['cash_error'],
                    'concentration': {year: value['top3'] for year, value in case['annual'].items()}})
                old['T15n', row['leverage'], row['seed']] = row
    arms = BASELINES if fold == 'pooled' else BASELINES[1:]
    assert set(old) == {(arm, lev, seed) for arm in arms for lev in kn1.LEVELS for seed in dn.SEEDS}
    return old


def comparison(row, reference):
    if reference['arm'] != 'DK2-a':
        for key in ('settings', 'proof_policy', 'exit_rule'):
            assert Q.digest(row[key]) == Q.digest(reference[key]), key
    pair = kn1.comparison(row, reference)
    if reference['arm'] == 'DK2-a':
        assert pair['v4']['delta'] is None and len(pair['v4']['reasons']) == 1
        assert pair['v4']['reasons'][0].startswith('timing differs:')
    else:
        assert pair['v4']['delta'] is not None, pair['v4']
    return pair


def run(fold, accounts, ledgers):
    assert os.environ.get('RFLOW_SELECTION_ONLY')
    seal = ex1.read(kn2.OUT / 'run_manifest.json')
    earlier = ex1.read(kn1.OUT / f'manifest-{fold}.json')
    path = kn1.OUT / 'watchlists.jsonl.gz'
    assert Q.sha(path) == earlier['inputs'][str(path)]
    masks = seal['mask_sha256']
    assert masks == earlier['mask_sha256'] == ex1.read(OUT.parent / 'ms1/results.json')['mask_sha256']
    execute = kn2.engines(earlier['r05_engine'])['T15n']
    source_paths = set(seal['sources']) | set(earlier['sources'])
    source_paths.update(str(p.relative_to(Path.cwd())) for p in
                        (ROOT / 'run.py', ROOT / 'PREREG_CN.md', Path(kn2_audit.__file__),
                         Path(proof_audit.__file__)))
    sources = {p: Q.sha(p) for p in sorted(source_paths)}
    config_path = ex1.OUT / 'results.json'
    price_path = OUT.parent / 'orc1/results.json'
    input_paths = (path, config_path, price_path, kn1.OUT / f'manifest-{fold}.json',
                   kn1.OUT / f'accounts-{fold}.jsonl', kn2.OUT / 'run_manifest.json',
                   kn2.OUT / 'runs.jsonl', kn2.OUT / 'results.json', OUT.parent / 'ms1/results.json',
                   kn2.r05.OUT / 'run_manifest.json', kn1.dk2.OUT / 'runs.jsonl')
    inputs = {str(p): Q.sha(p) for p in input_paths}
    fingerprint = Q.digest(dict(sources=sources, inputs=inputs, pinned_engine=earlier['r05_engine']))
    saved = references(fold, ex1.read(kn2.OUT / 'results.json')['accounts'])
    context = kn1.dk2.upstream.open_selection()
    Q.OUT = OUT
    assert context['pins'] == seal['pins'] == earlier['pins'] and len(context['snap']['legs']) == 28
    shape = context['A']['close'].shape
    assert shape == (752, 3433)
    config = ex1.read(config_path)
    assert config['pins'] == context['pins']
    book = SimpleNamespace(context=context, theta=kn1.H.config(config['config']), frozen=ex1.frozen_rows(),
                           full=kn1.dk2.upstream.prepare(context, None, saved_bands=config['bands'])[:2])
    prices = ex1.read(price_path)
    assert prices['cutoff'] == '2025-12-31'
    assert {p['key'] for p in prices['prices']} == {g['key'] for g in context['snap']['legs']}
    prices = prices['prices']
    years, period = tuple(earlier['years']), tuple(earlier['period'])
    lists = kn1.open_lists(context, fold, path)
    assert all(isfinite(value) for names in lists.values() for day in names.values() for value in day.values())
    assert all(all(lists['K20'][d].get(code) == value for code, value in names.items())
               for d, names in lists['K10'].items())
    parity = {}
    count = 0
    cash_error = 0.
    for seed in dn.SEEDS:
        mask = None if seed == 0 else np.empty(shape, dtype=bool)
        if mask is not None:
            rng = np.random.default_rng(1000 + seed)
            for daily in mask:
                daily[:] = rng.random(shape[1]) < .02
        digest = ex10.mask_digest(mask)
        assert digest == masks[str(seed)]
        for lev in kn1.LEVELS:
            paired = {}
            for arm in (*BASELINES, *ARMS):
                key = arm, lev, seed
                if key in saved:
                    row = saved[key]
                    if arm == 'T15n' and seed == 0:
                        # An empty supplement must preserve the original T15n execution exactly.
                        empty = dict.fromkeys(lists['K10'], {})
                        check, ledger = replay(book, arm, seed, mask, lev, fingerprint, period, years,
                                               empty, execute)
                        kn2.r05.check_c1(check, row)
                        assert ledger['sha256'] == row['ledger_sha256']
                        parity[lev] = ledger['sha256']
                        del check, ledger
                else:
                    members = lists[ARMS[arm]] if arm in ARMS else None
                    row, ledger = replay(book, arm, seed, mask, lev, fingerprint, period, years, members, execute)
                    measured = verify(row, ledger, book, years, mask, members, prices)
                    cash_error = max(cash_error, measured['cash_error'])
                    row.update(measures=measured, summary=kn1.summarize(row))
                    dn.write_row(ledgers, dict(ledger, arm=arm, leverage=lev, seed=seed))
                    count += 1
                    del ledger
                assert row['mask_sha256'] == digest and tuple(row['manifest']['period']) == period
                row.update(fold=fold, reused=key in saved)
                if arm in ARMS:
                    row['pairs'] = {name: comparison(row, base) for name, base in paired.items()}
                if arm in (*BASELINES, 'U0'):
                    paired[arm] = row
                dn.write_row(accounts, row)
                print(f"{fold} {arm} {lev} {seed} v4 {row['summary']['v4']:.4f} "
                      f"RSS {ex5.resources(OUT):.1f} MiB", flush=True)
    assert count == (3 if fold == 'pooled' else 4) * len(kn1.LEVELS) * len(dn.SEEDS)
    return dict(fold=fold, years=years, period=period, count=count, parity=parity, cash_error=cash_error,
                masks=masks, pins=context['pins'], inputs=inputs, sources=sources, fingerprint=fingerprint,
                pinned_engine=earlier['r05_engine'], rss_mib=ex5.resources(OUT))


def main():
    fold, = sys.argv[1:]
    assert fold in FOLDS
    ex5.resources(OUT)
    with ((OUT / f'accounts-{fold}.jsonl').open('x') as accounts,
          gzip.open(OUT / f'ledgers-{fold}.jsonl.gz', 'xt', compresslevel=3) as ledgers):
        metadata = run(fold, accounts, ledgers)
    with (OUT / f'manifest-{fold}.json').open('x') as manifest:
        dn.write_row(manifest, metadata)


if __name__ == '__main__':
    main()
