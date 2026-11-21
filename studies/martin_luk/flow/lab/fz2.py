"""Replay the fixed FZ2 candidates and selection-period stress cases."""
import argparse
from dataclasses import asdict, replace
from pathlib import Path

import numpy as np

from . import cache, gt2
from .gt1 import SEAL, evaluate, match_baseline, pair, pooled_replay, sealed
from .guard import JOBS, L1, L2, check_dates, index_prefix, install_guard, preflight_check, read_json, sha256
from .replay import INDEX_FILES, PERIOD, Replay, digest
from .verify_parity import numeric_delta

OUT = JOBS / 'fz2'
MODEL = 'McInt65_Cuw50'
BACKUP = f'{MODEL}+BR-c'
ARMS = ((MODEL, 'L2.8'), ('Sa_C50', 'L1'), ('PF1_C50', 'L2.8'), (BACKUP, 'L2.8'), (BACKUP, 'L1'))
STAGES = ('pooled', 'cross-forward', 'cross-reverse-warm', 'aud7', 'next-open')
SLOTS = tuple(f'{name} {level}' for name, level in ARMS)
FIT_MODEL = 'M-c-int-65m'


def source_for(stage, name):
    if stage in ('pooled', 'next-open'):
        return 'lowdim' if name == MODEL else 'highdim'
    return stage


def recipe_for(stage, name):
    base = MODEL if name == BACKUP else name
    source = source_for(stage, base)
    recipe = sealed(source, base + ('_AUD7' if stage == 'aud7' else ''))
    if name == BACKUP:
        recipe = replace(gt2.candidate(recipe, 'BR-c'), name=BACKUP)
    if stage == 'next-open':
        recipe = replace(recipe, queue=replace(recipe.queue, mode='next_open'))
    return recipe


def cross_replay(out, stage):
    preflight_check(out, (out,))
    directory, snap = cache.selection_inputs()
    guard = install_guard(directory, (out,), (L1, L2, cache.HARNESS), INDEX_FILES.values())
    recipe = recipe_for(stage, MODEL)
    key = f'{recipe.fold}/{recipe.model}'
    fit = read_json(SEAL / stage / 'fits.json')[key]
    full = cache.open_l1_cache()
    context = cache.context_data(directory, labels_only=True)
    panel = Path(snap['panel'])
    targets, censored = cache.targets_for(recipe.fold, full, context, panel)
    ids, labels, label_days = full.rows(targets)
    turnover = np.load(panel / 'turnover.npy', mmap_mode='r', allow_pickle=False)
    keep = cache.turnover_rows(full, turnover, recipe.universe.liquidity_floor)
    ids, labels = ids[keep[ids]], labels[keep[ids]]
    columns = [full.manifest['columns'].index(name) for name in fit['columns']]
    refs, ref_sha = cache.references(full.matrix, columns[:-len(cache.STAGES)], ids[~labels])
    actual = (int(labels.sum()), int((~labels).sum()), [full.dates[d] for d in label_days], censored, ref_sha)
    expected = tuple(fit[k] for k in ('positive', 'negative', 'fit_sessions', 'censored', 'reference_sha256'))
    if actual != expected or fit['columns'] != [*recipe.columns, *cache.STAGES]:
        raise ValueError(f'Frozen cross-year reference differs for {key}')
    path = out / fit['file']
    temporary = path.with_suffix('.tmp')
    try:
        grid = np.lib.format.open_memmap(temporary, mode='w+', dtype=np.float32,
                                         shape=(len(full.dates), len(full.codes)))
        grid[:] = np.nan
        sessions = {d: rows for d, rows in full.sessions.items() if full.dates[d][:4] not in cache.FOLDS[recipe.fold]}
        cache.score_days(full, sessions, columns, refs, np.asarray(fit['params']), fit['interactions'], keep, grid,
                         liquidity_square=fit['liquidity_square'])
        grid.flush()
        del grid
        if sha256(temporary) != fit['sha256']:
            raise ValueError(f'Frozen cross-year grid differs for {key}')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    cache.write_json(out / 'fits.json', {key: fit})
    return Replay(out, guard)


def archived_rows(stage, name, level, archives):
    source = source_for(stage, name)
    if source not in archives:
        archives[source] = read_json(SEAL / source / 'experiment.json')['accounts']
    label = name + ('_AUD7' if stage == 'aud7' else '')
    rows = {r['seed']: r for r in archives[source] if r['name'] == label and r['leverage'] == level}
    expected = range(11) if stage == 'pooled' else (0,)
    if sorted(rows) != list(expected):
        raise ValueError(f'Unexpected archive seeds for {source} / {name} / {level}')
    for row in rows.values():
        check_dates(row['manifest']['period'])
    return rows


def seed_zero(replayed, archived):
    match_baseline(replayed, archived)
    return dict(summary_max_delta=numeric_delta(replayed['summary'], archived['summary']),
                ledger_sha256=replayed['ledger_sha256'], mask_sha256=replayed['mask_sha256'])


def run_stage(runner, stage):
    archives, checks, accounts, recipes = {}, {}, {}, {}
    gt2_rows = {}
    if stage == 'pooled':
        gt2.verify_locks()
        case = next(c for c in read_json(gt2.GT2 / 'pooled.json')['cases']
                    if c['level'] == 'L2.8' and c['mode'] == 'BR-c')
        gt2_rows = {row['seed']: row for row in case['rows']}

    for name, level in ARMS:
        slot = f'{name} {level}'
        recipe = recipes[slot] = recipe_for(stage, name)
        if recipe.model != FIT_MODEL:
            record = runner.l2_meta['folds'][recipe.fold][recipe.model]
            if sha256(L2 / record['file']) != record['sha256']:
                raise ValueError(f'L2 grid changed for {slot}')
        if stage == 'next-open' or name == BACKUP:
            seeds = range(11) if stage == 'pooled' else (0,)
            accounts[slot] = {}
            for seed in seeds:
                row, tape = evaluate(runner, recipe, level, seed)
                accounts[slot][seed] = row
                if name == BACKUP and level == 'L2.8' and seed in gt2_rows:
                    checks[f'GT2 {slot} seed {seed}'] = seed_zero(row, gt2_rows[seed])
                del tape
        else:
            rows = accounts[slot] = archived_rows(stage, name, level, archives)
            row, tape = evaluate(runner, recipe, level, 0)
            checks[slot] = seed_zero(row, rows[0])
            del tape

    pairs = {}
    for index, reference in ((3, 0), (4, 1), (0, 2)):
        slot, base = SLOTS[index], SLOTS[reference]
        pairs[slot] = dict(reference=base, seeds={seed: pair(row, accounts[base][seed])
                                                  for seed, row in accounts[slot].items()})
    return dict(stage=stage, specs={slot: asdict(recipe) for slot, recipe in recipes.items()},
                accounts=accounts, paired=pairs, exact=checks, guard_denied=runner.guard.denied)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=STAGES[:3])
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    out, stage = args.out.resolve(), args.stage
    if stage == 'pooled':
        runner = pooled_replay(out)
        if read_json(out / 'fits.json')[f'pooled/{FIT_MODEL}'] != read_json(SEAL / 'aud7/fits.json')[f'pooled/{FIT_MODEL}']:
            raise ValueError('AUD7 model differs from the pooled seal')
        for case in ('pooled', 'aud7', 'next-open'):
            cache.write_json(out / f'{case}.json', run_stage(runner, case))
        indexes = {name: dict(path=str(path), prefix_digest=digest(index_prefix(path)))
                   for name, path in INDEX_FILES.items()}
        cache.write_json(out / 'inputs.json', dict(period=PERIOD, selection=runner.context['pins'],
                                                  snapshot=str(runner.directory), indexes=indexes,
                                                  book_limits=runner.limits))
    else:
        cache.write_json(out / f'{stage}.json', run_stage(cross_replay(out, stage), stage))


if __name__ == '__main__':
    main()
