"""Score the frozen PF1 and S-a recipes from the verified selection cache."""
import resource
from pathlib import Path
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.AD1.prepare import OUT as AD1_OUT
from studies.martin_luk.flow.rounds.SL3 import fit as sl3
from studies.martin_luk.flow.rounds.SL3.replay import ea
from studies.martin_luk.flow.rounds.SL4 import cache
from studies.martin_luk.flow.rounds.SL1 import build

ROOT = Path(__file__).resolve().parent
OUT = cache.OUT.with_name('ws1')
WORK = OUT / 'work'
PREREG = ROOT / 'PREREG_CN.md'
FIT = OUT.with_name('sl3') / 'fit.json'
CACHE = cache.CACHE
MODEL = {'L2.8': sl3.BASE, 'L1': sl3.SA}
sl1, PFH, Q = sl3.sl1, sl3.PFH, sl3.Q


def round_paths(module, **extra):
    return patch.multiple(module, OUT=OUT, WORK=WORK, PREREG=PREREG, **extra)


def require_limits():
    with round_paths(build):
        build.require_limits()
    pinned, name = (OUT / 'prereg.sha256').read_text().split()
    assert name == str(OUT / PREREG.name)
    assert cache.sha(PREREG) == pinned


def resource_use():
    group = Path('/sys/fs/cgroup') / Path(
        Path('/proc/self/cgroup').read_text().strip().split('::')[1]).relative_to('/')
    return dict(rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
                cgroup_peak_mib=int((group / 'memory.peak').read_text()) / 1024**2,
                **{key: (group / key).read_text().strip() for key in
                   ('cpu.max', 'cpuset.cpus.effective', 'memory.max', 'memory.swap.max', 'pids.max')})


def prepare():
    with round_paths(sl1, require_limits=require_limits):
        return sl1.prepared()


def score():
    require_limits()
    manifest = cache.validate(checksum=True)
    print('Shared cache verified:', manifest['max_date'], manifest['sha256'], flush=True)
    WORK.mkdir(exist_ok=True)
    directory, _ = PFH.selected_input()
    guard = Q.guard

    def allow_cache(directory, extra_arrays=()):
        guard(directory, (*extra_arrays, CACHE.resolve()))

    with patch.object(Q, 'guard', allow_cache):
        prepared = prepare()
    context, turnover = prepared[0], prepared[2]['turnover']
    del prepared
    Q.guard(directory, (WORK.resolve(), CACHE.resolve(), (AD1_OUT / 'logits.npy').resolve()))
    with patch.object(PFH, 'WORK', CACHE.parent):
        full = PFH.Features(CACHE.name)
    history = cache.read_json(FIT)
    assert full.dates == context['days'] and full.codes == list(context['codes'])
    assert full.dates[-1] == manifest['max_date']
    assert context['pins'] == history['pins'] == full.meta['pins']
    assert context['ledger_sha'] == history['ledger_sha'] == full.meta['ledger_sha256']
    for key in ('prefixes', 'index_hashes'):
        assert history[key] == full.meta[key]
    assert history['training'] == list(sl1.YEARS)
    targets = PFH.pooled_targets(context['snap']['legs'], context['rows'], full)
    with round_paths(sl1):
        records = {model: sl1.run_arm(model, full, full, targets, sl1.YEARS, turnover,
                                      history['arms'][model], WORK)
                   for model in MODEL.values()}
    assert records == history['arms']
    removed = set(records[sl3.BASE]['columns']) - set(records[sl3.SA]['columns'])
    assert len(removed) == 14 and removed == set(PFH.FAMILIES['volatility'])
    # PF1 must reproduce the original scores day by day, including missing values.
    original = ea.Preferences(context)
    scores = np.load(WORK / f'{sl3.BASE}.npy', mmap_mode='r', allow_pickle=False)
    for d in full.sessions:
        np.testing.assert_array_equal(scores[d], original.values[0, d])
    cache.write_json(OUT / 'inputs.json', dict(
        cache=manifest, cache_manifest_sha256=cache.sha(CACHE / 'MANIFEST.json'),
        fit_sha256=cache.sha(FIT), pins=history['pins'], index_hashes=history['index_hashes'],
        ledger_sha=history['ledger_sha'], removed=sorted(removed), resources=resource_use(),
        grids={model: cache.sha(WORK / f'{model}.npy') for model in MODEL.values()}))


if __name__ == '__main__':
    score()
