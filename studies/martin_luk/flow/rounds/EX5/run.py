"""Run EX5 on the frozen EX2 entry paths and compare through the contract."""
from collections import Counter
from dataclasses import asdict, replace
import gzip
import json
from pathlib import Path
import resource
import shutil
import statistics
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.EX3 import run as ex3
from studies.martin_luk.flow.rounds.EX4 import run as ex4
from studies.trader_replication import system
from studies.trader_replication.contract import Manifest, Timing

ex2, ex1, dn, dk2, H = ex4.ex2, ex4.ex1, ex4.dn, ex4.dk2, ex4.H
OUT = Path('/root/replication-jobs/ex5')
ROOT = Path(__file__).resolve().parent
BASE, BEST_EXIT, NEXT_EXIT, ADD = 'R1', 'X3', 'X2', 'A1'
CANDIDATES = ('C1', 'C2', 'C3')
ARMS = (BASE, BEST_EXIT, ADD, *CANDIDATES)
A1 = ex3.VARIANTS[ADD]
EXITS = {BEST_EXIT: ex4.VARIANTS[BEST_EXIT], 'C1': ex4.VARIANTS[BEST_EXIT],
         'C2': ex4.VARIANTS[NEXT_EXIT], 'C3': ex4.VARIANTS[BEST_EXIT]}
PROOFS = {ADD: A1, 'C1': A1, 'C2': A1, 'C3': replace(A1, second_stage_ema='e21')}
IDENTITY = ('arm', 'pool', 'seed', 'leverage')


def resources(out):
    dn.resources(out)
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    assert rss <= 850, rss
    if shutil.disk_usage(out).free < 3 * 1024**3:
        raise RuntimeError('Disk free space below 3 GiB')
    return rss


def replay_with_rules(play, arm):
    original = dn.evaluator.simulate
    policy = PROOFS.get(arm, False)
    attempts = []

    def simulate(A, *args, **kwargs):
        assert not kwargs.get('daily_proof')
        kwargs['daily_proof'] = policy
        account, tracks = original(A, *args, **kwargs)
        attempts.extend(tracks.get('daily_proofs', ()))
        if policy:
            decisions = [e for e in tracks['timing'].decisions if e.action == 'add']
            assert all(e.known.phase == 'close' and e.fill.phase == 'open'
                       and e.known.session + 1 == e.fill.session for e in decisions)
            fills = Counter((str(A['days'][e.fill.session]), e.code) for e in decisions)
            assert fills == Counter((e['day'], e['code']) for e in attempts if e['status'] == 'filled')
        return account, tracks

    with patch.object(dn.evaluator, 'simulate', simulate):
        row, ledger = ex4.record_replay(play, EXITS.get(arm), save_trace=True)
    ledger['proof_attempts'] = attempts
    row.update(exit_rule=asdict(EXITS.get(arm, system.DailyLongExit())),
               proof_policy=asdict(policy) if policy else None,
               proof=dict(Counter(e['status'] for e in attempts)))
    return row, ledger


def compare_diagnostic(candidate, reference):
    value = ex1.compare_row(candidate, reference)
    assert value['kind'] == 'diagnostic' and value['delta'] is None
    return value


def key(row):
    return tuple(row[name] for name in IDENTITY)


def main(out=OUT):
    resources(out)
    q = H.J.Q
    ex4_result = ex1.read(ex4.OUT/'results.json')
    ex3_result = ex1.read(ex3.OUT/'results.json')
    upstream = ex1.read(ex1.OUT/'results.json')
    h3 = ex3.seed_rows(ex3.OUT)
    h4 = ex3.seed_rows(ex4.OUT)
    ranked = sorted(ex4.VARIANTS, key=lambda arm: -h4[arm, 'L0', 'L2.8']['score']['score'])
    assert ranked[:2] == [ex4_result['best'], NEXT_EXIT] == [BEST_EXIT, NEXT_EXIT]
    assert len(ex4_result['pairs']) == 11 and ex4_result['paired_mean'] > 3
    assert ex3_result['best'] == ADD
    h1 = ex3.seed_rows(ex1.OUT)
    theta = H.config(upstream['config'])
    paths = set(ex4_result['sources']) | set(ex3_result['sources'])
    paths.update(str(path.relative_to(Path.cwd())) for path in
                 (Path(__file__).resolve(), ROOT/'PREREG_CN.md', ROOT/'test_timing.py'))
    sources = {p: q.sha(p) for p in sorted(paths)}
    fingerprint = q.digest(sources)
    input_paths = [folder/name for folder in (ex1.OUT, ex2.OUT, ex3.OUT, ex4.OUT)
                   for name in ('results.json', 'runs.jsonl')]
    input_paths.extend((ex1.OUT/'diagnosis.json', ex2.OUT/'review.json'))
    inputs = {str(path): q.sha(path) for path in input_paths}
    rows = {}

    with ((out/'results.json').open('x') as summary,
          (out/'runs.jsonl').open('x') as runs,
          gzip.open(out/'ledgers.jsonl.gz', 'xt', compresslevel=3) as ledgers):
        x = dk2.open_selection()
        assert x['pins'] == upstream['pins'] == ex3_result['pins'] == ex4_result['pins']
        assert len(x['codes']) == 3433 and x['snap']['end'] == '2025-12-31'

        def write(play, arm, pool, seed, leverage):
            row, ledger = replay_with_rules(play, arm)
            row['arm'] = ledger['arm'] = arm
            old_rows = h3 if arm == ADD else h4
            check = old_rows.get((arm, pool, leverage))
            if check is not None and seed == 0:
                for name in ('ledger_sha256', 'score', 'captures', 'settings', 'capital'):
                    assert q.digest(row[name]) == q.digest(check[name]), (arm, pool, leverage, name)
            manifest = Manifest.from_dict(row['manifest'])
            paths = manifest.timing.paths or (manifest.timing,)
            if arm in PROOFS and ex3.PROOF_PATH not in paths:
                manifest = replace(manifest, timing=Timing(paths=(*paths, ex3.PROOF_PATH)))
            row.update(manifest=replace(manifest, code=fingerprint, tool='EX5').to_dict(),
                       scope='diagnostic', rss_mib=resources(out))
            if arm in CANDIDATES or (arm == ADD and pool == 'full'):
                reference = BEST_EXIT if arm in CANDIDATES else BASE
                row['comparison'] = compare_diagnostic(row, rows[reference, pool, seed, leverage])
            rows[key(row)] = row
            dn.write_row(runs, row)
            dn.write_row(ledgers, ledger)
            print(*key(row), f'{row["score"]["score"]:.6f}', row['capture_count'],
                  f'{row["rss_mib"]:.1f} MiB', flush=True)

        def l0(arm, leverage, seed=0, mask=None):
            write(lambda: ex2.level_zero(x, theta, BASE, seed, mask, leverage, fingerprint,
                                         h1[ex2.OLD, 'L0', leverage]), arm, 'L0', seed, leverage)

        for lev in ex2.LEVERAGES:
            for arm in ARMS:
                l0(arm, lev)
        l0_primary = {arm: rows[arm, 'L0', 0, 'L2.8'] for arm in ARMS}
        best = max(CANDIDATES, key=lambda arm: l0_primary[arm]['comparison']['candidate'])
        nominal = l0_primary[best]['comparison']
        expanded = nominal['candidate'] >= nominal['reference'] + 3
        pairs = {}
        if expanded:
            pairs[0] = nominal
            local = H.J.level_zero(x)['A']
            columns, original = zip(*[(i, x['ci'][str(code)]) for i, code in enumerate(local['codes'])
                                      if str(code) in x['ci']], strict=True)
            for seed in dn.SEEDS[1:]:
                raw = np.random.default_rng(1000+seed).random(x['A']['close'].shape) < .02
                mask = np.zeros(local['close'].shape, dtype=bool)
                mask[:, columns] = raw[:, original]
                del raw
                for arm in (BEST_EXIT, best):
                    l0(arm, 'L2.8', seed, mask)
                pairs[seed] = rows[best, 'L0', seed, 'L2.8']['comparison']
                assert pairs[seed]['reference'] == ex4_result['pairs'][str(seed)]['candidate']

        features, flags, _ = dk2.prepare(x, None, saved_bands=upstream['bands'])
        frozen = ex1.frozen_rows()
        for lev in ex2.LEVERAGES:
            for arm in ARMS:
                write(lambda: ex1.play(x, theta, ex2.OLD, 2, 0, None, lev, fingerprint, features, flags,
                                       frozen[0, lev]), arm, 'full', 0, lev)

        ablation = {}
        for lev in ex2.LEVERAGES:
            primary = {arm: rows[arm, 'L0', 0, lev] for arm in (BASE, BEST_EXIT, ADD, 'C1')}
            ablation[lev] = {name: compare_diagnostic(primary[a], primary[b]) for name, a, b in (
                ('without_add', 'C1', BEST_EXIT), ('without_exit', 'C1', ADD),
                ('add_alone', ADD, BASE), ('exit_alone', BEST_EXIT, BASE),
            )}
        gaps = [v['candidate'] - v['reference'] for v in pairs.values()]
        dn.write_row(summary, dict(best=best, comparison=nominal, expanded=expanded,
            more_half_segments=l0_primary[best]['capture_count'] > l0_primary[BEST_EXIT]['capture_count'],
            pairs=pairs, ablation=ablation, paired_mean=statistics.fmean(gaps) if gaps else None,
            paired_se=statistics.stdev(gaps)/len(gaps)**.5 if gaps else None,
            count=len(rows), pins=x['pins'], inputs=inputs, sources=sources, fingerprint=fingerprint,
            rss_mib=resources(out)))


if __name__ == '__main__':
    main()
