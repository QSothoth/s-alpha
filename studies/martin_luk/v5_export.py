"""One-off export of the Martin Luk v5 twin inputs out of the research job folders (run once, by hand).

    PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python"
    $PY -m studies.martin_luk.v5_export benchmarks   # -> data/martin-luk-benchmarks-live/US.<sym>.csv
    $PY -m studies.martin_luk.v5_export asset        # -> studies/martin_luk/reports/v5_mw_b_skwc_asset.json
                                                     #    + data/martin-luk-v5-model/refs.npz (sha-pinned sidecar)

Only this script reads /root/replication-jobs; the twin (twin_v5.py) reads the exported files.  `asset` reads the
selection snapshot (rounds/R028/work, untracked here), so it runs with the gap-review checkout first on the path:
    cd ../gap-review && PYTHONPATH=$PWD $PY <rep-v5>/studies/martin_luk/v5_export.py asset
"""
from __future__ import annotations

import csv
import hashlib
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / 'data'
JOBS = Path('/root/replication-jobs')
BENCH_SRC = JOBS / 'eval-2026-live/benchmarks_live'
LIVE_DIR = DATA / 'martin-luk-benchmarks-live'
FROZEN_DIR = DATA / 'martin-luk-benchmarks-v1'
MODEL_DIR = DATA / 'martin-luk-v5-model'
ASSET = ROOT / 'studies/martin_luk/reports/v5_mw_b_skwc_asset.json'
FIELDS = ('open', 'high', 'low', 'close')


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def read_rows(path):
    """{day: {field: text}} keeping the source text so frozen values parse to the same float."""
    out = {}
    with Path(path).open(encoding='utf-8') as stream:
        reader = csv.DictReader(stream)
        key = 'date' if 'date' in reader.fieldnames else 'time_key'
        for row in reader:
            out[row[key][:10]] = {f: row[f] for f in FIELDS}
    return out


def benchmarks():
    """Every row the frozen benchmark release lacks: for QQQ / IWM (in martin-luk-benchmarks-v1) only the sessions
    after its last day; for SPY and the seven sector ETFs (not in that release) the frozen source verbatim up to its
    last day plus the OpenD rows after it, scaled by the manifest's splice ratio."""
    manifest = json.loads((BENCH_SRC / 'manifest.json').read_text(encoding='utf-8'))
    LIVE_DIR.mkdir(parents=True, exist_ok=True)
    meta = dict(source='OpenD get_cur_kline 2026-11-21 (0 history quota), frozen sources verbatim before the anchor',
                manifest_sha256=sha(BENCH_SRC / 'manifest.json'), files={})
    for sym, info in manifest['symbols'].items():
        code = f'US.{sym}'
        frozen_path = Path(info['frozen_file'])
        anchor, ratio = info['frozen_last'], float(info['splice_ratio'])
        live_path = BENCH_SRC / f"{sym}.{info['best_kind']}.csv"
        in_release = frozen_path.resolve().parent == FROZEN_DIR.resolve()
        rows = {} if in_release else {d: r for d, r in read_rows(frozen_path).items() if d <= anchor}
        for d, r in read_rows(live_path).items():
            if d > anchor:
                rows[d] = {f: repr(float(r[f]) * ratio) for f in FIELDS}
        out = LIVE_DIR / f'{code}.csv'
        with out.open('w', encoding='utf-8', newline='') as stream:
            w = csv.writer(stream, lineterminator='\n')
            w.writerow(('time_key', *FIELDS))
            for d in sorted(rows):
                w.writerow((d, *(rows[d][f] for f in FIELDS)))
        meta['files'][out.name] = dict(rows=len(rows), first=min(rows), last=max(rows), anchor=anchor, kind=info['best_kind'],
                                       splice_ratio=ratio, frozen_source=str(frozen_path),
                                       frozen_source_sha256=sha(frozen_path), frozen_rows_included=not in_release,
                                       live_source=str(live_path), live_source_sha256=sha(live_path),
                                       sha256=sha(out))
        print(out.name, meta['files'][out.name]['rows'], meta['files'][out.name]['last'], flush=True)
    (LIVE_DIR / 'metadata.json').write_text(json.dumps(meta, indent=2) + '\n', encoding='utf-8')


def asset():
    """The frozen pooled U-nb-11 model (fz4/FREEZE.json) with the account settings of fz1 and the exact 2024-25
    reference ranks (the M-c-int-65m reference rows, the same sha256 the U-nb-11 fit records)."""
    from studies.martin_luk.flow.lab import cache
    fz4_path, fz1_path = JOBS / 'fz4/FREEZE.json', JOBS / 'fz1/FREEZE.json'
    fz4 = json.loads(fz4_path.read_text(encoding='utf-8'))
    fz1 = json.loads(fz1_path.read_text(encoding='utf-8'))
    unb = fz4['model_assets']['pooled/U-nb-11']
    fit = unb['fit']
    lowdim = JOBS / 'ft-campaign/seal-v2/lowdim/fits.json'
    rec = json.loads(lowdim.read_text(encoding='utf-8'))['pooled/M-c-int-65m']
    assert unb['lr_asset'] == 'pooled/M-c-int-65m' and rec['reference_sha256'] == fit['reference_sha256']
    assert list(rec['columns']) == list(fit['columns'])

    # exact reference ranks: the 2024-25 negative rows above the 65M turnover floor (eval-2026 phase 1)
    directory, snap = cache.selection_inputs()
    ctx = cache.context_data(directory.resolve(), labels_only=True)
    l1 = cache.open_l1_cache(verify_checksum=False)
    panel_dir = Path(snap['panel'])
    turnover = np.load(panel_dir / 'turnover.npy', mmap_mode='r', allow_pickle=False)
    targets, _ = cache.targets_for('pooled', l1, ctx, panel_dir)
    ids, labels, _ = l1.rows(targets)
    keep = cache.turnover_rows(l1, turnover, 65_000_000)
    ids, labels = ids[keep[ids]], labels[keep[ids]]
    assert int(labels.sum()) == rec['positive'] and int((~labels).sum()) == rec['negative']
    technical = list(rec['columns'][:-len(cache.STAGES)])
    col_ids = [l1.manifest['columns'].index(c) for c in technical]
    ranks, digest = cache.references(l1.matrix, col_ids, ids[~labels])
    assert digest == fit['reference_sha256'], digest
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    refs_path = MODEL_DIR / 'refs.npz'
    np.savez_compressed(refs_path, **{f'r{i:02d}': r for i, r in enumerate(ranks)})
    with np.load(refs_path, allow_pickle=False) as z:
        again = [z[f'r{i:02d}'] for i in range(len(ranks))]
    h = hashlib.sha256()
    for r in again:
        h.update(len(r).to_bytes(8, 'little'))
        h.update(r.tobytes())
    assert h.hexdigest() == digest
    lr = fz4['model_assets']['pooled/M-c-int-65m']['fit']
    out = dict(
        name='MW-b + SK+WC (L2.8), pooled/U-nb-11',
        exported='2026-11-21',
        model=dict(columns=list(fit['columns']), technical=technical, stages=list(cache.STAGES),
                   params=[float(x) for x in fit['params']], liquidity_square=bool(fit['liquidity_square']),
                   interactions=bool(rec['interactions']), peaks=fit['peaks'], cut=fit['cut'],
                   training_years=list(unb['training_years']), fit_sessions=list(fit['fit_sessions']),
                   positive=int(fit['positive']), negative=int(fit['negative']),
                   scoring=unb['scoring'], binning=unb['binning'], missing_bin_contribution=unb['missing_bin_contribution'],
                   reference_sha256=fit['reference_sha256'], reference_rows=[len(r) for r in ranks],
                   lr_params_sha256=hashlib.sha256(json.dumps(lr['params']).encode()).hexdigest()),
        refs=dict(path='data/martin-luk-v5-model/refs.npz', sha256=sha(refs_path),
                  digest='sha256 over (len as 8-byte little endian + float32 bytes) per column, in technical order',
                  note='exact sorted 2024-25 reference values (selection-snapshot negatives, turnover >= 65M); '
                       'outside git: publish as a Release before relying on it elsewhere'),
        account=dict(limits=fz1['pool']['limits'], liquidity_floor=65_000_000.0, leverage='L2.8', risk=0.005,
                     exposure='MW-b', proof_targets=[0.30], keep_planned_stop=True, weak_close='off',
                     queue='funded_prefix', ep=False, start='2024-01-02', seed=0),
        index_prefix_sha256=dict(until='2025-12-31', from_='2023-01-03', fields=['close', 'high', 'low'],
                                 values=fz1['inputs']['feature_index_sha256']),
        sources={str(fz4_path): sha(fz4_path), str(fz1_path): sha(fz1_path), str(lowdim): sha(lowdim)},
    )
    ASSET.write_text(json.dumps(out, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    print(ASSET, ASSET.stat().st_size, refs_path, refs_path.stat().st_size, flush=True)


def main(argv):
    if argv[1:] == ['benchmarks']:
        return benchmarks()
    if argv[1:] == ['asset']:
        return asset()
    raise SystemExit(__doc__)


if __name__ == '__main__':
    main(sys.argv)
