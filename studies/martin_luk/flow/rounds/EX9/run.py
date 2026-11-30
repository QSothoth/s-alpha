"""Run the three preregistered risk limits on the frozen C1 accounts."""
from collections import Counter, defaultdict
from dataclasses import replace
import gzip
from pathlib import Path
from statistics import fmean, stdev
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.EX3.review import annual_concentration
from studies.martin_luk.flow.rounds.EX7.diagnose import annual_entries
from studies.trader_replication import system

from .funnel import JOBS, OUT, Q, accounts, read

ROOT = Path(__file__).resolve().parent
RISK = {'C1': .01, 'R2': .02, 'R3': .03, 'RFree': None}
LEVELS = ('L2.8', 'L1')
SEEDS = accounts.dn.SEEDS


def compare(candidate, reference):
    comparison = accounts.ex1.compare_row(candidate, reference)
    if comparison['kind'] != 'diagnostic':
        comparison = dict(comparison, kind='diagnostic', delta=None,
                          reasons=[*comparison['reasons'], 'EX9 frozen seed-0 full-pool appendix'])
    assert comparison['delta'] is None
    return comparison


def inspect(row, ledger, context, opening_limits):
    fills = defaultdict(list)
    attempts = Counter()
    for trade in ledger['trades']:
        if trade['side'] < 0:
            continue
        fills[trade['code']].append(trade)
    segment_days = accounts.segment_days(context)
    for event in ledger['proof_attempts']:
        if event['status'] == 'filled' and (event['code'], event['day']) in segment_days:
            attempts[event['stage']] += 1
    timely, timely_weight = 0, 0
    for key, segment in opening_limits.items():
        timely_fill = any(segment['start'] <= t['entry'] <= segment['peak']
                          and t['fill'] <= segment['remaining_half']
                          for t in fills[segment['code']])
        timely += timely_fill
        timely_weight += timely_fill and (row['captures'][key]['max_weight'] or 0.) >= .10
    outside, _ = annual_entries(context, row, ledger)
    return dict(timely=timely, timely_weight=timely_weight, segment_adds=dict(attempts),
                outside=outside, concentration=annual_concentration(ledger))


def verify_limits(ledger, row):
    cap = row['proof_policy']['risk_fraction']
    settings = row['settings']
    actual = []
    for trade in ledger['trades']:
        for e in trade['executions']:
            if e['action'] != 'add':
                continue
            assert e['weight_after'] <= min(.30, e['target']) + 1e-10
            assert e['gross_after'] <= settings['max_gross'] + 1e-10
            assert e['price'] > max(e['basis_before'], e['stop'])
            risk = e['risk_at_stop'] / e['equity_after']
            if cap is not None:
                assert risk <= cap + 1e-10
            actual.append(risk)
    assert len(actual) == row['proof'].get('filled', 0)
    return dict(max_risk=max(actual, default=None), over_1pct=sum(v > .01 + 1e-10 for v in actual))


def run(runs, results, saved):
    prereg = ROOT/'PREREG_CN.md'
    funnel_path = OUT/'funnel.json'
    funnel_hash = Q.sha(funnel_path)
    assert funnel_hash in prereg.read_text()
    funnel = read(funnel_path)
    assert all(Q.sha(file) == checksum for file, checksum in funnel['sources'].items())
    assert funnel['target'] == max(funnel['combined'], key=lambda k: funnel['combined'][k]['weight_days'])
    assert funnel['target'] == 'add_risk'
    reference = read(JOBS/'ex6/baseline.json')
    oracle = read(JOBS/'orc1/results.json')
    opening_limits = {s['key']: dict(s, remaining_half=(s['prev_close']*s['peak_close'])**.5)
                      for s in oracle['prices']}
    assert len(opening_limits) == 28 and oracle['cutoff'] == '2025-12-31'
    source_files = {str(Path(p).resolve().relative_to(Path.cwd())) for p in (
        __file__, accounts.__file__, system.__file__, prereg, ROOT/'test_timing.py',
        ROOT.parent/'EX5/review.py', ROOT.parent/'EX7/diagnose.py')}
    sources = {path: Q.sha(path) for path in sorted(set(reference['sources']) | source_files)}
    source = Q.digest(sources)
    book = accounts.Accounts()
    assert book.context['pins'] == reference['pins'] == funnel['pins']
    assert len(book.context['codes']) == 3433
    Q.OUT = OUT
    written = {}

    def replay(arm, pool, lev, seed=0, mask=None):
        policy = replace(accounts.ex5.A1, risk_fraction=RISK[arm])
        with patch.dict(accounts.ex5.PROOFS, C1=policy):
            row, ledger = book.play(arm, pool, lev, source, seed=seed, mask=mask)
        assert row['manifest']['seeds'] == (seed,)
        row['manifest']['tool'] = 'EX9'
        index = arm, pool, lev, seed
        assert index not in written
        baseline = row if arm == 'C1' else written['C1', pool, lev, seed]
        row['comparison'] = compare(row, baseline)
        row['add_limits'] = verify_limits(ledger, row)
        assert row['max_daily'] <= 6 and row['max_holdings'] <= 15
        if seed == 0:
            context = book.local if pool == 'L0' else book.context
            row['diagnosis'] = inspect(row, ledger, context, opening_limits)
            if arm == 'C1' and pool == 'L0':
                original = reference['baselines'][lev]['row']
                for key in ('ledger_sha256', 'annual', 'capital', 'proof'):
                    assert row[key] == original[key]
        written[index] = {key: row[key] for key in ('manifest', 'score', 'comparison')}
        accounts.dn.write_row(runs, row)
        accounts.dn.write_row(saved, ledger)
        return row['comparison']

    for lev in LEVELS:
        for arm in RISK:
            replay(arm, 'L0', lev)

    pairs = {}
    columns, original = zip(*[(j, book.context['ci'][str(code)])
                              for j, code in enumerate(book.local['A']['codes'])
                              if str(code) in book.context['ci']], strict=True)
    for lev in LEVELS:
        eligible = {}
        for arm in tuple(RISK)[1:]:
            measure = written[arm, 'L0', lev, 0]['comparison']
            if measure['candidate'] >= measure['reference'] + 3.:
                eligible[arm] = {0: measure}
        pairs[lev] = {}
        if not eligible:
            continue
        for seed in SEEDS[1:]:
            raw = np.random.default_rng(1000 + seed).random(book.context['A']['close'].shape) < .02
            mask = np.zeros(book.local['A']['close'].shape, bool)
            mask[:, columns] = raw[:, original]
            del raw
            replay('C1', 'L0', lev, seed, mask)
            for arm in eligible:
                eligible[arm][seed] = replay(arm, 'L0', lev, seed, mask)
        for arm, by_seed in eligible.items():
            gaps = [m['candidate'] - m['reference'] for m in by_seed.values()]
            pairs[lev][arm] = dict(compared=by_seed, mean=fmean(gaps), se=stdev(gaps)/len(gaps)**.5,
                                  positive=sum(gap > 0. for gap in gaps))

    for lev in LEVELS:
        for arm in RISK:
            replay(arm, 'full', lev)
    accounts.dn.write_row(results, dict(pairs=pairs, account_count=len(written), risk=RISK, sources=sources,
        fingerprint=source, funnel_sha256=funnel_hash, segment_source_sha256=Q.sha(JOBS/'orc1/results.json'),
        pins=book.context['pins'], rss_mib=accounts.ex5.resources(OUT)))


if __name__ == '__main__':
    accounts.ex5.resources(OUT)
    with ((OUT/'runs.jsonl').open('x') as runs, (OUT/'results.json').open('x') as results,
          gzip.open(OUT/'ledgers.jsonl.gz', 'xt', compresslevel=3) as saved):
        run(runs, results, saved)
