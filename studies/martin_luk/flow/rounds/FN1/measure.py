"""Measure first-open bottlenecks without changing or branching an account."""

from collections import Counter, defaultdict
from contextlib import ExitStack
import csv
import gzip
from itertools import groupby
from math import isclose, isfinite
import os
from pathlib import Path
import shutil
from time import perf_counter

import numpy as np

from studies.trader_replication.execution import notional_room

from . import replay
from .replay import OUT, ea, pools

HORIZONS = (5, 10, 20)
REASONS = ('masked', 'price', 'held', 'daily', 'slots', 'gross', 'capital', 'filled')
SCENARIOS = (
    ('daily+1', 'daily', 0), ('slots+1', 'slots', 0), ('unmask', 'masked', 0),
    ('held', 'held', 0), ('nominal', 'gross', 0),
    ('reserve5', 'gross', .05), ('reserve10', 'gross', .10),
    ('capital', 'capital', 0), ('price', 'price', 0),
)
METRICS = ('r5', 'r10', 'r20', 'reach1r')
SIGNAL_FIELDS = ('arm', 'leverage', 'seed', 'day', 'code', 'channel', 'pf1', 'reason',
                 'engine_reason', 'legacy', 'rank', 'positions', 'earlier_fills',
                 'vacant', 'both_vacant', 'public', 'early', 'missed',
                 'fill_close', 'fill_open', 'stop',
                 *(f'{side}_{stat}' for side in ('close', 'open') for stat in METRICS))
DAILY_FIELDS = ('arm', 'leverage', 'seed', 'day', 'cutoff', 'daily_cap', 'gross_cap',
                'start_slots', 'end_slots', 'end_daily', 'signals', 'pf1_signals', 'pf1_filled',
                'vacant', 'both_vacant', *REASONS)


def require_systemd_limits():
    cgroup = Path('/sys/fs/cgroup') / Path(Path('/proc/self/cgroup').read_text().strip().split('::')[1]).relative_to('/')
    assert (cgroup/'cpuset.cpus.effective').read_text().strip() == '1'
    quota, period = map(int, (cgroup/'cpu.max').read_text().split())
    assert quota * 5 == period * 4
    assert int((cgroup/'memory.max').read_text()) <= 850*1024**2
    assert (cgroup/'pids.max').read_text().strip() == '1'
    assert os.sched_getaffinity(0) == {1}


def entry_terms(panel, features, day, j, channel):
    fill = float(panel['close'][day, j])
    stop = float(panel['low'][day, j])
    if channel == 'B':
        stop = min(stop, fill-1.5*float(features.atr[day-1, j]))
    return fill, stop


def forward(panel, day, j, fill, stop, buy, sell):
    if not isfinite(fill) or not 0 < stop < fill:
        return (None,)*len(METRICS)
    end = panel['close'].shape[0]
    returns = []
    for n in HORIZONS:
        mark = float(panel['close'][day+n, j]) if day+n < end else float('nan')
        returns.append(mark/fill*(1-sell)/(1+buy)-1 if isfinite(mark) and mark > 0 else None)
    highs = panel['high'][day+1:day+21, j].astype(float)
    reach = None
    if len(highs) == 20 and np.all(np.isfinite(highs) & (highs > 0)):
        reach = bool(np.max(highs) >= 2*fill-stop)
    return (*returns, reach)


def market_rows(context, panel, features, supply, preferences, buy, sell):
    codes = context['codes']
    spans = defaultdict(list)
    for leg in context['snap']['legs']:
        spans[leg['code']].append(leg)
    result = {}
    for d, candidates in supply[0].items():
        members = preferences.members['pooled'][d]
        result[d] = {}
        for j, channel in candidates.items():
            code = codes[j]
            price, stop = entry_terms(panel, features, d, j, channel)
            op = float(panel['open'][d+1, j]) if d+1 < len(context['days']) else float('nan')
            legs = tuple(leg['key'] for leg in spans[code] if leg['first'] <= d <= leg['peak'])
            early = tuple(leg['key'] for leg in spans[code] if leg['first'] <= d <= (leg['first']+leg['peak'])//2)
            result[d][code] = dict(
                channel=channel, j=j, pf1=int(code in members), public=legs, early=early,
                fill_close=price, fill_open=op if isfinite(op) and 0 < stop < op else None, stop=stop,
                marks=(forward(panel, d, j, price, stop, buy, sell),
                       forward(panel, d, j, op, stop, buy, sell)),
            )
    return result


def classify(attempt, masked, price, stop, buy):
    if masked:
        assert not attempt or attempt['raw'] == 'masked'
        return 'masked'
    if not isfinite(price) or not 0 < stop < price:
        assert not attempt or attempt['raw'] == 'invalid_stop_or_price'
        return 'price'
    assert attempt and attempt['rank'] is not None
    raw = attempt['raw']
    if raw == 'same_code':
        return 'held'
    if raw.startswith('daily_'):
        return 'daily'
    if raw == 'max_open':
        return 'slots'
    if raw == 'risk_or_gross':
        equity, gross = attempt['equity'], attempt['gross']
        room = notional_room(float(attempt['gross_cap']), equity, gross, buy)
        rooms = attempt.get('rooms')
        if rooms is not None:
            assert isclose(rooms['gross'], room, abs_tol=1e-12)
        if equity > 0 and room <= .001*equity:
            return 'gross'
        return 'capital'
    assert raw in ('filled', 'no_rebuy_day', 'risk_defense', 'month', 'max_open_kind'), raw
    return 'filled' if raw == 'filled' else 'capital'


def stats(samples):
    result = {}
    for side, columns in zip(('close', 'open'), samples, strict=True):
        values = {}
        for stat, column in zip(METRICS, columns, strict=True):
            if not column:
                values[stat] = {'n': 0}
            elif stat == 'reach1r':
                values[stat] = dict(n=len(column), mean=sum(column)/len(column))
            else:
                quantiles = [float(x) for x in np.quantile(column, (.1, .25, .5, .75, .9))]
                values[stat] = dict(n=len(column), mean=float(np.mean(column)), p=quantiles,
                                    positive=sum(value > 0 for value in column)/len(column))
        result[side] = values
    return result


def collect(columns, marks):
    for bases, values in zip(columns, marks, strict=True):
        for series, value in zip(bases, values, strict=True):
            if value is not None:
                series.append(value)


def sample_columns():
    return [[[] for _ in METRICS] for _ in range(2)]


def add_summary(row, names, counts, samples):
    for name in names:
        counts[name][row['reason']] += 1
        counts[name]['public', row['reason']] += bool(row['public'])
        collect(samples[name][row['reason']], row['marks'])


def occupying(ledger):
    opens, exits, intervals = defaultdict(list), defaultdict(list), defaultdict(list)
    for trade in ledger['trades']:
        code, start, end = (trade[f] for f in ('code', 'entry', 'exit'))
        assert trade['side'] == 1
        opens[start].append(trade)
        intervals[code].append((start, end))
        if trade['why'] != 'end':
            exits[end].append(code)
    return opens, exits, intervals


def can_add(row, gross, equity, cap, settings):
    cost, sell = settings['buy_cost'], settings['sell_cost']
    price, stop = row['fill_close'], row['stop']
    if equity <= 0 or not isfinite(price) or not 0 < stop < price:
        return 0.
    risk = (price-stop + price*cost + stop*sell)/price
    room = min(notional_room(cap, equity, gross, cost),
               notional_room(.15, equity, 0., cost), settings['risk']*equity/risk)
    return room if room > .001*equity else 0.


def estimate(rows, held, cap, gross, equity, daily, slots, settings, preferences, d,
             name, reason, reserve):
    if reason in ('held', 'capital', 'price'):
        return
    limit = daily + (name == 'daily+1')
    space = slots + int(name == 'slots+1' and settings['max_open'] < 15)
    if limit <= 0 or space <= 0:
        return
    if name == 'nominal':
        cap = settings['max_gross']
    gross = max(0., gross-reserve*equity)
    candidates = [r for r in rows if r['reason'] == reason and r['code'] not in held]
    if reason == 'masked':
        def order(row):
            value = float(preferences[d, row['j']])
            return (-value if isfinite(value) else float('inf'), row['code'])
        candidates.sort(key=order)
    for row in candidates:
        amount = can_add(row, gross, equity, cap, settings)
        if amount > 0:
            yield row
            gross += amount
            equity -= amount*settings['buy_cost']
            limit -= 1
            space -= 1
            if limit == 0 or space == 0:
                break


def measure_account(ledger, account, attempts, context, market, preferences, daily_out, signal_out,
                    gate_out, segments_out, counts, samples):
    arm, level, seed = ledger['arm'], *replay.identity(ledger)
    slots = account['settings']['max_open']
    assert slots == (15 if arm == 'E8-c' else 8)
    tags = dict(arm=arm, leverage=level, seed=seed)
    scopes = dict(all=0, vacant=0, both_vacant=0, queue_vacant=0)
    settings = account['settings']
    opens, exits, intervals = occupying(ledger)
    grouped = iter(groupby(attempts, lambda a: a['day']))
    pending = next(grouped, None)
    held = set()
    mask = ea.mask_for((len(context['days']), len(context['codes'])), seed)
    assert ea.mask_digest(mask) == account['mask_sha256']
    segment_counts = {leg['key']: Counter() for leg in context['snap']['legs']}
    baseline_early, baseline_public = set(), set()
    potential = {name: dict(all=set(), early=set(), n=0, outside=0, samples=sample_columns(),
                            vacant=0, vacant_outside=0, vacant_all=set(), vacant_early=set(),
                            vacant_samples=sample_columns()) for name, _, _ in SCENARIOS}
    missed = {}
    for leg in context['snap']['legs']:
        first, peak = (context['days'][leg[k]] for k in ('first', 'peak'))
        missed[leg['key']] = not any(start <= peak and first <= end for start, end in intervals[leg['code']])
    for rule, day, equity in zip(ledger['gate'], ledger['curve']['days'], ledger['curve']['equity'], strict=True):
        d = context['di'][day]
        assert rule['day'] == day and rule['cutoff'] == context['days'][d-1]
        if pending is not None and pending[0] == day:
            attempts_by_code = {a['code']: a for a in pending[1]}
            pending = next(grouped, None)
        else:
            attempts_by_code = {}
        for code in exits[day]:
            held.remove(code)
        start_slots = slots-len(held)
        fills = {t['code']: t for t in opens[day]}
        assert not (fills.keys() & held) and rule['entries'] == len(fills)
        end_slots = start_slots-len(fills)
        end_daily = rule['max_new']-len(fills)
        vacant = start_slots > 0 and end_slots > 0
        both_vacant = vacant and end_daily > 0
        tags_day = dict(**tags, day=day, vacant=int(vacant), both_vacant=int(both_vacant))
        names = ['all']
        for include, name in ((vacant, 'vacant'), (both_vacant, 'both_vacant'),
                              (start_slots > 0, 'queue_vacant')):
            if include:
                names.append(name)
        for name in names:
            scopes[name] += 1
        rows = []
        for code, stock in market[d].items():
            attempt = attempts_by_code.get(code)
            is_masked = mask is not None and bool(mask[d, stock['j']])
            reason = classify(attempt, is_masked, stock['fill_close'], stock['stop'], settings['buy_cost'])
            rows.append(dict(**stock, code=code, reason=reason, attempt=attempt))
        assert attempts_by_code.keys() <= market[d].keys()
        ordered = sorted((r for r in rows if r['attempt'] and r['attempt']['rank'] is not None),
                         key=lambda row: row['attempt']['rank'])
        rank_fills = set()
        for rank, row in enumerate(ordered):
            a, code = row['attempt'], row['code']
            assert a['rank'] == rank and a['positions'] == slots-start_slots+len(rank_fills)
            assert a['new_all'] == len(rank_fills)
            assert (row['reason'] == 'held') == (code in held or code in rank_fills)
            assert float(a['gross_cap']) == rule['max_gross'] and int(a['daily_cap']) == rule['max_new']
            if row['reason'] == 'filled':
                trade = fills[code]
                assert trade['fill'] == row['fill_close'] and trade['stop'] == row['stop']
                assert trade['channel'] == row['channel'] and trade['signal_day'] == day
                rank_fills.add(code)
        assert rank_fills == fills.keys()
        if ordered:
            last = ordered[-1]
            mark = last['attempt']
            amount = 0.
            if last['reason'] == 'filled':
                e0 = fills[last['code']]['executions'][0]
                amount = e0['shares']*e0['price']
            assert isclose(mark['equity']-amount*settings['buy_cost'], equity, rel_tol=1e-9, abs_tol=1e-9)
            assert isclose(mark['gross']+amount, equity*rule['gross_close'], rel_tol=1e-9, abs_tol=1e-9)
        held.update(fills)
        tally = Counter()
        for row in rows:
            reason, a = row['reason'], row['attempt'] or {}
            if 'public' in a:
                assert int(a['public']) == bool(row['public'])
                assert int(a['missed']) == any(missed[s] for s in row['early'])
            tally[reason] += 1
            tally['pf1_signals'] += row['pf1']
            tally['pf1_filled'] += reason == 'filled' and row['pf1']
            missed_row = any(missed[s] for s in row['early'])
            cohort_names = [*names, *(f'{name}/pf1' for name in names if row['pf1'])]
            add_summary(row, cohort_names, counts, samples)
            if reason == 'filled':
                baseline_public.update(row['public'])
                baseline_early.update(row['early'])
            for leg in row['public']:
                segment_counts[leg]['all', reason] += 1
            for leg in row['early']:
                segment_counts[leg]['early', reason] += 1
                segment_counts[leg]['early_pf1', reason] += row['pf1']
                if missed[leg]:
                    assert reason != 'filled'
                    segment_counts[leg]['missed_legacy', a.get('cause', 'other')] += 1
            signal_out.writerow(dict(**tags_day, code=row['code'], channel=row['channel'], reason=reason,
                 pf1=row['pf1'], public=';'.join(row['public']), early=';'.join(row['early']), missed=int(missed_row),
                 engine_reason=a.get('engine_reason'), legacy=a.get('cause'), rank=a.get('rank'),
                 positions=a.get('positions'), earlier_fills=a.get('new_all'),
                 fill_close=row['fill_close'], fill_open=row['fill_open'], stop=row['stop'],
                 **{f'{side}_{stat}': v for side, values in zip(('close', 'open'), row['marks'], strict=True)
                     for stat, v in zip(METRICS, values, strict=True)}))
        daily_out.writerow(dict(**tags_day, cutoff=rule['cutoff'], daily_cap=rule['max_new'],
            gross_cap=rule['max_gross'], start_slots=start_slots, end_slots=end_slots, end_daily=end_daily,
            signals=len(rows), pf1_signals=tally['pf1_signals'], pf1_filled=tally['pf1_filled'],
            **{reason: tally[reason] for reason in REASONS}))
        # Preserve actual fills. A hypothetical attempt never changes another day or policy state.
        estimate_order = ordered + [r for r in rows if r['reason'] == 'masked']
        for name, reason, reserve in SCENARIOS:
            sample = potential[name]
            for r in estimate(estimate_order, held, rule['max_gross'], equity*rule['gross_close'], equity,
                              end_daily, end_slots, settings, preferences, d, name, reason, reserve):
                sample['n'] += 1
                sample['all'].update(r['public'])
                sample['early'].update(r['early'])
                if not r['public']:
                    sample['outside'] += 1
                    collect(sample['samples'], r['marks'])
                if vacant:
                    sample['vacant'] += 1
                    sample['vacant_all'].update(r['public'])
                    sample['vacant_early'].update(r['early'])
                    if not r['public']:
                        sample['vacant_outside'] += 1
                        collect(sample['vacant_samples'], r['marks'])
                gate_out.writerow(dict(**tags_day, scenario=name, code=r['code'], reason=reason,
                    public=';'.join(r['public']), early=';'.join(r['early'])))
    assert pending is None
    output_segments = {}
    for leg, tab in segment_counts.items():
        output_segments[leg] = dict(overlap=int(not missed[leg]))
        for window in ('all', 'early', 'early_pf1', 'missed_legacy'):
            values = {reason: v for (scope, reason), v in tab.items() if scope == window and v}
            output_segments[leg][window] = values
            for reason, n in values.items():
                segments_out.writerow(dict(**tags, segment=leg, window=window, reason=reason, signals=n,
                                          overlap=int(not missed[leg])))
        if not tab:
            segments_out.writerow(dict(**tags, segment=leg, window='all', reason='', signals=0,
                                      overlap=int(not missed[leg])))
    for data in potential.values():
        for prefix in ('', 'vacant_'):
            data[prefix+'new_segments'] = sorted(data.pop(prefix+'all')-baseline_public)
            data[prefix+'new_early'] = sorted(data.pop(prefix+'early')-baseline_early)
    return dict(**tags, days=scopes, baseline_early=sorted(baseline_early), baseline_public=sorted(baseline_public),
                trades=len(ledger['trades']), executions=sum(len(t['executions']) for t in ledger['trades']),
                digest=ledger['sha256'], timeline=output_segments, potential=potential,
                summary=account['summary'], behavior=account['trade_stats'], realized=account['realized'],
                queue_signal_count=sum(account['signal_count']))


def writer(stack, name, fields):
    path = OUT/name
    stream = stack.enter_context(gzip.open(path, 'xt', encoding='utf-8', newline='', compresslevel=3))
    output = csv.DictWriter(stream, fields)
    output.writeheader()
    return output


def main():
    begin = perf_counter()
    require_systemd_limits()
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    assert shutil.disk_usage(OUT).free >= 3*1024**3
    result_file = OUT/'measurement.json'
    output_names = ('daily.csv.gz', 'signals.csv.gz', 'gate.csv.gz', 'segments.csv.gz')
    assert not any((OUT/name).exists() for name in (*output_names, result_file.name))
    manifests, context, panel, features, flags, supply = replay.load()
    ea.Q.OUT = OUT
    preferences = ea.Preferences(context)
    buy, sell = .0005, .0005
    market = market_rows(context, panel, features, supply, preferences, buy, sell)
    assert len(market) == 502 and sum(map(len, market.values())) == 12996
    assert sum(bool(s['early']) for stocks in market.values() for s in stocks.values()) > 0
    cohorts = defaultdict(list)
    counts = defaultdict(lambda: defaultdict(Counter))
    samples = defaultdict(lambda: defaultdict(lambda: defaultdict(sample_columns)))
    with ExitStack() as stack:
        daily = writer(stack, 'daily.csv.gz', DAILY_FIELDS)
        signals = writer(stack, 'signals.csv.gz', SIGNAL_FIELDS)
        gate = writer(stack, 'gate.csv.gz', ('arm', 'leverage', 'seed', 'day', 'vacant', 'both_vacant',
                                            'scenario', 'code', 'reason', 'public', 'early'))
        segments = writer(stack, 'segments.csv.gz', ('arm', 'leverage', 'seed', 'segment', 'window',
                                                     'reason', 'signals', 'overlap'))
        for ledger, account, trace, source in replay.accounts(manifests, context, panel, features, flags,
                                                              supply, preferences.values[0]):
            assert account['settings']['buy_cost'] == buy and account['settings']['sell_cost'] == sell
            key = f'{ledger["arm"]} {ledger["leverage"]}'
            row = measure_account(ledger, account, trace, context, market, preferences.values[0], daily, signals,
                                  gate, segments, counts[key], samples[key])
            row['source'] = source
            assert row['queue_signal_count'] == 12996 and row['days']['all'] == 502
            cohorts[key].append(row)
            print(f'{key} seed {row["seed"]} {row["trades"]} fills {row["digest"]} {source} '
                  f'{pools.peak_rss():.1f} MiB', flush=True)
    output = {}
    for key, rows in cohorts.items():
        assert {r['seed'] for r in rows} == set(ea.SEEDS)
        by_scope = {}
        for name, values in counts[key].items():
            days = sum(r['days'][name.split('/')[0]] for r in rows)
            by_scope[name] = dict(days=days, counts={reason: values[reason] for reason in REASONS},
                                  public={reason: values['public', reason] for reason in REASONS},
                                  returns={reason: stats(v) for reason, v in samples[key][name].items()})
        estimates = {}
        for name, _, _ in SCENARIOS:
            aggregate = dict(samples=sample_columns(), vacant_samples=sample_columns())
            for row in rows:
                run = row['potential'][name]
                for metric in ('samples', 'vacant_samples'):
                    for side, source in zip(aggregate[metric], run[metric], strict=True):
                        for dst, src in zip(side, source, strict=True):
                            dst.extend(src)
                    run.pop(metric)
            estimates[name] = {k: stats(v) for k, v in aggregate.items()}
        output[key] = dict(scopes=by_scope, accounts=rows, estimates=estimates)
    pools.DUMP(result_file, dict(cohorts=output, days=[context['days'][0], context['days'][-1]],
        unique_signals=sum(map(len, market.values())), account_count=sum(map(len, cohorts.values())),
        input_seals={name: m['outputs'] for name, m in manifests.items()},
        outputs={name: ea.Q.sha(OUT/name) for name in output_names},
        seconds=perf_counter()-begin, peak_rss_mib=pools.peak_rss()))
    print(f'{sum(map(len, cohorts.values()))} verified accounts, {pools.peak_rss():.1f} MiB', flush=True)


if __name__ == '__main__':
    main()
