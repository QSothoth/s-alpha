"""Run the preregistered C1 proof variants and the matched EX10 full-pool comparison."""
from dataclasses import replace
import gzip
import json
from pathlib import Path
from statistics import fmean, stdev
from unittest.mock import patch

import numpy as np

from studies.martin_luk import wf05_engine
from studies.martin_luk.flow.rounds.EX7 import accounts
from studies.martin_luk.flow.rounds.EX10.run import mask_digest
from studies.trader_replication.contract import Manifest

from .proof import proof_engine

OUT = Path('/root/replication-jobs/ex12')
ROOT = Path(__file__).resolve().parent
EX10 = OUT.parent/'ex10'
SEGMENTS = OUT.parent/'orc1/results.json'
Q, ex1, ex2, ex3, ex5, ex6, dn = (
    accounts.Q, accounts.ex1, accounts.ex2, accounts.ex3, accounts.ex5, accounts.ex6, accounts.dn)
CANDIDATES = ('P1', 'P2', 'P3')
ARMS = ('C1', *CANDIDATES)
LEVELS = ('L2.8', 'L1')
SEEDS = tuple(range(11))
POLICIES = {arm: replace(ex5.A1, targets=(.30,), risk_fraction=.01 if arm == 'P2' else None)
            for arm in CANDIDATES} | {'C1': ex5.A1}
IDENTITY = ('arm', 'pool', 'leverage', 'seed')


def replay(book, arm, pool, leverage, seed, mask, source):
    def play():
        if pool == 'L0':
            return ex6.replay(book.context, book.theta, book.l0_ref[ex2.OLD, pool, leverage],
                              source, leverage, seed, mask)
        features, flags = book.full
        return ex5.replay_with_rules(lambda: ex1.play(
            book.context, book.theta, ex2.OLD, 2, seed, mask, leverage, source, features, flags,
            book.frozen[0, leverage]), 'C1')

    with (patch.object(wf05_engine, 'simulate', book.engines[arm]),
          patch.dict(ex5.PROOFS, C1=POLICIES[arm])):
        row, ledger = play()
    manifest = Manifest.from_dict(row['manifest'])
    paths = manifest.timing.paths or (manifest.timing,)
    if ex3.PROOF_PATH not in paths:
        manifest = replace(manifest, timing=replace(manifest.timing, paths=(*paths, ex3.PROOF_PATH)))
    assert manifest.seeds == (seed,) and manifest.period == ('2024-01-02', '2025-12-31')
    row.update(arm=arm, scope='diagnostic', manifest=replace(manifest, code=source, tool='EX12').to_dict())
    ledger['arm'] = arm
    context = book.local if pool == 'L0' else book.context
    if mask is not None:
        ci, di = context['ci'], context['di']
        assert all(not mask[di[t['entry']], ci[t['code']]] for t in ledger['trades'])
    kept = (*IDENTITY, 'trades', 'curve', 'sha256', 'proof_attempts', 'stop_trace', 'attempts')
    return row, {k: ledger[k] for k in kept}


def full_history():
    with (EX10/'runs.jsonl').open() as stream:
        return {r['seed']: r for r in map(json.loads, stream)
                if (r['arm'], r['pool'], r['leverage']) == ('C1', 'full', 'L2.8')}


def qualifies(comparison):
    return comparison['candidate'] >= comparison['reference'] + 3


def paired(comparisons, pool):
    diffs = [c['delta'] if pool == 'full' else c['candidate'] - c['reference'] for c in comparisons]
    return dict(mean=fmean(diffs), se=stdev(diffs)/len(diffs)**.5,
                positive=sum(d > 0 for d in diffs), pairs=len(diffs))


def run(runs, ledgers):
    historical = ex1.read(ex5.OUT/'results.json')
    ex10 = ex1.read(EX10/'run_manifest.json')
    history = full_history()
    assert tuple(sorted(history)) == SEEDS and tuple(dn.SEEDS) == SEEDS
    input_paths = [ex5.OUT/'results.json', ex5.OUT/'runs.jsonl',
                   EX10/'run_manifest.json', EX10/'runs.jsonl', SEGMENTS]
    inputs = {str(path): Q.sha(path) for path in input_paths}
    source_paths = set(historical['sources']) | {
        str(path.relative_to(Path.cwd())) for path in
        (ROOT/'PREREG_CN.md', ROOT/'test_timing.py', ROOT/'proof.py', Path(__file__).resolve())}
    sources = {str(path): Q.sha(path) for path in sorted(source_paths)}
    source = Q.digest(sources)
    book = accounts.Accounts()
    assert book.context['pins'] == historical['pins'] == ex10['pins']
    assert book.context['A']['close'].shape == (752, 3433)
    assert len(book.context['snap']['legs']) == 28
    Q.OUT = OUT
    engines = {require_ema: proof_engine(require_ema) for require_ema in (False, True)}
    book.engines = {arm: engines[arm == 'P3'] for arm in CANDIDATES} | {'C1': wf05_engine.simulate}

    keys = ('ledger_sha256', 'annual', 'score', 'capital', 'captures', 'settings', 'periods', 'proof')
    comparisons, masks = {}, {}

    def block(arms, pool, leverage, seed, mask):
        for arm in arms:
            row, ledger = replay(book, arm, pool, leverage, seed, mask, source)
            if arm == 'C1':
                base = row
                saved = history[seed] if pool == 'full' else book.c1[arm, pool, leverage] if seed == 0 else None
                if saved:
                    for k in keys:
                        assert Q.digest(row[k]) == Q.digest(saved[k]), (pool, leverage, seed, k)
            else:
                assert row['settings'] == base['settings'] and row['exit_rule'] == base['exit_rule']
            comparison = ex1.compare_row(row, base)
            assert (comparison['delta'] is None) == (pool == 'L0'), comparison
            index = arm, pool, leverage, seed
            assert index not in comparisons
            comparisons[index] = comparison
            row.update(comparison=comparison, mask_sha256=masks[seed], rss_mib=ex5.resources(OUT))
            dn.write_row(runs, row)
            dn.write_row(ledgers, ledger)
            runs.flush()
            print(*index, f'{comparison["candidate"]:.6f}', row['capture_count'],
                  row['proof'].get('filled', 0), f'{row["rss_mib"]:.1f} MiB', flush=True)

    masks[0] = None
    assert masks[0] == ex10['mask_sha256']['0']
    for leverage in LEVELS:
        block(ARMS, 'L0', leverage, 0, None)
    best = max(CANDIDATES, key=lambda arm: comparisons[arm, 'L0', 'L2.8', 0]['candidate'])
    expanded = {lev: [arm for arm in CANDIDATES if qualifies(comparisons[arm, 'L0', lev, 0])]
                for lev in LEVELS}
    print('L0 winner', best, 'extension', expanded, flush=True)
    columns, original = zip(*[(j, book.context['ci'][str(code)])
                              for j, code in enumerate(book.local['A']['codes'])
                              if str(code) in book.context['ci']], strict=True)
    book.full = accounts.dk2.prepare(book.context, None, saved_bands=book.upstream['bands'])[:2]
    for seed in SEEDS:
        mask = None if seed == 0 else np.random.default_rng(1000 + seed).random(
            book.context['A']['close'].shape) < .02
        masks[seed] = mask_digest(mask)
        assert masks[seed] == ex10['mask_sha256'][str(seed)]
        if seed and any(expanded.values()):
            local = np.zeros(book.local['A']['close'].shape, dtype=bool)
            local[:, columns] = mask[:, original]
            for leverage, variants in expanded.items():
                if variants:
                    block(('C1', *variants), 'L0', leverage, seed, local)
        block(('C1', best), 'full', 'L2.8', seed, mask)
    specs = [('full', 'L2.8', best), *(('L0', lev, arm) for lev, variants in expanded.items() for arm in variants)]
    pair_stats = {f'{pool}/{lev}/{arm}': paired(
        [comparisons[arm, pool, lev, seed] for seed in SEEDS], pool) for pool, lev, arm in specs}
    return dict(best=best, expanded=expanded, pair_stats=pair_stats, account_count=len(comparisons),
                mask_sha256=masks, pins=book.context['pins'], inputs=inputs, sources=sources,
                fingerprint=source, rss_mib=ex5.resources(OUT))


if __name__ == '__main__':
    ex5.resources(OUT)
    with ((OUT/'runs.jsonl').open('x') as runs, gzip.open(OUT/'ledgers.jsonl.gz', 'xt', compresslevel=3) as ledgers,
          (OUT/'results.json').open('x') as final):
        dn.write_row(final, run(runs, ledgers))
