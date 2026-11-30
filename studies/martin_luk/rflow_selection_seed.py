"""Copy a previously pinned, selection-only snapshot behind the worker guard."""
import hashlib
import json
import math
import os
import shutil
import sys
from pathlib import Path

import numpy as np

from studies.martin_luk import rflow_adapter
from studies.martin_luk.workflow import frozen_cache
from studies.trader_replication.rflow import profile, rounds, worker


PANEL = ('days', 'codes', 'open', 'high', 'low', 'close', 'volume', 'raw_close', 'turnover')
BENCH = ('open', 'high', 'low', 'close', 'adr', 'e9', 'e21')
NAMES = ('selection-inputs.json',) + tuple(f'selection-panel/{name}.npy' for name in PANEL) + tuple(
    f'selection-bench/{name}.npy' for name in BENCH)


def run(directory, work):
    directory, work = Path(directory).resolve(), Path(work).resolve()
    cfg = profile.load(directory, selection_only=True)
    job = profile.read(work/'selection-job.json')
    source = Path(job['source']).resolve()
    if (not (source.is_relative_to(directory/'rounds') or source.is_relative_to(directory/'cache/inputs'))
            or set(job['sha256']) != set(NAMES)):
        raise ValueError('selection seed is outside the recorded rounds or has missing files')
    support = directory/'selection_support'
    manifest = profile.read(support/'manifest.json')
    daily_names = ('us/bars_raw.csv.gz', 'us/actions.csv.gz')
    if (manifest['selection_end'] != job['end'] or
            manifest['data_identity'] != rflow_adapter.data_identity(cfg)):
        raise ValueError('selection daily support identity differs')
    daily_files = {name: manifest['files'][name] for name in daily_names}
    selection_profile = profile.read(rflow_adapter.D.HOME/'reports/ie47_profile.json')
    seed_files = {(source/name).resolve() for name in NAMES}
    support_files = {(support/name).resolve() for name in daily_names}
    allowed = seed_files | support_files
    if (any(not path.is_relative_to(source) for path in seed_files) or
            any(not path.is_relative_to(support) for path in support_files)):
        raise ValueError('selection seed contains a path outside its directory')
    denied = rflow_adapter.guarded_sources(cfg, {'candidates': {'selection': {}}}, 'selection')
    denied.append(source/'holdout-inputs.json')
    worker.install_guard(cfg, work, 'selection', directory, denied, allowed)

    def guard_seed(event, args):
        if event == 'open' and not isinstance(args[0], int):
            path = Path(os.fsdecode(args[0])).resolve()
            if path.is_relative_to(directory/'rounds') and not path.is_relative_to(work) and path not in allowed:
                raise PermissionError('only pinned selection seed files are available from other rounds')
    sys.addaudithook(guard_seed)

    probes = {'IE9_order': rflow_adapter.D.REPORTS/'p2a_work/market/IE9_order.json',
              'inside': rflow_adapter.D.REPORTS/'p3_work/market/inside.json',
              'frozen': frozen_cache.FROZEN/'selection/IE47/inputs.json',
              'holdout': source/'holdout-inputs.json',
              'other_round_holdout': directory/'rounds/R_OTHER/inputs/holdout-inputs.json'}
    blocked = {}
    for name, path in probes.items():
        try:
            with path.open('rb'):
                pass
        except PermissionError:
            blocked[name] = True
        else:
            raise ValueError('worker guard allowed a forbidden source: '+name)
    data = (source/'selection-inputs.json').read_bytes()
    if hashlib.sha256(data).hexdigest() != job['sha256']['selection-inputs.json']:
        raise ValueError('recorded selection seed changed: selection-inputs.json')
    snapshot = json.loads(data)
    calendar = snapshot['calendar']
    source_name = 'studies/martin_luk/reports/e1_work/selection.npz'
    source_pins = {item['path']: item['sha256'] for item in cfg['datasets'].get('artifacts', [])}
    if source_name not in source_pins or snapshot['source_sha256'] != source_pins[source_name]:
        raise ValueError('selection seed differs from the current dataset lock')
    if (snapshot['end'] != job['end'] or not calendar or calendar != sorted(set(calendar)) or
            any(day > job['end'] for day in calendar)):
        raise ValueError('selection seed contains dates after the cutoff')
    for name in ('counts', 'states', 'qqq'):
        if len(snapshot[name]) != len(calendar):
            raise ValueError('selection seed series differs from its calendar: '+name)
    ohlcv = job['qqq_ohlcv']
    if (set(ohlcv) != {'o', 'h', 'l', 'c', 'v', 't'} or
            any(len(values) != len(calendar) for values in ohlcv.values()) or
            any((a is None) != (b is None) or
                (a is not None and not math.isclose(a, b, rel_tol=1e-12, abs_tol=0))
                for a, b in zip(snapshot['qqq'], ohlcv['c'], strict=True))):
        raise ValueError('QQQ bars do not match the frozen selection calendar')
    snapshot['qqq_ohlcv'] = ohlcv
    if job.get('selection_patch') is not None:
        snapshot.update(job['selection_patch'])
    snapshot['selection_gate'] = job.get('selection_gate')
    for name in ('picks', 'upstream_order', 'combined'):
        if any(not 0 <= int(index) < len(calendar) for index in snapshot[name]):
            raise ValueError('selection seed references a later date: '+name)
    for groups in snapshot['bench_prices'].values():
        if any(not 0 <= int(index) < len(calendar) for values in groups.values() for index in values):
            raise ValueError('selection seed prices reference a later date')
    for group, names in (('selection-panel', PANEL), ('selection-bench', BENCH)):
        target = work/group
        target.mkdir()
        for name in names:
            src = source/group/(name+'.npy')
            relative = f'{group}/{name}.npy'
            values = np.load(src, mmap_mode='r', allow_pickle=False)
            if name != 'codes' and len(values) != len(calendar):
                raise ValueError('selection seed array differs from its calendar: '+name)
            if name == 'days' and list(map(str, values)) != calendar:
                raise ValueError('selection seed array has a different calendar')
            del values
            if rounds.digest(src) != job['sha256'][relative]:
                raise ValueError('recorded selection seed changed: '+relative)
            if shutil.disk_usage(work).free < 800*1024*1024:
                raise OSError('less than 800 MiB disk space remains')
            copied = target/(name+'.npy')
            shutil.copyfile(src, copied)
            if rounds.digest(copied) != job['sha256'][relative]:
                raise ValueError('selection seed changed while copying: '+relative)
    for name, expected in daily_files.items():
        src, dst = support/name, work/'daily'/name
        if rounds.digest(src) != expected or shutil.disk_usage(work).free < 800*1024*1024 + src.stat().st_size:
            raise ValueError('selection daily support changed or disk space is insufficient')
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        if rounds.digest(dst) != expected:
            raise ValueError('selection daily support changed while copying')
    snapshot['panel'] = str((work/'selection-panel').resolve())
    snapshot['bench_panel'] = str((work/'selection-bench').resolve())
    for line in ('trading', 'merge'):
        if job['rules'][line] is not None:
            snapshot[line+'_rules'] = job['rules'][line]
        snapshot[line+'_watch_retry'] = job['watch_retry'][line]
        snapshot[line+'_entry_overlay'] = job['entry_overlay'][line]
    snapshot['short_mode'] = job['short_mode']
    snapshot['short_daily_limit'] = job['short_daily_limit']
    snapshot['daily_support'] = str((work/'daily').resolve())
    snapshot['selection_profile'] = selection_profile
    profile.write(work/'selection-inputs.json', snapshot, compact=True)
    profile.write(work/'selection-isolation.json', {'source_round': job['round'], 'blocked': blocked}, compact=True)


if __name__ == '__main__':
    run(*sys.argv[1:])
