"""Replay matched AD1 accounts and reconcile each ledger before saving it."""
from collections import Counter, defaultdict
import csv
from functools import partial
import gzip
import inspect
from math import fsum, isfinite
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.CY1 import replay as cy1
from studies.martin_luk.flow.rounds.KN4 import run as kn4

from .engine import gated_engine, proof_audit
from .prepare import CY1_FITS, CY1_LISTS, KN1_LISTS, OUT, PF1_FITS, POOLED, ROOT

kn3, kn2, kn1, ex1, Q = cy1.kn3, cy1.kn2, cy1.kn1, cy1.ex1, cy1.Q
dn, ms2 = kn2.dn, kn2.ms2
audit = kn1.audit
LEVELS, SEEDS, YEARS = cy1.LEVELS, cy1.SEEDS, cy1.YEARS
BASE = 'G1'
EXECUTION = 'T15n'
CROSS = 'cross'
ARMS = (BASE, 'A-p50', 'A-p20', 'A-list')


class Preferences:
    def __init__(self, context):
        path = OUT / 'logits.npy'
        self.meta = ex1.read(OUT / 'probabilities.json')
        assert self.meta['data'] == context['pins']
        assert all(Q.sha(file) == digest for file, digest in self.meta['sources'].items())
        assert Q.sha(path) == self.meta['logits_sha256']
        self.days, self.di, self.ci = (context[k] for k in ('days', 'di', 'ci'))
        assert Q.digest(list(self.days)) == self.meta['rows_sha256']
        assert Q.digest(list(map(str, context['A']['codes']))) == self.meta['columns_sha256']
        self.values = np.load(path, mmap_mode='r', allow_pickle=False)
        assert self.values.shape == (2, *context['A']['close'].shape)
        pooled = kn1.open_lists(context, POOLED, KN1_LISTS)['K10']
        cross = {}
        for row in kn1.jsonl(CY1_LISTS, compressed=True):
            if row['fold'] != row['train_year']:
                d = self.di[row['day']]
                assert d not in cross and self.days[d - 1] == row['cutoff']
                assert self.meta['folds'][row['fold']]['train'] == row['train_year']
                cross[d] = dict(row['lists']['K10'])
        assert cross.keys() == pooled.keys()
        self.members = {POOLED: pooled, CROSS: cross}
        for i, lists in enumerate(self.members.values()):
            assert all(self.values[i, d, self.ci[c]] == value
                       for d, members in lists.items() for c, value in members.items())

    def decision(self, method, arm, day, code):
        d = self.di[day]
        value = float(self.values[int(method == CROSS), d, self.ci[code]]) if code in self.ci else float('nan')
        probability = float(cy1.fit.probability(value)) if isfinite(value) else None
        fold = self.meta['folds'][day[:4] if method == CROSS else POOLED]
        member = code in self.members[method][d]
        allowed = probability is not None and value > fold['cutoffs'][arm]
        if arm == 'A-list':
            assert allowed == member
        return dict(probability=probability, threshold=fold['probabilities'][arm], k10=member, allowed=allowed,
                    cutoff=self.days[d - 1], train=fold['train'])


def load():
    kn3.ex5.resources(OUT)
    pooled_path = kn4.OUT / 'manifest-pooled.json'
    cross_paths = [cy1.OUT / f'manifest-{y}.json' for y in YEARS]
    pooled, early, late = map(ex1.read, (pooled_path, *cross_paths))
    cross = early['seal']
    assert cross == late['seal']
    pinned = pooled['pinned_engine']
    assert (pinned, pooled['pins'], pooled['masks']) == (cross['pinned_engine'], cross['pins'], cross['masks'])
    engines = {BASE: kn2.engines(pinned)[EXECUTION], 'candidate': gated_engine(pinned)}
    sources = dict(cross['sources'], **pooled['sources'])
    for path, digest in sources.items():
        assert Q.sha(path) == digest, path
    guard = Q.guard

    def with_probabilities(directory, extra_arrays=()):
        guard(directory, (*extra_arrays, (OUT / 'logits.npy').resolve()))

    with patch.object(Q, 'guard', with_probabilities):
        context, stages = kn4.frozen_context()
    Q.OUT = OUT
    upstream = ex1.read(ex1.OUT / 'results.json')
    assert context['pins'] == pooled['pins'] == upstream['pins']
    assert context['A']['close'].shape == (752, 3433) and len(context['snap']['legs']) == 28
    full = kn1.dk2.upstream.prepare(context, None, saved_bands=upstream['bands'])[:2]
    prices_path = OUT.parent / 'orc1/results.json'
    prices = ex1.read(prices_path)
    assert prices['cutoff'] == '2025-12-31'
    local = kn1.H.J.level_zero(context)
    local = dict(local, ci={str(code): j for j, code in enumerate(local['A']['codes'])})
    book = SimpleNamespace(context=context, local=local, theta=kn1.H.config(upstream['config']),
                           frozen=ex1.frozen_rows(),
                           full=full, prices=prices['prices'], l0_ref=kn2.accounts.ex3.seed_rows(ex1.OUT))
    roster_path = ms2.OUT / 'results.json'
    roster = ex1.read(roster_path)['rosters']['N1']
    assert roster == dict.fromkeys({g['code'] for g in context['snap']['legs']}, ms2.START)
    assert len(roster) == 26
    prefs = Preferences(context)
    assert pooled['inputs'][str(KN1_LISTS)] == prefs.meta['sources'][str(KN1_LISTS)]
    assert cross['inputs'][str(CY1_LISTS)] == prefs.meta['sources'][str(CY1_LISTS)]
    rule_path = kn4.ROOT / 'rule.json'
    rule = ex1.read(rule_path)
    assert (rule['source'], rule['stock'], rule['market']) == ('both', 1, 2)
    paths = (OUT / 'probabilities.json', OUT / 'logits.npy', PF1_FITS, KN1_LISTS, CY1_FITS, CY1_LISTS,
             prices_path, kn2.OUT / 'runs.jsonl', roster_path, ex1.OUT / 'results.json',
             pooled_path, *cross_paths, kn4.OUT / 'accounts-pooled.jsonl', kn4.OUT / 'entries-pooled.csv')
    for path in (*(ROOT / name for name in ('engine.py', 'prepare.py', 'run.py', 'PREREG_CN.md')),
                 Path(inspect.getfile(kn2.accounts.verify_proofs)), Path(inspect.getfile(audit))):
        sources[str(path.relative_to(Path.cwd()))] = Q.sha(path)
    pins = dict(sources=sources, inputs={str(p): Q.sha(p) for p in paths}, masks=pooled['masks'],
                pinned_engine=pinned, periods={POOLED: pooled['period'], **cross['periods']}, data=pooled['pins'])
    return book, prefs, engines, roster, stages, rule, pins


def verify_decisions(ledger, prefs, method, arm, period, context):
    A, di, ci = (context[k] for k in ('A', 'di', 'ci'))
    decisions = {(r['code'], r['entry']): r for r in ledger['decisions']}
    assert len(decisions) == len(ledger['decisions'])
    attempts = defaultdict(list)
    for r in ledger['proof_attempts']:
        attempts[r['code'], r['entry']].append(r)
    first_profit = {}
    trades = {(t['code'], t['entry']): t for t in ledger['trades'] if t['side'] > 0}
    for stop in ledger['stop_trace']:
        key = stop['code'], stop['entry']
        if not stop['signal'] and A['close'][di[stop['day']], ci[key[0]]] > trades[key]['fill']:
            first_profit.setdefault(key, stop['day'])
    counts = Counter()
    fast_keys, events = set(), []
    in_segment = kn2.accounts.segment_days(context)
    for key, trade in trades.items():
        orders = attempts[key]
        decision = decisions.get(key)
        if arm != BASE:
            assert first_profit.get(key) == (decision['day'] if decision else None), (key, first_profit.get(key), decision)
        if decision:
            expected = prefs.decision(method, arm, decision['day'], key[0])
            assert all(expected[k] == decision[k] for k in expected)
        adds = [e for e in trade['executions'] if e['action'] == 'add']
        if decision is None or not decision['allowed']:
            counts['a1_attempts'] += len(orders)
            counts['a1_fills'] += len(adds)
            if decision:
                counts['missing' if decision['probability'] is None else 'denied'] += 1
        else:
            counts['allowed'] += 1
            assert len(orders) <= 1 and len(adds) <= 1
            day = decision['day']
            assert A['close'][di[day], ci[key[0]]] > trade['fill']
            assert not orders or orders[0]['proof_day'] == day
            if not orders:
                assert day == period[1] or audit.prior_atr(A, di[day], ci[key[0]]) is None
                counts['no_next_attempt'] += 1
                continue
            order = orders[0]
            fast_keys.add((*key, day))
            counts[order['status']] += 1
            assert di[order['day']] == di[day] + 1
            if adds:
                add, = adds
                assert order['status'] == 'filled' and add['time'] == order['day']
                gap = di[trade['exit']] - di[add['time']]
                if trade['why'] != 'end' and gap <= 5:
                    outcome = 'cleared'
                elif di[period[1]] - di[add['time']] >= 5:
                    outcome = 'survived'
                else:
                    outcome = 'censored'
                counts[outcome] += 1
                counts['filled_in_segment'] += (key[0], add['time']) in in_segment
                counts['at_30'] += add['weight_after'] >= .30 - 1e-10
                events.append(dict(decision, fill_day=add['time'], exit=trade['exit'],
                                   why=trade['why'], outcome=outcome))
    assert decisions.keys() <= trades.keys()
    assert counts['filled'] == sum(counts[k] for k in ('cleared', 'survived', 'censored'))
    return counts, fast_keys, events


def segment_weights(context, ledger):
    legs = defaultdict(list)
    for g in context['snap']['legs']:
        legs[g['code']].append(g)
    equity = {context['di'][day]: value for day, value in zip(
        ledger['curve']['days'], ledger['curve']['equity'], strict=True)}
    weights = defaultdict(float)
    for trade in ledger['trades']:
        if trade['side'] < 0 or trade['code'] not in legs:
            continue
        for d, value, _ in kn3.proof_audit.exits.trade_marks(trade, context, ledger['settings']):
            if any(g['first'] <= d <= g['peak'] for g in legs[trade['code']]):
                weights[trade['code'], d] += value / equity[d]
    return sorted(g['key'] for name, own in legs.items() for g in own
                  if any(weights.get((name, d), 0) >= .10 for d in range(g['first'], g['peak'] + 1)))


def replay(book, prefs, engines, stages, rule, pool, method, arm, lev, seed,
           mask, fingerprint, period, years, roster):
    decisions, blocked = [], []

    def execute(panel, *args, **kwargs):
        if arm == BASE:
            return engines[BASE](panel, *args, **kwargs)
        result = engines['candidate'](dict(panel, ad1_gate=partial(prefs.decision, method, arm)), *args, **kwargs)
        decisions.extend(kwargs['track'].get('ad1_decisions', ()))
        return result

    if pool == 'full':
        members = prefs.members[method]
        adapter = kn4.gated_orders(members, stages, rule, blocked)
        with patch.object(kn3, 'watch_orders', lambda *_: adapter):
            row, ledger = kn3.replay(book, BASE, seed, mask, lev, fingerprint, period, years, members, execute)
        check_admission(book, stages, rule, ledger, blocked, members, mask)
    else:
        row, ledger = kn2.replay(book, EXECUTION, (pool, lev, seed), mask, fingerprint, execute, roster)
    context = book.local if pool == 'L0' else book.context
    ledger.update(decisions=decisions, settings=row['settings'])
    counts, fast_keys, events = verify_decisions(ledger, prefs, method, arm, period, context)

    original_audit = kn2.accounts.verify_proofs
    proof = proof_audit(original_audit, fast_keys) if fast_keys else original_audit
    bars = kn3.proof_audit.exits.bars

    def precise_close(context, j, d):
        values = bars(context, j, d)
        if values['close'] is not None:
            values['close'] = context['A']['close'][d, j]
        return values

    with (patch.object(kn2.accounts, 'verify_proofs', proof),
          patch.object(kn3.proof_audit.exits, 'bars', precise_close)):
        measured = kn1.verify(row, ledger, context, years, mask, None, (), book.prices)
    weights = segment_weights(context, ledger)
    cap_keys = {k for k, c in row['captures'].items() if (c['max_weight'] or 0.) >= .10}
    assert cap_keys <= set(weights), (row['captures'], weights)
    concentration = {}
    for year in years:
        profits = sorted((t['pnl'] for t in ledger['trades'] if t['pnl'] > 0 and t['entry'][:4] == year),
                         reverse=True)
        concentration[year] = fsum(profits[:3]) / fsum(profits) if profits else 0.
    measured['concentration'] = concentration
    train = prefs.meta['folds'][years[0]]['train'] if method == CROSS else None
    view = years[0] if method == CROSS else POOLED if pool == 'full' else pool
    row['arm'] = arm
    record = cy1.result(row, ledger['curve'], measured, view, method, train, fingerprint, blocked)
    record.update(pool=pool, weights=weights, adds=dict(counts), blocked_sha256=Q.digest(blocked),
                  score_inputs=dict(settings=row['settings'], exit_rule=row['exit_rule'], proof_policy=row['proof_policy']),
                  entry_cap=max((e['weight'] for e in ledger['entries']), default=0.),
                  add_cap=max((e['weight_after'] for t in ledger['trades']
                               for e in t['executions'] if e['action'] == 'add'), default=0.))
    record['manifest']['tool'] = 'AD1'
    ledger.update(arm=arm, pool=pool, leverage=lev, seed=seed, year=view, fast_events=events, blocked=blocked)
    return record, ledger


def check_admission(book, stages, rule, ledger, blocked, members, mask):
    context = book.context
    di, ci, days = (context[k] for k in ('di', 'ci', 'days'))
    denied = {(e['day'], e['code']) for e in blocked}
    assert not denied.intersection((t['entry'], t['code']) for t in ledger['trades'] if t['side'] > 0)
    for e in blocked:
        d, j = di[e['day']], ci[e['code']]
        assert days[d - 1] == e['cutoff'] and book.full[1][d, j] == 15 and e['code'] in members[d]
        assert stages.market[d - 1] == rule['market'] and stages.stock(j)[0][d - 1] == rule['stock']
        assert mask is None or not mask[d, j]


def same_base(record, archive, keys=()):
    for key in ('ledger_sha256', 'score', 'annual', 'mask_sha256', *keys):
        assert Q.digest(record[key]) == Q.digest(archive[key]), (record['year'], record['leverage'], record['seed'], key)


def kn4_misses():
    with (kn4.OUT / 'entries-pooled.csv').open(newline='') as stream:
        return {(int(e['seed']), e['entry'], e['code']): float(e['pnl']) for e in csv.DictReader(stream)
                if e['arm'] == 'U1' and e['leverage'] == 'L1' and e['in_segment'] == '1'}


def run_grid(records, ledgers, *, preflight):
    book, prefs, engines, roster, stages, rule, pins = load()
    fingerprint = Q.digest(pins)
    diagnostics = {(r['pool'], r['leverage']): r for r in kn1.jsonl(kn2.OUT / 'runs.jsonl')
                   if r['arm'] == EXECUTION and r['pool'] in ('L0', 'N1')}
    historical = cy1.accounts(kn4.OUT / 'accounts-pooled.jsonl', BASE)
    inside = kn4_misses()
    missed = []
    count = parity = 0
    for method in (POOLED, CROSS):
        for seed, mask, digest in cy1.masks(book, pins['masks']):
            if preflight and seed != 0:
                break
            for lev in LEVELS:
                if method == POOLED:
                    scopes = [('full', YEARS, tuple(pins['periods'][POOLED]))]
                    if seed == 0:
                        scopes += [(pool, YEARS, (ms2.START, ms2.END)) for pool in ('L0', 'N1')]
                else:
                    scopes = [('full', (year,), tuple(pins['periods'][year])) for year in YEARS]
                for pool, years, period in scopes:
                    for arm in ARMS if not preflight else (BASE, 'A-p20', 'A-list'):
                        row, ledger = replay(book, prefs, engines, stages, rule, pool, method, arm, lev, seed,
                                             mask, fingerprint, period, years, roster)
                        assert row['mask_sha256'] == digest
                        if arm == BASE:
                            frozen_settings = row['score_inputs']
                            if pool != 'full':
                                same_base(row, diagnostics[pool, lev])
                                parity += 1
                            elif method == POOLED:
                                same_base(row, historical[lev, seed], ('blocked_sha256', 'summary'))
                                parity += 1
                                if lev == 'L1':
                                    for day, code in sorted({(e['day'], e['code']) for e in ledger['blocked']}):
                                        if (seed, day, code) in inside:
                                            missed.append(dict(seed=seed, day=day, code=code,
                                                               pnl=inside[seed, day, code]))
                        else:
                            assert row['score_inputs'] == frozen_settings
                        if not preflight:
                            cy1.write_row(records, row)
                            cy1.write_row(ledgers, ledger)
                            records.flush()
                        count += 1
                        print(method, pool, '/'.join(years), lev, seed, arm, f"{row['summary']['v4']:.4f}",
                              row['adds'].get('filled', 0), f'{kn3.ex5.resources(OUT):.1f} MiB', flush=True)
                        del row, ledger
    if not preflight:
        assert (count, parity, len(missed)) == (280, 26, 6), (count, parity, missed)
    return dict(pins=pins, fingerprint=fingerprint, count=count, baseline_parity=parity, blocked_l1=missed,
                rss_mib=kn3.ex5.resources(OUT))


def main():
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    if sys.argv[1:] == ['preflight']:
        run_grid(None, None, preflight=True)
        return
    assert not sys.argv[1:]
    with ((OUT / 'accounts.jsonl').open('x') as records,
          gzip.open(OUT / 'ledgers.jsonl.gz', 'xt', encoding='utf-8', compresslevel=3) as ledgers):
        metadata = run_grid(records, ledgers, preflight=False)
    with (OUT / 'run_manifest.json').open('x') as out:
        cy1.write_row(out, dict(metadata, accounts=Q.sha(OUT / 'accounts.jsonl'),
                               ledgers=Q.sha(OUT / 'ledgers.jsonl.gz')))


if __name__ == '__main__':
    main()
