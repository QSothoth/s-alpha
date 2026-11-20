"""Screen RG1 on the frozen QO1 book, then replay the eligible variants."""
from collections import Counter, defaultdict
import csv
import gzip
from itertools import groupby, product
from math import isclose
import os
from pathlib import Path
import sys
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.QO1 import run as qo
from studies.martin_luk.flow.rounds.E2E2.gate import adapt
from studies.trader_replication.contract import profile

from . import lights

vr, ea, e19 = qo.vr, qo.ea, qo.e19
PERIOD, SEEDS, LEVELS = qo.PERIOD, qo.SEEDS, ea.LEVELS
OUT = qo.OUT.with_name('rg1')
ROOT = Path(__file__).resolve().parent
ACCOUNTS, LEDGERS, PAIRS = vr.OUTPUTS
METRICS = {name: vr.METRICS[name] for name in qo.METRICS}
METRICS.update(outside=lambda r: r['attribution']['outside'],
               half_2025=lambda r: r['attribution']['half_2025'])
FILES = ('preflight.json', 'lights.csv', 'blocked.csv', 'monthly.csv', ACCOUNTS, LEDGERS, PAIRS)

# The seven PF0 peers use `date` while the three index exports use `time_key`.
peer_prefix = adapt(vr.index_prefix.__wrapped__, [("header[0] == 'time_key'", "header[0] == 'date'")])


def peer_bars(path, days):
    fields, rows, _ = peer_prefix(path)
    values = np.array([rows.get(d, (np.nan,) * len(fields)) for d in days])
    return dict(zip(fields, values.T, strict=True))


def require_limits():
    group = Path('/sys/fs/cgroup') / Path(Path('/proc/self/cgroup').read_text().strip().split('::')[1]).relative_to('/')
    quota, period = map(int, (group/'cpu.max').read_text().split())
    assert 5*quota == 4*period and os.sched_getaffinity(0) == {1}
    assert int((group/'memory.max').read_text()) <= 850*1024**2
    assert (group/'pids.max').read_text().strip() == '1'
    assert os.environ.get('RFLOW_SELECTION_ONLY') == '1'
    assert 'sitecustomize' in sys.modules and hasattr(sys.modules['sitecustomize'], 'protected')


def stage_inputs(context, panel, book, below):
    peers = {name: lights.pf0.INDEX_FILES[name] for name in lights.pf0.ETF}
    records = {name: vr.index_prefix(path) for name, path in e19.INDEX_FILES.items()}
    records.update({name: peer_prefix(path) for name, path in peers.items()})
    locked = {path.resolve() for path in peers.values()}

    def guard(event, args):
        if event == 'open' and not isinstance(args[0], int) and Path(os.fsdecode(args[0])).resolve() in locked:
            raise PermissionError(f'Full-period peer source locked: {args[0]}')

    sys.addaudithook(guard)
    days, close = context['days'], panel['close']
    market = dict(lights.market_rows(days, close, below, book.keys()))
    tags = lights.peer_book(days, close, book, peer_bars)
    prefixes = {name: dict(bytes_read=end, last=max(rows), digest=ea.Q.digest(rows))
                for name, (_, rows, end) in records.items()}
    assert all(row['last'] == PERIOD[-1] for row in prefixes.values())
    qualified = {d: {j: channel for j, channel in choices.items() if tags[d].get(j, (None, None))[1] != 0}
                 for d, choices in book.items()}
    return market, tags, qualified, prefixes


def segment_targets(context):
    targets = defaultdict(list)
    segments = {}
    for g in context['snap']['legs']:
        first, peak = g['first'], g['peak']
        j = context['ci'][g['code']]
        segments[g['key']] = dict(code=g['code'], first=context['days'][first],
                                  midpoint=context['days'][(first+peak)//2], peak=context['days'][peak])
        for d in range(first, (first+peak)//2+1):
            targets[d, j].append(g['key'])
    assert len(segments) == 28
    return targets, segments


def identity(row):
    return row['leverage'], int(row['seed'])


def archive(seal):
    expected = set(product(LEVELS, SEEDS))
    assert tuple(seal['period']) == PERIOD and seal['pressure'] is True
    files = {name: qo.OUT/name for name in (ACCOUNTS, LEDGERS, qo.PLANS)}
    for name, path in files.items():
        assert ea.Q.sha(path) == seal['outputs'][name], path
    refs = {identity(r): r for r in ea.read_rows(files[ACCOUNTS])}
    assert refs.keys() == expected
    for row in refs.values():
        assert (row['arm'], row['leverage']) in qo.GROUPS
        assert row['pool'] == 'full' and row['variant'] == 'funded_prefix' and row['sort'] == 'PF1'
        assert tuple(row['manifest']['period']) == PERIOD
    return refs, files


def summarize_months(ledger, market_by_day, variant, sort, writer):
    month, previous = None, 1.
    for day, equity in zip(ledger['curve']['days'], ledger['curve']['equity'], strict=True):
        if day[:7] != month:
            if month and month.startswith('2025'):
                writer.writerow(row)
            month, start = day[:7], previous
            row = dict(variant=variant, sort=sort, leverage=ledger['leverage'], seed=ledger['seed'], month=month,
                       **dict.fromkeys(('return_', *lights.COLORS), 0.),
                       **dict.fromkeys((f'{c}_pnl' for c in lights.COLORS), 0.))
        light = market_by_day[day]['light']
        row[light] += 1
        row[f'{light}_pnl'] += (equity-previous)/start
        row['return_'] = equity/start-1
        assert isclose(sum(row[f'{c}_pnl'] for c in lights.COLORS), row['return_'], abs_tol=1e-12)
        previous = equity
    writer.writerow(row)


def screen_case(ref, ledger, frozen, context, panel, features, books, logits, mask,
                market, tags, targets, spans, blocked):
    di, ci = context['di'], context['ci']
    buy, sell = (ref['settings'][k] for k in ('buy_cost', 'sell_cost'))
    filled = defaultdict(dict)
    for trade in ledger['trades']:
        assert trade['side'] == 1 and PERIOD[0] <= trade['entry'] <= trade['exit'] <= PERIOD[-1]
        filled[di[trade['entry']]][ci[trade['code']]] = trade
    signals = {arm: defaultdict(list) for arm in books}
    pnl = {arm: {year: Counter() for year in ea.YEARS} for arm in lights.ARMS}
    red = defaultdict(Counter)
    caps = {arm: {} for arm in books}
    orders = {arm: qo.pressure_orders(panel, features, book, logits, 'E-a', False, mask, {}, None,
                                     gate=SimpleNamespace(daily_limit=caps[arm].__getitem__))
              for arm, book in books.items()}
    marks = qo.marks(ledger, panel, context)
    held, before, year_open = set(), 1., 1.
    year = None
    base_fills = 0
    for plan, gate, (day, equity, weights) in zip(frozen, ledger['gate'], marks, strict=True):
        assert day == plan['day'] == gate['day'] and ref['arm'] == plan['arm']
        if day[:4] != year:
            year, year_open = day[:4], before
        d = di[day]
        info = market[d]
        assert gate['cutoff'] == info['cutoff'] and gate['index_below'] == info['index_below']
        assert isclose(float(plan['equity']), before, abs_tol=1e-9)
        gross = float(plan['gross'])
        triggered = {}
        for arm, provider in orders.items():
            count, cap = lights.limits(arm, info['light'], gate['max_new'], gate['max_gross'])
            caps[arm][d] = count
            provider.reserve(d, held, before, gross, SimpleNamespace(max_gross=cap, buy_cost=buy, sell_cost=sell),
                             qo.TRIAL_WEIGHT)
            triggered[arm] = {e[1] for e in provider(d, None, held, None)}
        base = orders[lights.BASE].plans[d]
        for key in ('room', 'budget', 'reserved', 'submitted', 'triggers'):
            assert isclose(base[key], float(plan[key]), abs_tol=1e-9), (ref['seed'], day, key, base[key], plan[key])
        original = triggered[lights.BASE]
        assert filled[d].keys() <= original and len(filled[d]) == int(plan['filled']) == gate['entries']
        base_fills += len(filled[d])
        for j in original:
            for arm, eligible in triggered.items():
                if j in eligible:
                    for segment in targets.get((d, j), ()):
                        signals[arm][segment].append(dict(day=day, light=info['light']))
            if info['light'] == 'red':
                red[day][str(context['codes'][j])] += 1
        for arm in lights.ARMS:
            for j, trade in filled[d].items():
                if j in triggered[arm]:
                    continue
                code = trade['code']
                outside = d not in spans.get(code, ())
                value = trade['pnl']/year_open
                if outside:
                    pnl[arm][year].update(n=1, pnl=value, gains=max(0., value), losses=min(0., value))
                peer, phase = tags[d].get(j, ('', ''))
                reason = 'red' if info['light'] == 'red' else 'peer' if arm != 'G-2' and phase == 0 else 'budget_or_slots'
                blocked.writerow(dict(variant=arm, leverage=ref['leverage'], seed=ref['seed'], day=day, code=code,
                                      light=info['light'], reason=reason, peer=peer, peer_stage=phase,
                                      outside=int(outside), pnl=value))
        held = {ci[code] for code in weights}
        before = equity
    assert base_fills == len(ledger['trades'])
    return dict(leverage=ref['leverage'], seed=ref['seed'], signals=signals, outside=pnl), red


def eligible_arms(cases, segments):
    results = {arm: {} for arm in lights.ARMS}
    for arm in lights.ARMS:
        for level in LEVELS:
            scoped = [r for r in cases if r['leverage'] == level]
            assert {r['seed'] for r in scoped} == set(SEEDS)
            years = {}
            for year in ea.YEARS:
                keys = {k for k, g in segments.items() if g['first'].startswith(year)}
                dropped = Counter()
                totals = Counter()
                for row in scoped:
                    baseline = keys & row['signals'][lights.BASE].keys()
                    remaining = keys & row['signals'][arm].keys()
                    assert remaining <= baseline
                    for k in baseline - remaining:
                        dropped[k] += 1
                    totals.update(row['outside'][arm][year])
                    totals.update(base=len(baseline), kept=len(remaining))
                years[year] = dict(totals, lost=dict(dropped))
            results[arm][level] = years
    chosen = [arm for arm, tiers in results.items()
              if all(not any(r['lost'] for r in years.values()) and years['2025'].get('pnl', 0.) < 0
                     for years in tiers.values())]
    return chosen, results


def writer(stream, fields):
    result = csv.DictWriter(stream, fields.split())
    result.writeheader()
    return result


def replay(ref, variant, sort, inputs, fingerprint, engine):
    context, panel, features, flags, books, counts, ranks, mask, below, spans, market = inputs
    gate_factory = lambda _, days, values: lights.Gate(variant, days, values, market)
    with patch.object(e19, 'Gate', gate_factory):
        row, ledger, _, _ = qo.replay(ref, fingerprint, context, panel, features, flags, books[variant], counts,
                                      ranks[sort], mask, below, spans, engine)
    ledger.update(variant=variant, sort=sort)
    row.update(variant=variant, sort=sort)
    return row, ledger


def main():
    started = perf_counter()
    require_limits()
    prereg = ROOT/'PREREG_CN.md'
    assert prereg.read_bytes() == (OUT/prereg.name).read_bytes()
    assert not any((OUT/name).exists() for name in (*FILES, 'manifest.json'))
    seal = ea.reading(qo.OUT/'manifest.json')
    refs, files = archive(seal)
    context, stages, panel, features, flags, original, below = vr.prepare()
    ea.Q.OUT = OUT
    assert context['pins'] == seal['pins']
    _, _, (book, counts) = vr.base.supply(context, stages, panel, features, original)
    logits = ea.Preferences(context).values[0]
    market, tags, qualified, prefixes = stage_inputs(context, panel, book, below)
    market_by_day = {r['day']: r for r in market.values()}
    books = dict(zip((lights.BASE, *lights.ARMS), (book, book, qualified, qualified), strict=True))
    spans = e19.segment_days(context)
    targets, segments = segment_targets(context)
    print(f'Inputs ready in {perf_counter()-started:.2f}s. Preflight started.', flush=True)
    screened = perf_counter()
    red, cases, used = defaultdict(Counter), [], set()
    with ((OUT/'blocked.csv').open('x', newline='') as bstream,
          (OUT/'monthly.csv').open('x', newline='') as mstream,
          files[qo.PLANS].open(newline='') as pstream):
        blocked = writer(bstream, 'variant leverage seed day code light reason peer peer_stage outside pnl')
        monthly = writer(mstream, 'variant sort leverage seed month red yellow green return_ red_pnl yellow_pnl green_pnl')
        plans = groupby(csv.DictReader(pstream), key=identity)
        for ledger, (key, frozen) in zip(ea.read_rows(files[LEDGERS]), plans, strict=True):
            assert identity(ledger) == key and key not in used
            ref = refs[key]
            assert ea.Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == ref['ledger_sha256']
            assert ledger['curve']['days'] == list(market_by_day)
            mask = ea.mask_for(panel['close'].shape, key[1])
            assert ea.mask_digest(mask) == ref['mask_sha256'] == original['masks'][str(key[1])]
            result, sample = screen_case(ref, ledger, frozen, context, panel, features, books, logits, mask,
                                         market, tags, targets, spans, blocked)
            used.add(key)
            cases.append(result)
            for day, signals in sample.items():
                red[day].update(signals)
            summarize_months(ledger, market_by_day, lights.BASE, 'PF1', monthly)
        assert used == refs.keys()
        chosen, totals = eligible_arms(cases, segments)
        seconds = perf_counter()-screened
        print(f'Preflight {seconds:.2f}s. Eligible: {chosen}.', flush=True)
        vr.base.pools.DUMP(OUT/'preflight.json', dict(chosen=chosen, totals=totals, segments=segments,
                                                    accounts=cases, red=red, seconds=seconds))
        with (OUT/'lights.csv').open('x', newline='') as stream:
            days = writer(stream, 'day cutoff index_below breadth light')
            days.writerows(market.values())

        paths = (Path(__file__), Path(lights.__file__), prereg, qo.OUT/'manifest.json',
                 Path(qo.__file__), Path(vr.__file__), Path(lights.pf0.__file__), Path(qo.prior.__file__))
        hashes = {str(path): ea.Q.sha(path) for path in paths}
        hashes.update({str(path): seal['outputs'][key] for key, path in files.items()})
        fingerprint = ea.Q.digest([hashes, prefixes])
        ea.SALE_REASONS |= vr.e21.SALE_REASONS | {vr.e20.WEAK}
        ranks = {'PF1': logits, 'code': np.broadcast_to(np.float32(np.nan), logits.shape)}
        engine = qo.replay_engine()
        rows = {}
        with ((OUT/ACCOUNTS).open('x') as accounts, (OUT/PAIRS).open('x') as pairs,
              gzip.open(OUT/LEDGERS, 'xt', encoding='utf-8', compresslevel=3) as ledgers):
            for seed in SEEDS:
                if seed and not chosen:
                    break
                mask = ea.mask_for(panel['close'].shape, seed)
                inputs = context, panel, features, flags, books, counts, ranks, mask, below, spans, market
                for level in LEVELS:
                    ref = refs[level, seed]
                    if seed == 0:
                        checked, _ = replay(ref, lights.BASE, 'PF1', inputs, fingerprint, engine)
                        assert checked['ledger_sha256'] == ref['ledger_sha256']
                    for variant in (lights.BASE, *chosen):
                        for sort in ('PF1', 'code') if seed == 0 else ('PF1',):
                            if variant == lights.BASE and sort == 'PF1':
                                continue
                            row, ledger = replay(ref, variant, sort, inputs, fingerprint, engine)
                            key = variant, level, seed, sort
                            comparison = vr.e21.compare_rows(row, ref, METRICS)
                            assert all(m['kind'] == 'diagnostic' and m['delta'] is None and len(m['reasons']) == 2
                                       for m in comparison.values())
                            rows[key] = row['ledger_sha256']
                            summarize_months(ledger, market_by_day, variant, sort, monthly)
                            ea.dn.write_row(pairs, dict(variant=variant, leverage=level, seed=seed, sort=sort,
                                                       metrics=comparison))
                            ea.dn.write_row(accounts, row)
                            ea.dn.write_row(ledgers, ledger)
                print(f'Seed {seed}, {len(rows)} accounts written, RSS {vr.base.pools.peak_rss():.1f} MiB.', flush=True)
    assert len(rows) == len(LEVELS)*(1 + len(chosen)*(len(SEEDS)+1))
    vr.base.pools.DUMP(OUT/'manifest.json', dict(
        period=PERIOD, inputs=hashes, pins=context['pins'], prefixes=prefixes, decision=chosen,
        provenance=profile.provenance_table(profile.load('martin_luk')),
        counts=dict(base_sealed=len(used), base_reproduced=len(LEVELS), replays=len(rows)),
        seconds=perf_counter()-started, peak_rss_mib=vr.base.pools.peak_rss(),
        outputs={name: ea.Q.sha(OUT/name) for name in FILES}))


if __name__ == '__main__':
    main()
