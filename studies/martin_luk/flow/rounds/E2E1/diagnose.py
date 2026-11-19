"""Recalculate public anchors and actual G1 fills on the frozen selection panel."""
from math import isfinite
from pathlib import Path
from statistics import fmean

import numpy as np

from studies.martin_luk.flow.rounds.KN4.diagnose import Q, frozen_context
from studies.martin_luk.flow.rounds.LK1.likeness import read_rows
from studies.martin_luk.flow.rounds.DN1.run import write_row
from studies.trader_replication import standard_indicators as si

OUT = Path('/root/replication-jobs/e2e1')
BASE = OUT.with_name('ts1')
PERIOD = ('2024-01-02', '2025-12-31')


def load():
    context, stages = frozen_context()
    Q.OUT = OUT
    assert context['days'][-1] == PERIOD[-1]
    assert len(context['snap']['legs']) == 28
    panel = dict(context['A'])
    for name in ('volume', 'turnover'):
        panel[name] = np.load(Path(context['snap']['panel']) / f'{name}.npy', mmap_mode='r',
                              allow_pickle=False)[:len(context['days'])]
        assert panel[name].shape == panel['close'].shape
    return context, stages, panel


def finite(value):
    return float(value) if isfinite(value) else None


def rank(panel, d, j, n):
    if d < n:
        return None
    with np.errstate(invalid='ignore', divide='ignore'):
        values = panel['close'][d] / panel['close'][d-n] - 1
    value = values[j]
    return float(np.mean(values[np.isfinite(values)] <= value)) if isfinite(value) else None


def anatomy(panel, d, j):
    o, h, l, c, v, t = (panel[key][:, j] for key in ('open', 'high', 'low', 'close', 'volume', 'turnover'))
    p = d - 1
    adr = np.mean(h[p-19:p+1].astype(float) / l[p-19:p+1] - 1)
    e9, e21 = (si.ema(c[:d].astype(float), n)[p] for n in (9, 21))
    return dict(ce9=finite(c[p]/e9-1), ce21=finite(c[p]/e21-1), adr=finite(adr),
                ce9_adr=finite((c[p]/e9-1)/adr), r20=finite(c[p]/c[p-20]-1),
                rank60=rank(panel, p, j, 60), rank126=rank(panel, p, j, 126),
                turnover20=finite(np.mean(t[p-19:p+1])),
                volume_ratio=finite(v[p]/np.mean(v[p-20:p])),
                range_adr=finite((float(h[p])/l[p]-1)/adr),
                pdh=bool(h[d] > h[p]), cloc=finite((c[d]-l[d])/(h[d]-l[d])) if h[d] > l[d] else None,
                low_stop=finite(1-l[d]/c[d]), close=finite(c[d]), gap=finite(o[d]/c[p]-1))


def isolated(panel, d, j, n, *, require_cross=False):
    o, low, close = (panel[name][:, j] for name in ('open', 'low', 'close'))
    ema = si.ema(close.astype(float), n)
    armed = close[d] >= ema[d] or not require_cross
    for k in range(d+1, len(close)):
        if not np.isfinite(close[k]) or close[k] <= 0:
            continue
        price = close[k]
        reason = 'Low' if price < low[d] else f'EMA{n}' if armed and price < ema[k] else None
        if reason:
            later = np.flatnonzero(np.isfinite(o[k+1:]) & (o[k+1:] > 0))
            if later.size:
                fill = k + 1 + int(later[0])
                return dict(signal=k, fill=fill, reason=reason, ret=float(o[fill]/close[d]-1),
                            at_signal=float(close[k]/close[d]-1))
            break
        armed |= price >= ema[k]
    return dict(signal=None, fill=None, reason='censored', ret=None, at_signal=None)


def quantiles(rows, key):
    values = [r[key] for r in rows if r[key] is not None]
    return [float(x) for x in np.quantile(values, [.1, .25, .5, .75, .9])] if values else None


def main():
    context, _, panel = load()
    people = []
    for segment in context['snap']['legs']:
        d, j = segment['first'], context['ci'][segment['code']]
        people.append(dict(key=segment['key'], day=context['days'][d], code=segment['code'],
                           precision=segment['precision'], **anatomy(panel, d, j),
                           exits={str(n): isolated(panel, d, j, n) for n in (9, 21)},
                           armed={str(n): isolated(panel, d, j, n, require_cross=True) for n in (9, 21)}))
    identity = ('G1', 'full', 'L2.8', 0)
    ledger = next(r for r in read_rows(BASE/'ledgers.jsonl.gz')
                  if tuple(r[k] for k in ('arm', 'pool', 'leverage', 'seed')) == identity)
    account = next(r for r in read_rows(BASE/'accounts.jsonl')
                   if tuple(r[k] for k in ('arm', 'pool', 'leverage', 'seed')) == identity)
    assert Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == account['ledger_sha256']
    g1 = []
    for trade in ledger['trades']:
        if trade['side'] != 1:
            continue
        d, j = context['di'][trade['entry']], context['ci'][trade['code']]
        g1.append(dict(day=trade['entry'], code=trade['code'], kind=trade['kind'], **anatomy(panel, d, j),
                       actual_stop=float(trade['risk_pct'])))
    keys = ('ce9', 'ce21', 'r20', 'volume_ratio', 'range_adr', 'cloc', 'low_stop', 'ce9_adr',
            'adr', 'rank60', 'rank126', 'turnover20')
    summary = {label: dict({k: quantiles(rows, k) for k in keys},
                           n=len(rows), pdh=sum(r['pdh'] for r in rows))
               for label, rows in (('Martin', people), ('G1', g1))}
    summary['G1']['actual_stop'] = quantiles(g1, 'actual_stop')
    ranks = [max(r['rank60'] or 0, r['rank126'] or 0) for r in people if
             r['rank60'] is not None or r['rank126'] is not None]
    summary['Martin']['strength_p10'] = float(np.quantile(ranks, .1))
    for kind in ('exits', 'armed'):
        for n in ('9', '21'):
            rows = [r[kind][n] for r in people]
            values = [r['ret'] for r in rows if r['ret'] is not None]
            summary[f'{kind}{n}'] = dict(n=len(values), wins=sum(v > 0 for v in values),
                                         ret=quantiles(rows, 'ret'), at_signal=quantiles(rows, 'at_signal'),
                                         mean=fmean(values))
    with (OUT/'diagnosis.json').open('w', encoding='utf-8') as stream:
        write_row(stream, dict(summary=summary, people=people, g1=g1, days=context['days'],
                               baseline_hash=ledger['sha256'], pins=context['pins']))
    for key, row in summary.items():
        print(key, row)
    print('Stage cache:', type(context['regime_cache']))


if __name__ == '__main__':
    main()
