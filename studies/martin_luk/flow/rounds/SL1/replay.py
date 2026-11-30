"""Keep the QO1 execution frozen and compare SL1 preference fits on sealed data."""
import gzip
from itertools import product
from pathlib import Path
from statistics import fmean
import sys
from time import perf_counter
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.CP1.run import check_period, guard_dates
from studies.martin_luk.flow.rounds.PFH1 import replay as pfh
from studies.trader_replication.contract import Manifest

from .build import OUT, PREREG, ROOT, WORK, disk, require_limits
from .fit import ARMS, BASE, CROSS, LEVELS, prepared, prior_liquidity
from .screen import screen

ea, qo, vr = pfh.ea, pfh.qo, pfh.vr
FAST = (0, 1, 2)
SEEDS = tuple(ea.SEEDS)
METRICS = {name: vr.METRICS[name] for name in qo.METRICS}
METRICS.update({name: (lambda r, k=name: r['attribution'][k]) for name in ('outside', 'inside', 'half_2025')})


def read_frozen():
    seal = ea.reading(qo.OUT/'manifest.json')
    assert tuple(seal['period']) == ea.PERIOD
    path = qo.OUT/vr.ACCOUNTS
    assert ea.Q.sha(path) == seal['outputs'][vr.ACCOUNTS]
    refs = {(r['leverage'], r['seed']): r for r in ea.read_rows(path)}
    assert set(refs) == set(product(LEVELS, SEEDS))
    for row in refs.values():
        assert tuple(row['manifest']['period']) == ea.PERIOD
    return refs, seal


def old_gate_tapes(rows):
    tapes = {}
    for tape in ea.read_rows(OUT.with_name('pfh1') / vr.LEDGERS):
        if tape['model'] == 'full':
            check_period(tape)
            level = tape['leverage']
            assert ea.Q.digest([tape['trades'], tape['curve']]) == rows['full', level]['ledger_sha256']
            tapes[level] = tape
            if set(tapes) == set(LEVELS):
                break
    assert set(tapes) == set(LEVELS)
    return tapes


def eligible_prior(turnover):
    nightly = np.zeros(turnover.shape, dtype=bool)
    for d in range(20, len(nightly)):
        nightly[d] = prior_liquidity(turnover, d)
    return nightly


def restricted(book, panel, floor):
    filtered, counts = {}, {}
    opening, high = panel['open'], panel['high']
    for d, old in book.items():
        filtered[d] = {j: channel for j, channel in old.items() if floor[d, j]}
        tickets = np.fromiter(filtered[d], dtype=np.intp)
        touched = ((opening[d, tickets] > 0) & np.isfinite(opening[d, tickets])
                   & (high[d, tickets] > high[d-1, tickets]))
        counts[d] = dict(a=int(touched.sum()), b=0)
    return filtered, counts


def checked_settings(row, ref, arm, fold, seed):
    candidate, base = (Manifest.from_dict(r['manifest']) for r in (row, ref))
    assert candidate.seeds == base.seeds == (seed,)
    assert candidate.timing == base.timing and not candidate.timing.problems()
    assert candidate.pool == base.pool and candidate.data == base.data
    assert candidate.hints == base.hints == {'tickets': False, 'dates': False}
    assert candidate.ledger == base.ledger and candidate.costs == base.costs
    assert (candidate.period == base.period) == (fold == 'pooled')
    native = candidate.to_dict()
    native['tool'] = 'SL1'
    if arm == 'S-c':
        native['pool']['id'] += ' with prior 20-session turnover >= USD 50M'
    row['manifest'] = native


def quick_pass(candidate, reference):
    a = fmean(row['summary']['v4'] for row in candidate)
    b = fmean(row['summary']['v4'] for row in reference)
    x = fmean(row['attribution']['outside'] for row in candidate)
    y = fmean(row['attribution']['outside'] for row in reference)
    return dict(pass_=a >= b and x > y, candidate=a, reference=b, outside=x, outside_reference=y)


def save_json(name, payload):
    disk()
    with (OUT/name).open('x', encoding='utf-8') as stream:
        ea.dn.write_row(stream, payload)


def main(which):
    require_limits()
    refs, seal = read_frozen()
    historical = {(r['model'], r['leverage']): r for r in ea.read_rows(OUT.with_name('pfh1') / vr.ACCOUNTS)}
    fit_names = ('pooled',) if which == 'pooled' else tuple(CROSS) + ('reverse-warm',)
    fit_records = {key: ea.reading(OUT/f'fit-{key}.json') for key in fit_names}
    context, stages, panel, features, flags, original, below = prepared()
    assert context['pins'] == seal['pins'] == original['pins']
    assert all(f['pins'] == context['pins'] and f['ledger_sha'] == context['ledger_sha'] for f in fit_records.values())
    _, _, (pending, counts) = vr.base.supply(context, stages, panel, features, original)
    floor = eligible_prior(panel['turnover'])
    masked, masked_counts = restricted(pending, panel, floor)
    books = {arm: masked if arm == 'S-c' else pending for arm in (BASE, *ARMS)}
    supplies = {arm: masked_counts if arm == 'S-c' else counts for arm in books}
    ad1_path = OUT.with_name('ad1') / 'logits.npy'
    assert np.load(ad1_path, mmap_mode='r', allow_pickle=False).shape == (2, *panel['close'].shape)
    archived = ea.Preferences(context)
    fits_paths = [OUT/f'fit-{key}.json' for key in fit_names]
    sources = (PREREG, *sorted(ROOT.glob('*.py')), *fits_paths, Path(pfh.__file__), Path(qo.__file__),
               Path(vr.__file__), Path(qo.prior.__file__), Path(ea.mask_for.__code__.co_filename),
               qo.OUT/'manifest.json')
    hashes = {str(path): ea.Q.sha(path) for path in sources}
    fingerprint = ea.Q.digest(hashes)
    ea.SALE_REASONS |= vr.e21.SALE_REASONS | {vr.e20.WEAK}
    engine = qo.replay_engine()
    roster = pfh.year_rosters(context['snap']['legs'], context['rows'], context['ci'])
    outcomes = {}
    counts_run = 0
    pair_count = 0

    with ((OUT/f'accounts-{which}.jsonl').open('x', encoding='utf-8') as accounts,
          gzip.open(OUT/f'ledgers-{which}.jsonl.gz', 'xt', encoding='utf-8', compresslevel=3) as ledgers,
          (OUT/f'pairs-{which}.jsonl').open('x', encoding='utf-8') as pairs):
        for name in fit_names:
            fold = 'pooled' if name == 'pooled' else ('2025' if name == 'forward' else '2024')
            sessions = [d for d in pending if fold in ('pooled', context['days'][d][:4])]
            legs = [g for g in context['snap']['legs'] if name == 'pooled' or g['first_date'][:4] == fold]
            logits = {arm: np.load(WORK/f'scores-{name}'/f'{arm}.npy', mmap_mode='r', allow_pickle=False)
                      for arm in books}
            assert all(grid.shape == panel['close'].shape for grid in logits.values())
            if name != 'reverse':
                for d in sessions:
                    np.testing.assert_array_equal(logits[BASE][d], archived.values[int(name != 'pooled'), d])
            cuts = {arm: row['cut'] for arm, row in fit_records[name]['arms'].items()}
            account_rows = {}
            upstream = {}
            fast_gate = {}

            def account(arm, level, seed, mask):
                nonlocal counts_run, pair_count
                ref = refs[level, seed]
                assert ea.mask_digest(mask) == original['masks'][str(seed)] == ref['mask_sha256']
                with patch.object(pfh, 'SEED', seed):
                    row, tape = pfh.replay(engine, ref, fold, level, context, panel, features, flags,
                                           books[arm], supplies[arm], logits[arm], mask, below, fingerprint)
                checked_settings(row, ref, arm, fold, seed)
                if arm == BASE and name == 'pooled' and level == 'L2.8':
                    assert row['ledger_sha256'] == ref['ledger_sha256']
                historical_model = ('full' if arm == BASE and name == 'pooled' else name if arm == BASE
                                    else 'omit-volatility' if arm == 'S-a' and name == 'pooled' else None)
                if historical_model is not None and seed == 0:
                    assert row['ledger_sha256'] == historical[historical_model, level]['ledger_sha256']
                dates = tape['curve']['days']
                guard_dates(dates)
                for rule in tape['gate']:
                    assert context['di'][rule['cutoff']] + 1 == context['di'][rule['day']]
                for t in tape['trades']:
                    guard_dates((t['signal_day'], t['entry'], t['exit']))
                    if arm == 'S-c':
                        assert floor[context['di'][t['entry']], context['ci'][t['code']]]
                row.update(model=arm, experiment=name, taste=qo.e19.taste(tape, features, context))
                tape.update(model=arm, experiment=name)
                account_rows[arm, level, seed] = row
                if name == 'pooled':
                    if arm != BASE:
                        measurements = vr.e21.compare_rows(row, account_rows[BASE, level, seed], METRICS)
                        ea.dn.write_row(pairs, dict(model=arm, leverage=level, seed=seed, metrics=measurements))
                        pair_count += 1
                else:
                    train = '2024' if name == 'forward' else '2025'
                    upstream[arm]['levels'][level] = pfh.scope(tape, panel, context, legs, roster[train])
                ea.dn.write_row(accounts, row)
                ea.dn.write_row(ledgers, tape)
                counts_run += 1
                print(name, arm, level, seed, row['summary']['v4'], 'RSS', pfh.rss(), flush=True)

            def seed_grid(arms, seeds):
                for seed in seeds:
                    mask = ea.mask_for(panel['close'].shape, seed)
                    for arm, level in product(arms, LEVELS):
                        account(arm, level, seed, mask)

            if name == 'pooled':
                started = perf_counter()
                preflight = screen(logits, cuts, books, context, floor, old_gate_tapes(historical))
                preflight['seconds'] = perf_counter() - started
                assert preflight['seconds'] < 30, preflight['seconds']
                save_json('preflight.json', preflight)
                passed = [arm for arm in ARMS if preflight['arms'][arm]['pass']]
                print('Gate', preflight['seconds'], passed, flush=True)
                seed_grid((BASE, *passed), FAST)
                for arm in passed:
                    fast_gate[arm] = {}
                    for level in LEVELS:
                        candidate, reference = ([account_rows[k, level, s] for s in FAST] for k in (arm, BASE))
                        fast_gate[arm][level] = quick_pass(candidate, reference)
                extended = [arm for arm in passed if all(v['pass_'] for v in fast_gate[arm].values())]
                print('Quick track', fast_gate, 'extended', extended, flush=True)
                if extended:
                    seed_grid((BASE, *extended), tuple(s for s in SEEDS if s not in FAST))
                outcomes[name] = dict(fast=fast_gate, extended=extended)
            else:
                for arm in books:
                    listed = pfh.upstream(logits[arm], cuts[arm], sessions, legs, context, panel, books[arm])
                    upstream[arm] = dict(upstream=listed, levels={})
                seed_grid(tuple(books), (0,))
                outcomes[name] = upstream
            del logits
            disk()
    save_json(f'replay-{which}.json', dict(outcomes=outcomes, rosters={k: sorted(v) for k, v in roster.items()},
                                           sources=hashes, accounts=counts_run, pairs=pair_count,
                                           rss_mib=pfh.rss()))


if __name__ == '__main__':
    mode, = sys.argv[1:]
    assert mode in ('pooled', 'cross')
    main(mode)
