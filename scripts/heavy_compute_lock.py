#!/usr/bin/env python3
"""Shared single-slot mutex and safe compute environment for heavy research jobs.

Prevents multiple memory/CPU-heavy Python jobs (from different agents, any Git
worktree, or interactive shells) from colliding simultaneously on a 4 GiB VPS.

Features:
  - Resolves any Git worktree back to the shared main checkout root via `.git`
    metadata so every worktree uses the exact same fixed-inode flock file
    (`<main_root>/.cache/heavy-compute.lock`, already gitignored and inside
    `paseo.service`'s `ReadWritePaths`).
  - CLI wrapper uses `os.set_inheritable(fd, True)` + `os.execvp(...)` so there
    is no intermediate wrapper process whose death could prematurely release the
    lock while the compute child keeps running.
  - Re-entrant for nested child processes of the active lock holder via
    `OPEND_HEAVY_LOCK_OWNER_PID` so subprocesses do not self-deadlock.
  - Delays launch cleanly while `MemAvailable` is below a safety floor.
  - Enforces single-thread BLAS (`OPENBLAS_NUM_THREADS=1`, etc.) and polite `nice`.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import sys
import time
from typing import Iterator

REPO_ROOT = Path(__file__).resolve().parents[1]


def resolve_main_repo_root(start_root: Path = REPO_ROOT) -> Path:
    """Resolve any Git worktree root back to the common main checkout root."""
    dot_git = start_root / '.git'
    if dot_git.is_file():
        try:
            text = dot_git.read_text(encoding='utf-8').strip()
            if text.startswith('gitdir:'):
                gitdir = Path(text.split(':', 1)[1].strip())
                if not gitdir.is_absolute():
                    gitdir = (start_root / gitdir).resolve()
                else:
                    gitdir = gitdir.resolve()
                commondir_file = gitdir / 'commondir'
                if commondir_file.is_file():
                    rel = commondir_file.read_text(encoding='utf-8').strip()
                    common_git = (gitdir / rel).resolve()
                    if common_git.name == '.git':
                        return common_git.parent
                if gitdir.parent.name == 'worktrees' and gitdir.parents[1].name == '.git':
                    return gitdir.parents[2]
        except OSError:
            pass
    return start_root.resolve()


DEFAULT_LOCK_PATH = resolve_main_repo_root(REPO_ROOT) / '.cache' / 'heavy-compute.lock'

BLAS_ENV_KEYS = (
    'OPENBLAS_NUM_THREADS',
    'OMP_NUM_THREADS',
    'MKL_NUM_THREADS',
    'NUMEXPR_NUM_THREADS',
    'VECLIB_MAXIMUM_THREADS',
)


def apply_compute_env(*, nice_inc: int = 10) -> None:
    """Enforce single-threaded BLAS defaults and polite CPU niceness."""
    for key in BLAS_ENV_KEYS:
        os.environ.setdefault(key, '1')
    if nice_inc > 0:
        try:
            cur_nice = os.nice(0)
            if cur_nice < nice_inc:
                os.nice(nice_inc - cur_nice)
        except OSError:
            pass


def read_mem_available_mb() -> float | None:
    """Read Linux MemAvailable in MiB, or None if unavailable."""
    try:
        for line in Path('/proc/meminfo').read_text(encoding='utf-8').splitlines():
            if line.startswith('MemAvailable:'):
                return int(line.split()[1]) / 1024.0
    except (OSError, ValueError):
        return None
    return None


def _is_ancestor_pid(target_pid: int) -> bool:
    """Return True if target_pid is current process or an ancestor via /proc."""
    if target_pid <= 0:
        return False
    cur = os.getpid()
    seen: set[int] = set()
    while cur > 1 and cur not in seen:
        if cur == target_pid:
            return True
        seen.add(cur)
        try:
            stat = Path(f'/proc/{cur}/stat').read_text(encoding='utf-8')
            rparen = stat.rfind(')')
            if rparen < 0:
                return False
            cur = int(stat[rparen + 2:].split()[1])
        except (OSError, ValueError, IndexError):
            return False
    return False


def _read_holder_info(fd: int) -> str:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 4096).decode('utf-8', errors='replace').strip()
        if not raw:
            return 'unknown'
        data = json.loads(raw)
        return f"pid={data.get('pid')} label={data.get('label')} since={data.get('started_at')}"
    except Exception:
        return 'unknown'


def _write_holder_info(fd: int, label: str, cmd_desc: str | None = None) -> None:
    payload = json.dumps({
        'pid': os.getpid(),
        'label': label,
        'started_at': datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds'),
        'cmd': (cmd_desc if cmd_desc is not None else ' '.join(sys.argv))[:240],
    }, ensure_ascii=False).encode('utf-8')
    os.lseek(fd, 0, os.SEEK_SET)
    os.ftruncate(fd, 0)
    os.write(fd, payload)
    os.fsync(fd)


def _acquire_lock_fd(
    target: Path,
    label: str,
    *,
    timeout_sec: float,
    poll_sec: float,
    min_mem_avail_mb: float,
    cmd_desc: str | None = None,
) -> int:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(target), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass

    deadline = time.monotonic() + max(0.0, timeout_sec)
    waited = False
    last_log = 0.0
    locked = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                now = time.monotonic()
                if now >= deadline:
                    holder = _read_holder_info(fd)
                    raise TimeoutError(
                        f'Timed out after {timeout_sec:.0f}s waiting for heavy-compute lock '
                        f'{target} (held by {holder})'
                    )
                if not waited or (now - last_log) >= 30.0:
                    holder = _read_holder_info(fd)
                    print(f'[heavy-lock] queued ({label}), waiting on {holder}...', file=sys.stderr, flush=True)
                    waited = True
                    last_log = now
                time.sleep(min(poll_sec, max(0.05, deadline - now)))

        if waited:
            print(f'[heavy-lock] acquired ({label}) after queueing.', file=sys.stderr, flush=True)

        if min_mem_avail_mb > 0:
            mem_warned = False
            while True:
                avail = read_mem_available_mb()
                if avail is None or avail >= min_mem_avail_mb:
                    break
                now = time.monotonic()
                if now >= deadline:
                    raise TimeoutError(
                        f'Timed out waiting for MemAvailable >= {min_mem_avail_mb:.0f} MiB '
                        f'(currently {avail:.0f} MiB)'
                    )
                if not mem_warned:
                    print(
                        f'[heavy-lock] delaying {label}: MemAvailable={avail:.0f} MiB < '
                        f'{min_mem_avail_mb:.0f} MiB...',
                        file=sys.stderr, flush=True,
                    )
                    mem_warned = True
                time.sleep(min(poll_sec, max(0.05, deadline - now)))

        _write_holder_info(fd, label, cmd_desc=cmd_desc)
        return fd
    except BaseException:
        if locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)
        raise


@contextmanager
def heavy_compute_lock(
    label: str = 'heavy-compute',
    *,
    lock_path: Path | None = None,
    timeout_sec: float = 1800.0,
    poll_sec: float = 5.0,
    min_mem_avail_mb: float = 480.0,
    nice_inc: int = 10,
) -> Iterator[Path]:
    """Acquire the shared heavy-compute flock with finite wait and MemAvailable gate."""
    apply_compute_env(nice_inc=nice_inc)
    target = Path(lock_path) if lock_path is not None else Path(os.environ.get('OPEND_HEAVY_LOCK_PATH', str(DEFAULT_LOCK_PATH)))

    owner_env = os.environ.get('OPEND_HEAVY_LOCK_OWNER_PID', '').strip()
    if owner_env.isdigit() and _is_ancestor_pid(int(owner_env)):
        yield target
        return

    fd = _acquire_lock_fd(
        target,
        label,
        timeout_sec=timeout_sec,
        poll_sec=poll_sec,
        min_mem_avail_mb=min_mem_avail_mb,
    )
    prev_owner = os.environ.get('OPEND_HEAVY_LOCK_OWNER_PID')
    os.environ['OPEND_HEAVY_LOCK_OWNER_PID'] = str(os.getpid())
    try:
        yield target
    finally:
        if prev_owner is None:
            os.environ.pop('OPEND_HEAVY_LOCK_OWNER_PID', None)
        else:
            os.environ['OPEND_HEAVY_LOCK_OWNER_PID'] = prev_owner
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
        except OSError:
            pass
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    label = 'cli'
    timeout_sec = 1800.0
    lock_path_arg: str | None = None
    if '--' in args:
        idx = args.index('--')
        opts, cmd = args[:idx], args[idx + 1:]
    else:
        opts, cmd = [], args
    i = 0
    while i < len(opts):
        if opts[i] == '--label' and i + 1 < len(opts):
            label = opts[i + 1]
            i += 2
        elif opts[i] == '--timeout' and i + 1 < len(opts):
            timeout_sec = float(opts[i + 1])
            i += 2
        elif opts[i] == '--lock-path' and i + 1 < len(opts):
            lock_path_arg = opts[i + 1]
            i += 2
        else:
            i += 1
    if not cmd:
        print(
            'Usage: heavy_compute_lock.py [--label NAME] [--timeout SEC] [--lock-path PATH] -- <command...>',
            file=sys.stderr,
        )
        return 2

    apply_compute_env(nice_inc=10)
    target = Path(lock_path_arg) if lock_path_arg else Path(os.environ.get('OPEND_HEAVY_LOCK_PATH', str(DEFAULT_LOCK_PATH)))
    owner_env = os.environ.get('OPEND_HEAVY_LOCK_OWNER_PID', '').strip()
    if not (owner_env.isdigit() and _is_ancestor_pid(int(owner_env))):
        fd = _acquire_lock_fd(
            target,
            label,
            timeout_sec=timeout_sec,
            poll_sec=5.0,
            min_mem_avail_mb=480.0,
            cmd_desc=' '.join(cmd),
        )
        # Preserve the locked FD across execvp so the kernel holds the flock for the
        # exact lifetime of `cmd` with zero wrapper process to orphan.
        os.set_inheritable(fd, True)
        os.environ['OPEND_HEAVY_LOCK_OWNER_PID'] = str(os.getpid())
    os.execvp(cmd[0], cmd)


if __name__ == '__main__':
    raise SystemExit(main())
