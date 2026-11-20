"""Build and verify the immutable warm PF1 selection-period cache."""
from hashlib import file_digest
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.SL1 import build as sl1

ROOT = Path(__file__).resolve().parent
OUT = sl1.OUT.with_name('sl4')
WORK = OUT / 'work'
PREREG = ROOT / 'PREREG_CN.md'
CACHE = OUT.with_name('shared-features-2023-2025')
FILES = ('features.npy', 'index.npz', 'index.json')
STOP = sl1.source.STOP
WARMUP = '2023-01-03'
STOCKS = 3433
COLS = sl1.source.pf0.NAMES


def write_json(path, payload):
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def sha(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def round_paths(module, **kwargs):
    return patch.multiple(module, OUT=OUT, WORK=WORK, PREREG=PREREG, **kwargs)


def require_limits():
    with round_paths(sl1):
        sl1.require_limits()


def describe(folder):
    meta = read_json(folder / 'index.json')
    days, codes = meta['days'], meta['codes']
    assert days == sorted(set(days)) and days[0] == meta['warmup_from'] == WARMUP
    assert days[-1] <= STOP, 'Cache calendar extends beyond selection period'
    assert days[-1] == STOP and len(codes) == len(set(codes)) == STOCKS
    with np.load(folder / 'index.npz', allow_pickle=False) as index:
        sessions = index['ixs']
        p, completed = index['p'], index['completed']
        lookup, offsets = index['lookup'], index['offsets']
        np.testing.assert_array_equal(sessions, np.arange(days.index('2024-01-02'), len(days)))
        np.testing.assert_array_equal(p, sessions - 1)
        assert np.all((completed >= 0) & (completed <= p))
        assert lookup.shape == (len(sessions), STOCKS)
        np.testing.assert_array_equal(np.count_nonzero(lookup >= 0, axis=1), np.diff(offsets))
        width = int(offsets[-1])
    matrix = np.load(folder / 'features.npy', mmap_mode='r', allow_pickle=False)
    assert matrix.shape == (len(COLS), width) and matrix.dtype == np.float32
    return dict(warmup_from=days[0], max_date=days[-1], last_feature_asof=days[max(p)],
                columns=list(COLS), shape=list(matrix.shape), dtype=str(matrix.dtype),
                lookup_shape=list(lookup.shape), stocks=len(codes))


def validate(folder=CACHE, *, checksum=False):
    manifest_path = folder / 'MANIFEST.json'
    manifest = read_json(manifest_path)
    assert manifest['max_date'] <= STOP, 'Cache manifest extends beyond selection period'
    assert set(manifest['sha256']) == set(FILES)
    assert all(not path.is_symlink() and path.stat().st_mode & 0o222 == 0
               for path in (folder, manifest_path, *(folder / name for name in FILES)))
    assert all(manifest[key] == value for key, value in describe(folder).items())
    if checksum:
        for name, expected in manifest['sha256'].items():
            assert sha(folder / name) == expected, name
    return manifest


def build(commit):
    require_limits()
    if CACHE.exists():
        validate(checksum=True)
        return
    assert len(commit) == 40 and all(char in '0123456789abcdef' for char in commit)
    source = sl1.source
    panel_inputs, resources = source.panel_inputs, source.pf0.dn.resources

    def checked_panel(directory, snap, pins):
        sl1.check_panel(directory, snap)
        return panel_inputs(directory, snap, pins)

    def checked_resources(out):
        sl1.disk()
        resources(out)

    with TemporaryDirectory(dir=OUT, prefix='.shared-features-') as temporary:
        staging = Path(temporary)

        def guard(directory):
            source.q.OUT = OUT
            source.q.guard(directory, (staging,))

        with (round_paths(source, require_limits=require_limits, panel_inputs=checked_panel),
              patch.object(source, 'WORK', staging),
              patch.object(source.pf0.r029_diagnose, 'guard', guard),
              patch.object(source.pf0.dn, 'resources', checked_resources)):
            source.build(cold=False)
        folder = staging / 'full'
        manifest = dict(describe(folder), build_commit=commit,
                        sha256={name: sha(folder / name) for name in FILES})
        write_json(folder / 'MANIFEST.json', manifest)
        for path in (*folder.iterdir(), folder):
            path.chmod(path.stat().st_mode & ~0o222)
        validate(folder)
        folder.rename(CACHE)
    sl1.disk()
    print(f'Shared cache: {manifest["shape"]}, {manifest["stocks"]} stocks, through {manifest["max_date"]}',
          flush=True)


if __name__ == '__main__':
    import sys
    build(*sys.argv[1:])
