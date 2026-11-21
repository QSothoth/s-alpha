"""Enforce the selection boundary in research processes."""
from contextlib import contextmanager
import csv
from datetime import date
from hashlib import file_digest
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import NamedTemporaryFile

STOP = '2025-12-31'
JOBS = Path('/root/replication-jobs')
L1 = JOBS / 'shared-features-2023-2025'
L2 = JOBS / 'shared-scores-2023-2025'
ROOT = Path(__file__).resolve().parents[4]
FULL_DATA = ((ROOT / 'data').resolve(), Path('/opt/opend-us-options/data').resolve())
MARTIN = ROOT / 'studies/martin_luk'
MIXED_INPUTS = (
    MARTIN / 'notes/legs_frozen.json',
    MARTIN / 'reports/p3_work/market',
    MARTIN / 'reports/u1_work/panel',
    MARTIN / 'reports/p4_work/a1/master',
    MARTIN / 'workflow/frozen/merge',
    ROOT / 'studies/trader_replication/reports/gap_review',
)
SOURCE_SUFFIXES = {'.py', '.pyc', '.so'}
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_guard = None


def sha256(path):
    with Path(path).open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def _inside(path, roots):
    return any(path.is_relative_to(root) for root in roots)


def _protected(path):
    return (path.name.lower() == 'trades.csv' or
            any('2026' in part or 'holdout' in part.lower() for part in path.parts))


def mixed_review(path):
    name = path.name.casefold()
    return (name in {'overview_cn.md', 'review_20261113_cn.md'} or '问题梳理' in name
            or (path.parts[-4:-1] == ('skills', 'trader-replication', 'references')
                and name in {'martin_luk_cn.md', 'standard_cn.md'})
            or _inside(path, (MARTIN / 'reports', Path('/opt/opend-us-options/studies/martin_luk/reports'))))


class SelectionGuard:
    def __init__(self, selection_dir, writable_dirs, readable_array_dirs, extra_readable_files):
        self.selection_dir = Path(selection_dir).resolve()
        self.writable = tuple(Path(p).resolve() for p in writable_dirs)
        self.arrays = (self.selection_dir, *(Path(p).resolve() for p in readable_array_dirs))
        self.files = frozenset(Path(p).resolve() for p in extra_readable_files)
        self.prefix = None
        self.denied = 0

    def deny(self, action, path=None):
        self.denied += 1
        raise PermissionError(f'Selection guard blocked {action}' + (f': {path}' if path else ''))

    def write(self, name, dir_fd=-1):
        if isinstance(name, int) or dir_fd not in (-1, None):
            self.deny('descriptor-based write')
        path = Path(os.fsdecode(name)).resolve()
        if not _inside(path, self.writable):
            self.deny('write', path)

    def audit(self, event, args):
        if event.startswith('socket.') or event in (
                'subprocess.Popen', 'os.system', 'os.fork', 'os.forkpty', 'os.posix_spawn', 'os.exec',
                'ctypes.dlopen', 'ctypes.dlsym'):
            self.deny(event)
        if event == 'open' and not isinstance(args[0], int):
            if args[2] & WRITE_FLAGS:
                self.write(args[0])
                return
            path = Path(os.fsdecode(args[0])).resolve()
            if mixed_review(path):
                self.deny('read', path)
            if path.suffix.lower() in SOURCE_SUFFIXES:
                return
            if _protected(path):
                self.deny('read', path)
            if self.prefix == path:
                return
            if _inside(path, (*FULL_DATA, *MIXED_INPUTS)) or (
                    path in self.files and path.suffix.lower() == '.csv') or (
                    path.suffix.lower() in {'.npy', '.npz'} and
                    path not in self.files and not _inside(path, (*self.arrays, *self.writable))):
                self.deny('read', path)
        elif event in ('os.remove', 'os.rmdir', 'os.mkdir', 'os.chmod', 'os.chown'):
            self.write(args[0], args[-1])
        elif event in ('os.truncate', 'os.setxattr', 'os.removexattr'):
            self.write(args[0])
        elif event == 'os.utime':
            self.write(args[0], args[-1])
        elif event in ('os.rename', 'os.link'):
            self.write(args[0], args[2])
            self.write(args[1], args[3])
        elif event == 'os.symlink':
            self.write(args[1], args[2])


def install_guard(selection_dir, writable_dirs, readable_array_dirs, extra_readable_files=()):
    global _guard
    if os.environ.get('RFLOW_SELECTION_ONLY') != '1':
        raise RuntimeError('RFLOW_SELECTION_ONLY=1 is required')
    if _guard is not None:
        raise RuntimeError('Selection guard already installed')
    _guard = SelectionGuard(selection_dir, writable_dirs, readable_array_dirs, extra_readable_files)
    sys.dont_write_bytecode = True
    sys.addaudithook(_guard.audit)
    return _guard


def check_dates(days):
    for day in days:
        if day and (date.fromisoformat(day).isoformat() != day or day > STOP):
            raise ValueError(f'Date outside selection: {day}')


def load_selection_ledger(path):
    """Read only the ledger inside the approved selection snapshot."""
    path = Path(path).resolve()
    if _guard is None or not path.is_relative_to(_guard.selection_dir):
        raise PermissionError('Ledger must be inside the selection snapshot')
    with path.open(newline='', encoding='utf-8') as stream:
        reader = csv.DictReader(stream)
        date_fields = set(reader.fieldnames or ()) & {
            'entry_date', 'exit_date', 'window_lo', 'window_hi', 'date', 'time_key'}
        if not date_fields:
            raise ValueError('Ledger has no date columns')
        rows = []
        for row in reader:
            check_dates(row[k] for k in date_fields)
            rows.append(row)
    return rows


@contextmanager
def _prefix_access(path):
    if _guard is None or path not in _guard.files:
        raise PermissionError(f'Index CSV is not an approved prefix input: {path}')
    previous = _guard.prefix
    _guard.prefix = path
    try:
        yield
    finally:
        _guard.prefix = previous


def index_prefix(path):
    """Read the dated CSV prefix without touching a row after STOP."""
    path = Path(path).resolve()
    with _prefix_access(path), path.open('rb', buffering=0) as stream:
        header = next(csv.reader([stream.readline().decode('utf-8')]))
        if header[0] not in ('date', 'time_key'):
            raise ValueError(f'Unexpected index date column: {path}')
        rows = []
        previous = ''
        while previous != STOP:
            day = stream.read(10).decode('ascii')
            if len(day) != 10 or not previous < day <= STOP:
                raise ValueError(f'Selection prefix ends early or is unordered: {path}')
            check_dates((day,))
            row = next(csv.reader([day + stream.readline().decode('utf-8')]))
            rows.append(row)
            previous = day
    return header, rows


def cgroup():
    path = next(line[3:] for line in Path('/proc/self/cgroup').read_text().splitlines()
                if line.startswith('0::'))
    return Path('/sys/fs/cgroup') / path.lstrip('/')


def check_limits():
    group = cgroup()
    quota, period = map(int, (group / 'cpu.max').read_text().split())
    if quota * 5 != period * 4 or os.sched_getaffinity(0) != {1}:
        raise RuntimeError('Expected CPU 1 and an 80% CPU quota')
    for name, expected in {'memory.max': str(850 * 1024**2), 'memory.swap.max': '0', 'pids.max': '1'}.items():
        if (group / name).read_text().strip() != expected:
            raise RuntimeError(f'Expected {name}={expected}')
    for name in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS'):
        if os.environ.get(name) != '1':
            raise RuntimeError(f'Expected {name}=1')


def preflight_check(out_dir, writable_dirs, min_free_gib=3.0, require_cgroup=True):
    if os.environ.get('RFLOW_SELECTION_ONLY') != '1':
        raise RuntimeError('RFLOW_SELECTION_ONLY=1 is required')
    if require_cgroup:
        check_limits()
    out = Path(out_dir).resolve()
    writable = tuple(Path(p).resolve() for p in writable_dirs)
    if not _inside(out, writable):
        raise PermissionError(f'Output is outside writable directories: {out}')
    free_gib = {}
    for path in dict.fromkeys((out, *writable)):
        available = shutil.disk_usage(path).free / 1024**3
        if available < min_free_gib:
            raise RuntimeError(f'Only {available:.2f} GiB free: {path}')
        with NamedTemporaryFile(dir=path, prefix='.lab-preflight-') as stream:
            stream.write(b'lab')
            stream.flush()
        free_gib[str(path)] = available
    l1_sha = None
    for cache in (L1, L2):
        if not cache.exists():
            continue
        manifest = cache / 'MANIFEST.json'
        info = read_json(manifest)
        if info['max_date'] > STOP or manifest.stat().st_mode & 0o222 or cache.stat().st_mode & 0o222:
            raise ValueError(f'Invalid selection cache manifest: {manifest}')
        files = info['sha256']
        if set(files) != {p.name for p in cache.iterdir()} - {manifest.name}:
            raise ValueError(f'Cache inventory differs from manifest: {manifest}')
        for name, digest in files.items():
            path = cache / name
            if (Path(name).name != name or len(digest) != 64 or path.is_symlink()
                    or not path.is_file() or path.stat().st_mode & 0o222):
                raise ValueError(f'Invalid selection cache entry: {path}')
        if cache == L1:
            l1_sha = sha256(manifest)
        elif info['l1_manifest_sha256'] != l1_sha:
            raise ValueError('L2 cache refers to a different L1 manifest')
    return free_gib
