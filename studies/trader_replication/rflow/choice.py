"""Select from selection-period results inside the read-only worker boundary."""
from pathlib import Path
import sys

from . import profile, runner, worker
from .adopt import ROOT


def main():
    directory, request_path, output = map(Path, sys.argv[1:])
    request = profile.read(request_path)
    worker.install_guard(request['cfg'], output.parent, 'selection', directory, [ROOT/'data'])
    candidates = request['candidates']
    selected = runner.choose(request['plan'], candidates, request['cfg'],
                             require_g1=request['require_g1'], proofs=request['proofs'])
    profile.write(output, {'selected': selected,
                           'decisions': {name: row['decision'] for name, row in candidates.items()}}, compact=True)


if __name__ == '__main__':
    main()
