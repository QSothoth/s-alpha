#!/usr/bin/env python3
"""Market-segmented multi-timeframe state radar (MTF Radar).

Read-only intraday and swing structure monitor for US, CN (A-share), and HK
equities. Uses Python standard library only at runtime; `futu` is imported
lazily only when live OpenD polling is requested, and only subscription-based
`get_cur_kline` is ever used (never `request_history_kline`, never trade APIs).

Specification: studies/watch_signal/notes/W36_MTF_RADAR_PREREG.md.
"""
from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import time
import unicodedata
import urllib.request
from zoneinfo import ZoneInfo

HKT = timezone(timedelta(hours=8))
CST = ZoneInfo('Asia/Shanghai')
ET = ZoneInfo('America/New_York')

TENCENT_KLINE_URL = 'https://ifzq.gtimg.cn/appstock/app/kline/mkline?param=%s,%s,,%d'
TENCENT_DAY_URL = 'https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s,day,,,%d,qfq'

# Frozen default HK low timeframe: H2 (D1 + 30m + 15m), selected strictly from
# dev-set H1 (5m) vs H2 (15m) comparison (see studies/watch_signal/notes/W36_DEV_FREEZE.md).
HK_DEFAULT_LOW_TF = 15

RADAR_STATES = (
    'BREAKDOWN_RISK',
    'EXTENDED_WARN',
    'PULLBACK_TURN',
    'BASE_BREAKOUT',
    'PULLBACK_WAIT',
    'TREND_HOLD',
    'RANGE_CHOP',
)

BULL_ACTION_STATES = ('PULLBACK_TURN', 'BASE_BREAKOUT')
WARN_ACTION_STATES = ('EXTENDED_WARN', 'BREAKDOWN_RISK')
ACTION_STATES = BULL_ACTION_STATES + WARN_ACTION_STATES

STATE_LABELS_CN = {
    'BREAKDOWN_RISK': '破位风险',
    'EXTENDED_WARN': '延伸预警',
    'PULLBACK_TURN': '回踩转折',
    'BASE_BREAKOUT': '缩量突破',
    'PULLBACK_WAIT': '回踩等待',
    'TREND_HOLD': '趋势持有',
    'RANGE_CHOP': '震荡观望',
}

BIAS_LABELS_CN = {
    'BULL': '偏多',
    'BEAR': '偏空',
    'EXTENDED': '延伸',
    'NEUTRAL': '中性',
}

TREND_LABELS_CN = {
    'UP': '上升',
    'DOWN': '下行',
    'RANGE': '震荡',
}

DIM, BOLD, OFF = '\033[2m', '\033[1m', '\033[0m'
GREEN, YELLOW, RED, CYAN = '\033[32m', '\033[33m', '\033[31m', '\033[36m'

STATE_COLORS = {
    'BREAKDOWN_RISK': RED + BOLD,
    'EXTENDED_WARN': YELLOW + BOLD,
    'PULLBACK_TURN': GREEN + BOLD,
    'BASE_BREAKOUT': GREEN + BOLD,
    'PULLBACK_WAIT': CYAN,
    'TREND_HOLD': GREEN,
    'RANGE_CHOP': DIM,
}

# Frozen indicator & trigger constants (W36_MTF_RADAR_PREREG.md Section 3 & 4)
DAILY_MIN_BARS = 20
MID_SWING_K = 2
LOW_SWING_K = 2
FVG_MIN_ATR = 0.25
FVG_MAX_AGE = 60
VOL_LOOKBACK = 20
BOS_VOL_MULT = 1.5
BOS_HIGH_LOOKBACK = 6
ALERT_COOLDOWN_BARS = 4
SWEEP_ARM_MAX_BARS = 3
AVWAP_DAYS = 5


@dataclass(frozen=True)
class Bar:
    """Single completed OHLCV bar with end-labelled timestamp."""
    time_key: str
    open: float
    high: float
    low: float
    close: float
    volume: float

    @property
    def day(self) -> str:
        return self.time_key[:10]


@dataclass(frozen=True)
class MarketProfile:
    """Market-specific trading session and multi-timeframe configuration."""
    market: str
    sessions: tuple[tuple[int, int], ...]
    mid_tf: int
    low_tf: int
    sma_5d_len: int
    index_code: str
    cost_bp: float
    tz_name: str
    close_hhmm: str
    aux_mid_tf: int | None = None
    sessions_coarse: tuple[tuple[int, int], ...] | None = None

    def sessions_for(self, source_tf: int = 1) -> tuple[tuple[int, int], ...]:
        if source_tf > 1 and self.sessions_coarse is not None:
            return self.sessions_coarse
        return self.sessions

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.tz_name)


def get_profile(market: str, hk_low_tf: int | None = None) -> MarketProfile:
    """Return frozen MarketProfile for US, CN, or HK."""
    mkt = market.strip().upper()
    if mkt in ('A', 'CN'):
        return MarketProfile(
            market='CN',
            sessions=((571, 690), (781, 900)),
            mid_tf=60,
            aux_mid_tf=120,
            low_tf=15,
            sma_5d_len=20,
            index_code='SH.000300',
            cost_bp=15.0,
            tz_name='Asia/Shanghai',
            close_hhmm='15:10',
        )
    if mkt == 'US':
        return MarketProfile(
            market='US',
            sessions=((571, 960),),
            mid_tf=65,
            aux_mid_tf=None,
            low_tf=15,
            sma_5d_len=30,
            index_code='US.SPY',
            cost_bp=5.0,
            tz_name='America/New_York',
            close_hhmm='16:10',
        )
    if mkt == 'HK':
        ltf = HK_DEFAULT_LOW_TF if hk_low_tf is None else int(hk_low_tf)
        if ltf not in (5, 15):
            raise ValueError(f'HK low_tf must be 5 or 15, got {ltf!r}')
        return MarketProfile(
            market='HK',
            # Exclude 09:30 opening auction (570) and 16:00 closing auction (960) on 1m stream.
            sessions=((571, 720), (781, 959)),
            # For pre-aggregated OpenD K_5M/K_15M/K_30M feeds whose last PM bar is end-labelled 16:00.
            sessions_coarse=((571, 720), (781, 960)),
            mid_tf=30,
            aux_mid_tf=None,
            low_tf=ltf,
            sma_5d_len=55,
            index_code='HK.800000',
            cost_bp=10.0,
            tz_name='Asia/Hong_Kong',
            close_hhmm='16:10',
        )
    raise ValueError(f'Unsupported market: {market!r}')


def tencent_symbol(code: str) -> str | None:
    """Convert A-share code (SH.600519 / 600519 / sh600519) to Tencent format."""
    raw = code.strip().upper().replace(' ', '')
    if not raw or raw.startswith(('HK.', 'US.')):
        return None
    prefix = {'SH': 'sh', 'SZ': 'sz', 'BJ': 'bj'}
    if '.' in raw:
        left, right = raw.split('.', 1)
        if left in prefix and right.isdigit() and len(right) == 6:
            return prefix[left] + right
        if right in prefix and left.isdigit() and len(left) == 6:
            return prefix[right] + left
        return None
    low = code.strip().lower()
    if len(low) == 8 and low[:2] in ('sh', 'sz', 'bj') and low[2:].isdigit():
        return low
    if len(raw) == 6 and raw.isdigit():
        head = {'6': 'sh', '0': 'sz', '3': 'sz', '4': 'bj', '8': 'bj'}.get(raw[0])
        return head + raw if head else None
    return None


def infer_market(code: str) -> str:
    """Infer market ('US', 'CN', or 'HK') from a security code."""
    if tencent_symbol(code):
        return 'CN'
    upper = code.strip().upper()
    if upper.startswith('US.'):
        return 'US'
    if upper.startswith('HK.'):
        return 'HK'
    raise ValueError(f'Cannot infer market from code {code!r}; use US.*, HK.*, SH.*, or SZ.*')


def canonical_code(code: str) -> str:
    """Normalize pasted or shorthand security codes."""
    clean = code.encode('ascii', 'ignore').decode().strip()
    tsym = tencent_symbol(clean)
    if tsym:
        return f'{tsym[:2].upper()}.{tsym[2:]}'
    return clean.upper()


def normalize_time_key(raw: str) -> str:
    """Normalize timestamp to 'YYYY-MM-DD HH:MM:SS' or 'YYYY-MM-DD'."""
    s = str(raw).strip()
    if len(s) == 12 and s.isdigit():
        return f'{s[0:4]}-{s[4:6]}-{s[6:8]} {s[8:10]}:{s[10:12]}:00'
    if len(s) == 10 and s[4] == '-' and s[7] == '-':
        return s
    if len(s) == 16 and s[4] == '-' and s[10] == ' ':
        return s + ':00'
    if len(s) >= 19 and s[4] == '-' and s[10] in (' ', 'T'):
        return s[:10] + ' ' + s[11:19]
    return s


def coerce_bars(rows) -> list[Bar]:
    """Convert iterable of Bar, 6-tuple, or dict rows into valid Bar objects."""
    out: list[Bar] = []
    if not rows:
        return out
    for r in rows:
        if isinstance(r, Bar):
            vals = (r.open, r.high, r.low, r.close, r.volume)
            if all(math.isfinite(x) for x in vals) and min(r.open, r.high, r.low, r.close) > 0:
                out.append(r)
            continue
        if isinstance(r, dict):
            tk = normalize_time_key(r.get('time_key', r.get('date', r.get('time', ''))))
            try:
                o = float(r['open'])
                h = float(r['high'])
                l = float(r['low'])
                c = float(r['close'])
                v = float(r.get('volume', 0.0) or 0.0)
            except (KeyError, TypeError, ValueError):
                continue
        else:
            try:
                tk = normalize_time_key(r[0])
                o, h, l, c = float(r[1]), float(r[2]), float(r[3]), float(r[4])
                v = float(r[5] or 0.0)
            except (IndexError, TypeError, ValueError):
                continue
        if all(math.isfinite(x) for x in (o, h, l, c, v)) and min(o, h, l, c) > 0 and v >= 0:
            out.append(Bar(tk, o, h, l, c, v))
    return out


def _minute_of_day(time_key: str) -> int | None:
    if len(time_key) < 16:
        return None
    try:
        return int(time_key[11:13]) * 60 + int(time_key[14:16])
    except ValueError:
        return None


def resample_bars(
    bars,
    market: str,
    target_tf: int,
    *,
    source_tf: int = 1,
    as_of: str | None = None,
    include_incomplete: bool = False,
) -> list[Bar]:
    """Strictly causal market-aware bar resampler.

    Supports 1m -> 5/15/30/60/65m, 5m -> 15/30/65m, 15m -> 60/120m, 60m -> 120m.
    Never merges across trading days or lunch breaks. For HK 1m input, strictly
    excludes the 09:30 opening auction and 16:00 closing auction prints.

    Prefix-invariance guarantee: when include_incomplete=False, a bucket is
    emitted iff its scheduled close timestamp <= cutoff (as_of or latest input
    bar timestamp). Every constituent bar of an emitted bucket has timestamp
    <= bucket scheduled close <= cutoff, so truncating future bars never alters
    any earlier bucket.
    """
    if target_tf <= 0:
        raise ValueError(f'target_tf must be positive, got {target_tf}')
    profile = get_profile(market)
    sessions = profile.sessions_for(source_tf)
    parsed = coerce_bars(bars)
    if not parsed:
        return []

    cutoff = normalize_time_key(as_of) if as_of is not None else max(b.time_key for b in parsed)

    # Accumulate by scheduled bucket close key (preserving chronological order).
    buckets: dict[str, list[float]] = {}
    for b in parsed:
        if b.time_key > cutoff:
            continue
        m = _minute_of_day(b.time_key)
        if m is None:
            continue
        day = b.day
        matched_close = None
        for s_start, s_end in sessions:
            if s_start <= m <= s_end:
                anchor = s_start - 1
                slot = (m - s_start) // target_tf
                close_min = min(s_end, anchor + (slot + 1) * target_tf)
                matched_close = f'{day} {close_min // 60:02d}:{close_min % 60:02d}:00'
                break
        if matched_close is None:
            continue
        acc = buckets.get(matched_close)
        if acc is None:
            buckets[matched_close] = [b.open, b.high, b.low, b.close, b.volume]
        else:
            if b.high > acc[1]:
                acc[1] = b.high
            if b.low < acc[2]:
                acc[2] = b.low
            acc[3] = b.close
            acc[4] += b.volume

    out: list[Bar] = []
    for close_key in sorted(buckets):
        if not include_incomplete and close_key > cutoff:
            continue
        o, h, l, c, v = buckets[close_key]
        out.append(Bar(close_key, o, h, l, c, v))
    return out


def aggregate_daily_from_intraday(bars, market: str, *, source_tf: int = 1) -> list[Bar]:
    """Aggregate intraday bars into daily OHLCV bars (one bar per trading day)."""
    profile = get_profile(market)
    sessions = profile.sessions_for(source_tf)
    parsed = coerce_bars(bars)
    by_day: dict[str, list[float]] = {}
    for b in parsed:
        m = _minute_of_day(b.time_key)
        if m is None:
            continue
        if not any(s_start <= m <= s_end for s_start, s_end in sessions):
            continue
        acc = by_day.get(b.day)
        if acc is None:
            by_day[b.day] = [b.open, b.high, b.low, b.close, b.volume]
        else:
            if b.high > acc[1]:
                acc[1] = b.high
            if b.low < acc[2]:
                acc[2] = b.low
            acc[3] = b.close
            acc[4] += b.volume
    return [Bar(day, *by_day[day]) for day in sorted(by_day)]


def ema_series(values: list[float], period: int) -> list[float]:
    """Exponential moving average matching studies/daily_technical/assess.py."""
    if not values:
        return []
    result = [values[0]]
    alpha = 2.0 / (period + 1.0)
    for v in values[1:]:
        result.append(result[-1] + alpha * (v - result[-1]))
    return result


def wilder_atr_series(bars: list[Bar], period: int = 14) -> list[float | None]:
    """Wilder smoothed ATR series matching studies/daily_technical/assess.py."""
    n = len(bars)
    if n == 0:
        return []
    tr = [
        bars[0].high - bars[0].low if i == 0 else max(
            bars[i].high - bars[i].low,
            abs(bars[i].high - bars[i - 1].close),
            abs(bars[i].low - bars[i - 1].close),
        )
        for i in range(n)
    ]
    atr: list[float | None] = [None] * n
    if n < period:
        return atr
    atr[period - 1] = sum(tr[:period]) / period
    for i in range(period, n):
        prev = atr[i - 1]
        assert prev is not None
        atr[i] = ((period - 1) * prev + tr[i]) / period
    return atr


def _kell_cycle(bars: list[Bar], e10: list[float], e20: list[float], atr14: float | None) -> tuple[str, float | None]:
    """Simplified Oliver Kell Cycle stage matching studies/daily_technical/assess.py."""
    b, previous = bars[-1], bars[-2]
    hi = max(x.high for x in bars[-11:-1])
    lo = min(x.low for x in bars[-11:-1])
    extension = (b.close - e10[-1]) / atr14 if atr14 and atr14 > 0 else None
    up = b.close > e10[-1] > e20[-1] and e20[-1] > e20[-6]
    down = b.close < e10[-1] < e20[-1] and e20[-1] < e20[-6]
    had_uptrend = any(bars[j].close > e10[j] > e20[j] for j in range(len(bars) - 11, len(bars) - 1))
    had_weakness = any(bars[j].close < e20[j] for j in range(len(bars) - 11, len(bars) - 1))

    stage = 'consolidation_or_unclear'
    if b.close < min(e10[-1], e20[-1], lo) and had_uptrend:
        stage = 'wedge_drop_candidate'
    elif extension is not None and extension >= 2.5:
        stage = 'extended'
    elif up and b.close > hi and had_weakness:
        stage = 'wedge_pop_candidate'
    elif up and b.close > hi and atr14 and hi - lo <= 4.0 * atr14:
        stage = 'base_break_candidate'
    elif up and had_uptrend and b.low <= max(e10[-2], e20[-2]) and b.close > max(b.open, previous.close):
        stage = 'ema_crossback_candidate'
    elif up:
        stage = 'advancing'
    elif down:
        stage = 'declining'
    elif had_weakness and b.close > max(b.open, previous.close) and b.close > e10[-1]:
        stage = 'reversal_attempt'
    return stage, extension


def compute_daily_context(daily_bars, current_day: str) -> dict:
    """Top D1 layer strictly using completed sessions before `current_day` (< T).

    Requires >= 20 completed daily bars for full context (`daily_ready=True`);
    degrades gracefully with `daily_ready=False` and `daily_bias='NEUTRAL'`
    when daily history is missing or shorter than 20 sessions.
    """
    by_day: dict[str, Bar] = {}
    for b in coerce_bars(daily_bars):
        day = b.day
        if day < current_day:
            by_day[day] = Bar(day, b.open, b.high, b.low, b.close, b.volume)
    bars = [by_day[d] for d in sorted(by_day)]

    if not bars:
        return {
            'daily_ready': False,
            'daily_bars': 0,
            'last_day': None,
            'prev_close': None,
            'pdh': None,
            'pdl': None,
            'ema10': None,
            'ema20': None,
            'atr14': None,
            'atr20': None,
            'atr20_pct': None,
            'extension_atr': None,
            'cycle_stage': 'unavailable',
            'daily_bias': 'NEUTRAL',
        }

    closes = [b.close for b in bars]
    last = bars[-1]
    e10 = ema_series(closes, 10)
    e20 = ema_series(closes, 20)
    atr14_list = wilder_atr_series(bars, 14)
    atr20_list = wilder_atr_series(bars, 20)
    atr14 = atr14_list[-1] if atr14_list else None
    atr20 = atr20_list[-1] if atr20_list else None

    atr20_pct = None
    if len(bars) >= 21:
        sub = bars[-21:]
        atr20_pct = sum(
            (max(cur.high, prev.close) - min(cur.low, prev.close)) / prev.close
            for prev, cur in zip(sub, sub[1:])
        ) / 20.0

    if len(bars) < DAILY_MIN_BARS:
        return {
            'daily_ready': False,
            'daily_bars': len(bars),
            'last_day': last.day,
            'prev_close': last.close,
            'pdh': last.high,
            'pdl': last.low,
            'ema10': e10[-1] if len(bars) >= 10 else None,
            'ema20': None,
            'atr14': atr14,
            'atr20': atr20,
            'atr20_pct': atr20_pct,
            'extension_atr': None,
            'cycle_stage': 'unavailable',
            'daily_bias': 'NEUTRAL',
        }

    stage, extension = _kell_cycle(bars, e10, e20, atr14)
    if extension is not None and extension >= 2.5:
        bias = 'EXTENDED'
    elif (last.close < e10[-1] < e20[-1] and e20[-1] < e20[-6]) or stage == 'wedge_drop_candidate':
        bias = 'BEAR'
    elif (last.close > e20[-1] and e20[-1] >= e20[-6]) or stage in (
        'wedge_pop_candidate',
        'base_break_candidate',
        'ema_crossback_candidate',
        'advancing',
    ):
        bias = 'BULL'
    else:
        bias = 'NEUTRAL'

    return {
        'daily_ready': True,
        'daily_bars': len(bars),
        'last_day': last.day,
        'prev_close': last.close,
        'pdh': last.high,
        'pdl': last.low,
        'ema10': e10[-1],
        'ema20': e20[-1],
        'atr14': atr14,
        'atr20': atr20,
        'atr20_pct': atr20_pct,
        'extension_atr': extension,
        'cycle_stage': stage,
        'daily_bias': bias,
    }


def _fvg_distance(price: float, lower: float, upper: float) -> float:
    if lower <= price <= upper:
        return 0.0
    return min(abs(price - lower), abs(price - upper))


class _MidLayerTracker:
    """Strictly causal incremental mid-TF indicator & SMC tracker."""

    def __init__(self, sma_len: int) -> None:
        self.sma_len = sma_len
        self.count = 0
        self.bars_tail: deque[Bar] = deque(maxlen=5)
        self.sma_buf: deque[float] = deque(maxlen=sma_len)
        self.sma_sum = 0.0
        self.ema20_tail: deque[float] = deque(maxlen=4)
        self.ema20_alpha = 2.0 / 21.0
        self.prev_close: float | None = None
        self.tr_init: list[float] = []
        self.atr14: float | None = None
        self.last4_ranges: deque[float] = deque(maxlen=4)
        self.htf_high: tuple[float, int, str] | None = None
        self.htf_low: tuple[float, int, str] | None = None
        self.recent_highs: deque[float] = deque(maxlen=6)
        self.recent_lows: deque[float] = deque(maxlen=6)
        self.live_fvgs: list[dict] = []
        self.last_bar: Bar | None = None

    def push(self, bar: Bar) -> None:
        idx = self.count
        self.count += 1
        self.last_bar = bar

        # SMA_5D
        if len(self.sma_buf) == self.sma_len:
            self.sma_sum -= self.sma_buf[0]
        self.sma_buf.append(bar.close)
        self.sma_sum += bar.close

        # EMA20
        if not self.ema20_tail:
            ema_val = bar.close
        else:
            ema_val = self.ema20_tail[-1] + self.ema20_alpha * (bar.close - self.ema20_tail[-1])
        self.ema20_tail.append(ema_val)

        # Wilder ATR14
        if self.prev_close is None:
            tr = bar.high - bar.low
        else:
            tr = max(
                bar.high - bar.low,
                abs(bar.high - self.prev_close),
                abs(bar.low - self.prev_close),
            )
        self.prev_close = bar.close
        if self.atr14 is None:
            self.tr_init.append(tr)
            if len(self.tr_init) == 14:
                self.atr14 = sum(self.tr_init) / 14.0
        else:
            self.atr14 = (13.0 * self.atr14 + tr) / 14.0

        self.last4_ranges.append(bar.high - bar.low)

        # Update existing unfilled FVGs before appending new one.
        next_fvgs: list[dict] = []
        for g in self.live_fvgs:
            if idx - g['index'] > FVG_MAX_AGE:
                continue
            if g['direction'] == 'up':
                if bar.low <= g['lower']:
                    continue
                if bar.low < g['upper']:
                    g = dict(g, upper=bar.low)
            else:
                if bar.high >= g['upper']:
                    continue
                if bar.high > g['lower']:
                    g = dict(g, lower=bar.high)
            next_fvgs.append(g)
        self.live_fvgs = next_fvgs

        # Check new 3-bar FVG using bars[idx-2] and current bar.
        if len(self.bars_tail) >= 2 and self.atr14 is not None and self.atr14 > 0:
            b_prev2 = self.bars_tail[-2]
            if bar.low - b_prev2.high > FVG_MIN_ATR * self.atr14:
                self.live_fvgs.append({
                    'direction': 'up',
                    'lower': b_prev2.high,
                    'upper': bar.low,
                    'index': idx,
                    'time_key': bar.time_key,
                })
            elif b_prev2.low - bar.high > FVG_MIN_ATR * self.atr14:
                self.live_fvgs.append({
                    'direction': 'down',
                    'lower': bar.high,
                    'upper': b_prev2.low,
                    'index': idx,
                    'time_key': bar.time_key,
                })

        self.bars_tail.append(bar)

        # 2-left / 2-right confirmed swings: pivot at tail[2] confirmed on bar `idx`.
        if len(self.bars_tail) == 5:
            win = list(self.bars_tail)
            piv = win[2]
            hi_vals = [x.high for x in win]
            lo_vals = [x.low for x in win]
            if piv.high == max(hi_vals) and piv.high > min(hi_vals):
                self.htf_high = (piv.high, idx - 2, piv.time_key)
                self.recent_highs.append(piv.high)
            if piv.low == min(lo_vals) and piv.low < max(lo_vals):
                self.htf_low = (piv.low, idx - 2, piv.time_key)
                self.recent_lows.append(piv.low)

    @property
    def sma_5d(self) -> float | None:
        if len(self.sma_buf) < self.sma_len:
            return None
        return self.sma_sum / self.sma_len

    @property
    def ema20(self) -> float | None:
        if self.count < 20 or not self.ema20_tail:
            return None
        return self.ema20_tail[-1]

    @property
    def ema20_slope(self) -> float | None:
        if self.count < 20 or len(self.ema20_tail) < 4:
            return None
        return self.ema20_tail[-1] - self.ema20_tail[0]

    @property
    def avg_range_4(self) -> float | None:
        if len(self.last4_ranges) < 4:
            return None
        return sum(self.last4_ranges) / 4.0


class MTFRadarEngine:
    """Strictly causal streaming dual-track MTF Radar state machine."""

    def __init__(self, profile: MarketProfile, code: str = '') -> None:
        self.profile = profile
        self.code = code
        self.mid = _MidLayerTracker(profile.sma_5d_len)
        self.aux_mid = _MidLayerTracker(10) if profile.aux_mid_tf else None

        # Low-TF incremental state
        self.low_count = 0
        self.low_tail5: deque[Bar] = deque(maxlen=5)
        self.low_prev6_highs: deque[float] = deque(maxlen=BOS_HIGH_LOOKBACK)
        self.low_prev6_lows: deque[float] = deque(maxlen=BOS_HIGH_LOOKBACK)
        self.low_prev_vols: deque[float] = deque(maxlen=VOL_LOOKBACK)
        self.ema9: float | None = None
        self.prev_ema9: float | None = None
        self.ema9_alpha = 2.0 / 10.0
        self.prev_close: float | None = None

        # Session VWAP
        self.vwap_day_key: str | None = None
        self.vwap_pv = 0.0
        self.vwap_vol = 0.0

        # 5-day-low Anchored VWAP (strictly causal O(1) amortized)
        self.avwap_days: deque[str] = deque()
        self.avwap_day_start_idx: dict[str, int] = {}
        self.avwap_cum_pv: list[float] = [0.0]
        self.avwap_cum_vol: list[float] = [0.0]
        # Monotonic increasing deque of (low_price, bar_idx) within trailing 5 days
        self.avwap_min_deque: deque[tuple[float, int]] = deque()

        # Low-TF SMC structure & sweep arms
        self.ltf_high: tuple[float, int, str] | None = None
        self.ltf_low: tuple[float, int, str] | None = None
        self.ltf_struct_bias = 'unknown'
        self.broken_high_pivots: set[int] = set()
        self.broken_low_pivots: set[int] = set()
        self.bull_sweep_arm: tuple[float, float, int] | None = None  # (sweep_low, rebound_high, armed_idx)
        self.bear_sweep_arm: tuple[float, float, int] | None = None  # (sweep_high, rebound_low, armed_idx)

        # State transition & 4-bar same-direction alert cooldown
        self.prev_state: str | None = None
        self.last_alert_idx: dict[str, int] = {'BULL': -10**9, 'WARN': -10**9}

    def push_mid(self, bar: Bar) -> None:
        self.mid.push(bar)

    def push_aux_mid(self, bar: Bar) -> None:
        if self.aux_mid is not None:
            self.aux_mid.push(bar)

    def _update_vwaps(self, bar: Bar, idx: int) -> tuple[float | None, float | None]:
        tp = (bar.high + bar.low + bar.close) / 3.0
        pv = tp * bar.volume

        # Session VWAP
        if self.vwap_day_key != bar.day:
            self.vwap_day_key = bar.day
            self.vwap_pv = 0.0
            self.vwap_vol = 0.0
        self.vwap_pv += pv
        self.vwap_vol += bar.volume
        vwap_day = (self.vwap_pv / self.vwap_vol) if self.vwap_vol > 0 else None

        # 5-day-low Anchored VWAP
        if bar.day not in self.avwap_day_start_idx:
            self.avwap_days.append(bar.day)
            self.avwap_day_start_idx[bar.day] = idx
            while len(self.avwap_days) > AVWAP_DAYS:
                old_day = self.avwap_days.popleft()
                self.avwap_day_start_idx.pop(old_day, None)
        win_start = self.avwap_day_start_idx[self.avwap_days[0]]

        self.avwap_cum_pv.append(self.avwap_cum_pv[-1] + pv)
        self.avwap_cum_vol.append(self.avwap_cum_vol[-1] + bar.volume)

        while self.avwap_min_deque and self.avwap_min_deque[0][1] < win_start:
            self.avwap_min_deque.popleft()
        # Use >= so ties keep the most recent lowest low bar deterministically.
        while self.avwap_min_deque and self.avwap_min_deque[-1][0] >= bar.low:
            self.avwap_min_deque.pop()
        self.avwap_min_deque.append((bar.low, idx))

        anchor_idx = self.avwap_min_deque[0][1]
        a_vol = self.avwap_cum_vol[idx + 1] - self.avwap_cum_vol[anchor_idx]
        avwap_5d = (
            (self.avwap_cum_pv[idx + 1] - self.avwap_cum_pv[anchor_idx]) / a_vol
            if a_vol > 0
            else None
        )
        return vwap_day, avwap_5d

    def push_low(self, bar: Bar, daily_ctx: dict) -> dict:
        """Process one newly completed low-TF bar and return radar snapshot."""
        idx = self.low_count
        self.low_count += 1
        close = bar.close
        prev_close = self.prev_close
        prev_ema9 = self.ema9 if self.low_count > 9 else None

        # 1. Strictly prior 20-bar volume ratio (excludes current bar).
        if len(self.low_prev_vols) == VOL_LOOKBACK:
            mean_v = sum(self.low_prev_vols) / VOL_LOOKBACK
            vol_ratio = (bar.volume / mean_v) if mean_v > 0 else None
        else:
            vol_ratio = None

        # 2. EMA9 on low-TF closes.
        if self.ema9 is None:
            self.ema9 = close
        else:
            self.ema9 = self.ema9 + self.ema9_alpha * (close - self.ema9)
        ema9_ready = self.ema9 if self.low_count >= 9 else None

        # 3. Session VWAP & 5-day-low Anchored VWAP.
        vwap_day, avwap_5d_low = self._update_vwaps(bar, idx)

        # 4. Mid-TF indicators evaluated at current low-TF close.
        sma_5d = self.mid.sma_5d
        ema20_mid = self.mid.ema20
        ema20_slope = self.mid.ema20_slope
        atr14_mid = self.mid.atr14
        htf_high = self.mid.htf_high[0] if self.mid.htf_high is not None else None
        htf_low = self.mid.htf_low[0] if self.mid.htf_low is not None else None
        daily_bias = daily_ctx.get('daily_bias', 'NEUTRAL')

        ext_atr = (
            (close - ema20_mid) / atr14_mid
            if (ema20_mid is not None and atr14_mid is not None and atr14_mid > 0)
            else None
        )

        # Support zone check (Section 4.2)
        in_support_zone = False
        if ext_atr is not None and atr14_mid is not None and atr14_mid > 0:
            struct_intact = (htf_low is None) or (close >= htf_low)
            near_ema = -0.8 <= ext_atr <= 0.9
            near_sma5d = (sma_5d is not None) and (abs(close - sma_5d) <= 0.5 * atr14_mid)
            near_bull_fvg = any(
                g['direction'] == 'up' and _fvg_distance(close, g['lower'], g['upper']) <= 0.5 * atr14_mid
                for g in self.mid.live_fvgs
            )
            near_htf_low = (htf_low is not None) and (0.0 <= (close - htf_low) <= 0.5 * atr14_mid)
            in_support_zone = struct_intact and (near_ema or near_sma5d or near_bull_fvg or near_htf_low)

        # Extended check (Section 4.2)
        is_extended = bool(
            ext_atr is not None
            and (ext_atr >= 2.0 or (daily_bias == 'EXTENDED' and ext_atr >= 1.2))
        )

        # Tight volatility contraction check (Section 4.2)
        avg_r4 = self.mid.avg_range_4
        is_tight = bool(
            avg_r4 is not None
            and atr14_mid is not None
            and atr14_mid > 0
            and ext_atr is not None
            and avg_r4 <= 0.75 * atr14_mid
            and (-0.5 <= ext_atr <= 1.2)
        )

        # Mid-TF trend classification (Section 4.2)
        if ema20_mid is None or ema20_slope is None or atr14_mid is None or atr14_mid <= 0:
            mid_trend = 'RANGE'
        elif (
            ema20_slope > 0
            and (
                (sma_5d is not None and close >= sma_5d)
                or close >= ema20_mid - 0.5 * atr14_mid
            )
            and (htf_low is None or close >= htf_low)
        ):
            mid_trend = 'UP'
        elif (
            ema20_slope < 0
            and close < ema20_mid
            and sma_5d is not None
            and close < sma_5d
        ):
            mid_trend = 'DOWN'
        else:
            mid_trend = 'RANGE'

        # 5. Low-TF 2L/2R pivot confirmation (strictly causal: bar idx confirms pivot idx-2).
        self.low_tail5.append(bar)
        if len(self.low_tail5) == 5:
            win = list(self.low_tail5)
            piv = win[2]
            hi_vals = [x.high for x in win]
            lo_vals = [x.low for x in win]
            if piv.high == max(hi_vals) and piv.high > min(hi_vals):
                self.ltf_high = (piv.high, idx - 2, piv.time_key)
            if piv.low == min(lo_vals) and piv.low < max(lo_vals):
                self.ltf_low = (piv.low, idx - 2, piv.time_key)

        ltf_high_price = self.ltf_high[0] if self.ltf_high is not None else None
        ltf_low_price = self.ltf_low[0] if self.ltf_low is not None else None
        ltf_high_idx = self.ltf_high[1] if self.ltf_high is not None else -1
        ltf_low_idx = self.ltf_low[1] if self.ltf_low is not None else -1

        # 6. Low-TF bullish & bearish triggers (Section 4.3).
        bull_triggers: list[str] = []
        bear_triggers: list[str] = []
        bull_sweep_stop: float | None = None
        bear_sweep_stop: float | None = None

        # 6a. Armed sweep evaluation (from prior sweep bar)
        if self.bull_sweep_arm is not None:
            sw_low, reb_high, armed_idx = self.bull_sweep_arm
            if bar.low < sw_low or (idx - armed_idx) > SWEEP_ARM_MAX_BARS:
                self.bull_sweep_arm = None
            elif close > reb_high:
                bull_triggers.append('SWEEP_TURN')
                bull_sweep_stop = sw_low
                self.bull_sweep_arm = None

        if self.bear_sweep_arm is not None:
            sw_high, reb_low, armed_idx = self.bear_sweep_arm
            if bar.high > sw_high or (idx - armed_idx) > SWEEP_ARM_MAX_BARS:
                self.bear_sweep_arm = None
            elif close < reb_low:
                bear_triggers.append('SWEEP_TURN_DOWN')
                bear_sweep_stop = sw_high
                self.bear_sweep_arm = None

        # 6b. Current bar sweep detection (same-bar turn OR arm for next 3 bars)
        bar_range = bar.high - bar.low
        bull_ref_lows = [x for x in (ltf_low_price, htf_low) if x is not None]
        if bull_ref_lows:
            swept_levels = [lvl for lvl in bull_ref_lows if bar.low < lvl <= close]
            if swept_levels:
                strong_bull_close = (
                    bar.close > bar.open
                    and bar_range > 0
                    and (bar.close - bar.low) / bar_range >= 0.5
                )
                if strong_bull_close:
                    if 'SWEEP_TURN' not in bull_triggers:
                        bull_triggers.append('SWEEP_TURN')
                    bull_sweep_stop = bar.low
                    self.bull_sweep_arm = None
                else:
                    self.bull_sweep_arm = (bar.low, bar.high, idx)

        bear_ref_highs = [x for x in (ltf_high_price, htf_high) if x is not None]
        if bear_ref_highs:
            swept_levels = [lvl for lvl in bear_ref_highs if bar.high > lvl >= close]
            if swept_levels:
                strong_bear_close = (
                    bar.close < bar.open
                    and bar_range > 0
                    and (bar.high - bar.close) / bar_range >= 0.5
                )
                if strong_bear_close:
                    if 'SWEEP_TURN_DOWN' not in bear_triggers:
                        bear_triggers.append('SWEEP_TURN_DOWN')
                    bear_sweep_stop = bar.high
                    self.bear_sweep_arm = None
                else:
                    self.bear_sweep_arm = (bar.high, bar.low, idx)

        # 6c. CHoCH & BOS_VOL checks
        crossed_ltf_high = (
            ltf_high_price is not None
            and prev_close is not None
            and prev_close <= ltf_high_price < close
        )
        crossed_ltf_low = (
            ltf_low_price is not None
            and prev_close is not None
            and prev_close >= ltf_low_price > close
        )

        if crossed_ltf_high and ltf_high_idx not in self.broken_high_pivots:
            was_pullback_or_bear = (
                self.ltf_struct_bias == 'down'
                or (prev_ema9 is not None and prev_close < prev_ema9)
                or (ltf_low_idx > ltf_high_idx)
            )
            if was_pullback_or_bear:
                bull_triggers.append('CHOCH_UP')
            self.ltf_struct_bias = 'up'
            self.broken_high_pivots.add(ltf_high_idx)

        if crossed_ltf_low and ltf_low_idx not in self.broken_low_pivots:
            was_rally_or_bull = (
                self.ltf_struct_bias == 'up'
                or (prev_ema9 is not None and prev_close > prev_ema9)
                or (ltf_high_idx > ltf_low_idx)
            )
            if was_rally_or_bull:
                bear_triggers.append('CHOCH_DOWN')
            self.ltf_struct_bias = 'down'
            self.broken_low_pivots.add(ltf_low_idx)

        # BOS_VOL / BOS_VOL_DOWN
        prior6_high_break = (
            len(self.low_prev6_highs) == BOS_HIGH_LOOKBACK
            and close > max(self.low_prev6_highs)
        )
        prior6_low_break = (
            len(self.low_prev6_lows) == BOS_HIGH_LOOKBACK
            and close < min(self.low_prev6_lows)
        )
        if vol_ratio is not None and vol_ratio >= BOS_VOL_MULT:
            if crossed_ltf_high or prior6_high_break:
                bull_triggers.append('BOS_VOL')
            if crossed_ltf_low or prior6_low_break:
                bear_triggers.append('BOS_VOL_DOWN')

        # Price position gates (Section 4.3):
        # Bull requires close >= min(ema9_ltf, vwap_day)
        # Bear requires close <= max(ema9_ltf, vwap_day)
        if ema9_ready is None:
            bull_gate = False
            bear_gate = False
        elif vwap_day is None:
            bull_gate = close >= ema9_ready
            bear_gate = close <= ema9_ready
        else:
            bull_gate = close >= min(ema9_ready, vwap_day)
            bear_gate = close <= max(ema9_ready, vwap_day)

        if not bull_gate:
            bull_triggers = []
        if not bear_gate:
            bear_triggers = []

        # 7. Seven mutually exclusive radar states (Section 4.4 priority cascade).
        htf_low_broken_now = (
            htf_low is not None and prev_close is not None and prev_close >= htf_low > close
        )
        below_htf_low = htf_low is not None and close < htf_low
        below_mid_mas = (
            sma_5d is not None and ema20_mid is not None and close < sma_5d and close < ema20_mid
        )
        two_below_ema9 = (
            ema9_ready is not None
            and prev_ema9 is not None
            and prev_close is not None
            and close < ema9_ready
            and prev_close < prev_ema9
        )

        if (
            ((below_htf_low or below_mid_mas) and bool(bear_triggers))
            or htf_low_broken_now
            or (mid_trend == 'DOWN' and crossed_ltf_low)
        ):
            state = 'BREAKDOWN_RISK'
        elif is_extended and (bool(bear_triggers) or two_below_ema9):
            state = 'EXTENDED_WARN'
        elif (
            daily_bias != 'BEAR'
            and (mid_trend == 'UP' or (daily_bias == 'BULL' and mid_trend == 'RANGE'))
            and in_support_zone
            and not is_extended
            and bool(bull_triggers)
        ):
            state = 'PULLBACK_TURN'
        elif (
            daily_bias != 'BEAR'
            and is_tight
            and not is_extended
            and ('BOS_VOL' in bull_triggers)
        ):
            state = 'BASE_BREAKOUT'
        elif (
            daily_bias != 'BEAR'
            and mid_trend == 'UP'
            and in_support_zone
            and not bull_triggers
        ):
            state = 'PULLBACK_WAIT'
        elif daily_bias != 'BEAR' and mid_trend == 'UP':
            state = 'TREND_HOLD'
        else:
            state = 'RANGE_CHOP'

        # 8. State transition & 4-bar same-direction alert cooldown.
        prev_state = self.prev_state
        transition = (prev_state is not None) and (state != prev_state)
        alert = False
        if state in BULL_ACTION_STATES:
            if state != prev_state and (idx - self.last_alert_idx['BULL']) >= ALERT_COOLDOWN_BARS:
                alert = True
                self.last_alert_idx['BULL'] = idx
        elif state in WARN_ACTION_STATES:
            if state != prev_state and (idx - self.last_alert_idx['WARN']) >= ALERT_COOLDOWN_BARS:
                alert = True
                self.last_alert_idx['WARN'] = idx
        self.prev_state = state

        # Trigger string reflecting the active state direction.
        if state in BULL_ACTION_STATES:
            trigger = '+'.join(bull_triggers) if bull_triggers else None
        elif state in WARN_ACTION_STATES:
            if bear_triggers:
                trigger = '+'.join(bear_triggers)
            elif state == 'EXTENDED_WARN' and two_below_ema9:
                trigger = 'EMA9_STALL'
            elif state == 'BREAKDOWN_RISK' and htf_low_broken_now:
                trigger = 'HTF_LOW_BREAK'
            elif state == 'BREAKDOWN_RISK' and crossed_ltf_low:
                trigger = 'LTF_LOW_BREAK'
            else:
                trigger = None
        else:
            trigger = (
                '+'.join(bull_triggers) if bull_triggers
                else ('+'.join(bear_triggers) if bear_triggers else None)
            )

        # 9. Reference stop & nearest support/resistance levels.
        ref_stop = self._pick_ref_stop(
            state, close, ltf_low_price, ltf_high_price, htf_low, htf_high,
            bull_sweep_stop, bear_sweep_stop,
        )
        nearest_support, nearest_support_label, nearest_resistance, nearest_resistance_label = (
            self._nearest_levels(
                close, daily_ctx, sma_5d, ema20_mid, vwap_day, avwap_5d_low,
                htf_low, htf_high, ltf_low_price, ltf_high_price,
            )
        )

        # Auxiliary 120m mid-TF info for CN
        aux_info = None
        if self.aux_mid is not None:
            aux_slope = self.aux_mid.ema20_slope
            aux_ema20 = self.aux_mid.ema20
            aux_trend = 'RANGE'
            if aux_ema20 is not None and aux_slope is not None:
                if aux_slope > 0 and close >= aux_ema20:
                    aux_trend = 'UP'
                elif aux_slope < 0 and close < aux_ema20:
                    aux_trend = 'DOWN'
            aux_info = {
                'tf': self.profile.aux_mid_tf,
                'bars': self.aux_mid.count,
                'ema20': _round_opt(aux_ema20, 4),
                'trend': aux_trend,
                'htf_high': _round_opt(self.aux_mid.htf_high[0] if self.aux_mid.htf_high else None, 4),
                'htf_low': _round_opt(self.aux_mid.htf_low[0] if self.aux_mid.htf_low else None, 4),
            }

        snap = {
            'code': self.code,
            'market': self.profile.market,
            'time_key': bar.time_key,
            'day': bar.day,
            'close': close,
            'state': state,
            'prev_state': prev_state,
            'transition': transition,
            'alert': alert,
            'trigger': trigger,
            'bull_triggers': list(bull_triggers),
            'bear_triggers': list(bear_triggers),
            'ref_stop': _round_opt(ref_stop, 4),
            'nearest_support': _round_opt(nearest_support, 4),
            'nearest_support_label': nearest_support_label,
            'nearest_resistance': _round_opt(nearest_resistance, 4),
            'nearest_resistance_label': nearest_resistance_label,
            'daily': {
                'daily_ready': daily_ctx['daily_ready'],
                'daily_bars': daily_ctx['daily_bars'],
                'last_day': daily_ctx['last_day'],
                'daily_bias': daily_bias,
                'cycle_stage': daily_ctx['cycle_stage'],
                'ema10': _round_opt(daily_ctx['ema10'], 4),
                'ema20': _round_opt(daily_ctx['ema20'], 4),
                'atr14': _round_opt(daily_ctx['atr14'], 4),
                'atr20': _round_opt(daily_ctx['atr20'], 4),
                'pdh': _round_opt(daily_ctx['pdh'], 4),
                'pdl': _round_opt(daily_ctx['pdl'], 4),
            },
            'mid': {
                'tf': self.profile.mid_tf,
                'bars': self.mid.count,
                'last_time': self.mid.last_bar.time_key if self.mid.last_bar else None,
                'sma_5d': _round_opt(sma_5d, 4),
                'ema20': _round_opt(ema20_mid, 4),
                'ema20_slope': _round_opt(ema20_slope, 5),
                'atr14': _round_opt(atr14_mid, 4),
                'ext_atr': _round_opt(ext_atr, 3),
                'is_tight': is_tight,
                'in_support_zone': in_support_zone,
                'is_extended': is_extended,
                'htf_high': _round_opt(htf_high, 4),
                'htf_low': _round_opt(htf_low, 4),
                'unfilled_fvg_count': len(self.mid.live_fvgs),
                'mid_trend': mid_trend,
                'vwap_day': _round_opt(vwap_day, 4),
                'avwap_5d_low': _round_opt(avwap_5d_low, 4),
                'aux_mid': aux_info,
            },
            'low': {
                'tf': self.profile.low_tf,
                'bars': self.low_count,
                'ema9': _round_opt(ema9_ready, 4),
                'vol_ratio': _round_opt(vol_ratio, 3),
                'ltf_high': _round_opt(ltf_high_price, 4),
                'ltf_low': _round_opt(ltf_low_price, 4),
                'struct_bias': self.ltf_struct_bias,
            },
        }
        snap['summary_cn'] = build_summary_cn(snap)

        # Update strictly trailing lookbacks AFTER evaluating current bar.
        self.prev_close = close
        self.low_prev_vols.append(bar.volume)
        self.low_prev6_highs.append(bar.high)
        self.low_prev6_lows.append(bar.low)
        return snap

    def _pick_ref_stop(
        self,
        state: str,
        close: float,
        ltf_low: float | None,
        ltf_high: float | None,
        htf_low: float | None,
        htf_high: float | None,
        bull_sweep_stop: float | None,
        bear_sweep_stop: float | None,
    ) -> float | None:
        if state in WARN_ACTION_STATES:
            for cand in (bear_sweep_stop, ltf_high, htf_high):
                if cand is not None and cand > close:
                    return cand
            return ltf_high if ltf_high is not None else htf_high
        for cand in (bull_sweep_stop, ltf_low, htf_low):
            if cand is not None and cand < close:
                return cand
        return ltf_low if ltf_low is not None else htf_low

    def _nearest_levels(
        self,
        close: float,
        daily_ctx: dict,
        sma_5d: float | None,
        ema20_mid: float | None,
        vwap_day: float | None,
        avwap_5d_low: float | None,
        htf_low: float | None,
        htf_high: float | None,
        ltf_low: float | None,
        ltf_high: float | None,
    ) -> tuple[float | None, str | None, float | None, str | None]:
        candidates: list[tuple[float, str]] = []
        raw_levels = (
            (ltf_low, 'ltf_low'),
            (ltf_high, 'ltf_high'),
            (htf_low, 'htf_low'),
            (htf_high, 'htf_high'),
            (ema20_mid, 'mid_ema20'),
            (sma_5d, 'sma_5d'),
            (vwap_day, 'vwap'),
            (avwap_5d_low, 'avwap_5d'),
            (daily_ctx.get('pdl'), 'pdl'),
            (daily_ctx.get('pdh'), 'pdh'),
            (daily_ctx.get('ema10'), 'd1_ema10'),
            (daily_ctx.get('ema20'), 'd1_ema20'),
        )
        for val, label in raw_levels:
            if val is not None and math.isfinite(val) and val > 0:
                candidates.append((val, label))
        for g in self.mid.live_fvgs:
            if g['direction'] == 'up':
                candidates.append((g['upper'], 'bull_fvg'))
            else:
                candidates.append((g['lower'], 'bear_fvg'))

        supports = [(val, lbl) for val, lbl in candidates if val <= close]
        resistances = [(val, lbl) for val, lbl in candidates if val >= close]
        sup = max(supports, key=lambda x: x[0]) if supports else (None, None)
        res = min(resistances, key=lambda x: x[0]) if resistances else (None, None)
        return sup[0], sup[1], res[0], res[1]


def _round_opt(val: float | None, ndigits: int) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    return round(val, ndigits)


def build_summary_cn(snap: dict) -> str:
    """Concise human-readable Chinese one-line radar summary."""
    st_cn = STATE_LABELS_CN.get(snap['state'], snap['state'])
    d = snap['daily']
    m = snap['mid']
    l = snap['low']

    d_part = (
        f"日线{BIAS_LABELS_CN.get(d['daily_bias'], d['daily_bias'])}"
        if d['daily_ready']
        else '日线未就绪'
    )
    ext_txt = f"{m['ext_atr']:+.2f}ATR" if m['ext_atr'] is not None else '-'
    m_part = f"{m['tf']}m{TREND_LABELS_CN.get(m['mid_trend'], m['mid_trend'])}({ext_txt})"

    trig = snap['trigger'] or '无触发'
    vr = f" 量比{l['vol_ratio']:.1f}x" if l['vol_ratio'] is not None else ''
    l_part = f"{l['tf']}m:{trig}{vr}"

    sup = f"{snap['nearest_support']:.2f}" if snap['nearest_support'] is not None else '-'
    res = f"{snap['nearest_resistance']:.2f}" if snap['nearest_resistance'] is not None else '-'
    stp = f"{snap['ref_stop']:.2f}" if snap['ref_stop'] is not None else '-'
    flag = '!' if snap['alert'] else ''
    return f"[{st_cn}{flag}] {d_part} / {m_part} / {l_part} | 支撑{sup} 阻力{res} 参考位{stp}"


def replay_series(
    low_bars=None,
    *,
    mid_bars=None,
    daily_bars=None,
    aux_mid_bars=None,
    market: str = 'HK',
    profile: MarketProfile | None = None,
    code: str = '',
    raw_bars=None,
    source_tf: int = 1,
    hk_low_tf: int | None = None,
    as_of: str | None = None,
) -> list[dict]:
    """Strictly causal full-series replay returning one snapshot per completed low-TF bar.

    Either pass `raw_bars` (resampled causally to mid_tf, low_tf, and aux_mid_tf)
    or pass pre-aligned `low_bars` and `mid_bars` directly.
    """
    prof = profile or get_profile(market, hk_low_tf=hk_low_tf)
    if raw_bars is not None:
        mid_list = resample_bars(
            raw_bars, prof.market, prof.mid_tf, source_tf=source_tf, as_of=as_of
        )
        low_list = resample_bars(
            raw_bars, prof.market, prof.low_tf, source_tf=source_tf, as_of=as_of
        )
        aux_list = (
            resample_bars(raw_bars, prof.market, prof.aux_mid_tf, source_tf=source_tf, as_of=as_of)
            if prof.aux_mid_tf
            else []
        )
    else:
        cutoff = normalize_time_key(as_of) if as_of is not None else None
        low_list = sorted(coerce_bars(low_bars), key=lambda b: b.time_key)
        mid_list = sorted(coerce_bars(mid_bars), key=lambda b: b.time_key)
        aux_list = sorted(coerce_bars(aux_mid_bars), key=lambda b: b.time_key)
        if cutoff is not None:
            low_list = [b for b in low_list if b.time_key <= cutoff]
            mid_list = [b for b in mid_list if b.time_key <= cutoff]
            aux_list = [b for b in aux_list if b.time_key <= cutoff]
        if prof.aux_mid_tf and not aux_list and mid_list:
            aux_list = resample_bars(
                mid_list, prof.market, prof.aux_mid_tf, source_tf=prof.mid_tf, as_of=as_of
            )

    if not low_list:
        return []

    daily_parsed = sorted(coerce_bars(daily_bars), key=lambda b: b.time_key) if daily_bars else []
    engine = MTFRadarEngine(prof, code=code)
    mid_idx = 0
    aux_idx = 0
    n_mid = len(mid_list)
    n_aux = len(aux_list)

    daily_cache_day: str | None = None
    daily_ctx: dict = compute_daily_context([], '')

    snapshots: list[dict] = []
    for lb in low_list:
        t = lb.time_key
        while mid_idx < n_mid and mid_list[mid_idx].time_key <= t:
            engine.push_mid(mid_list[mid_idx])
            mid_idx += 1
        while aux_idx < n_aux and aux_list[aux_idx].time_key <= t:
            engine.push_aux_mid(aux_list[aux_idx])
            aux_idx += 1
        if lb.day != daily_cache_day:
            daily_cache_day = lb.day
            daily_ctx = compute_daily_context(daily_parsed, lb.day)
        snapshots.append(engine.push_low(lb, daily_ctx))
    return snapshots


def evaluate_snapshot(
    low_bars=None,
    *,
    mid_bars=None,
    daily_bars=None,
    aux_mid_bars=None,
    market: str = 'HK',
    profile: MarketProfile | None = None,
    code: str = '',
    raw_bars=None,
    source_tf: int = 1,
    hk_low_tf: int | None = None,
    as_of: str | None = None,
) -> dict | None:
    """Evaluate latest radar snapshot strictly causally up to `as_of` (or latest bar)."""
    snaps = replay_series(
        low_bars=low_bars,
        mid_bars=mid_bars,
        daily_bars=daily_bars,
        aux_mid_bars=aux_mid_bars,
        market=market,
        profile=profile,
        code=code,
        raw_bars=raw_bars,
        source_tf=source_tf,
        hk_low_tf=hk_low_tf,
        as_of=as_of,
    )
    return snaps[-1] if snaps else None


# ---------------------------------------------------------------------------
# Live data adapters (lazy futu import, subscription get_cur_kline only)
# ---------------------------------------------------------------------------

def _now_in(profile: MarketProfile) -> datetime:
    return datetime.now(profile.tz)


def _settled_cutoff(now_local: datetime, step_min: int) -> str:
    """Latest completed bar end-label <= now_local (drops currently forming bar)."""
    floored = now_local.replace(second=0, microsecond=0)
    # End-labelled bars stamped at HH:MM settle once wall clock passes HH:MM:00.
    # Step back 1 minute so a bar still settling in the current minute is excluded.
    settled = floored - timedelta(minutes=1)
    if step_min > 1:
        rem = settled.minute % step_min
        settled = settled - timedelta(minutes=rem)
    return settled.strftime('%Y-%m-%d %H:%M:00')


def parse_tencent_kline(payload: dict, symbol: str, freq: str) -> list[Bar]:
    """Parse Tencent mkline payload ([YYYYMMDDHHMM, open, close, high, low, volume])."""
    node = (payload.get('data') or {}).get(symbol) or {}
    rows = node.get(freq) or []
    out: list[Bar] = []
    for row in rows:
        if not row or len(row) < 6:
            continue
        tk = normalize_time_key(str(row[0]))
        try:
            o, c, h, l, v = (
                float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5] or 0.0)
            )
        except (TypeError, ValueError):
            continue
        if all(math.isfinite(x) for x in (o, h, l, c, v)) and min(o, h, l, c) > 0 and v >= 0:
            out.append(Bar(tk, o, h, l, c, v))
    return out


def parse_tencent_day(payload: dict, symbol: str) -> list[Bar]:
    """Parse Tencent qfqday/day payload ([YYYY-MM-DD, open, close, high, low, volume])."""
    node = (payload.get('data') or {}).get(symbol) or {}
    rows = node.get('qfqday') or node.get('day') or []
    out: list[Bar] = []
    for row in rows:
        if not row or len(row) < 6:
            continue
        try:
            o, c, h, l, v = (
                float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5] or 0.0)
            )
        except (TypeError, ValueError):
            continue
        if all(math.isfinite(x) for x in (o, h, l, c, v)) and min(o, h, l, c) > 0 and v >= 0:
            out.append(Bar(str(row[0])[:10], o, h, l, c, v))
    return out


def fetch_tencent_inputs(code: str, now_local: datetime | None = None) -> tuple[list[Bar], list[Bar], list[Bar]]:
    """Fetch CN (day, m60, m15) bars from Tencent public endpoints."""
    sym = tencent_symbol(code)
    if not sym:
        raise ValueError(f'Not an A-share code: {code!r}')
    headers = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://gu.qq.com/'}

    def _get_json(url: str) -> dict:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=12) as resp:
            return json.loads(resp.read(2_000_000).decode('utf-8'))

    day_bars = parse_tencent_day(_get_json(TENCENT_DAY_URL % (sym, 120)), sym)
    m60_bars = parse_tencent_kline(_get_json(TENCENT_KLINE_URL % (sym, 'm60', 320)), sym, 'm60')
    m15_bars = parse_tencent_kline(_get_json(TENCENT_KLINE_URL % (sym, 'm15', 320)), sym, 'm15')

    prof = get_profile('CN')
    now_dt = now_local or _now_in(prof)
    cutoff_m15 = _settled_cutoff(now_dt, 15)
    cutoff_m60 = _settled_cutoff(now_dt, 1)
    m15_bars = [b for b in m15_bars if b.time_key <= cutoff_m15]
    m60_bars = [b for b in m60_bars if b.time_key <= cutoff_m60]
    return day_bars, m60_bars, m15_bars


def _frame_to_bars(frame) -> list[Bar]:
    if frame is None or len(frame) == 0:
        return []
    times = frame['time_key'] if 'time_key' in frame.columns else frame['time']
    rows = zip(times, frame['open'], frame['high'], frame['low'], frame['close'], frame['volume'])
    return coerce_bars(rows)


def _open_opend_context(codes: list[str], host: str, port: int):
    """Lazily import futu and subscribe to K_5M + K_DAY (subscription quota only)."""
    import logging
    logging.getLogger('futu').setLevel(logging.ERROR)
    logging.getLogger('FTConsoleLog').setLevel(logging.ERROR)
    import futu as ft

    ctx = ft.OpenQuoteContext(host=host, port=port)
    ret, err = ctx.subscribe(codes, [ft.SubType.K_5M], subscribe_push=False)
    if ret != ft.RET_OK:
        ctx.close()
        raise RuntimeError(f'OpenD K_5M subscribe failed: {err}')
    try:
        ctx.subscribe(codes, [ft.SubType.K_DAY], subscribe_push=False)
    except Exception:
        pass
    return ctx, ft


def fetch_opend_inputs(
    ctx,
    ft_mod,
    code: str,
    profile: MarketProfile,
    now_local: datetime | None = None,
) -> tuple[list[Bar], list[Bar]]:
    """Fetch (daily_bars, k5m_bars) via subscription-only get_cur_kline."""
    now_dt = now_local or _now_in(profile)
    cutoff = _settled_cutoff(now_dt, 5)

    ret5, frame5 = ctx.get_cur_kline(code, 1000, ft_mod.KLType.K_5M, ft_mod.AuType.QFQ)
    if ret5 != ft_mod.RET_OK:
        raise RuntimeError(f'get_cur_kline K_5M failed for {code}: {frame5}')
    k5m = [b for b in _frame_to_bars(frame5) if b.time_key <= cutoff]

    daily: list[Bar] = []
    try:
        retd, framed = ctx.get_cur_kline(code, 120, ft_mod.KLType.K_DAY, ft_mod.AuType.QFQ)
        if retd == ft_mod.RET_OK:
            daily = [Bar(b.day, b.open, b.high, b.low, b.close, b.volume) for b in _frame_to_bars(framed)]
    except Exception:
        daily = []
    return daily, k5m


# ---------------------------------------------------------------------------
# State-file persistence (--once transition & dedup)
# ---------------------------------------------------------------------------

def load_state_file(path: Path | str | None) -> dict:
    if not path:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_state_file(path: Path | str | None, state: dict) -> None:
    if not path:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + '.tmp')
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding='utf-8')
    os.replace(tmp, p)


def apply_state_file(snap: dict, prior_map: dict) -> tuple[dict, dict]:
    """Apply cross-invocation state transitions and same-bar alert dedup."""
    code = snap['code']
    prev_entry = prior_map.get(code)
    out = dict(snap)
    out['deduped'] = False

    if isinstance(prev_entry, dict) and prev_entry.get('state'):
        saved_state = prev_entry['state']
        saved_tk = prev_entry.get('time_key')
        out['prev_state'] = saved_state
        if saved_tk == snap['time_key'] and saved_state == snap['state']:
            out['transition'] = False
            out['alert'] = False
            out['deduped'] = True
        else:
            out['transition'] = saved_state != snap['state']
            if out['state'] in ACTION_STATES and saved_state == out['state']:
                out['alert'] = False
            elif out['state'] in ACTION_STATES and out['transition']:
                out['alert'] = True
    out['summary_cn'] = build_summary_cn(out)
    new_entry = {
        'state': out['state'],
        'time_key': out['time_key'],
        'close': out['close'],
        'trigger': out['trigger'],
        'updated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
    }
    return out, new_entry


# ---------------------------------------------------------------------------
# TTY formatting & CLI
# ---------------------------------------------------------------------------

def _disp_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in 'WF' else 1 for c in text)


def _clip(text: str, width: int) -> str:
    out, used = [], 0
    for c in text:
        step = 2 if unicodedata.east_asian_width(c) in 'WF' else 1
        if used + step > width:
            break
        out.append(c)
        used += step
    return ''.join(out)


def format_card(snap: dict, width: int = 100) -> list[str]:
    """Render one compact multi-line TTY radar card for a symbol snapshot."""
    if snap.get('error'):
        return [f"{BOLD}{snap['code']:<10}{OFF} {RED}ERR: {snap['error']}{OFF}"]
    st = snap['state']
    color = STATE_COLORS.get(st, '')
    st_tag = f"{color}{st:<14}{OFF}"
    trans = f" ({snap['prev_state']}->{st})" if snap.get('transition') and snap.get('prev_state') else ''
    alert_badge = f" {YELLOW}{BOLD}[ALERT]{OFF}" if snap.get('alert') else ''
    head = (
        f"{BOLD}{snap['code']:<10}{OFF} {snap['time_key'][5:16]}  "
        f"{snap['close']:>8.2f}  {st_tag}{alert_badge}{DIM}{trans}{OFF}"
    )
    d = snap['daily']
    m = snap['mid']
    l = snap['low']
    line_layers = (
        f"  D1:{d['daily_bias']:<8}({d['cycle_stage']}) | "
        f"{m['tf']}m:{m['mid_trend']:<5} ext={m['ext_atr'] if m['ext_atr'] is not None else '-'} "
        f"sup={int(m['in_support_zone'])} tight={int(m['is_tight'])} | "
        f"{l['tf']}m:trig={snap['trigger'] or '-'} vr={l['vol_ratio'] if l['vol_ratio'] is not None else '-'}"
    )
    line_cn = '  ' + snap.get('summary_cn', '')
    return [
        head,
        DIM + _clip(line_layers, width) + OFF,
        _clip(line_cn, width),
    ]


def render_board(snaps: list[dict], width: int = 100) -> str:
    header = BOLD + f"MTF Radar  {datetime.now(HKT).strftime('%Y-%m-%d %H:%M:%S')}+08  n={len(snaps)}" + OFF
    lines = [header, '-' * min(width, 100)]
    for i, snap in enumerate(snaps):
        if i:
            lines.append('')
        lines.extend(format_card(snap, width))
    return '\n'.join(lines)


def _poll_once(
    codes: list[str],
    *,
    hk_low_tf: int | None,
    host: str,
    port: int,
    ctx=None,
    ft_mod=None,
    fetch_cn=None,
    fetch_opend=None,
) -> list[dict]:
    fetch_cn = fetch_cn or fetch_tencent_inputs
    fetch_opend = fetch_opend or fetch_opend_inputs
    snaps: list[dict] = []
    for code in codes:
        try:
            mkt = infer_market(code)
            prof = get_profile(mkt, hk_low_tf=hk_low_tf)
            if mkt == 'CN':
                daily_bars, m60_bars, m15_bars = fetch_cn(code)
                snap = evaluate_snapshot(
                    low_bars=m15_bars,
                    mid_bars=m60_bars,
                    daily_bars=daily_bars,
                    profile=prof,
                    code=code,
                )
            else:
                if ctx is None:
                    raise RuntimeError('OpenD context not initialized')
                daily_bars, k5m_bars = fetch_opend(ctx, ft_mod, code, prof)
                snap = evaluate_snapshot(
                    raw_bars=k5m_bars,
                    daily_bars=daily_bars,
                    profile=prof,
                    code=code,
                    source_tf=5,
                )
            if snap is None:
                snaps.append({'code': code, 'market': mkt, 'error': 'no completed bars'})
            else:
                snaps.append(snap)
        except Exception as exc:
            snaps.append({'code': code, 'error': str(exc)})
    return snaps


def _latest_deadline(codes: list[str]) -> datetime:
    deadlines = []
    for code in codes:
        prof = get_profile(infer_market(code))
        now_loc = _now_in(prof)
        hh, mm = (int(x) for x in prof.close_hhmm.split(':'))
        dl = now_loc.replace(hour=hh, minute=mm, second=0, microsecond=0)
        deadlines.append(dl.astimezone(timezone.utc))
    return max(deadlines) if deadlines else datetime.now(timezone.utc)


def _emit_snapshots(snaps: list[dict], *, as_json: bool) -> None:
    if as_json or not sys.stdout.isatty():
        for snap in snaps:
            print(json.dumps(snap, ensure_ascii=False), flush=True)
    else:
        width = min(140, max(80, shutil.get_terminal_size((100, 40)).columns))
        print(render_board(snaps, width=width), flush=True)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description='Market-segmented multi-timeframe state radar (read-only, no orders).'
    )
    p.add_argument('codes', nargs='+', help='Security codes (e.g. HK.00700 US.AAPL SH.600519)')
    p.add_argument('--once', action='store_true', help='Run one snapshot poll and exit')
    p.add_argument('--state-file', type=Path, help='JSON state file for cross-run transition/dedup')
    p.add_argument('--json', dest='as_json', action='store_true', help='Emit one JSON object per line')
    p.add_argument('--hk-low-tf', type=int, choices=(5, 15), default=None, help='Override HK low-TF (5 or 15)')
    p.add_argument('--host', default=os.environ.get('FUTU_HOST', os.environ.get('FUTU_OPEND_HOST', '127.0.0.1')))
    p.add_argument('--port', type=int, default=int(os.environ.get('FUTU_PORT', os.environ.get('FUTU_OPEND_PORT', '11111'))))
    p.add_argument('--poll-sec', type=int, default=60, help='Polling interval in seconds (continuous mode)')
    return p


def main(argv: list[str] | None = None, *, fetch_cn=None, fetch_opend=None, open_ctx=None) -> int:
    args = build_arg_parser().parse_args(argv)
    codes = [canonical_code(c) for c in args.codes]
    opend_codes = [c for c in codes if infer_market(c) != 'CN']

    ctx = None
    ft_mod = None
    try:
        if opend_codes:
            opener = open_ctx or _open_opend_context
            ctx, ft_mod = opener(sorted(set(opend_codes)), args.host, args.port)

        if args.once:
            prior = load_state_file(args.state_file)
            snaps = _poll_once(
                codes,
                hk_low_tf=args.hk_low_tf,
                host=args.host,
                port=args.port,
                ctx=ctx,
                ft_mod=ft_mod,
                fetch_cn=fetch_cn,
                fetch_opend=fetch_opend,
            )
            updated_state = dict(prior)
            out_snaps = []
            for snap in snaps:
                if snap.get('error'):
                    out_snaps.append(snap)
                    continue
                if args.state_file:
                    snap, entry = apply_state_file(snap, prior)
                    updated_state[snap['code']] = entry
                out_snaps.append(snap)
            if args.state_file:
                save_state_file(args.state_file, updated_state)
            _emit_snapshots(out_snaps, as_json=args.as_json)
            return 1 if all(s.get('error') for s in out_snaps) else 0

        deadline = _latest_deadline(codes)
        mem_state = load_state_file(args.state_file)
        while True:
            t0 = time.monotonic()
            snaps = _poll_once(
                codes,
                hk_low_tf=args.hk_low_tf,
                host=args.host,
                port=args.port,
                ctx=ctx,
                ft_mod=ft_mod,
                fetch_cn=fetch_cn,
                fetch_opend=fetch_opend,
            )
            out_snaps = []
            for snap in snaps:
                if snap.get('error'):
                    out_snaps.append(snap)
                    continue
                snap, entry = apply_state_file(snap, mem_state)
                mem_state[snap['code']] = entry
                out_snaps.append(snap)
            if args.state_file:
                save_state_file(args.state_file, mem_state)
            _emit_snapshots(out_snaps, as_json=args.as_json)
            now_utc = datetime.now(timezone.utc)
            if now_utc >= deadline:
                break
            rem = args.poll_sec - (time.monotonic() - t0)
            if rem > 0:
                time.sleep(min(rem, max(0.0, (deadline - now_utc).total_seconds())))
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass


if __name__ == '__main__':
    sys.exit(main())
