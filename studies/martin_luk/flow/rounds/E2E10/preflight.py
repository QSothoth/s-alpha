"""Resort the frozen E8-c L2.8 queues before opening any candidate account."""

from collections import Counter
import csv
import gzip
from itertools import groupby
import os
from pathlib import Path
from time import perf_counter

import numpy as np

from studies.martin_luk.flow.rounds.E2E9 import run as previous
from studies.martin_luk.flow.rounds.E2E9.diagnostics import segments_by_code

from .queue import BASE, CANDIDATES, measures, order

ROOT = Path(__file__).resolve().parent
OUT = previous.OUT.with_name('e2e10')
TASK = OUT.parent/'task-e2e10-queue.md'
PREFLIGHT, GATE_SEGMENTS = 'preflight.json', 'preflight-segments.csv'
ea = previous.ea


def inputs():
    seal_path = previous.OUT/'manifest.json'
    prior = ea.reading(seal_path)
    sealed = {previous.OUT/name: digest for name, digest in prior['outputs'].items()
              if name in (previous.ACCOUNTS, previous.LEDGERS, previous.REJECTIONS, previous.SEGMENTS)}
    assert len(sealed) == 4 and all(ea.Q.sha(path) == digest for path, digest in sealed.items())
    paths = (TASK, ROOT/'PREREG_CN.md', ROOT/'queue.py', Path(__file__), seal_path)
    hashes = {str(path): ea.Q.sha(path) for path in paths}
    hashes.update({str(path): digest for path, digest in sealed.items()})
    return prior, hashes


def choices(totals):
    keys = ('stock_days', 'timely_segment_seeds')
    return [arm for arm in CANDIDATES if all(totals[arm][k] >= totals[BASE][k] for k in keys)]


def measure(context, distance, logits, early):
    codes = np.asarray(context['codes'])
    days, ci, di = (context[k] for k in ('days', 'ci', 'di'))
    legs = context['snap']['legs']
    groups = segments_by_code(context)
    coverage = {arm: Counter() for arm in (BASE, *CANDIDATES)}
    timely = {arm: Counter() for arm in coverage}
    stock_days = Counter()
    seeds, queues, competitions, fills = set(), 0, 0, 0

    def queue_key(row):
        return int(row['seed']), di[row['day']]

    with gzip.open(previous.OUT/previous.REJECTIONS, 'rt', newline='', encoding='utf-8') as stream:
        rows = (r for r in csv.DictReader(stream) if r['leverage'] == 'L2.8')
        for (seed, d), batch in groupby(rows, key=queue_key):
            seeds.add(seed)
            attempts = sorted((r for r in batch if r['rank']), key=lambda r: int(r['rank']))
            if not attempts:
                continue
            first = attempts[0]
            eligible = [r for r in attempts if r['raw'] != 'same_code']
            ids = [ci[r['code']] for r in eligible]
            actual = [ci[r['code']] for r in eligible if r['cause'] == 'filled']
            k = len(actual)
            room = min(int(first['daily_cap']), 15-int(first['positions']))
            competing = len(ids) > room
            queues += 1
            competitions += competing
            fills += k
            original = order(BASE, ids, codes, distance[d], logits[d], early[d]) if competing else sorted(
                ids, key=lambda j: codes[j])
            assert ids == original and original[:k] == actual, (seed, days[d])
            if not k:
                continue
            for arm in coverage:
                chosen = (order(arm, ids, codes, distance[d], logits[d], early[d])[:k]
                          if competing and arm != BASE else actual)
                for j in chosen:
                    known = [g for g in groups.get(codes[j], ()) if g['first'] <= d <= g['peak']]
                    stock_days[arm] += bool(known)
                    for g in known:
                        key = (seed, g['key'])
                        coverage[arm][key] += 1
                        timely[arm][key] += d <= (g['first']+g['peak'])//2

    assert seeds == set(ea.SEEDS)
    totals = {}
    fields = ('arm', 'seed', 'segment', 'stock_days', 'timely_days')
    with (OUT/GATE_SEGMENTS).open('x', newline='', encoding='utf-8') as stream:
        writer = csv.writer(stream)
        writer.writerow(fields)
        for arm, counts in coverage.items():
            hits = timely[arm]
            totals[arm] = dict(stock_days=stock_days[arm],
                               timely_segment_seeds=sum(n > 0 for n in hits.values()),
                               unique_timely_segments=len({key for (_, key), n in hits.items() if n > 0}))
            for seed in ea.SEEDS:
                for g in legs:
                    key = (seed, g['key'])
                    writer.writerow((arm, *key, counts[key], hits[key]))
    return totals, dict(queues=queues, competing=competitions, actual_fills=fills)


def main():
    started = perf_counter()
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    assert not (OUT/PREFLIGHT).exists()
    locked = ROOT/'PREREG_CN.md'
    assert locked.read_bytes() == (OUT/locked.name).read_bytes()
    prior, hashes = inputs()
    context, _, panel, features, _, _ = previous.prepare()
    ea.Q.OUT = OUT
    assert context['pins'] == prior['pins']
    logits = ea.Preferences(context).values[0]
    distance, early, fit = measures(panel, features, context)
    totals, queues = measure(context, distance, logits, early)
    chosen = choices(totals)
    elapsed = perf_counter()-started
    rss = previous.pools.peak_rss()
    assert rss < 850
    previous.pools.DUMP(OUT/PREFLIGHT, dict(measured=totals, chosen=chosen, fit=fit, **queues, inputs=hashes,
        segments_sha256=ea.Q.sha(OUT/GATE_SEGMENTS), masks=prior['masks'], pins=context['pins'],
        seconds=elapsed, peak_rss_mib=rss))
    print(f'Preflight {elapsed:.2f}s, RSS {rss:.1f} MiB: {totals}; chosen={chosen}', flush=True)


if __name__ == '__main__':
    main()
