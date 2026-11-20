"""Keep actual mixed-period files outside all repository regression suites."""
import os
from pathlib import Path
import sys
import unittest

from .guard import FULL_DATA, JOBS, MARTIN, MIXED_INPUTS, ROOT, SOURCE_SUFFIXES, WRITE_FLAGS

protected = {MARTIN/'flow/behaviour/2026.json', MARTIN/'flow/stage-profile-holdout.json',
             MARTIN/'notes/legs_frozen.json', MARTIN/'notes/trades.csv'}


def install_regression_guard():
    """Allow isolated fixtures and block actual market, mixed ledger and holdout inputs."""
    if os.environ.get('RFLOW_SELECTION_ONLY') != '1':
        raise RuntimeError('RFLOW_SELECTION_ONLY=1 is required')
    pid = int(os.environ.setdefault('RFLOW_LAB_REGRESSION_PID', str(os.getpid())))
    main = Path('/opt/opend-us-options')
    other = tuple(main / p.relative_to(ROOT) for p in MIXED_INPUTS)
    data_suffixes = {'.csv', '.gz', '.json', '.jsonl', '.npy', '.npz', '.pickle'}
    roots = ROOT, main, JOBS
    fixtures = set()

    def audit(event, args):
        if event == 'tempfile.mkdtemp':
            fixtures.add(Path(os.fsdecode(args[0])).resolve())
            return
        if event != 'open' or isinstance(args[0], int) or args[2] & WRITE_FLAGS:
            return
        path = Path(os.fsdecode(args[0])).resolve()
        if path.suffix in SOURCE_SUFFIXES or path.suffix not in data_suffixes:
            return
        if any(path.is_relative_to(folder) for folder in fixtures):
            return
        if (any(path.is_relative_to(p) for p in (*FULL_DATA, *MIXED_INPUTS, *other)) or
                any(path.is_relative_to(p) for p in roots) and (
                    path.name == 'trades.csv' or any('holdout' in p.lower() for p in path.parts)
                    or path.name.startswith('2026.'))):
            message = f'selection-only guard excludes real full-period input: {path}'
            if os.getpid() == pid:
                raise unittest.SkipTest(message)
            raise PermissionError(message)

    sys.addaudithook(audit)
