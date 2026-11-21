"""Selection-only breakout continuation, probe feedback, and PS1 budgets."""
from dataclasses import replace
from math import isfinite

import numpy as np

from studies.trader_replication.standard_indicators import ema

from .cache import index_bars
from .guard import sha256

BUDGETS = {
    'L2.8': ((2.8, .005, 5, 15), (1.8, .005, 4, 12), (.5, .0025, 1, 6), (.25, .0015, 1, 4)),
    'L1': ((1., .005, 5, 15), (1., .004, 4, 12), (.5, .0025, 1, 6), (.25, .0015, 1, 4)),
}
MODES = ('RS-a', 'RS-b', 'RS-c')


def market_state(above21, below50, rate):
    if above21 == 2 and rate >= .5:
        return 1
    if below50 == 2 and rate < .3:
        return 4
    return 3 if below50 or rate < .3 else 2


def continuation(panel, cloc, pending, scores, codes, ranker, sessions):
    """Each row uses only already-confirmed outcomes from the last ten breakout dates."""
    high, close = panel['high'], panel['close']
    first, last = sessions.start, sessions.stop - 1
    results = {first: (.4, 0)}
    outcomes, weak = {}, []
    rate = .4
    for day in range(first, last):
        if weak:
            resolved = outcomes[day-1]
            resolved[0] += sum(isfinite(close[day, j]) and close[day, j] > close[day-1, j] for j in weak)
            resolved[1] += len(weak)
        ranks = ranker.order((j for j in pending[day] if isfinite(scores[day, j])), day, scores, codes, True)
        broken = [j for j in ranks[:10] if high[day, j] > high[day-1, j]
                  and isfinite(close[day, j]) and close[day, j] > 0]
        weak = [j for j in broken if not cloc[day, j] >= .6]
        strong = len(broken) - len(weak)
        outcomes[day] = [strong, strong]
        outcomes.pop(day-10, None)
        wins, count = map(sum, zip(*outcomes.values()))
        if count >= 5:
            rate = wins / count
        results[day+1] = float(rate), count
    return results


def index_states(files, days):
    above21 = np.zeros(len(days), dtype=np.int8)
    below50 = np.zeros(len(days), dtype=np.int8)
    known = np.ones(len(days), dtype=bool)
    for name in ('QQQ', 'IWM'):
        price = index_bars(files[name], days)['close']
        line21, line50 = ema(price, 21), ema(price, 50)
        known &= np.isfinite(price) & np.isfinite(line21) & np.isfinite(line50)
        above21 += price > line21
        below50 += price < line50
    return above21, below50, known


def market_signals(runner, sensor, sessions, indexes):
    pending, _, _ = runner.book(sensor.universe)
    readings = continuation(runner.panel, runner.features.cloc, pending, runner.scores(sensor),
                            runner.context['codes'], sensor.ranker, sessions)
    above21, below50, known = indexes
    if not known[sessions.start-1:sessions.stop-1].all():
        raise ValueError('PS1 requires QQQ/IWM EMA readings for each prior close')
    return {d: dict(ps1_raw=market_state(above21[d-1], below50[d-1], rate),
                    ps1_rate=rate, ps1_samples=count, ps1_above21=int(above21[d-1]),
                    ps1_below50=int(below50[d-1])) for d, (rate, count) in readings.items()}


class RegimeSizing:
    def __init__(self, mode, level, signals):
        self.mode, self.budgets, self.signals = mode, BUDGETS[level], signals
        if mode == 'RS-d':
            if level != 'L2.8':
                raise ValueError('RS-d requires L2.8')
            strong, _, _, defensive = self.budgets
            self.budgets = strong, strong, defensive, defensive
        self.states, self.confirmed = {}, set()
        self.source_sha256 = sha256(__file__)

    def start(self, day, rules, positions, previous_close):
        signal = self.signals[day]
        state = signal['ps1_raw']
        previous_state = self.states.get(day-1, 2)
        reached = []
        if self.mode != 'RS-a':
            for j, position in positions.items():
                key = position.d0, j
                if (position.side == 1 and self.states[position.d0] >= 3 and key not in self.confirmed
                        and isfinite(previous_close[j])
                        and previous_close[j] >= position.fill + (position.fill - position.stop0)):
                    reached.append(j)
                    self.confirmed.add(key)
        if previous_state >= 3 and reached:
            state = min(state, previous_state - 1)
        if self.mode == 'RS-c':
            state = max(2, state)
        self.states[day] = state
        gross, risk, new, holdings = self.budgets[state-1]
        return (replace(rules, max_gross=gross, risk=risk, max_new_all=new, max_new_long=new, max_open=holdings),
                dict(signal, ps1_state=state, ps1_risk=risk, ps1_max_open=holdings,
                     ps1_confirmed=len(reached), ps1_unlocked=previous_state >= 3 and state < signal['ps1_raw']))
