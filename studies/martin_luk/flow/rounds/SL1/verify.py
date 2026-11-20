"""Exercise the repo suites under the selection-period and single-task guards."""
from contextlib import ExitStack
import runpy
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

from studies.martin_luk.flow.rounds.PFH1 import regression

from .build import require_limits


def unavailable(*args, **kwargs):
    raise unittest.SkipTest('requires a subprocess or thread outside this single-task round')


def main(suite):
    require_limits()
    sys.addaudithook(regression.guard)
    with ExitStack() as stack:
        for target, name in ((subprocess, 'Popen'), (threading.Thread, 'start')):
            stack.enter_context(patch.object(target, name, unavailable))
        loader = unittest.defaultTestLoader
        if suite == 'round':
            tests = loader.loadTestsFromNames(
                [f'studies.martin_luk.flow.rounds.{name}' for name in
                 ('SL1.test_sl1', 'PFH1.test_rules', 'PF1.test_rules', 'CY1.test_cutoff', 'QO1.test_qo1')])
        elif suite == 'watch-script':
            sys.argv[:] = [str(regression.ROOT/'watch/test_watch.py')]
            runpy.run_path(sys.argv[0], run_name='__main__')
            return
        else:
            tests = loader.discover(str(regression.ROOT / regression.SUITES[suite]))
        result = unittest.TextTestRunner(verbosity=2).run(tests)
        raise SystemExit(0 if result.wasSuccessful() else 1)


if __name__ == '__main__':
    suite, = sys.argv[1:]
    main(suite)
