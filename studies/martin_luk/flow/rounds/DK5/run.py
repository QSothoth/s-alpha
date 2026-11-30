"""Run the three preregistered DK5 accounts in one selection-only process."""
from collections import Counter
from dataclasses import asdict
from functools import partial
import gzip
import json
from pathlib import Path
import time
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.DK2 import run as dk2_run, upstream as dk2
from studies.martin_luk.flow.rounds.DK4 import orders as dk4_orders, run as dk4_run
from studies.martin_luk.flow.rounds.DN1 import run as dn

ROOT = Path(__file__).resolve().parent
OUT = Path('/root/replication-jobs/dk5')
BASE = 'DK5-0'
ARMS = {BASE: ('DK4-0', False), 'DK5-a': ('DK4-a', True), 'DK5-b': ('DK4-0', True)}


def prior_dk4():
    with (dk4_run.OUT/'runs.jsonl').open() as file:
        rows = {(r['arm'], r['seed'], r['mode'], r['leverage']): r for r in map(json.loads, file)}
    assert len(rows) == 69
    return rows


def comparisons(rows, previous):
    matched = {(dk2_run.BASE if arm == BASE else arm, seed, mode): row
               for (arm, seed, mode), row in rows.items()}
    for seed in dn.SEEDS:
        for mode in ('original', 'removed'):
            matched['DK4-a', seed, mode] = previous['DK4-a', seed, mode, 'L2.8']
    result = dk2_run.comparisons(matched, (*ARMS, 'DK4-a'))
    return result


def main():
    dn.resources(OUT)
    q = dn.harness.J.Q
    previous = prior_dk4()
    preceding = dk4_run.preceding_rows()
    frozen = json.loads((dk4_run.OUT/'results.json').read_text())
    prior = json.loads((dk2.OUT/'results.json').read_text())
    assert frozen['config'] == prior['config']
    sources = [ROOT/name for name in ('PREREG_CN.md', 'run.py', 'test_timing.py')]
    sources.extend(Path(module.__file__).resolve() for module in
                   (dn, dn.harness, dn.harness.J, dn.evaluator, dn.system, dk2, dk2_run, dk2_run.orders,
                    dk2.structure, dk4_orders, dk4_run))
    source_shas = {str(p.relative_to(Path.cwd())): q.sha(p) for p in sources}
    fingerprint = q.digest(source_shas)
    start = time.monotonic()
    rows, parity, cash = {}, {}, []
    with ((OUT/'runs.jsonl').open('x') as runs, (OUT/'ledgers.jsonl.gz').open('xb') as raw,
          gzip.open(raw, 'wt', compresslevel=3) as ledgers, (OUT/'results.json').open('x') as final):
        x = dk2.open_selection()
        bands = prior['bands']
        assert x['pins'] == prior['pins'] == frozen['pins'] and len(x['codes']) == 3433
        assert x['days'][-1] == '2025-12-31' and len(x['snap']['legs']) == 28
        f, flags, _ = dk2.prepare(x, None, saved_bands=bands)
        theta = dn.harness.config({})
        assert q.digest(theta) == q.digest(prior['config'])
        simulate = dn.evaluator.simulate

        def one(arm, seed, mode, mask, leverage):
            dn.resources(OUT)
            base, enabled = ARMS[arm]
            policy = dk4_orders.POLICIES[base]
            ref = previous[base, seed, mode, leverage]
            attempts = []

            def simulate_arm(*args, **kwargs):
                account, track = simulate(*args, **kwargs, daily_proof=enabled)
                attempts.extend(track.get('daily_proofs', ()))
                return account, track

            with (patch.object(dk2_run.orders, 'Orders', partial(dk4_orders.Orders, policy=policy)),
                  patch.object(dn.evaluator, 'simulate', simulate_arm)):
                row, ledger = dk2_run.replay(x, theta, f, flags, 'DK2-a', seed, mask, ref['excluded'],
                                             fingerprint, leverage)
            row['arm'] = ledger['arm'] = arm
            row['policy'] = dict(**asdict(policy), daily_proof=enabled)
            row['proof_attempts'] = dict(Counter(e['status'] for e in attempts))
            ledger['proof_attempts'] = attempts
            row['manifest']['tool'] = 'DK5'
            assert q.digest(row['settings']) == q.digest(ref['settings'])
            assert row['excluded'] == ref['excluded'] and row['mode'] == mode
            for k in ref['manifest']:
                if k not in ('tool', 'code'):
                    assert q.digest(row['manifest'][k]) == q.digest(ref['manifest'][k]), k
            if arm == BASE:
                assert not attempts
                assert ledger['sha256'] == ref['ledger_sha256'] == preceding[seed, mode, leverage]['ledger_sha256']
                parity[f'{seed}/{mode}/{leverage}'] = ledger['sha256']
            dn.write_row(runs, row)
            dn.write_row(ledgers, ledger)
            print(arm, seed, mode, leverage, 'v4', round(row['score']['score'], 3),
                  f'adds {row["proof_attempts"].get("filled", 0)}', f'RSS {row["rss_mib"]:.0f} MiB', flush=True)
            return row

        for seed in dn.SEEDS:
            mask = None if seed == 0 else np.random.default_rng(1000+seed).random(x['A']['close'].shape) < .02
            for mode in ('original', 'removed'):
                for arm in ARMS:
                    rows[arm, seed, mode] = one(arm, seed, mode, mask, 'L2.8')
        cash = [one(arm, 0, 'original', None, 'L1') for arm in ARMS]
        dn.write_row(final, dict(accounts=len(rows), L1=cash, comparisons=comparisons(rows, previous),
                                 parity=parity, config=theta, bands=bands, fingerprint=fingerprint,
                                 sources=source_shas, pins=x['pins'], latest=x['days'][-1],
                                 dk2_sha256=q.sha(dk2.OUT/'runs.jsonl'), dk4_sha256=q.sha(dk4_run.OUT/'runs.jsonl'),
                                 cache_files=dn.harness.cache_manifest()['files'], seconds=time.monotonic()-start))


if __name__ == '__main__':
    main()
