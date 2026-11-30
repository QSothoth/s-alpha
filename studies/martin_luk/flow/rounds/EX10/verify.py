"""Audit saved EX10 accounts and summarize the paired decision evidence."""
from collections import Counter, defaultdict
import gzip
from hashlib import sha256
import json
import math
from statistics import fmean, stdev
import subprocess

import numpy as np

from studies.martin_luk.flow.rounds.DK5.review import opening_audit
from studies.martin_luk.flow.rounds.EX3.review import annual_concentration

from .run import ARM_KEYS, LEVELS, OUT, Q, ROOT, TARGETS, accounts, check_entries, dn, ex1, ex5, mask_digest

QUANTILES = (0, .25, .5, .75, .95, 1)
FIELDS = ('min', 'p25', 'median', 'p75', 'p95', 'max')


def dist(values):
    return dict(n=len(values), **dict(zip(FIELDS, np.quantile(values, QUANTILES).tolist(), strict=True)))


def risk_summary(entries):
    measured = {
        key: dist([e[key] for e in entries])
        for key in ('weight', 'width', 'risk', 'price_risk')
    }
    measured['over_05'] = sum(e['risk'] > .005 + 1e-12 for e in entries)
    measured['over_05_price'] = sum(e['price_risk'] > .005 + 1e-12 for e in entries)
    measured['at_target'] = {str(target): sum(math.isclose(e['weight'], target, abs_tol=1e-10)
                                           for e in entries) for target in (.015, .20)}
    losses = [-e['net_return'] for e in entries if e['net_return'] < 0 and e['exit_reason'] != 'end']
    measured['closed_losses'] = dist(losses) if losses else None
    return measured


def check_prices(entries, context, buy, sell):
    a, di, ci = (context[k] for k in ('A', 'di', 'ci'))
    near = accounts.accounting.near
    for e in entries:
        d, j = di[e['day']], ci[e['code']]
        signal = d
        if e['phase'] == 'open':
            assert e['kind'] == 'daily_signal_open_retry'
            signal = d - 1
            near(e['fill'], float(a['open'][d, j]))
        else:
            assert e['phase'] == 'close'
            near(e['fill'], float(a['close'][d, j]))
        near(e['stop'], float(min(a['low'][signal, j], a['low'][signal-1, j])))
        near(e['risk'], e['weight'] * (e['width'] + buy + (1-e['width']) * sell))


def check_admission(ledger, row):
    settings = row['settings']
    buy, sell = settings['buy_cost'], settings['sell_cost']
    gross_cap, pool_risk = settings['max_gross'], settings['trial_pool_risk']
    near = accounts.accounting.near
    for e in ledger['sizing_attempts']:
        rooms = e['rooms']
        eq, fill, stop = e['equity'], e['price'], e['stop']
        width = 1 - stop / fill
        near(rooms['gross'], (gross_cap * eq - e['gross']) / (1 + gross_cap * buy))
        near(rooms['trial_pool'], max(0., pool_risk * eq - e['trial_risk']) / width)
        if row['arm'] == 'C1':
            assert e['width'] is None
            near(rooms['entry_risk'], .005 * eq / (width + buy + (stop / fill) * sell))


def timely_entries(trades, captures, segments):
    longs = defaultdict(list)
    for t in trades:
        if t['side'] > 0:
            longs[t['code']].append(t)
    timely = at_weight = 0
    for s in segments:
        limit = math.sqrt(s['prev_close'] * s['peak_close'])
        if any(s['start'] <= t['entry'] <= s['peak'] and t['fill'] <= limit for t in longs[s['code']]):
            timely += 1
            at_weight += (captures[s['key']]['max_weight'] or 0.) >= .10
    return timely, at_weight


def metrics(row, ledger, context, segments):
    annual = row['score']['annual']
    periods = dn.period_results(ledger['curve'])
    assert periods == row['periods']
    months = periods['returns']['month']
    month = min(months, key=months.get)
    concentration = annual_concentration(ledger)
    cash_error, pnl = accounts.accounting.cash_audit(ledger, row, context)
    entries = ledger['entries']
    timely, at_weight = timely_entries(ledger['trades'], row['captures'], segments)
    return dict(timely=timely, timely_at_weight=at_weight, score=row['score']['score'], compound=periods['cumulative'],
                drawdown=periods['drawdown'], worst_month=months[month], worst_month_date=month,
                half=row['capture_count'], exposure_days=row['capital']['segment_weight_days'],
                filled_adds=row['proof'].get('filled', 0),
                pool_rejects=row['entry_limits'].get('trial_pool/risk_or_gross', 0),
                pool_partial=row['entry_limits'].get('trial_pool/filled', 0),
                fills=len(entries), pnl_in=pnl.get('long_in_segment', 0.),
                pnl_out=pnl.get('long_outside', 0.), cash_error=cash_error,
                annual={year: dict(v4=scored['score'], ret=row['annual'][year]['return'],
                    win=row['annual'][year]['win'], top3=concentration[year]['top3_share'],
                    parts={name: part['score'] for name, part in scored['parts'].items()})
                    for year, scored in annual.items()})


def average(records):
    return {key: None if value is None else fmean(item[key] for item in records)
            for key, value in records[0].items() if value is None or isinstance(value, (int, float))}


def aggregate(rows):
    result = {}
    for pool in ('L0', 'full'):
        for levy in LEVELS:
            seeds = (0,) if pool == 'L0' else dn.SEEDS
            for arm in TARGETS:
                records = [rows[arm, pool, levy, seed] for seed in seeds]
                totals = average(records)
                totals['annual'] = {}
                for year in dn.YEARS:
                    yearly = [r['annual'][year] for r in records]
                    totals['annual'][year] = dict(average(yearly),
                        parts=average([r['parts'] for r in yearly]))
                if pool == 'full':
                    differences = [r['comparison']['delta'] for r in records]
                    totals['paired'] = dict(delta=fmean(differences), se=stdev(differences)/math.sqrt(len(seeds)),
                                            positive=sum(d > 0 for d in differences))
                totals['seed0'] = records[0]
                result[f'{pool}/{levy}/{arm}'] = totals
    return result


def verify_sources(seal):
    prereg = ROOT/'PREREG_CN.md'
    pin = subprocess.check_output(['git', 'log', '-1', '--format=%H', '--', str(prereg)], text=True).strip()
    historical = {}
    for path, expected in seal['sources'].items():
        if Q.sha(path) != expected:
            blob = subprocess.check_output(['git', 'show', f'{pin}:{path}'])
            assert sha256(blob).hexdigest() == expected, path
            historical[path] = pin
    return historical


def verify():
    seal = ex1.read(OUT/'run_manifest.json')
    historical = verify_sources(seal)
    assert Q.digest(seal['sources']) == seal['fingerprint']
    book = accounts.Accounts()
    Q.OUT = OUT
    x = book.context
    assert seal['pins'] == x['pins']
    assert seal['mask_sha256'] == {str(seed): mask_digest(None if seed == 0 else
        np.random.default_rng(1000+seed).random(x['A']['close'].shape) < .02) for seed in dn.SEEDS}
    segment_path = OUT.parent/'orc1/results.json'
    oracle = ex1.read(segment_path)
    assert len(oracle['prices']) == 28 and oracle['cutoff'] == '2025-12-31'
    rows, contracts, groups, samples = {}, {}, defaultdict(list), []
    max_open = 0.
    add_counts = Counter()
    with ((OUT/'runs.jsonl').open() as runs, gzip.open(OUT/'ledgers.jsonl.gz', 'rt') as ledgers):
        for run_line, ledger_line in zip(runs, ledgers, strict=True):
            row, ledger = json.loads(run_line), json.loads(ledger_line)
            arm, pool, levy, seed = key = tuple(row[k] for k in ARM_KEYS)
            assert key == tuple(ledger[k] for k in ARM_KEYS) and key not in rows
            assert row['manifest']['code'] == seal['fingerprint'] and row['manifest']['seeds'] == [seed]
            assert row['mask_sha256'] == seal['mask_sha256'][str(seed)]
            assert Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
            if arm == 'C1' and seed == 0:
                assert row['ledger_sha256'] == book.c1[arm, pool, levy]['ledger_sha256']
            contracts[key] = {field: row[field] for field in ('manifest', 'score')}
            assert row['comparison'] == ex1.compare_row(row, contracts['C1', pool, levy, seed])
            context = book.local if pool == 'L0' else x
            entries, limits = check_entries(ledger, row)
            assert entries == ledger['entries'] and limits == row['entry_limits']
            check_admission(ledger, row)
            check_prices(entries, context, row['settings']['buy_cost'], row['settings']['sell_cost'])
            accounts.accounting.score_audit(ledger, row, context)
            max_open = max(max_open, opening_audit(ledger, row, context))
            add_counts.update(accounts.verify_proofs(ledger, row, context, row['proof_policy']))
            record = metrics(row, ledger, context, oracle['prices'])
            rows[key] = dict(record, comparison=row['comparison'], risk=risk_summary(entries))
            groups[pool, levy, arm].extend(entries)
            if key == ('W20', 'full', 'L2.8', 0):
                ordered = sorted(entries, key=lambda e: (e['risk'], e['day'], e['code']))
                samples = [ordered[i*(len(ordered)-1)//4] for i in range(5)]
    expected = {(arm, pool, levy, seed) for arm in TARGETS for levy in LEVELS
                for pool in ('L0', 'full') for seed in ((0,) if pool == 'L0' else dn.SEEDS)}
    assert set(rows) == expected and len(rows) == seal['count'] == 72
    assert len({(e['code'], e['day']) for e in samples}) == 5
    result = aggregate(rows)
    for (pool, levy, arm), group in groups.items():
        result[f'{pool}/{levy}/{arm}']['risk'] = risk_summary(group)
    with (OUT/'results.json').open('x') as stream:
        dn.write_row(stream, dict(accounts=len(rows), sizing_fills=sum(map(len, groups.values())),
            max_open_error=max_open, max_close_error=max(r['cash_error'] for r in rows.values()),
            proof_checks=dict(add_counts), historical_sources=historical,
            segment_sha256=Q.sha(segment_path), samples=samples,
            groups=result, seeds={'/'.join(map(str, k)): v for k, v in rows.items()},
            rss_mib=ex5.resources(OUT)))
    print(f'{len(rows)} accounts, {sum(map(len, groups.values()))} long entries, '
          f'maximum opening error {max_open:.3g}', flush=True)


if __name__ == '__main__':
    verify()
