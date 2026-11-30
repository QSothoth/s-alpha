"""Bounded selection-period input restoration and test entry points."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from studies.martin_luk.flow.rounds.SL2 import runtime as sl2
from studies.martin_luk.flow.rounds.SL3 import fit as sl3

ROOT = Path(__file__).resolve().parent
OUT = sl2.OUT.with_name('dr1')
WORK = OUT / 'work'
PREREG = ROOT / 'PREREG_CN.md'
SCORES = WORK / 'scores-pooled'


def require_limits():
    with patch.multiple(sl2, OUT=OUT, WORK=WORK, PREREG=PREREG):
        sl2.require_limits()
    assert hasattr(sys.modules['sitecustomize'], 'protected')


def prepare():
    with patch.multiple(sl3.sl1, OUT=OUT, WORK=WORK, PREREG=PREREG, require_limits=require_limits):
        return sl3.sl1.prepared()


def main(stage):
    require_limits()
    if stage == 'fit':
        with patch.multiple(sl3, OUT=OUT, WORK=WORK, PREREG=PREREG, SCORES=SCORES,
                            require_limits=require_limits):
            sl3.fit()
    else:
        with patch.multiple(sl2, OUT=OUT, WORK=WORK, PREREG=PREREG):
            if stage == 'build':
                sl2.build()
                return
            if stage != 'round':
                sl2.verify(stage)
                return
            load = unittest.defaultTestLoader.loadTestsFromNames

            def with_dr1(names):
                return load([*names, f'{__package__}.test_dr1',
                             'studies.martin_luk.flow.rounds.RG1.test_rg1',
                             'studies.martin_luk.flow.rounds.E2E3.test_book'])

            with patch.object(unittest.defaultTestLoader, 'loadTestsFromNames', with_dr1):
                sl2.verify(stage)


if __name__ == '__main__':
    main(*sys.argv[1:])
