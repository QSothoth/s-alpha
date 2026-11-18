"""Extract previous-close daily and completed-week features for PF0."""
from collections import defaultdict
import csv
from datetime import date
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import resource
import sys

import numpy as np

from studies.martin_luk import rflow_likelihood as likelihood
from studies.martin_luk.flow import js_regime, r029_diagnose, r036_benchmark
from studies.martin_luk.flow.rounds.DK1.structure import week_ends
from studies.martin_luk.flow.rounds.DN1 import run as dn
from studies.trader_data.symbols import full_code, match
from studies.trader_replication import standard_indicators as si
from studies.trader_screens.screens import rolling

OUT = Path('/root/replication-jobs/pf0')
ROOT = Path('/opt/opend-us-options/data')
YEARS = ('2024', '2025')
ETF = ('SMH', 'XLF', 'XLE', 'XLU', 'GDX', 'JETS', 'IBIT')
INDEX_FILES = {
    'QQQ': ROOT/'martin-luk-benchmarks-v1/US.QQQ.csv',
    'SPY': ROOT/'sv2-stock-raw/kday/SPY.csv',
    **{name: ROOT/'preopen-us-xsec-v1/daily'/f'{name}.csv' for name in ETF},
}
EXCLUDED = {'iv_pct', 'option_rvol20', 'earn_days', 'avwap_earnings_distance_adr',
    'h4_momentum', 'h4_stack', 'h4_coil', 'h4_history', 'iv_percentile252',
    'iv_minus_hv', 'put_call_volume_ratio', 'put_call_oi_ratio', 'option_oi_change5_pct',
    'earnings_gap_pct', 'potent_days20'}
STANDARD = tuple(k for k in si.V1_1_NAMES if k not in EXCLUDED)
WEEKLY = {k for k in STANDARD if 'week' in k} | {'weinstein_stage'}
CROSS = (set(si.V1_CROSS_SECTION_NAMES) & set(STANDARD)) | {
    'theme_peers_scope', 'theme_peers_moving', 'theme_peer_ret5', 'theme_peer_ret1'}
EXTRAS = ('best_prior60_gain_pct', 'low20_lift', 'drawdown5_adr')
STAGES = ('market_stage', 'etf_stage', 'stock_stage')
NAMES = STANDARD + EXTRAS + STAGES
BARS = dict(o='open', h='high', l='low', c='close', v='volume', t='turnover', raw_c='raw_close')
AUDIT = {'US.PL', 'US.IONQ', 'US.QBTS', 'US.RGTI', 'US.SOUN'}


def etf_bars(path, days):
    fields = ('close', 'high', 'low')
    with path.open('rb') as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
        header = next(csv.reader([data[:data.find(b'\n')].decode().strip()]))
        rows = {}
        for item in re.finditer(rb'(?m)^[^\n]*?(202[345]-\d\d-\d\d)', data):
            end = data.find(b'\n', item.start())
            row = next(csv.reader([data[item.start():end if end >= 0 else len(data)].decode()]))
            key = item[1].decode()
            assert key not in rows
            rows[key] = [float(row[header.index(k)]) for k in fields]
    values = np.array([rows.get(d, [np.nan]*len(fields)) for d in days])
    return dict(zip(fields, values.T, strict=True))


def stage(close, high, low):
    adr = si.roll(si.divide(high, low)-1, 20)*100
    return js_regime.stage(close, high, low, adr)


def states(score):
    out = js_regime.states(np.asarray(score), None).astype(np.float32)
    out[out == 255] = np.nan
    return out


def targets(snap, rows, codes, dk2):
    sessions = {d: i for i, d in enumerate(snap['calendar'])}
    segments = {}
    active = defaultdict(set)
    for g in snap['legs']:
        first, peak, key = g['first'], g['peak'], g['key']
        name = match(g['code'], codes) or g['code']
        window = range(first, (first+peak)//2+1)
        unchanged = dk2[key]
        assert (name, snap['calendar'][first], snap['calendar'][window[-1]]) == (
            unchanged['code'], unchanged['start'], unchanged['midpoint'])
        segments[key] = dict(code=name, indices=list(window))
        for d in window:
            active[d].add(name)
    ledger = defaultdict(set)
    for row in rows:
        if row['side'] == 'long' and row['entry_date']:
            code = match(row['ticker'], codes) or full_code(row['ticker'], 'us')
            ledger[sessions[row['entry_date']]].add(code)
    assert len(segments) == len(dk2) == 28
    union = {d: active.get(d, set()) | ledger.get(d, set()) for d in sorted(active.keys() | ledger.keys())}
    return segments, active, ledger, union


def stock_values(arrays, qqq):
    c, h, low = (arrays[k] for k in ('c', 'h', 'l'))
    with np.errstate(all='ignore'):
        values = si.per_stock(arrays, qqq)
        ret = 100*(si.divide(c, si.lag(c, 60))-1)
        historical = np.full(len(c), np.nan)
        for t in range(10, len(c)):
            part = ret[max(0, t-250):t-9]
            if np.isfinite(part).any():
                historical[t] = np.nanmax(part)
        values.update(best_prior60_gain_pct=historical, low20_lift=si.divide(c, si.roll(c, 20, 'min'))-1,
            drawdown5_adr=si.divide(100*(si.divide(si.lag(si.roll(h, 5, 'max')), c)-1),
                                   si.lag(values['adr20_pct'])),
            stock_stage=states(stage(c, h, low)[0]))
        values['price'] = arrays['raw_c']
    return values


def etf_stage(closes, etfs, etf_states, prior):
    with np.errstate(all='ignore'):
        stock = np.diff(np.log(closes[prior-60:prior+1]), axis=0).T
        basket = np.diff(np.log(etfs[prior-60:prior+1]), axis=0).T
        correlations = []
        for i, x in enumerate(basket):
            valid = np.isfinite(stock) & np.isfinite(x)
            a, b = np.where(valid, stock, 0.), np.where(valid, x, 0.)
            n = valid.sum(axis=1)
            cov = (a*b).sum(axis=1)-a.sum(axis=1)*b.sum(axis=1)/n
            var_a = (a*a).sum(axis=1)-a.sum(axis=1)**2/n
            var_b = (b*b).sum(axis=1)-b.sum(axis=1)**2/n
            corr = cov / np.sqrt(var_a*var_b)
            correlations.append(np.where((n >= 40) & np.isfinite(etf_states[i, prior]) &
                                         np.isfinite(corr), corr, -np.inf))
    correlations = np.stack(correlations)
    best = np.argmax(correlations, axis=0)
    valid = correlations[best, np.arange(len(best))] >= .3
    return np.where(valid, etf_states[best, prior], np.nan), np.where(valid, best, -1)


def eligible(panel, t, turnover):
    arrays = panel['o'][t], panel['h'][t], panel['l'][t], panel['c'][t], panel['v'][t]
    valid = np.logical_and.reduce([np.isfinite(a) & (a > 0) for a in arrays])
    return valid & (panel['raw_c'][t] >= 2.) & (turnover[t] >= 10e6)


def build(snap, panel, union, benchmark):
    days = snap['calendar']
    ixs = np.array(list(union))
    p = ixs-1
    week = week_ends(days)
    completed = week[np.searchsorted(week, p, side='right')-1]
    with np.errstate(all='ignore'):
        turnover = rolling(panel['t'], 20, 'mean')
    assert min(p) >= 60 and max(p) < len(days)-1 and np.all(completed <= p)
    n, m = len(ixs), len(panel['codes'])
    columns = [np.flatnonzero(eligible(panel, t, turnover)) for t in p]
    offsets = np.r_[0, np.cumsum(list(map(len, columns)))]
    lookup = np.full((n, m), -1, np.int32)
    for i, cols in enumerate(columns):
        lookup[i, cols] = np.arange(offsets[i], offsets[i+1])
    del turnover
    width = int(offsets[-1])
    # Only labelled sessions are materialized. This is features × eligible stock-days.
    assert width*len(NAMES)*4 < 350 * 1024**2
    values = np.full((len(NAMES), width), np.nan, np.float32)
    fi = {name: i for i, name in enumerate(NAMES)}
    qqq = benchmark['QQQ']['close']
    partial_days = days[:max(p)+1]
    stock_fields = [k for k in NAMES if k not in CROSS | {'market_stage', 'etf_stage'}]
    prefixes = []
    for j, code in enumerate(panel['codes']):
        used = np.flatnonzero(lookup[:, j] >= 0)
        if not len(used):
            continue
        arrays = {k: panel[k][:len(partial_days), j] for k in BARS}
        arrays['days'] = partial_days
        features = stock_values(arrays, qqq[:len(partial_days)])
        out_rows = lookup[used, j]
        for k in stock_fields:
            lagged = completed if k in WEEKLY else p
            values[fi[k], out_rows] = features[k][lagged[used]]
        if code in AUDIT:
            audit_day = next(d for d in ixs if code in union[d] and lookup[np.searchsorted(ixs, d), j] >= 0)
            u = int(np.searchsorted(ixs, audit_day))
            end = int(p[u]+1)
            prefix = stock_values({k: a[:end] for k, a in arrays.items()}, qqq[:end])
            for k in stock_fields:
                t = completed[u] if k in WEEKLY else p[u]
                np.testing.assert_allclose(prefix[k][t], features[k][t], rtol=1e-6, atol=1e-8,
                                           equal_nan=True, err_msg=f'{code} {k}')
            prefixes.append(dict(code=code, decision=days[audit_day], cutoff=days[end-1],
                                 week=days[completed[u]], columns=len(stock_fields)))
        if j % 256 == 0:
            print('stock features', j, 'of', m, flush=True)
    assert {item['code'] for item in prefixes} == AUDIT

    co = panel['c']
    etfs = np.column_stack([benchmark[k]['close'] for k in ETF])
    etf_states = np.stack([states(stage(**benchmark[k])[0]) for k in ETF])
    market = states(np.mean([stage(**benchmark[k])[0] for k in ('QQQ', 'SPY')], axis=0))
    choices = np.full(width, -1, np.int8)
    for i, (prior, cols) in enumerate(zip(p, columns, strict=True)):
        lo = max(0, prior-252)
        sl = slice(offsets[i], offsets[i+1])
        win = slice(lo, prior+1)
        with np.errstate(all='ignore'):
            xs = si.cross_section(co[win].T, panel['h'][win].T, panel['l'][win].T, rows=cols,
                                  block_size=64)
        for k in CROSS:
            values[fi[k], sl] = xs[k]
        values[fi['market_stage'], sl] = market[prior]
        values[fi['etf_stage'], sl], choices[sl] = etf_stage(co[:, cols], etfs, etf_states, prior)
        if i % 32 == 0:
            dn.resources(OUT)
            print('cross section', i, 'of', n, flush=True)
    return dict(values=values, lookup=lookup, offsets=offsets, ixs=ixs, p=p, completed=completed,
                choices=choices, prefixes=prefixes)


def main():
    assert os.environ.get('RFLOW_SELECTION_ONLY') == '1'
    dn.resources(OUT)
    directory, snap = r029_diagnose.inputs()
    days = snap['calendar']
    q = dn.harness.J.Q
    dg = q.read(Path(__file__).parents[1]/'R036_EXEC/preflight.json')['frozen_inputs']
    panelpath = Path(snap['panel'])
    assert panelpath.is_relative_to(directory) and days[-1] == '2025-12-31'
    for path in (directory/'selection-inputs.json', *(panelpath/f'{k}.npy' for k in (*BARS.values(), 'days', 'codes'))):
        assert q.sha(path) == dg[str(path.relative_to(directory))], path.name
    benchmark = {k: etf_bars(path, days) for k, path in INDEX_FILES.items()}
    index_hashes = {k: hashlib.sha256(np.stack(tuple(data.values())).tobytes()).hexdigest()
                    for k, data in benchmark.items()}
    assert all(np.isfinite(benchmark[k]['close']).all() for k in ('QQQ', 'SPY'))
    rows, ledger_digest = r036_benchmark.ledger()
    dk2 = q.read(OUT.parent/'dk2/upstream.json')['choices']['DK2-a']['cases']
    with (OUT/'separability.json').open('w') as output:
        r029_diagnose.OUT = OUT
        r029_diagnose.guard(directory)
        panel = {k: np.load(panelpath/f'{field}.npy', mmap_mode='r')[:len(days)] for k,field in BARS.items()}
        panel['codes'] = list(map(str, np.load(panelpath/'codes.npy', mmap_mode='r')))
        assert list(map(str, np.load(panelpath/'days.npy', mmap_mode='r')[:len(days)])) == days
        segments, active, ledger, union = targets(snap, rows, panel['codes'], dk2)
        result = build(snap, panel, union, benchmark)
        from .models import evaluate
        summary = evaluate(result, days, panel['codes'], union, segments, active, ledger)
        summary.update(index_hashes=index_hashes, input_sha256=dg, ledger_sha256=ledger_digest,
                       prefixes=result['prefixes'], rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)
        dn.write_row(output, summary)
        print('peak RSS MiB', summary['rss_mib'], flush=True)


if __name__ == '__main__':
    main()
