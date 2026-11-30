"""Third read-only pass: size of a standing 'proven mover roster' at each anchor,
and whether his names are on it. Roster = in his stated pool (ADR>=5%, to20>=$100M
as of the eve) AND best 60d rolling gain >=150% ending 10..400 sessions before the eve."""
import json
import os
from pathlib import Path

for n in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS'):
    os.environ[n] = '1'
import numpy as np

HERE = Path(__file__).resolve().parent
FLOW = HERE.parent
PANEL = FLOW/'cache/inputs/928972f258a80744285fe4b22375f0bc40711c56097a8dd3dab4b9fe48306f75/selection-panel'

p = {n: np.load(PANEL/(n+'.npy'), mmap_mode='r', allow_pickle=False)
     for n in ('days', 'codes', 'close', 'high', 'low', 'turnover')}
days = [str(d) for d in p['days']]
codes = [str(c) for c in p['codes']]
di = {d: i for i, d in enumerate(days)}
overview = json.load(open(FLOW/'overview-account-v5.json'))

D, J = p['close'].shape
# best 60d rolling gain ending at each day, per stock (blocked)
wave = np.full((D, J), np.nan, np.float32)
for j0 in range(0, J, 256):
    sl = slice(j0, j0+256)
    c = np.asarray(p['close'][:, sl], float)
    rmin = np.full_like(c, np.inf)
    for s in range(1, 61):
        shifted = np.full_like(c, np.inf)
        shifted[s:] = np.nan_to_num(c[:-s], nan=np.inf)
        rmin = np.minimum(rmin, shifted)
    with np.errstate(all='ignore'):
        wave[:, sl] = (c/rmin-1).astype(np.float32)

anchors = sorted({seg['key'].split(':')[1] for seg in overview['segments']})
by_anchor = {}
for seg in overview['segments']:
    code, a, b = seg['key'].split(':')
    by_anchor.setdefault(a, []).append(code.replace('US.', ''))

print('anchor | pool size | roster size (prior wave>=150%, ended 10..400d before) | his names that day: on roster?')
for a in anchors:
    f = di[a]
    pre = f-1
    h = np.asarray(p['high'][max(0, pre-19):pre+1], float)
    l = np.asarray(p['low'][max(0, pre-19):pre+1], float)
    t = np.asarray(p['turnover'][max(0, pre-19):pre+1], float)
    with np.errstate(all='ignore'):
        adr = np.nanmean(h/l-1, axis=0)
        to20 = np.nanmean(t, axis=0)
    pool = (adr >= .05) & (to20 >= 1e8)
    past = wave[max(0, pre-400):max(1, pre-10)]
    with np.errstate(all='ignore'):
        proven = np.nanmax(past, axis=0) >= 1.5
    roster = pool & proven
    names = by_anchor[a]
    flags = []
    for nm in names:
        jj = codes.index('US.'+nm)
        flags.append(f'{nm}:{"ROSTER" if roster[jj] else ("pool" if pool[jj] else ("proven" if proven[jj] else "none"))}')
    print(f'{a} | pool {int(pool.sum()):3d} | roster {int(roster.sum()):3d} | {", ".join(flags)}')

# overall: union roster across 2024-2025 month-ends, stability
ends = [d for i, d in enumerate(days) if d[:4] in ('2024', '2025') and (i+1 == len(days) or days[i+1][:7] != d[:7])]
sizes = []
for d in ends:
    f = di[d]
    h = np.asarray(p['high'][max(0, f-19):f+1], float)
    l = np.asarray(p['low'][max(0, f-19):f+1], float)
    t = np.asarray(p['turnover'][max(0, f-19):f+1], float)
    with np.errstate(all='ignore'):
        adr = np.nanmean(h/l-1, axis=0)
        to20 = np.nanmean(t, axis=0)
        proven = np.nanmax(wave[max(0, f-400):max(1, f-10)], axis=0) >= 1.5
    sizes.append(int(((adr >= .05) & (to20 >= 1e8) & proven).sum()))
print('\nmonth-end roster sizes 2024-2025: min/median/max =',
      min(sizes), int(np.median(sizes)), max(sizes))
