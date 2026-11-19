"""Attribute frozen E-a equity changes by the information available before each session."""
from collections import defaultdict, deque
from math import fsum, isclose, isfinite

import numpy as np

from studies.martin_luk.flow.rounds.E2E1 import diagnose as ea
from studies.martin_luk.flow.rounds.E2E1.run import read_rows, reading
from studies.martin_luk.flow.rounds.EX7.signals import pf0
from studies.trader_replication.standard_indicators import ema

OUT = ea.OUT.with_name('e2e2')
INDEX_FILES = {name: pf0.INDEX_FILES[name] for name in ('QQQ', 'SPY')}
INDEX_FILES['IWM'] = INDEX_FILES['QQQ'].with_name('US.IWM.csv')
STATES = ('空头', '震荡', '多头')


def market_inputs(days):
    bars = {name: pf0.etf_bars(path, days) for name, path in INDEX_FILES.items()}
    scores = {name: pf0.stage(**series)[0] for name, series in bars.items()}
    states = {name: pf0.states(score) for name, score in scores.items()}
    states['QQQ/SPY'] = pf0.states((scores['QQQ'] + scores['SPY']) / 2)
    below = {}
    for name in ('QQQ', 'IWM'):
        price = bars[name]['close']
        line = ema(price, 50)
        below[name] = np.where(np.isfinite(price) & np.isfinite(line), price < line, np.nan)
    return states, below


def feedback(recent):
    if len(recent) < 10:
        return '未满十笔', None, None
    wins = sum(pnl > 0 for pnl in recent)
    pnl = fsum(recent)
    weak_win, weak_pnl = wins / 10 < .15, pnl < 0
    return ('两项弱' if weak_win and weak_pnl else '仅胜率弱' if weak_win else
            '仅损益弱' if weak_pnl else '正常'), wins, pnl


def marks(ledger, panel, context):
    """Replay close holdings from actual fills. The synthetic final sale is a mark."""
    changes = defaultdict(lambda: defaultdict(float))
    for trade in ledger['trades']:
        assert trade['side'] == 1
        for event in trade['executions']:
            action = event['action']
            if action != 'end':
                changes[event['time']][trade['code']] += event['shares'] * (1 if action in ('entry', 'add') else -1)
    held, previous = {}, {}
    for day, equity in zip(ledger['curve']['days'], ledger['curve']['equity'], strict=True):
        d = context['di'][day]
        for code, delta in changes[day].items():
            shares = held.get(code, 0.) + delta
            if abs(shares) <= 1e-12:
                held.pop(code, None)
            else:
                assert shares > 0
                held[code] = shares
        weights = {}
        for code, shares in held.items():
            j = context['ci'][code]
            close = float(panel['close'][d, j])
            if isfinite(close) and close > 0:
                previous[code] = close
            elif code not in previous:
                prices = panel['close'][:d, j]
                previous[code] = float(prices[np.flatnonzero(np.isfinite(prices) & (prices > 0))[-1]])
            weights[code] = shares * previous[code] / equity
        yield day, equity, weights


def identity(row):
    return row['pool'], row['leverage'], row['seed']


def archived(path):
    return (row for row in read_rows(path) if row['arm'] == 'E-a'
            and row['fold'] == 'pooled' and not row['delayed'])


def account_days(ledger, panel, context, states, below):
    exits = defaultdict(list)
    for trade in ledger['trades']:
        if trade['side'] == 1 and trade['why'] != 'end':
            exits[trade['exit']].append(trade['pnl'])
    recent = deque(maxlen=10)
    prev_equity, prev_gross, prev_holdings = 1., 0., 0
    start_2025 = None
    days = []
    for day, equity, weights in marks(ledger, panel, context):
        if day.startswith('2025'):
            if start_2025 is None:
                start_2025 = prev_equity
            p = context['di'][day] - 1
            state = {name: STATES[int(values[p])] for name, values in states.items()}
            index_below = int(below['QQQ'][p]) + int(below['IWM'][p])
            status, wins, pnl = feedback(recent)
            days.append(dict(day=day, pnl=(equity-prev_equity)/start_2025, ret=equity/prev_equity-1,
                             prior_gross=prev_gross, prior_holdings=prev_holdings, states=state,
                             index_below=index_below, feedback=status, wins=wins,
                             feedback_pnl=None if pnl is None else pnl/start_2025))
        prev_equity, prev_gross, prev_holdings = equity, fsum(weights.values()), len(weights)
        recent.extend(exits[day])
    assert isclose(fsum(row['pnl'] for row in days), prev_equity/start_2025-1, abs_tol=1e-12)
    return days


def main():
    context, _, panel = ea.load()
    ea.Q.OUT = OUT
    seal = reading(ea.OUT/'manifest.json')
    assert context['pins'] == seal['pins']
    states, below = market_inputs(context['days'])
    accounts = {identity(row): row for row in archived(ea.OUT/'accounts.jsonl') if row['pool'] == 'full'}
    results = {}
    for ledger in archived(ea.OUT/'ledgers.jsonl.gz'):
        pool, leverage, seed = key = identity(ledger)
        if pool != 'full' or leverage != 'L2.8':
            continue
        assert ea.Q.digest([ledger['trades'], ledger['curve']]) == accounts[key]['ledger_sha256'] == ledger['sha256']
        days = account_days(ledger, panel, context, states, below)
        assert isclose(fsum(d['pnl'] for d in days), accounts[key]['periods']['returns']['year']['2025'],
                       abs_tol=1e-10)
        results[str(seed)] = days
    assert set(results) == {str(seed) for seed in range(11)}
    OUT.mkdir(exist_ok=True)
    result = dict(pins=context['pins'], benchmarks={str(path): ea.Q.sha(path) for path in INDEX_FILES.values()},
                  accounts=results)
    with (OUT/'diagnosis.json').open('w', encoding='utf-8') as stream:
        ea.write_row(stream, result)
    for label, test in (
        ('all', lambda d: True),
        ('index both below', lambda d: d['index_below'] == 2),
        ('combined bearish', lambda d: d['states']['QQQ/SPY'] == '空头'),
        ('IWM bearish', lambda d: d['states']['IWM'] == '空头'),
        ('weak feedback', lambda d: d['feedback'] not in ('正常', '未满十笔')),
        ('both below and gross >= 2.52', lambda d: d['index_below'] == 2 and d['prior_gross'] >= 2.52),
    ):
        selected = [day for days in results.values() for day in days if test(day)]
        print(f'{label}: {len(selected)/11:.2f} days, {fsum(d["pnl"] for d in selected)/11:+.2%} annual contribution')


if __name__ == '__main__':
    main()
