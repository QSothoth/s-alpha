"""Measure daily EP supply and alignment before any account is simulated."""
from collections import Counter, defaultdict
from hashlib import sha256
import json
import math
from pathlib import Path

import numpy as np

from studies.martin_luk.flow.rounds.DK1.structure import DAILY_LIMIT
from studies.martin_luk.flow.rounds.DK2 import upstream as dk2
from studies.martin_luk.flow.rounds.DN1 import run as dn

from .orders import DAILY_EP_OPEN_KINDS, OpeningEP, Orders

ROOT = Path(__file__).resolve().parent
OUT = Path('/root/replication-jobs/dk3')
ARMS = {'DK3-0': None, 'DK3-a': 2., 'DK3-b': math.inf}
BASE = 'DK3-0'
STAGES = ('raw', 'fill', 'top')


def ceiling(x, features, flags):
    gate = dk2.gate_for(x)
    counts = Counter()
    for d, day in enumerate(gate.days):
        if day < '2024-01-02':
            continue
        pool = set(gate.eligible(d, True)) | gate.x['native'][d].keys()
        for j in np.flatnonzero(features['ep'][d]):
            if j not in pool:
                continue
            counts['qualified'] += 1
            if flags[d, j] != 15:
                continue
            counts['structure'] += 1
            order = ((0, (0, d, gate.codes[j])), j, 1, None, None, 'js1_close')
            if dn.long_order(gate.A, d, order, 'ema', 1) is not None:
                counts[BASE] += 1
            if d+1 == len(gate.days):
                counts['no_next_session'] += 1
                continue
            plan = OpeningEP.confirm(gate.A, d, order)
            opening = float(gate.A['open'][d+1, j])
            for arm, cap in ARMS.items():
                if cap is not None and plan and plan.resolve(opening, cap):
                    counts[arm] += 1
    return {key: counts[key] for key in ('qualified', 'structure', 'no_next_session', *ARMS)}


def measure(x, features, flags, cap):
    adapter = Orders(dk2.gate_for(x), features, flags, cap, diagnostic=True)
    by_day = defaultdict(list)
    cases = {}
    for g in x['snap']['legs']:
        key = g['key']
        middle = (g['first']+g['peak'])//2
        cases[key] = dict(code=g['code'], first={}, ep={})
        for d in range(g['first'], middle+1):
            by_day[d].append((key, x['ci'].get(g['code'])))
    totals = Counter()
    legacy_supply = sha256()
    for d, day in enumerate(x['days']):
        if day < '2024-01-02':
            continue
        early = adapter.morning(d, [], {}, [])
        late = sorted(adapter.close(d, [], {}, []), key=lambda e: e[0])
        legacy_supply.update(repr((day, late, [e for e in early if e[2] < 0])).encode())
        ep = {e[1] for e in early if e[5] in DAILY_EP_OPEN_KINDS}
        short = {e[1] for e in early if e[2] < 0}
        ids = list(dict.fromkeys([e[1] for e in early if e[2] > 0] +
                                 [e[1] for e in late]))
        available, top = set(ids), set(ids[:DAILY_LIMIT])
        ep_raw = {j for j in adapter.raw if cap is not None and features['ep'][d, j]}
        totals.update(long=len(ids), short=len(short), ep=len(ep), raw_ep=len(ep_raw))
        for key, j in by_day[d]:
            for stage, names, ep_names in zip(STAGES, (adapter.raw, available, top),
                                              (ep_raw, ep, ep & top), strict=True):
                if j in names:
                    cases[key]['first'].setdefault(stage, day)
                if j in ep_names:
                    cases[key]['ep'].setdefault(stage, day)
    return dict(totals=dict(totals), cases=cases, funnel=adapter.ep_counts,
                legacy_supply_sha256=legacy_supply.hexdigest(),
                no_next_session=len(adapter.plans),
                **{stage: sum(stage in row['first'] for row in cases.values()) for stage in STAGES})


def main():
    dn.resources(OUT)
    preceding = json.loads((dk2.OUT/'upstream.json').read_text())
    bands = preceding['filter']['levels'][preceding['filter']['chosen']]['bands']
    with (OUT/'upstream.json').open('x') as dest:
        x = dk2.open_selection()
        assert x['pins'] == preceding['pins']
        features, flags, _ = dk2.prepare(x, None, saved_bands=bands)
        counts = ceiling(x, features, flags)
        print('EP width before ranking', counts, flush=True)
        arms = {}
        for arm, cap in ARMS.items():
            arms[arm] = row = measure(x, features, flags, cap)
            print(arm, {stage: row[stage] for stage in STAGES}, row['totals'], row['funnel'], flush=True)
        baseline = preceding['choices']['DK2-a']
        assert all(arms[BASE][s] == baseline[s] for s in STAGES)
        assert arms[BASE]['totals']['long'] == baseline['totals']['fill']
        assert len({row['legacy_supply_sha256'] for row in arms.values()}) == 1
        dn.write_row(dest, dict(arms=arms, ceiling=counts, bands=bands, pool=len(x['codes']),
                               segments=len(x['snap']['legs']), latest=x['days'][-1], pins=x['pins']))


if __name__ == '__main__':
    main()
