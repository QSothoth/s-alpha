"""Shared pure-stock trader replication package.

Captures a SHA-256 snapshot of package `.py` sources on package import (before any submodule executes) so
`compare.code_digest()` can detect if a submodule was imported before a later on-disk source edit.
"""
import hashlib as _hashlib
from pathlib import Path as _Path


def _snapshot_package_sources(pkg_dir: _Path) -> dict:
    snap = {}
    for folder in (pkg_dir, pkg_dir / 'contract'):
        if folder.is_dir():
            for p in sorted(folder.glob('*.py')):
                if p.is_file():
                    r = p.resolve()
                    snap[r] = _hashlib.sha256(r.read_bytes()).hexdigest()
    return snap


_IMPORT_SOURCE_SNAPSHOT = _snapshot_package_sources(_Path(__file__).resolve().parent)
