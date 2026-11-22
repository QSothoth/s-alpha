"""Christian Flanders through skills/trader-replication: his stages as masks on the research daily panels, the
configuration a round JSON changes, and the generic loop of studies.trader_replication.study.

    PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python"
    $PY -m studies.christian_flanders.replicate round R1
    $PY -m studies.christian_flanders.replicate diagnose r1.json
    $PY -m studies.christian_flanders.replicate three r1.json

The starting point (DRAFT) is the board's draft (studies/trader_screens/screens.py ChristianFlanders + its book):
the 52-week-high breakout after a 10-day base, bought at the level, stop at the day's low, 0.25% risk, 30% per
name, 100% gross, 2 a day, 8 open, out on a close below the 10-day line.  Everything on day t uses bars up to t;
a fill at the trigger level with the day's low as stop is the draft's daily approximation of his opening-range
entries (entry 'level'); 'level_pess' counts every such day that closes below the fill as stopped at that low the
same day (the pessimistic bound), 'close' buys the close, 'open_pct' buys the open with a fixed stop below it
(both exact on daily bars).  His rules and sources: notes/RULES_CN.md; his trades: notes/trades.csv.
"""
from __future__ import annotations

import sys
from pathlib import Path

from studies.trader_replication import study

ROOT = Path(__file__).resolve().parents[2]

DRAFT = dict(
    setups=['hi52'],                 # screens.ChristianFlanders: break of the 52-week high after a 10-day base
    entry='level',                   # fill at the level (or the open above it), stop at the day's low
    stop_min=.01,                    # the stop is at least 1% below the fill (the board's researcher value)
    stop_cap=0.0,                    # > 0: a stop wider than this is moved up to it
    priority='strength',             # highest 1/3/6-month return percentile as of t-1 (the board's ranking)
    max_new=2,                       # successful new longs a day
    strength='',                     # '' | 'rs<NN>': composite RS percentile >= NN as of t-1 | 'up100': close >= 2x 52-week low
    filter='',                       # '' | 'IDX<n>': pool equal-weight index closed above its EMA n the day before
    rule_opts=dict(risk=.0025, max_position=.30, max_gross=1.0, max_open=8, trail='sma10', arm_trail_on_entry=True,
                   trims=()),
)


class Flanders(study.SetupStudy):
    id, name = 'christian_flanders', 'Christian Flanders'
    root = ROOT / 'studies' / 'christian_flanders'
    ledger = root / 'notes' / 'trades.csv'
    cutoff = '2025-06-01'           # PREREG_R1: selection = trades whose window starts before this day
    full = ('2024-01-02', '2026-10-16')
    home = ('us',)
    his = {'2024': dict(ret=4.335, win=.308, avg_win=.118, avg_loss=-.0335, days_win=11, days_loss=1.9,
                        per_year=400),
           '2025': dict(ret=1.675, win=.305, avg_win=.1744, avg_loss=-.0455, days_win=17, days_loss=2.1,
                        per_year=489)}
    base = DRAFT


STUDY = Flanders()

if __name__ == '__main__':
    study.main(STUDY, sys.argv)
