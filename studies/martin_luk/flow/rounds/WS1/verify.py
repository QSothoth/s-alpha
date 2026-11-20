"""Run the round and repository suites under the selection-only audit hook."""
import sys
import unittest
from unittest.mock import patch

from studies.martin_luk.flow.rounds.SL2 import runtime

from .inputs import require_limits, resource_use


def verify(suite):
    loader = unittest.defaultTestLoader
    load = loader.loadTestsFromNames

    def include_ws1(names):
        return load([*names, 'studies.martin_luk.flow.rounds.SL3.test_sl3',
                     f'{__package__}.test_ws1'])

    with (patch.object(loader, 'loadTestsFromNames', include_ws1),
          patch.object(runtime, 'require_limits', require_limits)):
        try:
            runtime.verify(suite)
        finally:
            print('WS1 resources:', resource_use(), flush=True)


if __name__ == '__main__':
    verify(*sys.argv[1:])
