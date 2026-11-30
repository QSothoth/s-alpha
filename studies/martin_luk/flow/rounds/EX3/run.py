"""Replay EX3 through the frozen EX2 R1 and full-pool EX1-A entry paths."""
from collections import Counter
from dataclasses import asdict, replace
import gzip
import json
from pathlib import Path
import resource
import shutil
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.EX2 import run as ex2
from studies.trader_replication import system
from studies.trader_replication.contract import Manifest, Timing, timing

OUT = Path('/root/replication-jobs/ex3')
R1 = 'R1'
PROOF_PATH = Timing('close', 'prior_close', 'next_open')
VARIANTS = {
    'A1': system.DailyProof(freeze_stop=True),
    'A2': system.DailyProof(targets=(.30,), freeze_stop=True),
    'A3': system.DailyProof(risk_fraction=.02, freeze_stop=True),
}
ex1, dn, dk2, H = ex2.ex1, ex2.dn, ex2.dk2, ex2.H


def seed_rows(directory):
    with (directory/'runs.jsonl').open() as file:
        return {(r['arm'], r['pool'], r['leverage']): r for r in map(json.loads, file) if r['seed'] == 0}


def with_proof(replay, arm):
    policy = VARIANTS.get(arm)
    if policy is None:
        return replay()
    simulate = dn.evaluator.simulate
    state = {}

    def engine(A, *args, **kwargs):
        account, tracks = simulate(A, *args, **dict(kwargs, daily_proof=policy))
        audit = tracks['timing']
        adds = [event for event in audit.decisions if event.action == 'add']
        assert not timing.check(audit.decisions)
        assert all(event.known.phase == 'close' and event.fill.phase == 'open' and
                   event.known.session + 1 == event.fill.session for event in adds)
        traces = tracks.get('daily_proofs', [])
        fills = Counter((str(A['days'][event.fill.session]), event.code) for event in adds)
        assert fills == Counter((event['day'], event['code']) for event in traces if event['status'] == 'filled')
        state.update(proof_attempts=traces, protection=tracks['daily_long_stops'])
        return account, tracks

    with patch.object(dn.evaluator, 'simulate', engine):
        row, ledger = replay()
    manifest = Manifest.from_dict(row['manifest'])
    paths = manifest.timing.paths or (manifest.timing,)
    if PROOF_PATH not in paths:
        paths += (PROOF_PATH,)
    manifest = replace(manifest, timing=Timing(paths=paths))
    row.update(arm=arm, manifest=manifest.to_dict(), proof_policy=asdict(policy),
               proof=dict(Counter(event['status'] for event in state['proof_attempts'])))
    ledger.update(arm=arm, **state)
    return row, ledger


def main():
    dn.resources(OUT)
    if shutil.disk_usage(OUT).free < 3*1024**3:
        raise RuntimeError('Disk free space below 3 GiB')
    q = H.J.Q
    history = seed_rows(ex1.OUT)
    prior = seed_rows(ex2.OUT)
    old_results = ex1.read(ex1.OUT/'results.json')
    dk2_baseline = ex1.frozen_rows()
    theta = H.config(old_results['config'])
    paths = [__file__, Path(__file__).with_name('test_timing.py'), system.__file__, ex2.__file__, ex2.orders.__file__,
             ex1.__file__, H.__file__, H.J.__file__, dn.evaluator.__file__, dn.__file__, dk2.__file__,
             Path(__file__).with_name('PREREG_CN.md')]
    sources = {str(Path(p).resolve().relative_to(Path.cwd())): q.sha(p) for p in paths}
    fingerprint = q.digest(sources)

    with ((OUT/'runs.jsonl').open('w') as runs,
          gzip.open(OUT/'ledgers.jsonl.gz', 'wt', compresslevel=3) as ledgers,
          (OUT/'results.json').open('w') as file):
        x = dk2.open_selection()
        assert x['pins'] == old_results['pins'] and len(x['codes']) == 3433
        local = H.J.level_zero(x)
        columns, original = zip(*[(local_j, x['ci'][str(code)])
            for local_j, code in enumerate(local['A']['codes']) if str(code) in x['ci']], strict=True)
        total = 0

        def write(row, ledger, reference=None):
            nonlocal total
            manifest = replace(Manifest.from_dict(row['manifest']), code=fingerprint, tool='EX3')
            row.update(manifest=manifest.to_dict(), rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)
            assert row['rss_mib'] <= 850
            if reference is not None:
                row['comparison'] = ex1.compare_row(row, reference)
                assert row['comparison']['kind'] == 'diagnostic' and row['comparison']['delta'] is None
            dn.write_row(runs, row)
            dn.write_row(ledgers, ledger)
            total += 1
            print(*(row[k] for k in ('pool', 'arm', 'seed', 'leverage')),
                  f"{row['score']['score']:.4f}", row['capture_count'], row.get('proof', {}),
                  f"RSS {row['rss_mib']:.1f} MiB", flush=True)
            return row

        def l0(arm, lev, seed=0, mask=None, reference=None):
            row, ledger = with_proof(lambda: ex2.level_zero(
                x, theta, R1, seed, mask, lev, fingerprint, history[ex2.OLD, 'L0', lev]), arm)
            if seed == 0 and arm == R1:
                saved = prior[R1, 'L0', lev]
                for key in ('ledger_sha256', 'score', 'captures', 'settings', 'config'):
                    assert q.digest(row[key]) == q.digest(saved[key]), key
            return write(row, ledger, reference)

        primary = {}
        for lev in ex2.LEVERAGES:
            base = l0(R1, lev)
            for arm in VARIANTS:
                primary[arm, lev] = l0(arm, lev, reference=base)
        best = max(VARIANTS, key=lambda arm: primary[arm, 'L2.8']['comparison']['candidate'])
        comparison = primary[best, 'L2.8']['comparison']
        expanded = comparison['candidate'] >= comparison['reference'] + 3
        pairs = {}
        if expanded:
            pairs[0] = comparison
            for seed in dn.SEEDS[1:]:
                raw = np.random.default_rng(1000+seed).random(x['A']['close'].shape) < .02
                mask = np.zeros(local['A']['close'].shape, dtype=bool)
                mask[:, columns] = raw[:, original]
                del raw
                base = l0(R1, 'L2.8', seed, mask)
                pairs[seed] = l0(best, 'L2.8', seed, mask, base)['comparison']

        dn.resources(OUT)
        features, flags, _ = dk2.prepare(x, None, saved_bands=old_results['bands'])
        for lev in ex2.LEVERAGES:
            def replay():
                return ex1.play(x, theta, ex2.OLD, 2, 0, None, lev, fingerprint, features, flags,
                                dk2_baseline[0, lev])

            row, ledger = replay()
            saved = prior[ex2.OLD, 'full', lev]
            for key in ('ledger_sha256', 'score', 'captures', 'settings'):
                assert q.digest(row[key]) == q.digest(saved[key]), key
            base = write(row, ledger)
            for arm in VARIANTS:
                row, ledger = with_proof(replay, arm)
                write(row, ledger, base)

        dn.write_row(file, dict(best=best, comparison=comparison, expanded=expanded, pairs=pairs, count=total,
            policies={k: asdict(v) for k, v in VARIANTS.items()}, sources=sources, fingerprint=fingerprint,
            pins=x['pins'], baseline_ledgers={f'{a} {p} {l}': prior[a, p, l]['ledger_sha256']
                for a, p in ((R1, 'L0'), (ex2.OLD, 'full')) for l in ex2.LEVERAGES},
            rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


if __name__ == '__main__':
    main()
