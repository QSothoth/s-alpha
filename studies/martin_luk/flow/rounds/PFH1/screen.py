"""Estimate the effect of additional upstream bands on the fixed seed-zero ledger."""
from collections import defaultdict
from math import fsum

import numpy as np

from .build import OUT, PREREG, WORK, pf0, q, require_limits, selected_input
from .families import FAMILIES
from .fit import Features
from .replay import LEVELS, timely
from .prepare import ea


def strength(arms, group):
    def top(name):
        return sum(row['top4'] is not None for row in arms[name]['upstream']['cases'].values())

    base, omit, only = (arms[name] for name in ('full', f'omit-{group}', f'only-{group}'))
    money = fsum((base['levels'][level]['all']['share'] - omit['levels'][level]['all']['share'])
                 for level in LEVELS)
    return top('full') - top(f'omit-{group}'), top(f'only-{group}'), money


def strongest(arms):
    return sorted(FAMILIES, key=lambda group: strength(arms, group), reverse=True)[:4]


def passes(values, bounds):
    return all(not np.isfinite(value) or lo <= value <= hi for value, (lo, hi) in zip(
        values, bounds, strict=True))


def segment_screen(legs, baseline, ok):
    retained, observed, in_list = [], [], []
    for g in legs:
        key, code = g['key'], g['code']
        results = [ok(d, code) for d in timely(g)]
        if any(passed for passed, _ in results):
            retained.append(key)
        if any(passed and known for passed, known in results):
            observed.append(key)
        if baseline[key]['listed']:
            # The first admission alone is insufficient to tell whether the entire window is lost.
            if any(passed and listed for (passed, _), listed in zip(results, baseline[key]['list_days'], strict=True)):
                in_list.append(key)
    return dict(retained=retained, all_values_observed=observed, pf1_list=in_list)


def screen_tape(tape, legs, day_index, ok):
    spans = defaultdict(set)
    for g in legs:
        spans[g['code']].update(range(g['first'], g['peak']+1))
    by_code = defaultdict(set)
    outside, removed, removed_inside = [], [], []
    for t in tape['trades']:
        code, d = t['code'], day_index[t['entry']]
        passed, _ = ok(d, code)
        if passed:
            by_code[code].add(d)
        if t['entry'].startswith('2025'):
            if d not in spans[code]:
                outside.append(t)
                if not passed:
                    removed.append(t)
            elif not passed:
                removed_inside.append(t)
    opening_equity = tape['curve']['equity'][tape['curve']['days'].index('2024-12-31')]
    def pnl(rows):
        return fsum(t['pnl'] for t in rows) / opening_equity

    blocked = {(t['entry'], t['code']) for t in removed}
    kept_outside = [t for t in outside if (t['entry'], t['code']) not in blocked]
    parts = dict(n=len(outside), pnl=pnl(outside), kept_n=len(kept_outside), kept_pnl=pnl(kept_outside),
                 removed_n=len(removed), removed_pnl=pnl(removed), removed_inside_n=len(removed_inside),
                 removed_inside_pnl=pnl(removed_inside),
                 # Sum positive and negative contributions separately to expose discarded winners.
                 removed_wins=pnl(t for t in removed if t['pnl'] > 0),
                 removed_losses=pnl(t for t in removed if t['pnl'] <= 0))
    parts['timely'] = [g['key'] for g in legs if any(d in timely(g) for d in by_code[g['code']])]
    parts['any_open'] = [g['key'] for g in legs if any(g['first'] <= d <= g['peak'] for d in by_code[g['code']])]
    assert abs(parts['pnl'] - parts['kept_pnl'] - parts['removed_pnl']) < 1e-12
    return parts


def main():
    require_limits()
    assert PREREG.read_bytes() == (OUT / PREREG.name).read_bytes()
    directory, _ = selected_input()
    q.OUT = OUT
    q.guard(directory, (WORK.resolve(),))
    fits = q.read(OUT/'fits.json')['pooled']
    arms = q.read(OUT/'upstream.json')['arms']
    legs = q.read(WORK/'labels.json')['legs']
    labels = strongest(arms)
    data = Features('full')
    baseline = arms['full']['upstream']['cases']
    scores = np.load(WORK/'scores-pooled/full.npy', mmap_mode='r', allow_pickle=False)
    cut = fits['scores']['full']['cut']
    for g in legs:
        j = data.columns[g['code']]
        baseline[g['key']]['list_days'] = [bool(scores[d, j] > cut) for d in timely(g)]
    assert sum(any(v['list_days']) for v in baseline.values()) == sum(bool(v['listed']) for v in baseline.values())
    di = {day: d for d, day in enumerate(data.dates)}
    tapes = {t['leverage']: t for t in ea.read_rows(OUT/'ledgers.jsonl.gz') if t['model'] == 'full'}
    assert set(tapes) == set(LEVELS)
    rows = {}
    for groups in (*[(k,) for k in labels], tuple(labels)):
        fields = [FAMILIES[k][0] for k in groups]
        indexes = [pf0.NAMES.index(field) for field in fields]
        for width in ('central', 'observed'):
            bounds = [fits['profiles'][field]['observed'] if width == 'observed' else
                      [fits['profiles'][field]['own'][i] for i in (0, 2)] for field in fields]

            def ok(d, code):
                i = data.lookup(d)[data.columns[code]]
                if i < 0:
                    return True, False
                raw = data.matrix[indexes, i]
                return passes(raw, bounds), bool(np.isfinite(raw).all())

            key = '+'.join(groups) + '/' + width
            rows[key] = dict(fields=fields, bounds=bounds,
                             segments=segment_screen(legs, baseline, ok),
                             levels={level: screen_tape(tapes[level], legs, di, ok) for level in LEVELS})
    with (OUT/'screen.json').open('x', encoding='utf-8') as stream:
        ea.dn.write_row(stream, dict(selected=labels, importance={k: strength(arms, k) for k in FAMILIES},
                                     estimates=rows))


if __name__ == '__main__':
    main()
