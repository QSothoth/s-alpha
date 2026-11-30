"""The replay child of test_replay: replay._child on the toy systems (python -m ... OUTPUT); with
TOY_DIE_AFTER_RESULT=1 it is killed right after writing its result."""
import os
import signal
import sys

from studies.trader_screens import replay
from studies.trader_screens.tests.test_replay import toy_board, toy_run

if __name__ == '__main__':
    replay._child(sys.argv[1], board=toy_board, run=toy_run)
    if os.environ.get('TOY_DIE_AFTER_RESULT') == '1':
        os.kill(os.getpid(), signal.SIGKILL)
