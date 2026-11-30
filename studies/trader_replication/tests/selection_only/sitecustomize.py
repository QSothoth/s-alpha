"""Keep the test runner from reading full-period research inputs."""
import os
from pathlib import Path
import sys

os.environ.setdefault('RFLOW_SELECTION_TEST_ROOT_PID', str(os.getpid()))
ROOT = Path(__file__).resolve().parents[4]
FLOW = ROOT/'studies/martin_luk/flow'
protected = {
    FLOW/'behaviour/2026.json',
    FLOW/'stage-profile-holdout.json',
    ROOT/'studies/martin_luk/notes/legs_frozen.json',
    ROOT/'studies/martin_luk/notes/trades.csv',
}
full_data = (
    ROOT/'studies/martin_luk/reports/p3_work/market',
    ROOT/'studies/martin_luk/reports/u1_work/panel',
    ROOT/'studies/martin_luk/reports/p4_work/a1/master',
    ROOT/'studies/martin_luk/workflow/frozen/merge',
    ROOT/'studies/trader_replication/reports/gap_review',
)


def blocked(path):
    if os.getpid() != int(os.environ['RFLOW_SELECTION_TEST_ROOT_PID']):
        raise PermissionError('selection-only test guard: '+str(path))
    from unittest import SkipTest
    raise SkipTest('selection-only guard excludes full-period data: '+str(path))


def guard(event, args):
    if event != 'open' or not args or isinstance(args[0], int):
        return
    try:
        path = Path(os.fsdecode(args[0])).resolve()
    except (TypeError, ValueError, OSError):
        return
    if path in protected or any(path.is_relative_to(folder) and path.suffix in ('.json', '.npy', '.npz', '.csv', '.gz')
                                for folder in full_data):
        blocked(path)
    if path.is_relative_to(FLOW) and ('holdout' in path.name.lower() or
                                      any('holdout' in part.lower() for part in path.parts)):
        blocked(path)


sys.addaudithook(guard)
