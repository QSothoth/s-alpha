"""Rebuild R003's selection-period G1 without giving its replay future source rows."""
import json
import os
from pathlib import Path
import subprocess
import sys

from studies.martin_luk import rflow_adapter
from studies.trader_replication.rflow import profile, rounds, runner

ROOT = Path(__file__).resolve().parents[6]
FLOW = ROOT/'studies/martin_luk/flow'
OLD = FLOW/'rounds/R003'
DEST = FLOW/'rounds/R003_G1_RECHECK'
CUTS = ('2024-09-30', '2025-09-30', '2025-12-31')


def command(args, log):
    print(log.name, flush=True)
    env = dict(os.environ, OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1',
               TRADER_DATA_MODE='frozen', TRADER_DATA_TAG='trader-data-v1', PYTHONDONTWRITEBYTECODE='1')
    cmd = ['systemd-run', '--scope', '-p', 'CPUQuota=60%', '-p', 'MemoryMax=850M', '-q',
           sys.executable, '-m', *map(str, args)]
    with log.open('x', encoding='utf-8') as stream:
        subprocess.run(cmd, cwd=ROOT, env=env, stdout=stream, stderr=subprocess.STDOUT, check=True)


def same_selection(candidate):
    for cut in CUTS:
        old = profile.read(OLD/'g1'/candidate/f'selection-{cut}.json')
        new = profile.read(DEST/f'selection-{cut}.json')
        for key in ('cut', 'digest', 'days', 'picks', 'counts', 'qqq', 'daily', 'historical_pick_mismatches'):
            if old[key] != new[key]:
                raise ValueError(f'G1 selection changed: {candidate} {cut} {key}')


def same_execution(candidate):
    for cut in CUTS:
        old, new = OLD/'g1'/candidate/f'execution-{cut}', DEST/f'execution-{cut}'
        for name in ('book.json', 'inputs.json'):
            if profile.read(old/name) != profile.read(new/name):
                raise ValueError(f'G1 execution changed: {candidate} {cut} {name}')
        for path in sorted(new.glob('*.npy')):
            if rounds.digest(path) != rounds.digest(old/path.name):
                raise ValueError(f'G1 execution array changed: {candidate} {cut} {path.name}')


def main():
    DEST.mkdir(parents=True, exist_ok=False)
    plan = profile.read(OLD/'plan.json')
    profile.write(DEST/'manifest.json', {'round': 'R003', 'plan': plan, 'selection_version': 'IE47'}, compact=True)
    command(['studies.martin_luk.rflow_g1_support', 'stage', FLOW, OLD/'inputs', DEST], DEST/'stage.log')
    profile.write(Path(__file__).with_name('g1_support_manifest.json'), profile.read(DEST/'support/manifest.json'))
    proofs = {}
    for candidate in ('S1', 'S2'):
        steps = rflow_adapter.g1_steps(FLOW, candidate, DEST, plan)
        if candidate == 'S2':
            for cut in CUTS:
                folder = DEST/f'execution-{cut}'
                for path in folder.iterdir():
                    if not path.is_file():
                        raise ValueError('unexpected G1 scratch directory')
                    path.unlink()
                folder.rmdir()
            (DEST/'g1.json').unlink()
        for i, step in enumerate(steps, 1):
            if candidate == 'S2' and i <= 5:
                continue
            command(step, DEST/f'{candidate}-step-{i}.log')
        same_selection(candidate)
        same_execution(candidate)
        proof = profile.read(DEST/'g1.json')['candidate']
        if not runner.g1_passed(proof):
            raise ValueError('reconstructed G1 failed: '+candidate)
        Path(__file__).with_name('g1-'+candidate+'.json').write_bytes((DEST/'g1.json').read_bytes())
        proofs[candidate] = {'passed': True, 'selection_matches_original': True,
                             'execution_matches_original': True,
                             'g1_sha256': rounds.digest(DEST/'g1.json'),
                             'cuts': list(CUTS[:2])}
        print(json.dumps({candidate: proofs[candidate]}), flush=True)
    profile.write(Path(__file__).with_name('g1_recheck.json'), {'candidates': proofs})


if __name__ == '__main__':
    main()
