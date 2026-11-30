"""Check saved EX8 accounts, split identities and risk-pool records without replay."""
from collections import defaultdict
import csv
from dataclasses import replace
import json
from math import fsum, isclose

from studies.trader_replication.contract import Manifest, Timing, compare
from studies.martin_luk.flow.rounds.EX7.accounts import ex1

from .split import ARMS, JOBS, LEVELS, OUT, PARTS, Q, ledgers, read


def risk_occupancy():
    positions = defaultdict(list)
    with (JOBS/'ex7/risk-holdings.csv').open() as stream:
        for row in csv.DictReader(stream):
            positions[row['leverage'], row['id']].append(row)
    totals, outside_trials = defaultdict(float), defaultdict(float)
    with (JOBS/'ex7/risk-orders.csv').open() as stream:
        for row in csv.DictReader(stream):
            lev = row['leverage']
            holdings = positions.pop((lev, row['id']))
            for pos in holdings:
                assert (pos['day'], pos['phase'], pos['order']) == (row['day'], row['phase'], row['code'])
                assert isclose(float(pos['risk_pct']), float(pos['risk']) / float(row['equity']))
            used = fsum(float(pos['risk_pct']) for pos in holdings)
            assert isclose(used, float(row['used']), abs_tol=1e-12)
            totals[lev] += used
            outside_trials[lev] += fsum(float(pos['risk_pct']) for pos in holdings
                                       if pos['in_leg'] == pos['confirmed'] == 'False')
    assert not positions
    return {lev: outside_trials[lev] / totals[lev] for lev in LEVELS}


def check_split(split, oracle, saved):
    comparisons, interaction = {}, {}
    for lev in LEVELS:
        for pool in ('L0', 'full'):
            panels = {arm: {r['key']: r for r in split['segments'][f'{arm}/{pool}/{lev}']}
                      for arm in ARMS}
            anchor = panels['C1']
            assert len(anchor) == 28 and all(p.keys() == anchor.keys() for p in panels.values())
            common = [key for key in anchor if all(p[key]['c1_peak_value'] > 0. for p in panels.values())]
            raw, fixed_peak_value = {}, {}
            for arm, rows in panels.items():
                raw[arm] = fsum(-r['c1_post'] for r in rows.values())
                fixed_peak_value[arm] = fsum(
                    -rows[key]['c1_post'] / rows[key]['c1_peak_value'] * anchor[key]['c1_peak_value']
                    for key in common)
                for row in rows.values():
                    pre = fsum(row['parts'].get(k, 0.) for k in PARTS[:-1])
                    assert isclose(pre, row['o2_pre'] - row['c1_pre'], abs_tol=1e-10)
                    assert isclose(row['parts']['C'], row['o2_post'] - row['c1_post'], abs_tol=1e-10)
                    assert isclose(fsum(row['weights'].values()), row['weight_o2']-row['weight_c1'],
                                   abs_tol=1e-10)
            interaction[f'{pool}/{lev}'] = dict(raw=raw, fixed_peak_value=fixed_peak_value, common=common)
            reference = saved['C1', pool, lev]
            for arm in ARMS[:-1]:
                comp = ex1.compare_row(saved[arm, pool, lev], reference)
                # Match the archived contracts and keep a diagnostic even for a matched full-pool pair.
                comparisons[f'{arm}/{pool}/{lev}'] = dict(comp, kind='diagnostic', delta=None)
            if lev == 'L2.8':
                manifest = Manifest.from_dict(reference['manifest'])
                hindsight = replace(manifest, tool='ORC1',
                    pool={'id': 'ORC1-28-frozen-segments-and-dated-shorts', 'kind': 'hindsight'},
                    hints={'tickets': True, 'dates': True}, seeds=None,
                    timing=Timing(paths=(Timing('prior_close', 'prior_close', 'open'),
                                         Timing('close', 'prior_close', 'close', 'preclose'))),
                    code=Q.sha(JOBS/'orc1/run.py'))
                comp = compare((hindsight, oracle['arms']['2.8']['O2']['score']['score']),
                               (manifest, reference['score']['score']), float)
                assert comp['kind'] == 'diagnostic' and comp['delta'] is None
                comparisons[f'O2/{pool}/{lev}'] = comp
    return comparisons, interaction


def main():
    split = read(OUT/'split.json')
    completed = read(OUT/'results.json')
    assert Q.sha(OUT/'split.json') == completed['split_sha256']
    assert all(Q.sha(path) == digest for path, digest in (split['inputs'] | completed['sources']).items())
    oracle = read(JOBS/'orc1/results.json')
    historical, runs = ({}, {})
    for target, path in ((historical, JOBS/'ex5/runs.jsonl'), (runs, OUT/'runs.jsonl')):
        with path.open() as stream:
            for row in map(json.loads, stream):
                if row['seed'] == 0:
                    target[row['arm'], row['pool'], row['leverage']] = row
    count = adds = attempts = 0
    for ledger in ledgers(OUT/'ledgers.jsonl.gz', tuple(completed['thresholds'])):
        arm, pool, lev = (ledger[k] for k in ('arm', 'pool', 'leverage'))
        row = runs[arm, pool, lev]
        assert row['ledger_sha256'] == ledger['sha256']
        attempts += row['verification']['attempts']
        fills = sum(e['action'] == 'add' for t in ledger['trades'] for e in t['executions'])
        assert fills == row['proof'].get('filled', 0)
        adds += fills
        count += 1
        assert row['comparison']['kind'] == 'diagnostic' and row['comparison']['delta'] is None
        assert row['comparison']['candidate'] == row['score']['score']
        assert row['comparison']['reference'] == runs['C1', pool, lev]['score']['score']
        if arm == 'C1':
            old = historical[arm, pool, lev]
            assert all(row[k] == old[k] for k in ('ledger_sha256', 'score', 'captures', 'capital'))
    assert count == len(runs) == 16
    for lev in LEVELS:
        triggers = {arm for (arm, pool, level), row in runs.items() if pool == 'L0' and level == lev
                    and row['comparison']['candidate'] >= row['comparison']['reference'] + 3.}
        assert set(completed['pairs'][lev]) == triggers == set()
    comparison, interaction = check_split(split, oracle, historical)
    baseline = read(JOBS/'ex6/baseline.json')['baselines']['L2.8']['ledger']
    cases = [r for r in split['segments']['C1/L0/L2.8'] if 'case_path' in r]
    for case in cases:
        trade = case['case_trade']
        peak = next(d for d in case['case_path'] if d['day'] == case['peak'])
        close = trade['executions'][-1]
        assert close['action'] == 'close_stop'
        assert peak['shares'] == close['shares']
        base = baseline['curve']['equity'][baseline['curve']['days'].index('2024-12-31')]
        net = (close['price'] * (1 - oracle['costs']['sell_cost']) - peak['close']) * peak['shares'] / base
        assert isclose(net, case['c1_post'], abs_tol=1e-10)
    assert len(cases) == 2
    return dict(comparison=comparison, interaction=interaction, risk_outside_unconfirmed=risk_occupancy(),
                cases=[c['key'] for c in cases], accounts=count, attempts=attempts, adds=adds,
                max_cash_error=max(r['cash_error'] for r in runs.values()))


if __name__ == '__main__':
    result = main()
    with (OUT/'verification.json').open('x') as stream:
        json.dump(result, stream, ensure_ascii=False, allow_nan=False, indent=2)
    print(result['accounts'], result['attempts'], result['adds'], result['max_cash_error'])
