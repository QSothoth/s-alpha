#!/usr/bin/env python3
"""Market-segmented multi-timeframe 7-state structure radar (W36).

Pure causal engine + thin CLI wrapper; all market feeds, resampling, and locked
state I/O live in watch/feeds.py. Works both as `watch.mtf_radar` and standalone
`import mtf_radar` (used by studies/watch_signal).
"""
from __future__ import annotations

import argparse
from collections import deque
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
from typing import Any

_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
from watch.feeds import (
    Bar, HK_DEFAULT_LOW_TF, MarketProfile, TENCENT_DAY_URL, TENCENT_KLINE_URL,
    _has_fractional_seconds, _now_in, _parse_intraday_minute, _settled_cutoff,
    aggregate_daily_from_intraday, align_daily_price_basis, build_hk_live_bars,
    canonical_code, coerce_bars, commit_locked_state, fetch_opend_inputs,
    fetch_tencent_inputs, get_profile, infer_market, load_state_file,
    normalize_time_key, open_opend_context as _open_opend_context,
    parse_tencent_day, parse_tencent_kline, resample_bars, save_state_file,
    tencent_symbol, validate_timeframe_pair,
)

RADAR_STATES = (
    "BREAKDOWN_RISK", "EXTENDED_WARN", "PULLBACK_TURN", "BASE_BREAKOUT",
    "PULLBACK_WAIT", "TREND_HOLD", "RANGE_CHOP",
)
BULL_ACTION_STATES = ("PULLBACK_TURN", "BASE_BREAKOUT")
WARN_ACTION_STATES = ("EXTENDED_WARN", "BREAKDOWN_RISK")
ACTION_STATES = BULL_ACTION_STATES + WARN_ACTION_STATES
STATE_LABELS_CN = {
    "BREAKDOWN_RISK": "破位风险", "EXTENDED_WARN": "延伸预警", "PULLBACK_TURN": "回踩转折",
    "BASE_BREAKOUT": "缩量突破", "PULLBACK_WAIT": "回踩等待", "TREND_HOLD": "趋势持有", "RANGE_CHOP": "震荡观望",
}
BIAS_LABELS_CN = {"BULL": "偏多", "BEAR": "偏空", "EXTENDED": "延伸", "NEUTRAL": "中性"}
TREND_LABELS_CN = {"UP": "上升", "DOWN": "下行", "RANGE": "震荡"}

DAILY_MIN_BARS = 20
FVG_MIN_ATR = 0.25
BOS_VOL_MULT = 1.5
VOL_LOOKBACK = 20
BOS_HIGH_LOOKBACK = 6
AVWAP_DAYS = 5
ALERT_COOLDOWN_BARS = 4


def _round_opt(val: float | None, ndigits: int) -> float | None:
    return None if (val is None or not math.isfinite(val)) else round(val, ndigits)


def ema_series(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    out = [values[0]]
    alpha = 2.0 / (period + 1.0)
    for v in values[1:]:
        out.append(out[-1] + alpha * (v - out[-1]))
    return out


def wilder_atr_series(bars: list[Bar], period: int = 14) -> list[float | None]:
    n = len(bars)
    if n == 0:
        return []
    tr = [
        bars[0].high - bars[0].low if i == 0 else max(
            bars[i].high - bars[i].low, abs(bars[i].high - bars[i - 1].close), abs(bars[i].low - bars[i - 1].close)
        )
        for i in range(n)
    ]
    atr: list[float | None] = [None] * n
    if n < period:
        return atr
    atr[period - 1] = sum(tr[:period]) / period
    for i in range(period, n):
        atr[i] = ((period - 1) * float(atr[i - 1]) + tr[i]) / period
    return atr


def _kell_cycle(bars: list[Bar], e10: list[float], e20: list[float], atr14: float | None) -> tuple[str, float | None]:
    b, prev = bars[-1], bars[-2]
    hi, lo = max(x.high for x in bars[-11:-1]), min(x.low for x in bars[-11:-1])
    ext = (b.close - e10[-1]) / atr14 if atr14 and atr14 > 0 else None
    up = b.close > e10[-1] > e20[-1] and e20[-1] > e20[-6]
    down = b.close < e10[-1] < e20[-1] and e20[-1] < e20[-6]
    had_up = any(bars[j].close > e10[j] > e20[j] for j in range(len(bars) - 11, len(bars) - 1))
    had_wk = any(bars[j].close < e20[j] for j in range(len(bars) - 11, len(bars) - 1))
    if b.close < min(e10[-1], e20[-1], lo) and had_up:
        return "wedge_drop_candidate", ext
    if ext is not None and ext >= 2.5:
        return "extended", ext
    if up and b.close > hi and had_wk:
        return "wedge_pop_candidate", ext
    if up and b.close > hi and atr14 and hi - lo <= 4.0 * atr14:
        return "base_break_candidate", ext
    if up and had_up and b.low <= max(e10[-2], e20[-2]) and b.close > max(b.open, prev.close):
        return "ema_crossback_candidate", ext
    if up:
        return "advancing", ext
    if down:
        return "declining", ext
    if had_wk and b.close > max(b.open, prev.close) and b.close > e10[-1]:
        return "reversal_attempt", ext
    return "consolidation_or_unclear", ext


def compute_daily_context(daily_bars, current_day: str) -> dict[str, Any]:
    by_day = {b.day: Bar(b.day, b.open, b.high, b.low, b.close, b.volume) for b in coerce_bars(daily_bars) if b.day < current_day}
    bars = [by_day[d] for d in sorted(by_day)]
    base = {
        "daily_ready": False, "daily_bars": len(bars), "last_day": None, "prev_close": None,
        "pdh": None, "pdl": None, "ema10": None, "ema20": None, "atr14": None, "atr20": None,
        "atr20_pct": None, "extension_atr": None, "cycle_stage": "unavailable", "daily_bias": "NEUTRAL",
    }
    if not bars:
        return base
    closes, last = [b.close for b in bars], bars[-1]
    e10, e20 = ema_series(closes, 10), ema_series(closes, 20)
    atr14, atr20 = wilder_atr_series(bars, 14)[-1], wilder_atr_series(bars, 20)[-1]
    atr20_pct = (
        sum((max(c.high, p.close) - min(c.low, p.close)) / p.close for p, c in zip(bars[-21:], bars[-20:])) / 20.0
        if len(bars) >= 21 else None
    )
    base.update({
        "last_day": last.day, "prev_close": last.close, "pdh": last.high, "pdl": last.low,
        "ema10": e10[-1] if len(bars) >= 10 else None, "atr14": atr14, "atr20": atr20, "atr20_pct": atr20_pct,
    })
    if len(bars) < DAILY_MIN_BARS:
        return base
    stage, ext = _kell_cycle(bars, e10, e20, atr14)
    if ext is not None and ext >= 2.5:
        bias = "EXTENDED"
    elif (last.close < e10[-1] < e20[-1] and e20[-1] < e20[-6]) or stage == "wedge_drop_candidate":
        bias = "BEAR"
    elif (last.close > e20[-1] and e20[-1] >= e20[-6]) or stage in ("wedge_pop_candidate", "base_break_candidate", "ema_crossback_candidate", "advancing"):
        bias = "BULL"
    else:
        bias = "NEUTRAL"
    base.update({"daily_ready": True, "ema20": e20[-1], "extension_atr": ext, "cycle_stage": stage, "daily_bias": bias})
    return base


def _fvg_distance(price: float, lower: float, upper: float) -> float:
    return 0.0 if lower <= price <= upper else min(abs(price - lower), abs(price - upper))


class _MidLayerTracker:
    """Strictly causal incremental mid-TF indicator & SMC tracker."""

    def __init__(self, sma_len: int) -> None:
        self.sma_len, self.count, self.sma_sum = sma_len, 0, 0.0
        self.bars_tail: deque[Bar] = deque(maxlen=5)
        self.sma_buf: deque[float] = deque(maxlen=sma_len)
        self.ema20_tail: deque[float] = deque(maxlen=4)
        self.prev_close: float | None = None
        self.tr_init: list[float] = []
        self.atr14: float | None = None
        self.last4_ranges: deque[float] = deque(maxlen=4)
        self.htf_high: tuple[float, int, str] | None = None
        self.htf_low: tuple[float, int, str] | None = None
        self.recent_highs: deque[float] = deque(maxlen=6)
        self.recent_lows: deque[float] = deque(maxlen=6)
        self.live_fvgs: list[dict[str, Any]] = []
        self.last_bar: Bar | None = None

    def push(self, bar: Bar) -> None:
        idx = self.count
        self.count += 1
        self.last_bar = bar
        if len(self.sma_buf) == self.sma_len:
            self.sma_sum -= self.sma_buf[0]
        self.sma_buf.append(bar.close)
        self.sma_sum += bar.close
        ema_val = bar.close if not self.ema20_tail else self.ema20_tail[-1] + (2.0 / 21.0) * (bar.close - self.ema20_tail[-1])
        self.ema20_tail.append(ema_val)
        tr = bar.high - bar.low if self.prev_close is None else max(
            bar.high - bar.low, abs(bar.high - self.prev_close), abs(bar.low - self.prev_close)
        )
        self.prev_close = bar.close
        if self.atr14 is None:
            self.tr_init.append(tr)
            if len(self.tr_init) == 14:
                self.atr14 = sum(self.tr_init) / 14.0
        else:
            self.atr14 = (13.0 * self.atr14 + tr) / 14.0
        self.last4_ranges.append(bar.high - bar.low)
        next_fvgs: list[dict[str, Any]] = []
        for g in self.live_fvgs:
            if g["direction"] == "up":
                if bar.low <= g["lower"]:
                    continue
                if bar.low < g["upper"]:
                    g = dict(g, upper=bar.low)
            else:
                if bar.high >= g["upper"]:
                    continue
                if bar.high > g["lower"]:
                    g = dict(g, lower=bar.high)
            next_fvgs.append(g)
        self.live_fvgs = next_fvgs
        if len(self.bars_tail) >= 2 and self.atr14 and self.atr14 > 0:
            p2 = self.bars_tail[-2]
            if bar.low - p2.high > FVG_MIN_ATR * self.atr14:
                self.live_fvgs.append({"direction": "up", "lower": p2.high, "upper": bar.low, "index": idx, "time_key": bar.time_key})
            elif p2.low - bar.high > FVG_MIN_ATR * self.atr14:
                self.live_fvgs.append({"direction": "down", "lower": bar.high, "upper": p2.low, "index": idx, "time_key": bar.time_key})
        self.bars_tail.append(bar)
        if len(self.bars_tail) == 5:
            win = list(self.bars_tail)
            piv = win[2]
            hi_vals, lo_vals = [x.high for x in win], [x.low for x in win]
            if piv.high == max(hi_vals) and piv.high > min(hi_vals):
                self.htf_high = (piv.high, idx - 2, piv.time_key)
                self.recent_highs.append(piv.high)
            if piv.low == min(lo_vals) and piv.low < max(lo_vals):
                self.htf_low = (piv.low, idx - 2, piv.time_key)
                self.recent_lows.append(piv.low)

    @property
    def sma_5d(self) -> float | None:
        return None if len(self.sma_buf) < self.sma_len else self.sma_sum / self.sma_len

    @property
    def ema20(self) -> float | None:
        return None if (self.count < 20 or not self.ema20_tail) else self.ema20_tail[-1]

    @property
    def ema20_slope(self) -> float | None:
        return None if (self.count < 20 or len(self.ema20_tail) < 4) else self.ema20_tail[-1] - self.ema20_tail[0]

    @property
    def avg_range_4(self) -> float | None:
        return None if len(self.last4_ranges) < 4 else sum(self.last4_ranges) / 4.0


class MTFRadarEngine:
    """Strictly causal streaming dual-track MTF Radar state machine."""

    def __init__(self, profile: MarketProfile, code: str = "") -> None:
        self.profile, self.code = profile, code
        self.mid = _MidLayerTracker(profile.sma_5d_len)
        self.aux_mid = _MidLayerTracker(10) if profile.aux_mid_tf else None
        self.low_count = 0
        self.low_tail5: deque[Bar] = deque(maxlen=5)
        self.low_prev6_highs: deque[float] = deque(maxlen=BOS_HIGH_LOOKBACK)
        self.low_prev6_lows: deque[float] = deque(maxlen=BOS_HIGH_LOOKBACK)
        self.low_prev_vols: deque[float] = deque(maxlen=VOL_LOOKBACK)
        self.ema9: float | None = None
        self.prev_close: float | None = None
        self.vwap_day_key: str | None = None
        self.vwap_pv = self.vwap_vol = 0.0
        self.avwap_days: deque[str] = deque()
        self.avwap_day_start_idx: dict[str, int] = {}
        self.avwap_base_idx = 0
        self.avwap_cum_pv: deque[float] = deque([0.0])
        self.avwap_cum_vol: deque[float] = deque([0.0])
        self.avwap_min_deque: deque[tuple[float, int]] = deque()
        self.ltf_high: tuple[float, int, str] | None = None
        self.ltf_low: tuple[float, int, str] | None = None
        self.recent_ltf_lows: deque[float] = deque(maxlen=12)
        self.ltf_struct_bias = "unknown"
        self.last_broken_high_idx = self.last_broken_low_idx = -1
        self.bull_sweep_arm: tuple[float, float, int] | None = None
        self.bear_sweep_arm: tuple[float, float, int] | None = None
        self.prev_state: str | None = None
        self.last_alert_idx: dict[str, int] = {"BULL": -10**9, "WARN": -10**9}

    def push_mid(self, bar: Bar) -> None:
        self.mid.push(bar)

    def push_aux_mid(self, bar: Bar) -> None:
        if self.aux_mid is not None:
            self.aux_mid.push(bar)

    def _update_vwaps(self, bar: Bar, idx: int) -> tuple[float | None, float | None]:
        pv = ((bar.high + bar.low + bar.close) / 3.0) * bar.volume
        if self.vwap_day_key != bar.day:
            self.vwap_day_key, self.vwap_pv, self.vwap_vol = bar.day, 0.0, 0.0
        self.vwap_pv += pv
        self.vwap_vol += bar.volume
        vwap_day = (self.vwap_pv / self.vwap_vol) if self.vwap_vol > 0 else None
        evicted = False
        if bar.day not in self.avwap_day_start_idx:
            self.avwap_days.append(bar.day)
            self.avwap_day_start_idx[bar.day] = idx
            while len(self.avwap_days) > AVWAP_DAYS:
                self.avwap_day_start_idx.pop(self.avwap_days.popleft(), None)
                evicted = True
        win_start = self.avwap_day_start_idx[self.avwap_days[0]]
        self.avwap_cum_pv.append(self.avwap_cum_pv[-1] + pv)
        self.avwap_cum_vol.append(self.avwap_cum_vol[-1] + bar.volume)
        if win_start > self.avwap_base_idx:
            for _ in range(win_start - self.avwap_base_idx):
                self.avwap_cum_pv.popleft()
                self.avwap_cum_vol.popleft()
            self.avwap_base_idx = win_start
            if evicted:
                pv0, v0 = self.avwap_cum_pv[0], self.avwap_cum_vol[0]
                self.avwap_cum_pv = deque(x - pv0 for x in self.avwap_cum_pv)
                self.avwap_cum_vol = deque(x - v0 for x in self.avwap_cum_vol)
        while self.avwap_min_deque and self.avwap_min_deque[0][1] < win_start:
            self.avwap_min_deque.popleft()
        while self.avwap_min_deque and self.avwap_min_deque[-1][0] >= bar.low:
            self.avwap_min_deque.pop()
        self.avwap_min_deque.append((bar.low, idx))
        rel = self.avwap_min_deque[0][1] - self.avwap_base_idx
        a_vol = self.avwap_cum_vol[-1] - self.avwap_cum_vol[rel]
        avwap_5d = ((self.avwap_cum_pv[-1] - self.avwap_cum_pv[rel]) / a_vol) if a_vol > 0 else None
        return vwap_day, avwap_5d

    def push_low(self, bar: Bar, daily_ctx: dict[str, Any]) -> dict[str, Any]:
        idx = self.low_count
        self.low_count += 1
        close, prev_close = bar.close, self.prev_close
        prev_ema9 = self.ema9 if self.low_count > 9 else None
        vol_ratio = (bar.volume / (sum(self.low_prev_vols) / VOL_LOOKBACK)) if (len(self.low_prev_vols) == VOL_LOOKBACK and sum(self.low_prev_vols) > 0) else None
        self.ema9 = close if self.ema9 is None else self.ema9 + 0.2 * (close - self.ema9)
        ema9_ready = self.ema9 if self.low_count >= 9 else None
        vwap_day, avwap_5d_low = self._update_vwaps(bar, idx)

        sma_5d, ema20_mid, ema20_slope, atr14_mid = self.mid.sma_5d, self.mid.ema20, self.mid.ema20_slope, self.mid.atr14
        htf_high = self.mid.htf_high[0] if self.mid.htf_high else None
        htf_low = self.mid.htf_low[0] if self.mid.htf_low else None
        daily_bias = daily_ctx.get("daily_bias", "NEUTRAL")
        ext_atr = ((close - ema20_mid) / atr14_mid) if (ema20_mid is not None and atr14_mid and atr14_mid > 0) else None

        in_support_zone = False
        if ext_atr is not None and atr14_mid and atr14_mid > 0:
            latest_bull_fvg = next((g for g in reversed(self.mid.live_fvgs) if g["direction"] == "up"), None)
            in_support_zone = ((htf_low is None) or (close >= htf_low)) and (
                (-0.8 <= ext_atr <= 0.9)
                or (sma_5d is not None and abs(close - sma_5d) <= 0.5 * atr14_mid)
                or (latest_bull_fvg is not None and _fvg_distance(close, latest_bull_fvg["lower"], latest_bull_fvg["upper"]) <= 0.5 * atr14_mid)
                or (htf_low is not None and 0.0 <= (close - htf_low) <= 0.5 * atr14_mid)
            )
        is_extended = bool(ext_atr is not None and (ext_atr >= 2.0 or (daily_bias == "EXTENDED" and ext_atr >= 1.2)))
        avg_r4 = self.mid.avg_range_4
        is_tight = bool(avg_r4 is not None and atr14_mid and atr14_mid > 0 and ext_atr is not None and avg_r4 <= 0.75 * atr14_mid and -0.5 <= ext_atr <= 1.2)

        if ema20_mid is None or ema20_slope is None or not atr14_mid or atr14_mid <= 0:
            mid_trend = "RANGE"
        elif ema20_slope > 0 and ((sma_5d is not None and close >= sma_5d) or close >= ema20_mid - 0.5 * atr14_mid) and (htf_low is None or close >= htf_low):
            mid_trend = "UP"
        elif ema20_slope < 0 and close < ema20_mid and sma_5d is not None and close < sma_5d:
            mid_trend = "DOWN"
        else:
            mid_trend = "RANGE"

        self.low_tail5.append(bar)
        if len(self.low_tail5) == 5:
            win = list(self.low_tail5)
            piv = win[2]
            hi_vals, lo_vals = [x.high for x in win], [x.low for x in win]
            if piv.high == max(hi_vals) and piv.high > min(hi_vals):
                self.ltf_high = (piv.high, idx - 2, piv.time_key)
            if piv.low == min(lo_vals) and piv.low < max(lo_vals):
                self.ltf_low = (piv.low, idx - 2, piv.time_key)
                self.recent_ltf_lows.append(piv.low)

        ltf_high_p = self.ltf_high[0] if self.ltf_high else None
        ltf_low_p = self.ltf_low[0] if self.ltf_low else None
        ltf_high_i = self.ltf_high[1] if self.ltf_high else -1
        ltf_low_i = self.ltf_low[1] if self.ltf_low else -1
        bull_triggers: list[str] = []
        bear_triggers: list[str] = []
        bull_sweep_stop = bear_sweep_stop = None

        if self.bull_sweep_arm is not None:
            sw_lo, reb_hi, _ = self.bull_sweep_arm
            if bar.low < sw_lo:
                self.bull_sweep_arm = None
            elif close > reb_hi:
                bull_triggers.append("SWEEP_TURN")
                bull_sweep_stop, self.bull_sweep_arm = sw_lo, None
        if self.bear_sweep_arm is not None:
            sw_hi, reb_lo, _ = self.bear_sweep_arm
            if bar.high > sw_hi:
                self.bear_sweep_arm = None
            elif close < reb_lo:
                bear_triggers.append("SWEEP_TURN_DOWN")
                bear_sweep_stop, self.bear_sweep_arm = sw_hi, None

        bar_range = bar.high - bar.low
        if any(bar.low < lvl <= close for lvl in (ltf_low_p, htf_low) if lvl is not None):
            if bar.close > bar.open and bar_range > 0 and (bar.close - bar.low) / bar_range >= 0.5:
                if "SWEEP_TURN" not in bull_triggers:
                    bull_triggers.append("SWEEP_TURN")
                bull_sweep_stop, self.bull_sweep_arm = bar.low, None
            else:
                self.bull_sweep_arm = (bar.low, bar.high, idx)
        if any(bar.high > lvl >= close for lvl in (ltf_high_p, htf_high) if lvl is not None):
            if bar.close < bar.open and bar_range > 0 and (bar.high - bar.close) / bar_range >= 0.5:
                if "SWEEP_TURN_DOWN" not in bear_triggers:
                    bear_triggers.append("SWEEP_TURN_DOWN")
                bear_sweep_stop, self.bear_sweep_arm = bar.high, None
            else:
                self.bear_sweep_arm = (bar.high, bar.low, idx)

        crossed_hi = ltf_high_p is not None and prev_close is not None and prev_close <= ltf_high_p < close
        crossed_lo = ltf_low_p is not None and prev_close is not None and prev_close >= ltf_low_p > close
        if crossed_hi and ltf_high_i > self.last_broken_high_idx:
            if self.ltf_struct_bias == "down" or (prev_ema9 is not None and prev_close < prev_ema9) or (ltf_low_i > ltf_high_i):
                bull_triggers.append("CHOCH_UP")
            self.ltf_struct_bias, self.last_broken_high_idx = "up", ltf_high_i
        if crossed_lo and ltf_low_i > self.last_broken_low_idx:
            if self.ltf_struct_bias == "up" or (prev_ema9 is not None and prev_close > prev_ema9) or (ltf_high_i > ltf_low_i):
                bear_triggers.append("CHOCH_DOWN")
            self.ltf_struct_bias, self.last_broken_low_idx = "down", ltf_low_i

        if vol_ratio is not None and vol_ratio >= BOS_VOL_MULT:
            if crossed_hi or (len(self.low_prev6_highs) == BOS_HIGH_LOOKBACK and close > max(self.low_prev6_highs)):
                bull_triggers.append("BOS_VOL")
            if crossed_lo or (len(self.low_prev6_lows) == BOS_HIGH_LOOKBACK and close < min(self.low_prev6_lows)):
                bear_triggers.append("BOS_VOL_DOWN")

        if ema9_ready is None:
            bull_gate = bear_gate = False
        elif vwap_day is None:
            bull_gate, bear_gate = close >= ema9_ready, close < ema9_ready
        else:
            bull_gate, bear_gate = close >= min(ema9_ready, vwap_day), close < max(ema9_ready, vwap_day)
        if not bull_gate:
            bull_triggers = []
        if not bear_gate:
            bear_triggers = []

        htf_low_broken = htf_low is not None and prev_close is not None and prev_close >= htf_low > close
        below_htf_low = htf_low is not None and close < htf_low
        below_mid_mas = sma_5d is not None and ema20_mid is not None and close < sma_5d and close < ema20_mid
        two_below_ema9 = bool(ema9_ready is not None and prev_ema9 is not None and prev_close is not None and close < ema9_ready and prev_close < prev_ema9)

        if below_htf_low or (below_mid_mas and bool(bear_triggers)) or (mid_trend == "DOWN" and crossed_lo):
            state = "BREAKDOWN_RISK"
        elif is_extended and (bool(bear_triggers) or two_below_ema9):
            state = "EXTENDED_WARN"
        elif daily_bias != "BEAR" and (mid_trend == "UP" or (daily_bias == "BULL" and mid_trend == "RANGE")) and in_support_zone and not is_extended and bool(bull_triggers):
            state = "PULLBACK_TURN"
        elif daily_bias != "BEAR" and is_tight and not is_extended and ("BOS_VOL" in bull_triggers):
            state = "BASE_BREAKOUT"
        elif daily_bias != "BEAR" and mid_trend == "UP" and in_support_zone and not bull_triggers:
            state = "PULLBACK_WAIT"
        elif daily_bias != "BEAR" and mid_trend == "UP":
            state = "TREND_HOLD"
        else:
            state = "RANGE_CHOP"

        prev_state = self.prev_state
        transition = (prev_state is not None) and (state != prev_state)
        alert = False
        bucket = "BULL" if state in BULL_ACTION_STATES else ("WARN" if state in WARN_ACTION_STATES else None)
        if bucket and state != prev_state and (idx - self.last_alert_idx[bucket]) >= ALERT_COOLDOWN_BARS:
            alert = True
            self.last_alert_idx[bucket] = idx
        self.prev_state = state

        if state in BULL_ACTION_STATES:
            trigger = "+".join(bull_triggers) if bull_triggers else None
        elif state in WARN_ACTION_STATES:
            trigger = (
                "+".join(bear_triggers) if bear_triggers
                else ("EMA9_STALL" if (state == "EXTENDED_WARN" and two_below_ema9)
                      else ("HTF_LOW_BREAK" if (state == "BREAKDOWN_RISK" and htf_low_broken)
                            else ("BELOW_HTF_LOW" if (state == "BREAKDOWN_RISK" and below_htf_low)
                                  else ("LTF_LOW_BREAK" if (state == "BREAKDOWN_RISK" and crossed_lo) else None))))
            )
        else:
            trigger = "+".join(bull_triggers) if bull_triggers else ("+".join(bear_triggers) if bear_triggers else None)

        long_ref = self._pick_long_ref_stop(close, ltf_low_p, htf_low, bull_sweep_stop)
        if state in WARN_ACTION_STATES:
            ref_stop = next((c for c in (bear_sweep_stop, ltf_high_p, htf_high) if c is not None and c > close), ltf_high_p if ltf_high_p is not None else htf_high)
        else:
            ref_stop = long_ref if long_ref is not None else (ltf_low_p if ltf_low_p is not None else htf_low)

        sup, sup_lbl, res, res_lbl = self._nearest_levels(close, daily_ctx, sma_5d, ema20_mid, vwap_day, avwap_5d_low, htf_low, htf_high, ltf_low_p, ltf_high_p)
        aux_info = None
        if self.aux_mid is not None:
            ae, asl = self.aux_mid.ema20, self.aux_mid.ema20_slope
            at = "UP" if (ae is not None and asl is not None and asl > 0 and close >= ae) else ("DOWN" if (ae is not None and asl is not None and asl < 0 and close < ae) else "RANGE")
            aux_info = {
                "tf": self.profile.aux_mid_tf, "bars": self.aux_mid.count, "ema20": _round_opt(ae, 4), "trend": at,
                "htf_high": _round_opt(self.aux_mid.htf_high[0] if self.aux_mid.htf_high else None, 4),
                "htf_low": _round_opt(self.aux_mid.htf_low[0] if self.aux_mid.htf_low else None, 4),
            }

        snap = {
            "code": self.code, "market": self.profile.market, "time_key": bar.time_key, "day": bar.day,
            "close": close, "state": state, "prev_state": prev_state, "transition": transition, "alert": alert,
            "trigger": trigger, "bull_triggers": list(bull_triggers), "bear_triggers": list(bear_triggers),
            "ref_stop": _round_opt(ref_stop, 4), "long_ref_stop": _round_opt(long_ref, 4),
            "nearest_support": _round_opt(sup, 4), "nearest_support_label": sup_lbl,
            "nearest_resistance": _round_opt(res, 4), "nearest_resistance_label": res_lbl,
            "daily": {
                "daily_ready": daily_ctx["daily_ready"], "daily_bars": daily_ctx["daily_bars"], "last_day": daily_ctx["last_day"],
                "daily_bias": daily_bias, "cycle_stage": daily_ctx["cycle_stage"],
                **{k: _round_opt(daily_ctx[k], 4) for k in ("ema10", "ema20", "atr14", "atr20", "pdh", "pdl")},
            },
            "mid": {
                "tf": self.profile.mid_tf, "bars": self.mid.count, "last_time": self.mid.last_bar.time_key if self.mid.last_bar else None,
                "sma_5d": _round_opt(sma_5d, 4), "ema20": _round_opt(ema20_mid, 4), "ema20_slope": _round_opt(ema20_slope, 5),
                "atr14": _round_opt(atr14_mid, 4), "ext_atr": _round_opt(ext_atr, 3), "is_tight": is_tight,
                "in_support_zone": in_support_zone, "is_extended": is_extended, "htf_high": _round_opt(htf_high, 4),
                "htf_low": _round_opt(htf_low, 4), "unfilled_fvg_count": len(self.mid.live_fvgs), "mid_trend": mid_trend,
                "vwap_day": _round_opt(vwap_day, 4), "avwap_5d_low": _round_opt(avwap_5d_low, 4), "aux_mid": aux_info,
            },
            "low": {
                "tf": self.profile.low_tf, "bars": self.low_count, "ema9": _round_opt(ema9_ready, 4),
                "vol_ratio": _round_opt(vol_ratio, 3), "ltf_high": _round_opt(ltf_high_p, 4),
                "ltf_low": _round_opt(ltf_low_p, 4), "struct_bias": self.ltf_struct_bias,
            },
        }
        snap["summary_cn"] = build_summary_cn(snap)
        self.prev_close = close
        self.low_prev_vols.append(bar.volume)
        self.low_prev6_highs.append(bar.high)
        self.low_prev6_lows.append(bar.low)
        return snap

    def _pick_long_ref_stop(self, close: float, ltf_low: float | None, htf_low: float | None, bull_sw: float | None) -> float | None:
        if bull_sw is not None and math.isfinite(bull_sw) and bull_sw < close:
            return bull_sw
        prim = [c for c in (ltf_low, htf_low) if c is not None and math.isfinite(c) and c < close]
        if prim:
            return max(prim)
        fb = [c for c in (*self.recent_ltf_lows, *self.mid.recent_lows) if math.isfinite(c) and c < close]
        return max(fb) if fb else None

    def _nearest_levels(self, close, daily_ctx, sma_5d, ema20_mid, vwap_day, avwap_5d, htf_low, htf_high, ltf_low, ltf_high):
        cands = [
            (v, lbl) for v, lbl in (
                (ltf_low, "ltf_low"), (ltf_high, "ltf_high"), (htf_low, "htf_low"), (htf_high, "htf_high"),
                (ema20_mid, "mid_ema20"), (sma_5d, "sma_5d"), (vwap_day, "vwap"), (avwap_5d, "avwap_5d"),
                (daily_ctx.get("pdl"), "pdl"), (daily_ctx.get("pdh"), "pdh"),
                (daily_ctx.get("ema10"), "d1_ema10"), (daily_ctx.get("ema20"), "d1_ema20"),
            ) if v is not None and math.isfinite(v) and v > 0
        ]
        cands.extend((g["upper"], "bull_fvg") if g["direction"] == "up" else (g["lower"], "bear_fvg") for g in self.mid.live_fvgs)
        sups = [(v, l) for v, l in cands if v <= close]
        ress = [(v, l) for v, l in cands if v >= close]
        s = max(sups, key=lambda x: x[0]) if sups else (None, None)
        r = min(ress, key=lambda x: x[0]) if ress else (None, None)
        return s[0], s[1], r[0], r[1]


def build_summary_cn(snap: dict[str, Any]) -> str:
    st_cn = STATE_LABELS_CN.get(snap["state"], snap["state"])
    d, m, l = snap["daily"], snap["mid"], snap["low"]
    d_part = f"日线{BIAS_LABELS_CN.get(d['daily_bias'], d['daily_bias'])}" if d["daily_ready"] else "日线未就绪"
    ext = f"{m['ext_atr']:+.2f}ATR" if m["ext_atr"] is not None else "-"
    m_part = f"{m['tf']}m{TREND_LABELS_CN.get(m['mid_trend'], m['mid_trend'])}({ext})"
    vol = f" 量比{l['vol_ratio']:.1f}x" if l["vol_ratio"] is not None else ""
    l_part = f"{l['tf']}m:{snap['trigger'] or '无触发'}{vol}"
    fmt = lambda v: f"{v:.2f}" if v is not None else "-"
    flag = "!" if snap.get("alert") else ""
    warn = f" [WARN:{','.join(snap['warnings'])}]" if snap.get("warnings") else ""
    return f"[{st_cn}{flag}] {d_part} / {m_part} / {l_part} | 支撑{fmt(snap['nearest_support'])} 阻力{fmt(snap['nearest_resistance'])} 参考位{fmt(snap['ref_stop'])}{warn}"


def iter_replay_series(
    low_bars=None, *, mid_bars=None, daily_bars=None, aux_mid_bars=None,
    market: str = "HK", profile: MarketProfile | None = None, code: str = "",
    raw_bars=None, source_tf: int = 1, hk_low_tf: int | None = None, as_of: str | None = None,
):
    prof = profile or get_profile(market, hk_low_tf=hk_low_tf)
    if raw_bars is not None:
        mid_list = resample_bars(raw_bars, prof.market, prof.mid_tf, source_tf=source_tf, as_of=as_of)
        low_list = resample_bars(raw_bars, prof.market, prof.low_tf, source_tf=source_tf, as_of=as_of)
        aux_list = resample_bars(raw_bars, prof.market, prof.aux_mid_tf, source_tf=source_tf, as_of=as_of) if prof.aux_mid_tf else []
    else:
        cut = normalize_time_key(as_of) if as_of is not None else None
        filt = lambda seq: [b for b in sorted(coerce_bars(seq), key=lambda x: x.time_key) if cut is None or b.time_key <= cut]
        low_list, mid_list, aux_list = filt(low_bars), filt(mid_bars), filt(aux_mid_bars)
        if prof.aux_mid_tf and not aux_list and mid_list:
            aux_list = resample_bars(mid_list, prof.market, prof.aux_mid_tf, source_tf=prof.mid_tf, as_of=as_of)
    if not low_list:
        return
    daily_parsed = sorted(coerce_bars(daily_bars), key=lambda b: b.time_key) if daily_bars else []
    eng = MTFRadarEngine(prof, code=code)
    mi = ai = 0
    cache_day: str | None = None
    d_ctx = compute_daily_context([], "")
    for lb in low_list:
        while mi < len(mid_list) and mid_list[mi].time_key <= lb.time_key:
            eng.push_mid(mid_list[mi]); mi += 1
        while ai < len(aux_list) and aux_list[ai].time_key <= lb.time_key:
            eng.push_aux_mid(aux_list[ai]); ai += 1
        if lb.day != cache_day:
            cache_day = lb.day
            d_ctx = compute_daily_context(daily_parsed, lb.day)
        yield eng.push_low(lb, d_ctx)


def replay_series(*args, **kwargs) -> list[dict[str, Any]]:
    return list(iter_replay_series(*args, **kwargs))


def evaluate_snapshot(*args, **kwargs) -> dict[str, Any] | None:
    last = None
    for snap in iter_replay_series(*args, **kwargs):
        last = snap
    return last


def apply_state_file(snap: dict[str, Any], prior_map: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    code = snap["code"]
    prior = prior_map.get(code)
    out = dict(snap)
    new_map = dict(prior_map)
    if isinstance(prior, dict):
        p_time, p_state = str(prior.get("time_key") or ""), prior.get("state")
        if p_time and snap["time_key"] <= p_time:
            out["transition"] = False
            out["alert"] = False
            out["prev_state"] = p_state
            out["summary_cn"] = build_summary_cn(out)
            return out, new_map
        if p_state:
            out["prev_state"] = p_state
            out["transition"] = snap["state"] != p_state
            # Respect engine cooldown: only alert if engine itself allowed alert (or first-time transition when engine alert wasn't suppressed)
            out["alert"] = bool(snap.get("alert")) and out["transition"]
    else:
        out["alert"] = bool(snap.get("alert", snap["state"] in ACTION_STATES)) and (snap["state"] in ACTION_STATES)
    out["summary_cn"] = build_summary_cn(out)
    new_map[code] = {
        "state": snap["state"], "time_key": snap["time_key"], "close": snap["close"],
        "trigger": snap.get("trigger"), "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    return out, new_map


def commit_state_snapshots(state_file: Path | str | None, snaps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def _upd(state: dict[str, Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for s in snaps:
            if s.get("error"):
                out.append(s)
                continue
            updated, new_map = apply_state_file(s, state)
            state.clear()
            state.update(new_map)
            out.append(updated)
        return out

    return commit_locked_state(state_file, _upd)


def main(argv: list[str] | None = None) -> int:
    from watch.market_watch import run_watchlist_live
    ap = argparse.ArgumentParser(description="W36 MTF structure radar (prefer watch/market_watch.py).")
    ap.add_argument("codes", nargs="+")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--json", action="store_true", dest="as_json")
    ap.add_argument("--state-file", default="")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=11111)
    args = ap.parse_args(argv)
    payload = run_watchlist_live(args.codes, days=1, host=args.host, port=args.port)
    snaps = [it["radar"] or {"code": it["symbol"], "market": it["market"], "error": "no_completed_bars"} for it in payload["items"]]
    if args.state_file:
        snaps = commit_state_snapshots(args.state_file, snaps)
    as_json = args.as_json or not sys.stdout.isatty()
    for s in snaps:
        print(json.dumps(s, ensure_ascii=False) if as_json else f"{s['code']} ({s.get('close', '-')}): {s.get('summary_cn') or s.get('error')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
