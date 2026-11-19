"""Select KN4 cells on the training accounts, then replay the fixed comparisons."""
from collections import Counter, defaultdict
from dataclasses import replace
import gzip
import math
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.EX7.signals import admission_filter
from studies.martin_luk.flow.rounds.KN4 import diagnose
from studies.martin_luk.flow.rounds.MS1.measure import mask_for
from studies.trader_replication.contract import Manifest

from .fit_lists import OUT, YEARS, build, fit, mainleg, models, pf0, write_row

kn1, kn3, ex1, Q = diagnose.kn1, diagnose.kn3, diagnose.ex1, diagnose.Q
kn2, dn = kn3.kn2, kn3.dn
ROOT = Path(__file__).resolve().parent
BASES = ('T15n', 'DK2-a')
ARMS = ('K10', 'U1')
LEVELS = kn1.LEVELS
SEEDS = dn.SEEDS
ARCHIVE = kn1.OUT / 'watchlists.jsonl.gz'
LISTS = OUT / 'watchlists.jsonl.gz'


def read_lists(context):
    lists = defaultdict(dict)
    for path in (LISTS, ARCHIVE):
        for row in kn1.jsonl(path, compressed=True):
            if path == ARCHIVE and row['fold'] != 'pooled':
                continue
            d, year = context['di'][row['day']], row['day'][:4]
            train = 'pooled' if path == ARCHIVE else row['train_year']
            entries = dict(row['lists']['K10'])
            assert d not in lists[train, year] and len(entries) == len(row['lists']['K10'])
            assert row['cutoff'] == context['days'][d - 1]
            assert all(code in context['ci'] and math.isfinite(v) for code, v in entries.items())
            lists[train, year][d] = entries
    assert set(lists) == {(s, y) for s in (*YEARS, 'pooled') for y in YEARS}
    for (_, year), members in lists.items():
        assert members.keys() == {d for d, day in enumerate(context['days']) if day[:4] == year}
    return lists


def cell(stages, flags, d, j, preferred):
    stock, market = stages.stock(j)[0][d - 1], stages.market[d - 1]
    if not (math.isfinite(stock) and math.isfinite(market)):
        return None
    return diagnose.source(flags[d, j] == 15, preferred), int(stock), int(market)


def select_cell(grid):
    # Freeze the KN4 preference for the fewest public-segment entries among losing cells.
    losing = [key for key, totals in grid.items() if totals['outside_pnl'] < 0]
    return min(losing, key=lambda key: (grid[key]['inside_n'], grid[key]['outside_pnl'], key), default=None)


def count_train(grid, year, fits, ledger, book, stages, members):
    context = book.context
    known = {(g['code'], day) for g in fits['segments']
             for day in context['days'][context['di'][g['start']]:context['di'][g['peak_day']] + 1]}
    pending = {}
    for anchor in fits['censored_anchors']:
        code, date = anchor['code'], anchor['date']
        pending[code] = min(pending.get(code, date), date)
    skipped = 0
    for trade in ledger['trades']:
        if trade['side'] < 0:
            continue
        code, day = trade['code'], trade['entry']
        assert day[:4] == year
        if code in pending and day >= pending[code]:
            skipped += 1
            continue
        d, j = context['di'][day], context['ci'][code]
        name = cell(stages, book.full[1], d, j, code in members[d])
        if name is not None:
            inside = (code, day) in known
            grid[name].update(inside_n=int(inside), outside_n=int(not inside),
                              inside_pnl=trade['pnl'] if inside else 0.,
                              outside_pnl=trade['pnl'] if not inside else 0.)
    return skipped


def gated_orders(members, stages, rule, blocked):
    base = kn3.watch_orders('U1', members)

    class GatedOrders(base):
        def __init__(self, gate, *args, **kwargs):
            super().__init__(gate, *args, **kwargs)
            self.filtered = admission_filter(super().close, gate.A, self.allows, blocked)

        def allows(self, previous, code, kind):
            j = self.gate.ci[code]
            return cell(stages, self.dk2_hits, previous + 1, j, j in self.preference) != rule

        def close(self, d, orders, positions, trades):
            return self.filtered(d, orders, positions, trades)

    return GatedOrders


def replay(book, stages, execute, arm, members, rule, seed, mask, lev, fingerprint, period, year):
    blocked = []
    if arm == 'DK2-a':
        row, ledger = kn1.replay(book, arm, seed, mask, lev, fingerprint, period, (year,), None, None)
        row.update(mask_sha256=kn3.ex10.mask_digest(mask))
        measured = kn1.verify(row, ledger, book.context, (year,), mask, None, (), book.prices)
        profits = sorted((t['pnl'] for t in ledger['trades'] if t['pnl'] > 0), reverse=True)
        measured['concentration'] = {year: math.fsum(profits[:3]) / math.fsum(profits)}
        return row, ledger, measured, blocked
    adapter = kn3.watch_orders
    engine = execute
    if arm == 'K10':
        shape = book.context['A']['close'].shape
        flags = np.zeros(shape, np.uint8)
        ranks = np.zeros(shape, np.int16)

        def adapter(*_):
            return kn1.watch_orders(members, flags, ranks)

        def engine(panel, *args, **kwargs):
            assert 'entry_rank' not in panel
            return execute(dict(panel, entry_rank=ranks), *args, **kwargs)

    elif arm == 'G1':
        order_type = gated_orders(members, stages, rule, blocked)

        def adapter(*_):
            return order_type

    with patch.object(kn3, 'watch_orders', adapter):
        row, ledger = kn3.replay(book, arm, seed, mask, lev, fingerprint, period, (year,), members, engine)
    measured = kn3.verify(row, ledger, book, (year,), mask, members, book.prices)
    if arm == 'K10':
        assert all(e['phase'] == 'close' and e['code'] in members[book.context['di'][e['day']]]
                   for e in ledger['entries'])
    if blocked:
        di, ci = book.context['di'], book.context['ci']
        denied = {(e['day'], e['code']) for e in blocked}
        assert not denied.intersection((t['entry'], t['code']) for t in ledger['trades'] if t['side'] > 0)
        for e in blocked:
            d, j = di[e['day']], ci[e['code']]
            assert book.context['days'][d - 1] == e['cutoff']
            assert cell(stages, book.full[1], d, j, e['code'] in members[d]) == rule
            assert mask is None or not mask[d, j]
    return row, ledger, measured, blocked


def source_pins():
    original = ex1.read(kn3.OUT / 'manifest-pooled.json')
    branches = (ROOT / 'fit_lists.py', ROOT / 'replay.py', ROOT / 'PREREG_CN.md',
                *(Path(module.__file__) for module in (build, fit, mainleg, models, pf0, pf0.si, diagnose)),
                Path(kn1.PreferenceOrders.point_at.__code__.co_filename),
                Path(admission_filter.__code__.co_filename),
                Path(mask_for.__code__.co_filename))
    assert all(Q.sha(path) == digest for path, digest in original['sources'].items())
    return dict(original['sources'], **{str(p.relative_to(Path.cwd())): Q.sha(p) for p in branches})


def load():
    kn3.ex5.resources(OUT)
    seals = {year: ex1.read(kn3.OUT / f'manifest-{year}.json') for year in YEARS}
    masks, engine = (seals[YEARS[0]][k] for k in ('masks', 'pinned_engine'))
    assert all(seal['masks'] == masks and seal['pinned_engine'] == engine for seal in seals.values())
    # Loading the pinned engine reads a Git blob before frozen_context locks subprocesses.
    execute = kn2.engines(engine)['T15n']
    context, stages = diagnose.frozen_context()
    Q.OUT = OUT
    config_path = ex1.OUT / 'results.json'
    prices_path = OUT.parent / 'orc1/results.json'
    config, prices = map(ex1.read, (config_path, prices_path))
    fits = ex1.read(OUT / 'fits.json')
    assert context['pins'] == config['pins'] == fits['pins']
    assert Q.sha(LISTS) == fits['watchlists_sha256']
    assert prices['cutoff'] == '2025-12-31' and len(context['snap']['legs']) == 28
    assert context['A']['close'].shape == (752, 3433)
    full = kn1.dk2.upstream.prepare(context, None, saved_bands=config['bands'])[:2]
    book = SimpleNamespace(context=context, theta=kn1.H.config(config['config']), frozen=ex1.frozen_rows(),
                           full=full, prices=prices['prices'])
    assert all(seal['pins'] == context['pins'] for seal in seals.values())
    sources = source_pins()
    for seal in seals.values():
        assert seal['inputs'][str(ARCHIVE)] == Q.sha(ARCHIVE)
    input_paths = [config_path, prices_path, LISTS, ARCHIVE, OUT / 'fits.json',
                   OUT.parent / 'dk2/results.json', OUT.parent / 'pf0/separability.json',
                   kn1.H.CACHE / 'manifest.json']
    for year in YEARS:
        input_paths.extend((kn3.OUT / f'manifest-{year}.json', kn3.OUT / f'accounts-{year}.jsonl',
                            kn3.OUT / f'ledgers-{year}.jsonl.gz', kn1.OUT / f'accounts-{year}.jsonl'))
    inputs = {str(p): Q.sha(p) for p in input_paths}
    seals = dict(inputs=inputs, sources=sources, masks=masks, pinned_engine=engine, pins=context['pins'],
                 periods={year: seal['period'] for year, seal in seals.items()})
    return book, stages, read_lists(context), fits['fits'], execute, seals


def masks(book, expected):
    for seed in SEEDS:
        mask = mask_for(book.context['A']['close'].shape, seed)
        digest = kn3.ex10.mask_digest(mask)
        assert digest == expected[str(seed)]
        yield seed, mask, digest


def select(book, stages, lists, fits, execute, seal):
    fingerprint = Q.digest(seal)
    rules = {}
    for year in YEARS:
        members = lists[year, year]
        grid, ignored, hashes = defaultdict(Counter), 0, {}
        for seed, mask, _ in masks(book, seal['masks']):
            _, ledger, _, _ = replay(book, stages, execute, 'U1', members, None, seed, mask, 'L2.8',
                                     fingerprint, tuple(seal['periods'][year]), year)
            ignored += count_train(grid, year, fits[year], ledger, book, stages, members)
            hashes[seed] = ledger['sha256']
            print('select', year, seed, 'peak RSS MiB', kn3.ex5.resources(OUT), flush=True)
        rule = select_cell(grid)
        rules[year] = dict(rule=rule, ignored=ignored, ledgers=hashes,
                           grid={'/'.join(map(str, key)): totals for key, totals in sorted(grid.items())})
        print('selected', year, rule, dict(grid[rule]) if rule else {}, flush=True)
    with (OUT / 'rules.json').open('x') as stream:
        write_row(stream, dict(rules=rules, seal=seal, fingerprint=fingerprint))


def accounts(path, arm):
    rows = {(r['leverage'], r['seed']): r for r in kn1.jsonl(path) if r['arm'] == arm}
    assert set(rows) == {(lev, seed) for lev in LEVELS for seed in SEEDS}
    return rows


def archived_t15n(year):
    rows = accounts(kn3.OUT / f'accounts-{year}.jsonl', 'T15n')
    for ledger in kn1.jsonl(kn3.OUT / f'ledgers-{year}.jsonl.gz', compressed=True):
        if ledger['arm'] != 'T15n':
            continue
        k = ledger['leverage'], ledger['seed']
        row = rows[k]
        assert Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
        assert dn.period_results(ledger['curve']) == row['periods']
        row['curve'] = ledger['curve']
    assert all('curve' in row for row in rows.values())
    return rows


def result(row, curve, measured, year, method, train, fingerprint, blocked=()):
    assert row['settings']['max_position'] == .30 and row['settings']['max_new_all'] == 6
    manifest = Manifest.from_dict(row['manifest'])
    if train == 'pooled' or train in YEARS and train >= year:
        label = 'PF1 pooled fit' if train == 'pooled' else f'{train} fit applied to {year}'
        manifest = replace(manifest, pool=dict(kind='hindsight', id=manifest.pool['id'] + '/' + label))
    return dict(arm=row['arm'], seed=row['seed'], leverage=row['leverage'], year=year, method=method,
                training_year=train, manifest=replace(manifest, tool='CY1', code=fingerprint).to_dict(),
                mask_sha256=row['mask_sha256'], ledger_sha256=row['ledger_sha256'],
                summary=kn1.summarize(row), curve=curve, blocked_intents=len(blocked),
                score=row['score'], annual=row['annual'], positions=row['max_holdings'],
                segments=row['segment_count'], attribution=measured['attribution'],
                cash_error=measured['cash_error'], concentration=measured['concentration'],
                timely=measured['timely'], timely_weight=measured['timely_weight'])


def evaluate(book, stages, lists, _fits, execute, seal, *, only_year=None):
    rules_path = OUT / 'rules.json'
    frozen = ex1.read(rules_path)
    assert frozen['seal'] == seal and frozen['fingerprint'] == Q.digest(seal)
    fingerprint = Q.digest(dict(seal=seal, rules=Q.sha(rules_path)))
    for year, train in (YEARS, YEARS[::-1]):
        if only_year is not None and year != only_year:
            continue
        period = tuple(seal['periods'][year])
        baseline = archived_t15n(year)
        dk2 = accounts(kn1.OUT / f'accounts-{year}.jsonl', 'DK2-a')
        rule = frozen['rules'][train]['rule']
        rule = tuple(rule) if rule is not None else None
        with ((OUT / f'accounts-{year}.jsonl').open('x') as stream,
              gzip.open(OUT / f'ledgers-{year}.jsonl.gz', 'xt', encoding='utf-8', compresslevel=3) as ledgers):
            for seed, mask, digest in masks(book, seal['masks']):
                for lev in LEVELS:
                    old = baseline[lev, seed]
                    assert old['mask_sha256'] == digest and tuple(old['manifest']['period']) == period
                    write_row(stream, result(old, old['curve'], old['measures'], year, 'cross', None, fingerprint))
                    arms = [('cross', 'DK2-a', None)]
                    arms += [('cross', arm, train) for arm in ARMS]
                    if rule is not None:
                        arms.append(('cross', 'G1', train))
                    arms.extend(('pooled', arm, 'pooled') for arm in ARMS)
                    for method, arm, training in arms:
                        members = lists[training, year] if training else None
                        row, ledger, measured, blocked = replay(book, stages, execute, arm, members,
                                                                rule, seed, mask, lev, fingerprint, period, year)
                        assert row['mask_sha256'] == digest
                        if arm == 'DK2-a':
                            archived = dk2[lev, seed]
                            assert all(row[k] == archived[k] for k in ('ledger_sha256', 'score', 'capital', 'periods'))
                        write_row(stream, result(row, ledger['curve'], measured, year, method,
                                                 training, fingerprint, blocked))
                        write_row(ledgers, dict(arm=arm, seed=seed, leverage=lev, method=method,
                                                trades=ledger['trades'], curve=ledger['curve'],
                                                sha256=ledger['sha256'], blocked=blocked))
                        print(year, method, arm, lev, seed, f"v4 {row['score']['score']:.4f}",
                              'peak RSS MiB', kn3.ex5.resources(OUT), flush=True)
        with (OUT / f'manifest-{year}.json').open('x') as stream:
            write_row(stream, dict(year=year, seal=seal, fingerprint=fingerprint, rules=Q.sha(rules_path),
                                   accounts=Q.sha(OUT / f'accounts-{year}.jsonl'),
                                   ledgers=Q.sha(OUT / f'ledgers-{year}.jsonl.gz')))


if __name__ == '__main__':
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    action, *args = sys.argv[1:]
    if action == 'select':
        assert not args
        select(*load())
    else:
        assert action == 'evaluate' and (not args or len(args) == 1 and args[0] in YEARS)
        evaluate(*load(), only_year=args[0] if args else None)
