"""Gate before replaying any E2E7 strategy and pair with authenticated R-idx controls."""
import argparse
import csv
import gzip
from itertools import product
from pathlib import Path
import os
import resource
import shutil
from time import perf_counter
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.E2E2.diagnose import market_inputs
from studies.martin_luk.flow.rounds.E2E2.gate import Gate, replay_functions
from studies.martin_luk.flow.rounds.E2E2.run import compare_rows, taste
from studies.martin_luk.flow.rounds.E2E5.attribution import attribution, segment_days
from studies.martin_luk.flow.rounds.E2E5.run import hard_lines
from studies.martin_luk.flow.rounds.E2E6 import run as previous
from studies.martin_luk.flow.rounds.LK1.likeness import read_rows

from .pool import BASE, MIN_SEGMENTS, build

ROOT = Path(__file__).resolve().parent
OUT = previous.JOBS/'e2e7'
TASK = previous.JOBS/'task-e2e7-cleanpool.md'
PREVIOUS = previous.OUT
ea, key = previous.ea, previous.key
LEVELS, SEEDS, YEARS = ea.LEVELS, ea.SEEDS, ea.YEARS
METRICS = previous.METRICS
DUMP = previous.dump
RESULTS = ('accounts.jsonl', 'ledgers.jsonl.gz', 'segments.csv')


def peak_rss():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024


def controls(seal):
    for name in ('accounts.jsonl', 'ledgers.jsonl.gz'):
        assert ea.Q.sha(PREVIOUS/name) == seal['outputs'][name], name
    rows = {key(r): r for r in read_rows(PREVIOUS/'accounts.jsonl') if r['arm'] == BASE}
    assert len(rows) == 28
    return rows


def cases(chosen):
    for seed, level in product(SEEDS, LEVELS):
        for arm in chosen.values():
            yield arm, 'full', level, seed, 'PF1'
            if seed == 0:
                yield arm, 'full', level, 0, 'code'
                yield arm, 'N1', level, 0, 'PF1'


def prepare():
    locked = ROOT/'PREREG_CN.md'
    assert locked.read_bytes() == (OUT/locked.name).read_bytes()
    logits = ea.OUT.with_name('ad1')/'logits.npy'
    guard = ea.Q.guard

    def guarded(directory, extra_arrays=()):
        guard(directory, (*extra_arrays, logits.resolve()))

    with patch.object(ea.Q, 'guard', guarded):
        context, stages, panel = ea.load()
    ea.Q.OUT = OUT
    return context, stages, panel


def measure(context, stages, panel, features, seal, started):
    days = context['days']
    dates = [d for d, day in enumerate(days) if ea.PERIOD[0] <= day <= ea.PERIOD[1]]
    limits = ea.reading(previous.BASE_DIR/'manifest.json')['limits']
    books, gate, strong_peers = build(panel, features, context, stages, dates, limits)
    original = ea.reading(ea.OUT/'manifest.json')['counts']['pooled/full']
    assert {days[d]: r for d, r in books[BASE].counts.items()} == original
    assert len(gate['measured'][BASE]['segments']) == 28
    assert all(gate['measured'][a]['early'] >= MIN_SEGMENTS for a in gate['chosen'].values())
    assert context['pins'] == seal['pins']
    gate.update(daily={a: {days[d]: r for d, r in b.counts.items()} for a, b in books.items()})
    gate['seconds'] = perf_counter()-started
    gate['peak_rss_mib'] = peak_rss()
    return books, gate, strong_peers


def replay(books, chosen, peers, context, panel, features, strong_peers, seal, fingerprint):
    days = context['days']
    _, below = market_inputs(days)
    logits = ea.Preferences(context).values[0]
    rankings = {'PF1': logits, 'code': np.broadcast_to(np.float32(np.nan), logits.shape)}
    if 'C3-soft' in chosen.values():
        soft = logits.copy()
        soft[1:] += strong_peers
        rankings['soft'] = soft
    _, roster = ea.scope(context)
    names = {arm: books[arm].restrict(roster, np.broadcast_to(True, panel['close'].shape))
             for arm in chosen.values()}
    spans = segment_days(context)
    simulate, run_case = replay_functions()
    count = 0
    with ((OUT/RESULTS[0]).open('x', encoding='utf-8') as accounts,
          gzip.open(OUT/RESULTS[1], 'xt', encoding='utf-8', compresslevel=3) as ledgers,
          (OUT/RESULTS[2]).open('x', newline='', encoding='utf-8') as csv_file):
        writer = None
        for count, (arm, pool, level, seed, sort) in enumerate(cases(chosen), 1):
            mask = ea.mask_for(panel['close'].shape, seed)
            assert ea.mask_digest(mask) == seal['masks'][str(seed)]
            book = books[arm] if pool == 'full' else names[arm]
            logits = rankings['soft' if arm == 'C3-soft' and sort == 'PF1' else sort]
            case = dict(arm='E-a', fold='pooled', delayed=False, pool=pool, leverage=level, seed=seed)
            gate = Gate(BASE, days, below)
            row, ledger = run_case(context, panel, features, book.signals, book.counts, logits,
                                   simulate, case, mask, fingerprint, gate=gate)
            row.update(arm=arm, sort=sort)
            ledger.update(arm=arm, sort=sort)
            for field in ('stops', 'competition', 'attempts', 'proof_attempts'):
                ledger.pop(field, None)
            row['manifest'] = dict(row['manifest'], tool='E2E7', pool=dict(row['manifest']['pool'], kind='hindsight'))
            row['hard'] = hard_lines(row)
            row['annual_pool'], details = previous.coverage(row, ledger, context, panel, book, features, mask)
            if pool == 'full':
                row['taste'] = taste(ledger, features, context)
                row['attribution'] = attribution(dict(ledger, gate=list(gate.trace.values())),
                                                 row, panel, context, spans)
                for detail in details:
                    item = dict(arm=arm, sort=sort, leverage=level, seed=seed, **detail)
                    if writer is None:
                        writer = csv.DictWriter(csv_file, list(item))
                        writer.writeheader()
                    writer.writerow(item)
            row['vs_ridx'] = compare_rows(row, peers[BASE, pool, level, seed, sort], METRICS)
            if sort == 'code':
                row['vs_pf1'] = compare_rows(row, peers[arm, pool, level, seed, 'PF1'], METRICS)
            elif seed == 0:
                peers[key(row)] = row
            ea.dn.write_row(accounts, row)
            ea.dn.write_row(ledgers, ledger)
            print(f'{count} {arm} {pool} {level} {seed} {sort} v4={row["summary"]["v4"]:.2f}'
                  f' trades={len(ledger["trades"])} RSS={peak_rss():.1f} MiB', flush=True)
    return count


def main(preflight_only):
    started = perf_counter()
    assert os.environ.get('RFLOW_SELECTION_ONLY') == '1'
    assert shutil.disk_usage(OUT).free >= 3*1024**3
    seal = ea.reading(PREVIOUS/'manifest.json')
    context, stages, panel = prepare()
    features = ea.Features(panel)
    books, gate, strong_peers = measure(context, stages, panel, features, seal, started)
    gate_path = OUT/'preflight.json'
    if gate_path.exists():
        saved = ea.reading(gate_path)
        assert all(saved[k] == gate[k] for k in gate if k not in ('seconds', 'peak_rss_mib'))
    else:
        DUMP(gate_path, gate)
    print(f'Preflight in {gate["seconds"]:.1f}s, RSS={gate["peak_rss_mib"]:.1f} MiB', flush=True)
    for arm, stats in gate['measured'].items():
        print(f'{arm}: {stats["early"]}/28, {stats["annual"]}', flush=True)
    print(f'Qualified: {gate["chosen"]}', flush=True)
    if preflight_only:
        return
    assert not any((OUT/p).exists() for p in (*RESULTS, 'manifest.json'))
    sources = [ROOT/'PREREG_CN.md', ROOT/'pool.py', Path(__file__).resolve(), TASK, gate_path,
               PREVIOUS/'manifest.json', PREVIOUS/'accounts.jsonl', PREVIOUS/'ledgers.jsonl.gz',
               previous.AUD6, previous.BASE_DIR/'manifest.json', ea.OUT/'manifest.json',
               ea.OUT.with_name('ad1')/'logits.npy', ea.OUT.with_name('ad1')/'probabilities.json',
               ea.OUT.with_name('ms2')/'results.json']
    sources.extend(Path(p) for p in seal['sources'] if p.endswith('.py'))
    hashes = {str(p): ea.Q.sha(p) for p in dict.fromkeys(sources)}
    assert all(hashes[p] == seal['sources'][p] for p in hashes.keys() & seal['sources'].keys())
    peers = controls(seal)
    fingerprint = ea.Q.digest(hashes)
    count = replay(books, gate['chosen'], peers, context, panel, features, strong_peers, seal, fingerprint)
    assert count == 26*len(gate['chosen'])
    DUMP(OUT/'manifest.json', dict(count=count, masks=seal['masks'], pins=context['pins'],
                                        inputs=hashes, fingerprint=fingerprint,
                                        peak_rss_mib=peak_rss(), outputs={p: ea.Q.sha(OUT/p) for p in RESULTS}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--preflight-only', action='store_true')
    main(parser.parse_args().preflight_only)
