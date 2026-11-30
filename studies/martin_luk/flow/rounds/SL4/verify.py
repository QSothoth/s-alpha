"""Run SL4 and the reused repo suites with SL2's selection-only audit hook."""
import sys
import unittest
from unittest.mock import patch

from studies.martin_luk.flow.rounds.SL2 import runtime

from .cache import require_limits


def verify(suite):
    loader = unittest.defaultTestLoader
    load = loader.loadTestsFromNames

    def include_sl4(names):
        return load([*names, f'{__package__}.test_sl4'])

    with (patch.object(loader, 'loadTestsFromNames', include_sl4),
          patch.object(runtime, 'require_limits', require_limits)):
        runtime.verify(suite)


if __name__ == '__main__':
    verify(*sys.argv[1:])
