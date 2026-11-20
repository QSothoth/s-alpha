"""Run the existing selection-only validation suites under the FZ1 limits."""
import sys
from unittest.mock import patch

from studies.martin_luk.flow.rounds.WS1 import verify

from .run import require_limits


if __name__ == '__main__':
    with patch.object(verify, 'require_limits', require_limits):
        verify.verify(*sys.argv[1:])
