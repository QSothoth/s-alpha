"""Compatibility re-export for archived studies; canonical GoalMixin lives in studies.trader_replication.study."""
from __future__ import annotations

from studies.trader_replication.study import (
    BEHAVIOUR_TOL,
    YEAR_TOL,
    GoalMixin,
    behaviour_of,
    deviations,
    goal_of,
    meets,
    period_gaps,
    period_returns,
)

__all__ = [
    'BEHAVIOUR_TOL',
    'YEAR_TOL',
    'GoalMixin',
    'behaviour_of',
    'deviations',
    'goal_of',
    'meets',
    'period_gaps',
    'period_returns',
]
