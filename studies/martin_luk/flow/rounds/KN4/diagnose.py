"""Attribute the frozen KN3 accounts to entry cohorts without replaying them."""
from collections import defaultdict
from functools import lru_cache
import csv
import hashlib
from math import fsum, isfinite
import os
from pathlib import Path
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.EX7.accounts import segment_days
from studies.martin_luk.flow.rounds.EX7.signals import stock_features, pf0
from studies.martin_luk.flow import js1_search
from studies.martin_luk.flow.rounds.KN3 import run as kn3
from studies.martin_luk.flow.rounds.MS1.measure import setup_for
from studies.trader_replication import standard_indicators as si

ROOT = Path(__file__).resolve().parent
OUT = kn3.OUT.with_name('kn4')
kn1, Q, ex1 = kn3.kn1, kn3.Q, kn3.ex1
IDENTITY = ('arm', 'leverage', 'seed')
ARMS = ('U1', 'T15n')
BENCHMARKS = {code: pf0.INDEX_FILES[code] for code in ('QQQ', 'SPY')}


def key(row):
    return tuple(row[k] for k in IDENTITY)


def source(dk2, preference):
    assert dk2 or preference
    return 'both' if dk2 and preference else 'dk2_only' if dk2 else 'preference_only'


class Stages:
    def __init__(self, panel, market):
        self.panel, self.market = panel, market
        self.stock = lru_cache(maxsize=1024)(self.stock)

    def stock(self, j):
        close, high, low = (self.panel[name][:, j] for name in ('close', 'high', 'low'))
        stage = pf0.states(pf0.stage(close, high, low)[0])
        ema = stock_features(close, high, low)['ema50_atr']
        lo, hi = si.roll(low, 20, 'min'), si.roll(high, 20, 'max')
        return stage, ema, si.divide(close - lo, hi - lo)


def frozen_context():
    """Load the independently pinned DK2 cache even if its build worktree was retired."""
    H = kn1.H
    _, snap = H.J.Q.INPUT.inputs()
    hashes = ex1.read(pf0.OUT / 'separability.json')['index_hashes']
    scores = []
    for code, path in BENCHMARKS.items():
        bars = pf0.etf_bars(path, snap['calendar'])
        assert hashlib.sha256(np.stack(tuple(bars.values())).tobytes()).hexdigest() == hashes[code]
        scores.append(pf0.stage(**bars)[0])
    market = pf0.states(np.mean(scores, axis=0))
    manifest = H.cache_manifest()
    assert manifest['files'] == ex1.read(kn1.dk2.OUT / 'results.json')['cache_files']
    paths = js1_search.input_paths()
    removed = {str(path) for path in paths if not path.is_file() and path.is_relative_to(H.J.CAPACITY)}
    assert removed <= manifest['signatures'].keys()
    manifest['signatures'] = {p: v for p, v in manifest['signatures'].items() if p not in removed}
    with (patch.object(js1_search, 'input_paths', lambda: [p for p in paths if str(p) not in removed]),
          patch.object(H, 'cache_manifest', lambda: manifest)):
        context = kn1.dk2.upstream.open_selection()
    Q.OUT = OUT
    print(f'Frozen DK2 cache verified. Retired build inputs: {len(removed)}.', flush=True)
    return context, Stages(context['A'], market)


def marked_parts(trade, settings, close, start, end, days, legs):
    """Reconcile cash and marks to the trade ledger, excluding the synthetic exit fee."""
    events = defaultdict(list)
    for event in trade['executions']:
        events[event['time']].append(event)
    inside = outside = shares = last_value = end_fee = 0.
    mark = float(close[start])
    for d in range(start, end + 1):
        day = days[d]
        flow = 0.
        for event in events[day]:
            action, qty, fill = (event[k] for k in ('action', 'shares', 'price'))
            if action == 'end':
                end_fee += qty * fill * settings['sell_cost']
                continue
            change = qty if action in ('entry', 'add') else -qty
            fee = settings['buy_cost' if change > 0 else 'sell_cost']
            flow -= (change + abs(change) * fee) * fill
            shares += change
        if isfinite(close[d]) and close[d] > 0:
            mark = float(close[d])
        value = shares * mark if abs(shares) > 1e-10 else 0.
        pnl = flow + value - last_value
        last_value = value
        if (trade['code'], day) in legs:
            inside += pnl
        else:
            outside += pnl
    kn1.audit.near(inside + outside - end_fee, trade['pnl'])
    return inside, outside


def stream(fold, accounts):
    files = [(kn3.OUT / f'ledgers-{fold}.jsonl.gz', 'U1')]
    baseline = (kn3.kn2.OUT / 'ledgers.jsonl.gz' if fold == 'pooled' else files[0][0])
    files.append((baseline, 'T15n'))
    seen = set()
    for path, arm in files:
        for ledger in kn1.jsonl(path, compressed=True):
            if ledger['arm'] != arm or ledger.get('pool', 'full') != 'full':
                continue
            item = key(ledger)
            row = accounts[item]
            assert item not in seen
            assert Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
            assert (ledger['curve']['days'][0], ledger['curve']['days'][-1]) == tuple(row['manifest']['period'])
            seen.add(item)
            yield row, ledger
    assert seen == accounts.keys()


def entries(fold, context, flags, stage, gate):
    members = kn1.open_lists(context, fold, kn1.OUT / 'watchlists.jsonl.gz')['K10']
    accounts = {key(row): row for row in kn1.jsonl(kn3.OUT / f'accounts-{fold}.jsonl')
                if row['arm'] in ARMS}
    assert set(accounts) == {(arm, lev, s) for arm in ARMS for lev in kn1.LEVELS for s in kn3.dn.SEEDS}
    legs = segment_days(context)
    days, di, ci = (context[k] for k in ('days', 'di', 'ci'))
    for row, ledger in stream(fold, accounts):
        arm, leverage, seed = key(row)
        exposure = defaultdict(list)
        for trade in ledger['trades']:
            if trade['side'] < 0:
                continue
            code, day, exit_day = (trade[k] for k in ('code', 'entry', 'exit'))
            d, j = di[day], ci[code]
            assert 0 < d <= di[exit_day] and day <= exit_day <= '2025-12-31'
            previous = d - 1
            # T15n has no supplement. Record its overlap with K10 as a common diagnostic label.
            dk2 = flags[d, j] == 15
            origin = source(dk2, code in members[d])
            assert arm != 'T15n' or dk2
            stock, ema, position = (values[previous] for values in stage.stock(j))
            market = stage.market[previous]
            inside, outside = marked_parts(trade, row['settings'], context['A']['close'][:, j],
                                           d, di[exit_day], days, legs)
            exposure['long_in_segment'].append(inside)
            exposure['long_outside'].append(outside)
            exposure[origin].append(trade['pnl'])
            yield dict(fold=fold, arm=arm, leverage=leverage, seed=seed, code=code,
                       entry=day, cutoff=str(days[previous]), exit=exit_day, source=origin,
                       stock=int(stock) if isfinite(stock) else '', market=int(market) if isfinite(market) else '',
                       ema50_atr=float(ema) if isfinite(ema) else '',
                       range20_position=float(position) if isfinite(position) else '',
                       setup=setup_for(trade, gate, context), kind=trade['kind'], reason=trade['why'],
                       in_segment=int((code, day) in legs), pnl=trade['pnl'], inside=inside, outside=outside)
        for label, value in row['measures']['attribution'].items():
            if label in ('long_outside', 'long_in_segment'):
                kn1.audit.near(fsum(exposure[label]), value)
        if arm == 'U1':
            for label, result in row['measures']['pnl']['total'].items():
                if label != 'short':
                    kn1.audit.near(fsum(exposure[label]), result['net'])


def main():
    assert os.environ.get('RFLOW_SELECTION_ONLY') == '1'
    kn3.ex5.resources(OUT)
    context, stage = frozen_context()
    config = ex1.read(ex1.OUT / 'results.json')
    assert config['pins'] == context['pins']
    features, flags, _ = kn1.dk2.upstream.prepare(context, None, saved_bands=config['bands'])
    del features
    theta = kn1.H.config(config['config'])
    gate = kn1.H.J.execution_inputs(context, theta, 'L2.8', 2, '2024', None)[4]
    for fold in kn3.FOLDS:
        with (OUT / f'entries-{fold}.csv').open('x', newline='') as stream:
            rows = entries(fold, context, flags, stage, gate)
            first = next(rows)
            writer = csv.DictWriter(stream, first.keys())
            writer.writeheader()
            writer.writerow(first)
            writer.writerows(rows)
        print(f'{fold}: ledger attribution verified. RSS {kn3.ex5.resources(OUT):.1f} MiB', flush=True)


if __name__ == '__main__':
    main()
