"""Audit the frozen H4 and v5 capital paths without changing execution."""
import argparse
from collections import Counter, defaultdict
from dataclasses import asdict
import json
import math
from pathlib import Path
import resource
import sys

import numpy as np

from studies.martin_luk.flow import r029_diagnose as D
from studies.martin_luk.flow.flowfix_20261113 import differences

R = D.R
OLD = D.OUT
OUT = D.FLOW / 'rounds/R030_SCALE'


def write(path, value):
    D.OUT = OUT
    D.write(path, value)


def guard(directory):
    D.OUT = OUT
    D.guard(directory)


def replay(leverage):
    directory, snap = D.inputs()
    cfg = R.profile.load(D.FLOW, selection_only=True)
    guard(directory)
    for name, digest in R.P.read(D.OLD / 'verification.json')['frozen_inputs'].items():
        assert R.B.sha(directory / name) == digest, name
    A = R.E.market(snap)
    base = R.wf05_engine.Rules(**{k: v for k, v in snap['merge_rules'].items() if k in R.E.RULE_FIELDS})
    change = R.P.read(OLD / 'plan.json')['candidates']['H4']
    rules = R.capital.candidate_rules(R.E.configured_rules(base, change), cfg['capital'], leverage)
    selected = R.P.read(OLD / 'work/selection-picks-H4.json')['picks']
    assert selected == R.P.read(D.OLD / 'work/selection-picks-L4.json')['picks']
    picks = {snap['calendar'][int(k)]: v for k, v in selected.items()}
    A['_focus_picks'] = picks
    book, metadata = D.L.entry_book(A, picks, rules)
    if snap.get('short_mode'):
        book, rules = R.rflow_shorts.build(A, snap['panel'], book, rules, snap['short_mode'],
                                         max_daily=snap.get('short_daily_limit', 1))
    observer = D.SizingObserver(A)
    sys.settrace(observer)
    try:
        account, track = R.E.simulate(A, book, rules, metadata, snap['end'])
    finally:
        sys.settrace(None)
    expected_path = OLD / ('work/selection-account-H4.json' if leverage == 'L2.8'
                           else f'work/report-account-H4-{leverage}.json')
    expected = R.P.read(expected_path)
    assert not list(differences(expected['candidate' if leverage == 'L2.8' else 'account'], account))
    measured, _ = R.E.measured_record(A, dict(snap, picks=selected), picks, rules, book, account, snap['legs'], cfg)
    evidence = R.P.read(OLD / 'evidence.json')['H4']
    if leverage != 'L2.8':
        evidence = evidence['profiles'][leverage]
    assert not list(differences(evidence['measured']['annual'], measured['annual']))
    write(OUT / f'work/H4-{leverage}.json', dict(account=account, track=track, rules=asdict(rules),
        opens=observer.opens, adds=observer.adds, measured=measured,
        score=R.scoring.match_score(measured, cfg), matches_R029=True,
        source_sha256=R.B.sha(__file__), engine_sha256=R.B.sha(R.wf05_engine.simulate.__code__.co_filename),
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024))
    print('H4', leverage, 'exact replay', len(account['trades']), flush=True)


def identity(trade):
    return trade['code'], trade['entry'], trade['side']


def annual_trades(A, account, rules, year):
    """Attribute only cash flows and marks through the requested year end."""
    days = list(map(str, A['days']))
    di = {d: i for i, d in enumerate(days)}
    ci = {str(c): j for j, c in enumerate(A['codes'])}
    result = {}
    for trade in account['trades']:
        if trade['entry'][:4] > year or trade['exit'][:4] < year:
            continue
        events = defaultdict(list)
        for event in trade['executions']:
            if event['action'] != 'end':
                events[event['time']].append(event)
        shares = mark = 0.
        last_price = None
        total = 0.
        for d in range(di[trade['entry']], min(di[trade['exit']], di[year + '-12-31']) + 1):
            day, cash = days[d], 0.
            side = trade['side']
            if side < 0 and shares:
                cash -= rules['borrow_rate'] / 252 * shares * last_price
            for event in events[day]:
                buying = event['action'] in ('entry', 'add')
                shares += event['shares'] * (1 if buying else -1)
                cost = rules['buy_cost'] if (side > 0) == buying else rules['sell_cost']
                cash += (-side if buying else side) * event['shares'] * event['price']
                cash -= cost * event['shares'] * event['price']
            if abs(shares) < 1e-10:
                shares = 0.
            price = float(A['close'][d, ci[trade['code']]])
            if math.isfinite(price):
                last_price = price
            current = side * shares * last_price if shares else 0.
            if day.startswith(year):
                total += cash + current - mark
            mark = current
        result[identity(trade)] = dict(code=trade['code'], entry=trade['entry'], side=trade['side'],
            pnl=total, exit=min(trade['exit'], year + '-12-31'),
            executions=[e for e in trade['executions'] if e['time'][:4] <= year and e['action'] != 'end'])
    return result


def load(label, lev):
    if label == 'H4':
        return R.P.read(OUT / f'work/H4-{lev}.json')
    return R.P.read(OLD / f'work/diagnostic-v5-{lev}.json')


def analyse():
    directory, snap = D.inputs()
    guard(directory)
    A = R.E.market(snap)
    result = {'systems': {}, 'comparisons': {}}
    for label in ('H4', 'v5'):
        profiles = {}
        annual = {}
        for lev in ('L1', 'L2', 'L2.8'):
            saved = load(label, lev)
            account, track, rules = saved['account'], saved['track'], saved['rules']
            daily = D.daily_rows(A, account, rules)
            np.testing.assert_allclose([r['gross'] for r in daily], track['gross'], rtol=1e-8, atol=1e-8)
            assert [r['positions'] for r in daily] == track['open']
            rows = [r for r in daily if r['day'].startswith('2024')]
            trades = annual_trades(A, account, rules, '2024')
            annual[lev] = trades
            net = rows[-1]['equity'] - 1
            forced = [dict(code=t['code'], entry=t['entry'], side=t['side'], **e)
                for t in account['trades'] for e in t['executions']
                if e['time'].startswith('2024') and e['action'] in ('margin_call', 'gross')]
            calls = [c for c in track.get('margin_calls', []) if c['signal_day'].startswith('2024')]
            opens = [o for o in saved['opens'] if o['day'].startswith('2024')]
            profiles[lev] = dict(net=net, trading_pnl=sum(t['pnl'] for t in trades.values()),
                financing_residual=net-sum(t['pnl'] for t in trades.values()),
                mean_gross=float(np.mean([r['gross'] for r in rows])), peak_gross=max(r['gross'] for r in rows),
                mean_positions=float(np.mean([r['positions'] for r in rows])),
                margin_calls=calls, forced_sales=forced, rules=rules,
                requested_risk=float(np.mean([o['frac'] for o in opens if o['side'] > 0 and o['filled']])),
                entries_binding=Counter(k for o in opens if o['filled'] for k in o.get('binding', [])),
                entry_attempts=Counter(a['reason'] for a in account['attempts'] if a['day'].startswith('2024')))
            write(OUT / f'daily-{label}-{lev}.json', daily)
            write(OUT / f'trades-2024-{label}-{lev}.json', list(trades.values()))
        comparisons = []
        for lev in ('L2', 'L2.8'):
            low, high = annual['L1'], annual[lev]
            diffs = [dict(identity=list(k), L1=low.get(k), leveraged=high.get(k),
                          delta=high.get(k, {}).get('pnl', 0)-low.get(k, {}).get('pnl', 0))
                     for k in low.keys() | high.keys()]
            diffs.sort(key=lambda r: (-abs(r['delta']), r['identity']))
            groups = {}
            for group, keys in [('common', low.keys() & high.keys()),
                                ('L1_only', low.keys()-high.keys()), ('leveraged_only', high.keys()-low.keys())]:
                subset = [r for r in diffs if tuple(r['identity']) in keys]
                groups[group] = dict(n=len(subset), delta=sum(r['delta'] for r in subset),
                    positive=sum(r['delta'] for r in subset if r['delta'] > 0),
                    negative=sum(r['delta'] for r in subset if r['delta'] < 0))
            left = load(label, 'L1')['account']
            right = load(label, lev)['account']
            def event_map(ac):
                events = defaultdict(list)
                for t in ac['trades']:
                    for e in t['executions']:
                        if e['time'] < '2025' and e['action'] != 'end':
                            events[e['time']].append((identity(t), e))
                return {day: sorted(rows, key=lambda r: (r[0], r[1]['action'])) for day, rows in events.items()}
            le, he = event_map(left), event_map(right)
            first = next(day for day in sorted(le.keys() | he.keys()) if list(differences(le.get(day), he.get(day))))
            financing = profiles[lev]['financing_residual']-profiles['L1']['financing_residual']
            assert math.isclose(sum(r['delta'] for r in diffs)+financing,
                                profiles[lev]['net']-profiles['L1']['net'], abs_tol=1e-8)
            comparison = dict(leverage=lev, first_day=first, first_L1=le.get(first), first_leveraged=he.get(first),
                trade_differences=diffs, groups=groups, financing_delta=financing,
                net_delta=profiles[lev]['net']-profiles['L1']['net'],
                top2_negative=sum(sorted(r['delta'] for r in diffs)[:2]),
                top10_negative=sum(sorted(r['delta'] for r in diffs)[:10]))
            comparisons.append(comparison)
        result['systems'][label] = profiles
        result['comparisons'][label] = comparisons
    result['checks'] = dict(all_daily_gross_and_positions_match=True, annual_pnl_reconciles=True,
        end='2025-12-31', new_data=False, holdout_used=False,
        source_sha256=R.B.sha(__file__), peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)
    write(OUT / 'diagnosis.json', result)
    for label, comparisons in result['comparisons'].items():
        for row in comparisons:
            print(label, row['leverage'], row['first_day'], row['groups'], flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument('action', choices=('replay', 'analyse'))
    parser.add_argument('--leverage', choices=('L1', 'L2', 'L2.8'))
    args = parser.parse_args()
    if args.action == 'replay':
        if args.leverage is None:
            parser.error('replay requires --leverage')
        replay(args.leverage)
    else:
        analyse()
