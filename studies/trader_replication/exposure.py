"""A trader's leverage as a breathing envelope, not a constant multiplier (v5 standard component).

The account's ceiling follows what the market and his own book allow, session by session, using only what was
known at the prior close.  Two ceilings: new entries (entry_gross) and add-ons to open winners (add_gross).

    defence   the market gate is shut (deep red): no new entries, no add-ons; open positions run off on their own
              stops and trails, so the account drifts to cash (0x);
    trial     no confirmed winner (closed >= confirm_r R above the fill and above the fast EMA): entries and
              add-ons up to trial_gross (e.g. 1.0x);
    contract  confirmed winners, but the last closed trades are not "normal" (warm-up or negative): new entries
              back to trial_gross, the confirmed winners may still be added to (add_gross as below);
    warm      confirmed winners >= min_confirmed and normal feedback: entries up to warm_gross (e.g. 1.8x);
              add-ons up to warm_gross while fewer than peak_confirmed winners are confirmed;
    peak      >= peak_confirmed confirmed winners: add-ons to them may take the account to max_gross
              (Martin 2.8x, Flanders 2.2x, Zanger / Clement 2.0x, Kell / Medeiros 1.5x).

With the defaults (min_confirmed = peak_confirmed = 1) the ceilings are those of Martin's frozen MW-b
(studies/martin_luk/flow/lab/ar4.py Exposure('MW-b'): entries 1.0x, 1.8x with a confirmed winner and normal
feedback; proof add-ons -- which need the position itself confirmed -- to the index cap, 2.8x); the unit test
replays ar4.Exposure.start on every case.  MW-b's slot and daily-count limits (5 / 7 / 8 names, 3 / 4 a day) are
not modelled here.  Martin's registered twin runs ar4 itself for parity.  summarize_exposure() reports the realised
distribution for the v5 gap card: a 2.8x ceiling with a median near 1x is a breathing account, not 2.8x leverage.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

STATES = ('defence', 'trial', 'contract', 'warm', 'peak')
FEEDBACK = ('warmup', 'normal', 'positive', 'negative')
MW_B_FEEDBACK = {'未满十笔': 'warmup', '正常': 'normal'}       # engine feedback labels; any other is 'negative'


def mw_b_feedback(status):
    return MW_B_FEEDBACK.get(status, 'negative')


@dataclass(frozen=True)
class Budget:
    state: str
    entry_gross: float          # ceiling of the account's gross after a new entry
    add_gross: float            # ceiling after an add-on to an open position


def confirmed_winners(positions, prior_close, fast_ema, confirm_r=1.):
    """Open longs whose prior close is >= confirm_r R above the fill and above the fast EMA.
    positions: iterable of (fill, initial_stop, prior_close, prior_fast_ema)."""
    n = 0
    for fill, stop, close, ema in positions:
        if np.isfinite(close) and np.isfinite(ema) and close >= fill + confirm_r * (fill - stop) and close > ema:
            n += 1
    return n


@dataclass(frozen=True)
class ExposureEnvelope:
    trial_gross: float = 1.
    warm_gross: float = 1.8
    max_gross: float = 2.8
    min_confirmed: int = 1
    peak_confirmed: int = 1
    confirm_r: float = 1.

    def __post_init__(self):
        if not 0 < self.trial_gross <= self.warm_gross <= self.max_gross:
            raise ValueError('need 0 < trial_gross <= warm_gross <= max_gross')
        if not 1 <= self.min_confirmed <= self.peak_confirmed:
            raise ValueError('need 1 <= min_confirmed <= peak_confirmed')

    def budget(self, *, gate_open, confirmed, feedback):
        """The ceilings for the coming session from the prior close's gate, confirmed winners and feedback."""
        if feedback not in FEEDBACK:
            raise ValueError(f'feedback {feedback!r} not in {FEEDBACK}')
        if not gate_open:
            return Budget('defence', 0., 0.)
        if confirmed < self.min_confirmed:
            return Budget('trial', self.trial_gross, self.trial_gross)
        add = self.max_gross if confirmed >= self.peak_confirmed else self.warm_gross
        if feedback in ('warmup', 'negative'):
            return Budget('contract', self.trial_gross, add)
        return Budget('peak' if add == self.max_gross else 'warm', self.warm_gross, add)

    def path(self, sessions):
        """Budgets for a sequence of dict(gate_open, confirmed, feedback)."""
        return [self.budget(**s) for s in sessions]


def feedback_status(recent_pnls, window=10, min_trades=10):
    """'warmup' before min_trades closed trades, 'negative' when the last window lose money in sum, else 'normal'
    ('positive' when they also win more often than not)."""
    tail = list(recent_pnls)[-window:]
    if len(tail) < min_trades:
        return 'warmup'
    total = float(np.sum(tail))
    if total < 0:
        return 'negative'
    return 'positive' if sum(p > 0 for p in tail) * 2 > len(tail) else 'normal'


def summarize_exposure(daily_gross_series, max_gross):
    """Distribution of the realised daily gross (long + short notional / equity at the close)."""
    g = np.asarray(daily_gross_series, float)
    g = g[np.isfinite(g)]
    if not len(g):
        return dict(n=0, max_gross=float(max_gross))
    q = np.percentile(g, [25, 50, 75, 90])
    eps = 1e-9
    return dict(n=int(len(g)), max_gross=float(max_gross), min=float(g.min()), p25=float(q[0]),
                median=float(q[1]), p75=float(q[2]), p90=float(q[3]), max=float(g.max()),
                mean=float(g.mean()), zero_days_frac=float(np.mean(g <= eps)),
                above_1x_frac=float(np.mean(g > 1 + eps)), above_2x_frac=float(np.mean(g > 2 + eps)),
                at_ceiling_frac=float(np.mean(g >= max_gross * .95)))
