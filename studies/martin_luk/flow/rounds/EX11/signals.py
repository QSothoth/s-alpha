"""Completed daily first-rally setups on the frozen L0 opportunity pool."""
import csv
from dataclasses import dataclass
import math
from pathlib import Path

import numpy as np

from studies.martin_luk.flow.rounds.DK1.structure import week_ends
from studies.trader_replication.system import DAILY_TIMED_SHORT, daily_atr
from studies.trader_screens.screens import ema, rolling

DATA = Path('/opt/opend-us-options/data/preopen-us-xsec-v1/daily')
ETFS = ('US.SMH', 'US.IBIT')
BAR = ('open', 'high', 'low', 'close')
FIRST, LAST = '2024-01-02', '2025-12-31'
ARMS = {'S1': (True, 0.), 'S2': (False, 0.), 'S3': (True, .5)}


def read_etfs(days):
    assert days[-1] == LAST
    columns = {key: [] for key in (*BAR, 'volume', 'turnover')}
    for code in ETFS:
        with (DATA / f'{code[3:]}.csv').open(newline='') as stream:
            header = next(csv.reader([next(stream)]))
            by_day = {}
            for line in stream:
                day = line[:10]
                if day > LAST:
                    break
                if day >= days[0]:
                    row = next(csv.reader([line]))
                    by_day[day] = dict(zip(header, row, strict=True))
        for key, values in columns.items():
            values.append([float(by_day[d][key]) if d in by_day else np.nan for d in days])
    return {k: np.asarray(v, dtype=float).T for k, v in columns.items()}


def add_etfs(panel, etf_bars):
    missing = [code for code in ETFS if code not in panel['codes']]
    if not missing:
        return panel
    extras = {k: v[:, [ETFS.index(code) for code in missing]] for k, v in etf_bars.items()}
    append = {k: np.column_stack((panel[k], extras[k])) for k in BAR}
    for n in (9, 21, 50):
        key = f'e{n}'
        append[key] = np.column_stack((panel[key], ema(extras['close'], n)))
    with np.errstate(invalid='ignore', divide='ignore'):
        adr = 100 * rolling(extras['high'] / extras['low'] - 1, 20, 'mean')
    append['adr'] = np.column_stack((panel['adr'], adr))
    append['_stage_panel'] = {k: np.column_stack((panel['_stage_panel'][k], v)) for k, v in extras.items()}
    return dict(panel, **append, codes=np.concatenate((panel['codes'], missing)))


@dataclass(frozen=True)
class Rally:
    day: int
    column: int
    break_day: int
    atr: float
    high: float
    e50: float
    ema9_down: bool
    ema21_down: bool
    week_day: int | None
    week_close: float | None
    week_sma: float | None

    def eligible(self, weekly):
        week_ok = self.week_close is not None and self.week_close < self.week_sma
        return (abs(self.high - self.e50) <= .5 * self.atr
                and self.ema9_down and self.ema21_down and (week_ok or not weekly))


def first_rallies(panel):
    """Yield the first touch after each daily cross below the 50 EMA."""
    days = list(map(str, panel['days']))
    high, low, close = (panel[key] for key in ('high', 'low', 'close'))
    e9, e21, e50 = (panel[key] for key in ('e9', 'e21', 'e50'))
    ends = list(map(int, week_ends(days)))
    limit = len(days)
    weeks = [None] * limit
    for i in range(9, len(ends)):
        d = ends[i]
        next_end = ends[i + 1] if i + 1 < len(ends) else limit - 1
        sma = np.mean(close[ends[i-9:i+1]], axis=0)
        weeks[d+1:next_end+1] = [(d, sma)] * (next_end - d)
    broken = {}
    for d in range(1, limit):
        for j, value in enumerate(close[d]):
            previous, line, before = close[d-1, j], e50[d, j], e50[d-1, j]
            if not all(math.isfinite(x) and x > 0. for x in (value, previous, line, before, high[d, j], low[d, j])):
                broken.pop(j, None)
                continue
            if j in broken:
                atr = daily_atr(high, low, close, d, j)
                if math.isfinite(atr) and atr > 0 and high[d, j] >= line - .5 * atr:
                    cross = broken.pop(j)
                    wd, wc, ws = None, None, None
                    if weeks[d] is not None:
                        wd, sma = weeks[d]
                        if math.isfinite(sma[j]):
                            wc, ws = float(close[wd, j]), float(sma[j])
                    if days[d] >= FIRST:
                        yield Rally(d, j, cross, float(atr), float(high[d, j]), float(line),
                                    bool(e9[d, j] < e9[d-1, j]), bool(e21[d, j] < e21[d-1, j]),
                                    wd, wc, ws)
            if previous >= before and value < line:
                broken[j] = d
            elif value >= line:
                broken.pop(j, None)


def opening(panel, rally, arm, mask):
    """Resolve a completed signal using only the next session's open."""
    weekly, buffer = ARMS[arm]
    d, j = rally.day + 1, rally.column
    if d == len(panel['days']):
        return None, 'cutoff'
    if not rally.eligible(weekly):
        return None, 'pattern'
    if mask is not None and mask[d, j]:
        return None, 'masked'
    stop = rally.high + buffer * rally.atr
    price = float(panel['open'][d, j])
    if not math.isfinite(price) or price <= 0:
        return None, 'missing_open'
    if price >= stop:
        return None, 'open_at_or_above_stop'
    return ((2, str(panel['codes'][j])), j, -1, price, stop, DAILY_TIMED_SHORT), 'submitted'
