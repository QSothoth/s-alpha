"""Screen entries and exits against frozen positions and funded queues."""
from collections import Counter, defaultdict
import csv
from itertools import groupby
from math import isclose, isfinite
from time import perf_counter
from types import SimpleNamespace

from studies.martin_luk.flow.rounds.E2E11.measure import stop_hit
from studies.martin_luk.flow.rounds.RG1.run import identity, segment_targets

from .engine import ARMS, BASE, ENTRY, entry, orders, qo, ea, vr

HORIZONS = (5, 20)
EFFECTS = ('retained', 'ep_added', 'gap_blocked', 'ep_overlap', 'queue_displaced')


def weak_variant(variant, level):
    if variant in ('F-a', 'F-b'):
        return 'C-uw'
    return 'C-50' if level == 'L2.8' else 'K-pre'


def qualify(hits):
    return [arm for arm in ARMS if len(hits[arm]) >= len(hits[BASE])]


def screen(panel, features, context, books, ep, logits, spans, refs, files, masks):
    started = perf_counter()
    targets, segments = segment_targets(context)
    days, di, ci, codes = (context[k] for k in ('days', 'di', 'ci', 'codes'))
    last = di[qo.PERIOD[-1]]
    entry_book = books['F-b']
    raw = {arm: set() for arm in (BASE, 'F-b')}
    for (d, j), keys in targets.items():
        for arm in raw:
            if (channel := books[arm][d].get(j)) and entry(panel, features, d, j, channel, ep, arm in ENTRY):
                raw[arm].update(keys)
    hits = {BASE: raw[BASE], 'F-a': raw[BASE], 'F-b': raw['F-b'], 'F-c': raw['F-b']}
    chosen = qualify(hits)
    effects = defaultdict(Counter)
    frozen = defaultdict(Counter)
    tails = defaultdict(lambda: defaultdict(list))
    samples = {}
    read = set()
    with files[qo.PLANS].open(newline='', encoding='utf-8') as stream:
        plans = groupby(csv.DictReader(stream), key=identity)
        for ledger, (key, rows) in zip(ea.read_rows(files[vr.LEDGERS]), plans, strict=True):
            assert key == identity(ledger) and key not in read
            read.add(key)
            level, seed = key
            ref = refs[key]
            assert ea.Q.digest([ledger['trades'], ledger['curve']]) == ref['ledger_sha256'] == ledger['sha256']
            mask = ea.mask_for(panel['close'].shape, seed)
            assert ea.mask_digest(mask) == ref['mask_sha256'] == masks[str(seed)]
            buy, sell = (ref['settings'][field] for field in ('buy_cost', 'sell_cost'))
            net = (1-sell)/(1+buy)
            caps = {di[g['day']]: g['max_new'] for g in ledger['gate']}
            gate = SimpleNamespace(daily_limit=caps.__getitem__)
            providers = {arm: orders(panel, features, book, logits, '', False, mask, {}, None,
                                     gate=gate, ep=ep, cap=arm in ENTRY)
                         for arm, book in ((BASE, books[BASE]), ('F-b', entry_book))}
            fills = defaultdict(dict)
            for trade in ledger['trades']:
                d, j = di[trade['entry']], ci[trade['code']]
                assert qo.PERIOD[0] <= trade['entry'] <= trade['exit'] <= qo.PERIOD[-1]
                fills[d][j] = trade

            def observe(label, d, j, price, trade=None):
                entry_day = di[trade['entry']] if trade is not None else d
                if entry_day in spans.get(codes[j], ()):
                    return
                stat = effects[level, days[d][:4], label]
                stat['n'] += 1
                for n in HORIZONS:
                    end = d+n
                    mark = float(panel['close'][end, j]) if end <= last else 0.
                    if 0 < mark < float('inf'):
                        stat[f'n{n}'] += 1
                        stat[f'sum{n}'] += mark/price*net-1
                if trade is not None and label == 'retained' and d+20 <= last:
                    stop = float(panel['low'][di[trade['entry']], j])
                    hit = stop_hit(panel, j, d, d+20, stop)
                    mark = hit[1] if hit else float(panel['close'][d+20, j])
                    if 0 < mark < float('inf'):
                        stat['n_stop20'] += 1
                        stat['sum_stop20'] += mark/price-1

            held, before = set(), 1.
            signal_hits = defaultdict(set)
            entry_hits = set()
            proofs = Counter()
            for plan, g, (day, equity, weights) in zip(rows, ledger['gate'], qo.marks(ledger, panel, context),
                                                     strict=True):
                assert plan['day'] == g['day'] == day
                d = di[day]
                assert g['cutoff'] == days[d-1] and isclose(before, float(plan['equity']), abs_tol=1e-9)
                rules = SimpleNamespace(max_gross=g['max_gross'], buy_cost=buy, sell_cost=sell)
                triggered = {}
                for arm, provider in providers.items():
                    provider.reserve(d, held, before, float(plan['gross']), rules, qo.TRIAL_WEIGHT)
                    triggered[arm] = {row[1]: row[3] for row in provider(d, None, held, None)}
                    provider_plan = provider.plans.pop(d)
                    if arm == BASE:
                        for k in ('room', 'budget', 'reserved', 'submitted', 'triggers'):
                            assert isclose(provider_plan[k], float(plan[k]), abs_tol=1e-9), (key, day, k)
                    for j in triggered[arm]:
                        signal_hits[arm].update(targets.get((d, j), ()))
                baseline, changed = triggered[BASE], triggered['F-b']
                assert fills[d].keys() <= baseline.keys() and len(fills[d]) == int(plan['filled']) == g['entries']
                for j, trade in fills[d].items():
                    price = trade['fill']
                    assert price == baseline[j]
                    entry_hits.update(targets.get((d, j), ()))
                    close = float(panel['close'][d, j])
                    if trade['why'] == qo.prior.WEAK_EXIT and close >= price:
                        end = di[trade['exit']]
                        observe('retained', end, j, trade['executions'][-1]['price'], trade)
                    if entry(panel, features, d, j, 'A', ep, True) is None:
                        observe('gap_blocked', d, j, price)
                    elif j not in changed:
                        observe('queue_displaced', d, j, price)
                    proofs['day0_threshold'] += int(close >= price + (price-trade['stop'])
                                                   and close > panel['e9'][d, j])
                for j, price in changed.items():
                    if entry_book[d][j] == 'B':
                        observe('ep_overlap' if j in baseline else 'ep_added', d, j, price)
                held, before = {ci[code] for code in weights}, equity
            for arm, keys in signal_hits.items():
                frozen[level, arm].update(segments[k]['first'][:4] for k in keys)
            frozen[level, 'original_fills'].update(segments[k]['first'][:4] for k in entry_hits)
            actual = tail_losses(ledger, panel, context, buy, sell)
            for name, losses in actual.items():
                tails[level][name].extend(losses)
            samples[f'{level}/{seed}'] = dict(proofs)
    assert read == refs.keys()
    return dict(chosen=chosen, segments=segments, raw={arm: sorted(keys) for arm, keys in hits.items()},
                funded={level: {arm: dict(frozen[level, arm]) for arm in (BASE, 'F-b', 'original_fills')}
                        for level in ea.LEVELS},
                effects={level: {year: {label: dict(effects[level, year, label]) for label in EFFECTS}
                                 for year in ea.YEARS} for level in ea.LEVELS},
                proofs=samples, seconds=perf_counter()-started), tails


def tail_losses(ledger, panel, context, buy, sell):
    """First-fill to close loss and full-session low exposure, per trade."""
    losses = defaultdict(list)
    net = (1-sell)/(1+buy)
    for trade in ledger['trades']:
        d, j = context['di'][trade['entry']], context['ci'][trade['code']]
        for name in ('close', 'low'):
            mark = float(panel[name][d, j])
            if isfinite(mark) and mark > 0:
                losses[name].append(max(0., 1-mark/trade['fill']*net))
    return losses
