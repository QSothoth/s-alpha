"""Replay the three DN1 daily-bar policies against one frozen US opportunity pool."""
import argparse
from collections import Counter, defaultdict
from dataclasses import asdict, replace
from datetime import date
import gzip
import math
from pathlib import Path
import resource
import shutil
import statistics
import time
from unittest.mock import patch

import json
import numpy as np

from studies.martin_luk import rflow_evaluator as evaluator
from studies.martin_luk.flow import js1_concentration, js_harness as harness
from studies.trader_data.symbols import match
from studies.trader_replication import system
from studies.trader_replication.contract import Manifest, compare

OUT = Path('/root/replication-jobs/dn1')
ARMS = {'DN0': '', 'DN-a': 'structure', 'DN-b': 'ema'}
STOPS = {'stop', 'stop_day0', 'gap_stop', 'close_stop'}
YEARS = ('2024', '2025')
SEEDS = tuple(range(11))


def write_row(stream, data):
    print(json.dumps(data, ensure_ascii=False, allow_nan=False), file=stream, flush=True)


def long_order(A, d, order, mode, group, *, structure_adr_mult=1.):
    """Use the completed signal bar and prior bar. A risk cap may reject the order."""
    priority, j, side, _, _, kind = order[:6]
    fill = float(A['close'][d, j])
    low = float(A['low'][d, j])
    previous_low = float(A['low'][d-1, j])
    adr = float(A['adr'][d-1, j]) / 100
    required = (fill, low, previous_low) if mode else (fill, low)
    if not mode or structure_adr_mult is not None:
        required += (adr,)
    if not all(math.isfinite(v) and v > 0 for v in required) or low > fill:
        return None
    stop = min(low, previous_low) if mode else min(low, .99 * fill)
    cap = (1. if structure_adr_mult is None else adr * structure_adr_mult) if mode else min(.03, adr / 2)
    if not 0 < (fill-stop)/fill <= cap + 1e-12:
        return None
    priority = (priority[0], (group, *priority[1]))
    size = (None, .30, *order[9:]) if mode else order[7:]
    return (priority, j, side, fill, stop, kind, None, *size)


def order_filters(A, gate, mode, mask, excluded):
    deferred = []
    rejected = Counter()
    eligible, retries = gate.eligible, gate.retries
    excluded = {y: gate.ci[code] for y, code in excluded.items()}

    def allowed(d, j):
        return j != excluded.get(gate.days[d][:4]) and (mask is None or not mask[d, j])

    gate.eligible = lambda d, night=False: [j for j in eligible(d, night) if allowed(d, j)]
    gate.retries = lambda d, positions, night: [j for j in retries(d, positions, night) if allowed(d, j)]

    def morning(d, orders, positions, trades):
        orders = gate.morning(d, orders, positions, trades)
        deferred[:] = [e for e in orders if e[2] > 0 and allowed(d, e[1])]
        return [e for e in orders if e[2] < 0 and allowed(d, e[1])]

    def close(d, orders, positions, trades):
        batches = deferred, gate.close(d, orders, positions, trades)
        translated = []
        for group, batch in enumerate(batches):
            for order in batch:
                if not allowed(d, order[1]):
                    continue
                entry = long_order(A, d, order, mode, group)
                if entry is None:
                    rejected['stop_rejected'] += 1
                else:
                    translated.append(entry)
        return translated

    return morning, close, rejected


def sample(positions):
    if not positions:
        return None
    return [float(x) for x in np.quantile(positions, [0, .25, .5, .75, .9, 1])]


def behavior(A, trades, di, ci):
    rows = {}
    for label, side in (('all', 0), ('long', 1), ('short', -1)):
        group = [t for t in trades if not side or t['side'] == side]
        closed = [t for t in group if t['why'] != 'end']
        widths = []
        atr_widths = []
        for t in group:
            width = abs(t['stop'] - t['fill'])
            widths.append(width/t['fill'])
            atr = system.daily_atr(A['high'], A['low'], A['close'], di[t['entry']]-1, ci[t['code']])
            if math.isfinite(atr) and atr > 0:
                atr_widths.append(width/atr)
        hold = [t['days'] for t in closed]
        yearly = {}
        for year in YEARS:
            entered = [t for t in group if t['entry'].startswith(year)]
            exits = [t for t in closed if t['entry'].startswith(year)]
            yearly[year] = dict(entries=len(entered), win=sum(t['pnl'] > 0 for t in exits) / len(exits) if exits else None)
        rows[label] = dict(n=len(group), closed=len(closed), censored=len(group)-len(closed),
            holding=sample(hold), holding_hist=[sum(lo <= d <= hi for d in hold)
                for lo, hi in ((0, 0), (1, 1), (2, 3), (4, 7), (8, 14), (15, math.inf))],
            stop_rates=[sum(t['days'] <= n and t['why'] in STOPS for t in closed) / len(closed)
                        for n in range(4)] if closed else None,
            early_with_ema=sum(t['days'] <= 3 and t['why'] in STOPS | {'trail', 'trail_open'} for t in closed)
                           / len(closed) if closed else None,
            width=statistics.fmean(widths) if widths else None,
            width_atr=statistics.fmean(atr_widths) if atr_widths else None, atr_count=len(atr_widths),
            winners_5r=sum(t['r'] >= 5 for t in closed), years=yearly, exits=dict(Counter(t['why'] for t in closed)))
    return rows


def period_results(curve):
    periodic = {'week': {}, 'month': {}, 'year': {}}
    peak = 1.
    max_drawdown = 0.
    for day, equity in zip(curve['days'], curve['equity'], strict=True):
        iso = date.fromisoformat(day).isocalendar()
        for period, key in (('week', f'{iso.year}-W{iso.week:02}'), ('month', day[:7]), ('year', day[:4])):
            periodic[period][key] = equity
        peak = max(equity, peak)
        max_drawdown = min(max_drawdown, equity / peak - 1)
    for marks in periodic.values():
        previous = 1.
        for k, mark in marks.items():
            marks[k] = mark / previous - 1
            previous = mark
    return dict(returns=periodic, drawdown=max_drawdown, cumulative=curve['equity'][-1]-1.)


def capital(A, account, context):
    changes = defaultdict(Counter)
    trades, curve = account['trades'], account['curve']
    for t in trades:
        if t['side'] > 0:
            j = context['ci'][t['code']]
            for e in t['executions']:
                if e['action'] != 'end':
                    sign = 1 if e['action'] in ('entry', 'add') else -1
                    changes[e['time']][j] += e['shares'] * sign
    active = defaultdict(set)
    legs = context['snap']['legs']
    days, columns = context['days'], context['ci']
    for g in legs:
        if g['code'] in columns:
            for d in range(g['first'], g['peak']+1):
                active[days[d]].add(columns[g['code']])
    held = Counter()
    segment, total = 0., 0.
    daily_max, over_cap = 0., 0
    for day, equity in zip(curve['days'], curve['equity'], strict=True):
        held.update(changes[day])
        held = +held
        d = context['di'][day]
        for j, shares in held.items():
            if shares <= 1e-12:
                continue
            price = float(A['close'][d, j])
            if not math.isfinite(price) or price <= 0:
                prior = A['close'][:d, j]
                price = float(prior[np.flatnonzero(np.isfinite(prior) & (prior > 0))[-1]])
            weight = shares*price/equity
            total += weight
            daily_max = max(weight, daily_max)
            over_cap += weight > .30 + 1e-10
            if j in active[day]:
                segment += weight
    return dict(weight_days=total, segment_weight_days=segment, money_share=segment/total if total else None,
                max_close_weight=daily_max, close_weight_over_30=over_cap)


def excluded_codes(trades, own):
    pnl = {y: Counter() for y in YEARS}
    for trade in trades:
        if trade['code'] not in own:
            pnl[trade['entry'][:4]][trade['code']] += trade['pnl']
    return {year: min(values, key=lambda c: (-values[c], c))
            for year, values in pnl.items() if values and max(values.values()) > 0}


def replay(context, theta, arm, seed, leverage, mask, excluded, fingerprint):
    audit = evaluator.execution_timing()
    mode = ARMS[arm]
    captured = {}

    def run(x, t, lev, level, fold, window):
        started = time.perf_counter()
        A, book, rules, metadata, gate, regime, dynamic = harness.J.execution_inputs(x, t, lev, level, fold, window)
        assert level == 2 and regime is None and dynamic is None and window is None
        morning, close, rejected = order_filters(A, gate, mode, mask, excluded)
        account, track = evaluator.simulate(A, book, rules, metadata, x['snap']['end'],
            day_book_filter=morning, close_book_filter=close, conservative_close_day0=True,
            compact_attempts=True, trial_weight=.015, timing_audit=audit, daily_long=mode)
        captured.update(account=account, rules=rules, track=track, rejected=dict(rejected), A=A)
        return account, rules, book, time.perf_counter()-started, A

    with patch.object(harness.J, 'run', run):
        summary = harness.summary(context, theta, level=2, lev=leverage)
    account, rules, track, A = (captured[k] for k in ('account', 'rules', 'track', 'A'))
    trades = account['trades']
    manifest = Manifest.from_dict(summary['manifest'])
    if excluded:
        manifest = replace(manifest, pool={'kind': 'hindsight', 'id': 'DN0 full pool minus its top non-ledger code per year'})
    manifest = replace(manifest, seeds=(seed,), code=fingerprint,
                       period=(account['curve']['days'][0], account['curve']['days'][-1]))
    summary['manifest'] = manifest.to_dict()
    outcome = dict(arm=arm, seed=seed, mode='removed' if excluded else 'original', leverage=leverage,
        excluded=excluded, **summary, settings=asdict(rules), rejected=captured['rejected'],
        execution=dict(decisions=len(audit.decisions), paths_unknown=len(audit.path_unknown),
                       phases=dict(Counter(d.fill.phase for d in audit.decisions if d.action == 'open')),
                       preclose=sum(d.proxy == 'preclose' for d in audit.decisions)),
        max_holdings=max(track['open']), max_daily=max(track['new']),
        daily_behavior=behavior(A, trades, context['di'], context['ci']), periods=period_results(account['curve']),
        capital=capital(A, account, context),
        concentration=js1_concentration.measure(account, **js1_concentration.account_costs(A, account, rules)),
        rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)
    ledger = dict(trades=trades, curve=account['curve'], arm=arm, seed=seed, excluded=excluded, leverage=leverage,
        code_trace=track.get('daily_long_stops', []) if seed == 0 and not excluded and leverage == 'L2.8' else [],
        sha256=harness.J.Q.digest([trades, account['curve']]))
    assert not excluded or all(excluded.get(t['entry'][:4]) != t['code'] for t in trades)
    outcome['ledger_sha256'] = ledger['sha256']
    return outcome, ledger


def compare_rows(results, mode, arm):
    contrasts = []
    for seed in SEEDS:
        current, base = (results[(k, seed, mode)] for k in (arm, 'DN0'))
        value = compare((Manifest.from_dict(current['manifest']), current),
                        (Manifest.from_dict(base['manifest']), base), lambda r: r['score']['score'])
        assert value['kind'] == ('promotable' if mode == 'original' else 'diagnostic'), value
        contrasts.append(value)
    diffs = [c['delta'] if mode == 'original' else c['candidate']-c['reference'] for c in contrasts]
    mean, se = statistics.fmean(diffs), statistics.stdev(diffs)/math.sqrt(len(diffs))
    return dict(pairs=contrasts, mean=mean, se=se, passes=mode == 'original' and mean > 3 and mean > 2*se)


def resources(directory):
    if shutil.disk_usage(directory).free < 2*1024**3:
        raise RuntimeError('Disk free space below 2 GiB')
    if sum(p.stat().st_size for p in directory.iterdir() if p.is_file()) >= 250_000_000:
        raise RuntimeError('Round artifact budget exceeded')


def main(directory):
    sources = (Path(__file__), Path(__file__).with_name('PREREG_CN.md'),
               Path(__file__).with_name('DAILY_TRANSLATION_CN.md'), Path(harness.__file__),
               Path(harness.J.__file__), Path(evaluator.__file__), Path(system.__file__),
               Path(harness.match_score.__code__.co_filename))
    fingerprint = harness.J.Q.digest({p.name: harness.J.Q.sha(p) for p in sources})
    theta = harness.config({})
    resources(directory)
    started = time.monotonic()
    with (directory/'runs.jsonl').open('x') as runs, (directory/'ledgers.jsonl.gz').open('xb') as raw, (
            directory/'results.json').open('x') as final, gzip.open(raw, 'wt', compresslevel=3) as ledgers:
        context = harness.load_context()
        own = {code for row in context['rows'] if (code := match(row['ticker'], context['codes'])) is not None}
        pool = len(context['codes'])
        reachable = {g['code'] for g in context['snap']['legs'] if g['code'] in context['ci']}
        results = {}
        for seed in SEEDS:
            mask = None if seed == 0 else np.random.default_rng(1000+seed).random(context['A']['close'].shape) < .02
            removed = {}
            for mode in ('original', 'removed'):
                for arm in ARMS:
                    resources(directory)
                    row, ledger = replay(context, theta, arm, seed, 'L2.8', mask, removed, fingerprint)
                    results[arm, seed, mode] = row
                    write_row(runs, row)
                    write_row(ledgers, ledger)
                    print(arm, seed, mode, round(row['score']['score'], 3), f'RSS {row["rss_mib"]:.0f} MiB', flush=True)
                    if arm == 'DN0' and mode == 'original':
                        removal_plan = excluded_codes(ledger['trades'], own)
                    del ledger
                if mode == 'original':
                    assert set(removal_plan) == set(YEARS), removal_plan
                    removed = removal_plan
        cash = []
        for arm in ARMS:
            row, ledger = replay(context, theta, arm, 0, 'L1', None, {}, fingerprint)
            cash.append(row)
            write_row(runs, row)
            write_row(ledgers, ledger)
            print(arm, 'L1', round(row['score']['score'], 3), flush=True)
        comparisons = {mode: {arm: compare_rows(results, mode, arm) for arm in ('DN-a', 'DN-b')}
                       for mode in ('original', 'removed')}
        frozen_manifest = harness.cache_manifest()
        write_row(final, dict(arms=ARMS, config=theta, fingerprint=fingerprint,
            policy='selection_only', panel_codes=pool, ledger_codes_mapped=len(own),
            ledger_codes=len({r['ticker'] for r in context['rows']}), reachable_segment_codes=len(reachable),
            segments=len(context['snap']['legs']), frozen_inputs=context['pins'], cache_files=frozen_manifest['files'],
            accounts=len(results), L1=cash, comparisons=comparisons, elapsed=time.monotonic()-started))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=OUT)
    main(parser.parse_args().output)
