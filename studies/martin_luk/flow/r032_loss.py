"""Reconcile frozen long losses with observed stop lines, without changing fills."""
from collections import Counter, defaultdict, deque
from dataclasses import asdict
import json
import math
from pathlib import Path
import resource
import sys

import numpy as np

from studies.martin_luk.flow import r029_diagnose as D, r030_scale as S
from studies.martin_luk.flow.flowfix_20261113 import differences

R = D.R
OUT = D.FLOW / 'rounds/R032_LOSS'
COMPONENTS = ('initial_stop', 'added_stop', 'close_delay', 'gap', 'other')
STOPS = ('stop', 'gap_stop', 'close_stop')


def write(name, value):
    D.OUT = OUT
    D.write(OUT / name, value)


def distribution(values):
    a = np.asarray(values, float)
    if not len(a):
        return dict(n=0, mean=None, median=None, p10=None, p1=None, worst=None, excess_r=0.)
    return dict(n=len(a), mean=float(a.mean()), median=float(np.median(a)),
                p10=float(np.quantile(a, .1)), p1=float(np.quantile(a, .01)), worst=float(a.min()),
                below_1_2=int((a < -1.2).sum()), net_r=float(a.sum()),
                excess_r=float(np.minimum(a + 1, 0).sum()))


class StopObserver:
    def __init__(self, A):
        self.A, self.events = A, defaultdict(list)

    def __call__(self, frame, event, arg):
        if event != 'call' or frame.f_code.co_filename != R.wf05_engine.simulate.__code__.co_filename \
                or frame.f_code.co_name != 'close_part':
            return
        v = frame.f_locals
        q, d = v['q'], v['d']
        if q.side < 0:
            return
        stop = q.stop if q.confirmed else q.stop0
        live = frame.f_back.f_locals.get('live_stop')
        # close_part can also be called by nested management helpers.
        parent = frame.f_back
        while live is None and parent is not None:
            live = parent.f_locals.get('live_stop')
            parent = parent.f_back
        self.events[str(self.A['codes'][q.j]), str(self.A['days'][q.d0])].append(dict(
            day=str(self.A['days'][d]), action=v['why'], price=float(v['price']),
            shares=float(min(v['size'], q.size)), stop=float(stop), hard=float(live(q, d)),
            confirmed=q.confirmed, add_count=q.sig_adds, proof_adds=q.proof_adds,
            cash=float(q.cash), held=float(q.size)))


def decompose(trade, stops, rules):
    """FIFO lot attribution; stop-to-hard delay and hard-to-open gap never overlap."""
    entry = trade['executions'][0]
    unit = entry['shares'] * abs(trade['fill'] - trade['stop'])
    lots = deque()
    components = dict.fromkeys(COMPONENTS, 0.)
    events = iter(stops)
    fees = added_shares = 0.
    details, adds = [], []
    for e in trade['executions']:
        qty, price = e['shares'], e['price']
        if e['action'] in ('entry', 'add'):
            lots.append([qty, price, e['action'] == 'entry'])
            fees += qty * price * rules['buy_cost']
            if e['action'] == 'add':
                added_shares += qty
                adds.append(dict(day=e['time'], price=price, shares=qty, stop=e['stop'],
                    distance_pct=(price / e['stop'] - 1) * 100,
                    risk_at_stop_r=e['risk_at_stop'] / unit))
            continue
        observed = next(events)
        assert observed['action'] == e['action'] and observed['day'] == e['time']
        assert math.isclose(observed['price'], price, rel_tol=1e-10)
        assert math.isclose(observed['shares'], qty, rel_tol=1e-10)
        fees += qty * price * rules['sell_cost']
        left = qty
        before = dict(components)
        while left > 1e-10 * entry['shares']:
            size, cost, initial = lots[0]
            sold = min(left, size)
            if e['action'] in STOPS:
                line, hard = observed['stop'], observed['hard']
                components['initial_stop' if initial else 'added_stop'] += sold * (line - cost)
                if e['action'] == 'close_stop':
                    components['close_delay'] += sold * (price - line)
                else:
                    components['close_delay'] += sold * (hard - line)
                    components['gap' if e['action'] == 'gap_stop' else 'other'] += sold * (price - hard)
            else:
                components['other'] += sold * (price - cost)
            lots[0][0] -= sold
            left -= sold
            if lots[0][0] <= 1e-10 * entry['shares']:
                lots.popleft()
        details.append(dict(observed, components={k: (components[k]-before[k])/unit for k in COMPONENTS}))
    components['other'] -= fees
    components = {k: v/unit for k, v in components.items()}
    assert not lots and next(events, None) is None
    assert math.isclose(sum(components.values()), trade['r'], abs_tol=1e-7), trade
    assert components['initial_stop'] >= -1.000001
    return dict(code=trade['code'], entry=trade['entry'], exit=trade['exit'], why=trade['why'],
        net_r=trade['r'], pnl=trade['pnl'], closed=trade['why'] != 'end', components=components,
        fees_r=fees/unit, add_count=len(adds), added_initial_multiple=added_shares/entry['shares'],
        risk_budget_r=trade.get('risk_budget', 0)/unit, adds=adds, exits=details)


def summary(rows):
    return dict(losses=distribution([r['net_r'] for r in rows]),
        components={k: dict(n=sum(abs(r['components'][k]) > 1e-10 for r in rows),
                            net_r=sum(r['components'][k] for r in rows)) for k in COMPONENTS},
        reasons=dict(Counter(r['why'] for r in rows)),
        adds={str(n): dict(n=sum(r['add_count'] == n for r in rows),
                          net_r=sum(r['net_r'] for r in rows if r['add_count'] == n))
              for n in sorted({r['add_count'] for r in rows})},
        add_distance_pct=distribution([a['distance_pct'] for r in rows for a in r['adds']]),
        actual_budget_r=distribution([r['risk_budget_r'] for r in rows if r['add_count']]),
        confirmed_delay_r=sum(e['components']['close_delay'] for r in rows for e in r['exits'] if e['confirmed']),
        unconfirmed_delay_r=sum(e['components']['close_delay'] for r in rows for e in r['exits'] if not e['confirmed']))


def replay(A, snap, cfg, label):
    base = R.wf05_engine.Rules(**{k: v for k, v in snap['merge_rules'].items() if k in R.E.RULE_FIELDS})
    selected = snap['picks'] if label == 'v5' else R.P.read(D.FLOW / 'rounds/R029/work/selection-picks-H4.json')['picks']
    picks = {snap['calendar'][int(k)]: v for k, v in selected.items()}
    if label == 'v5':
        book, _, base, metadata = R.wf02_joint.build(A, picks, base)
    else:
        base = R.E.configured_rules(base, R.P.read(D.FLOW / 'rounds/R029/plan.json')['candidates']['H4'])
        book, metadata = D.L.entry_book(A, picks, base)
    rules = R.capital.candidate_rules(base, cfg['capital'], 'L2.8')
    A['_focus_picks'] = picks
    if snap.get('short_mode'):
        book, rules = R.rflow_shorts.build(A, snap['panel'], book, rules, snap['short_mode'], max_daily=snap.get('short_daily_limit', 1))
    observer = StopObserver(A)
    sys.setprofile(observer)
    try:
        account, _ = R.E.simulate(A, book, rules, metadata, snap['end'])
    finally:
        sys.setprofile(None)
    assert not list(differences(S.load(label, 'L2.8')['account'], account)), label
    rows = []
    for trade in account['trades']:
        if trade['side'] > 0:
            row = decompose(trade, observer.events[trade['code'], trade['entry']], asdict(rules))
            row['inside_entry'] = any(g['code'] == trade['code'] and
                snap['calendar'][g['first']] <= trade['entry'] <= snap['calendar'][g['peak']] for g in snap['legs'])
            rows.append(row)
    return rows


def main():
    sys.dont_write_bytecode = True
    directory, snap = D.inputs()
    cfg = R.profile.load(D.FLOW, selection_only=True)
    D.OUT = OUT
    D.guard(directory)
    pins = R.P.read(D.OLD / 'verification.json')['frozen_inputs']
    for name, digest in pins.items():
        assert R.B.sha(directory/name) == digest, name
    A = R.E.market(snap)
    systems = {}
    for label in ('H4', 'v5'):
        rows = replay(A, snap, cfg, label)
        losers = [r for r in rows if r['net_r'] < 0]
        systems[label] = dict(all_longs=len(rows), rows=losers,
            annual={y: summary([r for r in losers if y == 'all' or r['entry'].startswith(y)]) for y in ('2024', '2025', 'all')},
            outside=summary([r for r in losers if not r['inside_entry']]))
        print(label, systems[label]['annual']['all'], flush=True)
    original = R.P.read(D.FLOW / 'rounds/R031_LOOKALIKES/diagnosis.json')
    c = {(r['code'], r['day']): r['net_r'] for r in original['rows']['c']}
    found = {(r['code'], r['entry']): r['net_r'] for r in systems['H4']['rows'] if not r['inside_entry']}
    assert c == found
    for name, digest in pins.items():
        assert R.B.sha(directory/name) == digest, name
    write('diagnosis.json', dict(systems=systems, checks=dict(selection_end=snap['end'],
        exact_baseline_replays=True, every_long_reconciled=True, owner_c_matches=True,
        frozen_inputs=pins, engine_sha256=R.B.sha(R.wf05_engine.simulate.__code__.co_filename),
        source_sha256=R.B.sha(__file__), holdout_used=False, new_data=False,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)))


if __name__ == '__main__':
    main()
