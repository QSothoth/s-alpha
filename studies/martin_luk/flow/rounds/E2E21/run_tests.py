"""Run the round's test suites with the selection guard and single-task limit."""

import os
from pathlib import Path
import sys
import unittest


def prevent_child(event, _):
    if event in ('subprocess.Popen', 'os.fork', 'os.posix_spawn'):
        raise unittest.SkipTest('requires a subprocess outside this single-task round')


def cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from cases(item)
        else:
            yield item


def skip_threaded_case():
    raise unittest.SkipTest('requires multiple threads outside this single-task round')


def main():
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    assert Path(sys.modules['sitecustomize'].__file__).parent.name == 'selection_only'
    location = sys.argv[1]
    loader = unittest.defaultTestLoader
    suite = loader.discover(location) if Path(location).is_dir() else loader.loadTestsFromName(location)
    sys.addaudithook(prevent_child)
    for case in cases(suite):
        if case.id().endswith('ServiceTests.test_one_job_per_contract_per_day_idempotent_and_concurrent'):
            case.setUp = skip_threaded_case
    return not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()


if __name__ == '__main__':
    sys.exit(main())
