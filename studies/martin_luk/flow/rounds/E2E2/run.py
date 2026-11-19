"""Replay E-a and three registered gates on the frozen E2E1 inputs."""
from dataclasses import replace
from itertools import product
import gzip
import json
from math import fsum
import os
from pathlib import Path
import resource
import shutil

from unittest.mock import patch

from studies.martin_luk.flow.rounds.E2E1 import run as ea
from studies.trader_replication.contract import Manifest, compare

from .diagnose import INDEX_FILES, OUT, archived, identity, market_inputs, marks
from .gate import ARMS, Gate, replay_functions

ROOT = Path(__file__).resolve().parent
LEVELS, SEEDS, YEARS = ea.LEVELS, ea.SEEDS, ea.YEARS


def compare_rows(candidate, reference, metrics):
    pair = [(Manifest.from_dict(row['manifest']), row) for row in (candidate, reference)]
    return {name: compare(*pair, getter) for name, getter in metrics.items()}


METRICS = {
    **{key: (lambda r, k=key: r['summary'][k]) for key in ea.METRICS + ('worst_month',)},
    **{year: (lambda r, y=year: r['summary']['annual'][y]['return_']) for year in YEARS},
}


def cover(ledger, context, closing, days):
    entries = {(t['entry'], t['code']) for t in ledger['trades']}
    eligible, held, opened, early = set(), set(), set(), set()
    cash_days = 0.
    calendar = context['days']
    for leg in context['snap']['legs']:
        code, key = leg['code'], leg['key']
        for d in range(leg['first'], leg['peak']+1):
            day = calendar[d]
            if day not in days:
                continue
            eligible.add(key)
            weight = closing[day].get(code, 0.)
            cash_days += weight
            if weight > 0:
                held.add(key)
            if (day, code) in entries:
                opened.add(key)
                if d <= (leg['first']+leg['peak'])//2:
                    early.add(key)
    return dict(eligible=len(eligible), held=sorted(held), opened=sorted(opened),
                early=sorted(early), capital=cash_days)


def gate_summary(context, panel, ledger, reference, reference_marks, gate):
    trace = list(gate.trace.values())
    tight = {r['day'] for r in trace if r['tight']}
    new = {day: weights for day, _, weights in marks(ledger, panel, context)}
    for state in trace:
        assert abs(fsum(new[state['day']].values()) - state['gross_close']) < 1e-8
    return dict(
        year={year: dict(days=len(rows), tight=sum(r['tight'] for r in rows),
                        gross_cut=sum(r['max_gross'] < float(ledger['leverage'][1:]) for r in rows),
                        count_cut=sum(r['max_new'] < 5 for r in rows),
                        above=sum(r['tight'] and r['gross_close'] > r['max_gross']+1e-9 for r in rows))
              for year in YEARS for rows in [[r for r in trace if r['day'].startswith(year)]]},
        candidate=cover(ledger, context, new, tight),
        reference=cover(reference, context, reference_marks, tight))


def taste(ledger, features, context):
    winners = sorted((t for t in ledger['trades'] if t['side'] == 1 and t['pnl'] > 0 and t['why'] != 'end'),
                     key=lambda t: t['pnl'], reverse=True)[:3]
    spans = {}
    for leg in context['snap']['legs']:
        spans.setdefault(leg['code'], []).append((leg['first_date'], leg['peak_date']))
    return [dict(code=t['code'], entry=t['entry'], pnl=t['pnl'],
                 turnover=float(features.tv20[d, j]), adr=float(features.adr[d, j]),
                 known_leg=any(t['entry'] <= end and t['exit'] >= start for start, end in spans.get(t['code'], ())))
            for t in winners for d, j in [(context['di'][t['entry']]-1, context['ci'][t['code']])]]


def main():
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    assert shutil.disk_usage(OUT).free >= 3*1024**3
    original = ea.reading(ea.OUT/'manifest.json')
    upstream = ea.reading(OUT/'diagnosis.json')
    locked = ROOT/'PREREG_CN.md'
    assert locked.read_bytes() == (OUT/locked.name).read_bytes()
    paths = [locked, OUT/'diagnosis.json', ea.OUT/'manifest.json', ea.OUT/'accounts.jsonl',
             ea.G1/'accounts-pooled.jsonl', INDEX_FILES['IWM'],
             *[ROOT/name for name in ('diagnose.py', 'gate.py', 'run.py')],
             *[ea.ROOT/name for name in ('run.py', 'engine.py', 'signals.py')], Path(ea.system.__file__)]
    hashes = {str(p): ea.Q.sha(p) for p in paths}
    fingerprint = ea.Q.digest(hashes)
    guard = ea.Q.guard

    def guarded(directory, extra_arrays=()):
        guard(directory, (*extra_arrays, (ea.OUT.with_name('ad1')/'logits.npy').resolve()))

    with patch.object(ea.Q, 'guard', guarded):
        context, stages, panel = ea.load()
    ea.Q.OUT = OUT
    assert upstream['pins'] == context['pins'] == original['pins']
    assert {str(path): ea.Q.sha(path) for path in INDEX_FILES.values()} == upstream['benchmarks']
    _, below = market_inputs(context['days'])
    prefs, features = ea.Preferences(context), ea.Features(panel)
    hints, roster = ea.scope(context)
    book_limits = original['limits']['pooled']
    baseline = {identity(row): row for row in archived(ea.OUT/'accounts.jsonl')}
    g1 = ea.g1_rows()
    simulate = ea.engine()
    gated, run_gated = replay_functions()
    indexes = [d for d, day in enumerate(context['days']) if ea.PERIOD[0] <= day <= ea.PERIOD[1]]
    n = 0
    with (OUT/'accounts.jsonl').open('x', encoding='utf-8') as accounts, gzip.open(
            OUT/'ledgers.jsonl.gz', 'xt', encoding='utf-8', compresslevel=3) as ledgers:
        for pool in ('L0', 'N1', 'full'):
            book, counts = ea.build_book(panel, features, stages, context['regime_cache'], indexes, book_limits,
                                         hints=hints if pool == 'L0' else None, roster=roster if pool == 'N1' else None)
            for seed, leverage in product(SEEDS if pool == 'full' else (0,), LEVELS):
                key = pool, leverage, seed
                mask = ea.mask_for(panel['close'].shape, seed)
                reference = g1['pooled', *key]
                assert ea.mask_digest(mask) == original['masks'][str(seed)] == reference['mask_sha256']
                for name in ('E-a', *ARMS):
                    gate = Gate(name, context['days'], below) if name != 'E-a' else None
                    case = dict(arm='E-a', fold='pooled', delayed=False, pool=pool, leverage=leverage, seed=seed)
                    call = (context, panel, features, book, counts, prefs.values[0],
                            gated if gate else simulate, case, mask, fingerprint)
                    row, ledger = run_gated(*call, gate=gate) if gate else ea.run_case(*call)
                    row['arm'] = ledger['arm'] = name
                    row['manifest'] = replace(Manifest.from_dict(row['manifest']), tool='E2E2').to_dict()
                    row['vs_g1'] = compare_rows(row, reference, METRICS)
                    assert row['vs_g1']['v4']['delta'] is None
                    if gate is None:
                        assert ledger['sha256'] == baseline[key]['ledger_sha256'], key
                        assert row['summary'] == baseline[key]['summary'], key
                        ea_row, ea_ledger = row, ledger
                        ea_marks = {day: weights for day, _, weights in marks(ledger, panel, context)}
                    else:
                        row['vs_ea'] = compare_rows(row, ea_row, METRICS)
                        assert (row['vs_ea']['v4']['delta'] is not None) == (pool == 'full')
                        row['gate'] = gate_summary(context, panel, ledger, ea_ledger, ea_marks, gate)
                        ledger['gate'] = list(gate.trace.values())
                        coverage = {}
                        metrics = {'held': lambda v: len(v['held']), 'opened': lambda v: len(v['opened']),
                                   'early': lambda v: len(v['early']), 'capital': lambda v: v['capital']}
                        for metric, read_value in metrics.items():
                            coverage[metric] = compare(
                                (Manifest.from_dict(row['manifest']), row['gate']['candidate']),
                                (Manifest.from_dict(ea_row['manifest']), row['gate']['reference']), read_value)
                        row['tight_coverage_pair'] = coverage
                    if pool == 'full':
                        row['taste'] = taste(ledger, features, context)
                    if name != 'E-a':
                        for key_ in ('stops', 'competition', 'attempts', 'proof_attempts'):
                            ledger.pop(key_, None)
                    ea.dn.write_row(accounts, row)
                    ea.dn.write_row(ledgers, ledger)
                    n += 1
                    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
                    assert rss <= 850
                    print(f'{n} {pool} {leverage} {seed} {name} v4={row["score"]["score"]:.2f} '
                          f'trades={len(ledger["trades"])} RSS={rss:.1f} MiB', flush=True)
                    del row, ledger
    assert n == 104
    (OUT/'manifest.json').write_text(json.dumps(dict(count=n, fingerprint=fingerprint, sources=hashes,
        masks=original['masks'], pins=context['pins'], benchmarks=upstream['benchmarks'],
        peak_rss_mib=rss, limits=book_limits), ensure_ascii=False, indent=2)+'\n', encoding='utf-8')


if __name__ == '__main__':
    main()
