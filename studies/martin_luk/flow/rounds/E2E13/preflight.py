"""Seal the public-day diagnosis and account-free signal gate."""
from collections import defaultdict
import os
from pathlib import Path
from statistics import fmean
from time import perf_counter

from studies.martin_luk.flow.rounds.E2E11.measure import E8, E9, archive, ea, pools, prepare
from studies.trader_replication.contract import profile

from .signals import ARMS, BASE, PRIOR, build, choose_adjustments, day_inputs, observation, variants

ROOT = Path(__file__).resolve().parent
OUT = E8.with_name('e2e13')
TASK = OUT.parent/'task-e2e13-signal.md'
PREREG = ROOT/'PREREG_CN.md'
E12 = E8.with_name('e2e12')
REQUIRED = 20


def legal(channel, checks, b_price, j):
    if channel == 'A' and checks['other'][j] or channel == 'B' and b_price[j]:
        return channel
    return None


def cases_for_segments(context):
    days = context['days']
    schedule = defaultdict(list)
    records = []
    for leg in context['snap']['legs']:
        code, first, peak = (leg[k] for k in ('code', 'first', 'peak'))
        mid = (first + peak)//2
        record = dict(segment=leg['key'], anchor=days[first], midpoint=days[mid], days=[])
        records.append(record)
        for d in range(first, mid+1):
            schedule[d].append((context['ci'][code], record))
    assert len(records) == 28
    return records, schedule


def measure(context, stages, panel, features, limits):
    region, days = context['regime_cache'], context['days']
    records, schedule = cases_for_segments(context)
    for d, entries in sorted(schedule.items()):
        inputs = day_inputs(panel, features, stages, region, d, limits)
        flags, checks, _, _, b_price, _, _ = inputs
        for j, record in entries:
            row = observation(d, j, panel, features, stages, region, inputs, limits)
            channel = ('B' if flags['ep'][j] else 'A' if flags['a'][j] else None) if flags['watch'][j] else None
            record['days'].append(dict(row, day=days[d], baseline=legal(channel, checks, b_price, j)))
    ranked, adjustments = choose_adjustments(records, limits)
    configs = variants(adjustments)
    lookup = {record['segment']: {r['day']: r for r in record['days']} for record in records}

    def observe(d, inputs, books):
        _, checks, _, _, b_price, _, prior_fill = inputs
        for j, record in schedule.get(d, ()):
            row = lookup[record['segment']][days[d]]
            actual = {arm: legal(book.signals[d].get(j), checks, b_price, j) for arm, book in books.items()}
            assert actual[BASE] == row['baseline']
            row['signals'] = dict(actual, **{PRIOR: 'A' if prior_fill[j] else None})

    period = range(context['di'][ea.PERIOD[0]], context['di'][ea.PERIOD[1]]+1)
    books, (_, prior_counts), _ = build(context, stages, panel, features, limits, period, configs, observe)
    e7 = ea.reading(E8.with_name('e2e7')/'preflight.json')['daily']['R-idx']
    assert {days[d]: v for d, v in books[BASE].counts.items()} == e7
    e12 = {r['segment']: r for r in ea.reading(E12/'preflight.json')['records']}
    for record in records:
        record['first'] = {arm: next((r['day'] for r in record['days'] if r['signals'][arm]), None)
                           for arm in ARMS}
        assert record['first'][BASE] == e12[record['segment']]['first'][BASE]
    counts = {arm: sum(bool(r['first'][arm]) for r in records) for arm in ARMS}
    assert counts[BASE] == REQUIRED and counts[PRIOR] == 21
    assert sum(bool(r['days'][0]['baseline']) for r in records) == 13
    assert sum(r['days'][0]['prior_fill'] for r in records) == 17
    assert sum(r['days'][0]['prior_fill'] and r['days'][0]['cloc'] < r['days'][0]['cloc_min']
               for r in records) == 4
    daily = {arm: [{**book.counts[d], 'day': days[d]} for d in period] for arm, book in books.items()}
    daily[PRIOR] = [dict(prior_counts[d], day=days[d]) for d in period]
    assert sum(r['a'] for r in daily[PRIOR]) == 28381
    chosen, duplicate = [], {}
    for arm in ARMS[1:-1]:
        if counts[arm] >= REQUIRED:
            same = next((a for a in (BASE, *chosen) if books[a].signals == books[arm].signals), None)
            if same is None:
                chosen.append(arm)
            else:
                duplicate[arm] = same
    averages = {arm: {year: fmean(r['a']+r['b'] for r in rows if r['day'].startswith(year))
                      for year in ('', '2024', '2025')} for arm, rows in daily.items()}
    return dict(records=records, counts=counts, ranked=ranked, adjustments=adjustments,
                configs=configs, chosen=chosen, duplicate=duplicate, daily=daily, averages=averages)


def main():
    started = perf_counter()
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    assert PREREG.read_bytes() == (OUT/PREREG.name).read_bytes()
    path = OUT/'preflight.json'
    assert not path.exists()
    context, stages, panel, features, _, original = prepare()
    ea.Q.OUT = OUT
    result = measure(context, stages, panel, features, original['limits'])
    dossier = profile.load('martin_luk')
    paths = (PREREG, TASK, Path(__file__), ROOT/'signals.py', profile.path_for('martin_luk'),
             E12/'preflight.json', E8.with_name('e2e7')/'preflight.json', archive(E9, 'prior-orders.csv.gz'))
    result.update(pins=context['pins'], inputs={str(p): ea.Q.sha(p) for p in paths},
                  provenance=profile.provenance_table(dossier), required=REQUIRED,
                  seconds=perf_counter()-started, peak_rss_mib=pools.peak_rss())
    pools.DUMP(path, result)
    print(result['ranked'], result['adjustments'], flush=True)
    print(result['counts'], result['chosen'], result['duplicate'], result['averages'], flush=True)
    print(f'{result["seconds"]:.2f}s {result["peak_rss_mib"]:.1f} MiB', flush=True)


if __name__ == '__main__':
    main()
