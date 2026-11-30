"""Fit the corrected low-dimensional models on the shared SL1 feature matrix."""
from collections import defaultdict
from pathlib import Path
import sys
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.SL1 import fit as sl1
from studies.martin_luk.flow.rounds.SL1 import report as sl1_report

from .runtime import OUT, WORK, require_limits, sl1_paths

PFH, Q = sl1.pfh, sl1.q
BASE, SA, SB, SC, FA = 'PF1', 'S-a', 'S-b+', 'S-c+', 'S-a+F-a'
MODELS = (BASE, SA, SB, SC)
FOLDS = {'pooled': ('2024', '2025'), 'forward': ('2024',), 'reverse-warm': ('2025',)}
LIQUIDITY = 'dollar_vol20_M'
CORE = (*sl1.CORE, LIQUIDITY)
TECHNICAL = {BASE: sl1.TECHNICAL[BASE], SA: sl1.TECHNICAL[SA], SB: CORE, SC: CORE}
STAGES = sl1.STAGES
sl1_basis = sl1.basis


def basis(values, ranks, with_interactions):
    design, states = sl1_basis(values, ranks, with_interactions)
    if not with_interactions:
        # The liquidity feature is last in CORE, so its squared basis ends the second block.
        assert len(ranks) == len(CORE)
        design[:, 2 * len(CORE)] = 0.
    return design, states


def coefficients(records):
    with patch.multiple(sl1_report, ACTORS=MODELS, TECHNICAL=TECHNICAL):
        yield from sl1_report.coefficients({'arms': records})


def check_coefficients(records):
    effective = defaultdict(dict)
    for model, name, state, kind, value in coefficients(records):
        assert np.isfinite(value)
        if abs(value) > 1e-8:
            effective[model].setdefault(name, {})[f'{state}/{kind}' if state else kind] = value
    for model in MODELS:
        assert records[model]['columns'] == [*TECHNICAL[model], *STAGES]
        required = set(CORE) & set(TECHNICAL[model]) | set(STAGES)
        missing = required - effective[model].keys()
        assert not missing, (model, missing)
        # A nonzero common state offset alone cannot distinguish regimes.
        for name in STAGES:
            values = [effective[model][name].get(f'{name}/{i}/{zh}/stage_intercept', 0.)
                      for i, zh in enumerate(('偏空', '中性', '偏多'))]
            assert max(values) - min(values) > 1e-8, (model, name, values)
        if model in (SB, SC):
            betas = records[model]['params']
            assert betas[len(CORE)] > 1e-8 and betas[2 * len(CORE)] == 0.
    return dict(effective)


def fit(fold):
    require_limits()
    train = FOLDS[fold]
    directory, snap = PFH.selected_input()
    sl1.check_panel(directory, snap)
    with sl1_paths(sl1, require_limits=require_limits):
        own = sl1.labels()
    Q.OUT = OUT
    Q.guard(directory, (WORK.resolve(),))
    with patch.object(PFH, 'WORK', WORK):
        full = PFH.Features('full')
    assert own['days'] == full.dates and own['codes'] == full.codes
    assert own['pins'] == full.meta['pins'] and own['ledger_sha'] == full.meta['ledger_sha256']
    assert full.meta['warmup_from'] == '2023-01-03'
    panel = Path(snap['panel'])
    load = lambda name: np.load(panel / f'{name}.npy', mmap_mode='r', allow_pickle=False)
    turnover = load('turnover')
    if fold == 'pooled':
        targets, censored = PFH.pooled_targets(own['legs'], own['rows'], full), []
    else:
        targets, _, censored = PFH.year_targets(train[0], own['rows'], full, load('high'), load('close'))
    history = Q.read(OUT.with_name('sl1') / f'fit-{fold}.json')
    for key in ('prefixes', 'index_hashes', 'pins'):
        assert history[key] == full.meta[key]
    assert own['ledger_sha'] == history['ledger_sha'] and censored == history['censored']

    folder = WORK / f'scores-{fold}'
    folder.mkdir()
    records = {}
    aliases = {BASE: BASE, SA: SA, SB: 'S-b', SC: 'S-c'}
    with sl1_paths(sl1, basis=basis, TECHNICAL={alias: TECHNICAL[model] for model, alias in aliases.items()}):
        for model, alias in aliases.items():
            archive = history['arms'][model] if model in (BASE, SA) else None
            records[model] = sl1.run_arm(alias, full, full, targets, train, turnover, archive, folder)
            if archive is not None:
                assert records[model] == archive
            if model != alias:
                (folder / f'{alias}.npy').rename(folder / f'{model}.npy')
    effective = check_coefficients(records)
    print(f'{fold} {FA} reuses the {SA} features and coefficients below.', flush=True)
    for model, row in records.items():
        print(f'{fold} {model} final features ({len(row["columns"])}):', ', '.join(row['columns']), flush=True)
    for model, name, state, kind, value in coefficients(records):
        if abs(value) > 1e-8:
            print(f'{fold} {model} {name} {state} {kind} {value:+.10g}')
    payload = dict(arms=records, effective=effective, training=train, period=[full.dates[min(full.sessions)], full.dates[max(full.sessions)]],
                   warmup=full.meta['warmup_from'], prefixes=full.meta['prefixes'],
                   index_hashes=full.meta['index_hashes'], pins=own['pins'], ledger_sha=own['ledger_sha'],
                   censored=censored, rss_mib=PFH.rss(), feature_rss_mib=full.meta['rss_mib'])
    with (OUT / f'fit-{fold}.json').open('x', encoding='utf-8') as stream:
        PFH.pf0.dn.write_row(stream, payload)


if __name__ == '__main__':
    fit(*sys.argv[1:])
