"""Winner-only closing rules and the AUD7 first-session protection convention."""

from datetime import date
from itertools import groupby
from math import isfinite
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.AD1.engine import substitute
from studies.martin_luk.flow.rounds.E2E1.engine import manager
from studies.martin_luk.flow.rounds.E2E2.gate import adapt
from studies.martin_luk.flow.rounds.E2E13 import prior

ARMS = {'X-2c': 'winner_ema21_2close', 'X-50': 'winner_ema50', 'X-wk': 'winner_prior_week'}
ENTRY_STOP = 'entry_day_prior_low'
MAIN, STRESS = 'written', 'entry_day_stop'


def previous_weeks(days, lows):
    """Map each market session to its immediately preceding completed ISO week."""
    slots = []
    completed = [np.full(lows.shape[1], np.nan, dtype=lows.dtype)]
    previous = None
    for week, group in groupby(range(len(days)), key=lambda d: date.fromisoformat(days[d]).isocalendar()[:2]):
        sessions = list(group)
        if previous is not None:
            assert previous < week
        slots.extend([len(completed)-1] * len(sessions))
        bars = lows[sessions]
        completed.append(np.fmin.reduce(np.where((bars > 0) & np.isfinite(bars), bars, np.nan), axis=0))
        previous = week
    return np.asarray(slots), np.asarray(completed)


class Lines:
    def __init__(self, days, panel):
        self.panel = panel
        self.week_slots, self.week_lows = previous_weeks(days, panel['low'])

    def threshold(self, arm, d, j, armed_before):
        panel = self.panel
        slow = float(panel['e21'][d, j])
        if arm == 'X-2c':
            prev_open = float(panel['open'][d-1, j])
            prev_close = float(panel['close'][d-1, j])
            below = (armed_before and 0 < prev_open < float('inf') and
                     0 < prev_close < float(panel['e21'][d-1, j]))
            return slow if below else -float('inf')
        if arm == 'X-50':
            return float(panel['e50'][d, j])
        if arm == 'X-wk':
            low = float(self.week_lows[self.week_slots[d], j])
            return low if isfinite(low) else slow
        return slow


winner_manager = adapt(manager, [
    ('panel, features, trace):', 'panel, features, trace, policy, lines, arm):'),
    ('        position.daily_exit_ema21 |= gain >= 2',
     '        armed_before = position.daily_exit_ema21\n        position.daily_exit_ema21 |= gain >= 2'),
    ('        line = slow if position.daily_exit_ema21 else fast',
     '''        line, line_reason = policy.line(position, fast, slow)
        if line_reason == 'ema21' and arm in ARMS:
            line, line_reason = lines.threshold(arm, d, j, armed_before), ARMS[arm]'''),
    ("reason = 'ema21' if position.daily_exit_ema21 else 'ema9'", 'reason = line_reason'),
    ('if price < position.stop0:', "if price < panel['low'][position.d0, j]:"),
], ARMS=ARMS)


class Policy(prior.PriorPolicy):
    def __init__(self, context, flags, level, arm, lines):
        super().__init__(context, flags, level)
        self.variant, self.lines = arm, lines

    def binding(self, simulate, panel, features):
        if self.variant not in ARMS:
            return super().binding(simulate, panel, features)
        normal = winner_manager(panel, features, None, self, self.lines, self.variant)

        def manage(position, d):
            if d == position.d0:
                if not features.cloc[d, position.j] >= .6:
                    return prior.WEAK_EXIT, 1.
                return None
            return normal(position, d)

        def run(market, *args, **kwargs):
            return simulate(dict(market, e2e1_manage=manage, e2e5_policy=self), *args, **kwargs)

        return run


def replays():
    written = prior.replay_functions()
    original = prior.transform

    def stress_transform(source):
        source = original(source)
        source = substitute(source, 'return float(l[q.d0, q.j]) if d > q.d0 else -np.inf',
                            'return float(l[q.d0, q.j]) if d > q.d0 else q.stop0')
        return substitute(source,
                          "slipped(q, stop_now, d), d, 'stop', 'intraday', 'prior_close')",
                          "slipped(q, stop_now, d), d, 'entry_day_prior_low' if d == q.d0 else 'stop', "
                          "'intraday', 'prior_close')")

    with patch.object(prior, 'transform', stress_transform):
        stress = prior.replay_functions()
    return {MAIN: written, STRESS: stress}
