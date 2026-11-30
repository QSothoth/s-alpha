"""Replay the entry-day proof variants and expand promising arms by seed."""
from collections import Counter, defaultdict
from dataclasses import replace
import gzip
from itertools import product
from pathlib import Path
from statistics import fmean
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.KF1 import engine as kf_engine
from studies.martin_luk.flow.rounds.SL3 import replay as sl3
from studies.martin_luk.flow.rounds.SL4.replay import assert_selection
from studies.trader_replication import system

from .inputs import CACHE, OUT, ROOT, WORK, MODEL, cache, prepare, require_limits, resource_use

kf, qo, vr, ea = sl3.kf, sl3.qo, sl3.vr, sl3.ea
BASE = '底座'
W, W_SIZE = ARMS = ('W-d0', 'W-d0s')
TARGET = {BASE: .25, W: .25, W_SIZE: .30}
LEVELS, FAST, SEEDS = sl3.LEVELS, sl3.FAST, sl3.SEEDS
SHORT_END = '2024-03-28'
SL3_OUT = OUT.with_name('sl3')
OUTPUTS = sl3.OUTPUTS
METRICS = {**sl3.METRICS, 'top3_overlap': lambda r: sum(t['known_leg'] for t in r['taste'])}
for _year in ea.YEARS:
    for _part in ('return', 'payoff', 'win'):
        METRICS[f'{_year}_{_part}'] = lambda r, y=_year, name=_part: r['summary']['annual'][y]['parts'][name]
METRICS['2025_short'] = lambda r: r['summary']['annual']['2025']['parts']['short']


class ShortReplay(Exception):
    """Stop before accounting and scoring the abbreviated preflight."""


def make_engine(arm, stress=False, short=False):
    # Keep the KF1 protection and QO1 funding, with proof independent of C-uw.
    variant = kf_engine.BASE if arm == BASE else arm
    target = TARGET[arm]
    original_adapt = qo.adapt

    def adapt(function, changes, **scope):
        if function is ea.check_ledger:
            changes = [*changes, ("e['weight_after'] <= .25+1e-10", "e['weight_after'] <= proof_target+1e-10")]
            scope.update(proof_target=target)
        return original_adapt(function, changes, **scope)

    with patch.multiple(kf_engine, PROOF=ARMS), patch.object(qo, 'adapt', adapt):
        simulate, run_case, providers = kf_engine.replay_engine(variant, {}, stress)
    activations = {}

    def observed(panel, ema, rules, entries, start, end, **kwargs):
        proof = kwargs['daily_proof']
        assert proof.targets == (.25,) and rules.max_position == .30
        kwargs['daily_proof'] = replace(proof, targets=(target,))
        result = simulate(panel, ema, rules, entries, start, SHORT_END if short else end, **kwargs)
        track = kwargs['track']
        statuses = Counter(a['status'] for a in track.get('daily_proofs', ()) if a['entry'] == a['proof_day'])
        queued = sum(t.get('status') == 'queued' and t.get('entry') == t.get('day')
                     for t in track['capital_trace'])
        activations.update(queued=queued, filled=statuses['filled'], statuses=dict(statuses),
                           close_only=queued - sum(statuses.values()))
        assert 0 <= activations['close_only'] <= queued
        if short:
            providers.pop()
            raise ShortReplay
        return result

    return variant, (observed, run_case, providers), activations


def replay(arm, path, engine, ref, args, mask, fingerprint):
    variant, holder, activations = engine
    context, panel, features = args[:3]
    with patch.multiple(kf, PROOF=ARMS, weak_variant=lambda variant, level: 'C-50'):
        row, tape = kf.replay(ref, variant, MODEL[ref['leverage']], path, holder, args, mask, fingerprint)
    additions = Counter()
    for trade in tape['trades']:
        j = context['ci'][trade['code']]
        entry = context['di'][trade['entry']]
        for event in trade['executions']:
            if event['action'] != 'add':
                continue
            proof, fill = (context['di'][event[k]] for k in ('proof_day', 'time'))
            assert entry <= proof < fill
            assert 0 < event['weight_after'] <= TARGET[arm] + 1e-10 and event['target'] == TARGET[arm]
            close = float(panel['close'][proof, j])
            assert close >= trade['fill'] + (trade['fill'] - trade['stop'])
            assert close > panel['e9'][proof, j]
            assert event['price'] == float(panel['open'][fill, j])
            if proof == entry:
                assert fill == entry + 1
                assert not vr.e20.weak_exit('C-50', features.cloc[entry, j], close, trade['fill'])
                additions['day_zero'] += 1
            else:
                additions['later'] += 1
    assert additions['day_zero'] == activations['filled'] == row['kf1_audit'].get('entry_proof_add', 0)
    row.update(model=arm, preference=MODEL[row['leverage']], proof_target=TARGET[arm],
               activation=dict(activations), later_adds=additions['later'], execution='C-50',
               segments=sl3.sl2.cases(tape, context['snap']['legs'], context['days'], context['di']))
    row['manifest']['tool'] = 'WS1'
    tape['model'] = arm
    assert_selection(row, tape)
    assert all(context['di'][g['cutoff']] + 1 == context['di'][g['day']] for g in tape['gate'])
    return row, tape


def paired(row, ref):
    assert (row['leverage'], row['seed'], row['path'], row['preference']) == (
        ref['leverage'], ref['seed'], ref['path'], ref['preference'])
    assert ea.Q.digest(row['settings']) == ea.Q.digest(ref['settings'])
    assert row['mask_sha256'] == ref['mask_sha256']
    values = vr.e21.compare_rows(row, ref, METRICS)
    assert all(m['kind'] == 'diagnostic' and m['delta'] is None and len(m['reasons']) == 2
               and all('hindsight' in reason for reason in m['reasons']) for m in values.values())
    return dict(model=row['model'], reference=ref['model'], leverage=row['leverage'],
                seed=row['seed'], path=row['path'], metrics=values)


def average(rows, field):
    return fmean(METRICS[field](r) for r in rows)


def losses(rows, field):
    return sum(METRICS[field](r) < 0 for r in rows)


def fast_decision(rows):
    results = {}
    for arm in ARMS:
        by_level = {}
        for level in LEVELS:
            candidate, base = ([rows[vr.MAIN, a, level, s] for s in FAST] for a in (arm, BASE))
            diff = {field: average(candidate, field) - average(base, field) for field in METRICS}
            weak2024 = level == 'L1' and (diff['2024'] <= -.10 or losses(candidate, '2024') >= 2)
            flags = dict(v4=diff['v4'] <= -3,
                         coverage=min(diff['coverage_2024'], diff['coverage_2025']) <= -5
                         or diff['top3_overlap'] <= -1,
                         drawdown=diff['drawdown'] <= -.05, l1_2024=weak2024)
            by_level[level] = dict(
                right_tail=diff['winner_peak'] > 0 and diff['payoff'] > 0,
                flags=flags, cumulative_loss=losses(candidate, 'compound'))
        advance = any(r['right_tail'] for r in by_level.values()) and all(
            sum(r['flags'].values()) < 2 and r['cumulative_loss'] < 2 for r in by_level.values())
        results[arm] = dict(expanded=advance, levels=by_level)
    return results


def main():
    require_limits()
    inputs = cache.read_json(OUT / 'inputs.json')
    assert inputs['cache_manifest_sha256'] == cache.sha(CACHE / 'MANIFEST.json')
    assert all(cache.sha(WORK / f'{model}.npy') == sha for model, sha in inputs['grids'].items())
    refs, qo_seal = sl3.sl2.sl1.read_frozen()
    sl3_seal = cache.read_json(SL3_OUT / 'replay.json')
    assert cache.sha(SL3_OUT / OUTPUTS[0]) == sl3_seal['outputs'][OUTPUTS[0]]
    history = {(r['path'], r['model'], r['leverage'], r['seed']): r
               for r in ea.read_rows(SL3_OUT / OUTPUTS[0])}
    context, stages, panel, features, flags, original, below = prepare()
    assert context['pins'] == inputs['pins'] == original['pins'] == qo_seal['pins']
    assert context['ledger_sha'] == inputs['ledger_sha']
    _, _, (book, counts) = vr.base.supply(context, stages, panel, features, original)
    assert len(context['snap']['legs']) == 28
    spans = qo.e19.segment_days(context)
    scores = {m: np.load(WORK / f'{m}.npy', mmap_mode='r', allow_pickle=False) for m in MODEL.values()}
    assert all(grid.shape == panel['close'].shape for grid in scores.values())
    books = dict.fromkeys((kf_engine.BASE, *ARMS), book)
    count_map = dict.fromkeys(books, counts)
    params = context, panel, features, flags, books, count_map, scores, below, spans
    sources = [ROOT / 'PREREG_CN.md', ROOT / 'inputs.py', ROOT / 'run.py', OUT / 'inputs.json',
               SL3_OUT / 'replay.json', *(Path(m.__file__) for m in
               (kf, kf_engine, qo, qo.prior, vr, ea, sl3, system))]
    hashes = {str(p): cache.sha(p) for p in sources}
    fingerprint = ea.Q.digest(hashes)
    ea.SALE_REASONS |= vr.e21.SALE_REASONS | {vr.e20.WEAK}

    preview = {(level, arm): make_engine(arm, short=True) for level, arm in product(LEVELS, TARGET)}
    mask = ea.mask_for(panel['close'].shape, 0)
    started = perf_counter()
    activation = {}
    for (level, arm), engine in preview.items():
        try:
            replay(arm, vr.MAIN, engine, refs[level, 0], params, mask, fingerprint)
        except ShortReplay:
            result = engine[2]
            assert all((result[field] == 0 if arm == BASE else result[field] > 0)
                       for field in ('queued', 'filled')), (level, arm, result)
            activation[f'{level}/{arm}'] = result
            print('Preflight', level, arm, result, flush=True)
        else:
            raise AssertionError('Abbreviated replay reached scoring')
    seconds = perf_counter() - started
    print(f'Preflight took {seconds:.2f}s after data preparation and engine compilation.', flush=True)

    engines = {(path, arm): make_engine(arm, stress=path == vr.STRESS)
               for path, arm in product((vr.MAIN, vr.STRESS), TARGET)}
    rows = {}
    tails = defaultdict(lambda: defaultdict(list))

    def tail_summary():
        return {f'{arm}/{level}': {kind: kf.percentile(v) for kind, v in g.items()}
                for (arm, level), g in tails.items()}

    with TemporaryDirectory(dir=OUT) as temporary:
        folder = Path(temporary)
        with ((folder / OUTPUTS[0]).open('w', encoding='utf-8') as accounts,
              gzip.open(folder / OUTPUTS[1], 'wt', encoding='utf-8', compresslevel=3) as ledgers,
              (folder / OUTPUTS[2]).open('w', encoding='utf-8') as pairs):
            def record(seed, path, arms):
                mask = ea.mask_for(panel['close'].shape, seed)
                for level, arm in product(LEVELS, arms):
                    ref = refs[level, seed]
                    assert ea.mask_digest(mask) == original['masks'][str(seed)] == ref['mask_sha256']
                    row, tape = replay(arm, path, engines[path, arm], ref, params, mask, fingerprint)
                    if arm == BASE:
                        archived = history[(sl3.AUD7 if path == vr.STRESS else vr.MAIN), MODEL[level], level, seed]
                        assert row['ledger_sha256'] == archived['ledger_sha256'], (path, level, seed)
                        assert row['summary'] == archived['summary']
                        assert row['activation']['queued'] == row['activation']['filled'] == 0
                    if path == vr.STRESS:
                        assert row['kf1_audit']['entry_stops'] > 0
                    else:
                        costs = row['settings']
                        risk = kf.tail_losses(tape, panel, context, costs['buy_cost'], costs['sell_cost'])
                        for name, values in risk.items():
                            tails[arm, level][name].extend(values)
                    rows[path, arm, level, seed] = row
                    ea.dn.write_row(accounts, row)
                    ea.dn.write_row(ledgers, tape)
                    if arm != BASE:
                        ea.dn.write_row(pairs, paired(row, rows[path, BASE, level, seed]))
                    print(path, arm, level, seed, f'v4={METRICS["v4"](row):.4f}', row['activation'], flush=True)

            for seed in FAST:
                record(seed, vr.MAIN, TARGET)
            decision = fast_decision(rows)
            fast_tails = tail_summary()
            print('Fast track decision', decision, flush=True)
            record(0, vr.STRESS, TARGET)
            advancing = [arm for arm in ARMS if decision[arm]['expanded']]
            if advancing:
                for seed in SEEDS[len(FAST):]:
                    record(seed, vr.MAIN, (BASE, *advancing))
        for name in OUTPUTS:
            (folder / name).replace(OUT / name)
    cache.write_json(OUT / 'replay.json', dict(
        preflight=activation, preflight_seconds=seconds, preflight_end=SHORT_END, fast=decision,
        resources=resource_use(), hashes=hashes, fingerprint=fingerprint, period=ea.PERIOD,
        outputs={name: cache.sha(OUT / name) for name in OUTPUTS}, accounts=len(rows),
        fast_tails=fast_tails, tails=tail_summary()))


if __name__ == '__main__':
    main()
