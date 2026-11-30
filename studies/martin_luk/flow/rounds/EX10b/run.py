"""Replay the EX10b opening sizes through the frozen EX10 account paths."""
from dataclasses import replace
import gzip
import inspect
import json
from pathlib import Path
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.EX10 import run as ex10
from studies.trader_replication import system
from studies.trader_replication.contract import Manifest

OUT = ex10.OUT.with_name('ex10b')
ROOT = ex10.ROOT.with_name('EX10b')
Q, accounts, dn, ex1, ex5 = ex10.Q, ex10.accounts, ex10.dn, ex10.ex1, ex10.ex5
TARGETS = {'C1': None, 'W20p': .20, 'W20n': .20, 'R05': None}
POOLS = {'C1': .02, 'W20p': .06, 'W20n': None, 'R05': None}
LEVELS, ARM_KEYS = ex10.LEVELS, ex10.ARM_KEYS
PAIRS = tuple((pool, levy, seed) for pool, seeds in (('L0', (0,)), ('full', dn.SEEDS))
              for seed in seeds for levy in LEVELS)


def entry_engine(arm):
    if arm == 'C1':
        return system.simulate
    lines, first = inspect.getsourcelines(system.simulate)
    source = '\n' * (first - 1) + ''.join(lines)
    before, entry = source.split('    def open_pos(', 1)
    entry, after = entry.split('    def add_pos(', 1)
    guard = 'rules.joint_search and side > 0'
    cap = POOLS[arm]
    assert entry.count(guard) == 3 and entry.count('rules.trial_pool_risk') == 2
    if cap is None:
        entry = entry.replace(guard, 'False')
    else:
        entry = entry.replace('rules.trial_pool_risk', repr(cap))
    if TARGETS[arm] is not None:
        entry_cap = '            entry_cap = min(.30 if native_long and not daily_trial else trial_weight, cap)'
        risk = '            val = min(cap_room, gross_room, risk_room)'
        assert entry.count(entry_cap) == entry.count(risk) == 1
        entry = entry.replace(entry_cap, entry_cap + f'\n            if native_long:\n                entry_cap = min({TARGETS[arm]!r}, cap)')
        entry = entry.replace(risk, risk + '\n            if native_long:\n'
                              '                risk_room = float("inf")\n'
                              '                val = min(cap_room, gross_room)')
    source = before + '    def open_pos(' + entry + '    def add_pos(' + after
    namespace = {}
    exec(compile(source, system.__file__, 'exec'), vars(system), namespace)
    return namespace['simulate']


def reference_rows():
    with (ex10.OUT/'runs.jsonl').open() as stream:
        return {tuple(row[k] for k in ARM_KEYS[1:]): row for row in map(json.loads, stream)
                if row['arm'] == 'C1'}


def check_c1(row, reference):
    for field in ('ledger_sha256', 'annual', 'score', 'capital', 'captures', 'periods',
                  'proof', 'settings', 'entry_limits', 'mask_sha256'):
        assert Q.digest(row[field]) == Q.digest(reference[field]), (field, row['pool'], row['leverage'], row['seed'])


def resources():
    rss = ex5.resources(OUT)
    assert rss <= 700, rss
    return rss


def run(runs, ledgers):
    previous = ex1.read(ex10.OUT/'run_manifest.json')
    references = reference_rows()
    assert set(references) == set(PAIRS)
    sources = set(previous['sources'])
    sources.update(str(p.relative_to(Path.cwd())) for p in (ROOT/'run.py', ROOT/'PREREG_CN.md'))
    hashes = {p: Q.sha(p) for p in sorted(sources)}
    fingerprint = Q.digest(hashes)
    book = accounts.Accounts()
    assert book.context['pins'] == previous['pins']
    assert len(book.context['codes']) == 3433 and len(book.context['snap']['legs']) == 28
    engines = {arm: entry_engine(arm) for arm in TARGETS}
    Q.OUT = OUT
    count = 0
    current_seed, mask, digest = None, None, None
    with patch.object(ex10, 'TARGETS', TARGETS):
        for pool, levy, seed in PAIRS:
            if pool == 'full' and book.full is None:
                book.full = accounts.dk2.prepare(book.context, None, saved_bands=book.upstream['bands'])[:2]
            if seed != current_seed:
                mask = None if seed == 0 else np.random.default_rng(1000 + seed).random(book.context['A']['close'].shape) < .02
                digest = ex10.mask_digest(mask)
                assert digest == previous['mask_sha256'][str(seed)]
                current_seed = seed
            for arm, engine in engines.items():
                row, ledger = ex10.replay(book, arm, pool, levy, seed, mask, fingerprint, engine)
                manifest = replace(Manifest.from_dict(row['manifest']), tool='EX10b')
                row.update(manifest=manifest.to_dict(), mask_sha256=digest, opening_pool_cap=POOLS[arm])
                if arm == 'C1':
                    base = row
                    check_c1(row, references[pool, levy, seed])
                else:
                    for key in ('settings', 'proof_policy', 'exit_rule'):
                        assert row[key] == base[key], key
                result = ex1.compare_row(row, base)
                assert (result['delta'] is None) == (pool == 'L0'), result
                row.update(comparison=result, rss_mib=resources())
                dn.write_row(runs, row)
                dn.write_row(ledgers, ledger)
                runs.flush()
                print(arm, pool, levy, seed, f'{result["candidate"]:.6f}', len(ledger['entries']),
                      f'{row["rss_mib"]:.1f} MiB', flush=True)
                count += 1
    assert count == len(TARGETS) * len(PAIRS) == 96
    return dict(count=count, mask_sha256=previous['mask_sha256'], sources=hashes, fingerprint=fingerprint,
                pins=book.context['pins'], ex10_runs_sha256=Q.sha(ex10.OUT/'runs.jsonl'), rss_mib=resources())


if __name__ == '__main__':
    resources()
    with ((OUT/'runs.jsonl').open('x') as runs, gzip.open(OUT/'ledgers.jsonl.gz', 'xt', compresslevel=3) as ledgers):
        manifest = run(runs, ledgers)
    with (OUT/'run_manifest.json').open('x') as final:
        dn.write_row(final, manifest)
