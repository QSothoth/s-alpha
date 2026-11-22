"""G4/G5 success checks (PLAN_P1_CN, 2026-11-08); historical reports keep their verdicts.

Hard lines: no losing calendar year, closed win rate <=35% over >=30 trades,
>=52 entries each year. Sourced payoff, holding and annual counts must
be within 20%; sourced annual returns within 0.3 in log wealth. Random-entry
and top-two-removal results remain optional diagnostics, never vetoes.

card: source (or sources per field), per_year, behaviour, years.
ours: gate={data, lookahead, fills}, win, closed, counts={year: n},
      behaviour={payoff, days, days_win, days_loss}, years={year: return}.
"""
from .gate import (  # noqa: F401
    BEHAVIOUR_TOL, MIN_PER_YEAR, YEAR_TOL, drop_top, judge, passed,
)
