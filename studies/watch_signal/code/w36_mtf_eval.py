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
from datetime import date, timedelta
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
    if radar._has_fractional_seconds(tk):
        return None
    if len(tk) != 10 and radar._parse_intraday_minute(tk) is None:
        return None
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
    dates_out: set[str] | None = None,
) -> dict[str, list[Bar]]:
    out: dict[str, list[Bar]] = defaultdict(list)
    with _open_text(path) as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            code_raw = row.get('code') or row.get('symbol') or ''
            if not code_raw:
                continue
            b = _parse_csv_row(row)
            if b is None:
                continue
            if dates_out is not None:
                dates_out.add(b.day)
            code = _canonical_for_market(code_raw, market)
            if index_code and code == index_code:
                continue
            if sym_filter is not None and code not in sym_filter:
                continue
            out[code].append(Bar(b.day, b.open, b.high, b.low, b.close, b.volume))
    for code in out:
        out[code].sort(key=lambda x: x.time_key)
    return out


def _collect_dir_daily_dates(daily_dir: Path, *, cn_mode: bool = False) -> set[str]:
    """Collect all observed official daily dates across every daily file in a directory."""
    dates: set[str] = set()
    if cn_mode:
        files = sorted(list(daily_dir.glob('*_day.csv.gz')) + list(daily_dir.glob('*_day.csv')))
    else:
        files = sorted(list(daily_dir.glob('*.csv.gz')) + list(daily_dir.glob('*.csv')))
    for p in files:
        with _open_text(p) as fh:
            for row in csv.DictReader(fh):
                b = _parse_csv_row(row)
                if b is not None:
                    dates.add(b.day)
    return dates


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
            if radar._has_fractional_seconds(b.time_key):
                continue
            if len(b.time_key) != 10 and radar._parse_intraday_minute(b.time_key) is None:
                continue
            grouped[b.day].append(b)
        prev_close: float | None = None
        for d in sorted(grouped):
            seq = grouped[d]
            ref = prev_close if (prev_close is not None and prev_close > 0) else seq[0].open
            times = [b.time_key for b in seq]
            closes = [b.close for b in seq]
            self._by_day[d] = (times, closes, ref)
            prev_close = seq[-1].close

    @property
    def days(self) -> list[str]:
        return sorted(self._by_day)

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


def _load_index_context(path: Path, market: str, index_code: str) -> IndexContext | None:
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
    return IndexContext(bars) if bars else None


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


def _iter_multi_symbol_cn_files(
    bars_15m_path: Path,
    bars_60m_path: Path,
    index_code: str,
    sym_filter: set[str] | None,
    max_symbols: int | None = None,
):
    """Stream CN symbols from unified multi-symbol 7-column bars_15m + bars_60m CSVs.

    Filters symbols via `sym_filter` and `max_symbols` BEFORE reading/buffering
    all 60m bars to stay strictly within 4GB VPS memory limits.
    """
    if max_symbols is not None and max_symbols <= 0:
        return
    # Lightweight symbol-only pass on bars_15m_path so max_symbols counts only
    # symbols with >= 1 valid parsed 15m bar without buffering 15m bars in RAM.
    avail_15m: set[str] = set()
    with _open_text(bars_15m_path) as fh15:
        r15 = csv.DictReader(fh15)
        for row in r15:
            raw_c = row.get('code') or row.get('symbol') or ''
            if not raw_c:
                continue
            c = _canonical_for_market(raw_c, 'CN')
            if c in avail_15m or c == index_code:
                continue
            if sym_filter is not None and c not in sym_filter:
                continue
            if _parse_csv_row(row) is not None:
                avail_15m.add(c)
    if not avail_15m:
        return

    m60_map: dict[str, list[Bar]] = {}
    seen_60: set[str] = set()
    with _open_text(bars_60m_path) as fh:
        reader = csv.DictReader(fh)
        for raw_code, rows in itertools.groupby(reader, lambda r: r.get('code') or r.get('symbol') or ''):
            if not raw_code:
                continue
            code = _canonical_for_market(raw_code, 'CN')
            if code in seen_60:
                raise ValueError(f'Non-contiguous symbol {code} in {bars_60m_path}; sort by code first')
            seen_60.add(code)
            if code not in avail_15m:
                continue
            if max_symbols is not None and len(m60_map) >= max_symbols:
                break
            bars_60: list[Bar] = []
            for row in rows:
                b = _parse_csv_row(row)
                if b is not None:
                    bars_60.append(b)
            if bars_60:
                bars_60.sort(key=lambda x: x.time_key)
                m60_map[code] = bars_60

    if not m60_map:
        return
    effective_filter = set(m60_map)
    for code, m15 in _iter_multi_symbol_file(bars_15m_path, 'CN', index_code, effective_filter):
        m60 = m60_map.pop(code, [])
        if m15 and m60:
            yield code, m15, m60


def _pick_existing_csv(base_dir: Path, stem: str) -> Path | None:
    for ext in ('.csv.gz', '.csv'):
        cand = base_dir / f'{stem}{ext}'
        if cand.is_file():
            return cand
    return None


def _resolve_pack_paths(pack_dir: Path, market: str, input_tf: str | None) -> dict:
    """Resolve unified dataset pack layout (`<pack-dir>/{hk,us,cn}/...`)."""
    mkt_lower = market.lower()
    mkt_dir = pack_dir / mkt_lower
    if not mkt_dir.is_dir():
        mkt_dir = pack_dir

    daily_file = _pick_existing_csv(mkt_dir, 'daily')
    resolved_tf = input_tf
    bars_file = None
    bars_60m_file = None

    if resolved_tf is not None:
        bars_file = _pick_existing_csv(mkt_dir, f'bars_{resolved_tf}')
    else:
        probe_order = ('15m', '1m', '5m') if mkt_lower == 'cn' else ('1m', '5m', '15m')
        for tf_cand in probe_order:
            cand = _pick_existing_csv(mkt_dir, f'bars_{tf_cand}')
            if cand is not None:
                resolved_tf = tf_cand
                bars_file = cand
                break

    if bars_file is None or resolved_tf is None:
        raise SystemExit(
            f'No bars_{{1m,5m,15m}}.csv(.gz) found in pack directory {mkt_dir} for market={market}'
        )

    if mkt_lower == 'cn' and resolved_tf == '15m':
        bars_60m_file = _pick_existing_csv(mkt_dir, 'bars_60m')
        if bars_60m_file is None:
            raise SystemExit(f'CN pack mode with 15m requires bars_60m.csv(.gz) in {mkt_dir}')

    index_file = (
        _pick_existing_csv(mkt_dir, f'index_{resolved_tf}')
        or _pick_existing_csv(mkt_dir, 'index_1m')
        or _pick_existing_csv(mkt_dir, 'index_5m')
        or _pick_existing_csv(mkt_dir, 'index_15m')
    )
    return {
        'mkt_dir': mkt_dir,
        'input_tf': resolved_tf,
        'bars_file': bars_file,
        'bars_60m_file': bars_60m_file,
        'daily_file': daily_file,
        'index_file': index_file,
    }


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
# Calendar, close validation, scheduled-minute horizons, and honest 2R/1R sim
# ---------------------------------------------------------------------------

def _scheduled_bar_minutes(
    market: str,
    tf_minutes: int,
    *,
    source_tf: int | None = None,
    half_day: bool = False,
) -> list[int]:
    """Exact scheduled bar end-minutes matching `mtf_radar.resample_bars`."""
    mkt = market.upper()
    prof = radar.get_profile(mkt)
    src = tf_minutes if source_tf is None else int(source_tf)
    if half_day:
        if mkt == 'US':
            sessions: tuple[tuple[int, int], ...] = ((571, 780),)
        elif mkt == 'HK':
            sessions = ((571, 720),)
        else:
            return []
    else:
        sessions = prof.sessions_for(src)

    mins: list[int] = []
    for s_start, s_end in sessions:
        anchor = s_start - 1
        slot = 0
        while True:
            b_start = s_start + slot * tf_minutes
            if b_start > s_end:
                break
            b_end = min(s_end, anchor + (slot + 1) * tf_minutes)
            first_m = anchor + slot * tf_minutes + src
            last_m = anchor + ((b_end - anchor) // src) * src
            if last_m >= first_m:
                mins.append(last_m)
            slot += 1
    return mins


def _valid_session_close_minutes(
    market: str,
    tf_minutes: int,
    source_tf: int | None = None,
) -> set[int]:
    """Scheduled full regular-session close minute (US 16:00, CN 15:00, HK 15:59/15:55).

    Without an exchange half-day calendar, truncated afternoon sessions (e.g. US 13:00
    or HK 12:00) are NEVER treated as valid session closes.
    """
    reg = _scheduled_bar_minutes(market, tf_minutes, source_tf=source_tf, half_day=False)
    return {reg[-1]} if reg else set()


def _has_missing_weekday(d_prev_str: str, d_next_str: str) -> bool:
    """Return True if any Mon..Fri weekday lies strictly between two ISO dates."""
    d0 = date.fromisoformat(d_prev_str)
    d1 = date.fromisoformat(d_next_str)
    gap = (d1 - d0).days
    if gap <= 0:
        return True
    if gap == 1:
        return False
    if gap >= 4:
        return True
    for k in range(1, gap):
        if (d0 + timedelta(days=k)).weekday() < 5:
            return True
    return False


def _regular_close_minute(
    market: str,
    tf_minutes: int,
    source_tf: int | None = None,
) -> int:
    reg = _scheduled_bar_minutes(market, tf_minutes, source_tf=source_tf, half_day=False)
    return reg[-1]


def _first_bar_minute(
    market: str,
    tf_minutes: int,
    source_tf: int | None = None,
) -> int:
    reg = _scheduled_bar_minutes(market, tf_minutes, source_tf=source_tf, half_day=False)
    return reg[0]


def _has_full_session_coverage(
    day_mins: list[int],
    market: str,
    tf_minutes: int,
    *,
    source_tf: int | None = None,
    allow_half_day: bool = True,
) -> bool:
    """True iff `day_mins` matches the complete scheduled regular (or half-day) bar grid."""
    reg = _scheduled_bar_minutes(market, tf_minutes, source_tf=source_tf, half_day=False)
    if day_mins == reg:
        return True
    if allow_half_day:
        half = _scheduled_bar_minutes(market, tf_minutes, source_tf=source_tf, half_day=True)
        if half and day_mins == half:
            return True
    return False


def _target_time_after_trading_minutes(
    entry_time_key: str,
    delta_minutes: int,
    market: str,
    *,
    source_tf: int = 1,
) -> str | None:
    """Return exact same-day timestamp `delta_minutes` scheduled trading minutes after entry.

    Advances strictly along the market's continuous regular trading minutes
    (skipping lunch breaks properly, never counting raw retained bars across gaps).
    """
    m = radar._parse_intraday_minute(entry_time_key)
    if m is None:
        return None
    prof = radar.get_profile(market)
    sessions = prof.sessions_for(source_tf)
    trading_mins = [
        mm
        for s_start, s_end in sessions
        for mm in range(s_start, s_end + 1)
    ]
    pos_map = {mm: i for i, mm in enumerate(trading_mins)}
    pos = pos_map.get(m)
    if pos is None:
        return None
    target_pos = pos + delta_minutes
    if target_pos >= len(trading_mins):
        return None
    tm = trading_mins[target_pos]
    return f'{entry_time_key[:10]} {tm // 60:02d}:{tm % 60:02d}:00'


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
    source_tf: int | None = None,
    market_calendar: list[str] | None = None,
    max_fallback_gap_days: int = 12,
):
    """Build per-day index maps and true market trading calendar preferring official closes.

    - Market trading calendar (`calendar_days`) is built from all observed daily
      dates in the dataset (`market_calendar`, including index daily/intraday dates
      and multi-symbol daily series) merged with official symbol daily dates.
      When an index daily series or >= 2 symbols' official daily series is provided,
      holidays are naturally absent for ALL symbols and the union of official daily
      dates is trusted as the true market trading calendar.
      Advancing `+k` trading days looks up exact `cal_idx + k`; if the symbol has NO
      official daily close on that exact target date, scoring returns `None` rather than
      skipping across a missing trading day.
    - ONLY in single-symbol isolated intraday-only fallback (no official daily/index
      calendar), consecutive dates are rejected whenever any weekday (Mon..Fri) is
      skipped between them (`_has_missing_weekday`).
    - Intraday fallback closes are ONLY used when NO official daily row exists for that
      date AND the intraday session reached its full scheduled regular close (e.g. US
      `16:00`, never a truncated `13:00` bar) with complete scheduled session coverage.
    """
    day_end_idx: dict[str, int] = {}
    day_indices: dict[str, list[int]] = defaultdict(list)
    seq_last_min: dict[str, int] = {}
    seq_day_mins: dict[str, list[int]] = defaultdict(list)

    for idx, b in enumerate(bars_seq):
        day_end_idx[b.day] = idx
        day_indices[b.day].append(idx)
        m = radar._parse_intraday_minute(b.time_key)
        if m is not None:
            seq_last_min[b.day] = m
            seq_day_mins[b.day].append(m)

    valid_close_mins = _valid_session_close_minutes(profile.market, seq_tf, source_tf=source_tf)
    complete_close_days = {d for d, m in seq_last_min.items() if m in valid_close_mins}

    official_map: dict[str, float] = {}
    for db in sorted(daily_bars, key=lambda x: x.day):
        if math.isfinite(db.close) and db.close > 0:
            official_map[db.day] = db.close

    if official_map:
        day_close_map = dict(official_map)
        max_off_day = max(official_map)
        # Only append intraday fallback close strictly after official daily history
        # when the session reached scheduled regular close AND has full session coverage.
        for d in sorted(day_end_idx):
            if d > max_off_day and _has_full_session_coverage(
                seq_day_mins[d], profile.market, seq_tf, source_tf=source_tf, allow_half_day=False
            ):
                day_close_map[d] = bars_seq[day_end_idx[d]].close
    else:
        # No official daily file: ONLY promote intraday sessions with full scheduled regular close.
        day_close_map = {
            d: bars_seq[day_end_idx[d]].close
            for d in sorted(day_end_idx)
            if _has_full_session_coverage(
                seq_day_mins[d], profile.market, seq_tf, source_tf=source_tf, allow_half_day=False
            )
        }

    if market_calendar:
        calendar_days = sorted(set(market_calendar) | set(day_close_map))
        calendar_is_official = True
    elif official_map:
        calendar_days = sorted(day_close_map)
        calendar_is_official = True
    else:
        calendar_days = sorted(day_close_map)
        calendar_is_official = False

    calendar_day_to_idx = {d: i for i, d in enumerate(calendar_days)}

    # In single-symbol isolated intraday-only fallback (no daily/index calendar),
    # reject any gap that skips a Mon..Fri weekday so missing sessions never jump.
    consec_ok: list[bool] = []
    if not calendar_is_official and len(calendar_days) >= 2:
        for i in range(len(calendar_days) - 1):
            consec_ok.append(not _has_missing_weekday(calendar_days[i], calendar_days[i + 1]))

    return (
        day_end_idx,
        day_indices,
        calendar_days,
        calendar_day_to_idx,
        day_close_map,
        calendar_is_official,
        consec_ok,
        complete_close_days,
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
    *,
    market: str = 'US',
    path_tf: int = 1,
    path_source_tf: int | None = None,
    calendar_is_official: bool = True,
) -> tuple[float | None, bool]:
    """Honest long 2R/1R barrier simulation walking forward on `path_bars`.

    Returns `(realized_r, censored)`:
    - Invalid/missing/micro-stop (`risk < entry_price * max(cost_dec, 1e-4)`): `(None, False)`.
    - Gap-through stop (`bar.open <= stop_price`): fills at `bar.open` (NOT `stop_price`).
    - Intrabar tie (same bar touches both stop and target): stop-first (`-1.0 - cost_r`).
    - Strictly checks bar-to-bar continuity ONLY along the active holding path up to the
      moment the trade resolves (stop hit, target hit, or 5-day exit):
        * Any missing expected intraday bar (e.g. `09:46` between `09:45` and `09:47`),
          truncated prior session before an overnight boundary, missing opening bar on a
          new session, or missing intervening market trading session BEFORE resolution
          returns `(None, True)` (`censored`).
        * Any gap AFTER the trade has already resolved NEVER retroactively censors it.
    """
    if stop_price is None or not math.isfinite(stop_price) or stop_price >= entry_price:
        return None, False
    risk = entry_price - stop_price
    if risk <= 0 or risk < entry_price * max(cost_dec, 1e-4):
        return None, False
    if path_entry_idx is None or path_entry_idx < 0 or path_entry_idx >= len(path_bars):
        return None, True
    entry_day_idx = calendar_day_to_idx.get(entry_day)

    sched_mins = _scheduled_bar_minutes(market, path_tf, source_tf=path_source_tf, half_day=False)
    min_to_slot = {m: i for i, m in enumerate(sched_mins)}
    reg_close_min = sched_mins[-1]
    valid_close_mins = _valid_session_close_minutes(market, path_tf, source_tf=path_source_tf)

    prev_min = radar._parse_intraday_minute(path_bars[path_entry_idx].time_key)
    if prev_min is None or prev_min not in min_to_slot:
        return None, True

    target = entry_price + 2.0 * risk
    cost_r = (cost_dec * entry_price) / risk
    end_day_idx = (entry_day_idx + max_hold_days) if entry_day_idx is not None else None

    post_bars_seen = 0
    last_close = entry_price
    prev_day_idx = entry_day_idx
    prev_day = entry_day

    for j in range(path_entry_idx + 1, len(path_bars)):
        b = path_bars[j]
        cur_min = radar._parse_intraday_minute(b.time_key)
        d_idx = calendar_day_to_idx.get(b.day)

        if b.day != prev_day:
            # If entry day was not on the multi-day calendar (e.g. intraday-only US
            # half-day ending 13:00), same-day hits already resolved above; crossing
            # overnight without a valid calendar day must censor cleanly.
            if prev_day_idx is None or end_day_idx is None:
                return None, True
            # First check if the trade ALREADY completed at the close of `end_day_idx`
            # (e.g. half-day close on day +5) BEFORE inspecting any gap on later days.
            if prev_day_idx == end_day_idx:
                if post_bars_seen > 0 and prev_min in valid_close_mins and prev_day in complete_path_days:
                    return ((last_close - entry_price) / risk) - cost_r, False
                return None, True
            # Still open across an overnight boundary: require exact next market session,
            # no missing weekday in intraday-only mode, complete prior session close,
            # and first scheduled bar of next session.
            if d_idx is None or d_idx != prev_day_idx + 1:
                return None, True
            if not calendar_is_official and _has_missing_weekday(prev_day, b.day):
                return None, True
            if prev_min not in valid_close_mins or prev_day not in complete_path_days:
                return None, True
            if cur_min is None or min_to_slot.get(cur_min) != 0:
                return None, True
        else:
            # Same-session continuity: require strictly consecutive scheduled bar slot.
            prev_slot = min_to_slot.get(prev_min)
            cur_slot = min_to_slot.get(cur_min) if cur_min is not None else None
            if prev_slot is None or cur_slot is None or cur_slot != prev_slot + 1:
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
        prev_day_idx = d_idx if d_idx is not None else prev_day_idx
        prev_day = b.day
        prev_min = cur_min

        # Immediately resolve once regular close of `end_day_idx` completes so any
        # gaps after `end_day_idx` are never inspected.
        if (
            end_day_idx is not None
            and prev_day_idx == end_day_idx
            and prev_min == reg_close_min
            and prev_day in complete_path_days
        ):
            return ((last_close - entry_price) / risk) - cost_r, False

    if post_bars_seen == 0:
        return None, True
    if (
        end_day_idx is not None
        and prev_day_idx == end_day_idx
        and prev_min in valid_close_mins
        and prev_day in complete_path_days
    ):
        return ((last_close - entry_price) / risk) - cost_r, False
    return None, True


def _resolve_swing_entry(
    bars_seq: list[Bar],
    sig_idx: int,
    day_end_idx: dict[str, int],
    calendar_day_to_idx: dict[str, int],
    first_bar_min: int,
    reg_close_min: int | None = None,
    calendar_is_official: bool = True,
) -> tuple[int, Bar, str, bool] | None:
    """Resolve next-completed-bar entry for same-day intraday vs close-of-session swing.

    Returns `(entry_idx, entry_bar, entry_day, is_same_day)` or `None`:
    - When `sig_idx < day_end_idx[day]`: enters on same-day `bars_seq[sig_idx + 1]`.
    - When `sig_idx == day_end_idx[day]` (closing bar): allows next-completed-bar swing
      entry ONLY when `sig_bar` is actually the scheduled regular closing bar of its
      session (`sig_min == reg_close_min`, never a truncated `10:15` or `13:00` bar),
      entering on the immediately following market trading day's first continuous bar
      (`cal_idx(next_day) == cal_idx(day) + 1`, skipping any pre-open/opening-auction
      rows such as HK `09:30` to land on `first_bar_min`, e.g. `09:31`).
    """
    sig_bar = bars_seq[sig_idx]
    day = sig_bar.day
    day_last = day_end_idx[day]
    e_idx = sig_idx + 1
    if e_idx <= day_last:
        eb = bars_seq[e_idx]
        if eb.close > 0:
            return e_idx, eb, day, True
        return None
    # Close-of-session signal: require actual scheduled closing bar before next-day entry.
    sig_min = radar._parse_intraday_minute(sig_bar.time_key)
    if reg_close_min is not None and sig_min != reg_close_min:
        return None
    if e_idx < len(bars_seq):
        d_idx = calendar_day_to_idx.get(day)
        if d_idx is None:
            return None
        next_day = bars_seq[e_idx].day
        nd_idx = calendar_day_to_idx.get(next_day)
        if nd_idx != d_idx + 1:
            return None
        if not calendar_is_official and _has_missing_weekday(day, next_day):
            return None
        # Skip opening-auction rows (e.g. HK 1m 09:30) on next_day to land on first continuous bar.
        scan = e_idx
        while scan < len(bars_seq) and bars_seq[scan].day == next_day:
            nm = radar._parse_intraday_minute(bars_seq[scan].time_key)
            if nm is not None and nm < first_bar_min:
                scan += 1
                continue
            if nm == first_bar_min and bars_seq[scan].close > 0:
                return scan, bars_seq[scan], next_day, False
            break
    return None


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
    market: str = 'US',
    source_tf: int = 1,
    path_tf: int = 1,
    bars_time_to_idx: dict[str, int] | None = None,
    complete_seq_days: set[str] | None = None,
) -> EvalEvent:
    """Measure one emitted event without ever dropping close-of-session emissions."""
    sig_bar = bars_seq[sig_idx]
    day = sig_bar.day
    idx_ret = index_ctx.intraday_return_at(day, sig_bar.time_key) if index_ctx is not None else None
    day_last = day_end_idx[day]
    first_bar_min = _first_bar_minute(market, tf_minutes, source_tf=source_tf)
    reg_close_min = _regular_close_minute(market, tf_minutes, source_tf=source_tf)

    resolved = _resolve_swing_entry(
        bars_seq, sig_idx, day_end_idx, calendar_day_to_idx, first_bar_min,
        reg_close_min=reg_close_min, calendar_is_official=calendar_is_official,
    )
    if resolved is None:
        return EvalEvent(
            code=code, day=day, time_key=sig_bar.time_key, state=state,
            has_entry=False, ret_2h=None, ret_close=None, mfe=None, mae=None,
            ret_1d=None, ret_3d=None, ret_5d=None, sim_r=None, sim_r_censored=False,
            index_ret=idx_ret,
        )

    e_idx, entry_bar, entry_day, is_same_day = resolved
    entry_px = entry_bar.close

    # Same-day intraday horizons (+2h and to_close / MFE / MAE) require same-day entry.
    ret_2h = None
    ret_close = None
    mfe = None
    mae = None
    if is_same_day:
        if bars_time_to_idx is None:
            bars_time_to_idx = {b.time_key: i for i, b in enumerate(bars_seq)}
        target_2h_tk = _target_time_after_trading_minutes(
            entry_bar.time_key, 120, market, source_tf=source_tf
        )
        if target_2h_tk is not None:
            idx_2h = bars_time_to_idx.get(target_2h_tk)
            if idx_2h is not None and idx_2h <= day_last:
                ret_2h = direction * (bars_seq[idx_2h].close / entry_px - 1.0)

        # to_close requires BOTH >0 bars left after entry AND that the session reached scheduled close.
        session_reached_close = (
            day in complete_seq_days
            if complete_seq_days is not None
            else (
                radar._parse_intraday_minute(bars_seq[day_last].time_key)
                in _valid_session_close_minutes(market, tf_minutes, source_tf=source_tf)
            )
        )
        if e_idx < day_last and session_reached_close:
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

    # Multi-day swing horizons (+1d, +3d, +5d, 2R/1R) support both same-day and next-open entry.
    ret_1d = _advance_calendar_return(
        entry_day, 1, entry_px, direction, calendar_days, calendar_day_to_idx,
        day_close_map, calendar_is_official, consec_ok,
    )
    ret_3d = _advance_calendar_return(
        entry_day, 3, entry_px, direction, calendar_days, calendar_day_to_idx,
        day_close_map, calendar_is_official, consec_ok,
    )
    ret_5d = _advance_calendar_return(
        entry_day, 5, entry_px, direction, calendar_days, calendar_day_to_idx,
        day_close_map, calendar_is_official, consec_ok,
    )

    if direction > 0:
        path_e_idx = path_time_to_idx.get(entry_bar.time_key)
        sim_r, sim_r_censored = _simulate_2r_1r(
            path_bars, path_e_idx, entry_day, entry_px, stop_price, cost_dec,
            calendar_day_to_idx, complete_path_days,
            market=market, path_tf=path_tf, path_source_tf=source_tf,
            calendar_is_official=calendar_is_official,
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
    market_calendar: list[str] | None = None,
) -> dict:
    """Evaluate one symbol in streaming mode and return compact event lists + stock_days."""
    cost_dec = profile.cost_bp / 1e4
    pre_aligned_cn = raw_bars is None
    source_tf_int = _validate_eval_tf(profile, input_tf, pre_aligned_cn=pre_aligned_cn)

    official_daily_bars = list(daily_bars)
    replay_daily_bars = list(daily_bars)
    if raw_bars is not None:
        if not replay_daily_bars:
            replay_daily_bars = radar.aggregate_daily_from_intraday(
                raw_bars, profile.market, source_tf=source_tf_int, require_complete=True
            )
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
        low_source_tf = source_tf_int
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
        low_source_tf = profile.low_tf

    (
        day_end_idx,
        day_indices,
        calendar_days,
        calendar_day_to_idx,
        day_close_map,
        calendar_is_official,
        consec_ok,
        complete_low_days,
    ) = _build_day_calendar(
        low_list,
        official_daily_bars,
        profile,
        profile.low_tf,
        source_tf=low_source_tf,
        market_calendar=market_calendar,
    )
    low_time_to_idx = {b.time_key: idx for idx, b in enumerate(low_list)}

    path_time_to_idx = {b.time_key: idx for idx, b in enumerate(path_bars)}
    path_last_min: dict[str, int] = {}
    for b in path_bars:
        m = radar._parse_intraday_minute(b.time_key)
        if m is not None:
            path_last_min[b.day] = m
    valid_path_closes = _valid_session_close_minutes(profile.market, path_tf, source_tf=low_source_tf)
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
            daily_bars=replay_daily_bars,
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
                market=profile.market,
                source_tf=low_source_tf,
                path_tf=path_tf,
                bars_time_to_idx=low_time_to_idx,
                complete_seq_days=complete_low_days,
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
                market=profile.market,
                source_tf=low_source_tf,
                path_tf=path_tf,
                bars_time_to_idx=low_time_to_idx,
                complete_seq_days=complete_low_days,
            )
            mtf_warn.append(ev)

    # Horizon-matched seeded placebo control on same (symbol, trade_date) using long_ref_stop.
    placebo_bull: list[EvalEvent] = []
    first_low_min = _first_bar_minute(profile.market, profile.low_tf, source_tf=low_source_tf)
    reg_low_close_min = _regular_close_minute(profile.market, profile.low_tf, source_tf=low_source_tf)
    for day, day_evts in sorted(bull_events_by_day.items()):
        idxs = day_indices.get(day, [])
        if not idxs:
            continue
        day_last = day_end_idx[day]
        day_has_close = day in complete_low_days

        elig_2h: list[tuple[int, int]] = []
        for idx in idxs:
            e_idx = idx + 1
            if e_idx <= day_last and low_list[e_idx].close > 0:
                t_2h = _target_time_after_trading_minutes(
                    low_list[e_idx].time_key, 120, profile.market, source_tf=low_source_tf
                )
                if t_2h is not None:
                    j_2h = low_time_to_idx.get(t_2h)
                    if j_2h is not None and j_2h <= day_last:
                        elig_2h.append((idx, j_2h))

        elig_close = (
            [idx for idx in idxs if (idx + 1) < day_last and low_list[idx + 1].close > 0]
            if day_has_close
            else []
        )

        # Pre-resolve swing entries for all bars on `day` (including closing bar -> next open).
        swing_resolved: list[tuple[int, Bar, str]] = []
        for idx in idxs:
            res_sw = _resolve_swing_entry(
                low_list, idx, day_end_idx, calendar_day_to_idx, first_low_min,
                reg_close_min=reg_low_close_min, calendar_is_official=calendar_is_official,
            )
            if res_sw is not None:
                _e_idx, sw_bar, sw_day, _is_same = res_sw
                swing_resolved.append((idx, sw_bar, sw_day))

        need_1d = any(ev.ret_1d is not None for ev in day_evts)
        need_3d = any(ev.ret_3d is not None for ev in day_evts)
        need_5d = any(ev.ret_5d is not None for ev in day_evts)
        need_2r = any(ev.sim_r is not None and not ev.sim_r_censored for ev in day_evts)

        elig_1d: list[tuple[int, float]] = []
        elig_3d: list[tuple[int, float]] = []
        elig_5d: list[tuple[int, float]] = []
        elig_2r: list[tuple[int, float]] = []

        for idx, sw_bar, sw_day in swing_resolved:
            ep = sw_bar.close
            if need_1d:
                r1 = _advance_calendar_return(
                    sw_day, 1, ep, 1, calendar_days, calendar_day_to_idx,
                    day_close_map, calendar_is_official, consec_ok,
                )
                if r1 is not None:
                    elig_1d.append((idx, r1))
            if need_3d:
                r3 = _advance_calendar_return(
                    sw_day, 3, ep, 1, calendar_days, calendar_day_to_idx,
                    day_close_map, calendar_is_official, consec_ok,
                )
                if r3 is not None:
                    elig_3d.append((idx, r3))
            if need_5d:
                r5 = _advance_calendar_return(
                    sw_day, 5, ep, 1, calendar_days, calendar_day_to_idx,
                    day_close_map, calendar_is_official, consec_ok,
                )
                if r5 is not None:
                    elig_5d.append((idx, r5))
            if need_2r:
                p_stop = long_ref_stops[idx]
                if (
                    p_stop is not None
                    and math.isfinite(p_stop)
                    and p_stop < ep
                    and (ep - p_stop) >= ep * max(cost_dec, 1e-4)
                ):
                    p_path_idx = path_time_to_idx.get(sw_bar.time_key)
                    r_val, r_cens = _simulate_2r_1r(
                        path_bars, p_path_idx, sw_day, ep, p_stop, cost_dec,
                        calendar_day_to_idx, complete_path_days,
                        market=profile.market, path_tf=path_tf, path_source_tf=low_source_tf,
                        calendar_is_official=calendar_is_official,
                    )
                    if r_val is not None and not r_cens:
                        elig_2r.append((idx, r_val))

        for k, sig_ev in enumerate(day_evts):
            p_ret_2h = None
            if sig_ev.ret_2h is not None and elig_2h:
                pick_2h, j_2h = random.Random(_deterministic_seed(seed, code, day, k, '2h')).choice(elig_2h)
                ep = low_list[pick_2h + 1].close
                p_ret_2h = low_list[j_2h].close / ep - 1.0

            p_ret_close = p_mfe = p_mae = None
            if sig_ev.ret_close is not None and elig_close:
                pick_cl = random.Random(_deterministic_seed(seed, code, day, k, 'close')).choice(elig_close)
                e_cl = pick_cl + 1
                ep = low_list[e_cl].close
                p_ret_close = low_list[day_last].close / ep - 1.0
                fut = low_list[e_cl + 1:day_last + 1]
                p_mfe = max(0.0, max(b.high for b in fut) / ep - 1.0)
                p_mae = max(0.0, 1.0 - min(b.low for b in fut) / ep)

            p_ret_1d = None
            p_ret_3d = None
            p_ret_5d = None
            p_sim_r = None
            p_censored = False
            p_time_key = sig_ev.time_key
            p_has_entry = False

            if sig_ev.has_entry and swing_resolved:
                pick_sw_idx, _sw_b, _sw_d = random.Random(
                    _deterministic_seed(seed, code, day, k, 'swing')
                ).choice(swing_resolved)
                p_time_key = low_list[pick_sw_idx].time_key
                p_has_entry = True
                if sig_ev.ret_1d is not None and elig_1d:
                    _i1, p_ret_1d = random.Random(
                        _deterministic_seed(seed, code, day, k, '1d')
                    ).choice(elig_1d)
                if sig_ev.ret_3d is not None and elig_3d:
                    _i3, p_ret_3d = random.Random(
                        _deterministic_seed(seed, code, day, k, '3d')
                    ).choice(elig_3d)
                if sig_ev.ret_5d is not None and elig_5d:
                    _i5, p_ret_5d = random.Random(
                        _deterministic_seed(seed, code, day, k, '5d')
                    ).choice(elig_5d)
                # Strictly match placebo 2R/1R ONLY when real event has valid non-censored 2R/1R.
                if sig_ev.sim_r is not None and not sig_ev.sim_r_censored and elig_2r:
                    _i2r, p_sim_r = random.Random(
                        _deterministic_seed(seed, code, day, k, '2r1r')
                    ).choice(elig_2r)
                    p_censored = False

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
        m1_last_min: dict[str, int] = {}
        m1_time_to_idx: dict[str, int] = {}
        for idx, b in enumerate(m1_smc):
            m1_day_end[b.day] = idx
            m1_day_indices[b.day].append(idx)
            m1_time_to_idx[b.time_key] = idx
            mm = radar._parse_intraday_minute(b.time_key)
            if mm is not None:
                m1_last_min[b.day] = mm
        valid_m1_closes = _valid_session_close_minutes(profile.market, 1, source_tf=1)
        m1_complete_days = {d for d, mm in m1_last_min.items() if mm in valid_m1_closes}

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
                    market=profile.market,
                    source_tf=1,
                    path_tf=path_tf,
                    bars_time_to_idx=m1_time_to_idx,
                    complete_seq_days=m1_complete_days,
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
    p.add_argument(
        '--pack-dir',
        type=Path,
        help='Unified dataset pack dir (<pack-dir>/{hk,us,cn}/daily.csv.gz + bars_*.csv.gz)',
    )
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
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.pack_dir is not None:
        conflicts = [
            flag
            for flag, val in (
                ('--bars-dir', args.bars_dir),
                ('--bars-file', args.bars_file),
                ('--daily-dir', args.daily_dir),
                ('--daily-file', args.daily_file),
            )
            if val is not None
        ]
        if conflicts:
            parser.error(f"--pack-dir cannot be combined with {', '.join(conflicts)}")
    mkt = args.market.upper()
    prof = radar.get_profile(mkt, hk_low_tf=args.hk_low_tf)

    bars_file = args.bars_file
    bars_dir = args.bars_dir
    bars_60m_file: Path | None = None
    daily_file = args.daily_file
    daily_dir = args.daily_dir
    index_file = args.index_file

    if args.pack_dir is not None:
        pack = _resolve_pack_paths(args.pack_dir, mkt, args.input_tf)
        input_tf = pack['input_tf']
        if bars_file is None:
            bars_file = pack['bars_file']
        bars_60m_file = pack['bars_60m_file']
        if daily_file is None and daily_dir is None:
            daily_file = pack['daily_file']
        if index_file is None:
            index_file = pack['index_file']
    elif args.input_tf is not None:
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

    # Build true market trading calendar from ALL observed daily dates (index + all symbols).
    market_cal_dates: set[str] = set()
    daily_map = (
        _load_daily_from_file(
            daily_file,
            mkt,
            sym_filter=sym_filter,
            index_code=prof.index_code,
            dates_out=market_cal_dates,
        )
        if daily_file
        else None
    )
    if daily_dir is not None:
        market_cal_dates.update(_collect_dir_daily_dates(daily_dir, cn_mode=pre_aligned_cn))
    elif pre_aligned_cn and bars_dir is not None:
        market_cal_dates.update(_collect_dir_daily_dates(bars_dir, cn_mode=True))

    index_ctx = _load_index_context(index_file, mkt, prof.index_code) if index_file else None
    if index_ctx is None and args.pack_dir is not None and bars_file is not None:
        # In unified packs, index rows may live inside bars_{1m,5m,15m}.csv.gz itself.
        index_ctx = _load_index_context(bars_file, mkt, prof.index_code)
        if index_ctx is not None:
            index_file = bars_file
    if index_ctx is not None:
        market_cal_dates.update(index_ctx.days)

    market_calendar = sorted(market_cal_dates) if market_cal_dates else None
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
        if bars_60m_file is not None and bars_file is not None:
            for code, m15, m60 in _iter_multi_symbol_cn_files(
                bars_file, bars_60m_file, prof.index_code, sym_filter,
                max_symbols=args.max_symbols,
            ):
                if args.max_symbols is not None and len(symbols_done) >= args.max_symbols:
                    break
                day_bars = _find_daily_for_code(code, daily_map, daily_dir)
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
                    market_calendar=market_calendar,
                )
                _consume(res)
                del m15, m60, day_bars, res
        elif bars_dir is not None:
            for code, m15, m60, day_bars in _iter_cn_dir_symbols(
                bars_dir, daily_dir, prof.index_code, sym_filter
            ):
                if args.max_symbols is not None and len(symbols_done) >= args.max_symbols:
                    break
                if not day_bars:
                    day_bars = _find_daily_for_code(code, daily_map, daily_dir)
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
                    market_calendar=market_calendar,
                )
                _consume(res)
                del m15, m60, day_bars, res
        else:
            raise SystemExit('--pack-dir or --bars-dir is required for CN 15m+60m mode')
    else:
        if bars_file is not None:
            stream = _iter_multi_symbol_file(bars_file, mkt, prof.index_code, sym_filter)
        elif bars_dir is not None:
            stream = _iter_dir_symbols(bars_dir, mkt, prof.index_code, sym_filter)
        else:
            raise SystemExit('Provide --pack-dir, --bars-file, or --bars-dir')

        for code, raw_bars in stream:
            if args.max_symbols is not None and len(symbols_done) >= args.max_symbols:
                break
            day_bars = _find_daily_for_code(code, daily_map, daily_dir)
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
                market_calendar=market_calendar,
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
            'pack_dir': str(args.pack_dir) if args.pack_dir else None,
            'index_file': str(index_file) if index_file else None,
            'market_calendar_days': len(market_calendar) if market_calendar else 0,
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
