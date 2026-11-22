"""Qullamaggie (Kristjan Kullamägi) through skills/trader-replication, on the shared setup study
(entries, stop modes, pools, the generic loop); only his stages and numbers differ.

    PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python"
    $PY -m studies.qullamaggie.replicate round R1

The starting point (DRAFT) is the board's draft (studies/trader_screens/screens.py Qullamaggie + its book): leaders
(top 2% of the 1 / 3 / 6-month return percentiles, 20-day turnover >= 20M, ADR >= 4%) breaking a 10-day tightening
base, and EPs (gap >= 10% on 3x the 20-day volume); stop at the day's low, skipped when wider than 1 ADR (EP 1.5);
0.5% risk, 30% per name, 100% gross, 3 a day, 10 open; a third sold on day 3 when in profit, the rest out on a
close below the 10-day line.  His rules and sources: notes/RULES_CN.md; his trades: notes/trades.csv.
"""
from __future__ import annotations

import sys
from pathlib import Path

from studies.trader_replication import study

ROOT = Path(__file__).resolve().parents[2]

DRAFT = dict(
    setups=['brk', 'ep'],
    entry='level', stop_min=.01, stop_cap=0.0, priority='strength', max_new=3, strength='', filter='',
    stop_adr={'brk': 1.0, 'ep': 1.5},          # S01: the stop no wider than the ADR (S04: EP usually 1, at most 1.5)
    pool=dict(turnover=20e6, adr=4.0, above50=False),
    rule_opts=dict(risk=.005, max_position=.30, max_gross=1.0, max_open=10, trail='sma10', arm_trail_on_entry=True,
                   trims=(), trim_day=3, trim_day_frac=1 / 3, trim_day_profit=True),
)


class Qullamaggie(study.BurstStudy):
    id, name = 'qullamaggie', 'Qullamaggie'
    root = ROOT / 'studies' / 'qullamaggie'
    ledger = root / 'notes' / 'trades.csv'
    cutoff = '2023-06-01'           # PREREG_R0: selection = trades whose window starts before this day
    full = ('2023-02-01', '2026-10-16')     # 21 sessions in: the 1-month leg of his strength exists
    home = ('us',)
    his = {}                        # no audited year inside the data
    his_behaviour = dict(win=.25)   # S03: 25% win rate in 2019
    starts = ('2023-02-01', '2023-04-03', '2023-06-01', '2023-09-01', '2024-01-02', '2025-01-02')
    base = DRAFT


STUDY = Qullamaggie()

if __name__ == '__main__':
    study.main(STUDY, sys.argv)
