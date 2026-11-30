"""Find disposable historical files without removing evidence or live inputs."""
import os
import fcntl
from pathlib import Path
import re
import subprocess

from . import rounds
from .adopt import ROOT


TOKEN = re.compile(rb'(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+|[A-Za-z0-9_.-]+\.(?:json|npy|npz|csv|gz)')
TEXT = {'.json', '.jsonl', '.md', '.py', '.txt'}


def tracked_files(directory):
    directory = Path(directory).resolve()
    if not directory.is_relative_to(ROOT):
        return set()
    output = subprocess.check_output(['git', 'ls-files', '-z', '--', str(directory.relative_to(ROOT))], cwd=ROOT)
    return {(ROOT/os.fsdecode(name)).resolve() for name in output.split(b'\0') if name}


def external_sources(directory):
    if not directory.is_relative_to(ROOT):
        return []
    output = subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT)
    return [path for name in output.split(b'\0') if name
            if (path := ROOT/os.fsdecode(name)).suffix in TEXT and path.is_file()
            and not path.resolve().is_relative_to(directory)]


def candidates(directory, state):
    directory = Path(directory).resolve()
    roots = []
    for rid, row in state['rounds'].items():
        if not re.fullmatch(r'[A-Za-z0-9_-]+', rid):
            continue
        folder = directory/'rounds'/rid
        if row['step'] == 'ABORTED':
            roots.append(folder/'work')
        elif row['step'] == 'RECORDED':
            old_inputs = folder/'inputs'
            if row.get('input_path') and old_inputs.is_dir():
                cached = rounds.input_path(directory, row)
                if (cached.is_dir() and rounds.input_fingerprints(cached) == row.get('input_sha256')
                        and rounds.input_fingerprints(old_inputs) == row['input_sha256']):
                    roots.append(old_inputs)
            for candidate in (folder/'g1').glob('*'):
                if candidate.is_dir() and not candidate.is_symlink():
                    roots.extend(path for path in candidate.iterdir()
                                 if path.name.startswith(('panel-', 'execution-', 'support'))
                                 or re.fullmatch(r'selection-\d{4}-\d{2}-\d{2}\.json', path.name))
    tracked = tracked_files(directory)
    files = set()
    for root in roots:
        if root.is_symlink():
            continue
        paths = [root] if root.is_file() else root.rglob('*') if root.is_dir() else []
        for path in paths:
            if (path.is_file() and not path.is_symlink() and path.name not in ('checks.json', 'result.json')
                    and path.suffix.lower() != '.md'
                    and path.resolve().is_relative_to(directory) and path.resolve() not in tracked
                    and all(re.fullmatch(r'[A-Za-z0-9_.-]+', part)
                            for part in path.relative_to(directory).parts)):
                files.add(path.resolve())
    return files


def referenced_files(directory, files):
    """Honor file and directory paths named by evidence outside the proposed cleanup."""
    directory = Path(directory).resolve()
    suffixes = {}
    for path in files:
        relative = path.relative_to(directory)
        for length in range(1, len(relative.parts)+1):
            suffix = '/'.join(relative.parts[-length:])
            suffixes.setdefault(suffix.encode(), set()).add(path)
        for parent in relative.parents:
            if not parent.parts:
                break
            for length in range(2, len(parent.parts)+1):
                suffix = '/'.join(parent.parts[-length:])
                suffixes.setdefault(suffix.encode(), set()).add(path)
    protected = set()
    def scan(source, *, external=False):
        with source.open('rb') as stream:
            tail = b''
            while chunk := stream.read(1024*1024):
                data = tail + chunk
                for match in TOKEN.finditer(data):
                    token = match.group().lstrip(b'/')
                    if external and not any(part in token for part in (b'rounds/', b'g1/', b'inputs/')):
                        continue
                    parts = token.split(b'/')
                    # A path identifies the longest matching suffix; do not turn every
                    # selection-panel/open.npy reference into a reference to all open.npy files.
                    limit = len(parts) if len(parts) == 1 else len(parts)-1
                    for index in range(limit):
                        matches = suffixes.get(b'/'.join(parts[index:]))
                        if matches:
                            protected.update(matches)
                            break
                tail = data[-4096:]
    for source in directory.rglob('*'):
        if (source.is_symlink() or not source.is_file() or source.suffix not in TEXT
                or source.resolve() in files):
            continue
        scan(source)
    for source in external_sources(directory):
        scan(source, external=True)
    scanned = set()
    while pending := {path for path in protected-scanned if path.suffix in TEXT}:
        for source in pending:
            scan(source)
        scanned.update(pending)
    return protected


def grouped(directory, files):
    """Group only complete directories, so a displayed directory contains no kept file."""
    directory = Path(directory).resolve()
    files = set(files)
    groups = []
    while files:
        path = min(files)
        group = path
        for parent in path.parents:
            if parent == directory or parent.name in ('rounds', 'g1', 'work'):
                break
            if parent.is_symlink():
                break
            children = {p.resolve() for p in parent.rglob('*') if p.is_file() and not p.is_symlink()}
            if children and children <= files and not any(p.is_symlink() for p in parent.rglob('*')):
                group = parent
            else:
                break
        members = {p for p in files if p == group or p.is_relative_to(group)}
        size = sum(p.stat().st_size for p in members)
        groups.append((group, size, len(members)))
        files.difference_update(members)
    return groups


def display_groups(directory, groups):
    same_size = {}
    directories = []
    for path, size, count in groups:
        if path.is_file():
            same_size.setdefault((path.parent, size), []).append(path.name)
        else:
            directories.append((str(path.relative_to(directory)), size, count))
    rows = directories
    for (parent, size), names in same_size.items():
        label = names[0] if len(names) == 1 else '{'+','.join(sorted(names))+'}'
        rows.append((str(parent.relative_to(directory)/label), size*len(names), len(names)))
    return sorted(rows)


def reclaimable(files):
    inodes = {}
    for path in files:
        stat = path.stat()
        key = (stat.st_dev, stat.st_ino)
        row = inodes.setdefault(key, [stat.st_nlink, stat.st_blocks * 512, 0])
        row[2] += 1
    return sum(size for links, size, selected in inodes.values() if selected >= links)


def run(directory, apply=False):
    directory = Path(directory).resolve()
    with (directory/'events.jsonl').open('r', encoding='utf-8') as journal:
        try:
            fcntl.flock(journal, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError('workflow journal is in use') from exc
        return _run(directory, apply)


def _run(directory, apply):
    state = rounds.state(directory)
    if state['active_round']:
        raise ValueError('clean requires no active round')
    proposed = candidates(directory, state)
    safe = proposed - referenced_files(directory, proposed)
    groups = grouped(directory, safe)
    print('可清理的历史中间文件：')
    if not groups:
        print('  无')
    for path, size, count in display_groups(directory, groups):
        each = f'，每个 {size//count} 字节' if count > 1 and '{' in path else ''
        print(f'  {path}  {size} 字节  ({count} 个文件{each})')
    total = sum(size for _, size, _ in groups)
    released = reclaimable(safe)
    print(f'合计文件大小：{total} 字节（{total/1024**3:.2f} GiB）')
    print(f'预计可释放：{released} 字节（{released/1024**3:.2f} GiB；保留硬链接不释放对应磁盘块）')
    print('必须保留：checks.json、result.json、报告、被引用的文件和当前版本输入。')
    print('历史轮次输入仍按原路径引用，未列入清理。')
    if apply:
        parents = set()
        for path in safe:
            parent = path.parent
            while parent != directory and parent.parent.name != 'rounds':
                parents.add(parent)
                parent = parent.parent
            path.unlink()
        for parent in sorted(parents, key=lambda path: len(path.parts), reverse=True):
            try:
                parent.rmdir()
            except OSError:
                pass
        print(f'已删除 {len(safe)} 个文件。')
    else:
        print('预览模式；添加 --apply 才删除。')
    return total
