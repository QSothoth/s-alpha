"""Restore the two frozen score grids from their warm feature prefix."""
from pathlib import Path
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.SL2 import fit as sl2

from .runtime import OUT, PREREG, WORK, require_limits

sl1, PFH, Q = sl2.sl1, sl2.PFH, sl2.Q
BASE, SA, FA = sl2.BASE, sl2.SA, sl2.FA
MODELS = (BASE, SA)
SCORES = WORK / 'scores-pooled'


def fit():
    require_limits()
    directory, snap = PFH.selected_input()
    sl1.check_panel(directory, snap)
    with patch.multiple(sl1, OUT=OUT, WORK=WORK, PREREG=PREREG, require_limits=require_limits):
        own = sl1.labels()
    Q.OUT = OUT
    Q.guard(directory, (WORK.resolve(),))
    with patch.object(PFH, 'WORK', WORK):
        full = PFH.Features('full')
    assert own['days'] == full.dates and own['codes'] == full.codes
    assert own['pins'] == full.meta['pins'] and own['ledger_sha'] == full.meta['ledger_sha256']
    assert full.meta['warmup_from'] == '2023-01-03'
    archive = Q.read(OUT.with_name('sl2') / 'fit-pooled.json')
    earlier = Q.read(OUT.with_name('sl1') / 'fit-pooled.json')
    assert all(archive['arms'][a] == earlier['arms'][a] for a in MODELS)
    for key in ('prefixes', 'index_hashes', 'pins'):
        assert archive[key] == full.meta[key]
    assert own['ledger_sha'] == archive['ledger_sha']
    assert archive['training'] == list(sl1.YEARS)
    targets = PFH.pooled_targets(own['legs'], own['rows'], full)
    turnover = np.load(Path(snap['panel']) / 'turnover.npy', mmap_mode='r', allow_pickle=False)
    SCORES.mkdir(exist_ok=True)
    with patch.object(sl1, 'OUT', OUT):
        records = {a: sl1.run_arm(a, full, full, targets, sl1.YEARS, turnover, archive['arms'][a], SCORES)
                   for a in MODELS}
    assert records == {a: archive['arms'][a] for a in MODELS}
    with patch.object(sl2, 'MODELS', MODELS):
        effective = sl2.check_coefficients(records)
    assert effective == {a: archive['effective'][a] for a in MODELS}
    dropped = set(records[BASE]['columns']) - set(records[SA]['columns'])
    assert dropped == set(PFH.FAMILIES['volatility']) and len(dropped) == 14
    for model, row in records.items():
        print(model, 'input columns:', ', '.join(row['columns']), flush=True)
        print(model, 'effective liquidity:', effective[model][sl2.LIQUIDITY], flush=True)
    print(FA, 'uses', SA, 'scores and the KF1 execution', flush=True)
    payload = dict(archive, arms=records, effective=effective, dropped=sorted(dropped), rss_mib=PFH.rss(),
                   feature_rss_mib=full.meta['rss_mib'])
    with (OUT / 'fit.json').open('x', encoding='utf-8') as stream:
        PFH.pf0.dn.write_row(stream, payload)
