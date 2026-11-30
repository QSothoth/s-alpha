"""Replay the frozen DK2-a baseline and preregistered DK4 policies in one process."""
from dataclasses import asdict
from functools import partial
import gzip
import json
from pathlib import Path
import time
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.DK2 import run as dk2_run, upstream as dk2
from studies.martin_luk.flow.rounds.DN1 import run as dn

from .diagnose import OUT, ROOT
from .orders import BASE, POLICIES, Orders


def preceding_rows():
    with (dk2.OUT/'runs.jsonl').open() as file:
        rows = (json.loads(line) for line in file)
        result = {(r['seed'], r['mode'], r['leverage']): r for r in rows if r['arm'] == 'DK2-a'}
    assert len(result) == 23
    return result


def main():
    dn.resources(OUT)
    q = dn.harness.J.Q
    preceding = preceding_rows()
    prior = json.loads((dk2.OUT/'results.json').read_text())
    supply = json.loads((dk2.OUT/'upstream.json').read_text())
    diagnosis = json.loads((OUT/'diagnosis.json').read_text())
    bands = diagnosis['bands']
    assert bands == prior['bands']
    sources = [ROOT/name for name in ('PREREG_CN.md', 'diagnose.py', 'orders.py', 'run.py', 'test_timing.py')]
    sources.extend(Path(module.__file__).resolve() for module in
                   (dn, dn.harness, dn.harness.J, dn.evaluator, dn.system, dk2, dk2_run, dk2_run.orders, dk2.structure))
    source_shas = {str(p.relative_to(Path.cwd())): q.sha(p) for p in sources}
    fingerprint = q.digest(source_shas)
    start = time.monotonic()
    rows, parity, upstream = {}, {}, {}
    with ((OUT/'runs.jsonl').open('x') as runs, (OUT/'ledgers.jsonl.gz').open('xb') as raw,
          gzip.open(raw, 'wt', compresslevel=3) as ledgers, (OUT/'results.json').open('x') as final):
        x = dk2.open_selection()
        assert x['pins'] == prior['pins'] == diagnosis['pins'] and len(x['codes']) == diagnosis['pool']
        f, flags, _ = dk2.prepare(x, None, saved_bands=bands)
        theta = dn.harness.config({})
        assert q.digest(theta) == q.digest(prior['config'])
        assert x['days'][-1] == '2025-12-31'
        for arm, policy in POLICIES.items():
            with patch.object(dk2, 'Orders', partial(Orders, policy=policy)):
                upstream[arm] = dk2.measure(x, f, flags, (True, False))
            print(arm, 'upstream', {s: upstream[arm][s] for s in dk2.STAGES}, flush=True)
        assert upstream[BASE] == supply['choices']['DK2-a']

        def one(arm, seed, mode, mask, leverage):
            dn.resources(OUT)
            ref = preceding[seed, mode, leverage]
            with patch.object(dk2_run.orders, 'Orders', partial(Orders, policy=POLICIES[arm])):
                row, ledger = dk2_run.replay(x, theta, f, flags, 'DK2-a', seed, mask, ref['excluded'], fingerprint, leverage)
            row['arm'] = ledger['arm'] = arm
            row['policy'] = asdict(POLICIES[arm])
            row['manifest']['tool'] = 'DK4'
            assert q.digest(row['settings']) == q.digest(ref['settings'])
            assert row['excluded'] == ref['excluded'] and row['mode'] == mode
            def identity(manifest):
                return q.digest({k: v for k, v in manifest.items() if k not in ('tool', 'code')})

            assert identity(row['manifest']) == identity(ref['manifest'])
            if arm == BASE:
                assert ledger['sha256'] == ref['ledger_sha256'], (seed, mode, leverage)
                parity[f'{seed}/{mode}/{leverage}'] = ledger['sha256']
            dn.write_row(runs, row)
            dn.write_row(ledgers, ledger)
            print(arm, seed, mode, leverage, 'v4', round(row['score']['score'], 3),
                  f'RSS {row["rss_mib"]:.0f} MiB', flush=True)
            return row

        for seed in dn.SEEDS:
            mask = None if seed == 0 else np.random.default_rng(1000+seed).random(x['A']['close'].shape) < .02
            for mode in ('original', 'removed'):
                for arm in POLICIES:
                    key = dk2_run.BASE if arm == BASE else arm
                    rows[key, seed, mode] = one(arm, seed, mode, mask, 'L2.8')
        cash = [one(arm, 0, 'original', None, 'L1') for arm in POLICIES]
        comparison = dk2_run.comparisons(rows, list(POLICIES))
        dn.write_row(final, dict(accounts=len(rows), L1=cash, comparisons=comparison, parity=parity, upstream=upstream,
                                 config=theta, fingerprint=fingerprint, sources=source_shas, pins=x['pins'],
                                 latest=x['days'][-1], diagnosis_sha256=q.sha(OUT/'diagnosis.json'),
                                 baseline_sha256=q.sha(dk2.OUT/'runs.jsonl'),
                                 cache_files=dn.harness.cache_manifest()['files'], seconds=time.monotonic()-start))


if __name__ == '__main__':
    main()
