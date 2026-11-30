"""Run the KF1 selection-only gate, paired accounts, and execution references."""
from collections import Counter, defaultdict
from dataclasses import replace
import gzip
from itertools import product
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.E2E19.report import trade_days
from studies.martin_luk.flow.rounds.RG1.run import archive, require_limits
from studies.trader_replication.contract import profile
from studies.trader_replication.contract.manifest import mismatches

from .engine import BASE, ENTRY, PROOF, ep_terms, qo, vr, ea, replay_engine
from .screen import screen, tail_losses, weak_variant

e19 = qo.e19
OUT = qo.OUT.with_name('kf1')
ROOT = Path(__file__).resolve().parent
LEVELS, SEEDS, PERIOD = ea.LEVELS, qo.SEEDS, qo.PERIOD
ACCOUNTS, LEDGERS, PAIRS = vr.OUTPUTS
METRICS = {k: vr.METRICS[k] for k in (*qo.METRICS, 'mean_win', 'payoff', 'winner_peak', 'holding')}
METRICS.update(inside=lambda r: r['attribution']['inside'], outside=lambda r: r['attribution']['outside'])
OUTPUTS = (ACCOUNTS, LEDGERS, PAIRS, 'preflight.json', 'tails.json', 'top_trades.json')


def percentile(losses):
    return dict(n=len(losses), **dict(zip(('p95', 'p99', 'max'), map(float, np.percentile(losses, [95, 99, 100])),
                                         strict=True)))


def verify_entries(ledger, row, provider, panel, features, context):
    di, ci = context['di'], context['ci']
    variants = row['variant']
    stats = Counter()
    filled = defaultdict(int)
    phases = {(e['day'], e['code']): e['phase'] for e in ledger['entries']}
    for trade in ledger['trades']:
        d, j = di[trade['entry']], ci[trade['code']]
        first = trade['executions'][0]
        plan = provider.plans[d]
        assert first['shares']*first['price'] <= plan['orders'][j] + 1e-10*plan['equity']
        phase = 'open' if trade['channel'] == 'B' or panel['open'][d, j] > panel['high'][d-1, j] else 'intraday'
        assert phases[trade['entry'], trade['code']] == phase
        assert trade['channel'] == 'A' or variants in ENTRY
        stats.update({'trades': 1, trade['channel']: 1, phase: 1})
        filled[d] += 1
        weak = vr.e20.weak_exit(weak_variant(variants, row['leverage']),
                                features.cloc[d, j], float(panel['close'][d, j]), trade['fill'])
        if trade['why'] == vr.ENTRY_STOP:
            assert row['path'] == vr.STRESS
            stats['entry_stops'] += 1
        elif trade['why'] not in ('end', 'margin_call'):
            assert (trade['why'] == qo.prior.WEAK_EXIT) == weak
        for event in trade['executions']:
            k, action = di[event['time']], event['action']
            if action != 'end':
                assert 0 < panel['low'][k, j] <= event['price'] <= panel['high'][k, j], (trade, event)
            if action == 'add' and event['proof_day'] == trade['entry']:
                assert variants in PROOF and k == d+1
                assert event['stop'] == float(panel['low'][d, j])
                assert trade['entry'] not in row['defensive_days']
                stats['entry_proof_add'] += 1
    for d, plan in provider.plans.items():
        assert plan['reserved'] <= plan['budget'] + 1e-12
        assert 0 <= plan['submitted'] <= plan['room']
        assert filled[d] <= plan['triggers'] <= plan['submitted']
        assert d > 0
    assert sum(plan['triggers'] for plan in provider.plans.values()) == sum(row['reject'].values())
    return dict(stats)


def replay(ref, variant, sort, path, engine, params, mask, fingerprint):
    context, panel, features, flags, books, counts, ranks, below, spans = params
    simulate, run_case, providers = engine
    level, seed = ref['leverage'], ref['seed']
    gate = e19.Gate('R-idx', context['days'], below)
    policy = vr.e20.Policy(context, flags, level, weak_variant(variant, level))
    case = dict(arm='E-a', fold='pooled', delayed=False, pool='full', leverage=level, seed=seed)
    stops = ea.dn.STOPS | {vr.ENTRY_STOP} if path == vr.STRESS else ea.dn.STOPS
    with patch.object(ea.dn, 'STOPS', stops):
        row, ledger = run_case(context, panel, features, books[variant], counts[variant], ranks[sort],
                               policy.binding(simulate, panel, features), case, mask, fingerprint, gate=gate)
    sealed = e19.Manifest.from_dict(ref['manifest'])
    actual = replace(e19.Manifest.from_dict(row['manifest']), tool='KF1', pool=sealed.pool, timing=sealed.timing)
    assert not mismatches(actual, sealed)
    assert ea.Q.digest(row['settings']) == ea.Q.digest(ref['settings']) and row['mask_sha256'] == ref['mask_sha256']
    assert ea.Q.digest([ledger['trades'], ledger['curve']]) == row['ledger_sha256'] == ledger['sha256']
    identity = dict(arm=ref['arm'], variant=variant, sort=sort, path=path)
    ledger.update(identity, gate=list(gate.trace.values()))
    row.update(identity, manifest=actual.to_dict(), hard=e19.hard_lines(row),
               attribution=e19.attribution(ledger, row, panel, context, spans),
               taste=e19.taste(ledger, features, context),
               defensive_days={context['days'][d] for d in policy.active_days})
    row['kf1_audit'] = verify_entries(ledger, row, providers.pop(), panel, features, context)
    del row['defensive_days']
    for name in ('stops', 'competition', 'attempts', 'proof_attempts'):
        ledger.pop(name, None)
    return row, ledger


def compare(row, ref):
    metrics = vr.e21.compare_rows(row, ref, METRICS)
    assert all(m['kind'] == 'diagnostic' and m['delta'] is None and len(m['reasons']) == 2 for m in metrics.values())
    return dict(**{k: row[k] for k in ('variant', 'leverage', 'seed', 'sort', 'path')}, metrics=metrics)


def top_trades(ledger, panel, features, context):
    ranked = sorted((t for t in ledger['trades'] if t['pnl'] > 0 and t['why'] != 'end'),
                    key=lambda t: -t['pnl'])
    sample = []
    for trade in ranked[:5]:
        rows = list(trade_days(trade, panel, features, context, ledger))
        di, j = context['di'], context['ci'][trade['code']]
        start = di[trade['entry']]
        # The legacy renderer labels the first line as an A-channel order.
        rows[0][-1] = f'{trade["channel"]} 前夜计划，初始风险锚 {trade["stop"]:.4f}'
        rows[1][-1] += f'；入场日收盘 {float(panel["close"][start, j]):.4f}'
        sample.append(dict(trade=trade, days=rows))
    assert len(sample) == 5
    return dict(variant=ledger['variant'], leverage=ledger['leverage'], seed=ledger['seed'], trades=sample)


def main():
    started = perf_counter()
    require_limits()
    prereg = ROOT/'PREREG_CN.md'
    assert prereg.read_bytes() == (OUT/prereg.name).read_bytes()
    assert not any((OUT/name).exists() for name in (*OUTPUTS, 'manifest.json'))
    seal = ea.reading(qo.OUT/'manifest.json')
    refs, files = archive(seal)
    context, stages, panel, features, flags, original, below = vr.prepare()
    ea.Q.OUT = OUT
    assert context['pins'] == seal['pins']
    dates, _, (book, counts) = vr.base.supply(context, stages, panel, features, original)
    ep = dict(ep_terms(panel, features, context, stages, original['limits'], dates))
    combined = {d: book[d] | dict.fromkeys(ep[d], 'B') for d in dates}
    augmented = {d: dict(counts[d], b=len(ep[d])) for d in dates}
    books = {BASE: book, 'F-a': book, 'F-b': combined, 'F-c': combined}
    counts = {BASE: counts, 'F-a': counts, 'F-b': augmented, 'F-c': augmented}
    logits = ea.Preferences(context).values[0]
    spans = e19.segment_days(context)
    prefixes = {name: dict(bytes=length, last=max(rows), digest=ea.Q.digest(rows))
                for name, path in e19.INDEX_FILES.items() for _, rows, length in (vr.index_prefix(path),)}
    assert all(p['last'] == PERIOD[-1] for p in prefixes.values())
    print(f'Inputs ready in {perf_counter()-started:.2f}s.', flush=True)
    preflight, tails = screen(panel, features, context, books, ep, logits, spans, refs, files, original['masks'])
    dump = vr.base.pools.DUMP
    dump(OUT/'preflight.json', preflight)
    chosen = preflight['chosen']
    print(f'Preflight {preflight["seconds"]:.2f}s, eligible: {chosen}.', flush=True)

    paths = (prereg, Path(__file__), ROOT/'engine.py', ROOT/'screen.py', Path(qo.__file__),
             Path(vr.__file__), qo.OUT/'manifest.json', OUT/'preflight.json')
    hashes = {str(p): ea.Q.sha(p) for p in paths}
    hashes.update({str(p): seal['outputs'][name] for name, p in files.items()})
    fingerprint = ea.Q.digest([hashes, prefixes])
    ea.SALE_REASONS |= vr.e21.SALE_REASONS | {vr.e20.WEAK}
    engines = {(arm, path): replay_engine(arm, ep, path == vr.STRESS)
               for arm, path in product((BASE, *chosen), (vr.MAIN, vr.STRESS))}
    ranks = {'PF1': logits, 'code': np.broadcast_to(np.float32(np.nan), logits.shape)}
    params = context, panel, features, flags, books, counts, ranks, below, spans
    tail_sets = defaultdict(lambda: defaultdict(list))
    for level, paths_by_name in tails.items():
        tail_sets[BASE, level] = paths_by_name
    sample_arm = next((arm for arm in ('F-b', 'F-a', 'F-c') if arm in chosen), BASE)
    sample = None
    counts_by_case = Counter()
    with ((OUT/ACCOUNTS).open('x', encoding='utf-8') as accounts, (OUT/PAIRS).open('x', encoding='utf-8') as pairs,
          gzip.open(OUT/LEDGERS, 'xt', encoding='utf-8', compresslevel=3) as ledgers):
        for seed in SEEDS:
            mask = ea.mask_for(panel['close'].shape, seed)
            for level in LEVELS:
                ref = refs[level, seed]
                assert ea.mask_digest(mask) == ref['mask_sha256'] == original['masks'][str(seed)]
                for arm in (BASE, *chosen):
                    modes = [('PF1', vr.MAIN)]
                    if seed == 0:
                        modes += [('PF1', vr.STRESS), ('code', vr.MAIN)]
                    for sort, path in modes:
                        if arm == BASE and sort == 'PF1' and path == vr.MAIN and seed != 0:
                            continue
                        row, ledger = replay(ref, arm, sort, path, engines[arm, path], params, mask, fingerprint)
                        if seed == 0 and level == LEVELS[0] and arm == sample_arm and sort == 'PF1' and path == vr.MAIN:
                            sample = top_trades(ledger, panel, features, context)
                        if arm == BASE and sort == 'PF1' and path == vr.MAIN:
                            assert row['ledger_sha256'] == ref['ledger_sha256']
                            assert all(row[k] == ref[k] for k in ('summary', 'trade_stats', 'likeness', 'realized', 'hard'))
                            continue
                        if arm != BASE and sort == 'PF1' and path == vr.MAIN:
                            losses = tail_losses(ledger, panel, context, row['settings']['buy_cost'],
                                                 row['settings']['sell_cost'])
                            for name, values in losses.items():
                                tail_sets[arm, level][name].extend(values)
                            ea.dn.write_row(pairs, compare(row, ref))
                        counts_by_case[arm, sort, path] += 1
                        ea.dn.write_row(accounts, row)
                        ea.dn.write_row(ledgers, ledger)
            print(f'Seed {seed}, {sum(counts_by_case.values())} saved, RSS {vr.base.pools.peak_rss():.1f} MiB.',
                  flush=True)
    assert sample is not None
    assert sum(counts_by_case.values()) == len(LEVELS)*(2 + len(chosen)*(len(SEEDS)+2))
    assert all(counts_by_case[arm, 'PF1', vr.MAIN] == len(LEVELS)*len(SEEDS) for arm in chosen)
    dump(OUT/'tails.json', {f'{arm}/{level}': {name: percentile(losses) for name, losses in values.items()}
                            for (arm, level), values in tail_sets.items()})
    dump(OUT/'top_trades.json', sample)
    dump(OUT/'manifest.json', dict(period=PERIOD, chosen=chosen, counts={'baseline': len(refs),
         'replayed': sum(counts_by_case.values()), 'baseline_reproduced': len(LEVELS)}, inputs=hashes,
         index_prefixes=prefixes, pins=context['pins'], seconds=perf_counter()-started,
         peak_rss_mib=vr.base.pools.peak_rss(), provenance=profile.provenance_table(profile.load('martin_luk')),
         outputs={name: ea.Q.sha(OUT/name) for name in OUTPUTS}))


if __name__ == '__main__':
    main()
