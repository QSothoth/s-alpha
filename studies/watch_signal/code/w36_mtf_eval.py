#!/usr/bin/env python3
"""W36 MTF Radar streaming evaluator (dev & holdout compatible, 4GB VPS safe).

Evaluates watch/mtf_radar.py against:
  - Old 1m watch/smc_watch.py marks() (all B/S and tpb>=2 subset) in 1m mode
  - Deterministic same-symbol same-day horizon-matched random low-TF placebo

Computes all pre-registered metrics from studies/watch_signal/notes/W36_MTF_RADAR_PREREG.md:
  - Independent emission counts (`n_emitted`) + per-horizon eligible `n`
  - Cohort A: Intraday (+2h and to-close) hit rate, net mean bp, day-clustered t, MFE/MAE
  - Cohort B: Multi-day (+1d, +3d, +5d) official daily close returns on true daily calendar,
    plus honest gap-through / censored-aware 2R/1R simulation on symmetric 1m path stream
  - Cohort C: Warning separation (EXTENDED_WARN / BREAKDOWN_RISK vs bullish actions)
  - Common `(symbol, trade_date)` paired t-statistics (plus pooled auxiliary diagnostics)
  - Optional causal `--index-file` regime breakdown
  - Per-symbol breakdown dictionary

Memory-safe: streams one symbol at a time via `iter_replay_series`, stores compact
slot-based event records only, and releases raw bars & per-symbol daily rows immediately.
"""
from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import defaultdict
import csv
from dataclasses import dataclass
from datetime import date
import gzip
import hashlib
import itertools
import json
import math
from pathlib import Path
import random
import sys
import time
import types

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'watch'))

import mtf_radar as radar  # noqa: E402
from mtf_radar import Bar  # noqa: E402


@dataclass(slots=True)
class EvalEvent:
    """Compact scalar event record for memory-safe pooling across large universes."""
    code: str
    day: str
    time_key: str
    state: str
    has_entry: bool
    ret_2h: float | None
    ret_close: float | None
    mfe: float | None
    mae: float | None
    ret_1d: float | None
    ret_3d: float | None
    ret_5d: float | None
    sim_r: float | None
    sim_r_censored: bool
    index_ret: float | None = None


def _load_smc_watch():
    """Import watch/smc_watch.py lazily (stubbing futu only if unavailable)."""
    if 'futu' not in sys.modules:
        try:
            import futu  # noqa: F401
        except ImportError:
            stub = types.ModuleType('futu')
            stub.AuType = stub.KLType = stub.SubType = type(
                'X', (), {'K_1M': None, 'K_DAY': None, 'NONE': None, 'QFQ': None}
            )
            stub.OpenQuoteContext = object
            stub.RET_OK = 0
            sys.modules['futu'] = stub
    import smc_watch  # noqa: E402
    return smc_watch


def _open_text(path: Path):
    if path.suffix == '.gz':
        return gzip.open(path, 'rt', encoding='utf-8-sig', newline='')
    return path.open('r', encoding='utf-8-sig', newline='')


def _parse_csv_row(row: dict) -> Bar | None:
    tk_raw = row.get('time_key') or row.get('date') or row.get('time') or ''
    if not tk_raw:
        return None
    tk = radar.normalize_time_key(tk_raw)
    try:
        o = float(row['open'])
        h = float(row['high'])
        l = float(row['low'])
        c = float(row['close'])
        v = float(row.get('volume', 0.0) or 0.0)
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(x) for x in (o, h, l, c, v)) or min(o, h, l, c) <= 0 or v < 0:
        return None
    return Bar(tk, o, h, l, c, v)


def _canonical_for_market(raw_sym: str, market: str) -> str:
    s = raw_sym.strip().upper()
    mkt = market.upper()
    if '.' in s:
        return radar.canonical_code(s)
    if mkt == 'US':
        return f'US.{s}'
    if mkt == 'HK':
        return f'HK.{s.zfill(5)}'
    return radar.canonical_code(s)


def _load_daily_from_file(
    path: Path,
    market: str,
    sym_filter: set[str] | None = None,
    index_code: str | None = None,
) -> dict[str, list[Bar]]:
    out: dict[str, list[Bar]] = defaultdict(list)
    with _open_text(path) as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            code_raw = row.get('code') or row.get('symbol') or ''
            if not code_raw:
                continue
            code = _canonical_for_market(code_raw, market)
            if index_code and code == index_code:
                continue
            if sym_filter is not None and code not in sym_filter:
                continue
            b = _parse_csv_row(row)
            if b is not None:
                out[code].append(Bar(b.day, b.open, b.high, b.low, b.close, b.volume))
    for code in out:
        out[code].sort(key=lambda x: x.time_key)
    return out


def _load_single_csv(path: Path, *, daily: bool = False) -> list[Bar]:
    bars: list[Bar] = []
    with _open_text(path) as fh:
        for row in csv.DictReader(fh):
            b = _parse_csv_row(row)
            if b is None:
                continue
            if daily:
                bars.append(Bar(b.day, b.open, b.high, b.low, b.close, b.volume))
            else:
                bars.append(b)
    bars.sort(key=lambda x: x.time_key)
    return bars


class IndexContext:
    """Strictly causal index intraday return lookup loaded from --index-file."""

    def __init__(self, bars: list[Bar]) -> None:
        self._by_day: dict[str, tuple[list[str], list[float], float]] = {}
        grouped: dict[str, list[Bar]] = defaultdict(list)
        for b in sorted(bars, key=lambda x: x.time_key):
            grouped[b.day].append(b)
        prev_close: float | None = None
        for d in sorted(grouped):
            seq = grouped[d]
            ref = prev_close if (prev_close is not None and prev_close > 0) else seq[0].open
            times = [b.time_key for b in seq]
            closes = [b.close for b in seq]
            self._by_day[d] = (times, closes, ref)
            prev_close = seq[-1].close

    def intraday_return_at(self, day: str, time_key: str) -> float | None:
        entry = self._by_day.get(day)
        if entry is None:
            return None
        times, closes, ref = entry
        if ref <= 0:
            return None
        pos = bisect_right(times, time_key) - 1
        if pos < 0:
            return None
        return closes[pos] / ref - 1.0


def _load_index_context(path: Path, market: str, index_code: str) -> IndexContext:
    bars: list[Bar] = []
    with _open_text(path) as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            code_raw = row.get('code') or row.get('symbol') or ''
            if code_raw and _canonical_for_market(code_raw, market) != index_code:
                continue
            b = _parse_csv_row(row)
            if b is not None:
                bars.append(b)
    return IndexContext(bars)


def _strip_csv_suffix(name: str) -> str:
    if name.endswith('.csv.gz'):
        return name[:-7]
    if name.endswith('.csv'):
        return name[:-4]
    return name


def _iter_multi_symbol_file(path: Path, market: str, index_code: str, sym_filter: set[str] | None):
    """Stream one symbol at a time from a contiguous multi-symbol CSV/CSV.gz."""
    seen: set[str] = set()
    with _open_text(path) as fh:
        reader = csv.DictReader(fh)
        for raw_code, rows in itertools.groupby(reader, lambda r: r.get('code') or r.get('symbol') or ''):
            if not raw_code:
                continue
            code = _canonical_for_market(raw_code, market)
            if code in seen:
                raise ValueError(f'Non-contiguous symbol {code} in {path}; sort by code first')
            seen.add(code)
            if code == index_code:
                continue
            if sym_filter is not None and code not in sym_filter:
                continue
            bars = []
            for row in rows:
                b = _parse_csv_row(row)
                if b is not None:
                    bars.append(b)
            bars.sort(key=lambda x: x.time_key)
            if bars:
                yield code, bars


def _iter_dir_symbols(bars_dir: Path, market: str, index_code: str, sym_filter: set[str] | None):
    """Stream one symbol at a time from per-symbol CSV/CSV.gz files (US 1m/5m)."""
    files = sorted(list(bars_dir.glob('*.csv.gz')) + list(bars_dir.glob('*.csv')))
    for p in files:
        stem = _strip_csv_suffix(p.name)
        code = _canonical_for_market(stem, market)
        if code == index_code:
            continue
        if sym_filter is not None and code not in sym_filter:
            continue
        bars = _load_single_csv(p, daily=False)
        if bars:
            yield code, bars


def _iter_cn_dir_symbols(
    bars_dir: Path,
    daily_dir: Path | None,
    index_code: str,
    sym_filter: set[str] | None,
):
    """Stream CN symbols with paired *_m15, *_m60, and *_day files."""
    d_dir = daily_dir or bars_dir
    m15_files = sorted(list(bars_dir.glob('*_m15.csv.gz')) + list(bars_dir.glob('*_m15.csv')))
    for p15 in m15_files:
        stem = _strip_csv_suffix(p15.name)
        base = stem[:-4]  # strip _m15
        code = _canonical_for_market(base, 'CN')
        if code == index_code:
            continue
        if sym_filter is not None and code not in sym_filter:
            continue
        p60 = next((bars_dir / f'{base}_m60{ext}' for ext in ('.csv.gz', '.csv')
                    if (bars_dir / f'{base}_m60{ext}').is_file()), None)
        pday = next((d_dir / f'{base}_day{ext}' for ext in ('.csv.gz', '.csv')
                     if (d_dir / f'{base}_day{ext}').is_file()), None)
        if p60 is None:
            continue
        m15 = _load_single_csv(p15, daily=False)
        m60 = _load_single_csv(p60, daily=False)
        day = _load_single_csv(pday, daily=True) if pday is not None else []
        if m15 and m60:
            yield code, m15, m60, day


def _find_daily_for_code(
    code: str,
    daily_map: dict[str, list[Bar]] | None,
    daily_dir: Path | None,
    *,
    pop_from_map: bool = True,
) -> list[Bar]:
    if daily_map is not None and code in daily_map:
        return daily_map.pop(code) if pop_from_map else daily_map[code]
    if daily_dir is not None:
        bare = code.split('.', 1)[1] if '.' in code else code
        for name in (code, bare, f'{code}_day', f'{bare}_day'):
            for ext in ('.csv.gz', '.csv'):
                cand = daily_dir / f'{name}{ext}'
                if cand.is_file():
                    return _load_single_csv(cand, daily=True)
    return []


# ---------------------------------------------------------------------------
# Calendar, close validation, and honest 2R/1R simulation
# ---------------------------------------------------------------------------

def _valid_session_close_minutes(market: str, source_tf: int) -> set[int]:
    """Scheduled regular-session (and known exchange half-day) close minutes."""
    mkt = market.upper()
    if mkt == 'US':
        return {960, 780}  # 16:00 regular close, 13:00 exchange half-day close
    if mkt == 'CN':
        return {900}       # 15:00 regular close
    if mkt == 'HK':
        regular = 959 if source_tf == 1 else 955
        return {regular, 720}  # 15:59 (1m) / 15:55 (coarse), 12:00 exchange half-day close
    raise ValueError(f'Unsupported market: {market!r}')


def _regular_close_minute(market: str, source_tf: int) -> int:
    mkt = market.upper()
    if mkt == 'US':
        return 960
    if mkt == 'CN':
        return 900
    if mkt == 'HK':
        return 959 if source_tf == 1 else 955
    raise ValueError(f'Unsupported market: {market!r}')


def _filter_continuous_path_bars(raw_bars: list[Bar], profile: radar.MarketProfile, source_tf: int) -> list[Bar]:
    """Grid-validated continuous regular-session bars for symmetric 2R/1R barrier paths."""
    sessions = profile.sessions_for(source_tf)
    dedup: dict[str, Bar] = {}
    for b in raw_bars:
        m = radar._parse_intraday_minute(b.time_key)
        if m is None:
            continue
        ok = any(
            s_start <= m <= s_end and ((m - (s_start - 1)) % source_tf == 0)
            for s_start, s_end in sessions
        )
        if ok:
            dedup[b.time_key] = b
    return [dedup[k] for k in sorted(dedup)]


def _build_day_calendar(
    bars_seq: list[Bar],
    daily_bars: list[Bar],
    profile: radar.MarketProfile,
    seq_tf: int,
    *,
    max_fallback_gap_days: int = 12,
):
    """Build per-day index maps and true trading calendar preferring official daily closes."""
    day_end_idx: dict[str, int] = {}
    day_indices: dict[str, list[int]] = defaultdict(list)
    seq_last_min: dict[str, int] = {}

    for idx, b in enumerate(bars_seq):
        day_end_idx[b.day] = idx
        day_indices[b.day].append(idx)
        m = radar._parse_intraday_minute(b.time_key)
        if m is not None:
            seq_last_min[b.day] = m

    valid_close_mins = _valid_session_close_minutes(profile.market, seq_tf)
    reg_close_min = _regular_close_minute(profile.market, seq_tf)
    complete_seq_days = {d for d, m in seq_last_min.items() if m in valid_close_mins}

    official_map: dict[str, float] = {}
    for db in sorted(daily_bars, key=lambda x: x.day):
        if math.isfinite(db.close) and db.close > 0:
            official_map[db.day] = db.close

    if official_map:
        day_close_map = dict(official_map)
        max_off_day = max(official_map)
        # Only append intraday days strictly after official daily history if they reached regular close.
        for d in sorted(day_end_idx):
            if d > max_off_day and seq_last_min.get(d) == reg_close_min:
                day_close_map[d] = bars_seq[day_end_idx[d]].close
        calendar_days = sorted(day_close_map)
        calendar_is_official = True
    else:
        # Fallback when no official daily file exists: only accept sessions that reached scheduled close.
        day_close_map = {
            d: bars_seq[day_end_idx[d]].close
            for d in sorted(day_end_idx)
            if seq_last_min.get(d) in valid_close_mins
        }
        calendar_days = sorted(day_close_map)
        calendar_is_official = False

    calendar_day_to_idx = {d: i for i, d in enumerate(calendar_days)}

    # Precompute consecutive calendar day gap validity for fallback mode so sparse dates never jump.
    consec_ok: list[bool] = []
    if not calendar_is_official and len(calendar_days) >= 2:
        for i in range(len(calendar_days) - 1):
            gap = (date.fromisoformat(calendar_days[i + 1]) - date.fromisoformat(calendar_days[i])).days
            consec_ok.append(0 < gap <= max_fallback_gap_days)

    return (
        day_end_idx,
        day_indices,
        calendar_days,
        calendar_day_to_idx,
        day_close_map,
        calendar_is_official,
        consec_ok,
        complete_seq_days,
    )


def _advance_calendar_return(
    day: str,
    offset_days: int,
    entry_px: float,
    direction: int,
    calendar_days: list[str],
    calendar_day_to_idx: dict[str, int],
    day_close_map: dict[str, float],
    calendar_is_official: bool,
    consec_ok: list[bool],
) -> float | None:
    d_idx = calendar_day_to_idx.get(day)
    if d_idx is None:
        return None
    target_idx = d_idx + offset_days
    if target_idx >= len(calendar_days):
        return None
    if not calendar_is_official:
        for j in range(d_idx, target_idx):
            if j >= len(consec_ok) or not consec_ok[j]:
                return None
    target_close = day_close_map.get(calendar_days[target_idx])
    if target_close is None or target_close <= 0:
        return None
    return direction * (target_close / entry_px - 1.0)


def _simulate_2r_1r(
    path_bars: list[Bar],
    path_entry_idx: int | None,
    entry_day: str,
    entry_price: float,
    stop_price: float | None,
    cost_dec: float,
    calendar_day_to_idx: dict[str, int],
    complete_path_days: set[str],
    max_hold_days: int = 5,
) -> tuple[float | None, bool]:
    """Honest long 2R/1R barrier simulation walking forward on `path_bars`.

    Returns `(realized_r, censored)`:
    - Invalid/missing/micro-stop (`risk < entry_price * max(cost_dec, 1e-4)`): `(None, False)`.
    - Gap-through stop (`bar.open <= stop_price`): fills at `bar.open` (NOT `stop_price`).
    - Intrabar tie (same bar touches both stop and target): stop-first (`-1.0 - cost_r`).
    - Censored (`(None, True)`): zero post-entry bars, missing intervening trading
      session before hitting target/stop, or stream ends before completing `max_hold_days`.
    """
    if stop_price is None or not math.isfinite(stop_price) or stop_price >= entry_price:
        return None, False
    risk = entry_price - stop_price
    if risk <= 0 or risk < entry_price * max(cost_dec, 1e-4):
        return None, False
    if path_entry_idx is None or path_entry_idx < 0 or path_entry_idx >= len(path_bars):
        return None, True
    entry_day_idx = calendar_day_to_idx.get(entry_day)
    if entry_day_idx is None:
        return None, True

    target = entry_price + 2.0 * risk
    cost_r = (cost_dec * entry_price) / risk
    end_day_idx = entry_day_idx + max_hold_days

    post_bars_seen = 0
    last_close = entry_price
    prev_day_idx = entry_day_idx
    prev_day = entry_day

    for j in range(path_entry_idx + 1, len(path_bars)):
        b = path_bars[j]
        d_idx = calendar_day_to_idx.get(b.day)
        if d_idx is None:
            return None, True
        if d_idx > prev_day_idx + 1:
            # Missing intervening trading session before hitting barrier -> censored.
            return None, True
        if d_idx > end_day_idx:
            if prev_day_idx == end_day_idx and post_bars_seen > 0 and prev_day in complete_path_days:
                return ((last_close - entry_price) / risk) - cost_r, False
            return None, True

        # Gap-through stop fills honestly at bar.open (<= stop_price).
        if b.open <= stop_price:
            return ((b.open - entry_price) / risk) - cost_r, False
        # Conservative intrabar tie-break: stop-first if same bar hits both stop and target.
        if b.low <= stop_price:
            return -1.0 - cost_r, False
        if b.high >= target:
            return 2.0 - cost_r, False

        post_bars_seen += 1
        last_close = b.close
        prev_day_idx = d_idx
        prev_day = b.day

    if post_bars_seen == 0:
        return None, True
    if prev_day_idx == end_day_idx and prev_day in complete_path_days:
        return ((last_close - entry_price) / risk) - cost_r, False
    return None, True


def _measure_event(
    *,
    code: str,
    state: str,
    bars_seq: list[Bar],
    sig_idx: int,
    direction: int,
    tf_minutes: int,
    cost_dec: float,
    day_end_idx: dict[str, int],
    calendar_days: list[str],
    calendar_day_to_idx: dict[str, int],
    day_close_map: dict[str, float],
    calendar_is_official: bool,
    consec_ok: list[bool],
    path_bars: list[Bar],
    path_time_to_idx: dict[str, int],
    complete_path_days: set[str],
    stop_price: float | None = None,
    index_ctx: IndexContext | None = None,
) -> EvalEvent:
    """Measure one emitted event without ever dropping close-of-session emissions."""
    sig_bar = bars_seq[sig_idx]
    day = sig_bar.day
    idx_ret = index_ctx.intraday_return_at(day, sig_bar.time_key) if index_ctx is not None else None
    e_idx = sig_idx + 1
    day_last = day_end_idx[day]

    # Close-of-session signal: counted in n_emitted, no same-day next-bar entry.
    if e_idx > day_last:
        return EvalEvent(
            code=code, day=day, time_key=sig_bar.time_key, state=state,
            has_entry=False, ret_2h=None, ret_close=None, mfe=None, mae=None,
            ret_1d=None, ret_3d=None, ret_5d=None, sim_r=None, sim_r_censored=False,
            index_ret=idx_ret,
        )

    entry_bar = bars_seq[e_idx]
    entry_px = entry_bar.close
    if entry_px <= 0:
        return EvalEvent(
            code=code, day=day, time_key=sig_bar.time_key, state=state,
            has_entry=False, ret_2h=None, ret_close=None, mfe=None, mae=None,
            ret_1d=None, ret_3d=None, ret_5d=None, sim_r=None, sim_r_censored=False,
            index_ret=idx_ret,
        )

    # Intraday +2h (120 continuous trading minutes = 120 // tf_minutes bars ahead within same day)
    bars_2h = max(1, 120 // tf_minutes)
    idx_2h = e_idx + bars_2h
    ret_2h = (
        direction * (bars_seq[idx_2h].close / entry_px - 1.0)
        if idx_2h <= day_last
        else None
    )

    # Intraday to-close & MFE/MAE require strictly >0 bars remaining after entry (e_idx < day_last)
    if e_idx < day_last:
        ret_close = direction * (bars_seq[day_last].close / entry_px - 1.0)
        fut = bars_seq[e_idx + 1:day_last + 1]
        max_h = max(b.high for b in fut)
        min_l = min(b.low for b in fut)
        if direction > 0:
            mfe = max(0.0, max_h / entry_px - 1.0)
            mae = max(0.0, 1.0 - min_l / entry_px)
        else:
            mfe = max(0.0, 1.0 - min_l / entry_px)
            mae = max(0.0, max_h / entry_px - 1.0)
    else:
        ret_close = None
        mfe = None
        mae = None

    ret_1d = _advance_calendar_return(
        day, 1, entry_px, direction, calendar_days, calendar_day_to_idx,
        day_close_map, calendar_is_official, consec_ok,
    )
    ret_3d = _advance_calendar_return(
        day, 3, entry_px, direction, calendar_days, calendar_day_to_idx,
        day_close_map, calendar_is_official, consec_ok,
    )
    ret_5d = _advance_calendar_return(
        day, 5, entry_px, direction, calendar_days, calendar_day_to_idx,
        day_close_map, calendar_is_official, consec_ok,
    )

    if direction > 0:
        path_e_idx = path_time_to_idx.get(entry_bar.time_key)
        sim_r, sim_r_censored = _simulate_2r_1r(
            path_bars, path_e_idx, day, entry_px, stop_price, cost_dec,
            calendar_day_to_idx, complete_path_days,
        )
    else:
        sim_r, sim_r_censored = None, False

    return EvalEvent(
        code=code,
        day=day,
        time_key=sig_bar.time_key,
        state=state,
        has_entry=True,
        ret_2h=ret_2h,
        ret_close=ret_close,
        mfe=mfe,
        mae=mae,
        ret_1d=ret_1d,
        ret_3d=ret_3d,
        ret_5d=ret_5d,
        sim_r=sim_r,
        sim_r_censored=sim_r_censored,
        index_ret=idx_ret,
    )


# ---------------------------------------------------------------------------
# Statistical aggregation helpers (common symbol-day paired t + pooled diagnostics)
# ---------------------------------------------------------------------------

def _day_cluster_stats(events: list[EvalEvent], attr: str, cost_dec: float) -> dict:
    valid = [e for e in events if getattr(e, attr) is not None]
    n = len(valid)
    if n == 0:
        return {
            'n': 0,
            'days': 0,
            'hit_rate': None,
            'gross_mean_bp': None,
            'net_mean_bp': None,
            'day_t': None,
        }
    gross = [getattr(e, attr) for e in valid]
    nets = [g - cost_dec for g in gross]
    hit = sum(1 for g in gross if g > 0) / n

    by_day: dict[str, list[float]] = defaultdict(list)
    for e in valid:
        by_day[e.day].append(getattr(e, attr) - cost_dec)
    day_means = [sum(v) / len(v) for v in by_day.values()]
    k = len(day_means)
    t_stat = None
    if k >= 2:
        mu = sum(day_means) / k
        var = sum((x - mu) ** 2 for x in day_means) / (k - 1)
        sd = math.sqrt(var) if var > 0 else 0.0
        if sd > 0:
            t_stat = mu / (sd / math.sqrt(k))

    return {
        'n': n,
        'days': k,
        'hit_rate': round(hit, 4),
        'gross_mean_bp': round(sum(gross) / n * 1e4, 2),
        'net_mean_bp': round(sum(nets) / n * 1e4, 2),
        'day_t': round(t_stat, 3) if t_stat is not None else None,
    }


def _t_from_values(vals: list[float]) -> tuple[float | None, float | None]:
    k = len(vals)
    if k < 2:
        return (vals[0] if k == 1 else None), None
    mu = sum(vals) / k
    var = sum((x - mu) ** 2 for x in vals) / (k - 1)
    sd = math.sqrt(var) if var > 0 else 0.0
    t_val = (mu / (sd / math.sqrt(k))) if sd > 0 else None
    return mu, t_val


def _paired_symbol_day_diff(
    a_events: list[EvalEvent],
    b_events: list[EvalEvent],
    attr: str,
    cost_a: float,
    cost_b: float,
    *,
    is_r: bool = False,
) -> dict:
    """Common (symbol, trade_date) paired difference clustered by calendar day.

    Primary metric:
      1) Pair on common `(symbol, day)` pairs: `diff(sym, day) = mean_A(sym, day) - mean_B(sym, day)`
      2) Average `diff(sym, day)` across common symbols on each calendar day `d`
      3) Compute day-clustered t-stat across `n_paired_days`
    Also includes pooled unweighted mean difference and calendar-day-only difference
    as auxiliary diagnostics.
    """
    a_sd: dict[tuple[str, str], list[float]] = defaultdict(list)
    b_sd: dict[tuple[str, str], list[float]] = defaultdict(list)
    a_day: dict[str, list[float]] = defaultdict(list)
    b_day: dict[str, list[float]] = defaultdict(list)
    a_all: list[float] = []
    b_all: list[float] = []

    for e in a_events:
        v = getattr(e, attr)
        if v is not None:
            net = v - cost_a
            a_sd[(e.code, e.day)].append(net)
            a_day[e.day].append(net)
            a_all.append(net)
    for e in b_events:
        v = getattr(e, attr)
        if v is not None:
            net = v - cost_b
            b_sd[(e.code, e.day)].append(net)
            b_day[e.day].append(net)
            b_all.append(net)

    common_sd = sorted(set(a_sd) & set(b_sd))
    day_sym_diffs: dict[str, list[float]] = defaultdict(list)
    for sym, day in common_sd:
        d_val = (sum(a_sd[(sym, day)]) / len(a_sd[(sym, day)])) - (
            sum(b_sd[(sym, day)]) / len(b_sd[(sym, day)])
        )
        day_sym_diffs[day].append(d_val)

    paired_day_means = [
        sum(day_sym_diffs[d]) / len(day_sym_diffs[d])
        for d in sorted(day_sym_diffs)
    ]
    n_paired_days = len(paired_day_means)
    n_paired_symbol_days = len(common_sd)
    mu, t_val = _t_from_values(paired_day_means)

    # Auxiliary diagnostics: pooled mean diff + calendar-day-only diff
    pooled_diff = (
        (sum(a_all) / len(a_all)) - (sum(b_all) / len(b_all))
        if (a_all and b_all)
        else None
    )
    shared_cal_days = sorted(set(a_day) & set(b_day))
    cal_diffs = [
        (sum(a_day[d]) / len(a_day[d])) - (sum(b_day[d]) / len(b_day[d]))
        for d in shared_cal_days
    ]
    cal_mu, cal_t = _t_from_values(cal_diffs)

    scale = 1.0 if is_r else 1e4
    ndig = 4 if is_r else 2
    diff_key = 'diff_r' if is_r else 'diff_bp'
    pooled_key = 'pooled_mean_diff_r' if is_r else 'pooled_mean_diff_bp'
    cal_key = 'pooled_day_diff_r' if is_r else 'pooled_day_diff_bp'

    return {
        'n_paired_days': n_paired_days,
        'n_paired_symbol_days': n_paired_symbol_days,
        diff_key: round(mu * scale, ndig) if (n_paired_days >= 1 and mu is not None) else None,
        'paired_t': round(t_val, 3) if t_val is not None else None,
        pooled_key: round(pooled_diff * scale, ndig) if pooled_diff is not None else None,
        'pooled_day_shared_days': len(shared_cal_days),
        cal_key: round(cal_mu * scale, ndig) if (len(shared_cal_days) >= 1 and cal_mu is not None) else None,
        'pooled_day_t': round(cal_t, 3) if cal_t is not None else None,
    }


def _sim_r_summary(events: list[EvalEvent]) -> dict:
    vals = [e.sim_r for e in events if e.sim_r is not None]
    censored_count = sum(1 for e in events if e.sim_r_censored)
    n = len(vals)
    if n == 0:
        return {
            'n': 0,
            'censored_count': censored_count,
            'win_rate': None,
            'payoff_ratio': None,
            'net_expectancy_r': None,
        }
    wins = [v for v in vals if v > 0]
    losses = [v for v in vals if v <= 0]
    win_rate = len(wins) / n
    payoff = None
    if wins and losses:
        avg_loss = abs(sum(losses) / len(losses))
        if avg_loss > 0:
            payoff = (sum(wins) / len(wins)) / avg_loss
    return {
        'n': n,
        'censored_count': censored_count,
        'win_rate': round(win_rate, 4),
        'payoff_ratio': round(payoff, 3) if payoff is not None else None,
        'net_expectancy_r': round(sum(vals) / n, 4),
    }


def _mfe_mae_summary(events: list[EvalEvent]) -> dict:
    valid = [e for e in events if e.mfe is not None and e.mae is not None]
    if not valid:
        return {'n': 0, 'mfe_mean_bp': None, 'mae_mean_bp': None, 'mfe_mae_ratio': None}
    mfe = sum(e.mfe for e in valid) / len(valid)
    mae = sum(e.mae for e in valid) / len(valid)
    return {
        'n': len(valid),
        'mfe_mean_bp': round(mfe * 1e4, 2),
        'mae_mean_bp': round(mae * 1e4, 2),
        'mfe_mae_ratio': round(mfe / mae, 3) if mae > 0 else None,
    }


def _summarize_cohort(
    *,
    mtf_bull: list[EvalEvent],
    mtf_warn: list[EvalEvent],
    placebo_bull: list[EvalEvent],
    old_buy_all: list[EvalEvent],
    old_buy_tpb2: list[EvalEvent],
    old_sell_all: list[EvalEvent],
    old_sell_tpb2: list[EvalEvent],
    stock_days: int,
    cost_dec: float,
    has_old_1m: bool,
    has_index: bool = False,
) -> dict:
    def _group_block(evts: list[EvalEvent]) -> dict:
        n_emitted = len(evts)
        return {
            'n_emitted': n_emitted,
            'count': n_emitted,
            'events_per_stock_day': round(n_emitted / stock_days, 4) if stock_days > 0 else None,
            'intraday_2h': _day_cluster_stats(evts, 'ret_2h', cost_dec),
            'intraday_close': _day_cluster_stats(evts, 'ret_close', cost_dec),
            'mfe_mae': _mfe_mae_summary(evts),
            'day_1': _day_cluster_stats(evts, 'ret_1d', cost_dec),
            'day_3': _day_cluster_stats(evts, 'ret_3d', cost_dec),
            'day_5': _day_cluster_stats(evts, 'ret_5d', cost_dec),
            'sim_2r_1r': _sim_r_summary(evts),
        }

    # Cohort C: Warning forward long returns vs bullish forward long returns
    warn_ext = [e for e in mtf_warn if e.state == 'EXTENDED_WARN']
    warn_brk = [e for e in mtf_warn if e.state == 'BREAKDOWN_RISK']

    cohort_c = {
        'warn_n_emitted': len(mtf_warn),
        'warn_count': len(mtf_warn),
        'warn_events_per_stock_day': round(len(mtf_warn) / stock_days, 4) if stock_days > 0 else None,
        'extended_warn_count': len(warn_ext),
        'breakdown_risk_count': len(warn_brk),
    }
    for horizon_name, attr in (('to_close', 'ret_close'), ('day_1', 'ret_1d'), ('day_3', 'ret_3d')):
        w_vals = [getattr(e, attr) for e in mtf_warn if getattr(e, attr) is not None]
        b_vals = [getattr(e, attr) for e in mtf_bull if getattr(e, attr) is not None]
        ext_vals = [getattr(e, attr) for e in warn_ext if getattr(e, attr) is not None]
        brk_vals = [getattr(e, attr) for e in warn_brk if getattr(e, attr) is not None]
        w_mean = (sum(w_vals) / len(w_vals) * 1e4) if w_vals else None
        b_mean = (sum(b_vals) / len(b_vals) * 1e4) if b_vals else None
        paired = _paired_symbol_day_diff(mtf_warn, mtf_bull, attr, 0.0, 0.0)
        cohort_c[horizon_name] = {
            'warn_n': len(w_vals),
            'bull_n': len(b_vals),
            'warn_mean_bp': round(w_mean, 2) if w_mean is not None else None,
            'bull_mean_bp': round(b_mean, 2) if b_mean is not None else None,
            'warn_minus_bull_bp': round(w_mean - b_mean, 2) if (w_mean is not None and b_mean is not None) else None,
            'extended_warn_mean_bp': round(sum(ext_vals) / len(ext_vals) * 1e4, 2) if ext_vals else None,
            'breakdown_risk_mean_bp': round(sum(brk_vals) / len(brk_vals) * 1e4, 2) if brk_vals else None,
            'paired_warn_minus_bull': paired,
        }

    vs_placebo = {
        'intraday_2h': _paired_symbol_day_diff(mtf_bull, placebo_bull, 'ret_2h', cost_dec, cost_dec),
        'intraday_close': _paired_symbol_day_diff(mtf_bull, placebo_bull, 'ret_close', cost_dec, cost_dec),
        'day_1': _paired_symbol_day_diff(mtf_bull, placebo_bull, 'ret_1d', cost_dec, cost_dec),
        'day_3': _paired_symbol_day_diff(mtf_bull, placebo_bull, 'ret_3d', cost_dec, cost_dec),
        'day_5': _paired_symbol_day_diff(mtf_bull, placebo_bull, 'ret_5d', cost_dec, cost_dec),
        'sim_2r_1r': _paired_symbol_day_diff(mtf_bull, placebo_bull, 'sim_r', 0.0, 0.0, is_r=True),
    }

    state_breakdown = {}
    for st in ('PULLBACK_TURN', 'BASE_BREAKOUT'):
        sub = [e for e in mtf_bull if e.state == st]
        state_breakdown[st] = _group_block(sub)

    out = {
        'stock_days': stock_days,
        'mtf_bull': _group_block(mtf_bull),
        'mtf_bull_by_state': state_breakdown,
        'placebo_bull': _group_block(placebo_bull),
        'mtf_bull_vs_placebo': vs_placebo,
        'cohort_c_warning_separation': cohort_c,
    }

    if has_index:
        up_evts = [e for e in mtf_bull if e.index_ret is not None and e.index_ret >= 0]
        dn_evts = [e for e in mtf_bull if e.index_ret is not None and e.index_ret < 0]
        out['index_regime_breakdown'] = {
            'index_up': _group_block(up_evts),
            'index_down': _group_block(dn_evts),
        }

    if has_old_1m:
        noise_ratio = (
            round(len(mtf_bull) / len(old_buy_all), 4)
            if len(old_buy_all) > 0
            else None
        )
        out['noise_ratio_bull_vs_old_1m_buy'] = noise_ratio
        out['old_1m_buy_all'] = _group_block(old_buy_all)
        out['old_1m_buy_tpb2'] = _group_block(old_buy_tpb2)
        out['old_1m_sell_all'] = _group_block(old_sell_all)
        out['old_1m_sell_tpb2'] = _group_block(old_sell_tpb2)
        out['mtf_bull_vs_old_1m_buy_all'] = {
            'intraday_2h': _paired_symbol_day_diff(mtf_bull, old_buy_all, 'ret_2h', cost_dec, cost_dec),
            'intraday_close': _paired_symbol_day_diff(mtf_bull, old_buy_all, 'ret_close', cost_dec, cost_dec),
            'day_1': _paired_symbol_day_diff(mtf_bull, old_buy_all, 'ret_1d', cost_dec, cost_dec),
            'day_3': _paired_symbol_day_diff(mtf_bull, old_buy_all, 'ret_3d', cost_dec, cost_dec),
            'day_5': _paired_symbol_day_diff(mtf_bull, old_buy_all, 'ret_5d', cost_dec, cost_dec),
            'sim_2r_1r': _paired_symbol_day_diff(mtf_bull, old_buy_all, 'sim_r', 0.0, 0.0, is_r=True),
        }
        out['mtf_bull_vs_old_1m_buy_tpb2'] = {
            'intraday_2h': _paired_symbol_day_diff(mtf_bull, old_buy_tpb2, 'ret_2h', cost_dec, cost_dec),
            'intraday_close': _paired_symbol_day_diff(mtf_bull, old_buy_tpb2, 'ret_close', cost_dec, cost_dec),
            'day_1': _paired_symbol_day_diff(mtf_bull, old_buy_tpb2, 'ret_1d', cost_dec, cost_dec),
            'day_3': _paired_symbol_day_diff(mtf_bull, old_buy_tpb2, 'ret_3d', cost_dec, cost_dec),
            'day_5': _paired_symbol_day_diff(mtf_bull, old_buy_tpb2, 'ret_5d', cost_dec, cost_dec),
            'sim_2r_1r': _paired_symbol_day_diff(mtf_bull, old_buy_tpb2, 'sim_r', 0.0, 0.0, is_r=True),
        }
    return out


# ---------------------------------------------------------------------------
# Per-symbol streaming evaluation
# ---------------------------------------------------------------------------

def _in_window(day: str, start_date: str | None, end_date: str | None) -> bool:
    if start_date and day < start_date:
        return False
    if end_date and day > end_date:
        return False
    return True


def _deterministic_seed(base_seed: int, code: str, day: str, k: int, tag: str = '') -> int:
    digest = hashlib.sha256(f'{base_seed}|{code}|{day}|{k}|{tag}'.encode('utf-8')).digest()
    return int.from_bytes(digest[:8], 'big')


def _validate_eval_tf(profile: radar.MarketProfile, input_tf: str, *, pre_aligned_cn: bool) -> int:
    tf_map = {'1m': 1, '5m': 5, '15m': 15}
    if input_tf not in tf_map:
        raise ValueError(f'Unsupported input_tf: {input_tf!r}')
    source_tf = tf_map[input_tf]
    if pre_aligned_cn:
        if profile.aux_mid_tf:
            radar.validate_timeframe_pair(profile.mid_tf, profile.aux_mid_tf)
        return source_tf
    radar.validate_timeframe_pair(source_tf, profile.mid_tf)
    radar.validate_timeframe_pair(source_tf, profile.low_tf)
    if profile.aux_mid_tf:
        radar.validate_timeframe_pair(source_tf, profile.aux_mid_tf)
    return source_tf


def evaluate_symbol(
    *,
    code: str,
    profile: radar.MarketProfile,
    input_tf: str,
    daily_bars: list[Bar],
    raw_bars: list[Bar] | None = None,
    low_bars: list[Bar] | None = None,
    mid_bars: list[Bar] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    seed: int = 20261122,
    smc_mod=None,
    index_ctx: IndexContext | None = None,
) -> dict:
    """Evaluate one symbol in streaming mode and return compact event lists + stock_days."""
    cost_dec = profile.cost_bp / 1e4
    pre_aligned_cn = raw_bars is None
    source_tf_int = _validate_eval_tf(profile, input_tf, pre_aligned_cn=pre_aligned_cn)

    if raw_bars is not None:
        if not daily_bars:
            daily_bars = radar.aggregate_daily_from_intraday(raw_bars, profile.market, source_tf=source_tf_int)
        mid_list = radar.resample_bars(raw_bars, profile.market, profile.mid_tf, source_tf=source_tf_int)
        low_list = radar.resample_bars(raw_bars, profile.market, profile.low_tf, source_tf=source_tf_int)
        aux_list = (
            radar.resample_bars(raw_bars, profile.market, profile.aux_mid_tf, source_tf=source_tf_int)
            if profile.aux_mid_tf
            else []
        )
        # Shared high-resolution continuous path stream (1m in 1m mode, 5m in 5m mode).
        path_bars = _filter_continuous_path_bars(raw_bars, profile, source_tf_int)
        path_tf = source_tf_int
    else:
        assert low_bars is not None and mid_bars is not None
        low_list = radar.resample_bars(low_bars, profile.market, profile.low_tf, source_tf=profile.low_tf)
        mid_list = radar.resample_bars(mid_bars, profile.market, profile.mid_tf, source_tf=profile.mid_tf)
        aux_list = (
            radar.resample_bars(mid_list, profile.market, profile.aux_mid_tf, source_tf=profile.mid_tf)
            if profile.aux_mid_tf
            else []
        )
        path_bars = low_list
        path_tf = profile.low_tf

    (
        day_end_idx,
        day_indices,
        calendar_days,
        calendar_day_to_idx,
        day_close_map,
        calendar_is_official,
        consec_ok,
        _complete_low_days,
    ) = _build_day_calendar(low_list, daily_bars, profile, profile.low_tf)

    path_time_to_idx = {b.time_key: idx for idx, b in enumerate(path_bars)}
    path_last_min: dict[str, int] = {}
    for b in path_bars:
        m = radar._parse_intraday_minute(b.time_key)
        if m is not None:
            path_last_min[b.day] = m
    valid_path_closes = _valid_session_close_minutes(profile.market, path_tf)
    complete_path_days = {d for d, m in path_last_min.items() if m in valid_path_closes}

    eval_days = sorted({b.day for b in low_list if _in_window(b.day, start_date, end_date)})

    # Stream snapshots one at a time without retaining full snapshot dicts in memory.
    long_ref_stops: list[float | None] = []
    mtf_bull: list[EvalEvent] = []
    mtf_warn: list[EvalEvent] = []
    bull_events_by_day: dict[str, list[EvalEvent]] = defaultdict(list)

    for i, snap in enumerate(
        radar.iter_replay_series(
            low_bars=low_list,
            mid_bars=mid_list,
            daily_bars=daily_bars,
            aux_mid_bars=aux_list,
            profile=profile,
            code=code,
        )
    ):
        long_ref_stops.append(snap['long_ref_stop'])
        day = snap['day']
        if not _in_window(day, start_date, end_date):
            continue
        if not snap['alert']:
            continue
        st = snap['state']
        if st in radar.BULL_ACTION_STATES:
            ev = _measure_event(
                code=code,
                state=st,
                bars_seq=low_list,
                sig_idx=i,
                direction=1,
                tf_minutes=profile.low_tf,
                cost_dec=cost_dec,
                day_end_idx=day_end_idx,
                calendar_days=calendar_days,
                calendar_day_to_idx=calendar_day_to_idx,
                day_close_map=day_close_map,
                calendar_is_official=calendar_is_official,
                consec_ok=consec_ok,
                path_bars=path_bars,
                path_time_to_idx=path_time_to_idx,
                complete_path_days=complete_path_days,
                stop_price=snap['long_ref_stop'],
                index_ctx=index_ctx,
            )
            mtf_bull.append(ev)
            bull_events_by_day[day].append(ev)
        elif st in radar.WARN_ACTION_STATES:
            # Record raw forward LONG return (direction=+1) for Cohort C separation.
            ev = _measure_event(
                code=code,
                state=st,
                bars_seq=low_list,
                sig_idx=i,
                direction=1,
                tf_minutes=profile.low_tf,
                cost_dec=cost_dec,
                day_end_idx=day_end_idx,
                calendar_days=calendar_days,
                calendar_day_to_idx=calendar_day_to_idx,
                day_close_map=day_close_map,
                calendar_is_official=calendar_is_official,
                consec_ok=consec_ok,
                path_bars=path_bars,
                path_time_to_idx=path_time_to_idx,
                complete_path_days=complete_path_days,
                stop_price=None,
                index_ctx=index_ctx,
            )
            mtf_warn.append(ev)

    # Horizon-matched seeded placebo control on same (symbol, trade_date) using long_ref_stop.
    placebo_bull: list[EvalEvent] = []
    bars_2h = max(1, 120 // profile.low_tf)
    for day, day_evts in sorted(bull_events_by_day.items()):
        idxs = day_indices.get(day, [])
        if not idxs:
            continue
        day_last = day_end_idx[day]
        elig_2h = [idx for idx in idxs if (idx + 1 + bars_2h) <= day_last]
        elig_close = [idx for idx in idxs if (idx + 1) < day_last]
        elig_entry = [idx for idx in idxs if (idx + 1) <= day_last]

        for k, sig_ev in enumerate(day_evts):
            p_ret_2h = None
            if sig_ev.ret_2h is not None and elig_2h:
                pick_2h = random.Random(_deterministic_seed(seed, code, day, k, '2h')).choice(elig_2h)
                e_2h = pick_2h + 1
                ep = low_list[e_2h].close
                if ep > 0:
                    p_ret_2h = low_list[e_2h + bars_2h].close / ep - 1.0

            p_ret_close = p_mfe = p_mae = None
            if sig_ev.ret_close is not None and elig_close:
                pick_cl = random.Random(_deterministic_seed(seed, code, day, k, 'close')).choice(elig_close)
                e_cl = pick_cl + 1
                ep = low_list[e_cl].close
                if ep > 0:
                    p_ret_close = low_list[day_last].close / ep - 1.0
                    fut = low_list[e_cl + 1:day_last + 1]
                    p_mfe = max(0.0, max(b.high for b in fut) / ep - 1.0)
                    p_mae = max(0.0, 1.0 - min(b.low for b in fut) / ep)

            p_ret_1d = p_ret_3d = p_ret_5d = None
            p_sim_r = None
            p_censored = False
            p_time_key = sig_ev.time_key
            p_has_entry = False
            if sig_ev.has_entry and elig_entry:
                pick_sw = random.Random(_deterministic_seed(seed, code, day, k, 'swing')).choice(elig_entry)
                p_time_key = low_list[pick_sw].time_key
                e_sw = pick_sw + 1
                ep = low_list[e_sw].close
                if ep > 0:
                    p_has_entry = True
                    p_ret_1d = _advance_calendar_return(
                        day, 1, ep, 1, calendar_days, calendar_day_to_idx,
                        day_close_map, calendar_is_official, consec_ok,
                    )
                    p_ret_3d = _advance_calendar_return(
                        day, 3, ep, 1, calendar_days, calendar_day_to_idx,
                        day_close_map, calendar_is_official, consec_ok,
                    )
                    p_ret_5d = _advance_calendar_return(
                        day, 5, ep, 1, calendar_days, calendar_day_to_idx,
                        day_close_map, calendar_is_official, consec_ok,
                    )
                    p_stop = long_ref_stops[pick_sw]
                    p_path_idx = path_time_to_idx.get(low_list[e_sw].time_key)
                    p_sim_r, p_censored = _simulate_2r_1r(
                        path_bars, p_path_idx, day, ep, p_stop, cost_dec,
                        calendar_day_to_idx, complete_path_days,
                    )

            placebo_bull.append(
                EvalEvent(
                    code=code,
                    day=day,
                    time_key=p_time_key,
                    state='PLACEBO',
                    has_entry=p_has_entry,
                    ret_2h=p_ret_2h,
                    ret_close=p_ret_close,
                    mfe=p_mfe,
                    mae=p_mae,
                    ret_1d=p_ret_1d,
                    ret_3d=p_ret_3d,
                    ret_5d=p_ret_5d,
                    sim_r=p_sim_r,
                    sim_r_censored=p_censored,
                    index_ret=sig_ev.index_ret,
                )
            )

    # Old 1m smc_watch.py baseline (1m mode only), sharing exact same 1m path_bars for 2R/1R.
    old_buy_all: list[EvalEvent] = []
    old_buy_tpb2: list[EvalEvent] = []
    old_sell_all: list[EvalEvent] = []
    old_sell_tpb2: list[EvalEvent] = []

    if input_tf == '1m' and raw_bars is not None and smc_mod is not None:
        tick_fn = smc_mod.us_tick if profile.market == 'US' else (
            smc_mod.a_tick if profile.market == 'CN' else smc_mod.hk_tick
        )
        # Match smc_watch.closed_session cutoffs: HK < 16:00, US 09:31..16:00
        m1_smc = [
            b for b in raw_bars
            if radar._parse_intraday_minute(b.time_key) is not None
            and (profile.market != 'HK' or b.time_key[11:16] < '16:00')
            and (profile.market != 'US' or '09:31' <= b.time_key[11:16] <= '16:00')
        ]
        m1_day_end: dict[str, int] = {}
        m1_day_indices: dict[str, list[int]] = defaultdict(list)
        for idx, b in enumerate(m1_smc):
            m1_day_end[b.day] = idx
            m1_day_indices[b.day].append(idx)

        for day in eval_days:
            idxs = m1_day_indices.get(day)
            if not idxs:
                continue
            day_start = idxs[0]
            day_bars_tuples = [
                (b.time_key, b.open, b.high, b.low, b.close, b.volume)
                for b in m1_smc[day_start:idxs[-1] + 1]
            ]
            ms, _d = smc_mod.marks(day_bars_tuples, tick=tick_fn)
            for m in ms:
                abs_idx = day_start + m['i']
                side = m['side']
                direction = 1 if side == 'BUY' else -1
                ev = _measure_event(
                    code=code,
                    state=side,
                    bars_seq=m1_smc,
                    sig_idx=abs_idx,
                    direction=direction,
                    tf_minutes=1,
                    cost_dec=cost_dec,
                    day_end_idx=m1_day_end,
                    calendar_days=calendar_days,
                    calendar_day_to_idx=calendar_day_to_idx,
                    day_close_map=day_close_map,
                    calendar_is_official=calendar_is_official,
                    consec_ok=consec_ok,
                    path_bars=path_bars,
                    path_time_to_idx=path_time_to_idx,
                    complete_path_days=complete_path_days,
                    stop_price=m.get('stop') if direction > 0 else None,
                    index_ctx=index_ctx,
                )
                if side == 'BUY':
                    old_buy_all.append(ev)
                    if not m['coarse']:
                        old_buy_tpb2.append(ev)
                else:
                    old_sell_all.append(ev)
                    if not m['coarse']:
                        old_sell_tpb2.append(ev)

    return {
        'code': code,
        'stock_days': len(eval_days),
        'mtf_bull': mtf_bull,
        'mtf_warn': mtf_warn,
        'placebo_bull': placebo_bull,
        'old_buy_all': old_buy_all,
        'old_buy_tpb2': old_buy_tpb2,
        'old_sell_all': old_sell_all,
        'old_sell_tpb2': old_sell_tpb2,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description='W36 MTF Radar streaming evaluator.')
    p.add_argument('--market', required=True, choices=('hk', 'us', 'cn'))
    p.add_argument('--bars-file', type=Path, help='Multi-symbol CSV/CSV.gz (e.g. hk/bars_1m.csv.gz)')
    p.add_argument('--bars-dir', type=Path, help='Per-symbol CSV/CSV.gz directory (US k1m/k5m or CN)')
    p.add_argument('--daily-file', type=Path, help='Multi-symbol daily CSV/CSV.gz')
    p.add_argument('--daily-dir', type=Path, help='Per-symbol daily CSV/CSV.gz directory')
    p.add_argument('--index-file', type=Path, help='Optional index intraday CSV/CSV.gz for causal regime context')
    p.add_argument('--hk-low-tf', type=int, choices=(5, 15), default=None, help='HK low-TF (5 or 15)')
    p.add_argument('--input-tf', choices=('1m', '5m', '15m'), default=None, help='Input bar granularity')
    p.add_argument('--symbols', help='Comma-separated symbol filter')
    p.add_argument('--max-symbols', type=int, default=None, help='Maximum number of symbols to process')
    p.add_argument('--start-date', default=None, help='Inclusive start date YYYY-MM-DD for scoring')
    p.add_argument('--end-date', default=None, help='Inclusive end date YYYY-MM-DD for scoring')
    p.add_argument('--seed', type=int, default=20261122, help='Deterministic RNG seed for placebo')
    p.add_argument('--out', type=Path, required=True, help='Output JSON report path')
    return p


def main(argv: list[str] | None = None) -> int:
    t0 = time.time()
    args = build_arg_parser().parse_args(argv)
    mkt = args.market.upper()
    prof = radar.get_profile(mkt, hk_low_tf=args.hk_low_tf)

    if args.input_tf is not None:
        input_tf = args.input_tf
    elif mkt == 'CN':
        input_tf = '15m'
    else:
        input_tf = '1m'

    pre_aligned_cn = (mkt == 'CN' and input_tf == '15m')
    _validate_eval_tf(prof, input_tf, pre_aligned_cn=pre_aligned_cn)

    sym_filter = None
    if args.symbols:
        sym_filter = {_canonical_for_market(s, mkt) for s in args.symbols.split(',') if s.strip()}

    daily_map = (
        _load_daily_from_file(args.daily_file, mkt, sym_filter=sym_filter, index_code=prof.index_code)
        if args.daily_file
        else None
    )
    index_ctx = _load_index_context(args.index_file, mkt, prof.index_code) if args.index_file else None
    smc_mod = _load_smc_watch() if input_tf == '1m' else None

    pooled: dict[str, list[EvalEvent]] = {
        'mtf_bull': [],
        'mtf_warn': [],
        'placebo_bull': [],
        'old_buy_all': [],
        'old_buy_tpb2': [],
        'old_sell_all': [],
        'old_sell_tpb2': [],
    }
    total_stock_days = 0
    per_symbol_summary: dict[str, dict] = {}
    symbols_done: list[str] = []

    def _consume(res: dict) -> None:
        nonlocal total_stock_days
        code = res['code']
        symbols_done.append(code)
        total_stock_days += res['stock_days']
        for k in pooled:
            pooled[k].extend(res[k])
        per_symbol_summary[code] = _summarize_cohort(
            mtf_bull=res['mtf_bull'],
            mtf_warn=res['mtf_warn'],
            placebo_bull=res['placebo_bull'],
            old_buy_all=res['old_buy_all'],
            old_buy_tpb2=res['old_buy_tpb2'],
            old_sell_all=res['old_sell_all'],
            old_sell_tpb2=res['old_sell_tpb2'],
            stock_days=res['stock_days'],
            cost_dec=prof.cost_bp / 1e4,
            has_old_1m=(input_tf == '1m'),
            has_index=(index_ctx is not None),
        )

    if pre_aligned_cn:
        if not args.bars_dir:
            raise SystemExit('--bars-dir is required for CN 15m+60m mode')
        for code, m15, m60, day_bars in _iter_cn_dir_symbols(
            args.bars_dir, args.daily_dir, prof.index_code, sym_filter
        ):
            if args.max_symbols is not None and len(symbols_done) >= args.max_symbols:
                break
            if not day_bars:
                day_bars = _find_daily_for_code(code, daily_map, args.daily_dir)
            res = evaluate_symbol(
                code=code,
                profile=prof,
                input_tf='15m',
                daily_bars=day_bars,
                low_bars=m15,
                mid_bars=m60,
                start_date=args.start_date,
                end_date=args.end_date,
                seed=args.seed,
                index_ctx=index_ctx,
            )
            _consume(res)
            del m15, m60, day_bars, res
    else:
        if args.bars_file:
            stream = _iter_multi_symbol_file(args.bars_file, mkt, prof.index_code, sym_filter)
        elif args.bars_dir:
            stream = _iter_dir_symbols(args.bars_dir, mkt, prof.index_code, sym_filter)
        else:
            raise SystemExit('Provide either --bars-file or --bars-dir')

        for code, raw_bars in stream:
            if args.max_symbols is not None and len(symbols_done) >= args.max_symbols:
                break
            day_bars = _find_daily_for_code(code, daily_map, args.daily_dir)
            res = evaluate_symbol(
                code=code,
                profile=prof,
                input_tf=input_tf,
                daily_bars=day_bars,
                raw_bars=raw_bars,
                start_date=args.start_date,
                end_date=args.end_date,
                seed=args.seed,
                smc_mod=smc_mod,
                index_ctx=index_ctx,
            )
            _consume(res)
            del raw_bars, day_bars, res

    summary = _summarize_cohort(
        mtf_bull=pooled['mtf_bull'],
        mtf_warn=pooled['mtf_warn'],
        placebo_bull=pooled['placebo_bull'],
        old_buy_all=pooled['old_buy_all'],
        old_buy_tpb2=pooled['old_buy_tpb2'],
        old_sell_all=pooled['old_sell_all'],
        old_sell_tpb2=pooled['old_sell_tpb2'],
        stock_days=total_stock_days,
        cost_dec=prof.cost_bp / 1e4,
        has_old_1m=(input_tf == '1m'),
        has_index=(index_ctx is not None),
    )

    report = {
        'meta': {
            'market': prof.market,
            'input_tf': input_tf,
            'mid_tf': prof.mid_tf,
            'low_tf': prof.low_tf,
            'aux_mid_tf': prof.aux_mid_tf,
            'sma_5d_len': prof.sma_5d_len,
            'cost_bp': prof.cost_bp,
            'seed': args.seed,
            'start_date': args.start_date,
            'end_date': args.end_date,
            'index_file': str(args.index_file) if args.index_file else None,
            'symbols': symbols_done,
            'symbol_count': len(symbols_done),
            'elapsed_sec': round(time.time() - t0, 2),
        },
        'pooled': summary,
        'per_symbol': per_symbol_summary,
    }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')

    mb = summary['mtf_bull']
    c = summary['cohort_c_warning_separation']
    print(
        f"[{prof.market} {prof.mid_tf}m+{prof.low_tf}m | {input_tf}] "
        f"syms={len(symbols_done)} stock_days={total_stock_days} "
        f"bull={mb['n_emitted']} ({mb['events_per_stock_day']}/d) "
        f"close_net={mb['intraday_close']['net_mean_bp']}bp (n={mb['intraday_close']['n']}, hit={mb['intraday_close']['hit_rate']}) "
        f"+1d_net={mb['day_1']['net_mean_bp']}bp +3d_net={mb['day_3']['net_mean_bp']}bp "
        f"2R1R={mb['sim_2r_1r']['net_expectancy_r']}R (n={mb['sim_2r_1r']['n']}, cens={mb['sim_2r_1r']['censored_count']}) "
        f"warn_sep_close={c['to_close']['warn_minus_bull_bp']}bp "
        f"elapsed={report['meta']['elapsed_sec']}s -> {args.out}"
    )
    return 0


if __name__ == '__main__':
    sys.exit(main())
