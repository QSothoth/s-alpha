"""Fit the SL4 feature subsets on the shared warm matrix."""
from collections import defaultdict
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.SL2 import fit as sl2

from .cache import CACHE, OUT, STOP, WARMUP, WORK, read_json, require_limits, round_paths, sha, validate, write_json

sl1, PFH, Q = sl2.sl1, sl2.PFH, sl2.Q
BASE, SA, SB, SC = sl2.MODELS
LIQUIDITY, STAGES, FOLDS = sl2.LIQUIDITY, sl2.STAGES, sl2.FOLDS
MB, MC, MC2 = CANDIDATES = ('M-b', 'M-c', 'M-c2')
FLOORED = {SC, MC, MC2}
MOMENTUM = (
    'beta60', 'best_prior60_gain_pct', 'sma200_slope10_pct', 'low20_lift',
    'low252_distance_pct', 'avwap_gap_distance_adr', 'ibd_rs_percentile',
    'from_high20_pct', 'days_since_10pct_gap', 'rs5_vs_qqq_pct', 'perf21_pct', 'perf63_pct',
)
EXPANDED = (*sl2.CORE[:-1], *MOMENTUM, LIQUIDITY)
DROPPED = {'adr20_pct', 'nr7'}
TECHNICAL = {**sl2.TECHNICAL, MB: EXPANDED, MC: EXPANDED,
             MC2: tuple(name for name in EXPANDED if name not in DROPPED)}
POOL_REF = {'L2.8': BASE, 'L1': SA}


def models(fold):
    return (BASE, SA, *CANDIDATES) if fold == 'pooled' else (*sl2.MODELS, *CANDIDATES)


def basis(values, ranks, with_interactions):
    design, states = sl2.sl1_basis(values, ranks, with_interactions)
    if not with_interactions:
        # Liquidity is last in every SL2/SL4 low-dimensional recipe.
        design[:, 2 * len(ranks)] = 0.
    return design, states


def coefficients(records):
    with patch.multiple(sl2, MODELS=tuple(records), TECHNICAL=TECHNICAL):
        yield from sl2.coefficients(records)


def check_coefficients(records):
    effective = defaultdict(set)
    required = {*MOMENTUM, LIQUIDITY}
    for model, name, _, _, value in coefficients(records):
        assert np.isfinite(value), (model, name)
        if abs(value) > 1e-8:
            effective[model].add(name)
    for model, row in records.items():
        technical = TECHNICAL[model]
        assert row['columns'] == [*technical, *STAGES]
        if model in sl2.MODELS:
            continue
        missing = required - effective[model]
        assert not missing, (model, missing)
        size = len(technical)
        assert technical[-1] == LIQUIDITY and abs(row['params'][size]) > 1e-8
        assert row['params'][2 * size] == 0.
        shifts = np.asarray(row['params'][1 + 3 * size:]).reshape(len(STAGES), 4)
        assert np.all(np.ptp(shifts[:, :3], axis=1) > 1e-8), model


def fit(fold):
    require_limits()
    train = FOLDS[fold]
    cache_manifest = validate(checksum=fold == 'pooled')
    WORK.mkdir(exist_ok=True)
    directory, snap = PFH.selected_input()
    sl1.check_panel(directory, snap)
    guard = Q.guard

    def allow_cache(directory, extra_arrays=()):
        guard(directory, (*extra_arrays, CACHE.resolve()))

    with (round_paths(sl1, require_limits=require_limits), patch.object(Q, 'guard', allow_cache)):
        own = sl1.labels()
    Q.OUT = OUT
    Q.guard(directory, (WORK.resolve(), CACHE.resolve()))
    with patch.object(PFH, 'WORK', CACHE.parent):
        full = PFH.Features(CACHE.name)
    assert own['days'] == full.dates and own['codes'] == full.codes
    assert full.meta['warmup_from'] == WARMUP and full.dates[-1] == STOP
    assert own['pins'] == full.meta['pins'] and own['ledger_sha'] == full.meta['ledger_sha256']
    folder = Path(snap['panel'])

    def load(name):
        return np.load(folder / f'{name}.npy', mmap_mode='r', allow_pickle=False)

    turnover = load('turnover')
    if fold == 'pooled':
        targets, censored = PFH.pooled_targets(own['legs'], own['rows'], full), []
    else:
        targets, _, censored = PFH.year_targets(train[0], own['rows'], full, load('high'), load('close'))
    history = read_json(OUT.with_name('sl2') / f'fit-{fold}.json')
    for key in ('prefixes', 'index_hashes', 'pins'):
        assert history[key] == full.meta[key]
    assert own['ledger_sha'] == history['ledger_sha'] and censored == history['censored']
    assert history['training'] == list(train)

    scores = WORK / f'scores-{fold}'
    records = {}
    with TemporaryDirectory(dir=WORK) as temporary:
        staging = Path(temporary)
        grids = staging / 'scores'
        grids.mkdir()
        for model in models(fold):
            alias = 'S-c' if model in FLOORED else model
            archived = history['arms'].get(model)
            with round_paths(sl1, basis=basis, TECHNICAL={alias: TECHNICAL[model]}):
                row = records[model] = sl1.run_arm(alias, full, full, targets, train, turnover, archived, grids)
            if archived is not None:
                assert row == archived, (fold, model)
            if model != alias:
                (grids / f'{alias}.npy').rename(grids / f'{model}.npy')
        check_coefficients(records)
        for model in CANDIDATES:
            columns = records[model]['columns']
            print(f'{fold} {model} final features ({len(columns)}):', ', '.join(columns), flush=True)
        for model, name, state, kind, value in coefficients(records):
            if model in CANDIDATES and abs(value) > 1e-8:
                print(f'{fold} {model} {name} {state} {kind} {value:+.10g}')
        payload = dict(arms=records, training=train, period=history['period'], warmup=WARMUP,
                       cache_manifest_sha256=sha(CACHE / 'MANIFEST.json'), cache_sha256=cache_manifest['sha256'],
                       prefixes=full.meta['prefixes'], index_hashes=full.meta['index_hashes'],
                       pins=own['pins'], ledger_sha=own['ledger_sha'], censored=censored,
                       rss_mib=PFH.rss(), feature_rss_mib=full.meta['rss_mib'])
        write_json(staging / 'fit.json', payload)
        grids.replace(scores)
        (staging / 'fit.json').replace(OUT / f'fit-{fold}.json')


if __name__ == '__main__':
    fit(*sys.argv[1:])
