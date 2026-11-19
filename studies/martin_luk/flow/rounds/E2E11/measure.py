"""Measure losses and prior-high fills from frozen data without running an account."""

from collections import Counter, defaultdict
import csv
import gzip
from io import StringIO
from math import fsum, isclose, isfinite
import os
from pathlib import Path
from statistics import median
from time import perf_counter

import numpy as np

from studies.martin_luk.flow.rounds.E2E5.attribution import segment_days
from studies.martin_luk.flow.rounds.E2E6.pool import Book
from studies.martin_luk.flow.rounds.E2E8.measure import OUT as E8, ea, pools, prepare
from studies.martin_luk.flow.rounds.E2E9.diagnostics import BUY, prior_orders
from studies.martin_luk.flow.rounds.E2E9.run import HEADERS, ORDERS, OUT as E9

ROOT = Path(__file__).resolve().parent
OUT = E8.with_name('e2e11')
TASK = OUT.parent/'task-e2e11-edge.md'
BASE = 'E8-c'
MIN_SEGMENTS = 22


def archive(directory, filename):
    path = directory/filename
    assert ea.Q.sha(path) == ea.reading(directory/'manifest.json')['outputs'][filename], path
    return path


def key(row):
    return tuple(row[k] for k in ('arm', 'pool', 'leverage', 'seed', 'sort', 'delayed'))


def inputs():
    seal = ea.reading(E8/'manifest.json')
    assert all(ea.Q.sha(path) == digest for path, digest in seal['inputs'].items())
    paths = [TASK, Path(__file__), E8/'manifest.json', E9/'manifest.json']
    paths.extend(archive(E8, f) for f in ('accounts.jsonl', 'ledgers.jsonl.gz'))
    paths.extend(archive(E9, f) for f in ('accounts.jsonl', ORDERS))
    return seal, {str(path): ea.Q.sha(path) for path in paths}


def price(value):
    return isfinite(value) and value > 0


def stop_hit(panel, j, start, end, stop):
    openings, lows = (panel[k][start:end+1, j] for k in ('open', 'low'))
    valid = np.isfinite(openings) & (openings > 0)
    hits = np.flatnonzero(valid & ((openings <= stop) | (lows <= stop)))
    if not len(hits):
        return None
    i = hits[0]
    opening = float(openings[i])
    return int(start+i), min(opening, stop), opening <= stop


def closed_returns(ledger, spans, context):
    di = context['di']
    starts = {(e['day'], e['code']): e['weight'] for e in ledger['entries']}
    groups = defaultdict(list)
    for trade in ledger['trades']:
        if trade['why'] == 'end':
            continue
        ret = trade['ret_invested']
        code, entry, end = trade['code'], trade['entry'], trade['exit']
        first = trade['executions'][0]
        invested = fsum(e['shares']*e['price'] for e in trade['executions'] if e['action'] in BUY)
        assert isclose(invested*ret, trade['pnl'], abs_tol=1e-10)
        weight = starts[entry, code]
        deployed = weight * invested/(first['price']*first['shares'])
        inside = any(d in spans.get(code, ()) for d in range(di[entry], di[end]+1))
        where = 'inside' if inside else 'outside'
        channel = trade['channel']
        for group in ('all', where, channel, f'{where}-{channel}'):
            groups[group].append((ret, weight, deployed))
    return {group: expectation(values) for group, values in groups.items()}


def expectation(values):
    n = len(values)
    wins = [v for v, *_ in values if v > 0]
    losses = [v for v, *_ in values if v < 0]
    weighted = [fsum(row[0]*row[i] for row in values) /
                fsum(row[i] for row in values) for i in (1, 2)]
    return dict(n=n, wins=len(wins), losses=len(losses), equal=fsum(r[0] for r in values)/n,
                entry_weight=weighted[0], deployed_weight=weighted[1],
                win=fsum(wins)/len(wins) if wins else None,
                loss=fsum(losses)/len(losses) if losses else None)


LOSS_FIELDS = ('actual', 'first_width', 'distance', 'close_beyond', 'overnight', 'rested', 'hit', 'earlier', 'gap', 'was_added')


def loss_parts(trade, panel, context, buy_fee, sell_fee):
    """Reconcile invested P&L with three signed components and replay only this position."""
    di, ci = (context[k] for k in ('di', 'ci'))
    j = ci[trade['code']]
    first, end = (di[trade[k]] for k in ('entry', 'exit'))
    actual = trade['ret_invested']
    original_stop = trade['stop']
    floor = float(panel['low'][first, j])
    hit = stop_hit(panel, j, first+1, end, floor)
    invested = distance = close_beyond = overnight = 0.
    shadow_invested = shadow_pnl = remaining = 0.
    earlier = False
    for event in trade['executions']:
        d = di[event['time']]
        qty, fill, action = (event[k] for k in ('shares', 'price', 'action'))
        notional = qty*fill
        buy = action in BUY
        if buy:
            invested += notional
            distance += qty*(original_stop*(1-sell_fee)-fill*(1+buy_fee))
        else:
            assert action != 'end'
            signal_day = event.get('signal_day')
            if signal_day is None:
                assert action == 'margin_call'
            trigger = di[signal_day] if signal_day else d-1
            mark = float(panel['close'][trigger, j])
            assert price(mark)
            close_beyond += qty*(mark-original_stop)*(1-sell_fee)
            overnight += qty*(fill-mark)*(1-sell_fee)
        # Scheduled open sales execute first. A gap stop precedes adds, and a
        # stop touched later in the session includes any already-filled add.
        if hit and (d > hit[0] or (d == hit[0] and buy and hit[2])):
            continue
        if buy:
            remaining += qty
            shadow_invested += notional
            shadow_pnl -= notional*(1+buy_fee)
        else:
            remaining -= qty
            shadow_pnl += notional*(1-sell_fee)
    if hit and remaining > 1e-12*trade['executions'][0]['shares']:
        shadow_pnl += remaining*hit[1]*(1-sell_fee)
        earlier = hit[0] < end
    else:
        hit = None
    assert isclose((distance+close_beyond+overnight)/invested, actual, abs_tol=1e-10)
    assert hit or isclose(shadow_pnl/shadow_invested, actual, abs_tol=1e-10)
    return dict(actual=actual, first_width=original_stop/trade['fill']-1, distance=distance/invested,
                close_beyond=close_beyond/invested, overnight=overnight/invested,
                rested=shadow_pnl/shadow_invested, hit=int(hit is not None), earlier=int(earlier),
                gap=int(bool(hit and hit[2])), was_added=int(any(e['action'] == 'add' for e in trade['executions'])))


def loss_groups(ledger, row, panel, context, writer):
    fees = [row['settings'][k] for k in ('buy_cost', 'sell_cost')]
    groups = defaultdict(Counter)
    for trade in ledger['trades']:
        if trade['ret_invested'] >= 0 or trade['why'] == 'end':
            continue
        channel, reason = trade['channel'], trade['why']
        parts = loss_parts(trade, panel, context, *fees)
        writer.writerow(dict(leverage=ledger['leverage'], seed=ledger['seed'], code=trade['code'],
                             entry=trade['entry'], exit=trade['exit'], channel=channel, reason=reason, **parts))
        for a, b in (('all', 'all'), (channel, 'all'), ('all', reason), (channel, reason)):
            groups[f'{a}:{b}'].update(dict(n=1, **parts))
    return dict(groups)


def public_stops(context, panel):
    rows = []
    for leg in context['snap']['legs']:
        d, j = leg['first'], context['ci'][leg['code']]
        low = float(panel['low'][d, j])
        window = panel['low'][d+1:d+6, j]
        close = panel['close'][d+1:d+6, j]
        assert len(window) == 5 and np.all(np.isfinite(window + close)) and price(low)
        hit = stop_hit(panel, j, d+1, d+5, low)
        rows.append(dict(segment=leg['key'], anchor=leg['first_date'], stop=low,
                         first_hit=context['days'][hit[0]] if hit else None,
                         fill=hit[1] if hit else None, gap=bool(hit and hit[2]),
                         low_broke=bool(np.any(window < low)), close_broke=bool(np.any(close < low))))
    assert len(rows) == 28
    return rows


def measure_orders(context, stages, panel, features, original):
    dates = range(context['di'][ea.PERIOD[0]], context['di'][ea.PERIOD[1]]+1)
    book = Book({}, {}, {})
    for d in dates:
        f = features.eligible(panel, context['regime_cache'], stages.market, d, original['limits'])
        book.add(d, f['watch'], f)
    stream = StringIO(newline='')
    writer = csv.DictWriter(stream, HEADERS[ORDERS].split())
    writer.writeheader()
    touches = prior_orders(book, panel, features, context, stages, original['limits'], writer)
    stream.seek(0)
    stats = defaultdict(list)
    counts = Counter()
    segments = defaultdict(list)
    entry_gate = set()
    with gzip.open(E9/ORDERS, 'rt', newline='', encoding='utf-8') as archived:
        for row, ref in zip(csv.DictReader(stream), csv.DictReader(archived), strict=True):
            assert row == ref
            weak = bool(int(row['weak']))
            d, j = context['di'][row['day']], context['ci'][row['code']]
            weak_fixed = not features.cloc[d, j] >= .6
            for label, flag in (('E2E9', weak), ('CLoc0.6', weak_fixed)):
                group = label, 'weak' if flag else 'strong'
                counts[group] += 1
                if row['return5']:
                    stats[group].append(float(row['return5']))
            if row['segment']:
                segments[row['segment']].append(row)
                if int(row['early']):
                    entry_gate.add(row['segment'])
    groups = {label: {quality: dict(n=counts[label, quality], n5=len(stats[label, quality]),
                                  median5=median(stats[label, quality]))
                       for quality in ('weak', 'strong')} for label in ('E2E9', 'CLoc0.6')}
    first = {leg['key']: next((r['day'] for r in segments[leg['key']] if int(r['early'])), None)
             for leg in context['snap']['legs']}
    assert len(entry_gate) == sum(bool(v) for v in first.values())
    return dict(groups=groups, touches=touches, early=len(entry_gate), first=first)


def main():
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    started = perf_counter()
    seal, hashes = inputs()
    context, stages, panel, features, _, original = prepare()
    ea.Q.OUT = OUT
    assert context['pins'] == seal['pins']
    spans = segment_days(context)
    output = dict(inputs=hashes, pins=seal['pins'], accounts=[])
    output['public_stops'] = public_stops(context, panel)
    output['orders'] = measure_orders(context, stages, panel, features, original)
    rows = {key(row): row for row in ea.read_rows(E8/'accounts.jsonl')
            if row['arm'] == BASE and row['pool'] == 'full' and row['sort'] == 'PF1'}
    with gzip.open(OUT/'losses.csv.gz', 'xt', newline='', encoding='utf-8', compresslevel=3) as stream:
        writer = csv.DictWriter(stream, ('leverage', 'seed', 'code', 'entry', 'exit', 'channel', 'reason', *LOSS_FIELDS))
        writer.writeheader()
        for ledger in ea.read_rows(E8/'ledgers.jsonl.gz'):
            if key(ledger) not in rows:
                continue
            row = rows.pop(key(ledger))
            assert ea.Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
            output['accounts'].append(dict(leverage=row['leverage'], seed=row['seed'],
                expectation=closed_returns(ledger, spans, context),
                losses=loss_groups(ledger, row, panel, context, writer)))
    assert not rows and len(output['accounts']) == 22
    output.update(seconds=perf_counter()-started, peak_rss_mib=pools.peak_rss(),
                  losses_sha256=ea.Q.sha(OUT/'losses.csv.gz'))
    pools.DUMP(OUT/'measurement.json', output)
    print('Measured', len(output['accounts']), 'archived accounts, entry gate', output['orders']['early'],
          'of 28, peak RSS', output['peak_rss_mib'], 'MiB', flush=True)


if __name__ == '__main__':
    main()
