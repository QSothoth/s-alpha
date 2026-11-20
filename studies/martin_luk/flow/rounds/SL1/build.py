"""Rebuild only the two PFH1 selection prefixes under the SL1 resource limits."""
import os
from pathlib import Path
import shutil
import sys
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.PFH1 import build as source

ROOT = Path(__file__).resolve().parent
OUT = source.OUT.with_name('sl1')
WORK = OUT / 'work'
PREREG = ROOT / 'PREREG_CN.md'


def disk():
    if shutil.disk_usage(OUT).free < 3 * 1024**3:
        raise RuntimeError('SL1 requires at least 3 GiB of free disk')


def require_limits():
    location = Path('/proc/self/cgroup').read_text().strip().split('::')[1]
    group = Path('/sys/fs/cgroup') / location.lstrip('/')
    quota, period = map(int, (group / 'cpu.max').read_text().split())
    assert quota * 5 == period * 4 and os.sched_getaffinity(0) == {1}
    assert int((group / 'memory.max').read_text()) <= 850 * 1024**2
    assert (group / 'memory.swap.max').read_text().strip() == '0'
    assert (group / 'pids.max').read_text().strip() == '1'
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    assert PREREG.read_bytes() == (OUT / PREREG.name).read_bytes()
    disk()


def check_panel(directory, snap):
    folder = Path(snap['panel'])
    assert folder.resolve().is_relative_to(directory.resolve())
    load = lambda name: np.load(folder / f'{name}.npy', mmap_mode='r', allow_pickle=False)
    days = load('days').tolist()
    assert days == snap['calendar'] and days[-1] == source.STOP
    n = len(load('codes'))
    for name in source.pf0.BARS.values():
        assert load(name).shape == (len(days), n)


if __name__ == '__main__':
    mode, = sys.argv[1:]
    assert mode in ('full', 'cold')
    require_limits()
    WORK.mkdir(exist_ok=True)
    original_resources = source.pf0.dn.resources
    original_panel = source.panel_inputs

    def resources(out):
        disk()
        original_resources(out)

    def checked_panel(directory, snap, pins):
        check_panel(directory, snap)
        return original_panel(directory, snap, pins)

    with (patch.multiple(source, OUT=OUT, WORK=WORK, PREREG=PREREG,
                         require_limits=require_limits, panel_inputs=checked_panel),
          patch.object(source.pf0.dn, 'resources', resources)):
        source.build(mode == 'cold')
