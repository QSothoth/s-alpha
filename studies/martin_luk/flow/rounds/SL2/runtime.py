"""Prepare the shared selection prefix once under the round's resource limits."""
import sys
from unittest.mock import patch
from pathlib import Path

from studies.martin_luk.flow.rounds.SL1 import build as sl1

ROOT = Path(__file__).resolve().parent
OUT = sl1.OUT.with_name('sl2')
WORK = OUT / 'work'
PREREG = ROOT / 'PREREG_CN.md'


def sl1_paths(module, **extra):
    return patch.multiple(module, OUT=OUT, WORK=WORK, PREREG=PREREG, **extra)


def require_limits():
    with sl1_paths(sl1):
        sl1.require_limits()


def build():
    require_limits()
    WORK.mkdir(exist_ok=True)
    original_panel = sl1.source.panel_inputs
    original_resources = sl1.source.pf0.dn.resources

    def checked_panel(directory, snap, pins):
        sl1.check_panel(directory, snap)
        return original_panel(directory, snap, pins)

    def resources(out):
        sl1.disk()
        original_resources(out)

    with (sl1_paths(sl1), sl1_paths(sl1.source, require_limits=require_limits, panel_inputs=checked_panel),
          patch.object(sl1.source.pf0.dn, 'resources', resources)):
        sl1.source.build(cold=False)


def verify(suite):
    from studies.martin_luk.flow.rounds.SL1 import verify as runner
    if suite == 'round':
        import unittest
        load = unittest.defaultTestLoader.loadTestsFromNames

        def with_sl2(names):
            return load([*names, f'{__package__}.test_sl2', 'studies.martin_luk.flow.rounds.KF1.test_kf1'])

        with (patch.object(unittest.defaultTestLoader, 'loadTestsFromNames', with_sl2),
              patch.object(runner, 'require_limits', require_limits)):
            runner.main(suite)
    else:
        with patch.object(runner, 'require_limits', require_limits):
            runner.main(suite)


if __name__ == '__main__':
    if sys.argv[1:] == ['build']:
        build()
    else:
        suite, = sys.argv[1:]
        verify(suite)
