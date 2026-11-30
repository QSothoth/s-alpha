"""Read-only per-segment observation of Martin's 2024-2025 names on real daily bars.

Prints one block per segment plus cross-section ranks; no strategy, no writes
outside stdout. Run with the project .venv python.
"""
import json
import math
import os
from pathlib import Path

for n in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS'):
    os.environ[n] = '1'
import numpy as np

HERE = Path(__file__).resolve().parent
FLOW = HERE.parent
PANEL = FLOW/'cache/inputs/928972f258a80744285fe4b22375f0bc40711c56097a8dd3dab4b9fe48306f75/selection-panel'

p = {n: np.load(PANEL/(n+'.npy'), mmap_mode='r', allow_pickle=False)
     for n in ('days', 'codes', 'open', 'high', 'low', 'close', 'turnover')}
days = [str(d) for d in p['days']]
codes = [str(c) for c in p['codes']]
di = {d: i for i, d in enumerate(days)}
ci = {c: j for j, c in enumerate(codes)}
overview = json.load(open(FLOW/'overview-account-v5.json'))
assert len(overview['segments']) == 28


def col(name, j):
    return np.asarray(p[name][:, j], float)


def ema(x, span):
    out = np.full_like(x, np.nan)
    prev = np.nan
    a = 2/(span+1)
    for i, v in enumerate(x):
        if not math.isnan(v):
            prev = v if math.isnan(prev) else a*v+(1-a)*prev
        out[i] = prev
    return out


def roll_mean(x, w):
    out = np.full_like(x, np.nan)
    s = np.nancumsum(np.nan_to_num(x))
    out[w-1:] = (s[w-1:]-np.concatenate(([0.0], s[:-w])))/w
    return out


def pct(x):
    return f'{x*100:.0f}%' if math.isfinite(x) else 'na'


def cross_rank(d, j, pool, score):
    """Rank (1=best) of stock j on day d among pool by score array (day d row)."""
    s = score[pool]
    mine = score[j]
    if not math.isfinite(mine):
        return None, int(pool.sum())
    return int(np.nansum(s > mine))+1, int(pool.sum())


rows_out = []
for seg in overview['segments']:
    code, a, b = seg['key'].split(':')
    j = ci[code]
    f, k = di[a], di[b]
    c, h, l, o, t = (col(n, j) for n in ('close', 'high', 'low', 'open', 'turnover'))
    adr = roll_mean(h/l-1, 20)
    to20 = roll_mean(t, 20)
    e9, e21 = ema(c, 9), ema(c, 21)

    pre = f-1  # the night before his anchor day
    base = c[pre]
    peak = c[k]
    gain = peak/base-1
    # pre-entry context
    lo250 = np.nanmin(c[max(0, pre-250):pre+1])
    hi250 = np.nanmax(c[max(0, pre-250):pre+1])
    run20 = c[pre]/c[pre-20]-1 if pre >= 20 else np.nan
    run60 = c[pre]/c[pre-60]-1 if pre >= 60 else np.nan
    # days since 250d low
    win = c[max(0, pre-250):pre+1]
    dsl = len(win)-1-int(np.nanargmin(win))
    # entry day character
    gap = o[f]/c[pre]-1
    dayc = c[f]/c[pre]-1
    closepos = (c[f]-l[f])/(h[f]-l[f]) if h[f] > l[f] else np.nan
    rvol = t[f]/to20[pre] if to20[pre] > 0 else np.nan
    brk_prevhigh = c[f] > h[pre]
    hi20 = np.nanmax(h[max(0, f-20):f])
    brk20 = c[f] > hi20
    brk250 = c[f] > hi250
    # segment path f..k
    seg_c, seg_l, seg_h = c[f:k+1], l[f:k+1], h[f:k+1]
    runmax = np.maximum.accumulate(seg_c)
    dd_close = float(np.nanmin(seg_c/runmax-1)) if len(seg_c) > 1 else 0.0
    dd_low = float(np.nanmin(seg_l/runmax-1)) if len(seg_c) > 1 else 0.0
    rets = seg_c[1:]/seg_c[:-1]-1
    big_up = int((rets >= .10).sum())
    big_dn = int((rets <= -.07).sum())
    below9 = int((seg_c < e9[f:k+1]).sum())
    below21 = int((seg_c < e21[f:k+1]).sum())
    # first close below e9: how much of the log-gain was banked by then
    lg = math.log(peak/base)
    first9 = None
    for i in range(1, len(seg_c)):
        if seg_c[i] < e9[f+i]:
            first9 = (i, math.log(seg_c[i]/base)/lg if lg else np.nan)
            break
    # best 3 days' share of log gain
    lrets = np.log(seg_c[1:]/seg_c[:-1])
    top3 = float(np.sort(lrets)[-3:].sum()/lg) if lg > 0 and len(lrets) >= 3 else np.nan
    # post-peak
    post5 = c[min(k+5, len(c)-1)]/peak-1
    post10 = c[min(k+10, len(c)-1)]/peak-1
    # cross-section visibility the night before (pool = his stated pool)
    row_c_pre = np.asarray(p['close'][pre], float)
    row_c_pre20 = np.asarray(p['close'][pre-20], float)
    row_h = np.asarray(p['high'], float)[max(0, pre-19):pre+1]
    row_l = np.asarray(p['low'], float)[max(0, pre-19):pre+1]
    row_t = np.asarray(p['turnover'], float)[max(0, pre-19):pre+1]
    with np.errstate(all='ignore'):
        adr_x = np.nanmean(row_h/row_l-1, axis=0)
        to_x = np.nanmean(row_t, axis=0)
        g20_x = row_c_pre/row_c_pre20-1
    pool = (adr_x >= .05) & (to_x >= 1e8)
    r_g20, npool = cross_rank(pre, j, pool, g20_x)
    in_pool = bool(pool[j])
    # entry-day rank among same-day pool triggers by day gain
    row_cf = np.asarray(p['close'][f], float)
    row_hpre = np.asarray(p['high'][pre], float)
    day_x = row_cf/row_c_pre-1
    trig = pool & (row_cf > row_hpre)
    r_day, ntrig = cross_rank(f, j, trig, day_x) if trig[j] else (None, int(trig.sum()))

    rows_out.append(dict(
        code=code.replace('US.', ''), a=a, b=b, dur=k-f, gain=gain,
        price=base, run20=run20, run60=run60, off_low=base/lo250-1, off_hi=base/hi250-1,
        dsl=dsl, adr=adr[pre], to20=to20[pre]/1e6,
        gap=gap, dayc=dayc, closepos=closepos, rvol=rvol,
        brk=('250d' if brk250 else '20d' if brk20 else 'pH' if brk_prevhigh else 'no'),
        dd_c=dd_close, dd_l=dd_low, big_up=big_up, big_dn=big_dn,
        below9=below9, below21=below21, first9=first9, top3=top3,
        post5=post5, post10=post10, in_pool=in_pool, r_g20=r_g20, npool=npool,
        r_day=r_day, ntrig=ntrig))

hdr = ('code anchor peak dur gain | pre: p$ run20 run60 offLow offHi dSinceLo adr to20M | '
       'day: gap chg cpos rvol brk rankDay/trig | path: ddC ddL up10 dn7 b9 b21 first9(frac) top3 | post5 post10 | pool rank20')
print(hdr)
for r in rows_out:
    f9 = f'{r["first9"][0]}d@{r["first9"][1]*100:.0f}%' if r['first9'] else '-'
    print(f'{r["code"]:5s} {r["a"]} {r["b"]} {r["dur"]:3d} {r["gain"]*100:5.0f}% | '
          f'{r["price"]:7.2f} {pct(r["run20"]):>5} {pct(r["run60"]):>5} {pct(r["off_low"]):>6} {pct(r["off_hi"]):>5} '
          f'{r["dsl"]:3d} {pct(r["adr"]):>4} {r["to20"]:6.0f} | '
          f'{pct(r["gap"]):>4} {pct(r["dayc"]):>5} {r["closepos"]:.2f} {r["rvol"]:4.1f} {r["brk"]:>4} '
          f'{str(r["r_day"]):>4}/{r["ntrig"]:<3} | '
          f'{pct(r["dd_c"]):>5} {pct(r["dd_l"]):>5} {r["big_up"]:2d} {r["big_dn"]:2d} {r["below9"]:2d} {r["below21"]:2d} {f9:>9} {pct(r["top3"]) if r["top3"]==r["top3"] else "na":>5} | '
          f'{pct(r["post5"]):>5} {pct(r["post10"]):>5} | '
          f'{"Y" if r["in_pool"] else "N"} {str(r["r_g20"])}/{r["npool"]}')
