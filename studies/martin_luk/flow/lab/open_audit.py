"""Log Python file reads for a selection-only job and its regression children."""

import atexit
import json
import os
from pathlib import Path
import runpy
import sys
from unittest import SkipTest

from .guard import JOBS, ROOT, SOURCE_SUFFIXES, WRITE_FLAGS, mixed_review

LOG_DIR = 'RFLOW_LAB_OPEN_LOG'
EXCLUDED_REPORTS = (ROOT / 'reports', Path('/opt/opend-us-options/reports'))


def install():
    directory = Path(os.environ[LOG_DIR]).resolve()
    if os.environ.get('RFLOW_SELECTION_ONLY') != '1':
        raise RuntimeError('Selection-only file audit requires RFLOW_SELECTION_ONLY=1')
    opened, denied, fixtures = set(), set(), set()
    stream = (directory / f'open-{os.getpid()}.json').open('w', encoding='utf-8')
    regression = os.environ.get('RFLOW_LAB_REGRESSION_PID') == str(os.getpid())

    def audit(event, args):
        if event == 'tempfile.mkdtemp':
            fixtures.add(Path(os.fsdecode(args[0])).resolve())
            return
        if (regression and event == 'subprocess.Popen'
                and 'studies.martin_luk.rflow_selection_seed' in args[1]):
            raise SkipTest('GT3 excludes the historical report input used by the selection seed subprocess')
        if event != 'open' or isinstance(args[0], int) or args[2] & WRITE_FLAGS:
            return
        path = Path(os.fsdecode(args[0])).resolve()
        if not path.is_file():
            return
        name = path.name.casefold()
        forbidden = (
            mixed_review(path)
            or path == JOBS / 'fz1/PACKAGE_CN.md'
            or any(path.is_relative_to(folder) for folder in EXCLUDED_REPORTS)
            or name in {'legs_frozen.json', 'trades.csv'}
            or 'overnight' in name
            or (path.suffix not in SOURCE_SUFFIXES and any('2026' in part for part in path.parts))
            or name.startswith('2026.') or name.startswith('2026-'))
        if forbidden and not any(path.is_relative_to(folder) for folder in fixtures):
            denied.add(str(path))
            error = SkipTest if regression else PermissionError
            raise error(f'Excluded from selection study: {path}')
        opened.add(str(path))

    def flush():
        # Regression workers can later restrict path-based writes to their own work directory.
        with stream:
            json.dump(dict(readable_paths=sorted(opened), denied_paths=sorted(denied)),
                      stream, ensure_ascii=False, indent=2)
            stream.write('\n')

    sys.addaudithook(audit)
    atexit.register(flush)


if __name__ == '__main__':
    install()
    sys.argv = sys.argv[1:]
    runpy.run_module(sys.argv[0], run_name='__main__', alter_sys=True)
