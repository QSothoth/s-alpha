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
replays ar4.Exposure.start on every case.  Optional limits on top:

    open_slots, daily_slots   names held and new names a session as (negative feedback, base, warm)
                              (MW-b: 5 / 7 / 8 names, 3 / 3 / 4 a day);
    index_gross, index_daily  ceilings by the index tier of the prior close, 0 = strongest (MW-b: 2.8 / 1.8 / 1.0x,
                              5 / 5 / 2 a day); they bind entries and add-ons alike.

system.simulate runs an envelope from AccountRules.exposure (from_options; MW_B holds the MW-b options): it
alone computes the inputs, from the prior close.  DrawdownDefence is the account's drawdown guard.
summarize_exposure() reports the realised distribution for the v5 gap card: a 2.8x ceiling with a median near 1x is
a breathing account, not 2.8x leverage.
"""
from __future__ import annotations

from bisect import bisect_right
from calendar import monthrange
from dataclasses import dataclass
from datetime import date
from math import fsum

import numpy as np

STATES = ('defence', 'trial', 'contract', 'warm', 'peak')
FEEDBACK = ('warmup', 'normal', 'positive', 'negative')
MW_B_FEEDBACK = {'未满十笔': 'warmup', '正常': 'normal'}       # engine feedback labels; any other is 'negative'
MIN_WIN_RATE = .15      # fewer winners than this in the window is negative feedback, whatever they netted
MW_B = dict(trial_gross=1., warm_gross=1.8, max_gross=2.8, open_slots=(5, 7, 8), daily_slots=(3, 3, 4),
            index_gross=(2.8, 1.8, 1.), index_daily=(5, 5, 2))


def mw_b_feedback(status):
    return MW_B_FEEDBACK.get(status, 'negative')


@dataclass(frozen=True)
class Budget:
    state: str
    entry_gross: float          # ceiling of the account's gross after a new entry
    add_gross: float            # ceiling after an add-on to an open position
    max_open: int | None = None         # names held, None = the rules' own
    max_new_all: int | None = None      # new names this session, None = the rules' own; 0 = none
    index_gross: float | None = None    # the index tier's ceiling, when the envelope has one


def confirmed_winners(positions, prior_close=None, fast_ema=None, confirm_r=1.):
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
    open_slots: tuple = ()      # (negative feedback, base, warm); () = the rules' own
    daily_slots: tuple = ()
    index_gross: tuple = ()     # by the prior close's index tier; () = no index ceiling
    index_daily: tuple = ()
    window: int = 10            # closed long trades the feedback reads
    min_win_rate: float = MIN_WIN_RATE
    fast: str = 'e9'            # the line a confirmed winner closes above
    gate: str = ''              # named daily booleans: False at the prior close shuts the account
    index: str = ''             # named daily index tiers, needed by index_gross / index_daily

    def __post_init__(self):
        for name in ('open_slots', 'daily_slots', 'index_gross', 'index_daily'):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        if not 0 < self.trial_gross <= self.warm_gross <= self.max_gross:
            raise ValueError('need 0 < trial_gross <= warm_gross <= max_gross')
        if not 1 <= self.min_confirmed <= self.peak_confirmed:
            raise ValueError('need 1 <= min_confirmed <= peak_confirmed')
        if any(slots and len(slots) != 3 for slots in (self.open_slots, self.daily_slots)):
            raise ValueError('slots are (negative feedback, base, warm)')
        if self.index_gross and self.index_daily and len(self.index_gross) != len(self.index_daily):
            raise ValueError('index_gross and index_daily cover the same tiers')
        if self.window < 1 or not 0 <= self.min_win_rate <= 1:
            raise ValueError('invalid feedback window')

    @classmethod
    def from_options(cls, options):
        """The envelope of a JSON options dict (AccountRules.exposure)."""
        return cls(**options)

    def budget(self, *, gate_open, confirmed, feedback, index_tier=None):
        """The ceilings for the coming session from the prior close's gate, confirmed winners, feedback and index
        tier."""
        if feedback not in FEEDBACK:
            raise ValueError(f'feedback {feedback!r} not in {FEEDBACK}')
        if not gate_open:
            return Budget('defence', 0., 0., max_new_all=0)
        warm = confirmed >= self.min_confirmed and feedback in ('normal', 'positive')
        if confirmed < self.min_confirmed:
            state, entry, add = 'trial', self.trial_gross, self.trial_gross
        else:
            add = self.max_gross if confirmed >= self.peak_confirmed else self.warm_gross
            if warm:
                state, entry = 'peak' if add == self.max_gross else 'warm', self.warm_gross
            else:
                state, entry = 'contract', self.trial_gross
        step = 0 if feedback == 'negative' else 2 if warm else 1
        slots = self.open_slots[step] if self.open_slots else None
        daily = self.daily_slots[step] if self.daily_slots else None
        ceiling = None
        if self.index_gross or self.index_daily:
            tiers = len(self.index_gross or self.index_daily)
            if index_tier is None or not 0 <= index_tier < tiers:
                raise ValueError(f'index tier {index_tier!r}: 0 .. {tiers - 1}')
            if self.index_gross:
                ceiling = self.index_gross[index_tier]
                entry, add = min(entry, ceiling), min(add, ceiling)
            if self.index_daily:
                cap = self.index_daily[index_tier]
                daily = cap if daily is None else min(daily, cap)
        return Budget(state, entry, add, slots, daily, ceiling)

    def path(self, sessions):
        """Budgets for a sequence of dict(gate_open, confirmed, feedback)."""
        return [self.budget(**s) for s in sessions]


def feedback_status(recent_pnls, window=10, min_trades=10, min_win_rate=MIN_WIN_RATE):
    """'warmup' before min_trades closed trades; 'negative' when the last window wins less often than min_win_rate
    (one of ten, even netting a gain) or loses money in sum, as MW-b's feedback; else 'normal' ('positive' when
    they also win more often than not)."""
    tail = list(recent_pnls)[-window:]
    if len(tail) < min_trades:
        return 'warmup'
    wins = sum(p > 0 for p in tail)
    if wins / len(tail) < min_win_rate or fsum(tail) < 0:
        return 'negative'
    return 'positive' if wins * 2 > len(tail) else 'normal'


def months_before(day, months):
    d = date.fromisoformat(str(day)[:10])
    year, month = divmod(d.year * 12 + d.month - 1 - months, 12)
    return date(year, month + 1, min(d.day, monthrange(year, month + 1)[1])).isoformat()


@dataclass(frozen=True)
class DrawdownDefence:
    """On while the account closes `drawdown` or more under its peak after a run: the prior close at least `runup`
    above the close `months` months before it.  A new account has no run behind it and is never in defence."""
    drawdown: float = .15
    runup: float = .50
    months: int = 3

    def __post_init__(self):
        if not 0 < self.drawdown < 1 or self.runup < 0 or self.months < 1:
            raise ValueError('invalid drawdown defence')

    def active(self, days, closes, equity, peak):
        """days / closes: the account's completed sessions before this one; equity: this close; peak: the highest
        close up to this one, the starting equity included."""
        if not len(closes) or equity > (1 - self.drawdown) * peak:
            return False
        k = bisect_right(days, months_before(days[-1], self.months)) - 1
        return bool(k >= 0 and closes[k] > 0 and closes[-1] >= (1 + self.runup) * closes[k])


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
