"""Causal, stepped risk limits from a single account's own feedback."""
from collections import deque
from math import fsum

MODES = ('FB-R', 'FB-DD', 'FB-RK')
GROSS_CAPS = (2.8, 1.8, 1.)
RISK_CAPS = (.005, .0035, .0025)


class FeedbackGate:
    def __init__(self, mode):
        self.mode = mode
        self.recent = deque(maxlen=20)
        self.peak = 1.
        self.worst = 0.
        self.value = None
        self.band = self.tier = 0

    def update(self, trades, prior_equity):
        values = [trade['r'] for trade in trades]
        winner = any(r >= 2. for r in values)
        previous = self.tier
        if self.mode == 'FB-DD':
            self.peak = max(self.peak, prior_equity)
            value = 1. - prior_equity / self.peak
            band = int(value >= .15) + int(value >= .25)
            if self.tier:
                self.worst = max(self.worst, value)
            recovery = self.worst > 0 and value <= self.worst / 2
        else:
            self.recent.extend(values)
            value = fsum(self.recent) if len(self.recent) == self.recent.maxlen else None
            band = int(value <= -6.) + int(value <= -10.) if value is not None else 0
            recovery = self.value is not None and self.value <= -3. and value > -3.

        if band > max(self.band, self.tier):
            self.tier = band
        elif self.tier and (winner or recovery):
            self.tier -= 1
            self.worst = 0.
        if self.mode == 'FB-DD' and self.tier != previous and self.tier:
            self.worst = value
        self.band, self.value = band, value
        return dict(feedback_tier=self.tier, feedback_value=value, feedback_closed=len(values),
                    feedback_winner=winner, feedback_recovered=self.tier < previous)
