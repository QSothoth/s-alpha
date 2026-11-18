"""Decompose C1 daily P&L and measure prior-close separability before any candidate run."""
from collections import defaultdict
import csv
import gzip
import math

import numpy as np

from studies.martin_luk.flow.rounds.PF0.models import auc
from studies.trader_data.symbols import match

from .accounts import Accounts, PoolObserver, Q, accounting, compare, dn, ex5, segment_days
from .preference import METHODS, baseline_ledgers, json_file, open_panel
from .signals import CONTINUOUS, HIGHS, NAMES, OUT, RETRY, STAGES, Measurements, pf0

YEARS = ('2024', '2025')
CATEGORIES = ('prompt', 'retry', 'other')
SCORES = NAMES + METHODS


def rejected_risk_pool(attempts):
    return [e for e in attempts if e['day'].startswith('2025') and e['reason'] == 'risk_or_gross'
            and e.get('rooms') and min(e['rooms'], key=e['rooms'].get) == 'trial_pool']


def prompts(context):
    names = context['A']['codes']
    return {(g['code'], g['first_date']) for g in context['snap']['legs']} | {
        (match(r['ticker'], names), r['entry_date']) for r in context['rows'] if r['entry_date'] and r['side'] == 'long'
    }


def origin(trade, prompt_days, pool):
    if is_retry(trade['kind']):
        return 'retry'
    if pool == 'L0' and (trade['code'], trade['entry']) in prompt_days:
        return 'prompt'
    return 'other'


def is_retry(kind):
    return kind == RETRY or kind.endswith('_retry')


def annual_entries(context, row, ledger):
    a, days, ci, di = (context[key] for key in ('A', 'days', 'ci', 'di'))
    legs = segment_days(context)
    prompt_days = prompts(context)
    equity = dict(zip(ledger['curve']['days'], ledger['curve']['equity'], strict=True))
    first = next(d for d in equity if d.startswith('2025'))
    denominators = {'2024': 1., '2025': equity[str(days[di[first] - 1])]}
    assert len(equity) == 502
    sources = {year: {key: dict(trades=0, gain=0., loss=0., net=0.) for key in CATEGORIES} for year in YEARS}
    settings = row['settings']
    entries = []
    for t in ledger['trades']:
        if t['side'] < 0:
            continue
        code, entry = t['code'], t['entry']
        source = origin(t, prompt_days, row['pool'])
        t0, t1 = di[entry], di[t['exit']]
        price = a['close'][:, ci[code]]
        executions = defaultdict(list)
        for e in t['executions']:
            executions[e['time']].append(e)
        units = previous = contributed = end_fee = 0.
        mark = math.nan
        by_year = defaultdict(float)
        for d in range(t0, t1 + 1):
            day = str(days[d])
            flow = 0.
            for e in executions[day]:
                action, shares, fill = (e[k] for k in ('action', 'shares', 'price'))
                if action == 'end':
                    end_fee = shares * fill * settings['sell_cost']
                    continue
                delta = shares if action in ('entry', 'add') else -shares
                fee = settings['buy_cost'] if delta > 0. else settings['sell_cost']
                units += delta
                flow -= delta * fill + abs(delta) * fill * fee
            if math.isfinite(price[d]) and price[d] > 0:
                mark = float(price[d])
            value = units * mark if abs(units) > 1e-12 else 0.
            pnl = value - previous + flow
            contributed += pnl
            previous = value
            if (code, day) not in legs:
                by_year[day[:4]] += pnl / denominators[day[:4]]
        accounting.near(contributed - end_fee, t['pnl'])
        for year, value in by_year.items():
            record = sources[year][source]
            record['trades'] += 1
            record['net'] += value
            record['gain' if value > 0 else 'loss'] += value
        entries.append(dict(code=code, day=entry, cutoff=str(days[t0-1]), exit=t['exit'], source=source,
                            in_leg=(code, entry) in legs, pnl=t['pnl']/denominators[entry[:4]],
                            outside_year=dict(by_year), kind=t['kind']))
    attribution = row.get('cash_attribution')
    if attribution is None:
        _, attribution = accounting.cash_audit(ledger, row, context)
    accounting.near(sum(v['net']*denominators[year] for year, group in sources.items() for v in group.values()),
                    attribution['long_outside'])
    return sources, entries


def measure_entries(context, benchmarks, entries, preference):
    a, days, ci, di = (context[key] for key in ('A', 'days', 'ci', 'di'))
    measurements = Measurements(days, benchmarks)
    stocks = {}
    for item in entries:
        code, day = item['code'], item['day']
        j, prior = ci[code], di[day]-1
        if code not in stocks:
            stocks[code] = measurements.stock(*(a[k][:, j] for k in ('close', 'high', 'low')))
        sector, ids = measurements.sector(a['close'][:, j:j+1], prior)
        record = {k: v[prior] for k, v in (measurements.market | stocks[code]).items()}
        record['etf_stage'] = sector[0]
        item.update({k: float(v) if math.isfinite(v) else None for k, v in record.items()})
        item['etf'] = pf0.ETF[ids[0]] if ids[0] >= 0 else None
        item.update(preference[day][code])


def population(rows):
    amounts = [r['pnl'] for r in rows]
    wins = [v for v in amounts if v > 0.]
    return dict(n=len(rows), pnl=math.fsum(amounts), winners=len(wins),
                gain=math.fsum(wins), loss=math.fsum(v for v in amounts if v < 0.))


def thresholds(name, year, record):
    if name in STAGES:
        return [('>=', 1), ('>=', 2)]
    if name in HIGHS:
        return [('>=', 1)]
    if name == 'high20_age':
        return [('<=', 5), ('<=', 10)]
    if name in CONTINUOUS:
        return [('>=', 0), ('>=', 1), ('<=', 3)]
    result = [('>=', .5)]
    if year in YEARS:
        fixed = record['folds'][year]['metrics'][name]['fixed']['cut']
        result.append(('>=', math.exp(-float(np.logaddexp(0., -fixed)))))
    return result


def passed(value, direction, cut):
    return value is None or (value >= cut if direction == '>=' else value <= cut)


def distribution(rows, feature):
    values = [row[feature] for row in rows if row[feature] is not None]
    present = len(values)
    if feature in STAGES or feature in HIGHS:
        return dict(present=present, missing=len(rows)-present,
                    counts={i: values.count(i) for i in range(3 if feature in STAGES else 2)})
    quantiles = np.quantile(values, [.1, .5, .9]).tolist() if values else [None] * 3
    return dict(present=present, missing=len(rows)-present, quantiles=quantiles)


def separability(entries, record):
    result = {}
    for year in (*YEARS, 'all'):
        rows = [r for r in entries if year == 'all' or r['day'].startswith(year)]
        cohorts = {label: [r for r in rows if r['in_leg'] == (label == 'inside')]
                   for label in ('inside', 'outside')}
        summary = {}
        for feature in SCORES:
            samples = [np.asarray([r[feature] for r in subset if r[feature] is not None])
                       for subset in cohorts.values()]
            value = auc(*samples) if all(len(s) for s in samples) else None
            losses = []
            for direction, cut in thresholds(feature, year, record):
                losses.append(dict(direction=direction, cut=cut, **{
                    label: population([r for r in group if not passed(r[feature], direction, cut)])
                    for label, group in cohorts.items()}))
            summary[feature] = dict(auc=value, filters=losses, **{
                label: distribution(group, feature) for label, group in cohorts.items()})
        result[year] = dict(groups={k: population(v) for k, v in cohorts.items()}, features=summary)
    return result


def collect(diagnosis_out, orders_out, holdings_out, ablation_out):
    preference = json_file(OUT/'preference.json')
    ledgers = baseline_ledgers()
    _, snap = pf0.r029_diagnose.inputs()
    _, benchmarks, pf0_record = open_panel(snap)
    accounts = Accounts()
    ex6 = json_file(OUT.parent/'ex6/diagnosis.json')
    baselines = json_file(OUT.parent/'ex6/baseline.json')['baselines']
    prior_daily = OUT.parent/'ex6/daily.csv'
    with prior_daily.open() as stream:
        daily_rows = list(csv.DictReader(stream))
    assert len(daily_rows) == 500
    for lev, detail in ex6['levels'].items():
        known_days = [r for r in daily_rows if r['leverage'] == lev]
        for saved, expected in zip(known_days, detail['daily'], strict=True):
            assert saved['day'] == expected['day']
            for field in ('gross', 'equity', 'segment_weight', 'long_weight'):
                accounting.near(float(saved[field]), expected[field])
    source = Q.sha(__file__)
    result, risk_rows, risk_orders = {}, [], []
    for pool, context in (('L0', accounts.local), ('full', accounts.context)):
        for lev in ('L2.8', 'L1'):
            reference = accounts.c1['C1', pool, lev]
            ledger = ledgers[pool, lev]
            assert ledger['sha256'] == reference['ledger_sha256']
            daily, entries = annual_entries(context, reference, ledger)
            if pool == 'L0':
                accounting.near(sum(v['net'] for v in daily['2025'].values()),
                                ex6['levels'][lev]['pnl']['outside'])
                observer = PoolObserver(segment_days(context))
                _, replay = accounts.play('C1', pool, lev, source, observe=observer)
                orders_at_cap = rejected_risk_pool(replay['attempts'])
                assert Q.digest([e['order'] for e in observer.rejections]) == Q.digest(orders_at_cap)
                assert len(orders_at_cap) == (41 if lev == 'L2.8' else 21)
                assert Q.digest(replay['attempts']) == Q.digest(baselines[lev]['ledger']['attempts'])
                for i, event in enumerate(observer.rejections, 1):
                    e = event['order']
                    risk_orders.append(dict(leverage=lev, id=i, day=e['day'], phase=e['phase'],
                        code=e['code'], kind=e['kind'], in_leg=(e['code'], e['day']) in observer.legs,
                        equity=e['equity'], used=e['trial_risk']/e['equity'],
                        trial_room=e['rooms']['trial_pool'], other_room=min(
                            v for k, v in e['rooms'].items() if k != 'trial_pool')))
                    risk_rows.extend(dict(leverage=lev, id=i, day=e['day'], order=e['code'],
                        phase=e['phase'], **h, entry_in_leg=(h['code'], h['entry']) in observer.legs,
                        risk_pct=h['risk']/e['equity']) for h in event['holdings'])
            measure_entries(context, benchmarks, entries, preference['entries'])
            row, ablation = accounts.play('NoRetry', pool, lev, source,
                                          allows=lambda prior, code, kind: not is_retry(kind))
            assert not any(is_retry(t['kind']) for t in ablation['trades'])
            row['comparison'] = compare(row, reference)
            row['outside'], _ = annual_entries(context, row, ablation)
            dn.write_row(ablation_out, ablation)
            if not any(is_retry(t['kind']) for t in ledger['trades']):
                assert row['ledger_sha256'] == reference['ledger_sha256']
            result.setdefault(pool, {})[lev] = dict(outside=daily, entries=entries,
                separability=separability(entries, pf0_record), no_retry=row)
    dn.write_row(diagnosis_out, dict(accounts=result, risk_orders=risk_orders, risk_holdings=risk_rows,
        pins=accounts.context['pins'], preference_sha=Q.sha(OUT/'preference.json'),
        ex6_baseline_sha=Q.sha(OUT.parent/'ex6/baseline.json'), ex6_daily_sha=Q.sha(prior_daily),
        rss_mib=ex5.resources(OUT)))
    for output, rows in ((orders_out, risk_orders), (holdings_out, risk_rows)):
        writer = csv.DictWriter(output, list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print('exact risk-pool observations', len(risk_orders), 'orders,', len(risk_rows), 'position snapshots',
          f'{ex5.resources(OUT):.1f} MiB', flush=True)


if __name__ == '__main__':
    ex5.resources(OUT)
    with ((OUT/'diagnosis.json').open('x') as diagnosis, (OUT/'risk-orders.csv').open('x') as orders,
          (OUT/'risk-holdings.csv').open('x') as holdings,
          gzip.open(OUT/'no-retry.jsonl.gz', 'xt', compresslevel=3) as ablation):
        collect(diagnosis, orders, holdings, ablation)
