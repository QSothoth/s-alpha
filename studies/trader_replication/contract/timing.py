"""Per-decision timing: when its inputs were known, when the order was placed, when it could fill.

Each decision of a run is (session index, phase) for three moments; a decision is causal when
known <= order <= fill, and a close-confirmed decision (entry or exit) filled at that same close is accepted only
as the recorded pre-close proxy (manifest.PROXIES): the board runs on a provisional bar 10-15 minutes before the
close and acts at the close.  On daily bars an entry and a stop touched on the same bar have no known order;
`same_bar_paths` marks them so the conservative result is kept and labelled.  docs/TRADER_PROTOCOL_CN.md section 9.
"""
from __future__ import annotations

from dataclasses import dataclass

from .manifest import PHASES


@dataclass(frozen=True)
class Moment:
    session: int
    phase: str

    def __post_init__(self):
        if self.phase not in PHASES:
            raise ValueError(f'phase {self.phase!r}: one of {PHASES}')

    @property
    def key(self):
        # next_open of session d is the open of session d + 1
        if self.phase == 'next_open':
            return (self.session + 1, PHASES.index('open'))
        return (self.session, PHASES.index(self.phase))


@dataclass(frozen=True)
class Decision:
    code: str
    action: str                 # open, add, reduce, exit
    known: Moment               # latest input it reads
    order: Moment               # when the order is placed
    fill: Moment                # earliest time it can fill
    proxy: str = ''


def problems(decision):
    k, o, f = decision.known.key, decision.order.key, decision.fill.key
    out = []
    if k > o:
        out.append('reads inputs known after the order')
    if o > f:
        out.append('fills before the order')
    close = (decision.known.session, PHASES.index('close'))
    if k == f == close and decision.proxy != 'preclose':
        out.append('fills at the close that confirmed it')
    return out


def check(decisions):
    """[(index, decision, problems)] for every non-causal decision."""
    return [(i, d, p) for i, d in enumerate(decisions) if (p := problems(d))]


def same_bar_paths(entry_session, entry_phase, stop_hit_sessions):
    """True when the stop was touched on the entry bar after an entry before the close: on daily bars the
    intraday order of entry and stop is unknown, so the result is kept conservative and labelled path-unknown."""
    return entry_phase in ('open', 'intraday') and entry_session in set(stop_hit_sessions)
