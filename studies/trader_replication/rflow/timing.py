"""Run a reviewed execution-timing test inside the frozen-data worker boundary."""
from pathlib import Path
import sys
import unittest

from . import profile, worker


def main():
    directory, name, work = sys.argv[1:]
    directory, work = Path(directory), Path(work)
    cfg = profile.load(directory, selection_only=True)
    sys.dont_write_bytecode = True
    worker.install_guard(cfg, work, 'selection', directory)
    module = '.'.join(Path(name).with_suffix('').parts)
    suite = unittest.defaultTestLoader.loadTestsFromName(module)
    result = unittest.TextTestRunner().run(suite)
    if not result.testsRun or not result.wasSuccessful():
        raise SystemExit(1)


if __name__ == '__main__':
    main()
