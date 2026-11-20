"""Measure E8-c execution timing from sealed selection-period ledgers."""

from collections import Counter
import csv
from functools import cache
import gzip
from itertools import product
import json
from math import fsum, isclose, isfinite
import os
from pathlib import Path
import resource
import sys
from time import perf_counter

import numpy as np

from studies.martin_luk.flow.rounds.E2E5.attribution import segment_days
from studies.martin_luk.flow.rounds.E2E19 import run as e19
from studies.martin_luk.flow.rounds.KN1.run import coverage_origin
from studies.martin_luk.flow.rounds.VR1 import run as vr
from studies.trader_replication import funnel, standard_indicators as si
from studies.trader_replication.contract import Manifest, compare

ROOT = Path(__file__).resolve().parent
OUT = e19.OUT.with_name('cp1')
PERIOD = e19.ea.PERIOD
LEVELS = ('L2.8', 'L1')
CASES = set(product(LEVELS, range(11)))
BUCKETS = ('<0.1', '[0.1,0.3)', '≥0.3')
GROUPS = {'all': BUCKETS, **{b: (b,) for b in BUCKETS},
          '≥0.1': BUCKETS[1:]}
ARCHIVES = (e19.E8, e19.OUT)
PREREG = 'PREREG_CN.md'
ea = e19.ea


def identity(row):
    return row['leverage'], row['seed']


def wanted(row):
    return (row['arm'], row['pool'], row['sort'], row['fold']) == ('E8-c', 'full', 'PF1', 'pooled') and identity(row) in CASES


def guard_dates(days, begin=PERIOD[0]):
    if any(not isinstance(day, str) or not begin <= day <= PERIOD[1] for day in days):
        raise ValueError('Date outside the frozen selection period')


def check_period(ledger):
    days = ledger['curve']['days']
    guard_dates(days)
    assert (days[0], days[-1]) == PERIOD and days == sorted(set(days))
    for trade in ledger['trades']:
        guard_dates((trade['signal_day'], trade['entry'], trade['exit']))
        for event in trade['executions']:
            guard_dates([event[k] for k in ('time', 'signal_day', 'proof_day') if event.get(k)])


def bucket(value):
    return BUCKETS[0] if value < .1 else BUCKETS[1] if value < .3 else BUCKETS[2]


def known_price(value):
    return isfinite(value) and value > 0


def setup_room(panel, f, p, j):
    """Price distances in each historical setup day's own prior ADR."""
    rooms, quiet_volume = [], []
    h, l, c, v, e9, e21 = (panel[name][:, j] for name in ('high', 'low', 'close', 'volume', 'e9', 'e21'))
    for d in range(p-4, p+1):
        scale = float(c[d-1]) * float(f.adr[d-1, j])
        if not known_price(scale):
            continue
        inside = min(float(h[d-1]-h[d]), float(l[d]-l[d-1])) / scale
        touch = max(min(float(ema[d]-l[d]), float(c[d]-ema[d])) for ema in (e9, e21)) / scale
        quiet = (float(l[d]) * (1+.8*float(f.adr[d-1, j])) - float(h[d])) / scale
        v20 = float(f.v20[d-1, j])
        vol = .8-float(v[d])/v20 if known_price(v20) else None
        if vol is not None and isfinite(vol):
            quiet_volume.append(vol)
        options = [x for x in (inside, touch, quiet if vol is not None and vol >= 0 else None)
                   if x is not None and isfinite(x)]
        if options:
            rooms.append(max(options))
    assert f.recent_setup[p, j] and rooms and max(rooms) >= -1e-5
    return max(0., max(rooms)), max(quiet_volume, default=None)


def signal_reader(context, stages, panel, f, limits, below):
    days, di, ci = (context[k] for k in ('days', 'di', 'ci'))
    market = stages.market
    c, h, l, o, v, fast = (panel[k] for k in ('close', 'high', 'low', 'open', 'volume', 'e9'))
    region = context['regime_cache']
    spans = segment_days(context)
    bars = {name: vr.selection_bars(path, days) for name, path in e19.INDEX_FILES.items()}
    scores = np.mean([vr.kn4.pf0.stage(**bars[k])[0] for k in ('QQQ', 'SPY')], axis=0)
    idx_room = {}
    for name, sign in below.items():
        b = bars[name]
        line = si.ema(b['close'], 50)
        with np.errstate(all='ignore'):
            idx_room[name] = (b['close']-line)/(b['close']*si.roll(si.divide(b['high'], b['low'])-1, 20))
        nights = slice(di[PERIOD[0]]-1, -1)
        assert np.isfinite(idx_room[name][nights]).all(), name
        assert np.array_equal(idx_room[name][nights] < 0, sign[nights]), name

    @cache
    def nightly_thresholds(p):
        cutoffs = []
        with np.errstate(all='ignore'):
            for length in (60, 126):
                change = c[p]/c[p-length]-1
                cutoffs.append(float(np.quantile(change[np.isfinite(change)], limits['strength'],
                                                 method='inverted_cdf')))
        return cutoffs

    @cache
    def read(day, code, channel):
        d, j = di[day], ci[code]
        p = d-1
        adr = float(f.adr[p, j])
        previous, close = float(c[p, j]), float(c[d, j])
        high, low, opening, volume = (float(a[d, j]) for a in (h, l, o, v))
        assert all(known_price(x) for x in (adr, previous, close, low, opening))
        assert low <= close <= high and isfinite(volume)
        unit = previous*adr
        ep = channel == 'B'
        assert ep or channel == 'A'
        cutoff = (.75 if market[p] == 0 else .70 if ep else .60)
        market_score = float(scores[p])
        assert (market_score < -.5) == (market[p] == 0)
        cloc = (close-(low+cutoff*(high-low)))/unit
        high_break = (high-float(h[p, j]))/unit
        atr, v20 = float(f.atr[p, j]), float(f.v20[p, j])
        ep_open = (opening-previous-1.5*atr)/unit
        ep_volume = volume/v20-1.5 if known_price(v20) else None
        stop = min(low, close-1.5*atr) if ep else low
        assert float(f.cloc[d, j]) >= cutoff-1e-7 and cloc >= -1e-5
        assert 0 < stop < close
        if ep:
            assert ep_open >= -1e-5 and ep_volume is not None and ep_volume >= -1e-5
        else:
            assert high_break > 0
            assert not (ep_open > 1e-5 and ep_volume is not None and ep_volume > 1e-5
                        and float(f.cloc[d, j]) > (.75 if market[p] == 0 else .7)+1e-7)
        touch_room, shape_room, quiet_volume = None, None, None
        if not ep:
            touch = (previous/float(fast[p, j])-1)/adr
            touch_room = min(touch+.8, .6-touch)
            assert touch_room >= -1e-5
            shape_room, quiet_volume = setup_room(panel, f, p, j)
        strong = []
        for length, level in zip((60, 126), nightly_thresholds(p), strict=True):
            base = float(c[p-length, j])
            if known_price(base):
                strong.append(float(c[p, j]/c[p-length, j]-1)-level)
        relative_strength = max(strong, default=None)
        pool_strength = relative_strength/adr if relative_strength is not None else None
        pool_act_v = float(f.v5[p, j])/v20-1.2 if known_price(v20) else None
        pool_act_stage = max(float(region.stock_score[p, j]), float(region.theme_score[p, j]))+.5
        pool_turnover = float(f.tv20[p, j])/30_000_000-1
        pool_adr = min(adr-limits['adr_low'], limits['adr_high']-adr)/adr
        assert pool_turnover >= -1e-6 and pool_adr >= -1e-6
        assert ((pool_strength is not None and pool_strength >= -1e-5) or
                (pool_act_v is not None and pool_act_v >= -1e-6 and pool_act_stage >= -1e-6))
        margin = max(0., cloc) if ep else max(0., min(cloc, high_break))
        next_open = float(o[d+1, j]) if d+1 < len(days) else None
        if next_open is not None and not known_price(next_open):
            next_open = None
        return dict(bucket=bucket(margin), margin=margin, signal_inside=d in spans.get(code, ()),
                    close=close, next_open=next_open, stop=stop, close_above_pdh=(close-float(h[p, j]))/unit,
                    high_break=high_break if not ep else None, cloc_room=cloc,
                    binding='cloc' if ep or cloc <= high_break else 'high_break',
                    near_ema9=touch_room, shape_room=shape_room, quiet_volume=quiet_volume,
                    ep_open=ep_open if ep else None, ep_volume=ep_volume if ep else None,
                    pool_adr=pool_adr, pool_turnover=pool_turnover, pool_strength=pool_strength,
                    pool_active_volume=pool_act_v, pool_active_stage=pool_act_stage,
                    phase=int(market[p]), bear_stage_room=market_score+.5,
                    qqq_room=float(idx_room['QQQ'][p]), iwm_room=float(idx_room['IWM'][p]),
                    stop_width=(close-stop)/unit)

    return read


def check_return(ledger, account):
    compounded = ledger['curve']['equity'][-1]-1
    fee = account['settings']['sell_cost']
    pnl = fsum(net_pnl(t, fee) for t in ledger['trades'])
    error = abs(pnl-ledger['margin']-compounded)
    assert error < 1e-9 and isclose(compounded, account['summary']['compound'], abs_tol=1e-12)
    return error


def net_pnl(trade, fee):
    terminal = trade['executions'][-1]
    if terminal['action'] == 'end':
        return trade['pnl'] + fee*terminal['shares']*terminal['price']
    return trade['pnl']


def outcome(trade):
    if trade['why'] == 'end':
        return 'mark'
    return 'win' if trade['pnl'] > 0 else 'loss' if trade['pnl'] < 0 else 'flat'


def trades_by_signal(ledger, account, signal):
    delayed = ledger['delayed']
    gate = {row['day']: row for row in ledger['gate']}
    entries = {(r['day'], r['code']): r for r in ledger['entries']}
    day_counts = Counter(t['entry'] for t in ledger['trades'])
    result = {}
    assert len(entries) == len(ledger['trades'])
    for t in ledger['trades']:
        day, code, channel = (t[k] for k in ('signal_day', 'code', 'channel'))
        s = signal(day, code, channel)
        first = t['executions'][0]
        entry = entries[t['entry'], code]
        status = gate[t['entry']]
        assert t['side'] == 1 and (day, code) not in result
        assert first['action'] == 'entry' and first['time'] == t['entry'] and first['price'] == t['fill']
        assert entry['phase'] == ('open' if delayed else 'close') and (day < t['entry'] if delayed else day == t['entry'])
        assert t['fill'] == s['next_open' if delayed else 'close'] and t['stop'] == s['stop'] < t['fill']
        assert status['entries'] == day_counts[t['entry']] <= status['max_new']
        if not delayed:
            assert status['index_below'] == int(s['qqq_room'] < 0)+int(s['iwm_room'] < 0)
            assert t['exit'] > day or t['why'] == 'end'
        result[day, code] = dict(trade=t, channel=channel, signal=s, outcome=outcome(t), fill=t['fill'],
                                 weight=entry['weight'], shares=first['shares'],
                                 pnl=net_pnl(t, account['settings']['sell_cost']),
                                 invested_return=t['ret_invested'] if t['why'] != 'end' else None,
                                 slots=status['max_new']-status['entries'], gate=status['index_below'])
    return result


def halves(ledger, trades, context, account):
    legs = context['snap']['legs']
    totals = {}
    with coverage_origin(context, PERIOD[0]):
        for name, buckets in GROUPS.items():
            subset = [r['trade'] for r in trades.values() if r['signal']['bucket'] in buckets]
            coverage = funnel.effective_coverage(context['A'], dict(ledger, trades=subset), legs)
            assert len(coverage) == 28 and all(r['capture'] is not None for r in coverage)
            totals[name] = [r['key'] for r in coverage if r['capture'] >= .5]
            if name == 'all':
                assert all(isclose(r['capture'], account['captures'][r['key']]['capture'], abs_tol=1e-10)
                           for r in coverage)
                assert len(totals[name]) == account['summary']['half']
    return totals


def pair_rows(close, next_open):
    assert close['mask_sha256'] == next_open['mask_sha256'] and close['settings'] == next_open['settings']
    manifests = [(Manifest.from_dict(row['manifest']), row['summary']) for row in (close, next_open)]
    result = {k: compare(*manifests, lambda r: r[k]) for k in ('v4', 'compound', 'half')}
    assert all(r['kind'] == 'diagnostic' and r['delta'] is None for r in result.values())
    return result


def combined_rows(key, close, delayed):
    level, seed = key
    for day, code in sorted(close.keys() | delayed.keys()):
        a, b = close.get((day, code)), delayed.get((day, code))
        sample = a or b
        if a and b:
            assert a['channel'] == b['channel'] and a['signal'] == b['signal']
        s = sample['signal']
        next_open = s['next_open']
        availability = ('missing' if next_open is None else 'at_or_below_stop' if next_open <= s['stop'] else 'valid')
        gap = next_open/s['close']-1 if next_open is not None else None
        yield dict(level=level, seed=seed, day=day, code=code, channel=sample['channel'],
                   match='both' if a and b else 'close_only' if a else 'next_only',
                   outcome=sample['outcome'], availability=availability, gap=gap,
                   gap_pnl=gap*s['close']*a['shares'] if a and gap is not None else None,
                   close_pnl=a['pnl'] if a else None, next_pnl=b['pnl'] if b else None,
                   close_return=a['invested_return'] if a else None,
                   close_weight=a['weight'] if a else None, next_weight=b['weight'] if b else None,
                   slots=sample['slots'], gate=sample['gate'], **s)


def load_accounts(directory):
    rows = {}
    for row in ea.read_rows(directory/e19.ACCOUNTS):
        assert tuple(row['manifest']['period']) == PERIOD
        if wanted(row):
            k = (*identity(row), row['delayed'])
            assert k not in rows
            rows[k] = row
    assert set(rows) == {(*key, timing) for key in CASES for timing in ((False, True) if directory == e19.OUT else (False,))}
    return rows


def sealed_ledgers(directory, rows):
    remaining = set(rows)
    for ledger in ea.read_rows(directory/e19.LEDGERS):
        check_period(ledger)
        if not wanted(ledger):
            continue
        k = (*identity(ledger), ledger['delayed'])
        remaining.remove(k)
        assert ea.Q.digest([ledger['trades'], ledger['curve']]) == rows[k]['ledger_sha256'] == ledger['sha256']
        yield k, ledger
    assert not remaining


def main():
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1' and not sys.flags.optimize
    e19.require_systemd_limits()
    started = perf_counter()
    assert (ROOT/PREREG).read_bytes() == (OUT/PREREG).read_bytes()
    archives = {p: ea.reading(p/'manifest.json') for p in ARCHIVES}
    # VR1 enforces unbuffered, date-bounded reads before locking mixed-period files.
    context, stages, panel, f, _, original, below = vr.prepare()
    ea.Q.OUT = OUT
    guard_dates(context['days'], begin='2023-01-01')
    assert all(s['pins'] == context['pins'] for s in archives.values())
    signal = signal_reader(context, stages, panel, f, original['limits'], below)
    close_accounts, timing_accounts = map(load_accounts, ARCHIVES)
    references = {}
    cash_error = 0.
    for k, ledger in sealed_ledgers(e19.OUT, timing_accounts):
        account = timing_accounts[k]
        cash_error = max(cash_error, check_return(ledger, account))
        if k[-1]:
            references[k[:2]] = (trades_by_signal(ledger, account, signal), ledger['margin'])
        else:
            original_account = close_accounts[k]
            assert all(original_account[name] == account[name] for name in
                       ('summary', 'captures', 'ledger_sha256', 'mask_sha256'))
    results = []
    filename = OUT/'trades.csv.gz'
    with gzip.open(filename, 'xt', newline='', encoding='utf-8', compresslevel=3) as stream:
        writer = None
        for k, ledger in sealed_ledgers(e19.E8, close_accounts):
            close = close_accounts[k]
            cash_error = max(cash_error, check_return(ledger, close))
            next_open = timing_accounts[(*k[:2], True)]
            delayed, delayed_margin = references.pop(k[:2])
            trades = trades_by_signal(ledger, close, signal)
            for row in combined_rows(k[:2], trades, delayed):
                if writer is None:
                    writer = csv.DictWriter(stream, fieldnames=list(row))
                    writer.writeheader()
                writer.writerow(row)
            results.append(dict(level=k[0], seed=k[1], close=close['summary'], next=next_open['summary'],
                                close_margin=ledger['margin'], next_margin=delayed_margin,
                                halves=halves(ledger, trades, context, close),
                                contract=pair_rows(close, next_open)))
    assert not references and len(results) == 22
    hashes = {}
    for p, seal in archives.items():
        for name in (e19.ACCOUNTS, e19.LEDGERS):
            path = p/name
            hashes[str(path)] = ea.Q.sha(path)
            assert hashes[str(path)] == seal['outputs'][name]
    digest = ea.Q.sha(filename)
    prefixes = {name: vr.index_prefix(path)[2] for name, path in e19.INDEX_FILES.items()}
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024
    record = dict(accounts=results, cash_error=cash_error, pins=context['pins'], inputs=hashes,
                  index_prefix_bytes=prefixes, last_session=context['days'][-1],
                  prereg_sha256=ea.Q.sha(ROOT/PREREG), trades_sha256=digest,
                  distinct_signals=signal.cache_info().currsize, peak_rss_mib=peak,
                  seconds=perf_counter()-started)
    with (OUT/'measurement.json').open('x', encoding='utf-8') as stream:
        json.dump(record, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')
    print(f'{len(results)} paired accounts. {record["distinct_signals"]} distinct signals. {peak:.1f} MiB RSS.', flush=True)


if __name__ == '__main__':
    main()
