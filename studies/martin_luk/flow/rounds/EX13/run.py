"""Replay the two EX13 candidates and fill the missing P2 full-pool L1 accounts."""
from dataclasses import replace
import gzip
import json
from pathlib import Path
from types import CodeType
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.EX10 import run as ex10
from studies.martin_luk.flow.rounds.EX10b import run as ex10b
from studies.martin_luk.flow.rounds.EX12 import run as ex12
from studies.trader_replication.contract import Manifest

OUT = ex10.OUT.with_name('ex13')
ROOT = Path(__file__).resolve().parent
Q, accounts, dn, ex1, ex5 = ex10.Q, ex10.accounts, ex10.dn, ex10.ex1, ex10.ex5
IDENTITY, LEVELS, SEEDS = ex10.ARM_KEYS, ex12.LEVELS, ex12.SEEDS
CAPS = {'C1': .02, 'P2': .02, 'R05': None, 'Q1': None, 'Q2': .04}
HISTORY = {ex10.OUT: ('C1',), ex10b.OUT: ('R05',), ex12.OUT: ('P2',)}
PAIRS = ex10b.PAIRS
NEW_KEYS = {(arm, *pair) for pair in PAIRS for arm in ('Q1', 'Q2')}
NEW_KEYS.update(('P2', 'full', 'L1', seed) for seed in SEEDS)


def entry_code(engine):
    entry, = (c for c in engine.__code__.co_consts if isinstance(c, CodeType) and c.co_name == 'open_pos')
    return entry


def engines():
    p2 = ex12.proof_engine(False)
    q1 = ex12.proof_engine(False)
    # P2 and R05 change separate blocks in the same simulator. Reuse R05's
    # compiled admission function while leaving the historical sources sealed.
    old_entry = entry_code(q1)
    new_entry = entry_code(ex10b.entry_engine('R05'))
    assert old_entry.co_freevars == new_entry.co_freevars and old_entry.co_cellvars == new_entry.co_cellvars
    q1.__code__ = q1.__code__.replace(co_consts=tuple(
        new_entry if c is old_entry else c for c in q1.__code__.co_consts))

    def q2(px, ema, rules, *args, **kwargs):
        assert kwargs['joint_policy'] is None and rules.trial_pool_risk == .02
        return p2(px, ema, replace(rules, trial_pool_risk=CAPS['Q2']), *args, **kwargs)

    return {'P2': p2, 'Q1': q1, 'Q2': q2}


def identity(row):
    return tuple(row[k] for k in IDENTITY)


def history():
    rows = {}
    for directory, arms in HISTORY.items():
        with (directory/'runs.jsonl').open() as source:
            for row in map(json.loads, source):
                key = identity(row)
                if row['arm'] in arms and key[1:] in PAIRS:
                    assert key not in rows
                    rows[key] = row
    assert set(rows) == {(arm, *pair) for arm in ('C1', 'R05', 'P2') for pair in PAIRS
                         if (arm, *pair) not in NEW_KEYS}
    return rows


def mask_for(shape, seed, digest):
    mask = None if seed == 0 else np.random.default_rng(1000 + seed).random(shape) < .02
    assert ex10.mask_digest(mask) == digest
    return mask


def resources():
    return ex5.resources(OUT)


def run(runs, ledgers):
    previous = ex1.read(ex10.OUT/'run_manifest.json')
    risk = ex1.read(ex10b.OUT/'run_manifest.json')
    proof = ex1.read(ex12.OUT/'results.json')
    masks = previous['mask_sha256']
    assert masks == risk['mask_sha256'] == proof['mask_sha256'] and len(set(masks.values())) == 11
    refs = history()
    assert all(row['mask_sha256'] == masks[str(key[3])] for key, row in refs.items())
    source_paths = set(previous['sources']) | set(risk['sources']) | set(proof['sources'])
    source_paths.update(str(p.relative_to(Path.cwd())) for p in (ROOT/'run.py', ROOT/'PREREG_CN.md'))
    sources = {p: Q.sha(p) for p in sorted(source_paths)}
    fingerprint = Q.digest(sources)
    input_paths = [directory/'runs.jsonl' for directory in HISTORY]
    input_paths.extend((ex10.OUT/'run_manifest.json', ex10b.OUT/'run_manifest.json',
                        ex12.OUT/'results.json', ex12.SEGMENTS))
    inputs = {str(p): Q.sha(p) for p in input_paths}
    book = accounts.Accounts()
    assert book.context['pins'] == previous['pins'] == risk['pins'] == proof['pins']
    shape = book.context['A']['close'].shape
    assert shape == (752, 3433) and len(book.context['snap']['legs']) == 28
    Q.OUT = OUT
    execute = engines()
    completed = set()
    current_seed, mask = None, None
    with (patch.object(ex10, 'TARGETS', dict.fromkeys(execute)),
          patch.dict(ex5.PROOFS, C1=ex12.POLICIES['P2'])):
        for pool, leverage, seed in PAIRS:
            if pool == 'full' and book.full is None:
                book.full = accounts.dk2.prepare(book.context, None, saved_bands=book.upstream['bands'])[:2]
            if seed != current_seed:
                mask = mask_for(shape, seed, masks[str(seed)])
                current_seed = seed
            baseline = refs['C1', pool, leverage, seed]
            for arm in execute:
                key = arm, pool, leverage, seed
                if key not in NEW_KEYS:
                    continue
                row, ledger = ex10.replay(book, *key, mask, fingerprint, execute[arm])
                manifest = replace(Manifest.from_dict(row['manifest']), tool='EX13')
                row.update(manifest=manifest.to_dict(), mask_sha256=masks[str(seed)],
                           opening_pool_cap=CAPS[arm], rss_mib=resources())
                for field in ('settings', 'exit_rule'):
                    assert Q.digest(row[field]) == Q.digest(baseline[field]), (key, field)
                comparison = ex1.compare_row(row, baseline)
                assert (comparison['delta'] is None) == (pool == 'L0'), comparison
                row['comparison'] = comparison
                dn.write_row(runs, row)
                dn.write_row(ledgers, ledger)
                runs.flush()
                completed.add(key)
                print(*key, f'{comparison["candidate"]:.6f}', len(ledger['entries']),
                      f'{row["rss_mib"]:.1f} MiB', flush=True)
    assert completed == NEW_KEYS
    return dict(count=len(completed), reused=len(refs), mask_sha256=masks, inputs=inputs, sources=sources,
                fingerprint=fingerprint, pins=book.context['pins'], rss_mib=resources())


if __name__ == '__main__':
    resources()
    with ((OUT/'runs.jsonl').open('x') as runs, (OUT/'ledgers.jsonl.gz').open('xb') as raw,
          gzip.open(raw, 'wt', compresslevel=3) as ledgers):
        seal = run(runs, ledgers)
    with (OUT/'run_manifest.json').open('x') as final:
        dn.write_row(final, seal)
