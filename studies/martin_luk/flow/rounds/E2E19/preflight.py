"""Measure K-pre supply and queue changes against frozen E8-c holdings."""

from collections import Counter, defaultdict
from math import isfinite
from pathlib import Path
import shutil
from statistics import fmean
from time import perf_counter
from types import SimpleNamespace

from studies.martin_luk.flow.rounds.E2E5.attribution import segment_days
from studies.martin_luk.flow.rounds.E2E11.measure import E8, archive, ea, pools, prepare
from studies.martin_luk.flow.rounds.E2E11.run import ACCOUNTS, LEDGERS
from studies.martin_luk.flow.rounds.E2E13 import prior, signals
from studies.martin_luk.flow.rounds.E2E13.preflight import cases_for_segments
from studies.martin_luk.flow.rounds.FN1.measure import require_systemd_limits
from studies.trader_replication.contract import profile

BASE, PRIOR = signals.BASE, signals.PRIOR
ROOT = Path(__file__).resolve().parent
OUT = E8.with_name('e2e19')
TASK = OUT.parent/'task-e2e19-kpre.md'
PREREG = ROOT/'PREREG_CN.md'
LEVELS = ('L1', 'L1.5', 'L2.0', 'L2.8')
HORIZONS = (5, 20)


def supply(context, stages, panel, features, original):
    first, last = map(context['di'].__getitem__, ea.PERIOD)
    period = range(first, last+1)
    books, resting, _ = signals.build(context, stages, panel, features, original['limits'],
                                      period, {BASE: {}})
    return period, books[BASE], resting


def early_signals(context, panel, features, book, resting):
    records, schedule = cases_for_segments(context)
    op, high, low, close = (panel[name] for name in ('open', 'high', 'low', 'close'))
    for d, items in schedule.items():
        for j, record in items:
            floor = float(low[d, j])
            channel = book.signals[d].get(j)
            if channel == 'B':
                floor = min(floor, float(close[d, j])-1.5*float(features.atr[d-1, j]))
            eligible = bool(channel) and 0 < floor < close[d, j]
            hit = j in resting[d] and isfinite(op[d, j]) and op[d, j] > 0 and high[d, j] > high[d-1, j]
            record['days'].append(dict(day=context['days'][d], close=bool(eligible), prior=bool(hit)))
    for record in records:
        record['first'] = {key: next((s['day'] for s in record['days'] if s[key]), None)
                           for key in ('close', 'prior')}
    return records


def frozen_queue(ledger, context, panel, features, resting, logits, mask, spans, period, settings):
    di, ci = context['di'], context['ci']
    opening, closing, high = (panel[name] for name in ('open', 'close', 'high'))
    opened, released = defaultdict(dict), defaultdict(set)
    for trade in ledger['trades']:
        j = ci[trade['code']]
        opened[di[trade['entry']]][j] = trade
        if trade['why'] != 'end':
            released[di[trade['exit']]].add(j)
    caps = {di[row['day']]: row['max_new'] for row in ledger['gate']}
    orders = prior.orders(panel, features, resting, logits, 'E-a', False, mask, {}, None,
                          gate=SimpleNamespace(daily_limit=caps.__getitem__))
    held = set()
    samples = defaultdict(list)
    book_days = Counter()
    pnl = Counter()

    def measure(group, d, j, price):
        paths = [float(closing[d+n, j]) if d+n < period.stop else float('nan') for n in HORIZONS]
        ratio = (1-settings['sell_cost'])/(1+settings['buy_cost'])
        samples[group].append([mark/price*ratio-1 if isfinite(mark) and mark > 0 else None for mark in paths])

    early_fills = set()
    for d in period:
        orders.reserve(d, held)
        filled = {row[1]: row[3] for row in orders(d, None, held, None)}
        baseline = opened[d]
        for j, trade in baseline.items():
            code = trade['code']
            if d in spans.get(code, ()):
                continue
            if j in filled:
                group = 'replaced'
            elif j in held:
                group = 'held'
            elif j not in resting[d]:
                group = 'ineligible'
            elif isfinite(opening[d, j]) and opening[d, j] > 0 and high[d, j] > high[d-1, j]:
                assert mask is None or not mask[d, j]
                group = 'displaced'
            else:
                group = 'untriggered'
            measure('base', d, j, trade['fill'])
            measure(group, d, j, trade['fill'])
            book_days[group] += di[trade['exit']]-d+int(trade['why'] == 'end')
            if trade['why'] != 'end':
                pnl[group] += trade['pnl']
        for j, price in filled.items():
            code = context['codes'][j]
            if d in spans.get(code, ()):
                early_fills.add((d, j))
                continue
            measure('prior', d, j, price)
            measure('repriced' if j in baseline else 'added', d, j, price)
        held.difference_update(released[d])
        held.update(baseline)
        assert len(held) <= 15
    data = {}
    for group, rows in samples.items():
        horizons = [[x for x in values if x is not None] for values in zip(*rows, strict=True)]
        data[group] = dict(count=len(rows), close_days=book_days[group], original_pnl=pnl[group],
                           forward={n: dict(count=len(v), mean=fmean(v) if v else None)
                                    for n, v in zip(HORIZONS, horizons, strict=True)})
    early = sum(any((d, ci[g['code']]) in early_fills for d in range(g['first'], (g['first']+g['peak'])//2+1))
                for g in context['snap']['legs'])
    return dict(groups=data, early_touched=early)


def qualified(segments, effects):
    counts = {k: sum(bool(row['first'][k]) for row in segments) for k in ('close', 'prior')}
    worse = []
    for level in ea.LEVELS:
        rows = [r['groups'] for r in effects if r['leverage'] == level]
        means = [fmean(row[k]['forward'][20]['mean'] for row in rows) for k in ('base', 'prior')]
        worse.append(means[1] <= means[0]-.02)
    return counts, counts['prior'] >= counts['close'] and not all(worse)


def main():
    started = perf_counter()
    require_systemd_limits()
    assert shutil.disk_usage(OUT).free >= 3*1024**3
    assert PREREG.read_bytes() == (OUT/PREREG.name).read_bytes()
    path = OUT/'preflight.json'
    assert not path.exists()
    seal = ea.reading(E8/'manifest.json')
    accounts_path, ledgers = [archive(E8, name) for name in (ACCOUNTS, LEDGERS)]
    refs = {(r['leverage'], r['seed']): r for r in ea.read_rows(accounts_path)
            if r['arm'] == BASE and r['pool'] == 'full' and r['sort'] == 'PF1'}
    context, stages, panel, features, _, original = prepare()
    ea.Q.OUT = OUT
    assert context['pins'] == seal['pins']
    period, regular, (resting, counts) = supply(context, stages, panel, features, original)
    segments = early_signals(context, panel, features, regular, resting)
    spans = segment_days(context)
    logits = ea.Preferences(context).values[0]
    seed = None
    effects = []
    for ledger in ea.read_rows(ledgers):
        if (ledger['arm'], ledger['pool'], ledger['sort']) != (BASE, 'full', 'PF1'):
            continue
        level, case_seed = ledger['leverage'], ledger['seed']
        if seed != case_seed:
            seed = case_seed
            mask = ea.mask_for(panel['close'].shape, seed)
            assert ea.mask_digest(mask) == seal['masks'][str(seed)]
        ref = refs.pop((level, seed))
        assert ea.Q.digest([ledger['trades'], ledger['curve']]) == ref['ledger_sha256']
        impact = frozen_queue(ledger, context, panel, features, resting, logits, mask, spans, period, ref['settings'])
        effects.append(dict(leverage=level, seed=seed, **impact))
    assert not refs and len(effects) == 22
    counts_by_segment, passed = qualified(segments, effects)
    assert counts_by_segment == dict(close=20, prior=21)
    files = (PREREG, TASK, Path(__file__), ROOT/'limited.sh', E8/'manifest.json', accounts_path, ledgers,
             Path(prior.__file__), Path(signals.__file__), profile.path_for('martin_luk'))
    result = dict(pass_gate=passed, counts=counts_by_segment, segments=segments, effects=effects,
                  daily={'close': fmean(r['a']+r['b'] for r in regular.counts.values()),
                         'prior': fmean(r['a'] for r in counts.values())},
                  inputs={str(p): ea.Q.sha(p) for p in files}, pins=context['pins'],
                  seconds=perf_counter()-started, peak_rss_mib=pools.peak_rss(),
                  provenance=profile.provenance_table(profile.load('martin_luk')))
    pools.DUMP(path, result)
    print({k: result[k] for k in ('pass_gate', 'counts', 'daily', 'seconds', 'peak_rss_mib')}, flush=True)


if __name__ == '__main__':
    main()
