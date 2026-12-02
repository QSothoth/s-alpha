#!/usr/bin/env python3
"""Pure-Signal Evaluation Standard v1 (`signal-eval-v1`).

Position-free, strictly causal evaluation engine for multi-level directional
watch signals (`多/空 L1..L3` or intraday `L1..L2`). Focuses on:
  1) Synchronized benchmark directional accuracy (unweighted & level-weighted)
  2) Level grading monotonicity (`L3 > L2 > L1` and continuous Rank-IC)
  3) Level-weighted signed net excess return after explicit transaction cost
  4) Strict prefix-invariance causality (`S-G1`) and out-of-sample stability (`S-G6`)

Specification: `docs/SIGNAL_EVAL_STANDARD_CN.md`.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
import math
from pathlib import Path
import sys
from typing import Callable

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / 'watch') not in sys.path:
    sys.path.insert(0, str(ROOT / 'watch'))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import mtf_radar as radar  # noqa: E402
from mtf_radar import Bar  # noqa: E402
import watch_eval as wev  # noqa: E402

# ---------------------------------------------------------------------------
# Frozen Standard Constants (mirrored verbatim in docs/SIGNAL_EVAL_STANDARD_CN.md)
# ---------------------------------------------------------------------------

STANDARD_VERSION = 'signal-eval-v1'
DEFAULT_SEED = 20261123

MARKET_COST_BP = {'US': 5.0, 'HK': 10.0, 'CN': 15.0}
COARSE_OPEN_SLIPPAGE_BP = 2.0
ENTRY_LATENCY_1M_BARS = 1

COOLDOWN_BARS_BY_TF = {5: 6, 15: 4, 30: 3, 60: 2}
MIN_TO_CLOSE_BARS = 2

HORIZONS = ('ret_close', 'ret_1d', 'ret_3d', 'ret_5d')
NW_LAGS_BY_HORIZON = {
    'ret_close': 0,
    'ret_1d': 3,
    'ret_3d': 6,
    'ret_5d': 10,
}

MAX_LEVELS_SWING = 3
MAX_LEVELS_INTRADAY = 2

ZERO_EPS_RET = 1e-12
ZERO_EPS_BP = 1e-8
ZERO_EPS_ACC = 1e-12

# Gate thresholds (S-G0 .. S-G6)
GATE_NULL_MAX_ABS_T = 2.0
GATE_MIN_ACC_WEIGHTED = 0.50
GATE_MIN_ACC_RAW = 0.50
GATE_MIN_ACC_NW_T = 1.5
GATE_MIN_WEIGHT_LIFT = 0.0
GATE_MIN_TOP_LEVEL_ACC = 0.52
GATE_MAX_LEVEL_INVERSION = 0.01
GATE_MIN_NET_EXCESS_BP = 0.0
GATE_MIN_EXCESS_NW_T = 1.0
MIN_EVENTS_PER_STOCK_DAY = 0.05
MAX_EVENTS_PER_STOCK_DAY = 3.0
MIN_VALID_SIGNALS = 60
MIN_TOP_LEVEL_SIGNALS = 20
MIN_ACTIVE_DAYS = 20
MIN_SYNC_SYMBOLS = 5
MIN_SIDE_SIGNALS_WATCH = 20


# ---------------------------------------------------------------------------
# Unified Signal Contract & Scored Record
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class SignalEvent:
    """User-facing directional watch signal emitted on a decision bar close."""
    code: str
    time_key: str
    day: str
    side: int       # +1 (LONG/多) or -1 (SHORT/空)
    level: int      # 1 .. max_levels
    score: float    # continuous [-100.0, +100.0]
    reason: str
    archetype: str = 'COMPOSITE'


@dataclass(slots=True)
class ScoredSignal:
    """SignalEvent paired with strictly causal next-bar fill and forward outcomes."""
    code: str
    sig_day: str
    sig_time_key: str
    side: int
    level: int
    score: float
    reason: str
    archetype: str
    entry_day: str | None
    entry_time_key: str | None
    entry_px: float | None
    has_entry: bool
    ret_close: float | None
    ret_1d: float | None
    ret_3d: float | None
    ret_5d: float | None
    target_day_1d: str | None
    target_day_3d: str | None
    target_day_5d: str | None
    idx_ret_close: float | None
    idx_ret_1d: float | None
    idx_ret_3d: float | None
    idx_ret_5d: float | None


# ---------------------------------------------------------------------------
# Causal Anti-Spam Deduplication
# ---------------------------------------------------------------------------

def deduplicate_signals(
    events: list[SignalEvent],
    decision_time_to_idx: dict[str, int],
    *,
    cooldown_bars: int,
    max_levels: int = MAX_LEVELS_SWING,
) -> list[SignalEvent]:
    """Strictly causal per-symbol deduplication and upgrade emission.

    Enforces `cooldown_bars >= 1`, `side in {1, -1}`, `1 <= level <= max_levels`,
    and at most one event per `(code, decision time_key)`.
    Within `cooldown_bars` of the previous emitted signal on the decision grid:
      - Opposite direction emits immediately and resets the active side.
      - Same direction with `level > active_level` emits immediately (upgrade).
      - Same direction with `level <= active_level` is suppressed.
    """
    if cooldown_bars < 1:
        raise ValueError(f'cooldown_bars must be >= 1, got {cooldown_bars!r}')
    if max_levels < 1:
        raise ValueError(f'max_levels must be >= 1, got {max_levels!r}')

    ordered = sorted(events, key=lambda e: e.time_key)
    out: list[SignalEvent] = []
    seen_tks: set[str] = set()
    prev_side: int | None = None
    prev_idx: int = -10**9
    prev_level: int = 0

    for ev in ordered:
        if isinstance(ev.side, bool) or ev.side not in (1, -1):
            raise ValueError(f'Off-contract signal side {ev.side!r} at {ev.code} {ev.time_key}; expected +1 or -1')
        if isinstance(ev.level, bool) or not isinstance(ev.level, int) or not (1 <= ev.level <= max_levels):
            raise ValueError(
                f'Off-contract signal level {ev.level!r} at {ev.code} {ev.time_key}; expected integer 1..{max_levels}'
            )
        if ev.time_key in seen_tks:
            raise ValueError(f'Duplicate signal at same decision bar {ev.code} {ev.time_key}')
        seen_tks.add(ev.time_key)

        idx = decision_time_to_idx.get(ev.time_key)
        if idx is None:
            continue
        if prev_side == ev.side and (idx - prev_idx) < cooldown_bars:
            if ev.level > prev_level:
                out.append(ev)
                prev_idx = idx
                prev_level = ev.level
            continue
        out.append(ev)
        prev_side = ev.side
        prev_idx = idx
        prev_level = ev.level
    return out


# ---------------------------------------------------------------------------
# Baseline Adapter: Current W36 `watch/mtf_radar.py` -> SignalEvent
# ---------------------------------------------------------------------------

_RADAR_REASON_CN = {
    'BASE_BREAKOUT': '缩量后放量突破',
    'PULLBACK_TURN': '回踩支撑区转折',
    'EXTENDED_WARN': '高位延伸滞涨',
    'BREAKDOWN_RISK': '破位防守预警',
}


def mtf_radar_to_signals(
    item: dict,
    profile: radar.MarketProfile,
    *,
    max_levels: int = MAX_LEVELS_SWING,
    start_date: str | None = None,
    end_date: str | None = None,
) -> list[SignalEvent]:
    """Convert current frozen `watch/mtf_radar.py` states into unified SignalEvent.

    Mapping:
      - `BASE_BREAKOUT`  -> side=+1, level=min(max_levels, 3), score=+90.0
      - `PULLBACK_TURN`  -> side=+1, level=min(max_levels, 2), score=+60.0
      - `EXTENDED_WARN`  -> side=-1, level=min(max_levels, 2), score=-60.0
      - `BREAKDOWN_RISK` -> side=-1, level=1,                   score=-30.0
    """
    code = item['code']
    input_tf = item.get('input_tf', '15m')
    raw_bars = item.get('raw_bars')
    src_tf = int(input_tf.rstrip('m')) if input_tf.endswith('m') else 1
    if raw_bars is not None and item.get('mid_bars') is None and (profile.mid_tf % src_tf == 0):
        clean_raw = wev._filter_continuous_path_bars(raw_bars, profile, src_tf)
        if profile.low_tf % src_tf == 0:
            low_bars = radar.resample_bars(clean_raw, profile.market, profile.low_tf, source_tf=src_tf)
        else:
            # Coarse fallback (e.g. CN 60m-only feed without 15m bars)
            low_bars = clean_raw
        mid_bars = radar.resample_bars(clean_raw, profile.market, profile.mid_tf, source_tf=src_tf)
        aux_bars = (
            radar.resample_bars(clean_raw, profile.market, profile.aux_mid_tf, source_tf=src_tf)
            if profile.aux_mid_tf
            else []
        )
        path_src = clean_raw
        path_tf = src_tf
    else:
        src_low = item.get('low_bars') if item.get('low_bars') is not None else (raw_bars or [])
        clean_low = wev._filter_continuous_path_bars(src_low, profile, profile.low_tf)
        clean_mid = wev._filter_continuous_path_bars(item.get('mid_bars', []), profile, profile.mid_tf)
        low_bars = radar.resample_bars(clean_low, profile.market, profile.low_tf, source_tf=profile.low_tf)
        mid_bars = radar.resample_bars(clean_mid, profile.market, profile.mid_tf, source_tf=profile.mid_tf)
        aux_bars = (
            radar.resample_bars(mid_bars, profile.market, profile.aux_mid_tf, source_tf=profile.mid_tf)
            if profile.aux_mid_tf
            else []
        )
        path_src = low_bars
        path_tf = profile.low_tf

    if not low_bars or not mid_bars:
        return []

    official_daily = [
        nb for b in item.get('daily_bars', [])
        if (nb := wev._normalize_valid_bar(b, daily=True)) is not None
    ]
    merged_daily = wev._merge_prefix_invariant_daily(official_daily, path_src, profile, path_tf)

    out: list[SignalEvent] = []
    for snap in radar.iter_replay_series(
        low_bars=low_bars,
        mid_bars=mid_bars,
        daily_bars=merged_daily,
        aux_mid_bars=aux_bars,
        profile=profile,
        code=code,
    ):
        day = snap['day']
        if start_date and day < start_date:
            continue
        if end_date and day > end_date:
            continue
        if not snap.get('alert'):
            continue
        st = snap['state']
        if st == 'BASE_BREAKOUT':
            side, lvl, sc = 1, min(max_levels, 3), 90.0
        elif st == 'PULLBACK_TURN':
            side, lvl, sc = 1, min(max_levels, 2), 60.0
        elif st == 'EXTENDED_WARN':
            side, lvl, sc = -1, min(max_levels, 2), -60.0
        elif st == 'BREAKDOWN_RISK':
            side, lvl, sc = -1, 1, -30.0
        else:
            continue
        out.append(
            SignalEvent(
                code=code,
                time_key=snap['time_key'],
                day=day,
                side=side,
                level=lvl,
                score=sc,
                reason=_RADAR_REASON_CN[st],
                archetype=st,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Econometric Primitives (Weighted Influence NW-HAC & Spearman Rank-IC)
# ---------------------------------------------------------------------------

def weighted_newey_west_clustered(
    day_to_pairs: dict[str, list[tuple[float, float]]],
    calendar_day_to_idx: dict[str, int],
    max_lag: int,
    *,
    null_mean: float = 0.0,
    zero_eps: float = ZERO_EPS_RET,
) -> tuple[float | None, float | None, float | None, bool]:
    """Day-clustered, calendar-gap Bartlett Newey-West HAC for a weighted ratio mean.

    `day_to_pairs[day]` holds `(weight, value)` observations on that active day.
    Returns `(weighted_mean, se, t_stat_vs_null, se_is_zero)`.
    """
    active: list[tuple[str, list[tuple[float, float]]]] = []
    for d, pairs in day_to_pairs.items():
        clean = [(w, v) for w, v in pairs if w > 0.0 and math.isfinite(w) and math.isfinite(v)]
        if clean:
            active.append((d, clean))
    k = len(active)
    if k == 0:
        return None, None, None, False
    if any(d not in calendar_day_to_idx for d, _ in active):
        raise ValueError('All active dates must exist in calendar_day_to_idx for HAC')

    active.sort(key=lambda item: calendar_day_to_idx[item[0]])
    positions = [calendar_day_to_idx[d] for d, _ in active]
    day_weighted_sums = [sum(w * v for w, v in pairs) for _, pairs in active]
    day_weights = [sum(w for w, _ in pairs) for _, pairs in active]
    total_w = sum(day_weights)
    if total_w <= 0.0:
        return None, None, None, False

    mu = sum(day_weighted_sums) / total_w
    if k < 2:
        return mu, None, None, False

    scores = [(sw - wt * mu) / total_w for sw, wt in zip(day_weighted_sums, day_weights)]
    lag = max(0, int(max_lag))
    quad = sum(u * u for u in scores)
    if lag > 0:
        for i in range(k):
            pi = positions[i]
            ui = scores[i]
            for j in range(i + 1, k):
                gap = positions[j] - pi
                if gap > lag:
                    break
                kern = 1.0 - (gap / (lag + 1.0))
                quad += 2.0 * kern * ui * scores[j]

    scale_ref = max(
        [1.0, abs(mu)]
        + [abs(v) for _, clean in active for _, v in clean]
    )
    if quad <= 1e-30:
        return mu, 0.0, None, True
    se = math.sqrt((k / (k - 1.0)) * quad)
    if se <= 0.0 or not math.isfinite(se) or se <= 1e-11 * scale_ref:
        return mu, 0.0, None, True
    if abs(mu - null_mean) <= zero_eps:
        return mu, se, 0.0, False
    t_stat = (mu - null_mean) / se
    if not math.isfinite(t_stat):
        return mu, se, None, False
    return mu, se, t_stat, False


def _average_ranks(vals: list[float]) -> list[float]:
    n = len(vals)
    order = sorted(range(n), key=lambda i: vals[i])
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i + 1
        while j < n and vals[order[j]] == vals[order[i]]:
            j += 1
        avg_r = 0.5 * (i + j - 1) + 1.0
        for idx in order[i:j]:
            ranks[idx] = avg_r
        i = j
    return ranks


def spearman_rank_ic(xs: list[float], ys: list[float]) -> float | None:
    """Exact tie-averaged Spearman rank correlation coefficient."""
    if len(xs) != len(ys) or len(xs) < 3:
        return None
    rx = _average_ranks(xs)
    ry = _average_ranks(ys)
    n = len(xs)
    mx = (n + 1.0) / 2.0
    my = mx
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    denx = sum((a - mx) ** 2 for a in rx)
    deny = sum((b - my) ** 2 for b in ry)
    den = math.sqrt(denx * deny)
    if den <= 1e-18:
        return None
    return num / den


# ---------------------------------------------------------------------------
# Helper: Scheduled Pool Slots & Path Validation
# ---------------------------------------------------------------------------

def _tf_to_int(tf: str) -> int:
    s = tf.strip().lower()
    if s.endswith('m') and s[:-1].isdigit():
        val = int(s[:-1])
        if val in (1, 5, 15, 30, 60):
            return val
    raise ValueError(f'Unsupported timeframe: {tf!r}')


def _scheduled_signal_pool_slots(
    path_bars: list[Bar],
    session_cal: wev.SessionCalendar,
    path_tf: int,
    decision_tf: int,
    input_tf: str,
) -> list[tuple[int, str]]:
    """Enumerate scheduled entry bar indices `(p_idx, signal_day)` matching signal entry slots."""
    out: list[tuple[int, str]] = []
    seen_p_idx: set[int] = set()
    step = ENTRY_LATENCY_1M_BARS if input_tf == '1m' else 1
    for idx, b in enumerate(path_bars):
        if b.day not in session_cal.day_to_idx:
            continue
        m = radar._parse_intraday_minute(b.time_key)
        if m is None:
            continue
        dec_mins = set(session_cal.scheduled_minutes(b.day, decision_tf, source_tf=path_tf))
        sched_path = session_cal.scheduled_minutes(b.day, path_tf, source_tf=path_tf)
        path_slots = session_cal.minute_to_slot(b.day, path_tf, source_tf=path_tf)
        p_slot = path_slots.get(m)
        if p_slot is None:
            continue
        if p_slot >= step and sched_path[p_slot - step] in dec_mins:
            if idx not in seen_p_idx:
                seen_p_idx.add(idx)
                out.append((idx, b.day))
            continue
        if p_slot == 0:
            prev_day = session_cal.target_day(b.day, -1)
            if prev_day is not None and idx not in seen_p_idx:
                seen_p_idx.add(idx)
                out.append((idx, prev_day))
    return out


# ---------------------------------------------------------------------------
# Per-Symbol Replay & Outcome Attachment
# ---------------------------------------------------------------------------

def _prepare_symbol_path(
    item: dict,
    profile: radar.MarketProfile,
    input_tf: str,
    decision_tf: int,
    session_cal: wev.SessionCalendar | None,
):
    src_tf_int = _tf_to_int(input_tf)
    if item.get('input_tf') is not None and _tf_to_int(str(item['input_tf'])) != src_tf_int:
        raise ValueError(
            f"Item {item.get('code')} declares input_tf={item['input_tf']!r}, expected {input_tf!r}"
        )
    raw_bars = item.get('raw_bars')
    path_source = raw_bars if raw_bars is not None else item.get('path_bars')
    if path_source is None:
        if item.get('low_bars') is not None:
            if src_tf_int != profile.low_tf:
                raise ValueError(
                    f"Cannot fall back to low_bars ({profile.low_tf}m) when input_tf={input_tf}; supply raw_bars or path_bars"
                )
            path_source = item['low_bars']
        else:
            path_source = []

    clean_path = wev._filter_continuous_path_bars(path_source, profile, src_tf_int, session_cal=session_cal)
    if item.get('decision_bars') is not None:
        dec_bars = wev._filter_continuous_path_bars(item['decision_bars'], profile, decision_tf, session_cal=session_cal)
    elif src_tf_int == decision_tf:
        dec_bars = clean_path
    elif src_tf_int < decision_tf and (decision_tf % src_tf_int == 0):
        dec_bars = radar.resample_bars(clean_path, profile.market, decision_tf, source_tf=src_tf_int)
    else:
        raise ValueError(f'Cannot derive decision_tf={decision_tf}m from input_tf={input_tf}')

    official_daily = [
        nb for b in item.get('daily_bars', [])
        if (nb := wev._normalize_valid_bar(b, daily=True)) is not None
        and (
            (nb.day in session_cal.day_to_idx)
            if (session_cal is not None and session_cal.explicit_schedule)
            else (date.fromisoformat(nb.day).weekday() < 5)
        )
    ]
    return clean_path, src_tf_int, dec_bars, official_daily


def _compute_symbol_horizon_slot_rets(
    *,
    item: dict,
    horizon: str,
    profile: radar.MarketProfile,
    input_tf: str,
    decision_tf: int,
    start_date: str | None,
    end_date: str | None,
    session_cal: wev.SessionCalendar,
) -> dict[tuple[str, str], float]:
    """Compute `(entry_time_key, target_day) -> ret` for one symbol on `horizon` only."""
    path_bars, path_tf, _dec_bars, official_daily = _prepare_symbol_path(
        item, profile, input_tf, decision_tf, session_cal
    )
    day_close_map, complete_path_days = wev._build_symbol_day_closes(
        path_bars, official_daily, session_cal, path_tf
    )
    path_day_end: dict[str, int] = {}
    for i, b in enumerate(path_bars):
        path_day_end[b.day] = i
    entered_at_open = (input_tf != '1m')
    slots: dict[tuple[str, str], float] = {}
    off_map = {'ret_1d': 1, 'ret_3d': 3, 'ret_5d': 5}
    for p_idx, sig_day in _scheduled_signal_pool_slots(
        path_bars, session_cal, path_tf, decision_tf, input_tf
    ):
        if not wev._in_window(sig_day, start_date, end_date):
            continue
        eb = path_bars[p_idx]
        e_day = eb.day
        e_px = eb.open if entered_at_open else eb.close
        if e_px <= 0:
            continue
        if horizon == 'ret_close':
            e_day_end = path_day_end.get(e_day)
            if e_day in complete_path_days and e_day_end is not None:
                scan_0 = p_idx if entered_at_open else p_idx + 1
                if scan_0 <= e_day_end:
                    slots[(eb.time_key, e_day)] = path_bars[e_day_end].close / e_px - 1.0
        else:
            rk, td = wev._advance_calendar_return(e_day, off_map[horizon], e_px, session_cal, day_close_map)
            if rk is not None and td is not None:
                slots[(eb.time_key, td)] = rk
    return slots


def _score_symbol_signals(
    *,
    item: dict,
    signals: list[SignalEvent],
    profile: radar.MarketProfile,
    input_tf: str,
    decision_tf: int,
    max_levels: int,
    cooldown_bars: int,
    start_date: str | None,
    end_date: str | None,
    index_bench: wev.IndexBenchmark | None,
    session_cal: wev.SessionCalendar,
    universe_accum: wev.UniverseAccumulators | None,
) -> dict:
    code = wev._canonical_for_market(item['code'], profile.market)
    path_bars, path_tf, dec_bars, official_daily = _prepare_symbol_path(
        item, profile, input_tf, decision_tf, session_cal
    )
    day_close_map, complete_path_days = wev._build_symbol_day_closes(
        path_bars, official_daily, session_cal, path_tf
    )
    path_time_to_idx = {b.time_key: i for i, b in enumerate(path_bars)}
    path_day_end: dict[str, int] = {}
    for i, b in enumerate(path_bars):
        path_day_end[b.day] = i
    dec_time_to_bar = {b.time_key: b for b in dec_bars}
    dec_time_to_idx = {b.time_key: i for i, b in enumerate(dec_bars)}

    def _in_eval_day(d: str) -> bool:
        if not wev._in_window(d, start_date, end_date):
            return False
        if session_cal.explicit_schedule:
            return d in session_cal.day_to_idx
        return date.fromisoformat(d).weekday() < 5

    eval_days = sorted({b.day for b in dec_bars if _in_eval_day(b.day)})
    entered_at_open = (input_tf != '1m')

    if universe_accum is not None:
        for p_idx, sig_day in _scheduled_signal_pool_slots(
            path_bars, session_cal, path_tf, decision_tf, input_tf
        ):
            if not wev._in_window(sig_day, start_date, end_date):
                continue
            eb = path_bars[p_idx]
            e_day = eb.day
            e_px = eb.open if entered_at_open else eb.close
            if e_px <= 0:
                continue
            e_day_end = path_day_end.get(e_day)
            if e_day in complete_path_days and e_day_end is not None:
                scan_0 = p_idx if entered_at_open else p_idx + 1
                if scan_0 <= e_day_end:
                    rc = path_bars[e_day_end].close / e_px - 1.0
                    universe_accum.add_point(code, 'ret_close', eb.time_key, e_day, e_day, rc)
            for h_name, off in (('ret_1d', 1), ('ret_3d', 3), ('ret_5d', 5)):
                rk, td = wev._advance_calendar_return(e_day, off, e_px, session_cal, day_close_map)
                if rk is not None and td is not None:
                    universe_accum.add_point(code, h_name, eb.time_key, td, e_day, rk)

    # Deduplicate over ALL decision bars (including warmup) BEFORE filtering to evaluation window!
    deduped_all = deduplicate_signals(
        [s for s in signals if s.time_key in dec_time_to_idx],
        dec_time_to_idx,
        cooldown_bars=cooldown_bars,
        max_levels=max_levels,
    )
    deduped = [s for s in deduped_all if _in_eval_day(s.day)]

    scored: list[ScoredSignal] = []
    for ev in deduped:
        sig_bar = dec_time_to_bar.get(ev.time_key)
        if sig_bar is None:
            continue
        res = wev._resolve_honest_entry(
            sig_bar, path_bars, path_time_to_idx, session_cal,
            path_tf=path_tf, input_tf=input_tf,
        )
        if res is None:
            scored.append(
                ScoredSignal(
                    code=code, sig_day=ev.day, sig_time_key=ev.time_key,
                    side=ev.side, level=ev.level, score=ev.score, reason=ev.reason,
                    archetype=ev.archetype,
                    entry_day=None, entry_time_key=None, entry_px=None, has_entry=False,
                    ret_close=None, ret_1d=None, ret_3d=None, ret_5d=None,
                    target_day_1d=None, target_day_3d=None, target_day_5d=None,
                    idx_ret_close=None, idx_ret_1d=None, idx_ret_3d=None, idx_ret_5d=None,
                )
            )
            continue

        p_idx, e_bar, e_day, e_px, at_open = res
        e_day_end = path_day_end.get(e_day)

        # `ret_close`: same-day intraday entries with >= MIN_TO_CLOSE_BARS decision bars left
        r_close = None
        if e_day == ev.day and e_day in session_cal.day_to_idx and e_day in complete_path_days and e_day_end is not None:
            sched_dec = session_cal.scheduled_minutes(e_day, decision_tf, source_tf=path_tf)
            dec_slot_map = session_cal.minute_to_slot(e_day, decision_tf, source_tf=path_tf)
            sig_min = radar._parse_intraday_minute(ev.time_key)
            sig_dec_slot = dec_slot_map.get(sig_min) if sig_min is not None else None
            if sig_dec_slot is not None:
                bars_left = len(sched_dec) - (sig_dec_slot + 1)
                if bars_left >= MIN_TO_CLOSE_BARS:
                    scan_0 = p_idx if at_open else p_idx + 1
                    if scan_0 <= e_day_end:
                        r_close = path_bars[e_day_end].close / e_px - 1.0

        r_1d, td_1d = wev._advance_calendar_return(e_day, 1, e_px, session_cal, day_close_map)
        r_3d, td_3d = wev._advance_calendar_return(e_day, 3, e_px, session_cal, day_close_map)
        r_5d, td_5d = wev._advance_calendar_return(e_day, 5, e_px, session_cal, day_close_map)

        ir_c = ir_1 = ir_3 = ir_5 = None
        if index_bench is not None:
            ir_c, ir_1, ir_3, ir_5 = index_bench.forward_returns(
                e_bar.time_key, e_day, at_open, session_cal
            )

        scored.append(
            ScoredSignal(
                code=code, sig_day=ev.day, sig_time_key=ev.time_key,
                side=ev.side, level=ev.level, score=ev.score, reason=ev.reason,
                archetype=ev.archetype,
                entry_day=e_day, entry_time_key=e_bar.time_key, entry_px=e_px, has_entry=True,
                ret_close=r_close, ret_1d=r_1d, ret_3d=r_3d, ret_5d=r_5d,
                target_day_1d=td_1d, target_day_3d=td_3d, target_day_5d=td_5d,
                idx_ret_close=ir_c, idx_ret_1d=ir_1, idx_ret_3d=ir_3, idx_ret_5d=ir_5,
            )
        )

    return {
        'code': code,
        'stock_days': len(eval_days),
        'eval_days': eval_days,
        'scored': scored,
    }


# ---------------------------------------------------------------------------
# S-G1 End-to-End Prefix Causality Audit
# ---------------------------------------------------------------------------

def _truncate_item(item: dict, cut_ts: str) -> dict:
    cut_day = cut_ts[:10]
    out = dict(item)
    # Strip precomputed signal & feature caches so S-G1 strictly validates live causal recomputation
    out.pop('signals', None)
    out.pop('_dec_bars', None)
    out.pop('_feat_rows', None)
    out.pop('_d_biases', None)
    out.pop('_feat_decision_tf', None)
    for k in (
        'raw_bars', 'path_bars', 'low_bars', 'mid_bars', 'decision_bars',
        'index_intraday_bars', 'aux_index_intraday_bars',
    ):
        if item.get(k) is not None:
            out[k] = [b for b in item[k] if b.time_key <= cut_ts]
    for dk in ('daily_bars', 'index_daily_bars'):
        if item.get(dk) is not None:
            out[dk] = [b for b in item[dk] if b.day < cut_day]
    if item.get('option_events') is not None:
        out['option_events'] = [ev for ev in item['option_events'] if str(ev.get('fill_time', '')) <= cut_ts]
    if item.get('daily_features') is not None:
        dfeat = item['daily_features']
        out['daily_features'] = {d: v for d, v in dfeat.items() if d < cut_day}
    for mk in ('tpb_map', 'pool_stats'):
        if item.get(mk) is not None:
            out[mk] = {k: v for k, v in item[mk].items() if k <= cut_ts}
    if item.get('index_bench') is not None and hasattr(item['index_bench'], 'truncate_to'):
        out['index_bench'] = item['index_bench'].truncate_to(cut_ts)
    if item.get('session_cal') is not None and hasattr(item['session_cal'], 'truncate_to'):
        out['session_cal'] = item['session_cal'].truncate_to(cut_day)
    return out


def audit_signal_causality(
    *,
    item: dict,
    full_scored: list[ScoredSignal],
    signal_fn: Callable[[dict], list[SignalEvent]],
    profile: radar.MarketProfile,
    input_tf: str,
    decision_tf: int,
    max_levels: int,
    cooldown_bars: int,
    start_date: str | None,
    end_date: str | None,
    session_cal: wev.SessionCalendar,
    index_bench: wev.IndexBenchmark | None,
) -> tuple[str, int, int]:
    """Verify prefix invariance of signals + deduplication + fill price at checkpoints."""
    path_bars, path_tf, dec_bars, _ = _prepare_symbol_path(
        item, profile, input_tf, decision_tf, session_cal
    )
    if not dec_bars:
        return 'EMPTY', 0, 0

    dec_in_win = [b for b in dec_bars if wev._in_window(b.day, start_date, end_date)]
    if not dec_in_win:
        return 'EMPTY', 0, 0

    cuts: list[str] = []
    if full_scored:
        cuts.append(full_scored[0].sig_time_key)
        mid_sig = full_scored[len(full_scored) // 2]
        cuts.append(mid_sig.sig_time_key)
        cuts.append(full_scored[-1].sig_time_key)
        filled = [s for s in full_scored if s.has_entry and s.entry_time_key]
        if filled:
            cuts.append(filled[0].entry_time_key)
            cuts.append(filled[-1].entry_time_key)
            for s in filled:
                if s.entry_day and s.entry_day != s.sig_day and wev._has_missing_weekday(s.sig_day, s.entry_day):
                    cuts.append(s.entry_time_key)
                    break
    else:
        cuts.append(dec_in_win[len(dec_in_win) // 2].time_key)
        cuts.append(dec_in_win[-1].time_key)

    verified = 0
    compared = 0
    seen_cuts: set[str] = set()
    for cut_ts in cuts:
        if not cut_ts or cut_ts in seen_cuts:
            continue
        seen_cuts.add(cut_ts)
        cut_day = cut_ts[:10]
        trunc_cal = session_cal.truncate_to(cut_day)
        trunc_idx = index_bench.truncate_to(cut_ts) if index_bench is not None else None
        trunc_item = _truncate_item(item, cut_ts)
        trunc_item['session_cal'] = trunc_cal
        trunc_item['index_bench'] = trunc_idx
        trunc_item.setdefault('input_tf', input_tf)

        pref_raw = signal_fn(trunc_item)
        pref_res = _score_symbol_signals(
            item=trunc_item,
            signals=pref_raw,
            profile=profile,
            input_tf=input_tf,
            decision_tf=decision_tf,
            max_levels=max_levels,
            cooldown_bars=cooldown_bars,
            start_date=start_date,
            end_date=end_date,
            index_bench=trunc_idx,
            session_cal=trunc_cal,
            universe_accum=None,
        )
        pref_sigs = pref_res['scored']
        exp_sigs = [s for s in full_scored if s.sig_time_key <= cut_ts]

        if len(pref_sigs) != len(exp_sigs):
            return 'FAIL', verified, compared
        for ps, es in zip(pref_sigs, exp_sigs):
            if (
                ps.sig_time_key != es.sig_time_key
                or ps.side != es.side
                or ps.level != es.level
                or abs(ps.score - es.score) > 1e-10
            ):
                return 'FAIL', verified, compared
            if es.has_entry and es.entry_time_key and es.entry_time_key <= cut_ts:
                if not ps.has_entry or ps.entry_time_key != es.entry_time_key or ps.entry_px != es.entry_px:
                    return 'FAIL', verified, compared
            compared += 1
        verified += 1

    if verified > 0 and compared > 0:
        return 'PASS', verified, compared
    return 'EMPTY', verified, 0


# ---------------------------------------------------------------------------
# Summary Metrics & Gate Evaluation
# ---------------------------------------------------------------------------

def _signal_target_day(ev: ScoredSignal, horizon: str) -> str | None:
    if horizon == 'ret_close':
        return ev.entry_day
    if horizon == 'ret_1d':
        return ev.target_day_1d
    if horizon == 'ret_3d':
        return ev.target_day_3d
    if horizon == 'ret_5d':
        return ev.target_day_5d
    return None


def _signal_benchmark_return(
    ev: ScoredSignal,
    horizon: str,
    accum: wev.UniverseAccumulators | None,
    *,
    exclude_code: str | None = None,
    excluded_slot_rets: dict[tuple[str, str], float] | None = None,
) -> tuple[float | None, str | None]:
    r = getattr(ev, horizon)
    if r is None:
        return None, None
    t_day = _signal_target_day(ev, horizon)
    if accum is not None and ev.entry_time_key and t_day:
        if exclude_code is None:
            p_mean = accum.leave_one_out_pool_mean(horizon, ev.entry_time_key, t_day, r)
            if p_mean is not None:
                return p_mean, 'cross_section_pool'
        else:
            acc = accum.pool_ts[horizon].get((ev.entry_time_key, t_day))
            if acc is not None:
                r_ex = (excluded_slot_rets or {}).get((ev.entry_time_key, t_day))
                eff_cnt = acc[1] - (1 if r_ex is not None else 0)
                if eff_cnt >= 2:
                    if acc[4] is not None and r == acc[4] and (r_ex is None or r_ex == acc[4]):
                        return acc[4], 'cross_section_pool'
                    return (((acc[0] + acc[3]) - (r_ex or 0.0)) - r) / (eff_cnt - 1), 'cross_section_pool'
    i_ret = getattr(ev, f'idx_{horizon}', None)
    if i_ret is not None:
        return i_ret, 'market_index'
    return None, None


def _hit_indicator(signed_excess_bp: float) -> float:
    if signed_excess_bp > ZERO_EPS_BP:
        return 1.0
    if signed_excess_bp < -ZERO_EPS_BP:
        return 0.0
    return 0.5


def _extract_horizon_obs(
    scored: list[ScoredSignal],
    horizon: str,
    total_cost_bp: float,
    accum: wev.UniverseAccumulators | None,
    *,
    exclude_code: str | None = None,
    excluded_slot_rets: dict[tuple[str, str], float] | None = None,
) -> list[dict]:
    out: list[dict] = []
    for s in scored:
        if exclude_code is not None and s.code == exclude_code:
            continue
        raw_r = getattr(s, horizon)
        if raw_r is None:
            continue
        b_ret, b_src = _signal_benchmark_return(
            s, horizon, accum,
            exclude_code=exclude_code, excluded_slot_rets=excluded_slot_rets,
        )
        if b_ret is None or b_src is None:
            continue
        excess_ret = raw_r - b_ret
        signed_ex_bp = s.side * excess_ret * 1e4
        signed_net_bp = signed_ex_bp - total_cost_bp
        signed_raw_bp = s.side * raw_r * 1e4
        day_key = s.entry_day or s.sig_day
        out.append({
            'code': s.code,
            'day': day_key,
            'sig_day': s.sig_day,
            'side': s.side,
            'level': s.level,
            'weight': float(s.level),
            'score': s.score,
            'entry_tk': s.entry_time_key,
            'target_day': _signal_target_day(s, horizon),
            'bench_src': b_src,
            'excess_ret': excess_ret,
            'signed_excess_bp': signed_ex_bp,
            'signed_net_excess_bp': signed_net_bp,
            'hit': _hit_indicator(signed_ex_bp),
            'raw_hit': 1.0 if signed_raw_bp > ZERO_EPS_BP else 0.0,
            'net_hit': 1.0 if signed_net_bp > ZERO_EPS_BP else 0.0,
        })
    return out


def _summarize_obs_subset(
    obs: list[dict],
    cal_to_idx: dict[str, int],
    nw_lag: int,
) -> dict:
    n = len(obs)
    if n == 0:
        return {
            'n': 0, 'days': 0,
            'acc_raw': None, '_raw_acc_raw': None,
            'acc_weighted': None, '_raw_acc_weighted': None,
            'acc_nw_t': None, '_raw_acc_nw_t': None, '_raw_acc_se_zero': False,
            'raw_dir_acc': None, 'net_cost_acc': None,
            'weight_lift': None, '_raw_weight_lift': None,
            'net_excess_bp_raw': None, '_raw_net_excess_bp_raw': None,
            'net_excess_bp_weighted': None, '_raw_net_excess_bp_weighted': None,
            'net_excess_nw_t': None, '_raw_net_excess_nw_t': None, '_raw_net_se_zero': False,
        }

    acc_day_raw: dict[str, list[tuple[float, float]]] = defaultdict(list)
    acc_day_w: dict[str, list[tuple[float, float]]] = defaultdict(list)
    bp_day_raw: dict[str, list[tuple[float, float]]] = defaultdict(list)
    bp_day_w: dict[str, list[tuple[float, float]]] = defaultdict(list)

    for o in obs:
        d = o['day']
        w = o['weight']
        acc_day_raw[d].append((1.0, o['hit']))
        acc_day_w[d].append((w, o['hit']))
        bp_day_raw[d].append((1.0, o['signed_net_excess_bp']))
        bp_day_w[d].append((w, o['signed_net_excess_bp']))

    acc_raw, _, _, _ = weighted_newey_west_clustered(
        acc_day_raw, cal_to_idx, nw_lag, null_mean=0.5, zero_eps=ZERO_EPS_ACC
    )
    acc_w, _, acc_t, acc_se_zero = weighted_newey_west_clustered(
        acc_day_w, cal_to_idx, nw_lag, null_mean=0.5, zero_eps=ZERO_EPS_ACC
    )
    bp_raw, _, _, _ = weighted_newey_west_clustered(
        bp_day_raw, cal_to_idx, nw_lag, null_mean=0.0, zero_eps=ZERO_EPS_BP
    )
    bp_w, _, bp_t, bp_se_zero = weighted_newey_west_clustered(
        bp_day_w, cal_to_idx, nw_lag, null_mean=0.0, zero_eps=ZERO_EPS_BP
    )

    lift = (acc_w - acc_raw) if (acc_w is not None and acc_raw is not None) else None
    raw_dir_acc = sum(o['raw_hit'] for o in obs) / n
    net_cost_acc = sum(o['net_hit'] for o in obs) / n

    return {
        'n': n,
        'days': len(acc_day_w),
        'acc_raw': round(acc_raw, 4) if acc_raw is not None else None,
        '_raw_acc_raw': acc_raw,
        'acc_weighted': round(acc_w, 4) if acc_w is not None else None,
        '_raw_acc_weighted': acc_w,
        'acc_nw_t': round(acc_t, 3) if acc_t is not None else None,
        '_raw_acc_nw_t': acc_t,
        '_raw_acc_se_zero': acc_se_zero,
        'raw_dir_acc': round(raw_dir_acc, 4),
        'net_cost_acc': round(net_cost_acc, 4),
        'weight_lift': round(lift, 4) if lift is not None else None,
        '_raw_weight_lift': lift,
        'net_excess_bp_raw': round(bp_raw, 2) if bp_raw is not None else None,
        '_raw_net_excess_bp_raw': bp_raw,
        'net_excess_bp_weighted': round(bp_w, 2) if bp_w is not None else None,
        '_raw_net_excess_bp_weighted': bp_w,
        'net_excess_nw_t': round(bp_t, 3) if bp_t is not None else None,
        '_raw_net_excess_nw_t': bp_t,
        '_raw_net_se_zero': bp_se_zero,
    }


def _summarize_horizon(
    scored: list[ScoredSignal],
    horizon: str,
    total_cost_bp: float,
    accum: wev.UniverseAccumulators | None,
    cal_to_idx: dict[str, int],
    max_levels: int,
) -> tuple[dict, list[dict]]:
    obs = _extract_horizon_obs(scored, horizon, total_cost_bp, accum)
    lag = NW_LAGS_BY_HORIZON[horizon]
    overall = _summarize_obs_subset(obs, cal_to_idx, lag)

    ic_dir = spearman_rank_ic([o['score'] for o in obs], [o['excess_ret'] for o in obs])
    ic_str = spearman_rank_ic([abs(o['score']) for o in obs], [o['signed_excess_bp'] for o in obs])

    by_side = {
        'LONG': _summarize_obs_subset([o for o in obs if o['side'] == 1], cal_to_idx, lag),
        'SHORT': _summarize_obs_subset([o for o in obs if o['side'] == -1], cal_to_idx, lag),
    }
    by_level = {
        f'L{lv}': _summarize_obs_subset([o for o in obs if o['level'] == lv], cal_to_idx, lag)
        for lv in range(1, max_levels + 1)
    }

    bsrcs = {o['bench_src'] for o in obs}
    summary = dict(overall)
    summary['primary_benchmark'] = (
        sorted(bsrcs)[0] if len(bsrcs) == 1 else ('+'.join(sorted(bsrcs)) if bsrcs else None)
    )
    summary['rank_ic_directional'] = round(ic_dir, 4) if ic_dir is not None else None
    summary['rank_ic_strength'] = round(ic_str, 4) if ic_str is not None else None
    summary['by_side'] = by_side
    summary['by_level'] = by_level
    return summary, obs


def _used_sync_symbols(obs: list[dict], horizon: str, accum: wev.UniverseAccumulators | None) -> set[str]:
    used_mask = 0
    used_syms: set[str] = set()
    for o in obs:
        used_syms.add(o['code'])
        if o['bench_src'] == 'cross_section_pool' and accum is not None:
            if o['entry_tk'] and o['target_day']:
                used_mask |= accum.slot_symbol_mask(horizon, o['entry_tk'], o['target_day'])
    if accum is not None and used_mask:
        used_syms.update(accum.decode_symbol_mask(used_mask))
    return used_syms


def _evaluate_signal_gates(
    *,
    primary_horizon: str,
    all_scored: list[ScoredSignal],
    total_cost_bp: float,
    horizon_summaries: dict[str, dict],
    horizon_obs: dict[str, list[dict]],
    max_levels: int,
    events_per_stock_day: float | None,
    eval_days: list[str],
    cal_to_idx: dict[str, int],
    accum: wev.UniverseAccumulators | None,
    best_slot_rets_fn: Callable[[str], dict[tuple[str, str], float]],
    causality_status: str,
    causality_detail: str,
    is_oos: bool,
    is_discounted_cost: bool,
) -> tuple[dict, str, dict]:
    """Evaluate S-G1 .. S-G6 gates using unrounded floats and determine verdict."""
    gates: dict[str, dict] = {
        'S-G1_causality': {'status': causality_status, 'detail': causality_detail}
    }
    prim = horizon_summaries[primary_horizon]
    obs = horizon_obs[primary_horizon]
    lag = NW_LAGS_BY_HORIZON[primary_horizon]

    # S-G2: Weighted accuracy edge (requires finite t-statistic)
    if prim['n'] == 0 or prim['_raw_acc_weighted'] is None:
        gates['S-G2_weighted_accuracy'] = {'status': 'INSUFFICIENT', 'detail': '0 scored signals on primary horizon'}
    elif prim['days'] < 2 or prim['_raw_acc_nw_t'] is None or not math.isfinite(prim['_raw_acc_nw_t']):
        gates['S-G2_weighted_accuracy'] = {
            'status': 'INSUFFICIENT' if prim['days'] < 2 else 'FAIL',
            'detail': f"active_days={prim['days']}, acc_nw_t={prim['acc_nw_t']}",
        }
    else:
        aw = prim['_raw_acc_weighted']
        ar = prim['_raw_acc_raw']
        at = prim['_raw_acc_nw_t']
        ok2 = (
            aw > GATE_MIN_ACC_WEIGHTED + ZERO_EPS_ACC
            and ar >= GATE_MIN_ACC_RAW - ZERO_EPS_ACC
            and at >= GATE_MIN_ACC_NW_T
        )
        gates['S-G2_weighted_accuracy'] = {
            'status': 'PASS' if ok2 else 'FAIL',
            'detail': f"acc_w={prim['acc_weighted']} (NW-t={prim['acc_nw_t']}), acc_raw={prim['acc_raw']}",
        }

    # S-G3: Level grading monotonicity (all 1..max_levels must be populated)
    lv_blocks = [prim['by_level'][f'L{lv}'] for lv in range(1, max_levels + 1)]
    pop_lvs = [(lv, blk) for lv, blk in enumerate(lv_blocks, start=1) if blk['n'] > 0 and blk['_raw_acc_raw'] is not None]
    top_blk = lv_blocks[-1]
    bot_blk = lv_blocks[0]
    recommend_contract: int | None = None
    if len(pop_lvs) < max_levels or top_blk['n'] == 0 or bot_blk['n'] == 0:
        gates['S-G3_level_monotonicity'] = {
            'status': 'FAIL' if prim['n'] >= MIN_VALID_SIGNALS else 'INSUFFICIENT',
            'detail': f'populated_levels={[lv for lv, _ in pop_lvs]} (need all {max_levels} levels populated)',
            'recommend_contract_levels': max(2, max_levels - 1) if max_levels > 2 else None,
        }
    else:
        lift = prim['_raw_weight_lift']
        inv_fail = False
        max_drop = 0.0
        for (la, ba), (lb, bb) in zip(pop_lvs, pop_lvs[1:]):
            drop = ba['_raw_acc_raw'] - bb['_raw_acc_raw']
            if drop > max_drop:
                max_drop = drop
            if drop > GATE_MAX_LEVEL_INVERSION + ZERO_EPS_ACC:
                inv_fail = True
        top_acc = top_blk['_raw_acc_raw']
        bot_acc = bot_blk['_raw_acc_raw']
        ok3 = (
            lift is not None
            and lift > GATE_MIN_WEIGHT_LIFT + ZERO_EPS_ACC
            and top_acc > bot_acc + ZERO_EPS_ACC
            and top_acc >= GATE_MIN_TOP_LEVEL_ACC - ZERO_EPS_ACC
            and not inv_fail
        )
        if not ok3 and max_levels > 2 and (inv_fail or top_blk['n'] < MIN_TOP_LEVEL_SIGNALS):
            recommend_contract = max(2, max_levels - 1)
        lv_str = ', '.join(f"L{lv}:{blk['acc_raw']}(n={blk['n']})" for lv, blk in pop_lvs)
        gates['S-G3_level_monotonicity'] = {
            'status': 'PASS' if ok3 else 'FAIL',
            'detail': f"lift={prim['weight_lift']}, levels=[{lv_str}], max_adj_drop={max_drop:.4f}",
            'recommend_contract_levels': recommend_contract,
        }

    # S-G4: Weighted net excess after cost (requires finite t-statistic)
    if prim['n'] == 0 or prim['_raw_net_excess_bp_weighted'] is None or top_blk['_raw_net_excess_bp_raw'] is None:
        gates['S-G4_net_excess'] = {'status': 'INSUFFICIENT', 'detail': 'Missing primary or top-level excess'}
    elif prim['days'] < 2 or prim['_raw_net_excess_nw_t'] is None or not math.isfinite(prim['_raw_net_excess_nw_t']):
        gates['S-G4_net_excess'] = {
            'status': 'INSUFFICIENT' if prim['days'] < 2 else 'FAIL',
            'detail': f"active_days={prim['days']}, net_excess_nw_t={prim['net_excess_nw_t']}",
        }
    else:
        bp_w = prim['_raw_net_excess_bp_weighted']
        bp_t = prim['_raw_net_excess_nw_t']
        top_bp = top_blk['_raw_net_excess_bp_raw']
        ok4 = (
            bp_w > GATE_MIN_NET_EXCESS_BP + ZERO_EPS_BP
            and top_bp > ZERO_EPS_BP
            and bp_t >= GATE_MIN_EXCESS_NW_T
        )
        gates['S-G4_net_excess'] = {
            'status': 'PASS' if ok4 else 'FAIL',
            'detail': f"net_excess_w={prim['net_excess_bp_weighted']}bp (NW-t={prim['net_excess_nw_t']}), L{max_levels}={top_blk['net_excess_bp_raw']}bp",
        }

    # S-G5: Coverage & sample sufficiency (strictly uses primary horizon scored days `prim['days']`)
    sync_syms = _used_sync_symbols(obs, primary_horizon, accum)
    scored_active_days = prim['days']
    freq_ok = (
        events_per_stock_day is not None
        and MIN_EVENTS_PER_STOCK_DAY <= events_per_stock_day <= MAX_EVENTS_PER_STOCK_DAY
    )
    suf_ok = (
        prim['n'] >= MIN_VALID_SIGNALS
        and top_blk['n'] >= MIN_TOP_LEVEL_SIGNALS
        and scored_active_days >= MIN_ACTIVE_DAYS
        and len(sync_syms) >= MIN_SYNC_SYMBOLS
    )
    if freq_ok and suf_ok:
        g5_st = 'PASS'
    elif events_per_stock_day is not None and not freq_ok:
        g5_st = 'FAIL'
    else:
        g5_st = 'INSUFFICIENT'
    gates['S-G5_sufficiency'] = {
        'status': g5_st,
        'detail': (
            f"rate={events_per_stock_day}/sd (req [{MIN_EVENTS_PER_STOCK_DAY}, {MAX_EVENTS_PER_STOCK_DAY}]), "
            f"n={prim['n']} (req>={MIN_VALID_SIGNALS}), L{max_levels}_n={top_blk['n']} (req>={MIN_TOP_LEVEL_SIGNALS}), "
            f"active_days={scored_active_days} (req>={MIN_ACTIVE_DAYS}), sync_syms={len(sync_syms)} (req>={MIN_SYNC_SYMBOLS})"
        ),
        'sync_symbols': len(sync_syms),
    }

    # S-G6: Split-half (by sig_day) & Leave-best-symbol-out (with peer benchmark recomputed on demand!)
    robustness: dict = {'locked_horizon': primary_horizon}
    if len(eval_days) < 2 or not obs:
        robustness['split_half'] = {'status': 'INSUFFICIENT'}
        robustness['leave_best_symbol_out'] = {'status': 'INSUFFICIENT'}
        gates['S-G6_robustness'] = {'status': 'INSUFFICIENT', 'detail': 'Insufficient days or signals'}
    else:
        mid = len(eval_days) // 2
        h1_days = set(eval_days[:mid])
        h2_days = set(eval_days[mid:])
        obs_h1 = [o for o in obs if o['sig_day'] in h1_days]
        obs_h2 = [o for o in obs if o['sig_day'] in h2_days]
        s_h1 = _summarize_obs_subset(obs_h1, cal_to_idx, lag)
        s_h2 = _summarize_obs_subset(obs_h2, cal_to_idx, lag)

        sym_contrib: dict[str, float] = defaultdict(float)
        for o in obs:
            sym_contrib[o['code']] += o['weight'] * o['signed_net_excess_bp']
        if len(sym_contrib) < 2:
            best_sym = None
            s_lb = _summarize_obs_subset([], cal_to_idx, lag)
        else:
            best_sym = max(sym_contrib, key=lambda c: sym_contrib[c])
            obs_lb = _extract_horizon_obs(
                all_scored, primary_horizon, total_cost_bp, accum,
                exclude_code=best_sym,
                excluded_slot_rets=best_slot_rets_fn(best_sym),
            )
            s_lb = _summarize_obs_subset(obs_lb, cal_to_idx, lag)

        sh_ready = s_h1['n'] > 0 and s_h2['n'] > 0 and s_lb['n'] > 0
        if not sh_ready:
            gates['S-G6_robustness'] = {'status': 'INSUFFICIENT', 'detail': 'Missing samples in half or leave-one-out'}
        else:
            ok6 = (
                s_h1['_raw_acc_weighted'] > 0.50 + ZERO_EPS_ACC
                and s_h1['_raw_net_excess_bp_weighted'] > ZERO_EPS_BP
                and s_h2['_raw_acc_weighted'] > 0.50 + ZERO_EPS_ACC
                and s_h2['_raw_net_excess_bp_weighted'] > ZERO_EPS_BP
                and s_lb['_raw_acc_weighted'] > 0.50 + ZERO_EPS_ACC
                and s_lb['_raw_net_excess_bp_weighted'] > ZERO_EPS_BP
            )
            gates['S-G6_robustness'] = {
                'status': 'PASS' if ok6 else 'FAIL',
                'detail': (
                    f"H1=({s_h1['acc_weighted']},{s_h1['net_excess_bp_weighted']}bp), "
                    f"H2=({s_h2['acc_weighted']},{s_h2['net_excess_bp_weighted']}bp), "
                    f"-{best_sym}=({s_lb['acc_weighted']},{s_lb['net_excess_bp_weighted']}bp)"
                ),
            }
        robustness['split_half'] = {
            'status': 'OK' if (s_h1['n'] > 0 and s_h2['n'] > 0) else 'INSUFFICIENT',
            'first_half': {'n': s_h1['n'], 'acc_weighted': s_h1['acc_weighted'], 'net_excess_bp_weighted': s_h1['net_excess_bp_weighted']},
            'second_half': {'n': s_h2['n'], 'acc_weighted': s_h2['acc_weighted'], 'net_excess_bp_weighted': s_h2['net_excess_bp_weighted']},
        }
        robustness['leave_best_symbol_out'] = {
            'removed_symbol': best_sym,
            'remaining_n': s_lb['n'],
            'acc_weighted': s_lb['acc_weighted'],
            'net_excess_bp_weighted': s_lb['net_excess_bp_weighted'],
        }

    # Check single-side independent qualification for WATCH_ONLY (strictly requires finite NW-t)
    def _side_ok(sblk: dict) -> bool:
        if sblk['n'] < MIN_SIDE_SIGNALS_WATCH or sblk['days'] < 2:
            return False
        aw = sblk['_raw_acc_weighted']
        at = sblk['_raw_acc_nw_t']
        bpw = sblk['_raw_net_excess_bp_weighted']
        bpt = sblk['_raw_net_excess_nw_t']
        if aw is None or bpw is None or at is None or bpt is None:
            return False
        if not (math.isfinite(at) and math.isfinite(bpt)):
            return False
        return (
            aw > 0.50 + ZERO_EPS_ACC
            and at >= GATE_MIN_ACC_NW_T
            and bpw > ZERO_EPS_BP
            and bpt >= GATE_MIN_EXCESS_NW_T
        )

    side_watch_ok = _side_ok(prim['by_side']['LONG']) or _side_ok(prim['by_side']['SHORT'])

    g1 = gates['S-G1_causality']['status']
    g2 = gates['S-G2_weighted_accuracy']['status']
    g3 = gates['S-G3_level_monotonicity']['status']
    g4 = gates['S-G4_net_excess']['status']
    g5 = gates['S-G5_sufficiency']['status']
    g6 = gates['S-G6_robustness']['status']

    if g1 != 'PASS':
        verdict = 'INVALID'
    elif all(g == 'PASS' for g in (g1, g2, g3, g4, g5, g6)) and is_oos and not is_discounted_cost:
        verdict = 'ACCEPT'
    elif all(g == 'PASS' for g in (g1, g2, g3, g4)) and g6 != 'FAIL' and (
        g5 in ('INSUFFICIENT',) or g6 == 'INSUFFICIENT' or not is_oos or is_discounted_cost
    ):
        verdict = 'PROVISIONAL'
    elif (g2 == 'PASS' and g4 == 'PASS' and g6 != 'FAIL') or side_watch_ok:
        verdict = 'WATCH_ONLY'
    else:
        verdict = 'REJECT'

    return gates, verdict, robustness


# ---------------------------------------------------------------------------
# Public Streaming Evaluation Entry Point
# ---------------------------------------------------------------------------

def evaluate_signal_streams(
    *,
    symbol_items: list[dict],
    profile: radar.MarketProfile,
    input_tf: str,
    decision_tf: int | None = None,
    primary_horizon: str = 'ret_3d',
    max_levels: int | None = None,
    cooldown_bars: int | None = None,
    signal_fn: Callable[[dict], list[SignalEvent]] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    cost_bp_override: float | None = None,
    index_bench: wev.IndexBenchmark | None = None,
    market_calendar: list[str] | None = None,
    half_days: set[str] | None = None,
    is_oos: bool = False,
    run_causality_audit: bool = True,
    max_audit_symbols: int | None = None,
) -> dict:
    """Run full pure-signal `signal-eval-v1` evaluation over a universe of symbols."""
    if primary_horizon not in HORIZONS:
        raise ValueError(f'primary_horizon must be one of {HORIZONS}, got {primary_horizon!r}')
    if cost_bp_override is not None and (not math.isfinite(cost_bp_override) or cost_bp_override < 0):
        raise ValueError(f'cost_bp_override must be finite >= 0, got {cost_bp_override!r}')

    src_tf_int = _tf_to_int(input_tf)
    dec_tf = decision_tf if decision_tf is not None else (src_tf_int if src_tf_int >= 5 else profile.low_tf)
    if max_levels is None:
        max_levels = MAX_LEVELS_INTRADAY if primary_horizon == 'ret_close' else MAX_LEVELS_SWING
    eff_cooldown = cooldown_bars if cooldown_bars is not None else COOLDOWN_BARS_BY_TF.get(dec_tf, 4)

    default_cost = MARKET_COST_BP.get(profile.market, profile.cost_bp)
    base_cost_bp = default_cost if cost_bp_override is None else float(cost_bp_override)
    is_discounted_cost = base_cost_bp < default_cost
    coarse_slip_bp = COARSE_OPEN_SLIPPAGE_BP if (input_tf != '1m' and base_cost_bp > 0.0) else 0.0
    total_cost_bp = base_cost_bp + coarse_slip_bp

    explicit_cal = market_calendar is not None
    all_cal_dates: set[str] = set(market_calendar or ())
    all_half_days: set[str] = set(half_days or ())

    eff_index = index_bench
    if eff_index is not None:
        if explicit_cal or eff_index.path_tf != src_tf_int:
            eff_index = wev.IndexBenchmark(
                eff_index._raw_intraday,
                eff_index._raw_daily,
                profile,
                src_tf_int,
                index_source_tf=eff_index._explicit_source_tf,
                explicit_days=(all_cal_dates if explicit_cal else eff_index._explicit_days),
                explicit_half_days=(all_half_days if explicit_cal else eff_index._explicit_half_days),
                allow_infer_half_days=(False if explicit_cal else eff_index._allow_infer),
            )
        if not explicit_cal:
            all_cal_dates.update(eff_index.days)
            all_half_days.update(eff_index.inferred_half_days)

    seen_codes: set[str] = set()
    first_post_hd_ts: dict[str, str] = {}
    hd_close_1m = wev._half_day_close_minute(profile)
    for item in symbol_items:
        c = wev._canonical_for_market(item['code'], profile.market)
        if c in seen_codes:
            raise ValueError(f'Duplicate canonical symbol: {c}')
        seen_codes.add(c)
        if not explicit_cal:
            for b in item.get('daily_bars', []):
                nb = wev._normalize_valid_bar(b, daily=True)
                if nb is not None and date.fromisoformat(nb.day).weekday() < 5:
                    all_cal_dates.add(nb.day)
            intra = item.get('raw_bars') or item.get('path_bars') or item.get('low_bars') or ()
            for b in intra:
                nb = wev._normalize_valid_bar(b, daily=False)
                if nb is None or not wev._is_valid_continuous_bar(nb, profile, src_tf_int):
                    continue
                if date.fromisoformat(nb.day).weekday() >= 5:
                    continue
                all_cal_dates.add(nb.day)
                if hd_close_1m is not None:
                    m = radar._parse_intraday_minute(nb.time_key)
                    if m is not None and m > hd_close_1m:
                        prev_tk = first_post_hd_ts.get(nb.day)
                        if prev_tk is None or nb.time_key < prev_tk:
                            first_post_hd_ts[nb.day] = nb.time_key

    if not explicit_cal and first_post_hd_ts:
        all_half_days.difference_update(first_post_hd_ts)
        if eff_index is not None and (eff_index.inferred_half_days & set(first_post_hd_ts)):
            eff_index = eff_index.with_schedule(
                explicit_days=eff_index._explicit_days,
                explicit_half_days=all_half_days,
                allow_infer_half_days=False,
            )

    idx_days = set(eff_index.days) if eff_index is not None else set()
    is_auth = bool(explicit_cal or idx_days)
    auth_days = set(all_cal_dates) if explicit_cal else (idx_days if idx_days else set())
    auth_since = None if explicit_cal else (eff_index.authoritative_since_map if eff_index is not None else {})
    session_cal = wev.SessionCalendar(
        profile.market, sorted(all_cal_dates), half_days=all_half_days,
        is_authoritative=is_auth, explicit_schedule=explicit_cal,
        authoritative_days=auth_days, authoritative_since=auth_since,
        first_post_hd_ts=first_post_hd_ts,
    )

    accum = wev.UniverseAccumulators()
    item_by_code: dict[str, dict] = {}
    all_scored: list[ScoredSignal] = []
    all_eval_days: set[str] = set()
    total_stock_days = 0
    symbols_done: list[str] = []

    causality_state = 'PENDING' if (run_causality_audit and signal_fn is not None) else 'SKIPPED'
    causality_chks = 0
    causality_comps = 0
    causality_syms = 0

    for item_idx, item in enumerate(symbol_items):
        code_norm = wev._canonical_for_market(item['code'], profile.market)
        item_by_code[code_norm] = item
        if signal_fn is not None:
            view = dict(item)
            view.pop('signals', None)
            view['index_bench'] = eff_index
            view['session_cal'] = session_cal
            view.setdefault('input_tf', input_tf)
            raw_sigs = signal_fn(view)
        else:
            raw_sigs = list(item.get('signals', ()))

        res = _score_symbol_signals(
            item=item,
            signals=raw_sigs,
            profile=profile,
            input_tf=input_tf,
            decision_tf=dec_tf,
            max_levels=max_levels,
            cooldown_bars=eff_cooldown,
            start_date=start_date,
            end_date=end_date,
            index_bench=eff_index,
            session_cal=session_cal,
            universe_accum=accum,
        )
        if (
            run_causality_audit
            and signal_fn is not None
            and causality_state != 'FAIL'
            and (max_audit_symbols is None or item_idx < max_audit_symbols)
        ):
            st_aud, n_chk, n_cmp = audit_signal_causality(
                item=item,
                full_scored=res['scored'],
                signal_fn=signal_fn,
                profile=profile,
                input_tf=input_tf,
                decision_tf=dec_tf,
                max_levels=max_levels,
                cooldown_bars=eff_cooldown,
                start_date=start_date,
                end_date=end_date,
                session_cal=session_cal,
                index_bench=eff_index,
            )
            if st_aud == 'FAIL':
                causality_state = 'FAIL'
            elif st_aud == 'PASS':
                causality_state = 'PASS'
                causality_chks += n_chk
                causality_comps += n_cmp
                causality_syms += 1

        symbols_done.append(code_norm)
        total_stock_days += res['stock_days']
        all_eval_days.update(res['eval_days'])
        all_scored.extend(res['scored'])

    if causality_state == 'PENDING':
        causality_state = 'EMPTY'
    if causality_state == 'PASS':
        caus_detail = f'Prefix invariance verified across {causality_syms} symbols / {causality_chks} checkpoints ({causality_comps} comparisons)'
    elif causality_state == 'SKIPPED':
        caus_detail = 'Causality audit skipped or no signal_fn supplied (verdict=INVALID)'
    elif causality_state == 'EMPTY':
        caus_detail = '0 emitted signals compared across prefix checkpoints (verdict=INVALID)'
    else:
        caus_detail = 'Prefix invariance mismatch detected (verdict=INVALID)'

    eval_days = sorted(all_eval_days)
    cal_all = sorted(
        set(session_cal.days)
        | set(eval_days)
        | {s.entry_day or s.sig_day for s in all_scored}
    )
    cal_to_idx = {d: i for i, d in enumerate(cal_all)}

    horizon_summaries: dict[str, dict] = {}
    horizon_obs: dict[str, list[dict]] = {}
    for h in HORIZONS:
        h_sum, h_ob = _summarize_horizon(all_scored, h, total_cost_bp, accum, cal_to_idx, max_levels)
        horizon_summaries[h] = h_sum
        horizon_obs[h] = h_ob

    raw_events_per_sd = (len(all_scored) / total_stock_days if total_stock_days > 0 else None)
    events_per_sd = (round(raw_events_per_sd, 4) if raw_events_per_sd is not None else None)
    def _best_slot_rets_fn(sym: str) -> dict[tuple[str, str], float]:
        it = item_by_code.get(sym)
        if it is None:
            return {}
        return _compute_symbol_horizon_slot_rets(
            item=it,
            horizon=primary_horizon,
            profile=profile,
            input_tf=input_tf,
            decision_tf=dec_tf,
            start_date=start_date,
            end_date=end_date,
            session_cal=session_cal,
        )

    gates, verdict, robustness = _evaluate_signal_gates(
        primary_horizon=primary_horizon,
        all_scored=all_scored,
        total_cost_bp=total_cost_bp,
        horizon_summaries=horizon_summaries,
        horizon_obs=horizon_obs,
        max_levels=max_levels,
        events_per_stock_day=raw_events_per_sd,
        eval_days=eval_days,
        cal_to_idx=cal_to_idx,
        accum=accum,
        best_slot_rets_fn=_best_slot_rets_fn,
        causality_status=causality_state,
        causality_detail=caus_detail,
        is_oos=is_oos,
        is_discounted_cost=is_discounted_cost,
    )

    raw_report = {
        'meta': {
            'standard_version': STANDARD_VERSION,
            'market': profile.market,
            'input_tf': input_tf,
            'decision_tf': dec_tf,
            'primary_horizon': primary_horizon,
            'max_levels': max_levels,
            'cooldown_bars': eff_cooldown,
            'base_cost_bp': base_cost_bp,
            'coarse_slippage_bp': coarse_slip_bp,
            'total_cost_bp': total_cost_bp,
            'is_discounted_cost': is_discounted_cost,
            'start_date': start_date,
            'end_date': end_date,
            'is_oos': is_oos,
            'symbol_count': len(set(symbols_done)),
            'eval_days_count': len(eval_days),
            'stock_days': total_stock_days,
            'n_emitted': len(all_scored),
            'events_per_stock_day': events_per_sd,
            'eval_sha256': wev._file_sha256(Path(__file__).resolve()),
        },
        'verdict': verdict,
        'gates': gates,
        'scorecard': horizon_summaries[primary_horizon],
        'horizons': horizon_summaries,
        'robustness': robustness,
    }
    return wev._strip_internal_fields(raw_report)


def format_scorecard_md(report: dict) -> str:
    """Format a plain-language Chinese 4-metric scorecard markdown table."""
    m = report['meta']
    sc = report['scorecard']
    lines = [
        f"### 纯信号成绩单（`{m['market']}` · 主窗 `{m['primary_horizon']}` · 结论 **`{report['verdict']}`**）",
        f"- 规模：`{m['symbol_count']}` 股 · `{m['eval_days_count']}` 交易日 · 有效发射 `{m['n_emitted']}` 次（`{m['events_per_stock_day']}/股·日`） · 单次成本 `{m['total_cost_bp']}bp`",
        '',
        '| 档位 / 维度 | 样本数 | 超额准确率 | 绝对方向胜率 | 扣费净超额 (bp) | NW-t (准确率 / 净超额) |',
        '|---|---:|---:|---:|---:|---|',
        f"| **强度加权总分** | {sc['n']} | **{sc['acc_weighted']}** | — | **{sc['net_excess_bp_weighted']}** | `{sc['acc_nw_t']}` / `{sc['net_excess_nw_t']}` |",
        f"| 普通等权总分 | {sc['n']} | {sc['acc_raw']} | {sc['raw_dir_acc']} | {sc['net_excess_bp_raw']} | `lift={sc['weight_lift']}` · `IC={sc['rank_ic_strength']}` |",
    ]
    for lv in range(1, m['max_levels'] + 1):
        b = sc['by_level'][f'L{lv}']
        lines.append(
            f"| `L{lv}` | {b['n']} | {b['acc_raw']} | {b['raw_dir_acc']} | {b['net_excess_bp_raw']} | `{b['acc_nw_t']}` / `{b['net_excess_nw_t']}` |"
        )
    for sd, label in (('LONG', '多侧 (LONG)'), ('SHORT', '空侧 (SHORT)')):
        b = sc['by_side'][sd]
        lines.append(
            f"| {label} | {b['n']} | {b['acc_weighted']} | {b['raw_dir_acc']} | {b['net_excess_bp_weighted']} | `{b['acc_nw_t']}` / `{b['net_excess_nw_t']}` |"
        )
    return '\n'.join(lines)
