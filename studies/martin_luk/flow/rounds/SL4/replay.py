"""Run the frozen QO1 account with SL4 scores and match seeds exactly."""
from collections import defaultdict
import gzip
from itertools import product
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.CP1.run import guard_dates
from studies.martin_luk.flow.rounds.SL2 import replay as sl2

from .cache import CACHE, OUT, PREREG, ROOT, WORK, read_json, require_limits, round_paths, sha, write_json
from .fit import BASE, CANDIDATES, FLOORED, FOLDS, POOL_REF, SA, check_coefficients, models

pfh, qo, vr, ea = sl2.pfh, sl2.qo, sl2.vr, sl2.ea
LEVELS, FAST = sl2.LEVELS, sl2.FAST
STATS = ('listed', 'pending', 'top4', 'touch4')
TEST_YEAR = {'forward': '2025', 'reverse-warm': '2024'}
PAIR_METRICS = {**sl2.LEVEL_METRICS, 'top3_overlap': lambda row: sum(w['known_leg'] for w in row['taste'])}


def screen(fold, scores, cuts, sessions, legs, context, panel, books, floor):
    started = perf_counter()
    arms = {}
    session_set = set(sessions)
    for model, grid in scores.items():
        row = pfh.upstream(grid, cuts[model], sessions, legs, context, panel, books[model])
        for leg in legs:
            j = context['ci'][leg['code']]
            row['cases'][leg['key']]['floor50_days'] = sum(
                int(floor[d, j]) for d in pfh.timely(leg) if d in session_set)
        row.update(n=len(legs), **{key: sum(bool(r[key]) for r in row['cases'].values()) for key in STATS})
        arms[model] = row
    references = POOL_REF if fold == 'pooled' else dict.fromkeys(LEVELS, BASE)
    passed = {}
    for level, ref in references.items():
        passed[level] = [a for a in CANDIDATES if fold != 'pooled' or 2 * arms[a]['top4'] >= arms[ref]['top4']]
    return dict(arms=arms, passed=passed, segments=legs, seconds=perf_counter() - started)


def pairing(fold, row, base):
    metrics = PAIR_METRICS if fold == 'pooled' else sl2.CROSS_METRICS
    assert (row['leverage'], row['seed'], row['mask_sha256']) == (
        base['leverage'], base['seed'], base['mask_sha256'])
    assert ea.Q.digest(row['settings']) == ea.Q.digest(base['settings'])
    assert row['manifest']['period'] == base['manifest']['period']
    measured = vr.e21.compare_rows(row, base, metrics)
    assert all(m['kind'] == 'diagnostic' and m['delta'] is None
               and len(m['reasons']) == 2 and all('hindsight' in reason for reason in m['reasons'])
               for m in measured.values())
    return dict(model=row['model'], reference=base['model'], leverage=row['leverage'], seed=row['seed'],
                metrics=measured)


def assert_selection(row, tape):
    dates = tape['curve']['days']
    guard_dates(dates)
    assert dates == sorted(set(dates))
    assert (dates[0], dates[-1]) == tuple(row['manifest']['period'])
    assert row['timing']['unknown'] == 0
    for snapshot in tape['gate']:
        guard_dates([snapshot['cutoff'], snapshot['day']], '2023-01-01')
        assert snapshot['cutoff'] < snapshot['day']
    for trade in tape['trades']:
        guard_dates((trade['signal_day'], trade['entry'], trade['exit']))
        assert trade['signal_day'] == trade['entry']
        for event in trade['executions']:
            guard_dates(event[k] for k in ('time', 'signal_day', 'proof_day') if event.get(k))
    assert ea.Q.digest([tape['trades'], tape['curve']]) == tape['sha256'] == row['ledger_sha256']


def replay(fold):
    require_limits()
    is_pooled = fold == 'pooled'
    eval_year = 'pooled' if is_pooled else TEST_YEAR[fold]
    fit_path = OUT / f'fit-{fold}.json'
    fit = read_json(fit_path)
    assert fit['training'] == list(FOLDS[fold]) and fit['period'] == list(ea.PERIOD)
    assert fit['cache_manifest_sha256'] == sha(CACHE / 'MANIFEST.json')
    check_coefficients(fit['arms'])
    refs, seal = sl2.sl1.read_frozen()
    with round_paths(sl2.sl1_fit, require_limits=require_limits):
        context, stages, panel, features, flags, original, below = sl2.sl1_fit.prepared()
    assert fit['pins'] == context['pins'] == seal['pins'] == original['pins']
    assert fit['ledger_sha'] == context['ledger_sha']
    days, di, ci = (context[k] for k in ('days', 'di', 'ci'))
    guard_dates(days, '2023-01-01')
    _, _, (pending, counts) = vr.base.supply(context, stages, panel, features, original)
    floor = sl2.sl1.eligible_prior(panel['turnover'])
    restricted, restricted_counts = sl2.sl1.restricted(pending, panel, floor)
    order = models(fold)
    books = {model: restricted if model in FLOORED else pending for model in order}
    supplies = {model: restricted_counts if model in FLOORED else counts for model in order}
    sessions = tuple(d for d in pending if is_pooled or days[d][:4] == eval_year)
    legs = [g for g in context['snap']['legs'] if is_pooled or g['first_date'][:4] == eval_year]
    assert len(legs) == {'pooled': 28, '2025': 19, '2024': 9}[eval_year]
    scores = {a: np.load(WORK / f'scores-{fold}' / f'{a}.npy', mmap_mode='r', allow_pickle=False)
              for a in order}
    assert all(grid.shape == panel['close'].shape for grid in scores.values())
    archived_scores = ea.Preferences(context)
    for d in sessions:
        np.testing.assert_array_equal(scores[BASE][d], archived_scores.values[int(not is_pooled), d])
    del archived_scores

    archive = OUT.with_name('sl2') / f'accounts-{fold}.jsonl'
    archived = {(r['model'], r['leverage'], r['seed']): r for r in ea.read_rows(archive)}
    legacy = ()
    if is_pooled:
        archived.update({key: row for key, row in sl2.archive_pooled().items() if key[0] == SA})
        legacy = (OUT.with_name('sl1') / 'accounts-pooled.jsonl',)
    files = (PREREG, ROOT / 'fit.py', Path(__file__), fit_path, CACHE / 'MANIFEST.json', archive,
             *legacy, qo.OUT / 'manifest.json', *(Path(m.__file__) for m in (sl2, pfh, qo, qo.prior, vr, ea)))
    hashes = {str(path): sha(path) for path in files}
    fingerprint = ea.Q.digest([hashes, fit['index_hashes'], fit['pins']])
    cuts = {a: fit['arms'][a]['cut'] for a in order}
    preflight = screen(fold, scores, cuts, sessions, legs, context, panel, books, floor)
    removed = sum(len(pending[d]) - len(restricted[d]) for d in sessions)
    assert removed > 0
    preflight['floor_removed_tickets'] = removed
    if is_pooled:
        assert preflight['arms'][BASE]['top4'] == preflight['arms'][SA]['top4'] == 18
    print(f'{fold} preflight {preflight["seconds"]:.2f}s',
          {a: r['top4'] for a, r in preflight['arms'].items()},
          'passed', preflight['passed'], '50M tickets removed', removed, flush=True)

    ea.SALE_REASONS |= vr.e21.SALE_REASONS | {vr.e20.WEAK}
    engine = qo.replay_engine()
    rows = {}
    tails = defaultdict(lambda: defaultdict(list))
    pair_count = 0
    outputs = (f'accounts-{fold}.jsonl', f'ledgers-{fold}.jsonl.gz', f'pairs-{fold}.jsonl',
               f'preflight-{fold}.json', f'replay-{fold}.json')
    with TemporaryDirectory(dir=OUT) as temporary:
        folder = Path(temporary)
        with ((folder / outputs[0]).open('x', encoding='utf-8') as accounts,
              gzip.open(folder / outputs[1], 'wt', encoding='utf-8', compresslevel=3) as ledgers,
              (folder / outputs[2]).open('x', encoding='utf-8') as pairs):
            for seed in FAST if is_pooled else (0,):
                mask = ea.mask_for(panel['close'].shape, seed)
                for level in LEVELS:
                    reference = refs[level, seed]
                    assert ea.mask_digest(mask) == original['masks'][str(seed)] == reference['mask_sha256']
                    active = (BASE, SA, *preflight['passed'][level]) if is_pooled else order
                    for model in active:
                        with patch.multiple(pfh, SEED=seed, EXECUTION='C-50'):
                            row, tape = pfh.replay(engine, reference, eval_year, level, context, panel,
                                                   features, flags, books[model], supplies[model],
                                                   scores[model], mask, below, fingerprint)
                        sl2.sl1.checked_settings(row, reference, model, eval_year, seed)
                        row['manifest']['tool'] = 'SL4'
                        key = (model, level, seed)
                        if model not in CANDIDATES:
                            assert row['ledger_sha256'] == archived[key]['ledger_sha256'], (fold, key)
                            assert row['summary'] == archived[key]['summary'], (fold, key)
                        if is_pooled and model == BASE and level == 'L2.8':
                            assert row['ledger_sha256'] == reference['ledger_sha256']
                        assert_selection(row, tape)
                        assert tape['curve']['days'] == [days[d] for d in sessions]
                        for item in tape['gate']:
                            assert di[item['cutoff']] + 1 == di[item['day']]
                        if model in FLOORED:
                            assert all(floor[di[t['entry']], ci[t['code']]] for t in tape['trades'])
                        row.update(model=model, experiment=fold, taste=qo.e19.taste(tape, features, context),
                                   segments=sl2.cases(tape, legs, days, di),
                                   eligibility_floor=50_000_000 if model in FLOORED else None)
                        tape.update(model=model, experiment=fold)
                        if is_pooled:
                            risk = sl2.kf_run.tail_losses(tape, panel, context, row['settings']['buy_cost'],
                                                         row['settings']['sell_cost'])
                            for name, values in risk.items():
                                tails[f'{model}/{level}'][name].extend(values)
                        else:
                            row['year_scope'] = pfh.scope(tape, panel, context, legs, set())['all']
                        rows[key] = row
                        ea.dn.write_row(accounts, row)
                        ea.dn.write_row(ledgers, tape)
                        ref = POOL_REF[level] if is_pooled else BASE
                        if (is_pooled and model in CANDIDATES) or (not is_pooled and model != BASE):
                            ea.dn.write_row(pairs, pairing(fold, row, rows[ref, level, seed]))
                            pair_count += 1
                        print(f'{fold} {model} {level} {seed} v4={row["summary"]["v4"]:.2f}', flush=True)
        write_json(folder / outputs[3], preflight)
        write_json(folder / outputs[4], dict(accounts=len(rows), pairs=pair_count, hashes=hashes,
                   outputs={name: sha(folder / name) for name in outputs[:-1]},
                   period=[days[sessions[0]], days[sessions[-1]]], rss_mib=pfh.rss(),
                   timing_unknown=sum(r['timing']['unknown'] for r in rows.values()),
                   tails={key: {name: sl2.kf_run.percentile(v) for name, v in risk.items()}
                          for key, risk in tails.items()}))
        for name in outputs:
            (folder / name).replace(OUT / name)


if __name__ == '__main__':
    replay(*sys.argv[1:])
