"""Run repository suites without opening real full-period research data."""
import os
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[5]
DATA = ((ROOT / 'data').resolve(), Path('/opt/opend-us-options/data').resolve())
MARTIN = ROOT / 'studies/martin_luk'
LEGACY = ROOT / 'studies/trader_replication/reports/gap_review'
BLOCKED = {'strong_continue_ie14_long.json', 'strong_continue_ie4_frozen.json',
           'strong_continue_ie5_gate_explanations.json', 'standard_indicators_v1_1_dedup.json',
           'standard_indicators_v1_dedup.json'}
SUITES = {
    'custody': 'custody/tests',
    'watch': 'watch',
    'martin': 'studies/martin_luk/tests',
    'replication': 'studies/trader_replication/tests',
}


def excluded(path):
    suffix = path.suffix.lower()
    if suffix in ('.py', '.pyc', '.so'):
        return False
    if any(path.is_relative_to(folder) for folder in DATA):
        return True
    if path.is_relative_to(MARTIN):
        if path.is_relative_to(MARTIN/'notes') and suffix in ('.csv', '.npy', '.npz', '.gz'):
            return True
        if path.is_relative_to(MARTIN/'flow') and (
                'holdout' in str(path).lower() or path.name.startswith('2026.')):
            return True
    return path.is_relative_to(LEGACY) and (
        path.name in BLOCKED or any(part.endswith('_work') for part in path.relative_to(LEGACY).parts))


def guard(event, args):
    if event == 'open' and not isinstance(args[0], int):
        flags = args[2]
        if not flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            path = Path(os.fsdecode(args[0])).resolve()
            if excluded(path):
                raise unittest.SkipTest(f'selection-only guard excludes full-period data: {path}')


def main():
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    sys.addaudithook(guard)
    suite, = sys.argv[1:]
    loader = unittest.defaultTestLoader
    if suite == 'round':
        tests = loader.loadTestsFromNames([
            'studies.martin_luk.flow.rounds.PFH1.test_rules',
            'studies.martin_luk.flow.rounds.PF1.test_rules',
            'studies.martin_luk.flow.rounds.CY1.test_cutoff',
            'studies.martin_luk.flow.rounds.QO1.test_qo1',
        ])
    elif suite == 'watch-script':
        import runpy

        sys.argv[:] = [str(ROOT/'watch/test_watch.py')]
        runpy.run_path(sys.argv[0], run_name='__main__')
        return
    else:
        tests = loader.discover(str(ROOT / SUITES[suite]))
    result = unittest.TextTestRunner().run(tests)
    raise SystemExit(0 if result.wasSuccessful() else 1)


if __name__ == '__main__':
    main()
