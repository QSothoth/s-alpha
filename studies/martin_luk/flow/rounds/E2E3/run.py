"""Run the 26 same-seed R-idx overlays on the frozen selection window."""

import argparse
from collections import Counter, defaultdict
from dataclasses import replace
import gzip
from math import fsum, isclose
import os
from pathlib import Path
import resource
import shutil
from statistics import fmean
from unittest.mock import patch

from studies.martin_luk.flow.rounds.E2E1 import run as ea
from studies.martin_luk.flow.rounds.E2E2 import diagnose as prior
from studies.martin_luk.flow.rounds.E2E2.run import METRICS, compare_rows, identity
from studies.martin_luk.flow.rounds.EX11.signals import first_rallies
from studies.martin_luk.flow.rounds.KN4.diagnose import marked_parts
from studies.trader_replication import funnel
from studies.trader_replication.contract import Manifest
from studies.trader_replication.rflow.scoring import match_score

from .book import CAPS, long_marks, replay

ROOT = Path(__file__).resolve().parent
OUT = prior.OUT.with_name('e2e3')
YEARS, LEVELS, SEEDS = ea.YEARS, ea.LEVELS, ea.SEEDS
BASE = 'R-idx'


def base_rows(filename):
    return (r for r in ea.read_rows(prior.OUT/filename) if r['arm'] == BASE)


def order_book(rallies, columns, mask, weak, arm, size):
    book = defaultdict(list)
    skipped = Counter()
    for rally in rallies:
        d, j = rally.day+1, rally.column
        if j not in columns:
            continue
        if d == size:
            skipped['cutoff'] += 1
        elif arm == 'S-25g' and d not in weak:
            skipped['index_gate'] += 1
        elif mask is not None and mask[d, j]:
            skipped['masked'] += 1
        else:
            book[d].append((j, rally.high))
    return book, skipped


def baseline_attribution(ledger, panel, context, settings):
    legs = {(leg['code'], context['days'][d]) for leg in context['snap']['legs']
            for d in range(leg['first'], leg['peak']+1)}
    rows = [marked_parts(t, settings, panel['close'][:, context['ci'][t['code']]],
                        context['di'][t['entry']], context['di'][t['exit']], context['days'], legs)
            for t in ledger['trades']]
    inside, outside = map(fsum, zip(*rows, strict=True)) if rows else (0., 0.)
    assert isclose(inside+outside-ledger['margin'], ledger['curve']['equity'][-1]-1, abs_tol=1e-9)
    return dict(inside=inside, outside=outside, financing=ledger['margin'])


def outcomes(trades, curve, long_curve, audit, weak, context):
    ranges = {year: [n for n, day in enumerate(curve['days']) if day.startswith(year)] for year in YEARS}
    result = {}
    for year, indices in ranges.items():
        initial = curve['equity'][indices[0]-1] if indices[0] else 1.
        initial_long = long_curve['equity'][indices[0]-1] if indices[0] else 1.
        weak_days = [n for n in indices if context['di'][curve['days'][n]] in weak]
        entered = [t for t in trades if t['entry'].startswith(year)]
        shorts = [t for t in entered if t['side'] < 0]
        closed = [t for t in shorts if t['why'] != 'end']
        short_pnl = fsum(audit[n]['short_pnl'] for n in indices) if audit else 0.
        assert isclose(curve['equity'][indices[-1]]-initial,
                       long_curve['equity'][indices[-1]]-initial_long+short_pnl, abs_tol=1e-9)
        result[year] = dict(
            longs=len(entered)-len(shorts), shorts=len(shorts), share=len(shorts)/len(entered) if entered else None,
            realized=fsum(t['pnl'] for t in closed),
            marked=short_pnl/initial, marked_initial=short_pnl,
            win=ea.annual_stats(shorts)['win_rate'],
            weak_short=fsum(audit[n]['short_pnl'] for n in weak_days)/initial if audit else 0.,
            weak_total=fsum(curve['equity'][n]-(curve['equity'][n-1] if n else 1.)
                            for n in weak_days)/initial,
            weak_days=len(weak_days),
        )
    return result


def combined(candidate, reference, base, long_path, short_trades, equity, audit, end_fee, context, panel, fingerprint):
    days = base['curve']['days']
    trades = base['trades'] + short_trades
    curve = dict(days=days, equity=equity)
    digest = ea.Q.digest([trades, curve])
    ledger = dict(base, arm=candidate, curve=curve, trades=trades, sha256=digest, short_audit=audit,
                  reference_sha256=base['sha256'], short_end_fee=end_fee)
    legs = context['snap']['legs']
    coverage = funnel.effective_coverage(panel, ledger, legs)
    year_by_key = {leg['key']: leg['first_date'][:4] for leg in legs}
    annual = {}
    behavior = {}
    periods = ea.dn.period_results(curve)
    looks = {
        'single_peak': max, 'gross_peak': max, 'concurrent_peak': max,
        'gross_mean': fmean, 'concurrent_mean': fmean,
    }
    sources = {'single_peak': 'single_peak', 'gross_peak': 'gross', 'concurrent_peak': 'count',
               'gross_mean': 'gross', 'concurrent_mean': 'count'}
    for year in YEARS:
        own = [t for t in trades if t['entry'].startswith(year)]
        stats = funnel.trade_stats(own, invested=True)
        segments = [r['score'] for r in coverage if year_by_key[r['key']] == year]
        assert len(segments) == reference['annual'][year]['segments']
        annual[year] = dict(return_=periods['returns']['year'][year], segments=len(segments),
                            effective_coverage=fmean(segments), payoff_invested=stats['payoff_invested'],
                            win=stats['win'], short_share=sum(t['side'] < 0 for t in own)/len(own) if own else None)
        annual[year]['return'] = annual[year].pop('return_')
        marks = [d for d in audit if d['day'].startswith(year)]
        behavior[year] = dict(reference['behavior'][year], **{
            k: calc([d[sources[k]] for d in marks]) for k, calc in looks.items()
        })
    filled = {row['day']: len(row['accepted']) for row in audit}
    count = max(max(row['count'], row['open_count']) for row in audit)
    ledger_cash = dict(curve=curve, trades=trades)
    score = match_score(dict(annual=annual), context['cfg'], YEARS, standard='v4')
    winners = sorted((t['pnl'] for t in trades if t['pnl'] > 0), reverse=True)
    realized = ea.realized_weights(dict(ledger, trades=base['trades']), panel, context)
    realized['max_active'] = max(realized['max_active'],
                                 max((fill['weight'] for row in audit for fill in row['accepted']), default=0.))
    row = dict(
        reference, arm=candidate, score=score, annual=annual, behavior=behavior, periods=periods,
        captures={r['key']: r for r in coverage},
        capture_count=sum((r['capture'] or 0.) >= .5 for r in coverage),
        manifest=replace(Manifest.from_dict(reference['manifest']), tool='E2E3', code=fingerprint).to_dict(),
        ledger_sha256=digest, capital=ea.dn.capital(panel, ledger_cash, context),
        daily_behavior=ea.dn.behavior(panel, trades, context['di'], context['ci']),
        max_daily=max(day['entries']+filled[day['day']] for day in base['gate']), max_holdings=count,
        coverage=ea.coverage_counts(context, ledger, reference['captures']), realized=realized,
        trade_stats=ea.annual_stats(trades), top3_share=fsum(winners[:3])/fsum(winners),
        short_limits=dict(
            peak_count=max(d['shorts'] for d in audit), peak_new=max(filled.values()),
            peak_open_gross=max((e['gross'] for d in audit for e in d['accepted']), default=0.),
            peak_total_at_short_fill=max((e['total_gross'] for d in audit for e in d['accepted']), default=0.),
            peak_close_gross=max(d['short_gross'] for d in audit),
            over_cap_days=sum(d['short_gross'] > CAPS[candidate]+1e-10 for d in audit),
            over_total_days=sum(d['gross'] > reference['settings']['max_gross']+1e-10 for d in audit),
            overlap_days=sum(d['overlap'] > 0 for d in audit)),
        cash_error=abs(equity[-1]-1-(
            long_path[-1][4]-1+fsum(t['pnl'] for t in short_trades)+end_fee)),
    )
    assert row['cash_error'] < 1e-9
    row['summary'] = ea.summarize(row)
    row['likeness'] = ea.measure(ledger, row)
    return row, ledger


def main(out):
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    assert shutil.disk_usage(out).free >= 3*1024**3
    prereg = ROOT/'PREREG_CN.md'
    assert prereg.read_bytes() == (out/prereg.name).read_bytes()
    seal = ea.reading(prior.OUT/'manifest.json')
    paths = (prereg, *(ROOT/name for name in ('run.py', 'book.py')),
             *(prior.OUT/name for name in ('manifest.json', 'accounts.jsonl', 'ledgers.jsonl.gz')),
             ea.OUT.with_name('ms2')/'results.json', Path('/root/replication-jobs/task-e2e3-shorts.md'))
    hashes = {str(p): ea.Q.sha(p) for p in paths}
    fingerprint = ea.Q.digest(hashes)
    guard = ea.Q.guard

    def guarded(directory, extra_arrays=()):
        guard(directory, (*extra_arrays, (ea.OUT.with_name('ad1')/'logits.npy').resolve()))

    with patch.object(ea.Q, 'guard', guarded):
        context, _, panel = ea.load()
    ea.Q.OUT = out
    assert seal['pins'] == context['pins']
    assert {str(p): ea.Q.sha(p) for p in prior.INDEX_FILES.values()} == seal['benchmarks']
    hints, roster = ea.scope(context)
    columns = dict(L0=set().union(*hints.values()), N1={j for j, valid in enumerate(roster) if valid},
                   full=set(range(len(context['codes']))))
    rallies = sorted((r for r in first_rallies(panel) if r.eligible(True)),
                     key=lambda r: (r.day, context['codes'][r.column]))
    print(f'{len(rallies)} first-rally signals across {len(columns["full"])} symbols', flush=True)
    bases = {identity(r): r for r in base_rows('accounts.jsonl')}
    assert len(bases) == 26
    n = 0
    with (out/'accounts.jsonl').open('x', encoding='utf-8') as account_stream, gzip.open(
            out/'ledgers.jsonl.gz', 'xt', encoding='utf-8', compresslevel=3) as ledger_stream:
        for base in base_rows('ledgers.jsonl.gz'):
            key = identity(base)
            pool, level, seed = key
            reference = bases.pop(key)
            assert ea.Q.digest([base['trades'], base['curve']]) == base['sha256'] == reference['ledger_sha256']
            mask = ea.mask_for(panel['close'].shape, seed)
            assert ea.mask_digest(mask) == seal['masks'][str(seed)] == reference['mask_sha256']
            path = list(long_marks(base, panel, context, reference['settings']))
            weak = {context['di'][r['day']] for r in base['gate'] if r['index_below'] == 2}
            reference['shorts'] = outcomes(base['trades'], base['curve'], base['curve'], [], weak, context)
            reference['long_attribution'] = baseline_attribution(base, panel, context, reference['settings'])
            ea.dn.write_row(account_stream, reference)
            ea.dn.write_row(ledger_stream, base)
            n += 1
            for candidate in CAPS:
                orders, skipped = order_book(rallies, columns[pool], mask, weak, candidate, len(context['days']))
                trades, equity, audit, fee = replay(candidate, panel, context, path, orders, reference['settings'])
                row, ledger = combined(candidate, reference, base, path, trades, equity, audit, fee, context, panel,
                                       fingerprint)
                row['shorts'] = outcomes(ledger['trades'], ledger['curve'], base['curve'], audit, weak, context)
                row['short_rejects'] = dict(sum((Counter(a['rejects']) for a in audit), skipped))
                row['short_signal_count'] = sum(len(rows) for rows in orders.values()) + skipped.total()
                row['vs_ridx'] = compare_rows(row, reference, dict(METRICS,
                    short_score=lambda r: r['summary']['annual']['2025']['parts']['short'],
                    weak_2025=lambda r: r['shorts']['2025']['weak_total']))
                assert (row['vs_ridx']['v4']['delta'] is not None) == (pool == 'full')
                assert [t for t in ledger['trades'] if t['side'] == 1] == base['trades']
                assert sum(len(d['accepted']) for d in audit) == len(trades)
                assert sum(row['short_rejects'].values()) + len(trades) == row['short_signal_count']
                ea.dn.write_row(account_stream, row)
                ea.dn.write_row(ledger_stream, ledger)
                n += 1
                rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
                assert rss <= 850
                print(f'{n} {pool} {level} seed={seed} {candidate} v4={row["score"]["score"]:.2f} '
                      f'shorts={len(trades)} holdings={row["max_holdings"]} RSS={rss:.1f} MiB', flush=True)
    assert n == 104 and not bases
    with (out/'manifest.json').open('x', encoding='utf-8') as f:
        ea.dn.write_row(f, dict(count=n, fingerprint=fingerprint, sources=hashes, masks=seal['masks'],
                                pins=context['pins'], benchmarks=seal['benchmarks'], peak_rss_mib=rss,
                                pool_sizes={p: len(c) for p, c in columns.items()}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=OUT)
    main(parser.parse_args().out)
