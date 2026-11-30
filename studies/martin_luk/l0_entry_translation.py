"""Level-0 per-trade check on Martin's 36 dated 2024-25 trades: does a close entry with the day-low stop (his
words) keep the winners that the open proxy with a fixed-percent stop lost on the entry day?  Same exits as MH1."""
import json, math, sys
import numpy as np
from studies import trader_data as TD

rows = json.load(open(sys.argv[2] if len(sys.argv) > 2 else '/root/replication-jobs/owner-l0/mh1/reconciliation.json'))['rows']
P = TD.load('us', mode='frozen', upto='2025-12-31')
days = [str(d) for d in P['days']]; codes = {str(c): j for j, c in enumerate(P['codes'])}
O, H, L, C = (np.asarray(P[k]) for k in ('open', 'high', 'low', 'close'))
assert days[-1] <= '2025-12-31'

def ema(x, n):
    out = np.full(len(x), np.nan); a = 2 / (n + 1); v = np.nan
    for i, y in enumerate(x):
        if not math.isfinite(y): out[i] = v; continue
        v = y if not math.isfinite(v) else a * y + (1 - a) * v; out[i] = v
    return out

def run(j, d0, entry, stop, side):
    """MH1 exits: 15% at 3R and 5R, first close through EMA9 -> next open; stop first (worst case)."""
    e9 = ema(C[:, j], 9); R = abs(entry - stop); pos = 1.0; pnl = 0.0; trims = [3, 5]
    for d in range(d0 + 1, len(days)):
        o, h, l, c = O[d, j], H[d, j], L[d, j], C[d, j]
        if not math.isfinite(c): continue
        hit = l <= stop if side > 0 else h >= stop
        if hit:
            px = min(o, stop) if side > 0 else max(o, stop)
            return pnl + pos * side * (px - entry) / R, days[d], 'stop'
        for t in list(trims):
            lvl = entry + side * t * R
            if (h >= lvl if side > 0 else l <= lvl):
                pnl += .15 * t; pos -= .15; trims.remove(t)
        if (c < e9[d] if side > 0 else c > e9[d]) and d + 1 < len(days):
            return pnl + pos * side * (O[d + 1, j] - entry) / R, days[d + 1], 'ema9'
    return pnl + pos * side * (C[-1, j] - entry) / R, days[-1], 'open_at_end'

def adr(j, d):
    w = slice(max(0, d - 20), d)
    return float(np.nanmean(H[w, j] / L[w, j] - 1))

out = []
for r in rows:
    if r.get('status') != 'ok' or r['side'] != 1 or r['code'] not in codes or r['entry'] not in days:
        continue
    j, d0 = codes[r['code']], days.index(r['entry'])
    c, lo = C[d0, j], L[d0, j]
    cap = min(.05, .5 * adr(j, d0)); width = (c - lo) / c
    res = {'id': r['id'], 'code': r['code'], 'entry': r['entry'], 'setup': r['setup'], 'his': r['his_outcome'],
           'his_r': r['his_r'], 'big': r['big_label'], 'A_r': r['simulated_r'], 'A_exit': r['simulated_exit'],
           'A_entry_day_stop': r['simulated_exit'] == r['entry']}
    for name, w in (('B', min(max(width, .01), cap)), ('C', max(width, .01))):
        stop = c * (1 - w)
        res[name + '_r'], res[name + '_exit'], res[name + '_why'] = run(j, d0, c, stop, 1)
        res[name + '_width'] = w
    out.append(res)
json.dump(out, open(sys.argv[1], 'w'), indent=1, default=float)
def agree(x, k): return sum((x[k] > 0) == (x['his'] == 'win') for x in out if x['his'] in ('win', 'loss'))
lab = [x for x in out if x['his'] in ('win', 'loss')]
print('long trades', len(out), 'labelled', len(lab))
for k in ('A_r', 'B_r', 'C_r'):
    big = [x for x in out if x['big']]
    print(k, 'agree', agree(out, k), '/', len(lab), ' sumR', round(sum(x[k] for x in out), 1),
          ' big kept(>=5R)', sum(x[k] >= 5 for x in big), '/', len(big), ' bigR', round(sum(x[k] for x in big), 1))
print('A entry-day stops', sum(x['A_entry_day_stop'] for x in out))
for x in out:
    if x['big'] or x['A_entry_day_stop']:
        print(x['id'], x['code'], x['entry'], x['his'], x['his_r'], 'A', round(x['A_r'], 1), 'B', round(x['B_r'], 1), x['B_why'], 'C', round(x['C_r'], 1), x['C_why'], 'Bw', round(x['B_width'], 3), 'Cw', round(x['C_width'], 3))
