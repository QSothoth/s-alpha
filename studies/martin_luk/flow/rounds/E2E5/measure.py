"""Measure the frozen account's signal exposure before simulating any candidate."""

import argparse
from collections import Counter, defaultdict
import csv
import json
from math import isfinite
from pathlib import Path
import resource

from .inputs import BASE_ACCOUNTS, BASE_LEDGERS, OUT, ROOT, controls, ea, identity, prepare, read_rows
from .signals import BASE, Drawdown

WINDOWS = ('before', 'peak', 'after')
SIGNALS = ('V', 'E', 'D')


def next_open(panel, d, j):
    for opening in panel['open'][d+1:, j]:
        if isfinite(opening) and opening > 0:
            return float(opening)


def inspect(ledger, context, panel, flags):
    days, equity = (ledger['curve'][k] for k in ('days', 'equity'))
    defence = Drawdown(days)
    active = {context['di'][day]: defence.close(equity[:i+1])[0] for i, day in enumerate(days)}
    volumes, extensions = flags
    trades = defaultdict(list)
    for trade in ledger['trades']:
        trades[trade['code']].append(trade)
    for leg in context['snap']['legs']:
        peak = leg['peak']
        code = leg['code']
        j = context['ci'][code]
        peak_price = float(panel['close'][peak, j])
        last = min(peak+10, context['di'][days[-1]])
        eligible = Counter()
        hits = Counter()
        first = {}
        for trade in trades[code]:
            start = max(leg['first'], context['di'][trade['entry']])
            end = min(last, context['di'][trade['exit']] - (trade['why'] != 'end'))
            width = trade['fill'] - trade['stop']
            for d in range(start, end+1):
                close = float(panel['close'][d, j])
                if not isfinite(close) or close - trade['fill'] < 2*width:
                    continue
                window = 'before' if d < peak else 'peak' if d == peak else 'after'
                eligible[window] += 1
                for signal, fired in zip(SIGNALS, (volumes[d, j], extensions[d, j], active[d]), strict=True):
                    if not fired:
                        continue
                    key = signal, window
                    hits[key] += 1
                    if key in first:
                        continue
                    opening = next_open(panel, d, j)
                    if opening is None:
                        continue
                    exit_price = trade['executions'][-1]['price']
                    first[key] = (context['days'][d], opening, peak_price,
                                  (peak_price-opening) / peak_price if peak_price > 0 else None,
                                  opening / exit_price - 1)
        for signal in SIGNALS:
            for window in WINDOWS:
                key = signal, window
                day, opening, peak_mark, peak_gap, exit_gap = first.get(key, (None,)*5)
                yield dict(leverage=ledger['leverage'], seed=ledger['seed'], segment=leg['key'],
                           year=leg['first_date'][:4], signal=signal, window=window,
                           eligible=eligible[window], hits=hits[key], signal_day=day, next_open=opening,
                           peak_close=peak_mark, below_peak=peak_gap, versus_exit=exit_gap)


def main(out):
    context, _, panel, _, flags, original = prepare(out)
    reference = controls()
    seen = set()
    count = 0
    with (out/'signals-by-segment.csv').open('x', newline='', encoding='utf-8') as file:
        writer = None
        for ledger in read_rows(BASE_LEDGERS):
            if ledger['arm'] != BASE or ledger['pool'] != 'full':
                continue
            key = identity(ledger)
            assert key not in seen
            assert ea.Q.digest([ledger['trades'], ledger['curve']]) == reference[key]['ledger_sha256']
            seen.add(key)
            for row in inspect(ledger, context, panel, flags):
                if writer is None:
                    writer = csv.DictWriter(file, fieldnames=list(row))
                    writer.writeheader()
                writer.writerow(row)
                count += 1
    assert len(seen) == 22 and count == 22*28*len(SIGNALS)*len(WINDOWS)
    files = (ROOT/'PREREG_CN.md', ROOT/'measure.py', ROOT/'signals.py', ROOT/'inputs.py',
             BASE_ACCOUNTS, BASE_LEDGERS, out/'signals-by-segment.csv')
    seal = dict(ledgers=len(seen), rows=count, pins=original['pins'],
                files={str(path): ea.Q.sha(path) for path in files},
                peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)
    (out/'signal-manifest.json').write_text(json.dumps(seal, indent=2)+'\n')
    print(f'Sealed {count} rows from {len(seen)} R-idx ledgers. RSS {seal["peak_rss_mib"]:.1f} MiB.', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--out', type=Path, default=OUT)
    main(parser.parse_args().out)
