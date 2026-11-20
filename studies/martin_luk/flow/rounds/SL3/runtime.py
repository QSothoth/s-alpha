"""Reuse the SL2 selection-prefix checks and single-task test runner."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from studies.martin_luk.flow.rounds.SL2 import runtime as sl2

ROOT = Path(__file__).resolve().parent
OUT = sl2.OUT.with_name('sl3')
WORK = OUT / 'work'
PREREG = ROOT / 'PREREG_CN.md'


def sl2_paths():
    return patch.multiple(sl2, OUT=OUT, WORK=WORK, PREREG=PREREG)


def require_limits():
    with sl2_paths():
        sl2.require_limits()


def main(stage):
    with sl2_paths():
        if stage == 'build':
            sl2.build()
        elif stage == 'fit':
            from .fit import fit
            fit()
        elif stage == 'round':
            loader = unittest.defaultTestLoader
            load = loader.loadTestsFromNames

            def with_sl3(names):
                return load([*names, f'{__package__}.test_sl3'])

            with patch.object(loader, 'loadTestsFromNames', with_sl3):
                sl2.verify(stage)
        else:
            sl2.verify(stage)


if __name__ == '__main__':
    main(*sys.argv[1:])
