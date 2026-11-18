"""Measure the DN-b, R and R+U supply paths without running accounts."""
from collections import Counter, defaultdict
import json
from pathlib import Path

import numpy as np

from studies.martin_luk.flow.rounds.DK1 import structure
from studies.martin_luk.flow.rounds.DK1.upstream import open_selection
from studies.martin_luk.flow.rounds.DN1 import run as dn

from .orders import Orders

OUT = Path('/root/replication-jobs/dk2')
ROOT = Path(__file__).resolve().parent
ARMS = {'DK2-0': (False, False), 'DK2-a': (True, False), 'DK2-b': (True, True)}
STAGES = ('raw', 'fill', 'top')


def gate_for(x):
    h = dn.harness
    return h.J.execution_inputs(x, h.config({}), 'L2.8', 2, '2024', None)[4]


def hit_flags(factors, bands):
    flags = np.zeros(factors.shape[1:], np.uint8)
    for i, (name, items) in enumerate(zip(structure.FACTORS, factors, strict=True)):
        lo, hi = bands[name]
        flags[(lo <= items) & (items <= hi)] |= 1 << i
    return flags


def filter_stats(gate, flags, sample):
    counts = Counter()
    seen, passed = set(), set()
    for d, day in enumerate(gate.days):
        if day < '2024-01-02':
            continue
        ids = set(gate.eligible(d, True)) | gate.x['native'][d].keys()
        kept = {j for j in ids if flags[d, j] == 15}
        counts['pool_pairs'] += len(ids)
        counts['pool_rejected'] += len(ids)-len(kept)
        seen.update(ids)
        passed.update(kept)
    own = flags[sample]
    return dict(**counts, pool_codes=len(seen), pool_codes_never_passed=len(seen-passed),
                own_pairs=len(own), own_rejected=int(np.count_nonzero(own != 15)),
                own_codes=len(set(sample[1])),
                own_codes_rejected=len({j for j, v in zip(sample[1], own, strict=True) if v != 15}))


def prepare(x, dk1_bands, saved_bands=None):
    raw = np.load(Path(x['snap']['panel'])/'raw_close.npy', mmap_mode='r')[:len(x['days'])]
    f = structure.features(x['A'], raw, x['qqq_dk1'], x['days'], union=True)
    if saved_bands is not None:
        return f, hit_flags(f['factors'], saved_bands), None
    sample = structure.training_pairs(x)
    bands = {name: [band['lo'], band['hi']] for name, band in dk1_bands.items()}
    flags = hit_flags(f['factors'], bands)
    gate = gate_for(x)
    diagnostics = {'90': dict(bands=bands, **filter_stats(gate, flags, sample))}
    chosen = '90'
    stats = diagnostics[chosen]
    if stats['own_rejected'] * 10 > stats['own_pairs']:
        bands = {}
        for name, values in zip(structure.FACTORS, f['factors'], strict=True):
            valid = np.sort(values[sample][np.isfinite(values[sample])])
            tail = len(valid)//40
            bands[name] = [float(valid[tail]), float(valid[-tail-1])]
        flags = hit_flags(f['factors'], bands)
        chosen = '95'
        diagnostics[chosen] = dict(bands=bands, **filter_stats(gate, flags, sample))
    return f, flags, dict(chosen=chosen, levels=diagnostics)


def measure(x, f, flags, layers):
    adapter = Orders(gate_for(x), f, flags, *layers, diagnostic=True)
    by_day = defaultdict(list)
    cases = {}
    for g in x['snap']['legs']:
        key = g['key']
        middle = (g['first'] + g['peak'])//2
        cases[key] = dict(code=g['code'], start=x['days'][g['first']], midpoint=x['days'][middle],
                          first={}, hits={stage: 0 for stage in STAGES})
        for d in range(g['first'], middle+1):
            by_day[d].append((key, x['ci'].get(g['code'])))
    totals, setups, sources = Counter(), Counter(), Counter()
    for d, day in enumerate(x['days']):
        if day < '2024-01-02':
            continue
        shorts = adapter.morning(d, [], {}, [])
        entries = sorted(adapter.close(d, [], {}, []), key=lambda e: e[0])
        unique = {}
        for e in entries:
            unique.setdefault(e[1], e)
        available, top = set(unique), set(list(unique)[:structure.DAILY_LIMIT])
        own = {j for _, j in by_day[d]}
        totals.update(sessions=1, raw=len(adapter.raw), fill=len(available), top=len(top),
                      own_top=len(top & own), own_fill=len(available & own))
        for e in unique.values():
            kind, source, _ = adapter.setup(d, e)
            setups[kind] += 1
            sources[source] += 1
        setups['short'] += len({e[1] for e in shorts})
        for key, j in by_day[d]:
            case = cases[key]
            for stage, ids in zip(STAGES, (adapter.raw, available, top), strict=True):
                if j in ids:
                    case['first'].setdefault(stage, day)
                    case['hits'][stage] += 1
    return dict(**{s: sum(s in case['first'] for case in cases.values()) for s in STAGES},
                totals=dict(totals), setups=dict(setups), sources=dict(sources), cases=cases,
                tied_rank_calls=adapter.tied_calls)


def active_arms(choices):
    base = choices['DK2-0']
    return [a for a in ARMS if not all(choices[a][key] < base[key] for key in STAGES)]


def main():
    dn.resources(OUT)
    dk1 = json.loads((OUT.parent/'dk1/upstream.json').read_text())['bands']
    with (OUT/'upstream.json').open('x') as dest:
        x = open_selection()
        f, flags, diagnostics = prepare(x, dk1)
        choices = {arm: measure(x, f, flags, layers) for arm, layers in ARMS.items()}
        dn.write_row(dest, dict(filter=diagnostics, choices=choices, active=active_arms(choices),
                               pool=len(x['codes']), segments=len(x['snap']['legs']), latest=x['days'][-1],
                               pins=x['pins']))
        print(diagnostics, flush=True)
        for arm, row in choices.items():
            print(arm, {s: row[s] for s in STAGES}, row['setups'], flush=True)


if __name__ == '__main__':
    main()
