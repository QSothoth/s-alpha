"""User-approved stock-account behavior limits, 2026-11-22."""
from __future__ import annotations

import hashlib
import json
import math
from types import MappingProxyType

APPROVED = "2026-11-22"
MAX_POSITION = .30
MAX_OPEN = 15
MIN_TRADES_PER_YEAR = 52
MIN_CLOSED = 30
MIN_TWO_YEAR_RETURN = 0.
MIN_PLACEBO_RANK = .60
DEFAULT_WIN_RATE = .35
WIN_RATE_EXCEPTIONS = MappingProxyType({
    "qullamaggie": .42,
    "mark_minervini": .55,
    "evan_medeiros": .78,
})


def win_rate_limit(trader):
    return WIN_RATE_EXCEPTIONS.get(trader, DEFAULT_WIN_RATE)


def digest():
    payload = dict(approved=APPROVED, max_position=MAX_POSITION, max_open=MAX_OPEN,
                   min_trades_per_year=MIN_TRADES_PER_YEAR, min_closed=MIN_CLOSED,
                   min_two_year_return=MIN_TWO_YEAR_RETURN, default_win_rate=DEFAULT_WIN_RATE,
                   win_rate_exceptions=dict(WIN_RATE_EXCEPTIONS), daily_entry_cap_required=True,
                   min_placebo_rank=MIN_PLACEBO_RANK)
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def limits_problems(max_position, max_open, daily_cap):
    return [name for name, valid in {
        "max_position": math.isfinite(max_position) and 0 < max_position <= MAX_POSITION,
        "max_open": 0 < max_open <= MAX_OPEN,
        "daily_entry_cap": bool(daily_cap),
    }.items() if not valid]


def account_problems(trader, closed, win_rate, opened_by_year, two_year_return, *, years):
    """Apply only to the full frozen comparison window, with both years explicit."""
    problems = []
    if closed < MIN_CLOSED or win_rate is None or not math.isfinite(win_rate):
        problems.append("win_rate_unmeasured")
    elif not 0 <= win_rate <= win_rate_limit(trader):
        problems.append("win_rate")
    for year in years:
        if opened_by_year.get(year, 0) < MIN_TRADES_PER_YEAR:
            problems.append(f"trades_per_year:{year}")
    if not math.isfinite(two_year_return) or two_year_return < MIN_TWO_YEAR_RETURN:
        problems.append("two_year_return")
    return problems
