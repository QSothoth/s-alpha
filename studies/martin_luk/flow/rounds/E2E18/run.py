"""Evaluate the double gate and replay the frozen C1 accounts."""
from collections import defaultdict
from dataclasses import replace
import gzip
from itertools import product
from math import fsum, isfinite
from statistics import fmean
from time import perf_counter
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.E2E2.diagnose import marks, market_inputs
from studies.martin_luk.flow.rounds.E2E2.gate import Gate
from studies.martin_luk.flow.rounds.E2E2.run import compare_rows, taste
from studies.martin_luk.flow.rounds.E2E5 import execution
from studies.martin_luk.flow.rounds.E2E5.attribution import attribution, segment_days
from studies.martin_luk.flow.rounds.E2E5.run import hard_lines
from studies.martin_luk.flow.rounds.E2E8.measure import states
from studies.martin_luk.flow.rounds.E2E8.policy import ScaledPolicy
from studies.martin_luk.flow.rounds.E2E9.run import opening_policy_audit
from studies.martin_luk.flow.rounds.E2E11.measure import closed_returns
from studies.martin_luk.flow.rounds.E2E13 import prior
from studies.martin_luk.flow.rounds.E2E17.run import METRICS
from studies.martin_luk.flow.rounds.KN4.diagnose import marked_parts
from studies.trader_replication.contract import Manifest, Timing

from .fit import AD1, E8, FITS, HIGH, LOW, MAIN, OUT, RANKS, ROOT, TASK, ZERO, daily_ranks, ea, exact_candidates, load, pools, supply, timely

ACCOUNT = OUT/'accounts.jsonl'
LEDGER = OUT/'ledgers.jsonl.gz'
PREFLIGHT = OUT/'preflight.json'
RESULT = OUT/'manifest.json'
FOLDS = ('F1', 'F2')
REFS = ('K-pre', 'next_open')


def first_outside(ledger, spans, context):
    return {(t['entry'], t['code']): t for t in ledger['trades']
            if context['di'][t['entry']] not in spans.get(t['code'], ())}


def forward(trades, settings, panel, context):
    values = []
    for (day, code), trade in trades.items():
        d, j = context['di'][day], context['ci'][code]
        if d+20 < len(context['days']):
            close = float(panel['close'][d+20, j])
            if isfinite(close) and close > 0:
                values.append(close*(1-settings['sell_cost']) /
                              (trade['fill']*(1+settings['buy_cost']))-1)
    return dict(n=len(trades), measured=len(values), mean=fmean(values) if values else None)


def swaps(original, proposed, settings, spans, panel, context):
    first, second = (first_outside(ledger, spans, context) for ledger in (original, proposed))
    added = forward({k: second[k] for k in second.keys()-first.keys()}, settings, panel, context)
    displaced = forward({k: first[k] for k in first.keys()-second.keys()}, settings, panel, context)
    return dict(added=added, displaced=displaced, common=len(first.keys() & second.keys()))


def segment_summary(ledger, row, legs, panel, context):
    days, ci, di = (context[k] for k in ('days', 'ci', 'di'))
    spans = defaultdict(set)
    for g in legs:
        spans[g['code']].update(range(g['first'], g['peak']+1))
    labels = {(code, days[d]) for code, ds in spans.items() for d in ds}
    trades = defaultdict(list)
    contribution = []
    for t in ledger['trades']:
        code = t['code']
        start, end = di[t['entry']], di[t['exit']]
        trades[code].append(start)
        if any(d in spans.get(code, ()) for d in range(start, end+1)):
            inside, _ = marked_parts(t, row['settings'], panel['close'][:, ci[code]], start, end, days, labels)
            contribution.append(inside)
    fills = {g['key']: next((days[d] for d in sorted(trades[g['code']]) if d in timely(g)), None) for g in legs}
    all_weights, segment_weights = [], []
    for day, equity, weights in marks(ledger, panel, context):
        all_weights.append(fsum(weights.values()))
        segment_weights.append(fsum(v for code, v in weights.items() if (code, day) in labels))
    assert fsum(all_weights) > 0
    return dict(fills=fills, filled=sum(d is not None for d in fills.values()),
                half=sum((row['captures'][g['key']]['capture'] or 0.) >= .5 for g in legs),
                pnl=fsum(contribution), money=fsum(segment_weights)/fsum(all_weights))


def ranking_evidence(legs, book, candidates, rankings, context):
    days, ci = context['days'], context['ci']
    records = []
    for g in legs:
        j = ci[g['code']]
        audit = []
        for d in timely(g):
            audit.append(dict(day=days[d], cutoff=days[d-1], c1=bool(book.watch[d][j]),
                              signal=book.signals[d].get(j), valid=j in candidates[d],
                              contenders=len(candidates[d]),
                              rank={k: ranks[d].get(j) for k, ranks in rankings.items()}))
        records.append(dict(key=g['key'], code=g['code'], start=days[g['first']], peak=days[g['peak']],
                            days=audit, in_pool=sum(r['c1'] for r in audit),
                            legal=sum(r['valid'] for r in audit),
                            best={k: min((r['rank'][k] for r in audit if r['rank'][k] is not None),
                                         default=None) for k in rankings}))
    return records


def count_top(records, name, keys=None):
    return sum(row['best'][name] is not None and row['best'][name] <= 4
               for row in records if keys is None or row['key'] in keys)


def pending_counts(pending, panel):
    return {d: dict(a=int(sum(isfinite(panel['open'][d, j]) and panel['open'][d, j] > 0 and
                          (panel['open'][d, j] > panel['high'][d-1, j] or panel['high'][d, j] > panel['high'][d-1, j])
                          for j in row)), b=0) for d, row in pending.items()}


def main():
    started = perf_counter()
    assert not any(p.exists() for p in (ACCOUNT, LEDGER, PREFLIGHT, RESULT))
    context, stages, panel, feature, limits, source = load()
    dates, book, pending, strength, _ = supply(context, stages, panel, feature, limits)
    fitted = ea.reading(FITS)
    assert ea.Q.sha(RANKS) == fitted['rank_sha256'] and context['pins'] == fitted['pins']
    with np.load(RANKS, allow_pickle=False) as archive:
        grid = dict(archive)
    assert np.array_equal(grid.pop('strength'), strength, equal_nan=True)
    grid.update({ZERO: np.broadcast_to(np.nan, strength.shape), 'strength': strength,
                 HIGH: ea.Preferences(context).values[0], LOW: grid.pop('pooled-D1')})
    # The archived pooled LOG+ grid pins PF0 eligibility on every C1 row.
    # A neutral D1 placeholder must not outrank any scored D2 candidate.
    missing = np.isfinite(strength) & ~np.isfinite(grid[HIGH])
    for fold in FOLDS:
        values = grid[f'{fold}-{HIGH}']
        assert np.all(values[missing] == 0.)
        values[missing] = np.nan
    assert ea.Q.sha(E8/'accounts.jsonl') == source['outputs']['accounts.jsonl']
    control = {(r['leverage'], r['seed'], r['sort']): r for r in ea.read_rows(E8/'accounts.jsonl')
               if r['pool'] == 'full' and r['arm'] == 'E8-a'}
    assert len(control) == 24
    inputs = {str(p): ea.Q.sha(p) for p in (TASK, ROOT/'PREREG_CN.md', ROOT/'fit.py',
              ROOT/'run.py', RANKS, FITS, E8/'manifest.json', E8/'accounts.jsonl', AD1/'logits.npy')}
    fingerprint = ea.Q.digest(inputs)

    candidates = exact_candidates(panel, feature, book, dates)
    d2_missing = dict(pool=int(missing.sum()),
                      orders=sum(bool(missing[d, j]) for d, row in candidates.items() for j in row))
    ranked = {name: daily_ranks(values, candidates, context['codes']) for name, values in grid.items()}
    legs = context['snap']['legs']
    evidence = ranking_evidence(legs, book, candidates, ranked, context)
    top = {name: count_top(evidence, name) for name in (*MAIN, 'strength')}
    fold_legs = {fold: [g for g in legs if g['key'] in {r['key'] for r in fitted['fits'][fold]['split'] if not r['train']}]
                 for fold in FOLDS}
    fold_top = {fold: {k: count_top(evidence, f'{fold}-{k}', {g['key'] for g in fold_legs[fold]})
                       for k in (LOW, HIGH)} for fold in FOLDS}
    print(f'Timely top four {top}; fold top four {fold_top}', flush=True)
    del ranked, candidates

    days = context['days']
    _, below = market_inputs(days)
    spans = segment_days(context)
    configs = {'close': (book.signals, book.counts), 'next_open': (book.signals, book.counts),
               'K-pre': (pending, pending_counts(pending, panel))}
    _, regular = execution.replay_functions()
    delayed_audit = opening_policy_audit()
    mask_hashes = source['masks']
    current_seed, mask = None, None

    def replay(name, level, seed, mode='close', fold='pooled'):
        nonlocal current_seed, mask
        if seed != current_seed:
            mask = ea.mask_for(panel['close'].shape, seed)
            assert ea.mask_digest(mask) == mask_hashes[str(seed)]
            current_seed = seed
        score_name = name if fold == 'pooled' else f'{fold}-{name}'
        lookup = f'pooled-{name}' if name.startswith('omit-') else score_name
        simulated, runner = resting if mode == 'K-pre' else regular
        policy = (prior.PriorPolicy if mode == 'K-pre' else ScaledPolicy)(context, (None, None), level)
        gate = Gate('R-idx', days, below)
        case = dict(arm='E-a', fold='pooled', delayed=mode == 'next_open',
                    pool='full', leverage=level, seed=seed)
        row, ledger = runner(context, panel, feature, *configs[mode], grid[lookup],
                             policy.binding(simulated, panel, feature), case, mask, fingerprint, gate=gate)
        tags = dict(arm=name, fit=fold, mode=mode, sort=name)
        row.update(tags, hard=hard_lines(row))
        ledger.update(tags, gate=list(gate.trace.values()))
        manifest = Manifest.from_dict(row['manifest'])
        timing = manifest.timing
        if mode == 'K-pre':
            timing = Timing(paths=(Timing('prior_close', 'prior_close', 'open'),
                                   Timing('prior_close', 'prior_close', 'intraday'),
                                   Timing('close', 'prior_close', 'next_open')))
            row['prior_fills'] = prior.audit_fills(ledger, panel, feature, context, pending)
        row['manifest'] = replace(manifest, tool='E2E18', timing=timing,
                                  pool=dict(id='E2E7-C1', kind='hindsight')).to_dict()
        row['policy'] = (delayed_audit(policy, ledger, panel, context) if mode == 'next_open'
                         else policy.audit(ledger, panel, context))
        assert row['policy']['active_days'] == states(ledger['curve'], level)
        row['attribution'] = attribution(ledger, row, panel, context, spans)
        row['expectation'] = closed_returns(ledger, spans, context)
        row['taste'] = taste(ledger, feature, context)
        row['target'] = segment_summary(ledger, row, legs if fold == 'pooled' else fold_legs[fold], panel, context)
        for field in ('stops', 'competition', 'attempts', 'proof_attempts'):
            ledger.pop(field, None)
        if mode == 'close' and fold == 'pooled' and (name == HIGH or (name == ZERO and seed == 0)):
            reference = control[level, seed, 'PF1' if name == HIGH else 'code']
            for field in ('ledger_sha256', 'summary', 'policy', 'likeness'):
                assert row[field] == reference[field], (name, level, seed, field)
        return row, ledger

    def pair(row, ref):
        pairs = compare_rows(row, ref, METRICS)
        assert all(p['kind'] == 'diagnostic' and p['delta'] is None for p in pairs.values())
        return pairs

    count = 0
    with (ACCOUNT.open('x', encoding='utf-8') as accounts,
          gzip.open(LEDGER, 'xt', encoding='utf-8', compresslevel=3) as ledgers,
          patch.object(ea, 'SALE_REASONS', ea.SALE_REASONS | execution.SALE_REASONS | {prior.WEAK_EXIT})):
        resting = prior.replay_functions()

        def save(result, **references):
            nonlocal count
            row, ledger = result
            row['comparisons'] = {k: pair(row, ref) for k, ref in references.items()}
            ea.dn.write_row(accounts, row)
            ea.dn.write_row(ledgers, ledger)
            count += 1
            print(count, row['fit'], row['mode'], row['arm'], row['leverage'], row['seed'],
                  f"v4={row['summary']['v4']:.2f}, RSS={pools.peak_rss():.1f} MiB", flush=True)

        gate_started = perf_counter()
        seed0, change = {}, {}
        for level in ea.LEVELS:
            original, proposed = (replay(name, level, 0) for name in (ZERO, LOW))
            seed0[level] = original, proposed
            change[level] = swaps(original[1], proposed[1], original[0]['settings'], spans, panel, context)
        def markedly_worse(row):
            a, b = row['added']['mean'], row['displaced']['mean']
            return a is not None and b is not None and a < b-.02

        admitted = top[LOW] >= top[ZERO] and not all(markedly_worse(r) for r in change.values())
        pools.DUMP(PREFLIGHT, dict(admitted=admitted, top4=top, folds=fold_top, change=change,
                                  seconds=perf_counter()-gate_started, segments=evidence, d2_missing=d2_missing))
        print('Double gate:', admitted, change, flush=True)
        for level in ea.LEVELS:
            original, proposed = seed0[level]
            high = replay(HIGH, level, 0)
            save(original)
            save(high, D0=original[0])
            save(proposed, D0=original[0], D2=high[0])
            save(replay('strength', level, 0), D0=original[0])
            for mode in REFS:
                refs = {name: replay(name, level, 0, mode) for name in MAIN}
                for name in MAIN:
                    save(refs[name], **({'D0': refs[ZERO][0]} if name != ZERO else {}))
            for feature_name in fitted['selected']:
                save(replay(f'omit-{feature_name}', level, 0), D1=proposed[0])
        for fold, level in product(FOLDS, ea.LEVELS):
            high = replay(HIGH, level, 0, fold=fold)
            save(high)
            save(replay(LOW, level, 0, fold=fold), D2=high[0])
        if admitted:
            for seed, level in product(ea.SEEDS[1:], ea.LEVELS):
                original = replay(ZERO, level, seed)
                high = replay(HIGH, level, seed)
                save(original)
                save(high, D0=original[0])
                save(replay(LOW, level, seed), D0=original[0], D2=high[0])

    expected = 2*(4 + len(REFS)*len(MAIN) + len(fitted['selected'])) + 8 + (60 if admitted else 0)
    assert count == expected
    pools.DUMP(RESULT, dict(count=count, gate=admitted, masks=mask_hashes, pins=context['pins'], inputs=inputs,
                            outputs={p.name: ea.Q.sha(p) for p in (PREFLIGHT, ACCOUNT, LEDGER)},
                            peak_rss_mib=pools.peak_rss(), seconds=perf_counter()-started))


if __name__ == '__main__':
    main()
