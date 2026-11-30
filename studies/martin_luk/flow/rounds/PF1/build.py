"""Build the PF0 features for every frozen 2024–25 session."""
import hashlib
import json
import os
from pathlib import Path
import resource

import numpy as np

from studies.martin_luk.flow import r029_diagnose, r036_benchmark
from studies.martin_luk.flow.rounds.PF0 import features as pf0

OUT = Path('/root/replication-jobs/pf1')
WORK = OUT / 'work'
OWN = 'perf5_own_rank60'


def own_rank(current, history):
    valid = np.isfinite(history)
    count = valid.sum(axis=0)
    wins = (valid & (history < current)).sum(axis=0) + .5 * (valid & (history == current)).sum(axis=0)
    return np.divide(wins * 100., count, out=np.full(len(current), np.nan),
                     where=(count >= 20) & np.isfinite(current))


def main():
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    pf0.OUT = OUT
    pf0.dn.resources(OUT)
    directory, snap = r029_diagnose.inputs()
    days = snap['calendar']
    panel_path = Path(snap['panel'])
    assert days[-1] == '2025-12-31' and panel_path.is_relative_to(directory)
    frozen = json.loads((OUT.parent / 'pf0/separability.json').read_text(encoding='utf-8'))
    names = (*pf0.BARS.values(), 'days', 'codes')
    q = pf0.dn.harness.J.Q
    for path in (directory / 'selection-inputs.json', *(panel_path / f'{k}.npy' for k in names)):
        assert q.sha(path) == frozen['input_sha256'][str(path.relative_to(directory))], path.name
    benchmarks = {key: pf0.etf_bars(path, days) for key, path in pf0.INDEX_FILES.items()}
    index_hashes = {k: hashlib.sha256(np.stack(tuple(v.values())).tobytes()).hexdigest()
                    for k, v in benchmarks.items()}
    assert index_hashes == frozen['index_hashes']
    rows, digest = r036_benchmark.ledger()
    assert digest == frozen['ledger_sha256']
    upstream = json.loads((OUT.parent / 'dk2/upstream.json').read_text(encoding='utf-8'))
    assert upstream['pins'] == frozen['input_sha256']
    r029_diagnose.OUT = OUT
    r029_diagnose.guard(directory)
    panel = {key: np.load(panel_path / f'{field}.npy', mmap_mode='r')[:len(days)]
             for key, field in pf0.BARS.items()}
    codes = list(map(str, np.load(panel_path / 'codes.npy', mmap_mode='r')))
    panel['codes'] = codes
    assert list(map(str, np.load(panel_path / 'days.npy', mmap_mode='r')[:len(days)])) == days
    segments, active, ledger, union = pf0.targets(snap, rows, codes, upstream['choices']['DK2-a']['cases'])
    assert {k: dict(code=g['code'], days=[days[d] for d in g['indices']])
            for k, g in segments.items()} == frozen['segments']
    sessions = {d: union.get(d, set()) for d, day in enumerate(days) if day[:4] in pf0.YEARS}
    # Only labels supply audit cases. The matrix contains the full daily eligible pool.
    data = pf0.build(snap, panel, sessions, benchmarks, matrix_limit_mib=420)
    values = data.pop('values')
    np.save(WORK / 'features.npy', values, allow_pickle=False)
    del values
    # For session d the 61 returns end at d−1. The last return is the readout.
    own = np.empty(int(data['offsets'][-1]), np.float32)
    for i, prior in enumerate(data['p']):
        cols = np.flatnonzero(data['lookup'][i] >= 0)
        closes = panel['c'][prior - 65:prior + 1, cols]
        returns = 100 * (pf0.si.divide(closes[5:], closes[:-5]) - 1)
        own[data['offsets'][i]:data['offsets'][i+1]] = own_rank(returns[-1], returns[:-1])
    np.save(WORK / 'own.npy', own, allow_pickle=False)
    prefixes = data.pop('prefixes')
    np.savez(WORK / 'index.npz', **data)
    summary = dict(days=days, codes=codes, segments=segments, ledger={d: sorted(v) for d, v in ledger.items()},
                   union={d: sorted(v) for d, v in union.items()}, prefixes=prefixes,
                   index_hashes=index_hashes, pins=frozen['input_sha256'], ledger_sha256=digest,
                   rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024)
    with (WORK / 'index.json').open('w', encoding='utf-8') as stream:
        pf0.dn.write_row(stream, summary)
    print('peak RSS MiB', summary['rss_mib'], flush=True)


if __name__ == '__main__':
    main()
