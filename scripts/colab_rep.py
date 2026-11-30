#!/usr/bin/env python3
"""Offload offline research & trader-replication compute to Google Colab via `colab` + `rclone`.

Enforces single-instance reuse by default: before provisioning a new VM, inspects active server
assignments (`colab sessions`), reuses any active session matching the requested hardware, and
refuses to open a second VM of another hardware class unless `--allow-extra` is explicitly passed.

Supports main checkouts and Git worktrees (`--repo`), stages frozen datasets from
`gdrive:colab-trader-data/` via `rclone` with SHA256 checks, and supports High-RAM CPU (default)
and GPU (`--gpu T4|L4|A100|auto`) with finite allocation timeouts.

Examples:
    python3 scripts/colab_rep.py status
    python3 scripts/colab_rep.py up --repo .claude/worktrees/rep-v10
    python3 scripts/colab_rep.py run --repo .claude/worktrees/rep-v10 -- \\
        python3 -B scripts/verify_v10_accounts.py --markets us --traders martin_luk
    python3 scripts/colab_rep.py stop
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
REMOTE_ROOT = '/content/opend-us-options'
DEFAULT_SESSION = 'trader-rep'
SSH_KEY = Path.home() / '.ssh' / 'id_ed25519'
RCLONE_CONF = Path.home() / '.config' / 'rclone' / 'rclone.conf'
GDRIVE_DATA_REMOTE = 'gdrive:colab-trader-data'
GDRIVE_RUNS_REMOTE = 'gdrive:colab-autoresearch'

RELEASE_BASE = 'https://github.com/QSothoth/s-alpha/releases/download/trader-pack-20261025'
RELEASE_DATASETS = {
    'trader-data-v1': (
        f'{RELEASE_BASE}/trader-data-v1.zip',
        '109799cbaa64e73efe1634e953dd381159d19c5b5b4197df2b9bbecdf4f068ce',
    ),
    'trader-data-v2': (
        f'{RELEASE_BASE}/trader-data-v2.zip',
        'f2fbc11393a49002b39316161a6d4dcad65e3e0cd4abbcba0ab78515d7b17ec3',
    ),
}

# Exclusions keep sync fast (<5s) and guarantee no secrets, live caches, or large local-only blobs leave the VPS.
# `.git` is excluded from raw rsync and reconstructed as a lightweight tracked-file index on Colab so both
# main checkouts and Git worktrees work cleanly with `git ls-files` without uploading 70+ MB of git objects.
RSYNC_EXCLUDES = (
    '/.git',
    '/.git/',
    '/data',
    '/data/',
    '/.venv/',
    '/.v10-cache/',
    '/.cache/',
    '/.audit/',
    '/.claude/worktrees/',
    '/.claude/settings.local.json',
    '/.env',
    '/.env.local',
    '/.env.*.local',
    '/.env.prod*',
    '/research/',
    '/studies/watch_signal/data/',
    '__pycache__/',
    '*.pyc',
    '.DS_Store',
    '*.pem',
    '*.key',
)

FORBIDDEN_PULL_PREFIXES = (
    '.git',
    '.env',
    '.venv',
    '.cache',
    '.audit',
    '.claude',
)

VALID_GPUS = ('none', 'auto', 'T4', 'L4', 'A100', 'H100', 'G4')
GPU_AUTO_ORDER = ('L4', 'T4')

_SESSION_LINE_RE = re.compile(
    r'^\[(?P<name>[^\]]+)\]\s+(?P<endpoint>\S+)\s+\|\s+'
    r'Hardware:\s*(?P<hardware>[^|]+?)\s+\|\s+'
    r'Shape:\s*(?P<shape>[^|]+?)\s+\|\s+'
    r'Variant:\s*(?P<variant>[^|]+?)(?:\s+\|\s+Status:\s*(?P<status>.+))?$'
)


@dataclass(frozen=True)
class ActiveSession:
    name: str
    endpoint: str
    hardware: str
    shape: str
    variant: str


def parse_sessions_output(text: str) -> list[ActiveSession]:
    sessions: list[ActiveSession] = []
    for raw in text.splitlines():
        m = _SESSION_LINE_RE.match(raw.strip())
        if not m:
            continue
        sessions.append(
            ActiveSession(
                name=m.group('name').strip(),
                endpoint=m.group('endpoint').strip(),
                hardware=m.group('hardware').strip().upper(),
                shape=m.group('shape').strip(),
                variant=m.group('variant').strip().upper(),
            )
        )
    return sessions


def list_active_sessions() -> list[ActiveSession]:
    proc = subprocess.run(
        ['colab', 'sessions'],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    return parse_sessions_output(proc.stdout)


def session_matches_request(active: ActiveSession, *, gpu: str, high_mem: bool) -> bool:
    if gpu == 'none':
        if active.variant != 'DEFAULT' or active.hardware != 'CPU':
            return False
        want_shape = 'HIGH-RAM' if high_mem else 'STANDARD'
        return active.shape.upper() == want_shape
    if active.variant != 'GPU':
        return False
    if gpu == 'auto':
        return True
    return active.hardware == gpu.upper()


def select_session_action(
    requested_name: str,
    active_sessions: list[ActiveSession],
    *,
    gpu: str = 'none',
    high_mem: bool = True,
    allow_extra: bool = False,
) -> tuple[str, bool]:
    """Decide whether to reuse an active session, create a new one, or block duplicate allocation.

    Returns ``(session_name, should_create)``.
    """
    named = [s for s in active_sessions if s.name != '?']
    by_name = {s.name: s for s in named}

    if requested_name in by_name:
        existing = by_name[requested_name]
        if session_matches_request(existing, gpu=gpu, high_mem=high_mem):
            return existing.name, False
        raise RuntimeError(
            f"Session {requested_name!r} is already running as {existing.hardware}/{existing.shape} "
            f"(variant={existing.variant}), which does not match requested gpu={gpu!r}, high_mem={high_mem}. "
            f"Stop it first (`python3 scripts/colab_rep.py stop -s {requested_name}`) or adjust flags to reuse it."
        )

    if not allow_extra:
        for existing in named:
            if session_matches_request(existing, gpu=gpu, high_mem=high_mem):
                return existing.name, False
        if active_sessions:
            summary = ', '.join(
                f'{s.name}({s.hardware}/{s.shape})' for s in active_sessions
            )
            raise RuntimeError(
                f'Refusing to open a second Colab VM while active session(s) exist: {summary}. '
                'Reuse the active session, stop it first (`python3 scripts/colab_rep.py stop -s <name>`), '
                'or pass `--allow-extra` if parallel VMs are genuinely required.'
            )

    return requested_name, True


def resolve_repo_root(repo_arg: str | None) -> Path:
    if not repo_arg:
        return REPO_ROOT
    p = Path(repo_arg)
    if not p.is_absolute():
        p = (REPO_ROOT / p).resolve()
    else:
        p = p.resolve()
    if not p.is_dir():
        raise FileNotFoundError(f'Repository path does not exist: {p}')
    return p


def _require_tool(name: str) -> str:
    found = shutil.which(name)
    if not found:
        hint = ' Install via: uv tool install --with keyrings.alt google-colab-cli' if name == 'colab' else ''
        raise RuntimeError(f'Required tool {name!r} not found in PATH.{hint}')
    return found


def _ensure_ssh_key() -> Path:
    if SSH_KEY.is_file() and SSH_KEY.with_suffix('.pub').is_file():
        return SSH_KEY
    SSH_KEY.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(SSH_KEY.parent, 0o700)
    subprocess.run(
        ['ssh-keygen', '-t', 'ed25519', '-N', '', '-f', str(SSH_KEY), '-C', 'vps-colab'],
        check=True,
    )
    return SSH_KEY


def _rsync_ssh_cmd(session: str) -> str:
    key = _ensure_ssh_key()
    proxy = f'colab ssh --proxy-mode -s {shlex.quote(session)}'
    return (
        f'ssh -i {shlex.quote(str(key))} '
        '-o StrictHostKeyChecking=no '
        '-o UserKnownHostsFile=/dev/null '
        '-o LogLevel=ERROR '
        f'-o ProxyCommand={shlex.quote(proxy)}'
    )


def _try_provision(session: str, flags: list[str], *, alloc_timeout: int) -> bool:
    cmd = ['colab', 'new', '-s', session, *flags]
    try:
        proc = subprocess.run(cmd, timeout=alloc_timeout, check=False)
        if proc.returncode == 0:
            return True
    except subprocess.TimeoutExpired:
        print(f'[colab-rep] allocation timed out after {alloc_timeout}s for {flags}', file=sys.stderr, flush=True)
    subprocess.run(['colab', 'stop', '-s', session], capture_output=True, check=False)
    return False


def _ensure_session(
    session: str,
    *,
    gpu: str = 'none',
    high_mem: bool = True,
    high_mem_gpu: bool = False,
    alloc_timeout: int = 45,
    allow_extra: bool = False,
) -> tuple[str, bool]:
    """Return ``(active_session_name, created)``, reusing any matching active VM by default."""
    _require_tool('colab')
    active = list_active_sessions()
    target, should_create = select_session_action(
        session,
        active,
        gpu=gpu,
        high_mem=high_mem,
        allow_extra=allow_extra,
    )
    if not should_create:
        if target != session:
            print(
                f"[colab-rep] reusing active session '{target}' instead of opening duplicate '{session}'",
                flush=True,
            )
        return target, False

    if gpu == 'none':
        flags = ['--high-mem'] if high_mem else []
        if not _try_provision(target, flags, alloc_timeout=alloc_timeout):
            raise RuntimeError(f'Failed to provision CPU session {target!r} with flags {flags}')
        return target, True

    candidates = list(GPU_AUTO_ORDER) if gpu == 'auto' else [gpu]
    for accel in candidates:
        flags = ['--gpu', accel]
        if high_mem_gpu:
            flags.append('--high-mem')
        print(f"[colab-rep] requesting GPU {accel} ({' '.join(flags)})...", flush=True)
        if _try_provision(target, flags, alloc_timeout=alloc_timeout):
            return target, True
    raise RuntimeError(
        f'Failed to allocate GPU session {target!r} (tried {candidates}). '
        'Retry later or use High-RAM CPU (default, --gpu none).'
    )


def _ssh_run(
    session: str,
    remote_cmd: str,
    *,
    check: bool = True,
    stdin_bytes: bytes | None = None,
    timeout: int | None = None,
) -> subprocess.CompletedProcess:
    _ensure_ssh_key()
    return subprocess.run(
        ['colab', 'ssh', '-s', session, '--', remote_cmd],
        input=stdin_bytes,
        check=check,
        timeout=timeout,
    )


def sync_code(session: str, repo_root: Path) -> None:
    _require_tool('rsync')
    _require_tool('ssh')
    args = ['rsync', '-az', '--delete', '-e', _rsync_ssh_cmd(session)]
    for pat in RSYNC_EXCLUDES:
        args.extend(['--exclude', pat])
    args.extend([f'{repo_root}/', f'colab:{REMOTE_ROOT}/'])
    subprocess.run(args, check=True)

    # Mirror the exact tracked-file index (`git ls-files`) plus a single shallow HEAD commit so
    # invariants.py and lint_trader_base.py (which inspect `git ls-files` and `git show HEAD:...`)
    # behave identically on Colab for both main checkouts and Git worktrees without uploading `.git/objects`.
    tracked_z = subprocess.check_output(['git', 'ls-files', '-z'], cwd=repo_root)
    head_sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo_root, text=True).strip()
    _ssh_run(session, f'cat > {shlex.quote(REMOTE_ROOT)}/.colab-tracked-z', stdin_bytes=tracked_z)
    sync_git_index = (
        f'cd {shlex.quote(REMOTE_ROOT)} && '
        'rm -rf .git && git init -q && '
        'git config user.email "colab@local" && git config user.name "colab" && '
        'python3 -c "import os, subprocess; '
        'raw = open(\'.colab-tracked-z\', \'rb\').read().split(b\'\\0\'); '
        'keep = [p for p in raw if p and os.path.lexists(p)]; '
        'open(\'.colab-tracked-z\', \'wb\').write(b\'\\0\'.join(keep) + (b\'\\0\' if keep else b\'\')); '
        'subprocess.run([\'git\', \'add\', \'-f\', \'--pathspec-from-file=.colab-tracked-z\', \'--pathspec-file-nul\'], check=True)" && '
        'rm -f .colab-tracked-z && '
        f'git commit -q -m {shlex.quote("colab-sync " + head_sha)} --no-verify && '
        f'printf %s\\\\n {shlex.quote(head_sha)} > .colab-base-commit'
    )
    _ssh_run(session, sync_git_index)


def _ensure_remote_rclone(session: str) -> None:
    if not RCLONE_CONF.is_file():
        raise FileNotFoundError(f'Local rclone config missing: {RCLONE_CONF}')
    install_cmd = (
        'if ! command -v rclone >/dev/null 2>&1; then '
        'export DEBIAN_FRONTEND=noninteractive; '
        'apt-get update -qq >/dev/null 2>&1 && apt-get install -y -qq rclone >/dev/null 2>&1 || '
        '(curl -fsSL https://rclone.org/install.sh | bash >/dev/null 2>&1); '
        'fi && mkdir -p /root/.config/rclone && chmod 700 /root/.config/rclone'
    )
    _ssh_run(session, install_cmd)
    subprocess.run(
        [
            'rsync', '-az', '--chmod=F600', '-e', _rsync_ssh_cmd(session),
            str(RCLONE_CONF), 'colab:/root/.config/rclone/rclone.conf',
        ],
        check=True,
    )


def ensure_rclone_dataset(session: str, name: str, *, gdrive_remote: str = GDRIVE_DATA_REMOTE) -> None:
    py = f"""
import subprocess, time
from pathlib import Path

root = Path({REMOTE_ROOT!r})
data = root / 'data'
target = data / {name!r}
if target.is_dir() and any(target.iterdir()):
    print(f'[colab-data] {name} already present')
else:
    data.mkdir(parents=True, exist_ok=True)
    stage = Path('/content/data-tar')
    stage.mkdir(parents=True, exist_ok=True)
    tar_name = {name!r} + '.tar'
    sha_name = tar_name + '.sha256'
    t0 = time.time()
    subprocess.run(['rclone', 'copy', f'{gdrive_remote}/' + tar_name, str(stage)], check=True)
    subprocess.run(['rclone', 'copy', f'{gdrive_remote}/' + sha_name, str(stage)], check=True)
    t1 = time.time()
    subprocess.run(['sha256sum', '-c', sha_name], cwd=stage, check=True)
    subprocess.run(['tar', '-xf', str(stage / tar_name), '-C', str(data)], check=True)
    t2 = time.time()
    mb = (stage / tar_name).stat().st_size / 1e6
    print(f'[colab-data] {name} via rclone: {{mb:.1f}} MB in {{t1-t0:.1f}}s, SHA256 OK, extracted in {{t2-t1:.1f}}s')
"""
    _ssh_run(session, f'python3 -c {shlex.quote(py)}')


def ensure_release_dataset(session: str, name: str) -> None:
    if name not in RELEASE_DATASETS:
        raise ValueError(f'Unknown release dataset: {name!r}')
    url, expected_sha = RELEASE_DATASETS[name]
    py = f"""
import hashlib, subprocess, time, zipfile
from pathlib import Path

root = Path({REMOTE_ROOT!r})
data = root / 'data'
target = data / {name!r}
if target.is_dir() and any(target.iterdir()):
    print(f'[colab-data] {name} already present')
else:
    data.mkdir(parents=True, exist_ok=True)
    zip_path = Path('/content') / ({name!r} + '.zip')
    t0 = time.time()
    if not zip_path.is_file():
        subprocess.run(['curl', '-fsSL', '-o', str(zip_path), {url!r}], check=True)
    t1 = time.time()
    h = hashlib.sha256()
    with zip_path.open('rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    got = h.hexdigest()
    assert got == {expected_sha!r}, f'SHA256 mismatch for {name}: {{got}} != {expected_sha}'
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(data)
    t2 = time.time()
    print(f'[colab-data] {name} via release: {{zip_path.stat().st_size/1e6:.1f}} MB in {{t1-t0:.1f}}s, SHA256 OK, extracted in {{t2-t1:.1f}}s')
"""
    _ssh_run(session, f'python3 -c {shlex.quote(py)}')


def sync_local_dir(session: str, rel_dir: str, *, source_root: Path = REPO_ROOT) -> None:
    local_dir = (source_root / rel_dir).resolve()
    if not local_dir.is_dir():
        raise FileNotFoundError(f'Missing local dataset directory: {local_dir}')
    remote_dir = f'{REMOTE_ROOT}/{rel_dir.strip("/")}'
    _ssh_run(session, f'mkdir -p {shlex.quote(remote_dir)}')
    subprocess.run(
        ['rsync', '-az', '-e', _rsync_ssh_cmd(session), f'{local_dir}/', f'colab:{remote_dir}/'],
        check=True,
    )


def ensure_data(
    session: str,
    *,
    data_source: str = 'rclone',
    with_v2: bool = False,
    with_live: bool = False,
    data_root: Path = REPO_ROOT,
) -> None:
    if data_source == 'rclone':
        _ensure_remote_rclone(session)
        ensure_rclone_dataset(session, 'trader-data-v1')
        ensure_rclone_dataset(session, 'trader-benchmarks-v1')
        if with_v2:
            ensure_rclone_dataset(session, 'trader-data-v2')
    else:
        ensure_release_dataset(session, 'trader-data-v1')
        sync_local_dir(session, 'data/trader-benchmarks-v1', source_root=data_root)
        if with_v2:
            ensure_release_dataset(session, 'trader-data-v2')

    if with_live:
        sync_local_dir(session, 'data/trader-live', source_root=data_root)
        sync_local_dir(session, 'data/trader-benchmarks-live', source_root=data_root)


def validate_pull_path(raw: str, *, repo_root: Path = REPO_ROOT) -> Path:
    p = Path(raw)
    if p.is_absolute() or '..' in p.parts or not raw.strip():
        raise ValueError(f'Pull path must be a safe relative path inside the repo, got {raw!r}')
    top = p.parts[0]
    if any(top == bad or top.startswith('.env') for bad in FORBIDDEN_PULL_PREFIXES):
        raise ValueError(f'Refusing to pull restricted path {raw!r}')
    resolved = (repo_root / p).resolve()
    try:
        resolved.relative_to(repo_root.resolve())
    except ValueError as exc:
        raise ValueError(f'Pull path escapes repo root: {raw!r}') from exc
    return p


def pull_paths(session: str, paths: list[str], *, repo_root: Path = REPO_ROOT) -> None:
    _require_tool('rsync')
    for raw in paths:
        rel = validate_pull_path(raw, repo_root=repo_root)
        is_dir_hint = raw.endswith('/')
        local_target = repo_root / rel
        if is_dir_hint:
            local_target.mkdir(parents=True, exist_ok=True)
            src = f'colab:{REMOTE_ROOT}/{rel.as_posix()}/'
            dst = f'{local_target}/'
        else:
            local_target.parent.mkdir(parents=True, exist_ok=True)
            src = f'colab:{REMOTE_ROOT}/{rel.as_posix()}'
            dst = str(local_target)
        subprocess.run(
            [
                'rsync', '-az', '-e', _rsync_ssh_cmd(session),
                '--exclude', '__pycache__/', '--exclude', '*.pyc',
                src, dst,
            ],
            check=True,
        )


def push_results_to_gdrive(session: str, remote_rel_path: str, run_label: str) -> None:
    _ensure_remote_rclone(session)
    safe_label = run_label.strip('/').replace('..', '_')
    src = remote_rel_path if remote_rel_path.startswith('/') else f'{REMOTE_ROOT}/{remote_rel_path.lstrip("/")}'
    dst = f'{GDRIVE_RUNS_REMOTE}/{safe_label}'
    _ssh_run(session, f'rclone copy {shlex.quote(src)} {shlex.quote(dst)} && echo "[colab-rep] archived -> {dst}"')


def print_usage() -> None:
    subprocess.run(['colab', 'usage'], check=False)


def stop_session(session: str | None) -> None:
    _require_tool('colab')
    if session:
        subprocess.run(['colab', 'stop', '-s', session], check=False)
        return
    named = [s.name for s in list_active_sessions() if s.name != '?']
    if not named:
        print('[colab-rep] no active named sessions to stop', flush=True)
        return
    if len(named) == 1:
        subprocess.run(['colab', 'stop', '-s', named[0]], check=False)
        return
    raise RuntimeError(
        f'Multiple active sessions ({", ".join(named)}); pass `-s <name>` or `--all` to stop.'
    )


def cmd_up(args: argparse.Namespace) -> int:
    repo_root = resolve_repo_root(args.repo)
    active_session, created = _ensure_session(
        args.session,
        gpu=args.gpu,
        high_mem=not args.standard,
        high_mem_gpu=args.high_mem_gpu,
        alloc_timeout=args.alloc_timeout,
        allow_extra=args.allow_extra,
    )
    print(f"[colab-rep] session '{active_session}' {'created' if created else 'reused'} (repo={repo_root})", flush=True)
    sync_code(active_session, repo_root)
    ensure_data(
        active_session,
        data_source=args.data_source,
        with_v2=args.with_v2,
        with_live=args.with_live,
    )
    print_usage()
    print(f'[colab-rep] ready: {active_session} ({REMOTE_ROOT})', flush=True)
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    repo_root = resolve_repo_root(args.repo)
    active = list_active_sessions()
    target = args.session
    named = [s.name for s in active if s.name != '?']
    if target not in named and len(named) == 1:
        target = named[0]
        print(f"[colab-rep] reusing active session '{target}' for sync", flush=True)
    sync_code(target, repo_root)
    print(f'[colab-rep] synced code ({repo_root}) -> {target}:{REMOTE_ROOT}', flush=True)
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    repo_root = resolve_repo_root(args.repo)
    command = list(args.cmd)
    if command and command[0] == '--':
        command = command[1:]
    if not command:
        print('Usage: colab_rep.py run [OPTIONS] -- <command...>', file=sys.stderr)
        return 2

    active_session, created = _ensure_session(
        args.session,
        gpu=args.gpu,
        high_mem=not args.standard,
        high_mem_gpu=args.high_mem_gpu,
        alloc_timeout=args.alloc_timeout,
        allow_extra=args.allow_extra,
    )
    try:
        if created or not args.no_sync:
            sync_code(active_session, repo_root)
        if created or args.ensure_data:
            ensure_data(
                active_session,
                data_source=args.data_source,
                with_v2=args.with_v2,
                with_live=args.with_live,
            )

        env_parts = ['PYTHONUTF8=1']
        if args.sealed_holdout:
            env_parts.append('TRADER_SEALED_HOLDOUT=1')
        if args.single_blas:
            env_parts.extend(['OPENBLAS_NUM_THREADS=1', 'OMP_NUM_THREADS=1', 'MKL_NUM_THREADS=1'])
        remote_cmd = f'cd {shlex.quote(REMOTE_ROOT)} && env {" ".join(env_parts)} {shlex.join(command)}'
        print_usage()
        proc = _ssh_run(active_session, remote_cmd, check=False, timeout=args.timeout)
        if args.pull:
            pull_paths(active_session, args.pull, repo_root=repo_root)
        if args.push_gdrive and args.gdrive_label:
            push_results_to_gdrive(active_session, args.push_gdrive, args.gdrive_label)
        return proc.returncode
    finally:
        if args.stop:
            print(f"[colab-rep] stopping session '{active_session}' to save compute units...", flush=True)
            stop_session(active_session)
            print_usage()


def cmd_pull(args: argparse.Namespace) -> int:
    repo_root = resolve_repo_root(args.repo)
    active = list_active_sessions()
    target = args.session
    named = [s.name for s in active if s.name != '?']
    if target not in named and len(named) == 1:
        target = named[0]
        print(f"[colab-rep] reusing active session '{target}' for pull", flush=True)
    pull_paths(target, args.paths, repo_root=repo_root)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    _require_tool('colab')
    subprocess.run(['colab', 'usage'], check=False)
    subprocess.run(['colab', 'sessions'], check=False)
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    if args.all:
        for s in list_active_sessions():
            if s.name != '?':
                stop_session(s.name)
    else:
        stop_session(args.session)
    print_usage()
    return 0


def _add_common_provision_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument('-s', '--session', default=DEFAULT_SESSION)
    p.add_argument('--repo', default=None, help='Path to repo or Git worktree (default: main checkout)')
    p.add_argument('--gpu', choices=VALID_GPUS, default='none', help='GPU accelerator (default: none = High-RAM CPU)')
    p.add_argument('--standard', action='store_true', help='Use standard CPU instead of High-RAM CPU')
    p.add_argument('--high-mem-gpu', action='store_true', help='Pass --high-mem with --gpu (may 503 when scarce)')
    p.add_argument('--alloc-timeout', type=int, default=45, help='Per-accelerator allocation timeout in seconds')
    p.add_argument('--allow-extra', action='store_true',
                   help='Allow opening an additional VM even when another Colab session is already active')
    p.add_argument('--data-source', choices=('rclone', 'release'), default='rclone', help='Dataset staging source')
    p.add_argument('--with-v2', action='store_true', help='Also stage trader-data-v2')
    p.add_argument('--with-live', action='store_true', help='Also sync read-only copy of local live overlays')


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description='Run offline research & trader-replication compute on Google Colab.')
    sub = p.add_subparsers(dest='action', required=True)

    p_up = sub.add_parser('up', help='Reuse active matching Colab VM or provision one, sync code and stage datasets')
    _add_common_provision_flags(p_up)
    p_up.set_defaults(func=cmd_up)

    p_sync = sub.add_parser('sync', help='Incrementally sync local repo/worktree code to running Colab VM')
    p_sync.add_argument('-s', '--session', default=DEFAULT_SESSION)
    p_sync.add_argument('--repo', default=None)
    p_sync.set_defaults(func=cmd_sync)

    p_run = sub.add_parser('run', help='Run a command inside /content/opend-us-options on Colab')
    _add_common_provision_flags(p_run)
    p_run.add_argument('--no-sync', action='store_true', help='Skip incremental code sync if session already exists')
    p_run.add_argument('--ensure-data', action='store_true', help='Verify datasets even when reusing an existing session')
    p_run.add_argument('--single-blas', action='store_true', help='Pin BLAS threads to 1 (useful when multiprocessing)')
    p_run.add_argument('--no-sealed-holdout', dest='sealed_holdout', action='store_false',
                       help='Disable TRADER_SEALED_HOLDOUT=1 (enabled by default for safety)')
    p_run.add_argument('--timeout', type=int, default=None, help='Hard command timeout in seconds')
    p_run.add_argument('--pull', action='append', default=[], help='Relative path to pull back after run (repeatable)')
    p_run.add_argument('--push-gdrive', default=None, help='Remote path on Colab to archive via rclone to gdrive')
    p_run.add_argument('--gdrive-label', default=None, help='Subfolder name under gdrive:colab-autoresearch/')
    p_run.add_argument('--stop', action='store_true', help='Stop the Colab VM automatically after the command finishes')
    p_run.add_argument('cmd', nargs=argparse.REMAINDER, help='Command to run after --')
    p_run.set_defaults(func=cmd_run, sealed_holdout=True)

    p_pull = sub.add_parser('pull', help='Pull generated files or directories back from Colab to local repo/worktree')
    p_pull.add_argument('-s', '--session', default=DEFAULT_SESSION)
    p_pull.add_argument('--repo', default=None)
    p_pull.add_argument('paths', nargs='+', help='Relative paths inside repo (add trailing / for directories)')
    p_pull.set_defaults(func=cmd_pull)

    p_st = sub.add_parser('status', help='Show Colab compute-unit balance and active sessions')
    p_st.set_defaults(func=cmd_status)

    p_stop = sub.add_parser('stop', help='Stop a Colab session (defaults to the sole active session)')
    p_stop.add_argument('-s', '--session', default=None)
    p_stop.add_argument('--all', action='store_true', help='Stop every active named session')
    p_stop.set_defaults(func=cmd_stop)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == '__main__':
    raise SystemExit(main())
