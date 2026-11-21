"""Run the fast tests in one audited process and the repository suites serially."""
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
from time import perf_counter
import unittest

from .guard import MARTIN, ROOT, install_guard, preflight_check

LAB = Path(__file__).resolve().parent
LAB_TESTS = ('studies.martin_luk.tests.test_lab', f'{__package__}.test_feedback_gate',
             f'{__package__}.test_breadth_gate', f'{__package__}.test_cooldown',
             f'{__package__}.test_regime_sizing', f'{__package__}.test_reentry')
SUITES = {
    'lab/round': None,
    'custody': 'custody/tests',
    'watch-script': 'watch/test_watch.py',
    'watch': 'watch',
    'martin': 'studies/martin_luk/tests',
    'replication': 'studies/trader_replication/tests',
}


def _round_tests():
    rounds = MARTIN / 'flow' / 'rounds'
    sys.path.insert(0, str(rounds / 'LK1'))
    return [*LAB_TESTS, *('.'.join(path.relative_to(ROOT).with_suffix('').parts)
                         for path in sorted(rounds.rglob('test_*.py')))]


def _record(result):
    return dict(tests=result.testsRun, failures=len(result.failures), errors=len(result.errors),
                skipped=len(result.skipped), expected_failures=len(result.expectedFailures),
                success=result.wasSuccessful())


def _save(path, data):
    path.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')


def _run_suite(name, path):
    if name == 'watch-script':
        # Preserve the script entry point and its argv, and capture its explicit exit.
        sys.argv[:] = [str(ROOT / SUITES[name])]
        try:
            runpy.run_path(sys.argv[0], run_name='__main__')
        except SystemExit as status:
            rc = int(status.code or 0)
        else:
            rc = 0
        _save(path, dict(success=rc == 0, script=True))
        return rc
    loader = unittest.defaultTestLoader
    suite = (loader.loadTestsFromNames(_round_tests()) if name == 'lab/round' else
             loader.discover(str(ROOT / SUITES[name])))
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    for case, message in result.skipped:
        print(f'Skip {case.id()} - {message}', flush=True)
    _save(path, _record(result))
    return int(not result.wasSuccessful())


def fast(out):
    from . import engine, verify_parity
    from studies.trader_replication import fast_indicators

    started = perf_counter()
    preflight_check(out, (out,))
    tempfile.tempdir = str(out)
    install_guard(out, (out,), ())
    loader = unittest.defaultTestLoader
    suite = loader.loadTestsFromNames(LAB_TESTS)
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    _save(out / 'test-fast.json', dict(_record(result), seconds=perf_counter()-started))
    return int(not result.wasSuccessful())


def full(out):
    started = perf_counter()
    preflight_check(out, (out,), require_cgroup=False)
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (LAB / 'selection_site', ROOT))),
               PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1', LC_ALL='C.UTF-8',
               OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1')
    env.pop('RFLOW_LAB_REGRESSION_PID', None)
    results = []
    for name in SUITES:
        tick = perf_counter()
        key = name.replace('/', '-')
        evidence = out / f'test-{key}.json'
        evidence.unlink(missing_ok=True)
        with (out / f'test-{key}.log').open('w', encoding='utf-8') as stream:
            run = subprocess.run([sys.executable, '-m', __name__, name, str(evidence)],
                                 cwd=ROOT, env=env, stdout=stream, stderr=subprocess.STDOUT, check=False)
        record = json.loads(evidence.read_text()) if evidence.exists() else dict(success=False)
        record.update(name=name, exit_code=run.returncode, seconds=perf_counter()-tick)
        results.append(record)
        print(f'{name} exit={run.returncode} after {record["seconds"]:.3f}s', flush=True)
    _save(out / 'test-full.json', dict(suites=results, seconds=perf_counter()-started))
    return int(not all(r['exit_code'] == 0 and r['success'] for r in results))


def test(out, tier):
    return fast(out) if tier == 'fast' else full(out)


if __name__ == '__main__':
    if 'sitecustomize' not in sys.modules or os.environ.get('RFLOW_LAB_REGRESSION_PID') != str(os.getpid()):
        raise RuntimeError('The selection regression startup guard is required')
    raise SystemExit(_run_suite(sys.argv[1], Path(sys.argv[2])))
