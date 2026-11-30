"""Replay DK2 long-order supply with the frozen PF1 watchlists."""
from collections import defaultdict
import gzip
import json
import resource
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.DK2 import upstream as dk2
from studies.martin_luk.flow.rounds.DK2.orders import Orders, ranked
from studies.martin_luk.flow.rounds.DN1 import run as dn

from .fit import ARMS, OUT, WORK

LIMITS = (4, 5, 6)
STAGES = ('listed', 'raw', 'fill', *(f'top{k}' for k in LIMITS))
BASELINES = ('DK2-0', 'DK2-a')
VIEWS = ('pooled', 'cross')


class PreferenceOrders(Orders):
    def __init__(self, gate, hits):
        super().__init__(gate, None, hits, True, False, diagnostic=True)
        self.preference = np.full(len(gate.codes), -np.inf)

    def point_at(self, d, watchlist):
        self.hits[d].fill(0)
        self.preference.fill(-np.inf)
        for code, value in watchlist:
            j = self.gate.ci[code]
            self.hits[d, j] = 15
            self.preference[j] = value

    def sort(self, ids, d, limit=None):
        return ranked(self.preference, self.ties, ids, limit)

    def shape(self, d, ids):
        # DK2 defines H on its original universe before applying the watchlist.
        with patch.object(self.gate, 'top',
                          lambda ids, day, limit=None: Orders.sort(self, ids, day, limit)):
            return self.base_shape(d, ids)


def supply(adapter, d, pref=False):
    adapter.morning(d, [], {}, [])
    entries = sorted(adapter.close(d, [], {}, []), key=lambda e: e[0])
    adapter.gate.resolved.pop(d, None)
    unique = {}
    for e in entries:
        unique.setdefault(e[1], e)
    if pref and len(unique) > min(LIMITS):
        unique = {j: unique[j] for j in adapter.sort(unique, d)}
    return unique


def near_stop(a, d, j):
    close = float(a['close'][d, j])
    today = float(a['low'][d, j])
    prior = float(a['low'][d-1, j])
    adr = float(a['adr'][d-1, j]) / 100
    if not all(np.isfinite(v) and v > 0 for v in (close, today, prior, adr)):
        return None, None
    return (close - min(today, prior)) / close, adr


def main():
    dn.resources(OUT)
    meta = json.loads((WORK / 'index.json').read_text(encoding='utf-8'))
    ref = json.loads((OUT.parent / 'dk2/upstream.json').read_text(encoding='utf-8'))
    fits = json.loads((OUT / 'fits.json').read_text(encoding='utf-8'))['folds']
    x = dk2.open_selection()
    dk2.dn.harness.J.Q.OUT = OUT
    assert x['days'] == meta['days'] and list(map(str, x['codes'])) == meta['codes']
    assert x['pins'] == meta['pins'] == ref['pins']
    assert x['ledger_sha'] == meta['ledger_sha256']
    bands = ref['filter']['levels'][ref['filter']['chosen']]['bands']
    f, flags, _ = dk2.prepare(x, None, saved_bands=bands)
    baseline = {name: Orders(dk2.gate_for(x), f, flags, *dk2.ARMS[name], diagnostic=True)
                for name in BASELINES}
    day_flags = np.zeros(flags.shape, np.uint8)
    arms = {a: PreferenceOrders(dk2.gate_for(x), day_flags) for a in ARMS}
    a = x['A']
    segments = meta['segments']
    by_day = defaultdict(list)
    for key, s in segments.items():
        for d in s['indices']:
            by_day[d].append((key, x['ci'][s['code']]))
    assert len(segments) == 28
    cases = {
        view: {name: {key: [] for key in segments} for name in (*BASELINES, *ARMS)
               if view == 'pooled' or name in ARMS}
        for view in VIEWS
    }

    def record(view, name, d, ranks, raw, current=None):
        for key, j in by_day[d]:
            width, cap = near_stop(a, d, j)
            rank = ranks.get(j)
            if rank is not None:
                assert width is not None and 0 < width <= cap + 1e-12
            target = dict(day=x['days'][d], raw=j in raw, rank=rank, width=width, cap=cap)
            if current is not None:
                model = name.split('-')[0]
                code = meta['codes'][j]
                info = current['targets'][code]
                value = info['scores'][model]
                cutoff = fits[current['fold']]['cutoffs'][name]['score']
                listed = value is not None and value > cutoff
                assert listed == (day_flags[d, j] == 15)
                assert listed or (j not in raw and rank is None)
                target.update(listed=listed, eligible=value is not None, score=value)
            else:
                target['structural_rejections'] = [k for i, k in enumerate(dk2.structure.FACTORS)
                                                   if not int(flags[d, j]) & (1 << i)]
            cases[view][name][key].append(target)

    with (OUT / 'daily.jsonl').open('w', encoding='utf-8') as dest, gzip.open(
            OUT / 'watchlists.jsonl.gz', 'rt', encoding='utf-8') as source:
        seen = {view: set() for view in VIEWS}
        for line in source:
            current = json.loads(line)
            day = current['day']
            fold = current['fold']
            view = 'pooled' if fold == 'pooled' else 'cross'
            assert fold in ('pooled', day[:4]) and day not in seen[view]
            seen[view].add(day)
            d = x['di'][day]
            assert current['cutoff'] == x['days'][d-1] and current['week'] <= current['cutoff']
            assert day[:4] in ('2024', '2025')
            daily = {}
            if view == 'pooled':
                for name, adapter in baseline.items():
                    filled = supply(adapter, d)
                    ranks = {j: n for n, j in enumerate(filled, 1)}
                    record(view, name, d, ranks, adapter.raw)
                    daily[name] = dict(raw=len(adapter.raw), fill=len(filled))
            for name, adapter in arms.items():
                members = current['lists'][name]
                adapter.point_at(d, members)
                if members:
                    filled = supply(adapter, d, pref=True)
                else:
                    adapter.raw.clear()
                    filled = {}
                ranks = {j: n for n, j in enumerate(filled, 1)}
                assert all(day_flags[d, j] == 15 for j in adapter.raw | filled.keys())
                record(view, name, d, ranks, adapter.raw, current)
                daily[name] = dict(listed=len(members), other=len(members)-current['known_matches'][name],
                    same_day=current['dated_matches'][name], raw=len(adapter.raw), fill=len(filled),
                    eligible=current['pool'])
            dn.write_row(dest, dict(view=view, day=day, arms=daily))
    assert seen['cross'] == seen['pooled'] == {d for d in x['days'] if d[:4] in ('2024', '2025')}

    summaries = {view: summarize(cases[view], segments, x['days'], ref) for view in VIEWS}
    for view, arms in summaries.items():
        for name, result in arms.items():
            print(view, name, result['counts'], flush=True)
    with (OUT / 'upstream.json').open('w', encoding='utf-8') as dest:
        dn.write_row(dest, dict(views=summaries, sessions=len(seen['pooled']), pins=x['pins'],
                               rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024))


def summarize(cases, segments, days, ref):
    summaries = {}
    for name, rows in cases.items():
        result = {}
        for key, trace in rows.items():
            assert [r['day'] for r in trace] == [days[d] for d in segments[key]['indices']]
            stages = {s: [] for s in STAGES if s != 'listed' or name in ARMS}
            for row in trace:
                rank = row['rank']
                checked = dict(raw=row['raw'], fill=rank is not None,
                               **{f'top{k}': rank is not None and rank <= k for k in LIMITS})
                if name in ARMS:
                    checked['listed'] = row['listed']
                for stage in stages:
                    if checked[stage]:
                        stages[stage].append(row['day'])
            if name in BASELINES:
                old = ref['choices'][name]['cases'][key]
                for key_now, key_old in (('raw', 'raw'), ('fill', 'fill'), ('top4', 'top')):
                    dates = stages[key_now]
                    assert (len(dates), next(iter(dates), None)) == (
                        old['hits'][key_old], old['first'].get(key_old)), (name, key, key_now)
            result[key] = dict(dates=stages, rows=trace)
        counts = {s: sum(bool(v['dates'][s]) for v in result.values())
                  for s in next(iter(result.values()))['dates']}
        summaries[name] = dict(counts=counts, cases=result)
    return summaries


if __name__ == '__main__':
    main()
