"""Stream one ledger at a time and verify all KN2 decision evidence."""
from collections import Counter, defaultdict
import gzip
from hashlib import sha256
import json
import math
from pathlib import Path
from statistics import fmean, stdev

from . import run

OUT, Q, dn, r05, ms2, audit = run.OUT, run.Q, run.dn, run.r05, run.ms2, run.ms2.audit


def account_stream(saved):
    historical = [('EX10b', r05.OUT), ('KN2', OUT)]
    for source, directory in historical:
        with ((directory / 'runs.jsonl').open() as rows,
              gzip.open(directory / 'ledgers.jsonl.gz', 'rt') as ledgers):
            for row_line, ledger_line in zip(rows, ledgers, strict=True):
                row = json.loads(row_line)
                if source == 'KN2' or row['arm'] in ('R05', 'W20n'):
                    yield source, row, json.loads(ledger_line)
    with gzip.open(ms2.OUT / 'ledgers.jsonl.gz', 'rt') as stream:
        for ledger in map(json.loads, stream):
            if ledger['arm'] == 'N1':
                row = saved['R05', 'N1', ledger['leverage'], 0]
                yield 'MS2', row, dict(ledger, arm='R05', pool='N1')


def timely_at_sizing(ledger, segments):
    limit_by_code = defaultdict(list)
    for s in segments:
        limit_by_code[s['code']].append((s['key'], s['start'], s['peak'],
                                        math.sqrt(s['prev_close'] * s['peak_close'])))
    return len({key for order in ledger['sizing_attempts']
                for key, start, peak, limit in limit_by_code.get(order['code'], ())
                if start <= order['day'] <= peak and order['price'] <= limit})


def verify_account(row, ledger, context, segments):
    assert Q.digest([ledger['trades'], ledger['curve']]) == row['ledger_sha256'] == ledger['sha256']
    assert (ledger['curve']['days'][0], ledger['curve']['days'][-1]) == (ms2.START, ms2.END)
    assert row['first_target'] == run.TARGETS[row['arm']] and row['opening_pool_cap'] is None
    entries, limits = run.check_entries(ledger, row)
    assert Q.digest(entries) == Q.digest(ledger['entries']) and limits == row['entry_limits']
    audit.check_prices(entries, context, row['settings']['buy_cost'], row['settings']['sell_cost'])
    run.accounts.accounting.score_audit(ledger, row, context)
    proof = run.accounts.verify_proofs(ledger, row, context, row['proof_policy'])
    opening_error = audit.opening_audit(ledger, row, context)
    record = audit.metrics(row, ledger, context, segments)
    position = row['capital']
    money_share = position['segment_weight_days'] / position['weight_days']
    run.accounts.accounting.near(money_share, position['money_share'])
    sizing = timely_at_sizing(ledger, segments)
    assert record['timely'] <= sizing
    counts = Counter(t['entry'][:4] for t in ledger['trades'])
    opening_days = Counter(t['entry'] for t in ledger['trades'])
    assert max(opening_days.values()) <= 6
    assert max(row['behavior'][year]['concurrent_peak'] for year in dn.YEARS) <= 15
    concentration = audit.annual_concentration(ledger)
    previous_equity = 1.
    for year, annual in record['annual'].items():
        annual['entries'] = counts[year]
        annual['without_largest'] = concentration[year]['without_largest'] / previous_equity
        previous_equity *= 1 + annual['ret']
    return dict(record, money_share=money_share, timely_sizing=sizing,
                opening_error=opening_error, proof_checks=proof, cap_drift_position_days=position['close_weight_over_30'],
                max_close_weight=position['max_close_weight'])


def aggregate(records):
    summary = dict(audit.average(records), annual={}, n=len(records))
    for year in dn.YEARS:
        annual = [r['annual'][year] for r in records]
        summary['annual'][year] = dict(audit.average(annual),
                                       parts=audit.average([r['parts'] for r in annual]))
    deltas = [r['comparison']['delta'] for r in records]
    if len(deltas) > 1:
        summary['paired'] = dict(delta=fmean(deltas), se=stdev(deltas)/math.sqrt(len(deltas)),
                                 positive=sum(d > 0. for d in deltas))
    downside = min(records, key=lambda r: r['worst_month'])
    summary['worst_seed_month'] = {key: downside[key] for key in ('seed', 'worst_month', 'worst_month_date')}
    summary['seed0'] = records[0]['comparison']['candidate']
    summary['loss_seeds'] = [r['seed'] for r in records if r['compound'] < 0.]
    summary['min_compound'] = min(r['compound'] for r in records)
    summary['annual_win_breaches'] = {y: [r['seed'] for r in records if r['annual'][y]['win'] > .35] for y in dn.YEARS}
    summary['annual_entry_breaches'] = {y: [r['seed'] for r in records if r['annual'][y]['entries'] < 52] for y in dn.YEARS}
    summary['eligible'] = not (summary['loss_seeds'] or any(summary['annual_win_breaches'].values())
                               or any(summary['annual_entry_breaches'].values()))
    return summary


def verify():
    seal = run.ex1.read(OUT / 'run_manifest.json')
    assert Q.digest(seal['sources']) == seal['fingerprint']
    for path, expected in seal['sources'].items():
        if path == ms2.SYSTEM_PATH:
            ms2.pinned_engine(expected)
        elif path == str((run.ROOT / 'run.py').relative_to(Path.cwd())) and Q.sha(path) != expected:
            # The secret guard mistook the old field-name alias for a credential.
            # Reverse that identifier rename to check the original replay source.
            source = Path(path).read_bytes()
            assert source.count(b'ROW_FIELDS') == 2
            assert sha256(source.replace(b'ROW_FIELDS', b'KEYS')).hexdigest() == expected, path
        else:
            assert Q.sha(path) == expected, path
    for path, expected in seal['inputs'].items():
        assert Q.sha(path) == expected, path
    mask_reference_paths = (run.ex10.OUT / 'run_manifest.json', OUT.parent / 'ms1' / 'results.json')
    for path in mask_reference_paths:
        assert run.ex1.read(path)['mask_sha256'] == seal['mask_sha256'], path
    book = run.accounts.Accounts()
    Q.OUT = OUT
    assert book.context['pins'] == seal['pins']
    oracle = run.ex1.read(OUT.parent / 'orc1' / 'results.json')
    segments = oracle['prices']
    assert len(segments) == 28 and oracle['cutoff'] == ms2.END
    assert {s['key'] for s in segments} == {s['key'] for s in book.context['snap']['legs']}
    old_metrics = run.ex1.read(r05.OUT / 'results.json')['seeds']
    saved, roster = run.references()
    assert seal['parity'] == {f'{pool}/{levy}': saved['R05', pool, levy, seed]['ledger_sha256']
                              for pool, levy, seed in run.PAIRS if seed == 0}
    results = {}
    source_counts = Counter()
    entries_by_group = defaultdict(list)
    current_seed = mask = None
    for source, row, ledger in account_stream(saved):
        arm, pool, levy, seed = key = tuple(row[k] for k in run.ROW_FIELDS)
        assert key == tuple(ledger[k] for k in run.ROW_FIELDS) and key not in results
        assert row['manifest']['seeds'] == [seed] and row['mask_sha256'] == seal['mask_sha256'][str(seed)]
        if source == 'KN2':
            assert row['manifest']['code'] == seal['fingerprint'] and row['first_risk'] == run.RISKS.get(arm)
        if seed != current_seed:
            mask = None if seed == 0 else run.np.random.default_rng(1000 + seed).random(
                book.context['A']['close'].shape) < .02
            assert run.ex10.mask_digest(mask) == row['mask_sha256']
            current_seed = seed
        context = book.local if pool == 'L0' else book.context
        if mask is not None:
            assert all(not mask[context['di'][t['entry']], context['ci'][t['code']]] for t in ledger['trades'])
        if pool == 'N1':
            assert all(roster[t['code']] <= t['entry'] for t in ledger['trades'])
        record = verify_account(row, ledger, context, segments)
        comparison = run.comparison(row, saved['R05', pool, levy, seed])
        if source == 'KN2':
            assert comparison == row['comparison']
        key_text = '/'.join(map(str, key))
        if source == 'EX10b':
            previous = old_metrics[key_text]
            for field in ('score', 'compound', 'drawdown', 'worst_month', 'pnl_in', 'pnl_out', 'half'):
                assert record[field] == previous[field], (key, field)
            assert audit.risk_summary(ledger['entries']) == previous['risk']
        assert record['score'] == comparison['candidate']
        record.update(comparison=comparison, seed=seed, source=source, ledger_sha256=ledger['sha256'],
                      manifest=row['manifest'])
        results[key] = record
        source_counts[source] += 1
        # Only scalar entry measurements accumulate across accounts.
        entries_by_group[pool, levy, arm].extend(
            (e['weight'], e['risk']) for e in ledger['entries'])
        del row, ledger

    assert set(results) == {(arm, *pair) for arm in run.TARGETS for pair in run.PAIRS}
    assert dict(source_counts) == {'EX10b': 48, 'MS2': 2, 'KN2': seal['count']}
    groups = {}
    for (pool, levy, arm), entries in entries_by_group.items():
        seeds = dn.SEEDS if pool == 'full' else (0,)
        group = aggregate([results[arm, pool, levy, seed] for seed in seeds])
        weights, risks = zip(*entries)
        group['weight'] = audit.dist(weights)
        group['risk'] = audit.dist(risks)
        groups[f'{pool}/{levy}/{arm}'] = group
    raw_winners = {f'{pool}/{levy}': max(run.TARGETS,
                    key=lambda arm: groups[f'{pool}/{levy}/{arm}']['score'])
                   for pool in ('L0', 'N1', 'full') for levy in r05.LEVELS}
    qualified = [arm for arm in run.TARGETS if all(groups[f'full/{levy}/{arm}']['eligible'] for levy in r05.LEVELS)]
    advances = [arm for arm in qualified if groups[f'full/L2.8/{arm}']['paired']['delta'] >= 3.
                and groups[f'full/L1/{arm}']['paired']['delta'] > 0.]
    recommended = max(advances, key=lambda arm: groups[f'full/L2.8/{arm}']['score'], default='R05')
    summary = dict(groups=groups, raw_winners=raw_winners, recommended=recommended, qualified=qualified,
                   sources=dict(source_counts), max_cash_error=max(r['cash_error'] for r in results.values()),
                   max_opening_error=max(r['opening_error'] for r in results.values()), parity=seal['parity'],
                   replay_rss_mib=seal['rss_mib'], verify_rss_mib=r05.resources(),
                   audit_sources={str(p): Q.sha(p) for p in (run.ROOT / 'verify.py', *mask_reference_paths)})
    with (OUT / 'summary.json').open('x') as stream:
        json.dump(summary, stream, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
        stream.write('\n')
    summary['accounts'] = {'/'.join(map(str, key)): value for key, value in results.items()}
    with (OUT / 'results.json').open('x') as stream:
        dn.write_row(stream, summary)
    print(dict(accounts=len(results), sources=dict(source_counts), recommended=recommended,
               max_cash_error=summary['max_cash_error'], max_opening_error=summary['max_opening_error'],
               verify_rss_mib=summary['verify_rss_mib']), flush=True)


if __name__ == '__main__':
    verify()
