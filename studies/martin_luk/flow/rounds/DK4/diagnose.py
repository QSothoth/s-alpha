"""Trace both frozen DK2 funnels without creating positions or replaying accounts."""
from collections import Counter, defaultdict
import json
import math
from pathlib import Path
from unittest.mock import patch

from studies.martin_luk.flow import js1_system, r041_orders
from studies.martin_luk.flow.rounds.DK2 import upstream as dk2
from studies.martin_luk.flow.rounds.DK2.orders import Orders
from studies.martin_luk.flow.rounds.DN1 import run as dn

OUT = Path('/root/replication-jobs/dk4')
ROOT = Path(__file__).resolve().parent


def number(value):
    value = float(value)
    return value if math.isfinite(value) else None


def positive(*values):
    return all(v is not None and v > 0 for v in values)


def width(prices):
    close, low, previous_low, adr = (prices[k] for k in ('close', 'low', 'previous_low', 'adr'))
    if not positive(close, low, previous_low, adr) or low > close:
        return None
    ratio = (close-min(low, previous_low))/close
    return ratio / (adr/100)


def snapshot(gate, d, j):
    A = gate.A
    p = {k: number(A[k][d, j]) for k in ('open', 'high', 'low', 'close')}
    p.update({k: number(A[field][d-1, j]) for k, field in
              (('previous_close', 'close'), ('previous_low', 'low'), ('pivot', 'high'), ('adr', 'adr'))})
    p['width_adr'] = width(p)
    return p


def family_hits(adapter, d, j, h_names):
    gate = adapter.gate
    flags = {name: False for name in js1_system.FAMILIES}
    hits = []
    for family in js1_system.FAMILIES:
        if not gate.t[family]:
            continue
        if family == 'H':
            hit = j in h_names
        else:
            with patch.dict(gate.t, {**flags, family: True}):
                hit = bool(adapter.base_shape(d, [j]))
        if hit:
            hits.append(family)
    return hits


def queue_rank(adapter, ids, d, j, rank_filter):
    keep = set(ids)
    if rank_filter:
        keep = {k for k in keep if adapter.hits[d, k] == 15}
    # Insert the target by its unchanged score to show barriers behind the filter.
    keep.add(j)
    sort = adapter.sort if rank_filter else adapter.base_top
    return sort(keep, d, None).index(j)+1


def structure_reasons(rank_filter, flags):
    if not rank_filter or flags == 15:
        return []
    return ['structure']


def width_reasons(p):
    w = p['width_adr']
    if w is None:
        return ['data']
    if w <= 0:
        return ['zero_width']
    return ['width'] if (w-1)*p['adr']/100 > 1e-12 else []


def close_attempt(adapter, d, j, p, flags, families, candidates, rank_filter, pool):
    if not families:
        return None
    reasons = structure_reasons(rank_filter, flags)
    rank = queue_rank(adapter, candidates, d, j, rank_filter)
    breadth = adapter.gate.t['breadth']
    if not pool:
        reasons.append('pool')
    if rank > breadth:
        reasons.append('close_cap')
    draft = adapter.gate.close_order(d, j, rank-1)
    if draft is None and positive(p['close']):
        reasons.append('legacy_stop')
    reasons.extend(width_reasons(p))
    translated = draft is not None and dn.long_order(adapter.gate.A, d, draft, 'ema', 1) is not None
    assert translated == (not set(reasons) & {'data', 'zero_width', 'width', 'legacy_stop'})
    return dict(families=families, rank=rank, limit=breadth, reasons=reasons)


def pending_attempt(adapter, d, j, p, flags, candidates, rank_filter, pool, atr, policy):
    gate = adapter.gate
    plan = gate.pending(d, j, policy)
    rank = queue_rank(adapter, candidates, d, j, rank_filter)
    limit = max(1, round(gate.t['breadth']*gate.t['pending_fraction']))
    reasons = structure_reasons(rank_filter, flags)
    if not pool:
        reasons.append('pool')
    if rank > limit:
        reasons.append('pending_cap')
    actual = None
    resolution = 'missing_plan'
    if plan is not None:
        actual, resolution = r041_orders.resolve(gate.A, d, plan, policy, gate.rules, rank-1)
    flags_by_reason = dict(missing_plan='data', missing_ohlc='data', gap_limit='gap_limit',
                           untriggered='untriggered', invalid_protective_stop='legacy_stop')
    if resolution != 'triggered':
        reasons.append(flags_by_reason[resolution])
    reasons.extend(width_reasons(p))
    assert (actual is not None and dn.long_order(gate.A, d, actual, 'ema', 0) is not None) == (
        not set(reasons) & {'data', 'gap_limit', 'untriggered', 'legacy_stop', 'width', 'zero_width'})
    level = plan.level if plan is not None else p['pivot']
    gap = p['open'] - level if positive(p['open'], level) else None
    adr = plan.adr if plan is not None else None
    return dict(rank=rank, limit=limit, resolution=resolution, level=level, gap=gap,
                gap_adr=gap/adr if gap is not None and positive(adr) else None,
                gap_atr=gap/atr if gap is not None and positive(atr) else None,
                gap_pct=gap/level if gap is not None else None,
                adr=adr, opening_above_trigger=gap is not None and gap > 0, reasons=list(dict.fromkeys(reasons)))


def summarize(days):
    repair_sets = {frozenset(single['reasons']) for day in days for name in ('close', 'pending')
                   if (single := day[name]) is not None and
                   (name == 'close' or single['resolution'] != 'untriggered')}
    minimal = sorted([sorted(s) for s in repair_sets if not any(t < s for t in repair_sets)])
    return dict(minimal=minimal, all=sorted(set().union(*repair_sets)),
                common=sorted(set.intersection(*(set(s) for s in repair_sets))) if repair_sets else [])


def trace(x, f, flags, expected, rank_filter):
    adapter = Orders(dk2.gate_for(x), f, flags, rank_filter, False, diagnostic=True)
    gate = adapter.gate
    t = gate.t
    assert t['pending'] and t['pending_kind'] == 'breakout' and t['pending_n'] == 1
    assert t['pending_epsilon'] == 0 and t['pending_gap_adr'] == 1 and t['breadth'] == 20
    policy = r041_orders.OrderPolicy(enabled=True, kind=t['pending_kind'], n=t['pending_n'],
        epsilon=t['pending_epsilon'], gap_adr=t['pending_gap_adr'], delta=t['pending_delta'],
        gap=t['pending_gap'], volume_ratio=t['pending_volume'],
        stop_mode='adr' if t['stop_mode'] == 'adr' else 'percent', stop_pct=t['stop_pct'], stop_adr=t['stop_adr'])
    by_day, rows = defaultdict(list), defaultdict(list)
    for key, case in expected['cases'].items():
        for d in range(x['di'][case['start']], x['di'][case['midpoint']]+1):
            by_day[d].append((key, x['ci'].get(case['code'])))
    first, counts = defaultdict(dict), defaultdict(Counter)
    totals = Counter()
    old_top = gate.top
    queues = {}
    phase = 'pending'

    def top(ids, d, limit=None):
        ids = list(ids)
        if (phase == 'pending' and limit != 5) or (phase == 'close' and limit is None):
            queues[phase] = ids
        return old_top(ids, d, limit)

    gate.top = top
    lost = {key for key, case in expected['cases'].items() if 'raw' in case['first'] and 'fill' not in case['first']}
    for d, day in enumerate(x['days']):
        if day < '2024-01-02':
            continue
        queues.clear()
        phase = 'pending'
        adapter.morning(d, [], {}, [])
        phase = 'close'
        orders = sorted(adapter.close(d, [], {}, []), key=lambda entry: entry[0])
        ids = list(dict.fromkeys(order[1] for order in orders))
        batches = {name: {e[1] for e in orders if e[0][1][0] == group}
                   for group, name in enumerate(('pending', 'close'))}
        fill, top4 = set(ids), set(ids[:4])
        own = {j for _, j in by_day[d]}
        totals.update(sessions=1, raw=len(adapter.raw), fill=len(fill), top=len(top4),
                      own_top=len(top4 & own), own_fill=len(fill & own))
        for key, j in by_day[d]:
            for stage, names in zip(dk2.STAGES, (adapter.raw, fill, top4), strict=True):
                if j in names:
                    first[key].setdefault(stage, day)
                    counts[key][stage] += 1
        targets = [(key, j) for key, j in by_day[d] if key in lost]
        if not targets:
            continue
        pending_ids = queues['pending']
        night_ids = set(pending_ids)
        close_ids = set(queues['close'])
        pool = night_ids | gate.x['native'][d].keys()
        h_names = (adapter.sort if rank_filter else adapter.base_top)(pool, d, 5)
        for key, j in targets:
            p = snapshot(gate, d, j)
            flag = int(flags[d, j])
            atr = number(f['atr'][d, j])
            families = family_hits(adapter, d, j, h_names)
            assert (bool(families) and j in pool) == (j in close_ids), (day, key, families)
            close = close_attempt(adapter, d, j, p, flag, families, close_ids, rank_filter, j in pool)
            pending = pending_attempt(adapter, d, j, p, flag, pending_ids, rank_filter, j in night_ids, atr, policy)
            for lane, attempt in (('close', close), ('pending', pending)):
                assert (attempt is not None and not attempt['reasons']) == (j in batches[lane]), (day, key, lane)
            rows[key].append(dict(day=day, raw=j in adapter.raw, prices=p, atr=atr, close=close, pending=pending,
                                  factors={name: number(f['factors'][i, d, j]) for i, name in
                                           enumerate(dk2.structure.FACTORS)}, structure_flags=flag))
    assert dict(totals) == expected['totals']
    for key, case in expected['cases'].items():
        assert first[key] == case['first']
        assert {s: counts[key][s] for s in dk2.STAGES} == case['hits']
    return dict(totals=dict(totals), segments={key: dict(start=expected['cases'][key]['start'],
                midpoint=expected['cases'][key]['midpoint'], **summarize(data), days=data) for key, data in rows.items()})


def main():
    dn.resources(OUT)
    preceding = json.loads((dk2.OUT/'upstream.json').read_text())
    bands = preceding['filter']['levels'][preceding['filter']['chosen']]['bands']
    with (OUT/'diagnosis.json').open('x') as file:
        x = dk2.open_selection()
        assert x['pins'] == preceding['pins']
        f, flags, _ = dk2.prepare(x, None, saved_bands=bands)
        traces = {}
        for arm in ('DK2-0', 'DK2-a'):
            traces[arm] = trace(x, f, flags, preceding['choices'][arm], arm == 'DK2-a')
            for key, row in sorted(traces[arm]['segments'].items()):
                print(arm, key, 'minimal', row['minimal'], 'all', row['all'], 'common', row['common'], flush=True)
        dn.write_row(file, dict(traces=traces, bands=bands, pins=x['pins'], pool=len(x['codes']), latest=x['days'][-1]))


if __name__ == '__main__':
    main()
