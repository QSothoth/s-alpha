"""Shared trader-screens board package.

Captures a SHA-256 snapshot of package `.py` sources on package import so `compare.code_digest()` detects
stale already-imported modules when disk sources change later in the same process.
"""
import hashlib as _hashlib
from pathlib import Path as _Path


def _snapshot_package_sources(pkg_dir: _Path) -> dict:
    snap = {}
    for p in sorted(pkg_dir.glob('*.py')):
        if p.is_file():
            r = p.resolve()
            snap[r] = _hashlib.sha256(r.read_bytes()).hexdigest()
    return snap


_IMPORT_SOURCE_SNAPSHOT = _snapshot_package_sources(_Path(__file__).resolve().parent)
