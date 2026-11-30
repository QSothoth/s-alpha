"""Replay the preregistered proof thresholds on C1 with paired subset and full-pool diagnostics."""
from collections import Counter, defaultdict
from dataclasses import replace
import gzip
from math import fsum, isclose
from pathlib import Path
from statistics import fmean, stdev
from unittest.mock import patch

import numpy as np

from studies.trader_replication import system
from studies.martin_luk.flow.rounds.EX3.review import annual_concentration
from studies.martin_luk.flow.rounds.EX5 import review as exit_review
from studies.martin_luk.flow.rounds.EX7 import accounts
from studies.martin_luk.flow.rounds.EX7.diagnose import annual_entries

from .split import Bars, JOBS, LEVELS, OUT, Q, ex5, read, summarize

ROOT = Path(__file__).resolve().parent
THRESHOLDS = {'C1': (), 'F1': (.5, 2.), 'F2': (1., 1.5), 'F3': (.5, 1.)}
SEEDS = accounts.dn.SEEDS


def diagnostics(row, ledger, context, bars, oracle):
    segments = summarize(ledger, bars, oracle['prices'], oracle['arms']['2.8']['O2'],
                         oracle['costs'])
    fills = defaultdict(list)
    for trade in ledger['trades']:
        if trade['side'] > 0:
            fills[trade['code']].append(trade)
    segment_days = accounts.segment_days(context)
    annual_proofs = Counter()
    timely = Counter()
    for event in ledger['proof_attempts']:
        if event['status'] == 'filled' and (event['code'], event['day']) in segment_days:
            annual_proofs[event['day'][:4]] += 1
    for leg in oracle['prices']:
        timely[leg['start'][:4]] += any(
            leg['start'] <= trade['entry'] <= leg['peak']
            and trade['fill'] <= (leg['prev_close'] * leg['peak_close'])**.5
            for trade in fills[leg['code']])
    weight_days = fsum(seg['weight_c1'] for seg in segments)
    assert isclose(weight_days, row['capital']['segment_weight_days'], abs_tol=1e-8)
    outside, _ = annual_entries(context, row, ledger)
    return dict(weight_days=weight_days, timely=dict(timely), inside_adds=dict(annual_proofs),
                segments=segments, outside=outside, concentration=annual_concentration(ledger))


def collect(out, results, ledger_stream):
    prereg = ROOT/'PREREG_CN.md'
    split_path = OUT/'split.json'
    split_sha = Q.sha(split_path)
    assert split_sha in prereg.read_text()
    split = read(split_path)
    assert (split['target'], split['sub']) == ('A', 'slow')
    assert all(Q.sha(p) == h for p, h in split['inputs'].items())
    oracle = read(JOBS/'orc1/results.json')
    bars = Bars(oracle)
    history = read(JOBS/'ex6/baseline.json')
    paths = set(history['sources'])
    paths.update(str(Path(p).resolve().relative_to(Path.cwd())) for p in (
        __file__, accounts.__file__, exit_review.__file__, system.__file__, prereg,
        ROOT/'split.py', ROOT/'SPLIT_CN.md', ROOT/'test_timing.py'))
    sources = {p: Q.sha(p) for p in sorted(paths)}
    source = Q.digest(sources)
    book = accounts.Accounts()
    assert book.context['pins'] == history['pins']
    assert len(book.context['codes']) == 3433
    written = {}

    def replay(arm, pool, lev, seed=0, mask=None):
        policy = replace(ex5.A1, r_multiples=THRESHOLDS[arm])
        with patch.dict(ex5.PROOFS, C1=policy):
            row, ledger = book.play(arm, pool, lev, source, seed=seed, mask=mask)
        row['manifest']['tool'] = 'EX8'
        ref = row if arm == 'C1' else written['C1', pool, lev, seed]
        compared = accounts.ex1.compare_row(row, ref)
        if compared['kind'] != 'diagnostic':
            compared.update(kind='diagnostic', delta=None,
                            reasons=[*compared['reasons'], 'EX8 selection-period side-effect diagnostic'])
        assert compared['delta'] is None
        row['comparison'] = compared
        assert row['max_daily'] <= 6 and row['max_holdings'] <= 15
        if not seed:
            context = book.local if pool == 'L0' else book.context
            row['ex8'] = diagnostics(row, ledger, context, bars, oracle)
        written[arm, pool, lev, seed] = {'manifest': row['manifest'], 'score': row['score']}
        accounts.dn.write_row(out, row)
        accounts.dn.write_row(ledger_stream, ledger)
        return compared

    for pool in ('L0', 'full'):
        for lev in LEVELS:
            for arm in THRESHOLDS:
                replay(arm, pool, lev)

    pairs = {}
    columns, original = zip(*[(j, book.context['ci'][str(code)])
                              for j, code in enumerate(book.local['A']['codes'])
                              if str(code) in book.context['ci']], strict=True)
    for lev in LEVELS:
        pairs[lev] = {}
        base = written['C1', 'L0', lev, 0]['score']['score']
        for arm in tuple(THRESHOLDS)[1:]:
            nominal = accounts.ex1.compare_row(written[arm, 'L0', lev, 0], written['C1', 'L0', lev, 0])
            if nominal['candidate'] >= base + 3:
                pairs[lev][arm] = {0: nominal}
        if not pairs[lev]:
            continue
        for seed in SEEDS[1:]:
            raw = np.random.default_rng(1000 + seed).random(book.context['A']['close'].shape) < .02
            mask = np.zeros(book.local['A']['close'].shape, bool)
            mask[:, columns] = raw[:, original]
            del raw
            replay('C1', 'L0', lev, seed, mask)
            for arm, by_seed in pairs[lev].items():
                by_seed[seed] = replay(arm, 'L0', lev, seed, mask)
        for arm, by_seed in pairs[lev].items():
            gaps = [c['candidate'] - c['reference'] for c in by_seed.values()]
            pairs[lev][arm] = dict(compared=by_seed, mean=fmean(gaps), se=stdev(gaps)/len(gaps)**.5)
    accounts.dn.write_row(results, dict(pairs=pairs, count=len(written), thresholds=THRESHOLDS,
        sources=sources, fingerprint=source, split_sha256=split_sha, pins=book.context['pins'],
        rss_mib=ex5.resources(OUT)))


if __name__ == '__main__':
    ex5.resources(OUT)
    with ((OUT/'runs.jsonl').open('x') as out, (OUT/'results.json').open('x') as results,
          gzip.open(OUT/'ledgers.jsonl.gz', 'xt', compresslevel=3) as ledger_stream):
        collect(out, results, ledger_stream)
