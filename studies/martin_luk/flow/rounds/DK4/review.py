"""Independently check frozen round evidence and account ledgers one path at a time."""
from collections import Counter
import gzip
import json
import math
import statistics

from studies.martin_luk.flow.rounds.DK2 import review as dk2_review, run as dk2_run, upstream as dk2
from studies.martin_luk.flow.rounds.DN1 import review as dn_review, run as dn

from .diagnose import OUT, number
from .orders import BASE, POLICIES
from .run import preceding_rows


def check_gates(ledger, row, x):
    A, di, ci = (x[k] for k in ('A', 'di', 'ci'))
    trades = ledger['trades']
    longs = [t for t in trades if t['side'] > 0]
    closed = [t for t in longs if t['why'] != 'end']
    widths, atr_widths = [], []
    above = 0
    for trade in longs:
        fill, stop = trade['fill'], trade['stop']
        d, j = di[trade['entry']], ci[trade['code']]
        p = dn_review.price
        assert trade['days'] == di[trade['exit']]-d
        dn_review.near(fill, p(A, 'close', d, j))
        dn_review.near(stop, min(p(A, 'low', d, j), p(A, 'low', d-1, j)))
        adr = p(A, 'adr', d-1, j)/100
        width = fill-stop
        widths.append(width/fill)
        atr = dn_review.prior_atr(A, d-1, j)
        if atr:
            atr_widths.append(width/atr)
        assert 0 < width/fill <= row['policy']['width_adr']*adr + 1e-12
        above += width/fill > adr + 1e-12
        assert trade['why'] not in ('stop_day0', 'stop', 'gap_stop', 'trail', 'trail_open')
        if trade['why'] == 'close_stop':
            check, exit_day = di[trade['trail_signal']], di[trade['exit']]
            assert d < check < exit_day
            assert all(not p(A, 'open', k, j) > 0 for k in range(check+1, exit_day))
            dn_review.near(trade['executions'][-1]['price'], p(A, 'open', exit_day, j))
        shares = trade['executions'][0]['shares']
        rules = row['settings']
        risk = shares*(fill*(1+rules['buy_cost'])-stop*(1-rules['sell_cost']))
        budget = trade['risk_budget']
        assert risk <= budget + 1e-10
        assert shares*fill <= .30*(budget/.005 - shares*fill*rules['buy_cost']) + 1e-10
        assert all(e['risk_at_stop'] <= budget + 1e-10 for e in trade['executions'] if e['action'] == 'add')
    stats = row['daily_behavior']['long']
    dn_review.near(statistics.fmean(widths), stats['width'])
    dn_review.near(statistics.fmean(atr_widths), stats['width_atr'])
    dn_review.near(sum(t['days'] <= 3 and t['why'] in dn.STOPS for t in closed)/len(closed), stats['stop_rates'][3])
    assert len(longs) == stats['n'] and len(closed) == stats['closed']
    assert row['stop_over_2r'] == sum(t['r'] < -2 and t['why'] in dn.STOPS for t in closed)
    assert dict(Counter(label for label, _ in ledger['setup_labels'])) == row['setups']
    assert max(Counter(t['entry'] for t in trades).values()) == row['max_daily']
    return above


def check_diagnosis(artifact, x, features, flags, counts):
    A, di, ci = (x[k] for k in ('A', 'di', 'ci'))
    for trace in artifact['traces'].values():
        for key, segment in trace['segments'].items():
            j = ci[key.split(':', 1)[0]]
            assert [v['day'] for v in segment['days']] == x['days'][di[segment['start']]:di[segment['midpoint']]+1]
            for row in segment['days']:
                d = di[row['day']]
                p = row['prices']
                for field in ('open', 'high', 'low', 'close'):
                    assert p[field] == number(A[field][d, j])
                assert p['pivot'] == number(A['high'][d-1, j])
                assert p['previous_low'] == number(A['low'][d-1, j])
                assert p['adr'] == number(A['adr'][d-1, j])
                if p['width_adr'] is not None:
                    adr = p['adr']/100
                    dn_review.near((p['close']-min(p['low'], p['previous_low']))/p['close']/adr, p['width_adr'])
                assert int(flags[d, j]) == row['structure_flags']
                if row['pending']['gap_adr'] is not None:
                    gap = p['open']-p['pivot']
                    dn_review.near(gap, row['pending']['gap'])
                    dn_review.near(gap/(float(A['close'][d-1, j])*p['adr']/100), row['pending']['gap_adr'])
                    if row['pending']['gap_atr'] is not None:
                        dn_review.near(gap/float(features['atr'][d, j]), row['pending']['gap_atr'])
                    if row['pending']['resolution'] != 'missing_ohlc':
                        assert ('gap_limit' in row['pending']['reasons']) == (row['pending']['gap_adr'] > 1)
                counts['diagnosis_days'] += 1


def timely_fills(trades, x):
    entries = {(t['code'], x['di'][t['entry']]) for t in trades if t['side'] > 0}
    return sum(any((leg['code'], d) in entries for d in range(leg['first'], (leg['first']+leg['peak'])//2+1))
               for leg in x['snap']['legs'])


def main():
    dn.resources(OUT)
    q = dn.harness.J.Q
    results = json.loads((OUT/'results.json').read_text())
    diagnosis = json.loads((OUT/'diagnosis.json').read_text())
    previous = preceding_rows()
    assert results['diagnosis_sha256'] == q.sha(OUT/'diagnosis.json')
    assert results['baseline_sha256'] == q.sha(dk2.OUT/'runs.jsonl')
    assert all(q.sha(path) == sha for path, sha in results['sources'].items())
    with ((OUT/'review.json').open('x') as dest, (OUT/'runs.jsonl').open() as runs,
          gzip.open(OUT/'ledgers.jsonl.gz', 'rt') as ledgers):
        x = dk2.open_selection()
        f, flags, _ = dk2.prepare(x, None, saved_bands=diagnosis['bands'])
        gate = dk2.gate_for(x)
        checks, attribution, wide, timely, pairs = Counter(), {}, {}, {}, {}
        maximum_error = 0.
        check_diagnosis(diagnosis, x, f, flags, checks)
        for ledger_line, run_line in zip(ledgers, runs, strict=True):
            ledger, row = json.loads(ledger_line), json.loads(run_line)
            arm, seed, mode, lev = (row[k] for k in ('arm', 'seed', 'mode', 'leverage'))
            assert (arm, seed, lev) == (ledger['arm'], ledger['seed'], ledger['leverage'])
            ref = previous[seed, mode, lev]
            assert row['excluded'] == ledger['excluded'] == ref['excluded']
            assert all(row['excluded'].get(t['entry'][:4]) != t['code'] for t in ledger['trades'])
            assert ledger['sha256'] == row['ledger_sha256'] == q.digest([ledger['trades'], ledger['curve']])
            assert ledger['curve']['days'][0] == '2024-01-02' and ledger['curve']['days'][-1] == '2025-12-31'
            if arm == BASE:
                assert ledger['sha256'] == results['parity'][f'{seed}/{mode}/{lev}'] == ref['ledger_sha256']
            err, pnl = dn_review.cash_audit(ledger, row, x)
            maximum_error = max(maximum_error, err)
            dn_review.score_audit(ledger, row, x)
            n_wide = check_gates(ledger, row, x)
            assert dn.period_results(ledger['curve']) == row['periods']
            if lev == 'L2.8':
                pairs[dk2_run.BASE if arm == BASE else arm, seed, mode] = row
                wide.setdefault(f'{mode}/{arm}', []).append(n_wide)
                timely.setdefault(f'{mode}/{arm}', []).append(timely_fills(ledger['trades'], x))
                if seed == 0 and mode == 'original':
                    dk2_review.notes_audit(ledger, x, f, flags, gate, checks)
                    attribution[arm] = pnl
            checks['accounts'] += 1
        assert checks['accounts'] == 69 and len(pairs) == results['accounts'] == 66
        assert dk2_run.comparisons(pairs, list(POLICIES)) == results['comparisons']
        dn.write_row(dest, dict(checks=checks, max_equity_error=maximum_error,
                               attribution=attribution, wide=wide, timely_fills=timely))
        print(checks, 'max equity error', maximum_error, flush=True)


if __name__ == '__main__':
    main()
