"""Replay Q1 and the three registered early protection rules on frozen daily bars."""
from dataclasses import asdict, replace
from functools import partial
import gzip
import json
from pathlib import Path
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.EX13 import run as ex13
from studies.trader_replication import system
from studies.trader_replication.contract import Manifest

OUT = ex13.OUT.with_name('ex14')
ROOT = Path(__file__).resolve().parent
Q, accounts, dn, ex1, ex5, ex12 = ex13.Q, ex13.accounts, ex13.dn, ex13.ex1, ex13.ex5, ex13.ex12
IDENTITY, LEVELS, SEEDS = ex13.IDENTITY, ex13.LEVELS, ex13.SEEDS
BASE = 'Q1'
CANDIDATES = ('E1', 'E2', 'E3')
RULES = {
    BASE: system.DailyLongExit(ema21_after_r=2.),
    'E1': system.DailyLongExit(ema21_after_r=2.),
    'E2': system.DailyLongExit(atr_buffer=1., ema21_after_r=2.),
    'E3': system.DailyLongExit(ema21_after_r=1.),
}
BASELINE_FIELDS = ('ledger_sha256', 'annual', 'score', 'capital', 'captures', 'periods', 'proof')


def resources():
    return ex5.resources(OUT)


def half_segments(row):
    return {year: sum(c['key'].split(':')[1].startswith(year) and (c['capture'] or 0) >= .5
                      for c in row['captures'].values()) for year in dn.YEARS}


def replay(book, execute, arm, pool, leverage, seed, mask, source):
    book.engines = {'P2': partial(execute, daily_structure_before_ema21=True) if arm == 'E1' else execute}
    with patch.dict(ex5.EXITS, C1=RULES[arm]):
        row, ledger = ex12.replay(book, 'P2', pool, leverage, seed, mask, source)
    manifest = Manifest.from_dict(row['manifest'])
    row.update(arm=arm, manifest=replace(manifest, tool='EX14').to_dict(),
               early_structure=arm == 'E1', half_segments=half_segments(row))
    ledger['arm'] = arm
    assert row['exit_rule'] == asdict(RULES[arm])
    assert sum(row['half_segments'].values()) == row['capture_count']
    return row, ledger


def run(runs, ledgers):
    historical = ex1.read(ex13.OUT/'run_manifest.json')
    masks = historical['mask_sha256']
    with (ex13.OUT/'runs.jsonl').open() as past:
        history = {ex13.identity(row): row for row in map(json.loads, past) if row['arm'] == BASE}
    source_paths = set(historical['sources']) | {str(p.relative_to(Path.cwd())) for p in (
        ROOT/'PREREG_CN.md', ROOT/'test_timing.py', ROOT/'run.py',
        Path(system.__file__).resolve(), Path(ex13.__file__).resolve(), Path(ex12.__file__).resolve())}
    sources = {path: Q.sha(path) for path in sorted(source_paths)}
    source = Q.digest(sources)
    inputs = {str(p): Q.sha(p) for p in (ex13.OUT/'run_manifest.json', ex13.OUT/'runs.jsonl',
                                       ex12.SEGMENTS)}
    book = accounts.Accounts()
    x = book.context
    assert historical['pins'] == x['pins'] and x['snap']['end'] == '2025-12-31'
    assert x['A']['close'].shape == (752, 3433) and len(x['snap']['legs']) == 28
    Q.OUT = OUT
    execute = ex13.engines()[BASE]
    comparisons = {}
    reproductions = 0
    l0_halves = {}

    def block(pool, leverage, seed, mask, variants):
        nonlocal reproductions
        for arm in (BASE, *variants):
            key = arm, pool, leverage, seed
            row, ledger = replay(book, execute, *key, mask, source)
            if arm == BASE:
                baseline = row
                if key in history:
                    old = history[key]
                    assert old['mask_sha256'] == masks[str(seed)]
                    for field in BASELINE_FIELDS:
                        assert Q.digest(row[field]) == Q.digest(old[field]), (key, field)
                    reproductions += 1
            else:
                for field in ('settings', 'proof_policy', 'config'):
                    assert row.get(field) == baseline.get(field), (key, field)
            value = ex1.compare_row(row, baseline)
            assert (value['delta'] is None) == (pool == 'L0'), value
            assert key not in comparisons
            comparisons[key] = value
            row.update(comparison=value, mask_sha256=masks[str(seed)], rss_mib=resources())
            if pool == 'L0' and seed == 0:
                l0_halves[arm, leverage] = row['half_segments']['2025']
            dn.write_row(runs, row)
            dn.write_row(ledgers, ledger)
            runs.flush()
            print(*key, f'{value["candidate"]:.6f}', row['half_segments'],
                  f'{row["rss_mib"]:.1f} MiB', flush=True)

    for leverage in LEVELS:
        block('L0', leverage, 0, None, CANDIDATES)
    best = max(CANDIDATES, key=lambda arm: comparisons[arm, 'L0', 'L2.8', 0]['candidate'])
    expanded = {lev: [arm for arm in CANDIDATES if ex12.qualifies(comparisons[arm, 'L0', lev, 0])]
                for lev in LEVELS}
    supports = [arm for arm in expanded['L2.8'] if l0_halves[arm, 'L2.8'] > l0_halves[BASE, 'L2.8']]
    print('L0 highest v4', best, 'extensions', expanded, 'hypothesis', supports, flush=True)

    book.full = accounts.dk2.prepare(x, None, saved_bands=book.upstream['bands'])[:2]
    for leverage in LEVELS:
        block('full', leverage, 0, None, CANDIDATES)
    columns, original = zip(*[(j, x['ci'][str(code)])
                              for j, code in enumerate(book.local['A']['codes'])
                              if str(code) in x['ci']], strict=True)
    for seed in SEEDS[1:]:
        mask = ex13.mask_for(x['A']['close'].shape, seed, masks[str(seed)])
        if any(expanded.values()):
            local = np.zeros(book.local['A']['close'].shape, dtype=bool)
            local[:, columns] = mask[:, original]
            for leverage, variants in expanded.items():
                if variants:
                    block('L0', leverage, seed, local, variants)
        block('full', 'L2.8', seed, mask, (best,))
    specs = [('full', 'L2.8', best),
             *(('L0', lev, arm) for lev, variants in expanded.items() for arm in variants)]
    paired = {'/'.join((pool, lev, arm)): ex12.paired(
        [comparisons[arm, pool, lev, seed] for seed in SEEDS], pool) for pool, lev, arm in specs}
    assert reproductions == 14
    return dict(best=best, expanded=expanded, supports=supports, paired=paired,
                count=len(comparisons), q1_reproductions=reproductions, mask_sha256=masks,
                pins=x['pins'], inputs=inputs, sources=sources, fingerprint=source, rss_mib=resources())


if __name__ == '__main__':
    resources()
    with ((OUT/'runs.jsonl').open('x') as runs,
          (OUT/'ledgers.jsonl.gz').open('xb') as raw,
          gzip.open(raw, 'wt', compresslevel=3) as ledgers):
        summary = run(runs, ledgers)
    with (OUT/'run_manifest.json').open('x') as output:
        dn.write_row(output, summary)
