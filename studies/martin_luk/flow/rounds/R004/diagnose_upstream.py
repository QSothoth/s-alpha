"""Rebuild the whole selection-period IE47 funnel without reading evaluation labels."""
import hashlib
import json
import os
from pathlib import Path
import shutil

import numpy as np

from studies import trader_data as TD
from studies.martin_luk import ie47_e1 as IE, rflow_adapter
from studies.trader_replication.rflow import profile, rounds, worker

ROOT = Path.cwd()
FLOW = ROOT/'studies/martin_luk/flow'
RUN = os.environ.get('R004_DIAGNOSTIC_RUN', 'R004_DIAGNOSE')
if not RUN.replace('_', '').isalnum():
    raise ValueError('invalid diagnostic run name')
BASE = FLOW/'rounds'/RUN
WORK = BASE/'work'
INPUTS = BASE/'inputs'
SUPPORT = FLOW/'selection_support'


def main():
    cfg = profile.load(FLOW, selection_only=True)
    snapshot = profile.read(INPUTS/'selection-inputs.json')
    prepared = {key: snapshot[key] for key in ('calendar', 'panel', 'qqq', 'end')}
    del snapshot
    profile.write(WORK/'upstream-inputs.json', prepared, compact=True)
    shutil.copyfile(FLOW/'rounds/R003/g1/S1/selection-2025-12-31.json', WORK/'original-selection.json')
    settings = profile.read(IE.PROFILE)
    manifest = profile.read(SUPPORT/'manifest.json')
    panel = Path(prepared['panel'])
    if (manifest['selection_end'] != prepared['end'] or
            manifest['data_identity'] != rflow_adapter.data_identity(cfg) or
            manifest['days_sha256'] != rounds.digest(panel/'days.npy') or
            manifest['codes_sha256'] != rounds.digest(panel/'codes.npy')):
        raise ValueError('selection source identity differs')
    files = [SUPPORT/name for name in manifest['files']]
    if any(rounds.digest(SUPPORT/name) != digest for name, digest in manifest['files'].items()):
        raise ValueError('selection source checksum mismatch')
    denied = rflow_adapter.guarded_sources(cfg, {'candidates': {'diagnostic': {}}}, 'selection')
    worker.install_guard(cfg, WORK, 'selection', FLOW, denied + [ROOT/'data'], [panel, *files])
    p = {name: np.load(panel/(name+'.npy'), mmap_mode='r', allow_pickle=False)
         for name in ('days', 'codes', 'open', 'high', 'low', 'close', 'volume', 'raw_close', 'turnover')}
    if list(map(str, p['days'])) != prepared['calendar']:
        raise ValueError('selection calendar differs')
    ds = TD.FolderDataset(SUPPORT, 'us')
    def benchmark(code, days, mode):
        if code != 'US.QQQ' or list(map(str, days)) != prepared['calendar']:
            raise ValueError('unexpected benchmark')
        return np.asarray(prepared['qqq'], float), {}
    def options(codes, days, mode):
        if list(map(str, codes)) != list(map(str, p['codes'])) or list(map(str, days)) != prepared['calendar']:
            raise ValueError('unexpected options')
        return np.load(SUPPORT/'options.npy', mmap_mode='r', allow_pickle=False), {}
    IE.SP.benchmark, IE.SP.option_volume = benchmark, options
    result = IE.selection(p, ds, 'frozen', profile=settings, progress=lambda message: print(message, flush=True))
    expected = profile.read(WORK/'original-selection.json')
    daily, rows, offset = {}, {}, 0
    for t, scope, kept, raw in zip(result['night_indices'], result['scopes'], result['kept'], result['raw']):
        stop = offset+len(kept)
        h = hashlib.sha256()
        for array in (scope, kept, raw, result['scores'][offset:stop],
                      *[result['values'][k][offset:stop] for k in sorted(result['values'])],
                      np.asarray([result['regime'][t], result['qqq'][t]])):
            h.update(np.ascontiguousarray(array).tobytes())
        day = str(p['days'][t])
        daily[day] = h.hexdigest()
        rows[day] = {'scope': [str(p['codes'][j]) for j in scope],
                     'filtered': [str(p['codes'][j]) for j in kept]}
        offset = stop
    if daily != expected['daily'] or result['picks'] != expected['picks']:
        raise ValueError('selection replay differs from R003 G1')
    profile.write(WORK/'upstream-funnel.json', {'daily': rows, 'daily_sha_matches_r003': True}, compact=True)
    print(json.dumps({'selection_nights': len(rows), 'daily_sha_matches_r003': True}), flush=True)


if __name__ == '__main__':
    main()
