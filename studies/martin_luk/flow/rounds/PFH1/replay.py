"""Run seed-zero QO1 execution and isolate repeated-symbol coverage in the measurements."""
from collections import defaultdict
from dataclasses import replace
import gzip
from math import fsum
from pathlib import Path
from statistics import fmean
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.CP1.run import guard_dates
from studies.martin_luk.flow.rounds.E2E2.gate import adapt
from studies.martin_luk.flow.rounds.E2E2.diagnose import marks
from studies.trader_data.symbols import full_code, match
from studies.trader_replication.contract import Manifest, compare

from .build import OUT, PREREG, ROOT, WORK
from .fit import ARMS, CROSS, YEARS, rss
from .prepare import ea, execution_inputs, qo, vr

LEVELS = ('L2.8', 'L1')
EXECUTION = 'C-50'
SEED = 0
audit_prices = adapt(qo.e19.audit_prices, [
    ("assert event['time'] == ea.PERIOD[1]", "assert event['time'] == ledger['curve']['days'][-1]"),
])


def year_rosters(legs, rows, columns):
    rosters = {year: set() for year in YEARS}
    for g in legs:
        for year, names in rosters.items():
            if g['first_date'][:4] <= year <= g['peak_date'][:4]:
                names.add(g['code'])
    for row in rows:
        lo = row['entry_date'] or row['window_lo']
        hi = row['entry_date'] or row['window_hi'] or lo
        code = match(row['ticker'], columns) or full_code(row['ticker'], 'us')
        for year, names in rosters.items():
            if lo and lo[:4] <= year <= hi[:4]:
                names.add(code)
    return rosters


def timely(g):
    return range(g['first'], (g['first'] + g['peak']) // 2 + 1)


def upstream(logits, cut, sessions, legs, context, panel, pending):
    high, op = panel['high'], panel['open']
    columns, codes, days = context['ci'], context['codes'], context['days']
    by_day = defaultdict(list)
    for g in legs:
        for d in timely(g):
            by_day[d].append((g['key'], columns[g['code']]))
    results = {g['key']: dict(window=0, listed=None, pending=None, top4=None, touch4=None) for g in legs}
    widths = []
    for d in sessions:
        scores = logits[d]
        widths.append(int((scores > cut).sum()))
        if d not in by_day:
            continue
        eligible = pending[d]
        front = sorted(eligible, key=lambda j: (-float(scores[j]) if np.isfinite(scores[j])
                                                else float('inf'), codes[j]))[:4]
        for key, j in by_day[d]:
            row = results[key]
            row['window'] += 1
            candidate = j in front
            checks = dict(listed=bool(scores[j] > cut), pending=j in eligible, top4=candidate,
                          touch4=candidate and np.isfinite(op[d, j]) and op[d, j] > 0
                          and (op[d, j] > high[d-1, j] or high[d, j] > high[d-1, j]))
            for name, met in checks.items():
                if met and row[name] is None:
                    row[name] = days[d]
    return dict(width=fmean(widths), cases=results)


def scope(tape, panel, context, legs, repeated):
    di, days = context['di'], context['days']
    spans = {'all': defaultdict(set), 'novel': defaultdict(set), 'seen': defaultdict(set)}
    windows = {}
    for g in legs:
        key, code = g['key'], g['code']
        group = 'seen' if code in repeated else 'novel'
        full = range(g['first'], g['peak'] + 1)
        for name in ('all', group):
            spans[name][code].update(full)
        windows[key] = (code, timely(g), full, group)
    trades = defaultdict(set)
    for t in tape['trades']:
        trades[t['code']].add(di[t['entry']])
    parts = {name: [] for name in spans}
    weights = []
    for day, _, weights_today in marks(tape, panel, context):
        d = di[day]
        weights.append(fsum(weights_today.values()))
        for name, group in spans.items():
            parts[name].append(fsum(w for code, w in weights_today.items() if d in group.get(code, ())))
    full_weight_days = fsum(weights)
    output = {}
    for name in spans:
        keys = [key for key, (_, _, _, group) in windows.items() if name in ('all', group)]
        entries = {}
        for key in keys:
            code, early, entire, _ = windows[key]
            entries[key] = dict(timely=any(d in early for d in trades[code]),
                                any_open=any(d in entire for d in trades[code]))
        segment_weight_days = fsum(parts[name])
        output[name] = dict(cases=entries, segment_weight_days=segment_weight_days,
                            weight_days=full_weight_days,
                            share=segment_weight_days / full_weight_days if full_weight_days else 0.)
    assert abs(output['all']['segment_weight_days'] -
               output['seen']['segment_weight_days'] - output['novel']['segment_weight_days']) < 1e-9
    return output


def replay(engine, archived, fold, level, context, panel, features, flags, pending, counts, logits, mask, below,
           fingerprint):
    simulate, run_case, books = engine
    policy = vr.e20.Policy(context, flags, level, EXECUTION)
    budget = qo.e19.Gate('R-idx', context['days'], below)
    case = dict(arm='E-a', fold=fold, delayed=False, pool='full', leverage=level, seed=SEED)
    row, tape = run_case(context, panel, features, pending, counts, logits,
                         policy.binding(simulate, panel, features), case, mask, fingerprint, gate=budget)
    plans = books.pop()
    base = Manifest.from_dict(archived['manifest'])
    actual = Manifest.from_dict(row['manifest'])
    assert ea.Q.digest(row['settings']) == ea.Q.digest(archived['settings'])
    assert row['mask_sha256'] == archived['mask_sha256']
    row['manifest'] = replace(actual, tool='PFH1', pool=base.pool, timing=base.timing).to_dict()
    row['execution'] = EXECUTION
    tape['gate'] = list(budget.trace.values())
    guard_dates(tape['curve']['days'])
    assert len(plans) == len(tape['curve']['days'])
    assert (tape['curve']['days'][0], tape['curve']['days'][-1]) == tuple(row['manifest']['period'])
    assert not audit_prices(tape, panel, context)['outside_bar']
    assert all(plan['reserved'] <= plan['budget'] + 1e-12 for plan in plans.values())
    for trade in tape['trades']:
        d, j = context['di'][trade['entry']], context['ci'][trade['code']]
        first = trade['executions'][0]
        assert first['price']*first['shares'] <= plans[d]['orders'][j] + 1e-10*plans[d]['equity']
    assert sum(plan['triggers'] for plan in plans.values()) == sum(row['reject'].values())
    for field in ('stops', 'competition', 'attempts', 'proof_attempts'):
        tape.pop(field, None)
    if fold == 'pooled':
        row['attribution'] = qo.e19.attribution(tape, row, panel, context, qo.e19.segment_days(context))
        row['hard'] = qo.e19.hard_lines(row)
    return row, tape


def cases(fits, context, archived):
    days, codes = context['days'], context['codes']
    sessions = [d for d, day in enumerate(days) if day[:4] in YEARS]
    for arm in ARMS:
        logits = np.load(WORK / 'scores-pooled' / f'{arm}.npy', mmap_mode='r', allow_pickle=False)
        if arm == 'full':
            for d in sessions:
                np.testing.assert_array_equal(logits[d], archived.values[0, d])
        yield arm, 'pooled', sessions, logits, fits['pooled']['scores'][arm]['cut']
    for name, (train, test) in CROSS.items():
        logits = np.load(WORK / f'scores-{name}' / 'full.npy', mmap_mode='r', allow_pickle=False)
        ds = [d for d in sessions if days[d][:4] == test]
        if name == 'forward':
            for d in ds:
                np.testing.assert_array_equal(logits[d], archived.values[1, d])
        assert logits.shape == (len(days), len(codes))
        yield name, test, ds, logits, fits[name]['scores']['full']['cut']
    yield ('reverse-warm', '2024', [d for d in sessions if days[d][:4] == '2024'],
           archived.values[1], archived.meta['folds']['2024']['cutoffs']['A-list'])


def main():
    context, stages, panel, features, flags, original, below = execution_inputs()
    data = ea.reading(WORK/'full/index.json')
    assert data['days'] == context['days'] and data['codes'] == list(map(str, context['codes']))
    assert data['pins'] == context['pins']
    fits = ea.reading(OUT/'fits.json')
    _, _, (pending, counts) = vr.base.supply(context, stages, panel, features, original)
    ea.SALE_REASONS |= vr.e21.SALE_REASONS | {vr.e20.WEAK}
    engine = qo.replay_engine()
    archived = ea.Preferences(context)
    rosters = year_rosters(context['snap']['legs'], context['rows'], context['ci'])
    mask = ea.mask_for(panel['close'].shape, SEED)
    seal = ea.reading(qo.OUT / 'manifest.json')
    ref_path = qo.OUT / vr.ACCOUNTS
    assert ea.Q.sha(ref_path) == seal['outputs'][vr.ACCOUNTS] and context['pins'] == seal['pins']
    refs = {r['leverage']: r for r in ea.read_rows(ref_path) if r['seed'] == SEED}
    assert refs.keys() == set(LEVELS) and ea.mask_digest(mask) == original['masks'][str(SEED)]
    files = (PREREG, *sorted(ROOT.glob('*.py')), OUT/'fits.json', ref_path,
             Path(qo.__file__), Path(qo.prior.__file__))
    inputs = {str(path): ea.Q.sha(path) for path in files}
    fingerprint = ea.Q.digest(inputs)
    outcomes, controls, comparisons = {}, {}, {}
    with ((OUT / 'accounts.jsonl').open('x', encoding='utf-8') as accounts,
          gzip.open(OUT / 'ledgers.jsonl.gz', 'xt', encoding='utf-8', compresslevel=3) as ledgers):
        for arm, fold, sessions, logits, cut in cases(fits, context, archived):
            legs = [g for g in context['snap']['legs'] if fold in ('pooled', g['first_date'][:4])]
            other = next((year for year in YEARS if year != fold), None) if fold != 'pooled' else None
            repeated = rosters[other] if other else set()
            listed = upstream(logits, cut, sessions, legs, context, panel, pending)
            record = dict(upstream=listed, levels={}, fold=fold, training_seen=sorted(repeated),
                          repeated_keys=[g['key'] for g in legs if g['code'] in repeated])
            for level in LEVELS:
                row, tape = replay(engine, refs[level], fold, level, context, panel, features, flags, pending,
                                   counts, logits, mask, below, fingerprint)
                record['levels'][level] = scope(tape, panel, context, legs, repeated)
                cash = record['levels'][level]['all']
                if fold == 'pooled':
                    assert abs(cash['share'] - row['summary']['money_share']) < 1e-9
                if arm == 'full':
                    controls[level] = row
                    if level == 'L2.8':
                        assert row['ledger_sha256'] == refs[level]['ledger_sha256']
                elif fold == 'pooled':
                    pair = [(Manifest.from_dict(r['manifest']), r['summary']) for r in (row, controls[level])]
                    measured = compare(*pair, lambda r: r['v4'])
                    assert measured['kind'] == 'diagnostic' and measured['delta'] is None
                    comparisons[f'{arm}/{level}'] = measured
                ea.dn.write_row(accounts, dict(row, model=arm))
                ea.dn.write_row(ledgers, dict(tape, model=arm))
                print(arm, level, row['summary']['v4'], cash['share'], 'RSS MiB', rss(), flush=True)
            outcomes[arm] = record
    with (OUT/'upstream.json').open('x', encoding='utf-8') as stream:
        ea.dn.write_row(stream, dict(arms=outcomes, rosters={k: sorted(v) for k, v in rosters.items()},
                                     inputs=inputs, q1_l1_reference=refs['L1']['summary'],
                                     comparisons=comparisons, rss_mib=rss()))
    assert rss() <= 700


if __name__ == '__main__':
    main()
