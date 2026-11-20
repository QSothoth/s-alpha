"""Fit only newly declared candidates against the immutable L1 features."""
import mmap
from pathlib import Path
from tempfile import TemporaryFile
from time import perf_counter

import numpy as np

from . import cache
from .guard import L1, L2, install_guard, preflight_check, read_json, sha256
from .replay import INDEX_FILES


def coefficient_check(columns, parameters, interactions, *, strict):
    technical = len(columns) - len(cache.STAGES)
    p = np.asarray(parameters)
    if not np.isfinite(p).all():
        raise ValueError('Non-finite model coefficient')
    block = 1 + 3*technical
    expected = block + len(cache.STAGES)*4*(1 + 2*technical) if interactions else block + len(cache.STAGES)*4
    if len(p) != expected:
        raise ValueError('Coefficient vector does not cover the declared feature list')
    linear = p[1:block].reshape(3, technical)
    active = np.max(np.abs(linear), axis=0)
    state = p[block:].reshape(len(cache.STAGES), 4, -1)
    if interactions and technical:
        active = np.maximum(active, np.max(np.abs(state[:, :, 1:].reshape(-1, 2, technical)), axis=(0, 1)))
    active_stages = np.ptp(state[:, :3], axis=1).max(axis=1)
    missing = [name for name, weight in zip(columns, [*active, *active_stages], strict=True) if weight <= 1e-8]
    if strict and missing:
        raise ValueError(f'Declared columns have zero effective weight: {missing}')
    return {name: float(weight) for name, weight in zip(columns, [*active, *active_stages], strict=True)
            if weight > 1e-8}


def fit_candidates(out, experiment):
    started = perf_counter()
    preflight_check(out, (out,))
    directory, snap = cache.selection_inputs()
    directory = directory.resolve()
    guard = install_guard(directory, (out,), (L1, L2, cache.HARNESS), INDEX_FILES.values())
    l2 = read_json(L2 / 'MANIFEST.json')
    pending = {}
    for recipe in experiment.candidates:
        if recipe.ranker.mode == 'code_order':
            continue
        frozen = l2['folds'][recipe.fold].get(recipe.model)
        if frozen:
            if recipe.columns and list(recipe.columns) != frozen['columns'][:-len(cache.STAGES)]:
                raise ValueError(f'Use a fresh model name for altered columns: {recipe.model}')
            weights = coefficient_check(frozen['columns'], frozen['params'], recipe.model in cache.INTERACTIONS, strict=False)
            print(f'{recipe.fold}/{recipe.model} cached columns {frozen["columns"]}; nonzero {weights}', flush=True)
            continue
        if not recipe.columns:
            raise ValueError(f'Missing training columns for {recipe.model}')
        key = recipe.fold, recipe.model
        if key in pending and (pending[key].columns, pending[key].universe.liquidity_floor,
                               pending[key].interactions, pending[key].liquidity_square) != (
                recipe.columns, recipe.universe.liquidity_floor, recipe.interactions, recipe.liquidity_square):
            raise ValueError(f'Conflicting model definitions: {key}')
        pending[key] = recipe
        print(f'{recipe.fold}/{recipe.model} fitting columns {[*recipe.columns, *cache.STAGES]}', flush=True)
    print(f'Effective fit plan in {perf_counter()-started:.3f}s', flush=True)
    if not pending:
        return guard
    full = cache.open_l1_cache()
    context = cache.context_data(directory, labels_only=True)
    panel = Path(snap['panel'])
    turnover = np.load(panel/'turnover.npy', mmap_mode='r', allow_pickle=False)
    records = {}
    for key, recipe in pending.items():
        records['/'.join(key)] = fit_one(out, full, context, panel, turnover, recipe)
    cache.write_json(out/'fits.json', records)
    return guard


def fit_one(out, full, context, panel, turnover, recipe):
    targets, censored = cache.targets_for(recipe.fold, full, context, panel)
    ids, labels, fit_sessions = full.rows(targets)
    names = [*recipe.columns, *cache.STAGES]
    columns = [full.manifest['columns'].index(c) for c in names]
    floor = recipe.universe.liquidity_floor
    keep = cache.turnover_rows(full, turnover, floor) if floor else None
    if keep is not None:
        ids, labels = ids[keep[ids]], labels[keep[ids]]
    if not 0 < labels.sum() < len(labels):
        raise ValueError(f'Both outcomes are required to fit {recipe.model}')
    refs, digest = cache.references(full.matrix, columns[:-len(cache.STAGES)], ids[~labels])
    interactions = bool(recipe.interactions)
    liq_sq = bool(recipe.liquidity_square)
    width = 1 + 3*len(refs) + (0 if interactions else 4*len(cache.STAGES))
    required = len(ids)*width*np.dtype(np.float32).itemsize / 1024**3
    preflight_check(out, (out,), min_free_gib=3. + required)
    with TemporaryFile(dir=out) as stream:
        design = np.memmap(stream, mode='w+', dtype=np.float32, shape=(len(ids), width))
        states = np.empty((len(ids), len(cache.STAGES)), dtype=np.intp)
        for start in range(0, len(ids), cache.logistic.BLOCK):
            sl = slice(start, start + cache.logistic.BLOCK)
            design[sl], states[sl] = cache.design(full.matrix[np.ix_(columns, ids[sl])], refs, interactions, liq_sq)
            if start % (16 * cache.logistic.BLOCK) == 0:
                full.matrix._mmap.madvise(mmap.MADV_DONTNEED)
                design._mmap.madvise(mmap.MADV_DONTNEED)
        design.flush()
        params, fit = cache.logistic.fit_logistic(design, states, labels, interactions)
        del design
    effective = coefficient_check(names, params, interactions, strict=True)
    print(f'{recipe.model} nonzero coefficient by column {effective}', flush=True)
    print(f'{recipe.model} fitted coefficients '
          f'{[(i, float(weight)) for i, weight in enumerate(params) if abs(weight) > 1e-8]}', flush=True)
    train = {d: s for d, s in full.sessions.items() if full.dates[d][:4] in cache.FOLDS[recipe.fold]}
    evaluation = train if recipe.fold == 'pooled' else {d: s for d, s in full.sessions.items() if d not in train}
    file = out / f'{recipe.fold}-{recipe.model}.npy'
    temporary = file.with_suffix('.tmp')
    try:
        grid = np.lib.format.open_memmap(temporary, mode='w+', dtype=np.float32, shape=(len(full.dates), len(full.codes)))
        grid[:] = np.nan
        scored = cache.score_days(full, train, columns, refs, params, interactions, keep,
                                  grid if recipe.fold == 'pooled' else None, liquidity_square=liq_sq)
        cut, count = cache.capacity_cut(np.concatenate(scored, dtype=np.float64), 10*len(train))
        if recipe.fold != 'pooled':
            cache.score_days(full, evaluation, columns, refs, params, interactions, keep, grid, liquidity_square=liq_sq)
        grid.flush()
        del grid
        temporary.replace(file)
    finally:
        temporary.unlink(missing_ok=True)
    return dict(columns=names, params=params.tolist(), cut=cut, fit=fit, reference_sha256=digest,
                interactions=interactions, liquidity_square=liq_sq,
                positive=int(labels.sum()), negative=int((~labels).sum()), effective=effective, censored=censored,
                fit_sessions=[full.dates[d] for d in fit_sessions], training_width=count/len(train),
                file=file.name, sha256=sha256(file))
