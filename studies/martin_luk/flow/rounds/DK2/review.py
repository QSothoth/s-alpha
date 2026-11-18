"""Reconstruct DK2 cash and behavior from the saved executions."""
from collections import Counter, defaultdict
import gzip
from hashlib import blake2b
import json
import math

import numpy as np

from studies.martin_luk.flow.rounds.DK1.structure import FACTORS, legacy_setup
from studies.martin_luk.flow.rounds.DN1 import review as dn_review, run as dn
from studies.trader_data.symbols import match

from . import upstream
from .run import BASE, comparisons
from .upstream import OUT


def signal_ceiling(x, f, flags):
    names = ('ep', 'pullback')
    counts = {name: Counter(raw=0, after_filter=0, within_dnb_width=0, outside_legacy_shape=0)
              for name in names}
    gate = upstream.gate_for(x)
    A = gate.A
    for d, day in enumerate(x['days']):
        if day < '2024-01-02':
            continue
        pool = set(gate.eligible(d, True)) | gate.x['native'][d].keys()
        old = set(gate.shape(d, list(pool)))
        for name in names:
            ids = [j for j in np.flatnonzero(f[name][d]) if j in pool]
            kept = [j for j in ids if flags[d, j] == 15]
            counts[name]['raw'] += len(ids)
            counts[name]['after_filter'] += len(kept)
            counts[name]['outside_legacy_shape'] += sum(j not in old for j in kept)
            for j in kept:
                order = ((0, (0, d, gate.codes[j])), j, 1, None, None, 'js1_close', None, None, .30, 1.)
                counts[name]['within_dnb_width'] += dn.long_order(A, d, order, 'ema', 1) is not None
    return counts


def notes_audit(ledger, x, f, flags, gate, checks):
    traces = dn_review.trace_audit({**ledger, 'arm': 'DN-b'}, x)
    checks['line_decisions'] += sum(map(len, traces.values()))
    notes = {(n['day'], n['ticker']): n for n in ledger['entry_notes']}
    arm = ledger['arm']
    rank_rows = defaultdict(list)
    samples = []
    for trade in ledger['trades']:
        day, code = trade['entry'], trade['code']
        d, j = x['di'][day], x['ci'][code]
        factor_values = [float(v) if math.isfinite(v) else None for v in f['factors'][:, d, j]]
        factor_hits = {name: bool(flags[d, j] & (1 << i)) for i, name in enumerate(FACTORS)}
        if trade['side'] > 0:
            note = notes[day, code]
            assert note['factors'] == dict(zip(FACTORS, factor_values, strict=True))
            assert note['hits'] == factor_hits
            score = float(gate.scores[d-1, j])
            assert note['score'] == (score if math.isfinite(score) else None)
            if arm != BASE:
                assert all(note['hits'].values())
                tie = blake2b(code.encode(), digest_size=8).digest()
                rank_rows[day, note['batch']].append((note['rank'], -(note['score'] if note['score'] is not None
                                                                    else -math.inf), tie))
            if note['source'] == 'pending':
                assert trade['kind'].startswith('js1_pending') and note['setup'] == 'breakout'
            elif note['added_shapes']:
                assert arm == 'DK2-b'
                observed = [name for name, attr in (('EP', 'ep'), ('pullback', 'pullback')) if f[attr][d, j]]
                assert observed == note['added_shapes'] and note['setup'] == observed[0]
            else:
                normalized = note['source'] if note['source'] in ('EP', 'pullback', 'breakout') else 'other'
                assert note['source'] == legacy_setup(gate, d, j) and note['setup'] == normalized
            checks['long_entry_notes'] += 1
        else:
            rank = next(k for k, e in enumerate(x['shorts'][0][d], 1) if e[1] == j)
            score = float(x['A']['_stage_panel']['turnover'][d-20:d, j].mean())
            note = dict(score=score, setup='short', source='EMA21', rank=rank, batch=None,
                        added_shapes=[], factors=dict(zip(FACTORS, factor_values, strict=True)), hits=factor_hits)
        signal = next((item for item in traces.get((code, day), []) if item['signal']), None)
        if signal:
            signal = {**signal, 'close': float(x['A']['close'][x['di'][signal['day']], j])}
        samples.append(dict(arm=arm, trade=trade, note=note, signal=signal,
                            prior=x['days'][d-1], bar=[float(x['A'][k][d, j]) for k in ('open', 'high', 'low', 'close')]))
    for bucket in rank_rows.values():
        ordered = [item[1:] for item in sorted(bucket)]
        assert ordered == sorted(ordered), bucket
        checks['rank_pairs'] += max(0, len(ordered)-1)
        checks['exact_score_pairs'] += sum(a[0] == b[0] for a, b in zip(ordered, ordered[1:]))
    return sorted(samples, key=lambda item: (item['trade']['entry'], item['trade']['code']))


def choose_samples(by_arm):
    chosen, used = [], set()

    def select(arm, predicate, count=1):
        for sample in by_arm.get(arm, ()):
            if count == 0:
                break
            trade = sample['trade']
            key = trade['entry'], trade['code'], trade['side']
            if key not in used and predicate(sample):
                chosen.append(sample)
                used.add(key)
                count -= 1

    for src in ('added', 'overlap'):
        for setup in ('EP', 'pullback'):
            select('DK2-b', lambda r: r['note']['source'] == src and r['note']['setup'] == setup)
    long = lambda r: r['trade']['side'] > 0
    select('DK2-a', long, 3)
    select(BASE, long, 2)
    select(BASE, lambda r: r['trade']['side'] < 0)
    for arm in ('DK2-b', 'DK2-a', BASE):
        select(arm, long, 10-len(chosen))
    assert len(chosen) == 10
    return chosen


def main():
    dn.resources(OUT)
    result = json.loads((OUT/'results.json').read_text())
    with ((OUT/'review.json').open('x') as dest, gzip.open(OUT/'ledgers.jsonl.gz', 'rt') as ledgers,
          (OUT/'runs.jsonl').open() as runs):
        x = upstream.open_selection()
        f, flags, _ = upstream.prepare(x, None, saved_bands=result['bands'])
        gate = upstream.gate_for(x)
        checks, summaries, by_arm, attribution, removed = Counter(), {}, {}, {}, {}
        own = {code for row in x['rows'] if (code := match(row['ticker'], x['codes'])) is not None}
        max_error = 0.
        for line, details in zip(ledgers, runs, strict=True):
            ledger, row = json.loads(line), json.loads(details)
            arm, seed, mode, leverage = (row[k] for k in ('arm', 'seed', 'mode', 'leverage'))
            assert ledger['sha256'] == row['ledger_sha256'] == dn.harness.J.Q.digest([ledger['trades'], ledger['curve']])
            assert ledger['curve']['days'][0] == '2024-01-02' and ledger['curve']['days'][-1] == '2025-12-31'
            assert ledger['excluded'] == row['excluded']
            if mode == 'removed':
                assert removed[seed] == ledger['excluded']
                assert all(ledger['excluded'][t['entry'][:4]] != t['code'] for t in ledger['trades'])
            elif leverage == 'L2.8' and arm == BASE:
                removed[seed] = dn.excluded_codes(ledger['trades'], own)
            error, pnl = dn_review.cash_audit(ledger, row, x)
            dn_review.score_audit(ledger, row, x)
            dn_review.behavior_audit(ledger, {**row, 'arm': 'DN-b'}, x)
            assert dn.period_results(ledger['curve']) == row['periods']
            assert Counter(tag[0] for tag in ledger['setup_labels']) == row['setups']
            assert Counter(tag[1] for tag in ledger['setup_labels']) == row['setup_sources']
            assert sum(row['setups'].values()) == len(ledger['trades'])
            assert max(Counter(t['entry'] for t in ledger['trades']).values()) == row['max_daily']
            if leverage == 'L2.8':
                summaries[arm, seed, mode] = row
                if seed == 0 and mode == 'original':
                    by_arm[arm] = notes_audit(ledger, x, f, flags, gate, checks)
                    attribution[arm] = pnl
            max_error = max(max_error, error)
            checks['accounts'] += 1
        assert checks['accounts'] == result['accounts'] + len(result['L1'])
        assert comparisons(summaries, result['active']) == result['comparisons']
        samples = choose_samples(by_arm)
        dn.write_row(dest, dict(checks=checks, max_cash_error=max_error, attribution=attribution, samples=samples,
                               signal_ceiling=signal_ceiling(x, f, flags)))
        print(dict(checks), f'cash error {max_error:.3g}', flush=True)


if __name__ == '__main__':
    main()
