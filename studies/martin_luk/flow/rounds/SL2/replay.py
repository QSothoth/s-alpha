"""Replay the fast track and the two ordinary year folds under identical funding rules."""
from collections import Counter, defaultdict
import gzip
from itertools import product
from pathlib import Path
import sys
from time import perf_counter
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.CP1.run import guard_dates
from studies.martin_luk.flow.rounds.KF1 import engine as kf
from studies.martin_luk.flow.rounds.KF1 import run as kf_run
from studies.martin_luk.flow.rounds.SL1 import fit as sl1_fit
from studies.martin_luk.flow.rounds.SL1 import replay as sl1
from studies.martin_luk.flow.rounds.SL1.screen import list_snapshot, windows

from .fit import BASE, FA, FOLDS, MODELS, SA, SB, SC, check_coefficients
from .runtime import OUT, PREREG, ROOT, WORK, require_limits, sl1_paths

pfh, qo, vr, ea = sl1.pfh, sl1.qo, sl1.vr, sl1.ea
LEVELS, FAST = sl1.LEVELS, sl1.FAST
ARMS = (SB, SC, FA)
LEVEL_METRICS = dict(sl1.METRICS, **{key: vr.METRICS[key] for key in ('mean_win', 'payoff', 'winner_peak')})
LEVEL_METRICS.update({key: (lambda row, k=key: row['trade_stats'][k]) for key in ('win_rate', 'mean_loss')})
LEVEL_METRICS.update({key: (lambda row, k=key: row['coverage'][k]) for key in ('entry', 'held', 'early_entry')})
LEVEL_METRICS['finance'] = lambda row: row['attribution']['finance']
CROSS_METRICS = {k: LEVEL_METRICS[k] for k in ('v4', 'drawdown', 'early_entry')}


def write(name, data):
    with (OUT / name).open('x', encoding='utf-8') as stream:
        ea.dn.write_row(stream, data)


def screen(universe, logits, cuts, books, context, panel, floor, sessions, legs):
    results = {}
    for arm in universe:
        book = {d: books[arm][d] for d in sessions}
        grid, cut = logits[arm], cuts[arm]
        listing = list_snapshot(grid, cut, book, context['codes'])
        overview = pfh.upstream(grid, cut, sessions, legs, context, panel, book)
        details = windows(legs, context['days'], context['ci'], listing, book, floor)
        for key, detail in details.items():
            detail['touch4'] = overview['cases'][key]['touch4']
        results[arm] = dict(width=overview['width'], cases=details, n=len(legs),
                            **{key: sum(bool(v[key]) for v in details.values())
                               for key in ('listed', 'pending', 'top4', 'touch4')})
    assert results[FA] == results[SA]
    for result in results.values():
        result['pass'] = 2 * result['top4'] >= results[BASE]['top4']
    return results


def fa_engine():
    simulate, run_case, providers = kf.replay_engine('F-a', {}, False)
    plans = []
    last = []

    def observed(*args, **kwargs):
        row, tape = run_case(*args, **kwargs)
        provider = providers.pop()
        plans.append(provider.plans)
        last.append(provider)
        return row, tape

    return (simulate, observed, plans), last


def fa_counts(row, tape, provider, active_days, panel, features, context):
    audit_row = dict(row, variant='F-a', path=vr.MAIN,
                     defensive_days={context['days'][d] for d in active_days})
    audited = kf_run.verify_entries(tape, audit_row, provider, panel, features, context)
    counters = Counter(cuw_executed=0, weak_added=0, weak_avoided=0, entry_proof_add=0)
    counters.update(audited)
    for trade in tape['trades']:
        d, j = context['di'][trade['entry']], context['ci'][trade['code']]
        close, location, fill = float(panel['close'][d, j]), features.cloc[d, j], trade['fill']
        base = vr.e20.weak_exit('C-50', location, close, fill)
        new = vr.e20.weak_exit('C-uw', location, close, fill)
        weak = trade['why'] == vr.e20.WEAK
        counters['cuw_executed'] += weak
        counters['weak_added'] += new and not base and weak
        counters['weak_avoided'] += base and not new
        if weak:
            exit_event = trade['executions'][-1]
            assert context['di'][exit_event['time']] == d + 1 and exit_event['signal_day'] == trade['entry']
    return dict(counters)


def cases(tape, legs, days, di):
    opens = defaultdict(list)
    for trade in tape['trades']:
        opens[trade['code']].append(di[trade['entry']])
    out = {}
    for g in legs:
        entries = [d for d in opens[g['code']] if g['first'] <= d <= g['peak']]
        out[g['key']] = dict(first=days[min(entries)] if entries else None,
                             timely=any(d in pfh.timely(g) for d in entries))
    return out


def archive_pooled():
    rows = {(r['model'], r['leverage'], r['seed']): r for r in
            ea.read_rows(OUT.with_name('sl1') / 'accounts-pooled.jsonl')}
    assert set(rows) == set(product((BASE, SA), LEVELS, FAST))
    for row in rows.values():
        assert tuple(row['manifest']['period']) == ea.PERIOD
    return rows


def replay(name):
    require_limits()
    pooled = name == 'pooled'
    ref, seal = sl1.read_frozen()
    saved = archive_pooled() if pooled else {}
    record = ea.reading(OUT / f'fit-{name}.json')
    assert record['period'] == list(ea.PERIOD)
    assert record['training'] == list(FOLDS[name])
    assert check_coefficients(record['arms']) == record['effective']
    with sl1_paths(sl1_fit, require_limits=require_limits):
        context, stages, panel, features, flags, original, below = sl1_fit.prepared()
    assert record['pins'] == context['pins'] == seal['pins'] == original['pins']
    assert record['ledger_sha'] == context['ledger_sha']
    guard_dates(context['days'], '2023-01-01')

    _, _, (pending, counts) = vr.base.supply(context, stages, panel, features, original)
    floor = sl1.eligible_prior(panel['turnover'])
    restricted, restricted_counts = sl1.restricted(pending, panel, floor)
    universe = (BASE, SA, *ARMS)
    books = {arm: restricted if arm == SC else pending for arm in universe}
    supplies = {arm: restricted_counts if arm == SC else counts for arm in universe}
    fold = 'pooled' if pooled else ('2025' if name == 'forward' else '2024')
    sessions = [d for d in pending if pooled or context['days'][d][:4] == fold]
    legs = [g for g in context['snap']['legs'] if pooled or g['first_date'][:4] == fold]
    assert len(legs) == {'pooled': 28, '2025': 19, '2024': 9}[fold]
    logits = {arm: np.load(WORK / f'scores-{name}' / f'{arm}.npy', mmap_mode='r', allow_pickle=False)
              for arm in MODELS}
    logits[FA] = logits[SA]
    cuts = {arm: r['cut'] for arm, r in record['arms'].items()}
    cuts[FA] = cuts[SA]
    archived_scores = ea.Preferences(context)
    assert all(grid.shape == panel['close'].shape for grid in logits.values())
    for d in sessions:
        np.testing.assert_array_equal(logits[BASE][d], archived_scores.values[int(not pooled), d])
    del archived_scores

    ea.SALE_REASONS |= vr.e21.SALE_REASONS | {vr.e20.WEAK}
    engine, (proof_engine, providers) = qo.replay_engine(), fa_engine()
    proof_price_audit = qo.adapt(qo.e19.audit_prices, [
        ("assert event['time'] == ea.PERIOD[1]", "assert event['time'] == ledger['curve']['days'][-1]"),
        ("assert d < di[event['proof_day']] < k", "assert d <= di[event['proof_day']] == k - 1"),
    ])
    sources = (PREREG, *sorted(ROOT.glob('*.py')), OUT / f'fit-{name}.json',
               *(Path(m.__file__) for m in (kf, kf_run, sl1, sl1_fit, pfh, qo, vr, qo.prior)))
    if pooled:
        sources += (OUT.with_name('sl1') / 'accounts-pooled.jsonl',)
    hashes = {str(p): ea.Q.sha(p) for p in sources}
    fingerprint = ea.Q.digest([hashes, record['index_hashes'], record['pins']])
    started = perf_counter()
    preflight = screen(universe, logits, cuts, books, context, panel, floor, sessions, legs)
    seconds = perf_counter() - started
    if pooled:
        assert preflight[BASE]['top4'] == preflight[SA]['top4'] == 18
    passed = [arm for arm in ARMS if not pooled or preflight[arm]['pass']]
    print(f'{name} static preflight {seconds:.2f}s',
          {a: preflight[a]['top4'] for a in universe}, 'replay', passed, flush=True)

    policy_type = vr.e20.Policy

    def account(arm, level, seed, mask):
        reference = ref[level, seed]
        assert ea.mask_digest(mask) == original['masks'][str(seed)] == reference['mask_sha256']
        execution = 'C-uw' if arm == FA else 'C-50'
        price_audit = proof_price_audit if arm == FA else pfh.audit_prices
        policies = []

        def policy(*args):
            instance = policy_type(*args)
            policies.append(instance)
            return instance

        with (patch.multiple(pfh, SEED=seed, EXECUTION=execution, audit_prices=price_audit),
              patch.object(vr.e20, 'Policy', policy)):
            row, tape = pfh.replay(proof_engine if arm == FA else engine, reference, fold, level,
                                   context, panel, features, flags, books[arm], supplies[arm],
                                   logits[arm], mask, below, fingerprint)
        active, = policies
        sl1.checked_settings(row, reference, arm, fold, seed)
        row['manifest']['tool'] = 'SL2'
        if saved and arm == BASE:
            assert row['ledger_sha256'] == saved[BASE, level, seed]['ledger_sha256']
        for day in tape['gate']:
            assert context['di'][day['cutoff']] + 1 == context['di'][day['day']]
        for trade in tape['trades']:
            guard_dates((trade['signal_day'], trade['entry'], trade['exit']))
            assert trade['signal_day'] == trade['entry']  # The order was fixed the previous night.
            if arm == SC:
                assert floor[context['di'][trade['entry']], context['ci'][trade['code']]]
            for event in trade['executions']:
                guard_dates([event[k] for k in ('time', 'signal_day', 'proof_day') if event.get(k)])
        assert row['timing']['unknown'] == 0
        row.update(model=arm, experiment=name, taste=qo.e19.taste(tape, features, context),
                   segments=cases(tape, legs, context['days'], context['di']))
        tape.update(model=arm, experiment=name)
        if arm == FA:
            row['fa'] = fa_counts(row, tape, providers.pop(), active.active_days, panel, features, context)
        if not pooled:
            row['year_scope'] = pfh.scope(tape, panel, context, legs, set())['all']
        print(name, arm, level, seed, f'{row["summary"]["v4"]:.2f}', row.get('fa', ''), flush=True)
        return row, tape

    # Reuse these real seed-zero round trips after establishing both mechanisms are active.
    primed = {}
    if pooled and FA in passed:
        mask = ea.mask_for(panel['close'].shape, 0)
        for level in LEVELS:
            row, tape = primed[level] = account(FA, level, 0, mask)
            effects = row['fa']
            assert all(effects[k] > 0 for k in ('weak_added', 'weak_avoided', 'entry_proof_add')), effects
            print(f'F-a activation {level}: {effects}', flush=True)

    summaries, pairs_count = {}, 0
    tails = defaultdict(lambda: defaultdict(list))
    with ((OUT / f'accounts-{name}.jsonl').open('x', encoding='utf-8') as accounts,
          gzip.open(OUT / f'ledgers-{name}.jsonl.gz', 'xt', encoding='utf-8', compresslevel=3) as ledgers,
          (OUT / f'pairs-{name}.jsonl').open('x', encoding='utf-8') as pairs):
        def store_pair(candidate, reference, row, base):
            nonlocal pairs_count
            metrics = vr.e21.compare_rows(row, base, LEVEL_METRICS if pooled else CROSS_METRICS)
            assert all(m['kind'] == 'diagnostic' and m['delta'] is None
                       and len(m['reasons']) == 2 for m in metrics.values())
            ea.dn.write_row(pairs, dict(model=candidate, reference=reference, seed=row['seed'],
                                        leverage=row['leverage'], metrics=metrics))
            pairs_count += 1

        for seed in FAST if pooled else (0,):
            mask = ea.mask_for(panel['close'].shape, seed)
            for level in LEVELS:
                for arm in ((BASE, *passed) if pooled else (BASE, SA, *passed)):
                    result = primed.pop(level, None) if arm == FA and seed == 0 else None
                    row, tape = result if result is not None else account(arm, level, seed, mask)
                    summaries[arm, level, seed] = row
                    ea.dn.write_row(accounts, row)
                    ea.dn.write_row(ledgers, tape)
                    if pooled:
                        groups = kf_run.tail_losses(tape, panel, context, row['settings']['buy_cost'],
                                                    row['settings']['sell_cost'])
                        for key, values in groups.items():
                            tails[f'{arm}/{level}'][key].extend(values)
                        if arm == BASE:
                            store_pair(SA, BASE, saved[SA, level, seed], row)
                        else:
                            store_pair(arm, BASE, row, summaries[BASE, level, seed])
                            if arm == FA:
                                store_pair(FA, SA, row, saved[SA, level, seed])
                    elif arm != BASE:
                        store_pair(arm, BASE, row, summaries[BASE, level, seed])
    if tails:
        write('tails.json', {arm: {key: kf_run.percentile(vals) for key, vals in group.items()}
                             for arm, group in tails.items()})
    write(f'preflight-{name}.json', dict(arms=preflight, seconds=seconds, segments=legs, evaluated=passed))
    write(f'replay-{name}.json', dict(accounts=len(summaries), pairs=pairs_count, hashes=hashes,
                                     period=[context['days'][sessions[0]], context['days'][sessions[-1]]],
                                     rss_mib=pfh.rss(), timing_unknown=sum(r['timing']['unknown'] for r in summaries.values())))


if __name__ == '__main__':
    replay(*sys.argv[1:])
