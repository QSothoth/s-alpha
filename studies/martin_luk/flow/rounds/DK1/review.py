"""Verify saved DK1 cash, scores, protection and samples in a separate process."""
from collections import Counter
import gzip
import json
import math


from studies.martin_luk.flow.rounds.DN1 import review as dn_review, run as dn
from studies.trader_replication.contract import Manifest, compare

from .run import ARMS, OUT
from .upstream import open_selection


def samples_for(ledger, x, checks, used):
    traces = dn_review.trace_audit({**ledger, 'arm': 'DN-b'}, x)
    checks['completed_close_decisions'] += sum(map(len, traces.values()))
    notes = {(r['day'], r['ticker']): r for r in ledger['entry_notes']}
    trades = sorted(ledger['trades'], key=lambda r: (r['entry'], r['code'], r['side']))
    setups = set()
    if ledger['arm'] != 'DK-b':
        criteria = [('首个未见多头形态',
                     lambda t: t['side'] > 0 and notes[t['entry'], t['code']]['setup'] not in setups)] * 2
    else:
        criteria = [
            ('多头收盘止损', lambda t: t['side'] > 0 and t['why'] == 'close_stop'),
            ('证实后加仓', lambda t: t['side'] > 0 and any(e['action'] == 'add' for e in t['executions'])),
            ('分批', lambda t: t['side'] > 0 and any(e['action'] == 'trim' for e in t['executions'])),
            ('本人段窗内多头', lambda t: t['side'] > 0 and any(
                t['code'] == g['code'] and g['first_date'] <= t['entry'] <= g['peak_date'] for g in x['snap']['legs'])),
            ('空头三日内止损', lambda t: t['side'] < 0 and t['days'] <= 3 and t['why'] in dn.STOPS),
            ('空头其他', lambda t: t['side'] < 0),
        ]
    samples = []
    for label, need in criteria:
        t = next(t for t in trades if (t['entry'], t['code']) not in used and need(t))
        used.add((t['entry'], t['code']))
        d, j = x['di'][t['entry']], x['ci'][t['code']]
        A = x['A']
        if t['side'] > 0:
            note = notes[t['entry'], t['code']]
            setups.add(note['setup'])
            close_trace = traces[t['code'], t['entry']]
            rank_at = x['days'][d-1]
            signal_at = t['entry']
        else:
            note = dict(setup='EMA21 反抽空头', rank=next(k for k, o in enumerate(x['shorts'][0][d], 1) if o[1] == j),
                        score=float(A['_stage_panel']['turnover'][d-20:d, j].mean()),
                        reason='前夜流动股，曾列 21 日强势前十分位、跌到下行 EMA21 下方，预置反抽触发')
            close_trace = []
            rank_at = signal_at = x['days'][d-1]
        terminal = x['di'][t['exit']]
        focus = {d-1, d, terminal, *(x['di'][e['time']] for e in t['executions'])}
        if t.get('trail_signal'):
            focus.add(x['di'][t['trail_signal']])
        bars = []
        for day in sorted(focus):
            values = [float(A[k][day, j]) for k in ('open', 'high', 'low', 'close', 'e9')]
            bars.append([x['days'][day], *[v if math.isfinite(v) else None for v in values]])
        budget = t.get('risk_budget')
        weight = t['executions'][0]['shares']*t['fill']/(budget/.005) if budget else None
        samples.append(dict(arm=ledger['arm'], label=label, trade=t, note=note, bars=bars,
                            rank_at=rank_at, signal_at=signal_at, weight=weight,
                            stop_check=next((v for v in close_trace if v['signal']), None)))
    return samples


def main():
    with (OUT/'review.json').open('x') as dest, gzip.open(OUT/'ledgers.jsonl.gz', 'rt') as ledger_rows, (
            OUT/'runs.jsonl').open() as official_rows:
        x = open_selection()
        checks = Counter()
        summaries, samples, attribution = {}, [], {}
        used = set()
        max_error = 0.
        for l, r in zip(ledger_rows, official_rows, strict=True):
            ledger, row = json.loads(l), json.loads(r)
            arm, seed, mode, leverage = (row[k] for k in ('arm', 'seed', 'mode', 'leverage'))
            key = arm, seed, mode, leverage
            assert ledger['sha256'] == row['ledger_sha256'] == dn.harness.J.Q.digest([ledger['trades'], ledger['curve']])
            assert ledger['curve']['days'][0] == '2024-01-02' and ledger['curve']['days'][-1] == '2025-12-31'
            assert all('2026' not in d for d in ledger['curve']['days'])
            assert ledger['excluded'] == row['excluded']
            new_per_day = Counter(t['entry'] for t in ledger['trades'])
            assert max(new_per_day.values()) == row['max_daily']
            error, pnl = dn_review.cash_audit(ledger, row, x)
            max_error = max(error, max_error)
            dn_review.score_audit(ledger, row, x)
            stops = dn_review.behavior_audit(ledger, {**row, 'arm': 'DN-b'}, x)
            assert sum(row['setups'].values()) == row['daily_behavior']['long']['n']
            assert dn.period_results(ledger['curve']) == row['periods']
            checks['accounts'] += 1
            if arm == 'DK-b':
                settings = row['settings']
                for t in ledger['trades']:
                    if t['side'] < 0:
                        continue
                    shares = t['executions'][0]['shares']
                    notional = shares*t['fill']
                    equity = t['risk_budget']/.005
                    assert notional <= .015*(equity-notional*settings['buy_cost'])+1e-10
                    additions = [e for e in t['executions'] if e['action'] == 'add']
                    assert len(additions) <= 2
                    for i, e in enumerate(additions):
                        assert x['di'][e['time']]-x['di'][t['entry']] >= 2
                        assert e['price'] >= t['fill']+(i+1)*(t['fill']-t['stop'])
                    checks['dkb_long_probes'] += 1
                    checks['dkb_adds'] += len(additions)
            if mode == 'original' and seed == 0 and leverage != 'L1':
                samples.extend(samples_for(ledger, x, checks, used))
            summaries[key] = row
            attribution[key] = dict(pnl=pnl, stops=stops)
        result = json.loads((OUT/'results.json').read_text())
        assert checks['accounts'] == result['accounts'] + len(result['L1']) == 69
        assert len(samples) == len(used) == 10
        for mode in ('original', 'removed'):
            for arm in ARMS[1:]:
                comparisons = result['comparisons'][mode][arm]
                for seed, recorded in zip(dn.SEEDS, comparisons['pairs'], strict=True):
                    candidate = summaries[arm, seed, mode, 'L1.2' if arm == 'DK-b' else 'L2.8']
                    baseline = summaries['DK0', seed, mode, 'L2.8']
                    checked = compare((Manifest.from_dict(candidate['manifest']), candidate),
                                      (Manifest.from_dict(baseline['manifest']), baseline), lambda r: r['score']['score'])
                    assert recorded == checked
                    checks['pairs'] += 1
        setup_counts = Counter(r['setup'].lower() for r in x['rows'] if r.get('setup'))
        dn.write_row(dest, dict(checks=checks, max_cash_error=max_error, audit_samples=samples, real_setups=setup_counts,
            attribution=[dict(key=key, **v) for key, v in attribution.items()],
            latest=x['days'][-1], earliest=x['days'][0], ledger_rows=len(x['rows'])))
        print(dict(checks), f'cash error {max_error:.3g}', flush=True)


if __name__ == '__main__':
    main()
