"""Measure the 28 completed segments before running any account."""
from collections import Counter, defaultdict
from itertools import product
from pathlib import Path
import statistics

import numpy as np

from studies.martin_luk.flow import js_harness as H
from studies.martin_luk.flow.rounds.DN1.run import resources, write_row

from .structure import DAILY_LIMIT, Orders, calibrate, features

OUT = Path('/root/replication-jobs/dk1')
BASE = (False, False, False)
FULL = (True, True, True)


def prepare(x):
    A = x['A']
    raw = np.load(Path(x['snap']['panel'])/'raw_close.npy', mmap_mode='r')[:len(x['days'])]
    # The indexes are loaded with the selection-only R036 reader, before the IO guard.
    f = features(A, raw, x['qqq_dk1'], x['days'])
    scores, bands = calibrate(f, x)
    return f, scores, bands


def open_selection():
    _, snap = H.J.Q.INPUT.inputs()
    qqq = H.J.selection_indexes(snap)['QQQ']['close']
    x = H.load_context()
    assert max(x['days']) == snap['end'] == '2025-12-31'
    assert all(not r.get('entry_date') or r['entry_date'] <= snap['end'] for r in x['rows'])
    x['qqq_dk1'] = qqq
    return x


def profile_upstream(x, f, scores, layers):
    _, _, _, _, gate, _, _ = H.J.execution_inputs(x, H.config({}), 'L2.8', 2, '2024', None)
    orders = Orders(gate, f, scores, layers, diagnostic=True)
    by_day = defaultdict(list)
    cases = {g['key']: dict(code=g['code'], start=g['first_date'], midpoint=x['days'][(g['first']+g['peak'])//2],
                            reachable=g['code'] in x['ci'], raw=None, fill=None, top=None,
                            raw_days=0, fill_days=0, top_days=0) for g in x['snap']['legs']}
    for g in x['snap']['legs']:
        j = x['ci'].get(g['code'])
        for d in range(g['first'], (g['first']+g['peak'])//2+1):
            by_day[d].append((g['key'], j))
    counts = []
    unique_top = 0
    top_matches = 0
    rank_counts = Counter()
    for d, day in enumerate(x['days']):
        if day < '2024-01-02':
            continue
        orders.morning(d, [], {}, [])
        entries = orders.close(d, [], {}, [])
        names = list(dict.fromkeys(e[1] for e in sorted(entries, key=lambda e: e[0])))
        available, top = set(names), set(names[:DAILY_LIMIT])
        own_today = {j for _, j in by_day[d]}
        unique_top += len(top)
        top_matches += len(top & own_today)
        rank_counts.update({'no_chase': len(available), 'raw': len(orders.raw)})
        counts.append(len(available))
        for key, j in by_day[d]:
            case = cases[key]
            for stage, ids in (('raw', orders.raw), ('fill', available), ('top', top)):
                if j in ids:
                    if not case[stage]:
                        case[stage] = day
                    case[stage+'_days'] += 1
    metrics = {stage: sum(case[stage] is not None for case in cases.values()) for stage in ('raw', 'fill', 'top')}
    own_days = sum(case['fill_days'] for case in cases.values())
    own_top = sum(case['top_days'] for case in cases.values())
    return dict(**metrics, avg=statistics.fmean(counts), med=statistics.median(counts), sessions=len(counts),
                raw_average=rank_counts['raw']/len(counts), top_total=unique_top, top_owned=top_matches,
                filled_owned_days=own_days, top_owned_days=own_top, cases=cases)


def label(layers):
    return ''.join(str(int(level)) for level in layers)


def select(all_rows):
    def passes(candidate, prev, metrics):
        row, base = (all_rows[label(layers)] for layers in (candidate, prev))
        return all(row[key] >= base[key] for key in metrics)

    metrics = ('raw', 'fill', 'top')
    if passes(FULL, BASE, metrics):
        return FULL, ['111 对 000 的及时、可成交、前四段数均未下降']
    state = BASE
    log = []
    for i, stage in enumerate(('选股', '信号', '排序')):
        candidate = (*state[:i], True, *state[i+1:])
        needed = metrics if i == 2 else metrics[:2]
        kept = passes(candidate, state, needed)
        old, new = (all_rows[label(layers)] for layers in (state, candidate))
        before, after = tuple(old[m] for m in metrics), tuple(new[m] for m in metrics)
        log.append(f'{stage}，{label(state)}→{label(candidate)}：{before}→{after}，' +
                   ('采用' if kept else '回退原值'))
        if kept:
            state = candidate
    if all_rows[label(state)]['top'] < all_rows[label(BASE)]['top']:
        for candidate in sorted(product((False, True), repeat=3), key=lambda s: (s[1], s[2], s[0]), reverse=True):
            if all(v <= prev for v, prev in zip(candidate, state, strict=True)) and passes(candidate, BASE, metrics):
                log.append(f'前四段较原版少，已测子集 {label(state)}→{label(candidate)}')
                state = candidate
                break
    return state, log


def main():
    resources(OUT)
    with (OUT/'upstream.json').open('x') as stream:
        x = open_selection()
        f, scores, bands = prepare(x)
        all_rows = {}
        for layers in product((False, True), repeat=3):
            row = profile_upstream(x, f, scores, layers)
            all_rows[label(layers)] = row
            print(label(layers), {k: row[k] for k in ('raw', 'fill', 'top', 'avg')}, flush=True)
        chosen, log = select(all_rows)
        write_row(stream, dict(policy='selection_only', latest=max(x['days']), pool=len(x['codes']),
                               K=DAILY_LIMIT, bands=bands, choices=all_rows, chosen=label(chosen), decision=log))


if __name__ == '__main__':
    main()
