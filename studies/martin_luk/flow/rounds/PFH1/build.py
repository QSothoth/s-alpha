"""Rebuild PF1 features and the reverse fold's isolated 2025 warmup."""
import csv
from hashlib import sha256
import os
from pathlib import Path
import resource
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.PF1 import fit
from studies.martin_luk.flow.rounds.QO1.run import require_limits

OUT = Path('/root/replication-jobs/pfh1')
WORK = OUT / 'work'
ROOT = Path(__file__).resolve().parent
PREREG = ROOT / 'PREREG_CN.md'
STOP = '2025-12-31'
pf0 = fit.pf0
q = pf0.dn.harness.J.Q


def selection_bars(path, days):
    """Stop the unbuffered reader before it can read the next record."""
    assert days[-1] == STOP
    rows = {}
    fields = ('close', 'high', 'low')
    previous = ''
    with path.open('rb', buffering=0) as stream:
        header = next(csv.reader([stream.readline().decode()]))
        assert header[0] in ('date', 'time_key')
        cols = [header.index(field) for field in fields]
        while previous != STOP:
            day = stream.read(10).decode('ascii')
            if len(day) != 10 or not previous < day <= STOP:
                raise ValueError(f'Selection prefix ends early or is unordered: {path}')
            line = stream.readline()
            if day >= days[0]:
                row = next(csv.reader([line.decode()]))
                rows[day] = [float(row[j]) for j in cols]
            previous = day
    values = np.array([rows.get(d, (np.nan,) * len(fields)) for d in days])
    return dict(zip(fields, values.T, strict=True))


def selected_input():
    directory, snap = pf0.r029_diagnose.inputs()
    days = snap['calendar']
    assert snap['end'] == STOP == days[-1] and days == sorted(set(days))
    assert days[0] >= '2023-01-01'
    assert all(days[g['first']] == g['first_date'] and days[g['peak']] == g['peak_date']
               for g in snap['legs'])
    return directory, snap


def panel_inputs(directory, snap, pins):
    panel = Path(snap['panel'])
    assert panel.is_relative_to(directory)
    files = [panel / f'{n}.npy' for n in (*pf0.BARS.values(), 'days', 'codes')]
    for p in (directory / 'selection-inputs.json', *files):
        assert q.sha(p) == pins[str(p.relative_to(directory))], p.name
    load = lambda path: np.load(path, mmap_mode='r', allow_pickle=False)
    days = snap['calendar']
    assert load(panel / 'days.npy').tolist() == days
    bars = {k: load(panel / f'{v}.npy') for k, v in pf0.BARS.items()}
    codes = load(panel / 'codes.npy').tolist()
    assert all(a.shape == (len(days), len(codes)) for a in bars.values())
    return dict(bars, codes=codes)


def build(cold):
    require_limits()
    assert PREREG.read_bytes() == (OUT / PREREG.name).read_bytes()
    label = 'cold' if cold else 'full'
    base = WORK / label
    base.mkdir(exist_ok=False)
    directory, snap = selected_input()
    frozen = q.read(pf0.OUT / 'separability.json')
    assert list(pf0.NAMES) == frozen['features']
    days = snap['calendar']
    indexes = {name: selection_bars(p, days) for name, p in pf0.INDEX_FILES.items()}
    hashes = {k: sha256(np.stack(tuple(v.values())).tobytes()).hexdigest() for k, v in indexes.items()}
    assert hashes == frozen['index_hashes']
    pf0.r029_diagnose.OUT = OUT
    pf0.r029_diagnose.guard(directory)
    panel = panel_inputs(directory, snap, frozen['input_sha256'])
    offset = next(d for d, day in enumerate(days) if day.startswith('2025')) if cold else 0
    calendar = days[offset:]
    scope = range(61, len(calendar)) if cold else range(days.index('2024-01-02'), len(days))
    label_days = {day: set(rows) for fold in frozen['folds'].values() for day, rows in fold['detail'].items()}
    sessions = {d: label_days.get(calendar[d], set()) for d in scope}
    local = {**{k: panel[k][offset:] for k in pf0.BARS}, 'codes': panel['codes']}
    bars = {k: {field: values[offset:] for field, values in data.items()} for k, data in indexes.items()}
    with patch.multiple(pf0, OUT=OUT, AUDIT=set() if cold else pf0.AUDIT):
        data = pf0.build({'calendar': calendar}, local, sessions, bars, matrix_limit_mib=420)
    values = data.pop('values')
    np.save(base / 'features.npy', values, allow_pickle=False)
    del values
    prefixes = data.pop('prefixes')
    for key in ('ixs', 'p', 'completed'):
        data[key] += offset
    np.savez(base / 'index.npz', **data)
    info = dict(days=days, codes=panel['codes'], warmup_from=calendar[0], prefixes=prefixes,
                index_hashes=hashes, pins=frozen['input_sha256'], ledger_sha256=frozen['ledger_sha256'],
                rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024)
    assert info['rss_mib'] <= 700
    with (base / 'index.json').open('x', encoding='utf-8') as stream:
        pf0.dn.write_row(stream, info)
    print(label, info['warmup_from'], len(sessions), info['rss_mib'], flush=True)


if __name__ == '__main__':
    import sys

    mode, = sys.argv[1:]
    assert mode in ('full', 'cold') and os.environ['RFLOW_SELECTION_ONLY'] == '1'
    build(mode == 'cold')
