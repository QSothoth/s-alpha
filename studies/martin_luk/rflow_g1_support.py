"""Create and reuse physically truncated sources for the independent selection replay."""
import csv
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sys

import numpy as np

from studies.martin_luk import rflow_adapter
from studies.trader_replication import panels
from studies.trader_replication.rflow import profile, rounds, worker


ROOT = Path(__file__).resolve().parents[2]


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def checksums(item):
    root = ROOT / item['path']
    path = root / 'CHECKSUMS.sha256'
    if sha(path) != item['checksums_sha256']:
        raise ValueError('dataset checksum manifest changed')
    return root, {line.split(maxsplit=1)[1].lstrip('*'): line.split(maxsplit=1)[0].lower()
                  for line in path.read_text().splitlines() if line.strip()}


def checked(root, pins, relative):
    path = root / relative
    if relative not in pins or sha(path) != pins[relative]:
        raise ValueError('dataset source changed: ' + relative)
    return path


def build(directory, inputs, output):
    """Mechanically copy selection rows; never emit post-cutoff values."""
    directory, inputs, output = map(Path, (directory, inputs, output))
    cfg = profile.load(directory, selection_only=True)
    snapshot = profile.read(inputs/'selection-inputs.json')
    end = max(map(str, cfg['selection_years'])) + '-12-31'
    if snapshot['end'] != end or any(day > end for day in snapshot['calendar']):
        raise ValueError('selection cutoff differs')
    panel = Path(snapshot['panel'])
    days = set(snapshot['calendar'])
    codes = list(map(str, np.load(panel/'codes.npy', allow_pickle=False)))
    symbols = set(codes)
    items = {item['name']: item for item in cfg['datasets']['items']}
    daily, daily_pins = checksums(items['trader-data-v1'])
    options, option_pins = checksums(items['trader-options-v1'])
    output.mkdir(parents=True, exist_ok=False)
    (output/'us').mkdir()
    day_index = {day: i for i, day in enumerate(snapshot['calendar'])}
    values = np.lib.format.open_memmap(output/'options.npy', mode='w+', dtype=np.float32,
                                       shape=(len(day_index), len(codes)))
    values[:] = np.nan
    for name, date_column in (('bars_raw.csv.gz', 'date'), ('actions.csv.gz', 'ex_date')):
        source = checked(daily, daily_pins, 'us/'+name)
        with gzip.open(source, 'rt', newline='', encoding='utf-8') as source_stream, \
             (output/'us'/name).open('wb') as raw, \
             gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0) as compressed, \
             io.TextIOWrapper(compressed, newline='', encoding='utf-8') as dest_stream:
            reader = csv.DictReader(source_stream)
            writer = csv.DictWriter(dest_stream, fieldnames=reader.fieldnames)
            writer.writeheader()
            for row in reader:
                day = row[date_column]
                if row['code'] in symbols and (day in days if date_column == 'date' else day <= end):
                    writer.writerow(row)
    for j, code in enumerate(codes):
        relative = 'us/stat/' + code + '.csv'
        if not (options/relative).exists():
            continue
        source = checked(options, option_pins, relative)
        with source.open(newline='', encoding='utf-8') as source_stream:
            reader = csv.DictReader(source_stream)
            for row in reader:
                t = day_index.get(row['time'][:10])
                if t is None:
                    continue
                try:
                    value = float(row['option_volume'])
                except (TypeError, ValueError):
                    continue
                if np.isfinite(value) and value >= 0:
                    values[t, j] = value
    values.flush()
    del values
    files = {str(path.relative_to(output)): sha(path) for path in sorted(output.rglob('*')) if path.is_file()}
    manifest = {'selection_end': end, 'data_identity': rflow_adapter.data_identity(cfg),
                'days_sha256': sha(panel/'days.npy'), 'codes_sha256': sha(panel/'codes.npy'),
                'dataset_digest': panels.pinned()['markets']['us'], 'files': files}
    profile.write(output/'manifest.json', manifest)
    print(json.dumps({'selection_end': end, 'files': len(files)}), flush=True)


def stage(directory, inputs, destination):
    directory, inputs, destination = map(lambda p: Path(p).resolve(), (directory, inputs, destination))
    cfg = profile.load(directory, selection_only=True)
    source = directory/'selection_support'
    manifest = profile.read(source/'manifest.json')
    audit = profile.read(destination/'manifest.json')
    change = audit['plan']['candidates'].get(audit.get('candidate'), {})
    snapshot = profile.read(inputs/'selection-inputs.json')
    daily_only = bool(change.get('selection', {}).get('gate') or snapshot.get('selection_gate'))
    original_breadth = change.get('selection', {}).get('breadth') == 'v4'
    panel = Path(snapshot['panel'])
    if (manifest['selection_end'] != snapshot['end'] or
            manifest['data_identity'] != rflow_adapter.data_identity(cfg) or
            manifest['dataset_digest'] != panels.pinned()['markets']['us'] or
            manifest['days_sha256'] != sha(panel/'days.npy') or
            manifest['codes_sha256'] != sha(panel/'codes.npy')):
        raise ValueError('selection support identity differs')
    names = {name: digest for name, digest in manifest['files'].items()
             if not daily_only or original_breadth or name.startswith('us/')}
    allowed = {(source/name).resolve() for name in names}
    if any(not path.is_relative_to(source) for path in allowed):
        raise ValueError('selection support path escapes source')
    denied = rflow_adapter.guarded_sources(cfg, {'candidates': {'frozen': {}}}, 'selection')
    worker.install_guard(cfg, destination, 'selection', directory, denied, [panel, *allowed])

    def guard(event, args):
        if event == 'open' and not isinstance(args[0], int):
            path = Path(os.fsdecode(args[0])).resolve()
            if path.is_relative_to(source) and path not in allowed:
                raise PermissionError('only pinned selection support files are available')
    sys.addaudithook(guard)
    target = destination/'support'
    target.mkdir()
    for name, expected in names.items():
        src, dest = source/name, target/name
        if shutil.disk_usage(destination).free < 800*1024*1024 + src.stat().st_size:
            raise OSError('insufficient space for selection support')
        if rounds.digest(src) != expected:
            raise ValueError('selection support changed: '+name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        if rounds.digest(dest) != expected:
            raise ValueError('selection support copy changed: '+name)
    profile.write(target/'manifest.json', manifest, compact=True)


if __name__ == '__main__':
    {'build': build, 'stage': stage}[sys.argv[1]](*sys.argv[2:])
