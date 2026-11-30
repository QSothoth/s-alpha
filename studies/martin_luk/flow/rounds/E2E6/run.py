"""Replay the frozen R-idx execution with the registered watch pools."""
from collections import defaultdict
import csv
from itertools import product
import gzip
import json
from math import fsum, isclose, isfinite
import os
from pathlib import Path
import resource
import shutil
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.E2E1 import run as ea
from studies.martin_luk.flow.rounds.E2E2.diagnose import INDEX_FILES, identity, market_inputs, marks
from studies.martin_luk.flow.rounds.E2E2.gate import Gate, replay_functions
from studies.martin_luk.flow.rounds.E2E2.run import METRICS as SCORE_METRICS, compare_rows, taste
from studies.martin_luk.flow.rounds.E2E5.inputs import BASE_ACCOUNTS, BASE_DIR, JOBS, controls
from studies.martin_luk.flow.rounds.E2E5.run import hard_lines

from .pool import ARMS, BASE, ETF_FILES, Book, build_books

ROOT = Path(__file__).resolve().parent
OUT = JOBS/'e2e6'
LEVELS, SEEDS, YEARS = ea.LEVELS, ea.SEEDS, ea.YEARS
SORTS = ('PF1', 'code')
TASK = JOBS/'task-e2e6-pool.md'
E2E4_FUNNEL = JOBS/'e2e4'/'segments-by-seed.csv'
AUD6 = JOBS/'aud6'/'alphabetical-idx.json'
OUTPUTS = ('accounts.jsonl', 'ledgers.jsonl.gz', 'pool.json', 'segments.csv')
YEAR_METRICS = ('pool_days', 'signals', 'queue', 'queue_valid', 'late', 'late_step6', 'in_pool',
                'held', 'half', 'money', 'holdings', 'pool', 'signal_count', 'entries')
METRICS = {**SCORE_METRICS, **{f'{year}/{key}': (lambda r, y=year, k=key: r['annual_pool'][y][k])
                              for year, key in product(YEARS, YEAR_METRICS)}}


def cases():
    for pool in ('full', 'L0', 'N1'):
        for seed, level in product(SEEDS if pool == 'full' else (0,), LEVELS):
            for sort in SORTS if pool == 'full' and seed == 0 else SORTS[:1]:
                for arm in ARMS:
                    yield arm, pool, level, seed, sort


def key(row):
    return row['arm'], *identity(row), row['sort']


def legacy_funnel():
    with E2E4_FUNNEL.open(newline='', encoding='utf-8') as stream:
        return {(r['leverage'], int(r['seed']), r['segment']): r for r in csv.DictReader(stream)}


def coverage(row, ledger, context, panel, book, features, mask):
    by_code = defaultdict(list)
    for trade in ledger['trades']:
        by_code[trade['code']].append(trade)
    days, columns, date_index = (context[k] for k in ('days', 'ci', 'di'))
    active = defaultdict(set)
    details = []
    for leg in context['snap']['legs']:
        first, peak, code, segment = (leg[k] for k in ('first', 'peak', 'code', 'key'))
        middle = (first+peak)//2
        j = columns[code]
        for d in range(first, peak+1):
            active[days[d]].add(code)
        early = range(first, middle+1)
        pool_days = sum(book.watch[d][j] for d in early)
        signals = [d for d in early if j in book.signals[d]]
        qualified = []
        for d in signals:
            channel = book.signals[d][j]
            stop, price = float(panel['low'][d, j]), float(panel['close'][d, j])
            if channel == 'B':
                stop = min(stop, price-1.5*float(features.atr[d-1, j]))
            if (mask is None or not mask[d, j]) and isfinite(price) and 0 < stop < price:
                qualified.append(d)
        trades = [t for t in by_code[code] if t['entry'] <= days[peak] and t['exit'] >= days[first]]
        main = min(trades, key=lambda t: t['entry'], default=None)
        held = main is not None
        carried = held and main['entry'] < days[first]
        late = held and main['entry'] > days[middle]
        half = row['captures'][segment]['capture'] >= .5
        low = held and main['why'] == 'signal_low' and days[first] <= main['exit'] <= days[peak]
        adds = [e for t in trades for e in t['executions'] if e['action'] == 'add' and e['time'] <= days[peak]]
        below_target = adds and max(e['weight_after'] for e in adds) < .25-1e-9
        step = 7 if half else (1 if not pool_days else 2 if not signals else 3) if not held else (
            4 if low else 5 if below_target else 6)
        details.append(dict(segment=segment, year=days[first][:4], step=step, pool_days=int(pool_days),
                            signals=len(signals), in_pool=bool(pool_days), queue=step == 3,
                            queue_valid=step == 3 and bool(qualified), held=held, half=half, late=late,
                            late_step6=late and step == 6, carried=carried,
                            first_entry=main['entry'] if held else '',
                            pool_at_anchor=bool(book.watch[first][j]),
                            signal_days=' '.join(days[d] for d in signals),
                            qualified_days=' '.join(days[d] for d in qualified)))
    annual = {}
    daily = defaultdict(list)
    for day, _, weights in marks(ledger, panel, context):
        daily[day[:4]].append((len(weights), fsum(weights.values()),
                               fsum(weight for code, weight in weights.items() if code in active[day])))
    for year in YEARS:
        legs = [r for r in details if r['year'] == year]
        totals = {metric: sum(r[metric] for r in legs) for metric in YEAR_METRICS if metric in legs[0]}
        holdings, gross, matched = zip(*daily[year], strict=True)
        year_book = [book.counts[date_index[day]] for day in ledger['curve']['days'] if day.startswith(year)]
        money, invested = fsum(matched), fsum(gross)
        annual[year] = dict(totals, holdings=fsum(holdings)/len(holdings), gross=invested, segment=money,
                            money=money/invested if invested else 0.,
                            pool=fsum(r['main']+r['small'] for r in year_book)/len(year_book),
                            signal_count=fsum(r['a']+r['b'] for r in year_book)/len(year_book),
                            entries=row['summary']['annual'][year]['entries']/len(year_book))
    assert isclose(fsum(r['segment'] for r in annual.values()), row['capital']['segment_weight_days'], abs_tol=1e-9)
    assert isclose(fsum(r['gross'] for r in annual.values()), row['capital']['weight_days'], abs_tol=1e-9)
    return annual, details


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2)+'\n', encoding='utf-8')


def main():
    assert os.environ.get('RFLOW_SELECTION_ONLY') == '1'
    assert shutil.disk_usage(OUT).free >= 3*1024**3
    prereg = ROOT/'PREREG_CN.md'
    assert prereg.read_bytes() == (OUT/prereg.name).read_bytes()
    assert not any((OUT/name).exists() for name in (*OUTPUTS, 'manifest.json'))
    original = ea.reading(BASE_DIR/'manifest.json')
    sources = [prereg, TASK, BASE_ACCOUNTS, BASE_DIR/'manifest.json', E2E4_FUNNEL, AUD6,
               ea.OUT/'manifest.json', ea.OUT/'diagnosis.json', ea.OUT.with_name('ms2')/'results.json',
               ea.OUT.with_name('ad1')/'probabilities.json', ea.OUT.with_name('ad1')/'logits.npy',
               *map(Path, original['sources']), *ETF_FILES.values(), *INDEX_FILES.values(),
               *sorted(ROOT.glob('*.py')), Path(ea.system.__file__).parent/'contract'/'manifest.py']
    hashes = {str(p): ea.Q.sha(p) for p in dict.fromkeys(sources)}
    assert all(hashes[p] == sha for p, sha in original['sources'].items())
    fingerprint = ea.Q.digest(hashes)
    guard = ea.Q.guard

    def guarded(directory, extra_arrays=()):
        guard(directory, (*extra_arrays, (ea.OUT.with_name('ad1')/'logits.npy').resolve()))

    with patch.object(ea.Q, 'guard', guarded):
        context, stages, panel = ea.load()
    ea.Q.OUT = OUT
    assert context['pins'] == original['pins']
    days = context['days']
    dates = [d for d, day in enumerate(days) if ea.PERIOD[0] <= day <= ea.PERIOD[1]]
    _, below = market_inputs(days)
    logits = ea.Preferences(context).values[0]
    rankings = dict(PF1=logits, code=np.broadcast_to(np.float32(np.nan), logits.shape))
    hints, roster = ea.scope(context)
    features = ea.Features(panel)
    books, fit = build_books(panel, features, context, stages, dates, original['limits'])
    original_full = ea.reading(ea.OUT/'manifest.json')['counts']['pooled/full']
    assert {days[d]: value for d, value in books[BASE].counts.items()} == original_full
    l0_signals, l0_counts = ea.build_book(panel, features, stages, context['regime_cache'],
                                         dates, original['limits'], hints=hints)
    l0 = Book(books[BASE].watch, l0_signals, l0_counts)
    main_pool = features.tv20 >= 100_000_000
    by_pool = {'full': books, 'L0': dict.fromkeys(ARMS, l0),
               'N1': {arm: book.restrict(roster, main_pool) for arm, book in books.items()}}
    del main_pool
    dump(OUT/'pool.json', dict(fit, daily={arm: {days[d]: metrics for d, metrics in book.counts.items()}
                                         for arm, book in books.items()}))
    print(f'Frozen pool calibration: cap={fit["cap"]}, dimensions={fit["counts"]}', flush=True)
    reference = controls()
    e2e4 = legacy_funnel()
    aud6 = ea.reading(AUD6)
    simulate, replay = replay_functions()
    peers = {}
    with ((OUT/'accounts.jsonl').open('x', encoding='utf-8') as accounts,
          gzip.open(OUT/'ledgers.jsonl.gz', 'xt', encoding='utf-8', compresslevel=3) as ledgers,
          (OUT/'segments.csv').open('x', newline='', encoding='utf-8') as csv_file):
        writer = None
        for count, (arm, pool, level, seed, sort) in enumerate(cases(), 1):
            case = dict(arm='E-a', fold='pooled', delayed=False, pool=pool, leverage=level, seed=seed)
            if arm == BASE:
                mask = ea.mask_for(panel['close'].shape, seed)
                assert ea.mask_digest(mask) == original['masks'][str(seed)]
            gate = Gate(BASE, days, below)
            book = by_pool[pool][arm]
            row, ledger = replay(context, panel, features, book.signals, book.counts, rankings[sort],
                                 simulate, case, mask, fingerprint, gate=gate)
            row.update(arm=arm, sort=sort)
            ledger.update(arm=arm, sort=sort)
            for field in ('stops', 'competition', 'attempts', 'proof_attempts'):
                ledger.pop(field, None)
            row['manifest'] = dict(row['manifest'], tool='E2E6',
                                   pool=dict(row['manifest']['pool'], kind='hindsight'))
            row['hard'] = hard_lines(row)
            row['annual_pool'], details = coverage(row, ledger, context, panel, book, features, mask)
            if pool == 'full':
                row['taste'] = taste(ledger, features, context)
                for detail in details:
                    if (arm, sort, detail['year']) == (BASE, 'PF1', '2025'):
                        archived = e2e4[level, seed, detail['segment']]
                        assert detail['step'] == int(archived['step']), detail
                        assert detail['late_step6'] == (archived['step'] == '6' and
                                archived['early_entry'] == archived['carried'] == 'False'), detail
                    item = dict(arm=arm, sort=sort, leverage=level, seed=seed, **detail)
                    if writer is None:
                        writer = csv.DictWriter(csv_file, list(item))
                        writer.writeheader()
                    writer.writerow(item)
            if arm == BASE:
                peers[sort, arm] = row
                if sort == 'PF1':
                    old = reference[identity(row)]
                    assert ledger['sha256'] == old['ledger_sha256'] and row['summary'] == old['summary'], key(row)
                elif level == 'L2.8':
                    for field, old in (('v4', aud6['card']['score']), ('compound', aud6['cumulative']),
                                       ('drawdown', aud6['drawdown'])):
                        assert isclose(row['summary'][field], old, abs_tol=1e-9), (field, row['summary'][field], old)
            else:
                row['vs_ridx'] = compare_rows(row, peers[sort, BASE], METRICS)
            if sort == 'code':
                row['vs_pf1'] = compare_rows(row, peers['PF1', arm], METRICS)
            else:
                peers['PF1', arm] = row
            ea.dn.write_row(accounts, row)
            ea.dn.write_row(ledgers, ledger)
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024
            assert rss <= 850
            print(f'{count} {pool} {level} {seed} {sort} {arm} v4={row["summary"]["v4"]:.2f}'
                  f' trades={len(ledger["trades"])} RSS={rss:.1f} MiB', flush=True)
    assert count == 112
    dump(OUT/'manifest.json', dict(count=count, fingerprint=fingerprint, sources=hashes,
         masks=original['masks'], pins=context['pins'], peak_rss_mib=rss,
         outputs={name: ea.Q.sha(OUT/name) for name in OUTPUTS}))


if __name__ == '__main__':
    main()
