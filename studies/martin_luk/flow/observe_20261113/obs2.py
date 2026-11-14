"""Second read-only pass: prior-wave history per name, QQQ context at anchors,
and leg-start shape (was the anchor near a pullback low / base end)."""
import csv
import json
import math
import os
from pathlib import Path

for n in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS'):
    os.environ[n] = '1'
import numpy as np

HERE = Path(__file__).resolve().parent
FLOW = HERE.parent
ROOT = FLOW.parents[2]
PANEL = FLOW/'cache/inputs/928972f258a80744285fe4b22375f0bc40711c56097a8dd3dab4b9fe48306f75/selection-panel'

p = {n: np.load(PANEL/(n+'.npy'), mmap_mode='r', allow_pickle=False)
     for n in ('days', 'codes', 'close', 'high', 'low')}
days = [str(d) for d in p['days']]
codes = [str(c) for c in p['codes']]
di = {d: i for i, d in enumerate(days)}
ci = {c: j for j, c in enumerate(codes)}
overview = json.load(open(FLOW/'overview-account-v5.json'))

qqq = {}
with open(ROOT/'data/martin-luk-benchmarks-v1/US.QQQ.csv', encoding='utf-8') as s:
    for row in csv.DictReader(s):
        qqq[row['time_key'][:10]] = float(row['close'])
q = np.array([qqq.get(d, np.nan) for d in days], float)

print('seg | prior wave (best 60d gain ending >30d before anchor, when) | QQQ: 20d ret, off 100d high at anchor | leg low vs anchor close (within first 10d)')
for seg in overview['segments']:
    code, a, b = seg['key'].split(':')
    j = ci[code]
    f, k = di[a], di[b]
    c = np.asarray(p['close'][:, j], float)
    # prior wave: best 60d rolling gain that ENDS at least 30 sessions before anchor
    best, when = 0.0, ''
    for e in range(60, f-30):
        g = c[e]/np.nanmin(c[e-60:e])-1 if np.isfinite(c[e]) else np.nan
        if math.isfinite(g) and g > best:
            best, when = g, days[e]
    # QQQ context
    q20 = q[f]/q[f-20]-1
    qhi = q[f]/np.nanmax(q[max(0, f-100):f+1])-1
    # shakeout after anchor: lowest low in first 10 sessions vs anchor-eve close
    base = c[f-1]
    lows = np.asarray(p['low'][f:min(f+10, k+1), j], float)
    dip = float(np.nanmin(lows)/base-1) if len(lows) else np.nan
    print(f'{code.replace("US.",""):5s} {a} | prior60d {best*100:5.0f}% @ {when or "-":10s} | '
          f'QQQ {q20*100:+5.1f}% {qhi*100:+5.1f}% | first10d dip {dip*100:5.1f}%')
