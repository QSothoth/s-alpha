"""Preflight the deep-red rule and replay six same-seed accounts per variant."""
from collections import Counter, defaultdict
import csv
from dataclasses import replace
import gzip
from itertools import groupby, product
from math import fsum, isclose
from pathlib import Path
import resource
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from time import perf_counter
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.CP1.run import check_period
from studies.martin_luk.flow.rounds.PFH1 import replay as pfh
from studies.martin_luk.flow.rounds.RG1 import lights
from studies.martin_luk.flow.rounds.RG1.run import segment_targets
from studies.martin_luk.flow.rounds.SL3 import replay as sl3
from studies.trader_replication.contract.manifest import mismatches

from . import shorts
from .runtime import OUT, PREREG, ROOT, SCORES, prepare, require_limits

qo, vr, ea = sl3.qo, sl3.vr, sl3.ea
BASE, LONG = 'base', 'DR-a'
ARMS = (LONG, *shorts.CAPS)
SEEDS = (0, 1, 2)
LEVELS = ('L2.8', 'L1')
MODELS = {'L2.8': 'PF1', 'L1': 'S-a'}
BREADTH = .30
PERIOD = ea.PERIOD
METRICS = {**sl3.METRICS, 'short': lambda r: r['summary']['annual']['2025']['parts']['short'],
           'inside': lambda r: r['attribution']['inside'],
           'half_2025': lambda r: r['attribution']['half_2025']}
PREFLIGHT = 'preflight.json'
FILES = (vr.ACCOUNTS, vr.LEDGERS, 'pairs.jsonl', 'lights.csv', PREFLIGHT)


def deep_red(row):
    return row['index_below'] == 2 and row['breadth'] < BREADTH


class Gate(qo.e19.Gate):
    def __init__(self, *args, market):
        super().__init__(*args)
        self.market = market

    def start(self, d, trades, rules):
        base = super().start(d, trades, rules)
        info = self.market[d]
        trace = self.trace[d]
        assert (trace['cutoff'], trace['index_below']) == (info['cutoff'], info['index_below'])
        trace.update(breadth=info['breadth'], light=info['light'], deep_red=deep_red(info))
        if trace['deep_red']:
            trace.update(max_new=0, tight=True)
            return replace(base, max_new_long=0, max_new_all=0)
        return base


def key(row):
    return row['leverage'], int(row['seed'])


def pair(row, reference):
    assert key(row) == key(reference) and row['model'] == reference['model'] == MODELS[row['leverage']]
    assert ea.Q.digest(row['settings']) == ea.Q.digest(reference['settings'])
    assert row['mask_sha256'] == reference['mask_sha256']
    actual, base = (qo.e19.Manifest.from_dict(r['manifest']) for r in (row, reference))
    assert not mismatches(actual, base)
    compared = vr.e21.compare_rows(row, reference, METRICS)
    assert all(r['kind'] == 'diagnostic' and r['delta'] is None
               and len(r['reasons']) == 2 and all('hindsight' in reason for reason in r['reasons'])
               for r in compared.values())
    return dict(leverage=row['leverage'], seed=row['seed'], variant=row['variant'], metrics=compared)


def archived():
    for level, module, manifest in (('L2.8', qo, 'manifest.json'), ('L1', sl3, 'replay.json')):
        seal = ea.reading(module.OUT / manifest)
        for name in (vr.ACCOUNTS, vr.LEDGERS):
            assert ea.Q.sha(module.OUT / name) == seal['outputs'][name]

        def wanted(row):
            return (key(row) in {(level, seed) for seed in SEEDS}
                    and (level == 'L2.8' or (row['model'], row['path']) == ('S-a', vr.MAIN)))

        rows = {key(r): r for r in ea.read_rows(module.OUT / vr.ACCOUNTS) if wanted(r)}
        assert len(rows) == len(SEEDS)
        for tape in ea.read_rows(module.OUT / vr.LEDGERS):
            if wanted(tape):
                row = rows.pop(key(tape))
                check_period(tape)
                assert ea.Q.digest([tape['trades'], tape['curve']]) == tape['sha256'] == row['ledger_sha256']
                assert tuple(row['manifest']['period']) == PERIOD and row['pool'] == 'full'
                yield row, tape
                if not rows:
                    break
        assert not rows


def intervals(market):
    groups = groupby(market.values(), key=deep_red)
    for active, rows in groups:
        if active:
            dates = [r['day'] for r in rows]
            yield dict(first=dates[0], last=dates[-1], days=len(dates))


def screen(references, market, targets, scores, panel, features, context, book, masks):
    deep = {d for d, r in market.items() if deep_red(r)}
    check_days = {d for d, _ in targets} | deep
    red_dates = {market[d]['day'] for d in deep}
    blocked, lost, dates, cases = set(), set(), set(), []
    for ref, tape in references:
        di, ci = context['di'], context['ci']
        level, seed = key(ref)
        limits = {di[g['day']]: g for g in tape['gate']}
        caps = SimpleNamespace(daily_limit=lambda d: limits[d]['max_new'])
        provider = qo.pressure_orders(panel, features, book, scores[level], 'E-a', False,
                                      masks[seed], {}, None, gate=caps)
        fills = defaultdict(set)
        for trade in tape['trades']:
            fills[di[trade['entry']]].add(ci[trade['code']])
        before, weights = 1., {}
        hits = defaultdict(list)
        blocked_triggers = 0
        for day, equity, held in qo.marks(tape, panel, context):
            d = di[day]
            if d in check_days:
                gate = limits[d]
                assert (gate['cutoff'], gate['index_below']) == (market[d]['cutoff'], market[d]['index_below'])
                rules = SimpleNamespace(max_gross=gate['max_gross'], **{
                    k: ref['settings'][k] for k in ('buy_cost', 'sell_cost')})
                prior = {ci[code] for code in weights}
                provider.reserve(d, prior, before, fsum(weights.values()) * before, rules, qo.TRIAL_WEIGHT)
                touched = {e[1] for e in provider(d, (), prior, ())}
                assert fills[d] <= touched
                if d in deep:
                    blocked_triggers += len(touched)
                for j in touched:
                    for segment in targets.get((d, j), ()):
                        hits[segment].append(day)
            before, weights = equity, held
        affected = {s: ds for s, days in hits.items() if (ds := sorted(set(days) & red_dates))}
        lost_here = {s for s in affected if len(affected[s]) == len(hits[s])}
        lost.update(lost_here)
        blocked.update(affected)
        dates.update(day for days in affected.values() for day in days)
        cases.append(dict(leverage=level, seed=seed, hits=dict(hits), blocked=affected,
                          lost=sorted(lost_here), blocked_triggers=blocked_triggers))
    return dict(cases=cases, blocked=sorted(blocked), lost=sorted(lost), days=sorted(dates),
                proceed=len(blocked) <= 3)


def save_tape(tape, row, account, ledger):
    assert ea.Q.digest([tape['trades'], tape['curve']]) == tape['sha256'] == row['ledger_sha256']
    check_period(tape)
    ea.dn.write_row(account, row)
    ea.dn.write_row(ledger, tape)


def main():
    require_limits()
    started = perf_counter()
    assert not (OUT/'manifest.json').exists()
    context, stages, panel, features, flags, original, below = prepare()
    assert set(below) == {'QQQ', 'IWM'}
    _, _, (book, counts) = vr.base.supply(context, stages, panel, features, original)
    del stages
    frozen = ea.reading(OUT / 'fit.json')
    assert frozen['pins'] == context['pins'] == original['pins']
    assert frozen['ledger_sha'] == context['ledger_sha'] and tuple(frozen['period']) == PERIOD
    for model, width in (('PF1', 105), ('S-a', 91)):
        assert len(frozen['arms'][model]['columns']) == width + 3
    scores = {level: np.load(SCORES / f'{model}.npy', mmap_mode='r', allow_pickle=False)
              for level, model in MODELS.items()}
    assert all(grid.shape == panel['close'].shape for grid in scores.values())
    archived_scores = ea.Preferences(context)
    for d in book:
        np.testing.assert_array_equal(scores['L2.8'][d], archived_scores.values[0, d])
    del archived_scores
    market = dict(lights.market_rows(context['days'], panel['close'], below, book))
    assert [r['day'] for r in market.values()] == context['days'][context['di'][PERIOD[0]]:]
    targets, segments = segment_targets(context)
    masks = {seed: ea.mask_for(panel['close'].shape, seed) for seed in SEEDS}
    spans = qo.e19.segment_days(context)
    source_modules = (qo, qo.e19, qo.prior, vr, vr.e20, vr.e21, ea, ea.system, pfh, lights,
                      shorts.book, shorts.run, shorts.verify)
    pins = {str(p): ea.Q.sha(p) for p in (
        *(ROOT/name for name in ('run.py', 'runtime.py', 'shorts.py', 'run.sh')),
        PREREG, OUT/'fit.json',
        OUT.with_name('task-dr1-deepred-short.md'), qo.OUT/'manifest.json', sl3.OUT/'replay.json',
        Path(shorts.first_rallies.__code__.co_filename),
        *(Path(m.__file__) for m in source_modules))}
    prefixes = {}
    for name, path in qo.e19.INDEX_FILES.items():
        _, bars, offset = vr.index_prefix(path)
        assert max(bars) == PERIOD[-1]
        prefixes[name] = dict(digest=ea.Q.digest(bars), bytes_read=offset, last=max(bars))
    fingerprint = ea.Q.digest([pins, context['pins'], prefixes])
    deep = {d for d, r in market.items() if deep_red(r)}
    rallies = shorts.candidates(panel, context, deep)
    assert deep and rallies
    start_screen = perf_counter()
    result = screen(archived(), market, targets, scores, panel, features, context, book, masks)
    assert sum(c['blocked_triggers'] for c in result['cases']) > 0
    assert {key(r) for r in result['cases']} == set(product(LEVELS, SEEDS))
    result.update(intervals=list(intervals(market)), deep=len(deep), segments=segments,
                  deep_by_year=dict(Counter(market[d]['day'][:4] for d in deep)),
                  short_signal_count=len(rallies), seconds=perf_counter()-start_screen)
    print(f"Deep red: {result['deep']} sessions {result['deep_by_year']}, intervals {result['intervals']}.", flush=True)
    print(f"28 segments: {len(result['days'])} blocked signal days, {len(result['blocked'])} affected segments, "
          f"{len(result['lost'])} with all hits blocked for a seed. {len(rallies)} short signals; "
          f"proceed={result['proceed']} ({result['seconds']:.2f}s).", flush=True)

    ea.SALE_REASONS |= vr.e21.SALE_REASONS | {vr.e20.WEAK}
    engine = qo.replay_engine()
    with TemporaryDirectory(dir=OUT) as folder:
        temp = Path(folder)
        with (temp/'lights.csv').open('w', newline='', encoding='utf-8') as stream:
            writer = csv.DictWriter(stream, ('day', 'cutoff', 'index_below', 'breadth', 'light', 'deep_red'))
            writer.writeheader()
            writer.writerows(dict(info, deep_red=deep_red(info)) for info in market.values())
        with (temp/PREFLIGHT).open('w', encoding='utf-8') as stream:
            ea.dn.write_row(stream, result)
        with ((temp/vr.ACCOUNTS).open('w', encoding='utf-8') as account,
              gzip.open(temp/vr.LEDGERS, 'wt', encoding='utf-8', compresslevel=3) as ledger,
              (temp/'pairs.jsonl').open('w', encoding='utf-8') as pairs):
            for reference, tape in archived():
                level, seed = key(reference)
                model, mask = MODELS[level], masks[seed]
                assert ea.mask_digest(mask) == reference['mask_sha256'] == original['masks'][str(seed)]
                reference.update(variant=BASE, model=model, taste=qo.e19.taste(tape, features, context))
                tape.update(variant=BASE, model=model)
                save_tape(tape, reference, account, ledger)
                if not result['proceed']:
                    continue
                with patch.object(pfh, 'SEED', seed):
                    same, _ = pfh.replay(engine, reference, 'pooled', level, context, panel, features, flags,
                                         book, counts, scores[level], mask, below, fingerprint)
                    assert same['ledger_sha256'] == reference['ledger_sha256'], (level, seed)
                    gate = lambda *args: Gate(*args, market=market)
                    with patch.object(qo.e19, 'Gate', gate):
                        row, long = pfh.replay(engine, reference, 'pooled', level, context, panel, features, flags,
                                               book, counts, scores[level], mask, below, fingerprint)
                assert all(g['entries'] == 0 for g in long['gate'] if g['deep_red'])
                row.update(variant=LONG, model=model, taste=qo.e19.taste(long, features, context))
                row['manifest']['tool'] = 'DR1'
                long.update(variant=LONG, model=model)
                save_tape(long, row, account, ledger)
                ea.dn.write_row(pairs, pair(row, reference))
                path = list(shorts.long_marks(long, panel, context, row['settings']))
                orders, skipped = shorts.orders(rallies, mask, deep, context)
                assert orders and set(orders) <= deep
                for arm in shorts.CAPS:
                    trades, equity, audit, fee = shorts.replay(arm, panel, context, path, orders, row['settings'])
                    candidate, combined = shorts.combine(arm, row, long, path, trades, equity, audit, fee,
                                                          context, panel, fingerprint)
                    candidate['variant'] = combined['variant'] = arm
                    candidate['manifest']['tool'] = 'DR1'
                    candidate['shorts'] = shorts.run.outcomes(combined['trades'], combined['curve'], long['curve'],
                                                              audit, deep, context)
                    candidate['short_rejects'] = dict(sum((Counter(a['rejects']) for a in audit), skipped))
                    assert len(trades) + sum(candidate['short_rejects'].values()) == len(rallies)
                    candidate['audit'] = shorts.audit(candidate, combined, long, panel, context, deep, orders)
                    candidate['hard'] = qo.e19.hard_lines(candidate)
                    year_end = context['di']['2024-12-31'] - context['di'][PERIOD[0]]
                    scale = long['curve']['equity'][year_end] / combined['curve']['equity'][year_end]
                    attribution = candidate['attribution'] = {
                        k: row['attribution'][k]*scale for k in ('inside', 'outside', 'finance')}
                    attribution['short'] = candidate['shorts']['2025']['marked']
                    attribution['half_2025'] = row['attribution']['half_2025']
                    assert isclose(attribution['inside'] + attribution['outside'] + attribution['short']
                                   - attribution['finance'], METRICS['2025'](candidate), abs_tol=1e-9)
                    save_tape(combined, candidate, account, ledger)
                    ea.dn.write_row(pairs, pair(candidate, reference))
                print(f'{level} seed {seed}: base {METRICS["v4"](reference):.2f}, DR-a {METRICS["v4"](row):.2f}, '
                      f'last {METRICS["v4"](candidate):.2f}, RSS {rss():.1f} MiB.', flush=True)
        payload = dict(inputs=pins, input_pins=context['pins'],
                       outputs={name: ea.Q.sha(temp/name) for name in FILES},
                       short_limits=shorts.CAPS, width=BREADTH, period=PERIOD, seeds=SEEDS,
                       fingerprints=dict(code=fingerprint, indexes=prefixes),
                       seconds=perf_counter()-started, peak_rss_mib=rss())
        with (temp/'manifest.json').open('x', encoding='utf-8') as stream:
            ea.dn.write_row(stream, payload)
        for name in (*FILES, 'manifest.json'):
            (temp/name).replace(OUT/name)


def rss():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


if __name__ == '__main__':
    main()
