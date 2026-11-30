"""Replay the six locked FZ3 accounts on the 2024–25 selection period."""
import argparse
from dataclasses import asdict
from pathlib import Path

from . import cache, fz2, ps1, ps2
from .fz2_report import stage_dir
from .guard import JOBS, check_dates, index_prefix, read_json, sha256
from .replay import INDEX_FILES, digest

OUT = JOBS / 'fz3'
STAGES = fz2.STAGES
RS_ARMS = ((fz2.MODEL, 'L2.8', 'RS-b'), ('Sa_C50', 'L1', 'RS-a'))
SLOTS = (*fz2.SLOTS[:4], *(f'{name}+{mode} {level}' for name, level, mode in RS_ARMS))
PS1_POOLED = ps1.PS1 / 'run/pooled.json'
PS_PINS = {
    PS1_POOLED: 'a7cea273e58d41a04aba2d354b5d88166ad96d6a0e02916e9a68900c5f6813a7',
    ps2.PS2 / 'cross-forward/stress.json': '2db91dcce9526948b55727247f6c5a4c8933a6f28b6243e4fb3600e0821c6f35',
    ps2.PS2 / 'cross-reverse-warm/stress.json': '18a3595352aa90d668b27e8d29b9b8e6b964d63752dc789bf44000795207881b',
    ps2.PS2 / 'aud7/stress.json': 'f13e3dd03ba1de81d734e8046dfb5e01b62a6f964adaa303894310f084943db2',
    ps2.PS2 / 'next-open/stress.json': 'c5cf2cc228156d4a1fc299c88485198f2a569ef84720a2a7b9f5daacb391c106',
}


def pinned_json(path, expected):
    if sha256(path) != expected:
        raise ValueError(f'Archived checksum differs: {path}')
    return read_json(path)


def verify_inputs(runner, frozen):
    for path, expected in frozen['cache_manifests'].items():
        if sha256(path) != expected:
            raise ValueError(f'Cache manifest changed: {path}')
    actual = dict(period=list(fz2.PERIOD), selection=runner.context['pins'], snapshot=str(runner.directory),
                  indexes={name: dict(path=str(path), prefix_digest=digest(index_prefix(path)))
                           for name, path in INDEX_FILES.items()}, book_limits=runner.limits)
    if actual != frozen['selection_inputs']:
        raise ValueError('Selection snapshot, index prefix or account limits differ from FZ2')


def replay_stage(runner, stage, frozen):
    archive_path = stage_dir(fz2.OUT, stage) / f'{stage}.json'
    previous = pinned_json(archive_path, frozen['replay_evidence'][str(archive_path)])
    rs_path = PS1_POOLED if stage == 'pooled' else ps2.PS2 / stage / 'stress.json'
    rs_archive = pinned_json(rs_path, PS_PINS[rs_path])
    if previous['stage'] != stage or previous['guard_denied'] or rs_archive['guards_denied']:
        raise ValueError(f'Invalid selection archive for {stage}')
    if stage != 'pooled' and (rs_archive['stage'] != stage or rs_archive['prereg_sha256'] != ps2.PREREG_SHA):
        raise ValueError(f'Invalid PS2 archive for {stage}')

    accounts, specs, origins, checks = {}, {}, {}, {}

    def record(slot, level, recipe, row, archive, path):
        specs[slot] = asdict(recipe)
        if not archive:
            accounts[slot] = {0: row}
            origins[slot] = None
            return
        expected_seeds = range(11) if stage == 'pooled' else (0,)
        if sorted(map(int, archive)) != list(expected_seeds):
            raise ValueError(f'Unexpected seeds for {slot} / {stage}')
        for seed, saved in archive.items():
            check_dates(saved['manifest']['period'])
            if (saved['seed'], saved['leverage'], saved['model'], saved['fold']) != (
                    int(seed), level, recipe.model, recipe.fold):
                raise ValueError(f'Invalid archived account: {slot} / {stage} / {seed}')
        checks[slot] = fz2.seed_zero(row, archive['0'])
        accounts[slot] = archive
        origins[slot] = str(path)

    for slot, (name, level) in zip(SLOTS[:4], fz2.ARMS[:4], strict=True):
        recipe = fz2.recipe_for(stage, name)
        if digest(asdict(recipe)) != digest(previous['specs'][slot]):
            raise ValueError(f'FZ2 recipe differs: {slot} / {stage}')
        row, tape = runner.evaluate(recipe, level, 0)
        del tape
        record(slot, level, recipe, row, previous['accounts'][slot], archive_path)

    bases = {level: fz2.recipe_for(stage, name) for name, level, _ in RS_ARMS}
    signals = ps1.signals_for(runner, bases)
    for slot, (_, level, mode) in zip(SLOTS[4:], RS_ARMS, strict=True):
        base = bases[level]
        row, tape = ps1.assess(runner, level, base, mode, 0, signals[level])
        del tape
        if stage == 'pooled':
            case = next(case for case in rs_archive['cases'] if (case['mode'], case['level']) == (mode, level))
            archive = {str(r['seed']): r for r in case['rows']}
        else:
            archive = {'0': rs_archive['cases'][level]['own']} if mode == 'RS-a' else None
        record(slot, level, ps1.sized_recipe(base, mode), row, archive, rs_path)

    cache.write_json(runner.out / f'{stage}.json', dict(
        stage=stage, specs=specs, accounts=accounts, origins=origins, exact=checks,
        guard_denied=runner.guard.denied))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=STAGES[:3])
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    stage, out = args.stage, args.out.resolve()
    runner = fz2.pooled_replay(out) if stage == 'pooled' else fz2.cross_replay(out, stage)
    ps2.verify_locks()
    frozen = pinned_json(fz2.OUT / 'FREEZE.json', ps1.FZ2_SHA)
    verify_inputs(runner, frozen)
    for case in (('pooled', 'aud7', 'next-open') if stage == 'pooled' else (stage,)):
        replay_stage(runner, case, frozen)


if __name__ == '__main__':
    main()
