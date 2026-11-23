#!/usr/bin/env python3
"""Watch Signal Evaluation Standard v1 (`watch-eval-v1`).

Authoritative, unbiased, streaming evaluation engine for market-watch / MTF
intraday-to-swing signals (`watch/mtf_radar.py`, `watch/smc_watch.py`, and
future W37+ watch signal candidates).

Specification: `docs/WATCH_EVAL_STANDARD_CN.md`.
All frozen constants below are mirrored in the specification and verified by
`studies/watch_signal/tests/test_watch_eval.py`.
"""
from __future__ import annotations

import argparse
from bisect import bisect_left, bisect_right
from collections import defaultdict
import csv
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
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
if str(ROOT / 'watch') not in sys.path:
    sys.path.insert(0, str(ROOT / 'watch'))

import mtf_radar as radar  # noqa: E402
from mtf_radar import Bar  # noqa: E402

# ---------------------------------------------------------------------------
# Frozen Standard Constants (mirrored verbatim in docs/WATCH_EVAL_STANDARD_CN.md)
# ---------------------------------------------------------------------------

STANDARD_VERSION = 'watch-eval-v1'
DEFAULT_SEED = 20261123

# Honest causal execution model (fixed, non-tunable)
ENTRY_LATENCY_1M_BARS = 1             # 1m stream: enter at bar[sig_idx + ENTRY_LATENCY_1M_BARS].close
COARSE_OPEN_SLIPPAGE_BP = 2.0         # coarse 5m/15m stream: extra open fill slippage (bp)

# Market explicit round-trip cost (bp)
MARKET_COST_BP = {'US': 5.0, 'HK': 10.0, 'CN': 15.0}

# Intraday T-trade & symmetric Triple-Barrier parameters
INTRADAY_BARRIER_ATR_MULT = 1.0       # symmetric +/- 1.0 * ATR_eff
INTRADAY_MIN_BARRIER_PCT = 0.003      # 0.3% minimum barrier distance (no-ATR fallback = 0.6%)
INTRADAY_MIN_BARS_LEFT = 2            # require >= 2 scheduled low-TF bars left for same-day intraday T

# Multi-day Swing Trade parameters (scale-matched to 3-5d volatility)
SWING_MAX_HOLD_DAYS = 5               # maximum holding sessions after entry_day on session calendar
SWING_STOP_ATR_MULT = 1.5             # fallback/floor stop = 1.5 * mid_atr14 (0.75 * D1 ATR14)
SWING_MIN_RISK_PCT = 0.005            # 0.5% minimum risk distance (no-ATR TB fallback = 1.0%)
SWING_MAX_RISK_PCT = 0.12             # 12.0% maximum risk distance cap
SWING_TB_ATR_MULT = 1.5               # symmetric +/- 1.5 * ATR_eff multi-day triple-barrier

# Warning role evaluation thresholds
TAIL_DROP_FIXED_PCT = 0.03            # -3.0% fixed +3d drop threshold
TAIL_DROP_ATR_MULT = 1.5              # -1.5 * D1 ATR14 volatility-normalized +3d drop

# Econometric inference constants (canonical horizon keys match EntryEvent/WarnEvent attrs)
NW_LAGS_BY_HORIZON = {
    'ret_close': 0,
    'ret_1d': 1,
    'ret_3d': 3,
    'ret_5d': 5,
    'intraday_tb': 0,
    'swing_tb': 5,
    'intraday_trade': 0,
    'swing_trade': 5,
    'tail_3d': 3,
    'portfolio': 1,
}
BOOTSTRAP_DRAWS = 500
BOOTSTRAP_BLOCK_DAYS = 5

# Evidence sufficiency & Gate thresholds (W-G0 .. W-G8)
GATE_NULL_MAX_ABS_T = 2.0             # W-G0: zero-drift martingale self-audit |t| bound
ZERO_EPS_RET = 1e-12                  # Floating-point roundoff floor in return units (1e-8 bp)
ZERO_EPS_BP = 1e-8                    # Floating-point roundoff floor in bp (well below 1e-4 bp)
ZERO_EPS_R = 1e-12                    # Floating-point roundoff floor in R-multiples
GATE_MAX_NOISE_RATIO = 0.25           # W-G2: noise ratio <= 25% vs legacy 1m
GATE_MIN_EXCESS_NW_T = 1.5            # W-G3: synchronized benchmark excess NW-t >= 1.5
GATE_MIN_EXPECTANCY_R = 0.0           # W-G4: complete-trade net expectancy R > 0
GATE_MIN_PROFIT_FACTOR = 1.05         # W-G4: complete-trade profit factor >= 1.05
GATE_MAX_CENSORED_RATE = 0.20         # W-G4: censored trade fraction <= 20%
GATE_PORTFOLIO_MIN_DIFF_T = -1.0      # W-G5: strategy-level daily portfolio vs legacy 1m t > -1.0
GATE_EXTENDED_WARN_MAX_EXCESS_BP = 0.0  # W-G7a: EXTENDED_WARN forward excess < 0
GATE_EXTENDED_WARN_MAX_NW_T = -1.0    # W-G7a: EXTENDED_WARN day-clustered NW-t <= -1.0
GATE_BREAKDOWN_MIN_TAIL_LIFT = 1.25   # W-G7b: BREAKDOWN_RISK left-tail crash Lift >= 1.25x
GATE_BREAKDOWN_MIN_NW_T = 1.0         # W-G7b: BREAKDOWN_RISK two-sample paired daily rate NW-t >= 1.0
MIN_WARN_SIGNALS = 15                 # W-G7: minimum usable warning outcomes per role
MIN_WARN_DAYS = 5                     # W-G7: minimum active warning days per role
MIN_VALID_SIGNALS = 30                # W-G8: minimum valid outcomes on winning horizon & trade branch
MIN_OOS_TRADING_DAYS = 20             # W-G8: minimum trading days for ACCEPT
MIN_CROSS_SECTION_SYMBOLS = 5         # W-G8: minimum distinct symbols with synchronized benchmark comparisons
PRIMARY_BULL_ARCHETYPES = ('PULLBACK_TURN', 'BASE_BREAKOUT')
CORE_EXCESS_HORIZONS = ('ret_close', 'ret_3d', 'ret_5d')


# ---------------------------------------------------------------------------
# Compact slot-based records
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class EntryEvent:
    """One causal bullish/ablation entry signal record."""
    code: str
    sig_day: str
    sig_time_key: str
    entry_day: str | None
    entry_time_key: str | None
    entry_px: float | None
    archetype: str
    has_entry: bool
    daily_bias: str
    index_regime: str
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
    mfe_close: float | None
    mae_close: float | None
    intraday_tb_r: float | None
    intraday_tb_r_lo: float | None
    intraday_tb_r_hi: float | None
    intraday_tb_win: int | None
    intraday_tb_censored: bool
    intraday_tb_ambig: bool
    swing_tb_r: float | None
    swing_tb_r_lo: float | None
    swing_tb_r_hi: float | None
    swing_tb_win: int | None
    swing_tb_censored: bool
    swing_tb_ambig: bool
    intraday_trade_r: float | None
    intraday_trade_ret: float | None
    intraday_trade_censored: bool
    swing_trade_r: float | None
    swing_trade_ret: float | None
    swing_trade_censored: bool
    swing_hold_days: int | None
    swing_exit_reason: str | None


@dataclass(slots=True)
class WarnEvent:
    """One causal warning event (`EXTENDED_WARN` or `BREAKDOWN_RISK`)."""
    code: str
    sig_day: str
    sig_time_key: str
    entry_day: str | None
    entry_time_key: str | None
    entry_px: float | None
    state: str
    has_entry: bool
    daily_bias: str
    index_regime: str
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
    mfe_3d: float | None
    mae_3d: float | None
    tail_fixed_3d: bool | None
    tail_atr_3d: bool | None


@dataclass(slots=True)
class PortfolioTrade:
    """Non-overlapping per-symbol trade for strategy-level daily equity replay."""
    code: str
    entry_day: str
    exit_day: str
    net_ret: float | None
    net_r: float | None
    censored: bool
    exit_reason: str
    daily_returns: tuple[tuple[str, float], ...]


# ---------------------------------------------------------------------------
# Lazy smc_watch loader & CSV / Pack streaming I/O
# ---------------------------------------------------------------------------

def _load_smc_watch():
    """Import watch/smc_watch.py lazily (stubbing futu when unavailable/sandboxed)."""
    if 'futu' not in sys.modules:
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


def _is_valid_iso_date(day_str: str) -> bool:
    if len(day_str) != 10 or day_str[4] != '-' or day_str[7] != '-':
        return False
    try:
        date.fromisoformat(day_str)
        return True
    except ValueError:
        return False


def _parse_csv_row(row: dict) -> Bar | None:
    tk_raw = row.get('time_key') or row.get('date') or row.get('time') or ''
    if not tk_raw:
        return None
    tk = radar.normalize_time_key(tk_raw)
    if radar._has_fractional_seconds(tk):
        return None
    if len(tk) == 10:
        if not _is_valid_iso_date(tk):
            return None
    else:
        if not _is_valid_iso_date(tk[:10]) or radar._parse_intraday_minute(tk) is None:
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
    if h < max(o, c) or l > min(o, c) or l > h:
        return None
    return Bar(tk, o, h, l, c, v)


def _normalize_valid_bar(b: Bar, *, daily: bool = False) -> Bar | None:
    """Validate & normalize an in-memory Bar identically to CSV ingestion."""
    tk = radar.normalize_time_key(b.time_key)
    if radar._has_fractional_seconds(tk):
        return None
    if len(tk) == 10:
        if not _is_valid_iso_date(tk):
            return None
        if not daily:
            return None
    else:
        if not _is_valid_iso_date(tk[:10]) or radar._parse_intraday_minute(tk) is None:
            return None
    vals = (b.open, b.high, b.low, b.close, b.volume)
    if not all(math.isfinite(x) for x in vals):
        return None
    if min(b.open, b.high, b.low, b.close) <= 0.0 or b.volume < 0.0:
        return None
    if b.high < max(b.open, b.close) or b.low > min(b.open, b.close) or b.low > b.high:
        return None
    out_tk = tk[:10] if daily else tk
    return b if out_tk == b.time_key else Bar(out_tk, b.open, b.high, b.low, b.close, b.volume)


def _is_valid_bar(b: Bar, *, daily: bool = False) -> bool:
    return _normalize_valid_bar(b, daily=daily) is not None


def _is_valid_continuous_bar(b: Bar, profile: radar.MarketProfile, source_tf: int) -> bool:
    """True iff `b` is a valid OHLCV bar aligned to continuous trading sessions for `source_tf`."""
    nb = _normalize_valid_bar(b, daily=False)
    if nb is None:
        return False
    m = radar._parse_intraday_minute(nb.time_key)
    if m is None:
        return False
    return any(
        s_start <= m <= s_end and ((m - (s_start - 1)) % source_tf == 0)
        for s_start, s_end in profile.sessions_for(source_tf)
    )


def _canonical_for_market(raw_sym: str, market: str) -> str:
    """Canonicalize symbol aliases uniquely per market (e.g. HK.7 / 7 / 00007 -> HK.00007)."""
    s = raw_sym.strip().upper()
    mkt = market.upper()
    if mkt == 'HK':
        if s.startswith('HK.'):
            tail = s[3:]
            return f'HK.{tail.zfill(5)}' if tail.isdigit() else s
        if '.' not in s and s.isdigit():
            return f'HK.{s.zfill(5)}'
        return radar.canonical_code(s)
    if '.' in s:
        return radar.canonical_code(s)
    if mkt == 'US':
        return f'US.{s}'
    return radar.canonical_code(s)


def _strip_csv_suffix(name: str) -> str:
    if name.endswith('.csv.gz'):
        return name[:-7]
    if name.endswith('.csv'):
        return name[:-4]
    return name


def _load_single_csv(
    path: Path,
    *,
    daily: bool = False,
    start_date: str | None = None,
    end_date: str | None = None,
) -> list[Bar]:
    bars: list[Bar] = []
    lo_bound, hi_bound = _daily_window_bounds(start_date, end_date) if daily else (None, None)
    with _open_text(path) as fh:
        for row in csv.DictReader(fh):
            b = _parse_csv_row(row)
            if b is None:
                continue
            if lo_bound and b.day < lo_bound:
                continue
            if hi_bound and b.day > hi_bound:
                continue
            bars.append(Bar(b.day, b.open, b.high, b.low, b.close, b.volume) if daily else b)
    bars.sort(key=lambda x: x.time_key)
    return bars


def _daily_window_bounds(start_date: str | None, end_date: str | None) -> tuple[str | None, str | None]:
    lo = (date.fromisoformat(start_date) - timedelta(days=90)).isoformat() if start_date else None
    hi = (date.fromisoformat(end_date) + timedelta(days=30)).isoformat() if end_date else None
    return lo, hi


def _load_daily_from_file(
    path: Path,
    market: str,
    sym_filter: set[str] | None = None,
    index_code: str | None = None,
    dates_out: set[str] | None = None,
    index_daily_out: list[Bar] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, list[Bar]]:
    out: dict[str, list[Bar]] = defaultdict(list)
    lo_bound, hi_bound = _daily_window_bounds(start_date, end_date)
    with _open_text(path) as fh:
        for row in csv.DictReader(fh):
            code_raw = row.get('code') or row.get('symbol') or ''
            if not code_raw:
                continue
            b = _parse_csv_row(row)
            if b is None:
                continue
            if lo_bound and b.day < lo_bound:
                continue
            if hi_bound and b.day > hi_bound:
                continue
            if dates_out is not None and date.fromisoformat(b.day).weekday() < 5:
                dates_out.add(b.day)
            code = _canonical_for_market(code_raw, market)
            dbar = Bar(b.day, b.open, b.high, b.low, b.close, b.volume)
            if index_code and code == index_code:
                if index_daily_out is not None:
                    index_daily_out.append(dbar)
                continue
            if sym_filter is not None and code not in sym_filter:
                continue
            out[code].append(dbar)
    for code in out:
        out[code].sort(key=lambda x: x.time_key)
    if index_daily_out is not None:
        index_daily_out.sort(key=lambda x: x.time_key)
    return out


def _collect_dir_daily_dates(
    daily_dir: Path,
    *,
    cn_mode: bool = False,
    start_date: str | None = None,
    end_date: str | None = None,
) -> set[str]:
    dates: set[str] = set()
    lo_bound, hi_bound = _daily_window_bounds(start_date, end_date)
    if cn_mode:
        files = sorted(list(daily_dir.glob('*_day.csv.gz')) + list(daily_dir.glob('*_day.csv')))
    else:
        files = sorted(list(daily_dir.glob('*.csv.gz')) + list(daily_dir.glob('*.csv')))
    for p in files:
        with _open_text(p) as fh:
            for row in csv.DictReader(fh):
                b = _parse_csv_row(row)
                if b is None:
                    continue
                if lo_bound and b.day < lo_bound:
                    continue
                if hi_bound and b.day > hi_bound:
                    continue
                if date.fromisoformat(b.day).weekday() < 5:
                    dates.add(b.day)
    return dates


def _collect_stream_intraday_dates(
    *,
    bars_file: Path | None,
    bars_dir: Path | None,
    pre_aligned_cn: bool,
    profile: radar.MarketProfile,
    source_tf: int,
    sym_filter: set[str] | None,
    start_date: str | None = None,
    end_date: str | None = None,
    post_hd_out: dict[str, str] | None = None,
) -> set[str]:
    """O(unique dates) scan of valid continuous-session stock bars so sparse daily/index never truncates runout."""
    dates: set[str] = set()
    lo_bound, hi_bound = _daily_window_bounds(start_date, end_date)
    market = profile.market
    index_code = profile.index_code
    hd_close_1m = _half_day_close_minute(profile) if post_hd_out is not None else None

    def _record_bar(b: Bar) -> None:
        if date.fromisoformat(b.day).weekday() >= 5:
            return
        dates.add(b.day)
        if post_hd_out is not None and hd_close_1m is not None:
            m = radar._parse_intraday_minute(b.time_key)
            if m is not None and m > hd_close_1m:
                prev_tk = post_hd_out.get(b.day)
                if prev_tk is None or b.time_key < prev_tk:
                    post_hd_out[b.day] = b.time_key

    if bars_file is not None:
        with _open_text(bars_file) as fh:
            for row in csv.DictReader(fh):
                raw_code = row.get('code') or row.get('symbol') or ''
                if not raw_code:
                    continue
                code = _canonical_for_market(raw_code, market)
                if code == index_code:
                    continue
                if sym_filter is not None and code not in sym_filter:
                    continue
                b = _parse_csv_row(row)
                if b is None or not _is_valid_continuous_bar(b, profile, source_tf):
                    continue
                if lo_bound and b.day < lo_bound:
                    continue
                if hi_bound and b.day > hi_bound:
                    continue
                _record_bar(b)
    elif bars_dir is not None:
        if pre_aligned_cn:
            files = sorted(list(bars_dir.glob('*_m15.csv.gz')) + list(bars_dir.glob('*_m15.csv')))
        else:
            files = sorted(list(bars_dir.glob('*.csv.gz')) + list(bars_dir.glob('*.csv')))
        for p in files:
            stem = _strip_csv_suffix(p.name)
            base = stem[:-4] if pre_aligned_cn else stem
            code = _canonical_for_market(base, market)
            if code == index_code:
                continue
            if sym_filter is not None and code not in sym_filter:
                continue
            with _open_text(p) as fh:
                for row in csv.DictReader(fh):
                    b = _parse_csv_row(row)
                    if b is None or not _is_valid_continuous_bar(b, profile, source_tf):
                        continue
                    if lo_bound and b.day < lo_bound:
                        continue
                    if hi_bound and b.day > hi_bound:
                        continue
                    _record_bar(b)
    return dates


def _pick_existing_csv(base_dir: Path, stem: str) -> Path | None:
    for ext in ('.csv.gz', '.csv'):
        cand = base_dir / f'{stem}{ext}'
        if cand.is_file():
            return cand
    return None


def _resolve_pack_paths(pack_dir: Path, market: str, input_tf: str | None) -> dict:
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

    index_file = None
    index_tf: int | None = None
    tf_to_int = {'1m': 1, '5m': 5, '15m': 15}
    for cand_tf in (resolved_tf, '1m', '5m', '15m'):
        cand = _pick_existing_csv(mkt_dir, f'index_{cand_tf}')
        if cand is not None:
            index_file = cand
            index_tf = tf_to_int[cand_tf]
            break

    cal_file = mkt_dir / 'session_calendar.json'
    return {
        'mkt_dir': mkt_dir,
        'input_tf': resolved_tf,
        'bars_file': bars_file,
        'bars_60m_file': bars_60m_file,
        'daily_file': daily_file,
        'index_file': index_file,
        'index_tf': index_tf,
        'calendar_file': cal_file if cal_file.is_file() else None,
    }


def _find_daily_for_code(
    code: str,
    daily_map: dict[str, list[Bar]] | None,
    daily_dir: Path | None,
    *,
    pop_from_map: bool = True,
    start_date: str | None = None,
    end_date: str | None = None,
) -> list[Bar]:
    if daily_map is not None and code in daily_map:
        return daily_map.pop(code) if pop_from_map else daily_map[code]
    if daily_dir is not None:
        bare = code.split('.', 1)[1] if '.' in code else code
        for name in (code, bare, f'{code}_day', f'{bare}_day'):
            for ext in ('.csv.gz', '.csv'):
                cand = daily_dir / f'{name}{ext}'
                if cand.is_file():
                    return _load_single_csv(cand, daily=True, start_date=start_date, end_date=end_date)
    return []


def _iter_multi_symbol_file(path: Path, market: str, index_code: str, sym_filter: set[str] | None):
    seen: set[str] = set()
    with _open_text(path) as fh:
        reader = csv.DictReader(fh)
        for raw_code, rows in itertools.groupby(reader, lambda r: r.get('code') or r.get('symbol') or ''):
            if not raw_code:
                continue
            code = _canonical_for_market(raw_code, market)
            if code in seen:
                raise ValueError(f'Non-contiguous or duplicate symbol {code} in {path}; sort by code first')
            seen.add(code)
            if code == index_code:
                continue
            if sym_filter is not None and code not in sym_filter:
                continue
            bars = [b for row in rows if (b := _parse_csv_row(row)) is not None]
            bars.sort(key=lambda x: x.time_key)
            if bars:
                yield code, bars


def _iter_dir_symbols(bars_dir: Path, market: str, index_code: str, sym_filter: set[str] | None):
    files = sorted(list(bars_dir.glob('*.csv.gz')) + list(bars_dir.glob('*.csv')))
    seen: set[str] = set()
    for p in files:
        code = _canonical_for_market(_strip_csv_suffix(p.name), market)
        if code == index_code:
            continue
        if sym_filter is not None and code not in sym_filter:
            continue
        if code in seen:
            raise ValueError(f'Duplicate canonical symbol {code} in {bars_dir}')
        seen.add(code)
        bars = _load_single_csv(p, daily=False)
        if bars:
            yield code, bars


def _iter_cn_dir_symbols(
    bars_dir: Path,
    daily_dir: Path | None,
    index_code: str,
    sym_filter: set[str] | None,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
):
    d_dir = daily_dir or bars_dir
    m15_files = sorted(list(bars_dir.glob('*_m15.csv.gz')) + list(bars_dir.glob('*_m15.csv')))
    seen: set[str] = set()
    for p15 in m15_files:
        base = _strip_csv_suffix(p15.name)[:-4]
        code = _canonical_for_market(base, 'CN')
        if code == index_code:
            continue
        if sym_filter is not None and code not in sym_filter:
            continue
        if code in seen:
            raise ValueError(f'Duplicate canonical CN symbol {code} in {bars_dir}')
        seen.add(code)
        p60 = next(
            (bars_dir / f'{base}_m60{ext}' for ext in ('.csv.gz', '.csv')
             if (bars_dir / f'{base}_m60{ext}').is_file()),
            None,
        )
        pday = next(
            (d_dir / f'{base}_day{ext}' for ext in ('.csv.gz', '.csv')
             if (d_dir / f'{base}_day{ext}').is_file()),
            None,
        )
        if p60 is None:
            continue
        m15 = _load_single_csv(p15, daily=False)
        m60 = _load_single_csv(p60, daily=False)
        day = _load_single_csv(pday, daily=True, start_date=start_date, end_date=end_date) if pday is not None else []
        if m15 and m60:
            yield code, m15, m60, day


def _scan_symbol_order(path: Path, market: str, index_code: str, sym_filter: set[str] | None) -> tuple[list[str], bool]:
    """Lightweight O(symbols) pass returning `(ordered_valid_symbols, is_sorted)` without buffering bars."""
    order: list[str] = []
    seen: set[str] = set()
    is_sorted = True
    with _open_text(path) as fh:
        reader = csv.DictReader(fh)
        for raw_code, rows in itertools.groupby(reader, lambda r: r.get('code') or r.get('symbol') or ''):
            if not raw_code:
                continue
            code = _canonical_for_market(raw_code, market)
            if code in seen:
                raise ValueError(f'Non-contiguous or duplicate symbol {code} in {path}; sort by code first')
            seen.add(code)
            if code == index_code:
                continue
            if sym_filter is not None and code not in sym_filter:
                continue
            if any(_parse_csv_row(row) is not None for row in rows):
                if order and code < order[-1]:
                    is_sorted = False
                order.append(code)
    return order, is_sorted


def _iter_multi_symbol_cn_files(
    bars_15m_path: Path,
    bars_60m_path: Path,
    index_code: str,
    sym_filter: set[str] | None,
    max_symbols: int | None = None,
):
    """Exact CN multi-symbol pair streamer: O(1 symbol) lockstep when sorted, bounded fallback if unsorted."""
    if max_symbols is not None and max_symbols <= 0:
        return
    ord15, s15 = _scan_symbol_order(bars_15m_path, 'CN', index_code, sym_filter)
    ord60, s60 = _scan_symbol_order(bars_60m_path, 'CN', index_code, sym_filter)
    common = set(ord15) & set(ord60)
    if not common:
        return

    if s15 and s60:
        # Both files are sorted ascending -> true O(1 symbol) lockstep two-pointer merge!
        target_syms = sorted(common)
        if max_symbols is not None:
            target_syms = target_syms[:max_symbols]
        target_set = set(target_syms)
        it15 = _iter_multi_symbol_file(bars_15m_path, 'CN', index_code, target_set)
        it60 = _iter_multi_symbol_file(bars_60m_path, 'CN', index_code, target_set)
        for (c15, b15), (c60, b60) in zip(it15, it60):
            assert c15 == c60
            yield c15, b15, b60
        return

    # Unsorted fallback: intersect first, apply max_symbols BEFORE buffering only the needed 60m symbols!
    ordered_targets = [c for c in ord15 if c in common]
    if max_symbols is not None:
        ordered_targets = ordered_targets[:max_symbols]
    target_set = set(ordered_targets)
    m60_map = {c: b for c, b in _iter_multi_symbol_file(bars_60m_path, 'CN', index_code, target_set)}
    for c15, b15 in _iter_multi_symbol_file(bars_15m_path, 'CN', index_code, target_set):
        b60 = m60_map.pop(c15, None)
        if b60:
            yield c15, b15, b60


# ---------------------------------------------------------------------------
# Authoritative Date-Specific Session Calendar (regular + half-days + holidays)
# ---------------------------------------------------------------------------

def _scheduled_bar_minutes(
    market: str,
    tf_minutes: int,
    *,
    source_tf: int | None = None,
    half_day: bool = False,
) -> list[int]:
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


def _advance_weekdays(day_str: str, n: int) -> str:
    """Advance `n` calendar weekdays (Mon-Fri) forward from ISO date `day_str`."""
    d = date.fromisoformat(day_str)
    left = max(0, int(n))
    while left > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            left -= 1
    return d.isoformat()


def _has_missing_weekday(d_prev_str: str, d_next_str: str) -> bool:
    d0 = date.fromisoformat(d_prev_str)
    d1 = date.fromisoformat(d_next_str)
    gap = (d1 - d0).days
    if gap <= 0:
        return True
    if gap == 1:
        return False
    if gap >= 4:
        return True
    return any((d0 + timedelta(days=k)).weekday() < 5 for k in range(1, gap))


def _half_day_close_minute(profile: radar.MarketProfile) -> int | None:
    hd_mins = _scheduled_bar_minutes(profile.market, 1, source_tf=1, half_day=True)
    return hd_mins[-1] if hd_mins else None


class SessionCalendar:
    """Authoritative date-specific market session calendar.

    `is_authoritative` is True ONLY when backed by an explicit exchange calendar file /
    explicit `market_calendar` parameter OR an official market index feed. Multi-symbol
    stock feeds without an exchange calendar or index remain `is_authoritative=False` so
    shared missing weekdays (e.g. a Tuesday outage) are NEVER mistaken for holidays.
    """

    def __init__(
        self,
        market: str,
        days: list[str],
        *,
        half_days: set[str] | None = None,
        is_authoritative: bool = False,
        explicit_schedule: bool = False,
        authoritative_days: set[str] | None = None,
        authoritative_since: dict[str, str] | None = None,
        first_post_hd_ts: dict[str, str] | None = None,
    ) -> None:
        self.market = market.upper()
        self.days = sorted({d for d in days if _is_valid_iso_date(d)})
        self.day_to_idx = {d: i for i, d in enumerate(self.days)}
        self.half_days = set(half_days or ())
        self.is_authoritative = is_authoritative
        self.explicit_schedule = explicit_schedule
        self._auth_days: set[str] | None = (
            set(authoritative_days) if authoritative_days is not None else None
        )
        self._auth_since: dict[str, str] = dict(authoritative_since or ())
        self.first_post_hd_ts: dict[str, str] = dict(first_post_hd_ts or ())
        self._sched_cache: dict[tuple[int, int, bool], list[int]] = {}
        self._slot_cache: dict[tuple[int, int, bool], dict[int, int]] = {}
        self._consec_ok: list[bool] = []
        if len(self.days) >= 2:
            for i in range(len(self.days) - 1):
                d0, d1 = self.days[i], self.days[i + 1]
                both_auth = (
                    self.is_authoritative
                    and (self._auth_days is None or (d0 in self._auth_days and d1 in self._auth_days))
                )
                self._consec_ok.append(both_auth or (not _has_missing_weekday(d0, d1)))

    def truncate_to(self, max_day: str) -> SessionCalendar:
        """Strictly causal prefix view of this calendar up to `max_day` (inclusive)."""
        return SessionCalendar(
            self.market,
            [d for d in self.days if d <= max_day],
            half_days={d for d in self.half_days if d <= max_day},
            is_authoritative=self.is_authoritative,
            explicit_schedule=self.explicit_schedule,
            authoritative_days=(
                {d for d in self._auth_days if d <= max_day}
                if self._auth_days is not None
                else None
            ),
            authoritative_since={d: ts for d, ts in self._auth_since.items() if d <= max_day},
            first_post_hd_ts={d: ts for d, ts in self.first_post_hd_ts.items() if d <= max_day},
        )

    def is_half_day(self, day: str) -> bool:
        return day in self.half_days

    def scheduled_minutes(self, day: str, tf_minutes: int, *, source_tf: int | None = None) -> list[int]:
        src = tf_minutes if source_tf is None else int(source_tf)
        hd = self.is_half_day(day)
        key = (tf_minutes, src, hd)
        res = self._sched_cache.get(key)
        if res is None:
            res = _scheduled_bar_minutes(self.market, tf_minutes, source_tf=src, half_day=hd)
            if not res and hd:
                res = _scheduled_bar_minutes(self.market, tf_minutes, source_tf=src, half_day=False)
            self._sched_cache[key] = res
        return res

    def minute_to_slot(self, day: str, tf_minutes: int, *, source_tf: int | None = None) -> dict[int, int]:
        src = tf_minutes if source_tf is None else int(source_tf)
        hd = self.is_half_day(day)
        key = (tf_minutes, src, hd)
        res = self._slot_cache.get(key)
        if res is None:
            mins = self.scheduled_minutes(day, tf_minutes, source_tf=src)
            res = {m: i for i, m in enumerate(mins)}
            self._slot_cache[key] = res
        return res

    def close_minute(self, day: str, tf_minutes: int, *, source_tf: int | None = None) -> int:
        return self.scheduled_minutes(day, tf_minutes, source_tf=source_tf)[-1]

    def has_full_coverage(self, day: str, day_mins: list[int], tf_minutes: int, *, source_tf: int | None = None) -> bool:
        return day_mins == self.scheduled_minutes(day, tf_minutes, source_tf=source_tf)

    def target_day(self, start_day: str, offset_days: int) -> str | None:
        idx = self.day_to_idx.get(start_day)
        if idx is None:
            return None
        t_idx = idx + offset_days
        if t_idx < 0 or t_idx >= len(self.days):
            return None
        if offset_days > 0:
            for j in range(idx, t_idx):
                if j >= len(self._consec_ok) or not self._consec_ok[j]:
                    return None
        if offset_days < 0:
            for j in range(t_idx, idx):
                if j >= len(self._consec_ok) or not self._consec_ok[j]:
                    return None
        return self.days[t_idx]

    def is_immediate_next_day(self, d_prev: str, d_next: str, *, as_of_ts: str | None = None) -> bool:
        if self.target_day(d_prev, 1) != d_next:
            return False
        if as_of_ts is not None and not self.explicit_schedule and _has_missing_weekday(d_prev, d_next):
            # Missing-weekday gaps depend on index authority; verify BOTH endpoints were causally authorized <= as_of_ts!
            s0 = self._auth_since.get(d_prev)
            s1 = self._auth_since.get(d_next)
            if (s0 is not None and s0 > as_of_ts) or (s1 is not None and s1 > as_of_ts):
                return False
        return True


def _load_calendar_file(path: Path | None) -> tuple[list[str], set[str]]:
    if path is None:
        return [], set()
    data = json.loads(path.read_text(encoding='utf-8'))
    days = [str(d) for d in data.get('days', []) if _is_valid_iso_date(str(d))]
    half_days = {str(d) for d in data.get('half_days', []) if _is_valid_iso_date(str(d))}
    return days, half_days


def _filter_continuous_path_bars(
    raw_bars: list[Bar],
    profile: radar.MarketProfile,
    source_tf: int,
    *,
    session_cal: SessionCalendar | None = None,
) -> list[Bar]:
    """Filter & normalize bars to valid finite OHLCV on continuous scheduled sessions."""
    sessions = profile.sessions_for(source_tf)
    dedup: dict[str, Bar] = {}
    for raw_b in raw_bars:
        b = _normalize_valid_bar(raw_b, daily=False)
        if b is None:
            continue
        if session_cal is not None and session_cal.explicit_schedule:
            if b.day not in session_cal.day_to_idx:
                continue
        else:
            if date.fromisoformat(b.day).weekday() >= 5:
                continue
        m = radar._parse_intraday_minute(b.time_key)
        if m is None:
            continue
        if session_cal is not None and session_cal.is_half_day(b.day):
            ok = m in session_cal.minute_to_slot(b.day, source_tf, source_tf=source_tf)
        else:
            ok = any(
                s_start <= m <= s_end and ((m - (s_start - 1)) % source_tf == 0)
                for s_start, s_end in sessions
            )
        if ok:
            dedup[b.time_key] = b
    return [dedup[k] for k in sorted(dedup)]


def _infer_bar_step_minutes(bars: list[Bar], profile: radar.MarketProfile | None = None) -> int | None:
    """Infer intraday step ONLY from continuous-session bars (ignoring premarket/afterhours noise)."""
    sessions = profile.sessions_for(1) if profile is not None else None
    by_day: dict[str, list[int]] = defaultdict(list)
    for b in bars:
        m = radar._parse_intraday_minute(b.time_key)
        if m is None:
            continue
        if sessions is not None and not any(s_start <= m <= s_end for s_start, s_end in sessions):
            continue
        by_day[b.day].append(m)
    min_diff: int | None = None
    for mins in by_day.values():
        mins = sorted(set(mins))
        for a, b_m in zip(mins, mins[1:]):
            diff = b_m - a
            if 0 < diff <= 30:
                min_diff = diff if min_diff is None else min(min_diff, diff)
    return min_diff


def _build_symbol_day_closes(
    path_bars: list[Bar],
    official_daily_bars: list[Bar],
    session_cal: SessionCalendar,
    path_tf: int,
) -> tuple[dict[str, float], set[str]]:
    day_end_idx: dict[str, int] = {}
    day_mins: dict[str, list[int]] = defaultdict(list)
    day_last_min: dict[str, int] = {}
    for idx, b in enumerate(path_bars):
        day_end_idx[b.day] = idx
        m = radar._parse_intraday_minute(b.time_key)
        if m is not None:
            day_mins[b.day].append(m)
            day_last_min[b.day] = m

    complete_path_days = {
        d for d, m in day_last_min.items()
        if d in session_cal.day_to_idx and m == session_cal.close_minute(d, path_tf, source_tf=path_tf)
    }

    official_map: dict[str, float] = {}
    for db in sorted(official_daily_bars, key=lambda x: x.day):
        if math.isfinite(db.close) and db.close > 0:
            official_map[db.day] = db.close

    day_close_map = dict(official_map)
    for d in sorted(day_end_idx):
        if d not in day_close_map and d in session_cal.day_to_idx:
            if session_cal.has_full_coverage(d, day_mins[d], path_tf, source_tf=path_tf):
                day_close_map[d] = path_bars[day_end_idx[d]].close

    return day_close_map, complete_path_days


def _advance_calendar_return(
    day: str,
    offset_days: int,
    entry_px: float,
    session_cal: SessionCalendar,
    day_close_map: dict[str, float],
) -> tuple[float | None, str | None]:
    if entry_px <= 0:
        return None, None
    t_day = session_cal.target_day(day, offset_days)
    if t_day is None:
        return None, None
    target_close = day_close_map.get(t_day)
    if target_close is None or target_close <= 0:
        return None, None
    return target_close / entry_px - 1.0, t_day


def _align_index_day_causal(
    d_bars: list[Bar],
    profile: radar.MarketProfile,
    path_tf: int,
    *,
    is_half_day: bool = False,
) -> tuple[list[Bar], int | None]:
    """Strictly prefix-causal per-bucket alignment of one day's index bars to `path_tf`.

    For ANY prefix cutoff `cut_ts`, aligned bars with `time_key <= cut_ts` are
    mathematically identical whether computed on full `d_bars` or `[b for b in d_bars
    if b.time_key <= cut_ts]`:
    - Future off-grid/corrupted rows in later buckets NEVER erase earlier aligned bars.
    - Valid sparse 5m/15m feeds with missing intermediate bars preserve all valid bars.
    - Incompatible finer/off-grid rows (e.g. 2m `09:31, 09:33` or 10m `09:40` on 15m)
      disqualify coarser candidates causally without emitting partial buckets.
    """
    path_grid = _scheduled_bar_minutes(profile.market, path_tf, source_tf=path_tf, half_day=is_half_day)
    if not path_grid or not d_bars:
        return [], None
    cand_tfs = tuple(tf for tf in (1, 5, 15) if tf <= path_tf and (path_tf % tf == 0))
    if not cand_tfs:
        return [], None

    # Deduplicate by time_key (keep last) and map each bar to its disjoint scheduled path_tf bucket.
    dedup: dict[str, Bar] = {}
    for b in d_bars:
        dedup[b.time_key] = b
    ordered = [dedup[k] for k in sorted(dedup)]

    bucket_starts = [(b_end - path_tf + 1, b_end) for b_end in path_grid]
    end_idx_by_min: dict[int, int] = {}
    for idx, (b_start, b_end) in enumerate(bucket_starts):
        for mm in range(b_start, b_end + 1):
            end_idx_by_min[mm] = idx

    by_bucket: dict[int, dict[int, Bar]] = defaultdict(dict)
    for b in ordered:
        m = radar._parse_intraday_minute(b.time_key)
        if m is None:
            continue
        bi = end_idx_by_min.get(m)
        if bi is not None:
            by_bucket[bi][m] = b

    out: list[Bar] = []
    locked_tf: int | None = None
    disqualified: set[int] = set()

    for bi in sorted(by_bucket):
        b_start, b_end = bucket_starts[bi]
        b_map = by_bucket[bi]
        b_mins = frozenset(b_map)

        def _exp(tf: int) -> frozenset[int]:
            return frozenset(range(b_start + tf - 1, b_end + 1, tf))

        # Causally disqualify any candidate tf violated by off-grid minutes in this bucket.
        for tf in cand_tfs:
            if not b_mins.issubset(_exp(tf)):
                disqualified.add(tf)
        if locked_tf is not None and locked_tf in disqualified:
            locked_tf = None

        # Monotonic coarse-to-fine resolution: allow any non-disqualified candidate <= locked_tf
        # (so a partial opening bucket like lone 09:35 refines 5m -> 1m on the first complete 1m bucket!).
        emit_tf: int | None = None
        for tf in cand_tfs:
            if tf in disqualified:
                continue
            if locked_tf is not None and tf > locked_tf:
                continue
            if b_mins == _exp(tf):
                locked_tf = tf
                emit_tf = tf
                break

        if emit_tf is not None:
            seq = [b_map[mm] for mm in sorted(b_map)]
            out.append(
                Bar(
                    seq[-1].time_key,
                    seq[0].open,
                    max(x.high for x in seq),
                    min(x.low for x in seq),
                    seq[-1].close,
                    sum(x.volume for x in seq),
                )
            )

    return out, locked_tf


class IndexBenchmark:
    """Strictly causal market index benchmark with exact timeframe & HK cutoff alignment."""

    def __init__(
        self,
        intraday_bars: list[Bar],
        daily_bars: list[Bar],
        profile: radar.MarketProfile,
        path_tf: int,
        *,
        index_source_tf: int | None = None,
        explicit_days: set[str] | None = None,
        explicit_half_days: set[str] | None = None,
        allow_infer_half_days: bool = True,
    ) -> None:
        self.profile = profile
        self.path_tf = path_tf
        clean_intra = [nb for b in intraday_bars if (nb := _normalize_valid_bar(b, daily=False)) is not None]
        clean_daily = [nb for b in daily_bars if (nb := _normalize_valid_bar(b, daily=True)) is not None]
        self._raw_intraday = list(clean_intra)
        self._raw_daily = list(clean_daily)
        self._explicit_source_tf = index_source_tf
        self._allow_infer = allow_infer_half_days
        self._explicit_days: set[str] | None = set(explicit_days) if explicit_days is not None else None
        self._explicit_half_days = set(explicit_half_days or ())

        # Enforce explicit calendar days & weekday/half-day cutoffs BEFORE step alignment!
        idx_sched_cal: SessionCalendar | None = None
        if self._explicit_days is not None:
            idx_sched_cal = SessionCalendar(
                profile.market, sorted(self._explicit_days),
                half_days=self._explicit_half_days, is_authoritative=True, explicit_schedule=True,
            )
            clean_intra = [b for b in clean_intra if b.day in self._explicit_days]
            clean_daily = [db for db in clean_daily if db.day in self._explicit_days]
        else:
            clean_intra = [b for b in clean_intra if date.fromisoformat(b.day).weekday() < 5]
            clean_daily = [db for db in clean_daily if date.fromisoformat(db.day).weekday() < 5]
            if self._explicit_half_days:
                obs_days = sorted({b.day for b in clean_intra})
                idx_sched_cal = SessionCalendar(
                    profile.market, obs_days,
                    half_days=self._explicit_half_days, is_authoritative=False, explicit_schedule=False,
                )

        # Drop off-session bars AND any bars after an explicit half-day close BEFORE alignment!
        cont_sessions_1m = profile.sessions_for(1)
        hd_close_1m = (
            _scheduled_bar_minutes(profile.market, 1, source_tf=1, half_day=True)[-1]
            if _scheduled_bar_minutes(profile.market, 1, source_tf=1, half_day=True)
            else None
        )
        sched_clean_intra: list[Bar] = []
        for b in clean_intra:
            m = radar._parse_intraday_minute(b.time_key)
            if m is None:
                continue
            if b.day in self._explicit_half_days and hd_close_1m is not None:
                if not (cont_sessions_1m[0][0] <= m <= hd_close_1m):
                    continue
            elif not any(s_start <= m <= s_end for s_start, s_end in cont_sessions_1m):
                continue
            sched_clean_intra.append(b)

        # Strictly prefix-causal per-bucket alignment when unpinned (future rows NEVER alter earlier bars!)
        aligned: list[Bar] = []
        if index_source_tf is not None:
            self.source_tf = index_source_tf
            if index_source_tf < path_tf and (path_tf % index_source_tf == 0):
                sched_src = _filter_continuous_path_bars(sched_clean_intra, profile, index_source_tf, session_cal=idx_sched_cal)
                resamp = radar.resample_bars(sched_src, profile.market, path_tf, source_tf=index_source_tf)
                aligned = _filter_continuous_path_bars(resamp, profile, path_tf, session_cal=idx_sched_cal)
            elif index_source_tf == path_tf:
                aligned = _filter_continuous_path_bars(sched_clean_intra, profile, path_tf, session_cal=idx_sched_cal)
        else:
            raw_by_day: dict[str, list[Bar]] = defaultdict(list)
            for b in sched_clean_intra:
                raw_by_day[b.day].append(b)
            inferred_tfs: list[int] = []
            for d in sorted(raw_by_day):
                d_aligned, d_tf = _align_index_day_causal(
                    raw_by_day[d], profile, path_tf, is_half_day=(d in self._explicit_half_days),
                )
                if d_tf is not None:
                    inferred_tfs.append(d_tf)
                aligned.extend(d_aligned)
            self.source_tf = min(inferred_tfs) if inferred_tfs else path_tf

        self._bar_by_tk: dict[str, Bar] = {b.time_key: b for b in aligned}
        self._by_day: dict[str, list[Bar]] = defaultdict(list)
        for b in aligned:
            self._by_day[b.day].append(b)

        self._official_daily_close_map: dict[str, float] = {}
        for db in sorted(clean_daily, key=lambda x: x.day):
            if math.isfinite(db.close) and db.close > 0:
                self._official_daily_close_map[db.day] = db.close

        self.inferred_half_days: set[str] = set(self._explicit_half_days)
        half_grid = _scheduled_bar_minutes(profile.market, path_tf, source_tf=path_tf, half_day=True)
        reg_grid = _scheduled_bar_minutes(profile.market, path_tf, source_tf=path_tf, half_day=False)
        self._day_times: dict[str, list[str]] = {}
        self._day_mins: dict[str, list[int]] = {}
        self._day_closes: dict[str, list[float]] = {}
        self._day_ref_close: dict[str, float] = {}
        self._day_close_price: dict[str, float] = {}
        self._day_last_close: dict[str, float] = {}

        # Walk union of intraday AND official daily dates so daily-only prior closes feed `_day_ref_close`,
        # while truncated intraday-only outage days NEVER leak their outage quote!
        prev_valid_close: float | None = None
        for d in sorted(set(self._by_day) | set(self._official_daily_close_map)):
            if d in self._by_day:
                seq = self._by_day[d]
                mins = [m for b in seq if (m := radar._parse_intraday_minute(b.time_key)) is not None]
                self._day_times[d] = [b.time_key for b in seq]
                self._day_mins[d] = mins
                self._day_closes[d] = [b.close for b in seq]
                self._day_ref_close[d] = prev_valid_close if (prev_valid_close is not None and prev_valid_close > 0) else seq[0].open
                self._day_last_close[d] = seq[-1].close
                if half_grid and mins == half_grid:
                    if allow_infer_half_days or d in self._explicit_half_days:
                        self.inferred_half_days.add(d)
                        self._day_close_price[d] = seq[-1].close
                elif mins == reg_grid:
                    self._day_close_price[d] = seq[-1].close
            valid_c = self._official_daily_close_map.get(d)
            if valid_c is None:
                valid_c = self._day_close_price.get(d)
            prev_valid_close = valid_c

        self.daily_close_map: dict[str, float] = dict(self._official_daily_close_map)
        for d, c in self._day_close_price.items():
            self.daily_close_map.setdefault(d, c)

        self._sorted_daily_days = sorted(self.daily_close_map)
        self._sorted_daily_closes = [self.daily_close_map[d] for d in self._sorted_daily_days]
        self._sorted_daily_ema20 = radar.ema_series(self._sorted_daily_closes, 20)

    def with_schedule(
        self,
        *,
        explicit_days: set[str] | None = None,
        explicit_half_days: set[str],
        allow_infer_half_days: bool,
    ) -> IndexBenchmark:
        """Return a schedule-aligned IndexBenchmark honoring explicit calendar & half-day rules."""
        return IndexBenchmark(
            self._raw_intraday,
            self._raw_daily,
            self.profile,
            self.path_tf,
            index_source_tf=self._explicit_source_tf,
            explicit_days=explicit_days,
            explicit_half_days=explicit_half_days,
            allow_infer_half_days=allow_infer_half_days,
        )

    def truncate_to(self, cut_ts: str) -> IndexBenchmark:
        """Strictly causal prefix view of IndexBenchmark at `cut_ts` (re-infers resolution if unpinned!)."""
        cut_day = cut_ts[:10]
        return IndexBenchmark(
            [b for b in self._raw_intraday if b.time_key <= cut_ts],
            [b for b in self._raw_daily if b.day < cut_day],
            self.profile,
            self.path_tf,
            index_source_tf=self._explicit_source_tf,
            explicit_days=({d for d in self._explicit_days if d <= cut_day} if self._explicit_days is not None else None),
            explicit_half_days={d for d in self._explicit_half_days if d <= cut_day},
            allow_infer_half_days=self._allow_infer,
        )

    @property
    def days(self) -> list[str]:
        return sorted(set(self._by_day) | set(self.daily_close_map))

    @property
    def authoritative_since_map(self) -> dict[str, str]:
        """Earliest timestamp at which each index date becomes causally authoritative.

        - Official daily index dates (calendar membership known from open): `''`.
        - Intraday-only index dates: earliest aligned intraday bar `time_key` on that date
          (preventing a later intraday bar like 09:40 from retroactively authorizing a 09:35 fill!).
        """
        out: dict[str, str] = {}
        for d, seq in self._by_day.items():
            if seq:
                out[d] = seq[0].time_key
        for d in self._official_daily_close_map:
            out[d] = ''
        return out

    def _daily_close_for_cal(self, day: str, session_cal: SessionCalendar) -> float | None:
        oc = self._official_daily_close_map.get(day)
        if oc is not None and oc > 0:
            return oc
        mins = self._day_mins.get(day)
        if mins and day in session_cal.day_to_idx:
            if session_cal.has_full_coverage(day, mins, self.path_tf, source_tf=self.path_tf):
                c = self._day_last_close.get(day)
                if c is not None and c > 0:
                    return c
        return None

    def causal_regime_at(self, day: str, time_key: str) -> str:
        """Strictly prefix-invariant regime from the last completed daily bar strictly < `day`."""
        pos = bisect_left(self._sorted_daily_days, day) - 1
        if pos >= 19:
            pc = self._sorted_daily_closes[pos]
            pe = self._sorted_daily_ema20[pos]
            pe6 = self._sorted_daily_ema20[max(0, pos - 5)]
            if pc > pe and pe >= pe6:
                return 'BULL'
            if pc < pe and pe <= pe6:
                return 'BEAR'
            return 'RANGE'
        times = self._day_times.get(day)
        if not times:
            return 'UNKNOWN'
        ipos = bisect_right(times, time_key) - 1
        if ipos < 0:
            return 'UNKNOWN'
        ref = self._day_ref_close[day]
        if ref <= 0:
            return 'UNKNOWN'
        ret = self._day_closes[day][ipos] / ref - 1.0
        if ret > 0.0025:
            return 'BULL'
        if ret < -0.0025:
            return 'BEAR'
        return 'RANGE'

    def forward_returns(
        self,
        entry_time_key: str,
        entry_day: str,
        entered_at_open: bool,
        session_cal: SessionCalendar,
    ) -> tuple[float | None, float | None, float | None, float | None]:
        eb = self._bar_by_tk.get(entry_time_key)
        if eb is None or entry_day not in session_cal.day_to_idx:
            return None, None, None, None
        ep = eb.open if entered_at_open else eb.close
        if ep <= 0:
            return None, None, None, None

        r_close = None
        mins = self._day_mins.get(entry_day)
        if mins and session_cal.has_full_coverage(entry_day, mins, self.path_tf, source_tf=self.path_tf):
            day_close = self._day_last_close.get(entry_day)
            if day_close is not None and (entered_at_open or entry_time_key < self._day_times[entry_day][-1]):
                r_close = day_close / ep - 1.0

        def _adv(off: int) -> float | None:
            td = session_cal.target_day(entry_day, off)
            if td is None:
                return None
            tc = self._daily_close_for_cal(td, session_cal)
            return (tc / ep - 1.0) if (tc is not None and tc > 0) else None

        return r_close, _adv(1), _adv(3), _adv(5)


def _load_index_benchmark(
    index_path: Path | None,
    daily_bars: list[Bar],
    profile: radar.MarketProfile,
    path_tf: int,
    *,
    index_source_tf: int | None = None,
    explicit_days: set[str] | None = None,
    explicit_half_days: set[str] | None = None,
    allow_infer_half_days: bool = True,
) -> IndexBenchmark | None:
    bars: list[Bar] = []
    if index_path is not None:
        with _open_text(index_path) as fh:
            for row in csv.DictReader(fh):
                code_raw = row.get('code') or row.get('symbol') or ''
                if code_raw and _canonical_for_market(code_raw, profile.market) != profile.index_code:
                    continue
                b = _parse_csv_row(row)
                if b is not None:
                    bars.append(b)
    if not bars and not daily_bars:
        return None
    return IndexBenchmark(
        bars, daily_bars, profile, path_tf,
        index_source_tf=index_source_tf,
        explicit_days=explicit_days,
        explicit_half_days=explicit_half_days,
        allow_infer_half_days=allow_infer_half_days,
    )


# ---------------------------------------------------------------------------
# Honest causal entry resolver, Symmetric Triple-Barrier & Complete Trades
# ---------------------------------------------------------------------------

def _resolve_honest_entry(
    sig_bar: Bar,
    path_bars: list[Bar],
    path_time_to_idx: dict[str, int],
    session_cal: SessionCalendar,
    *,
    path_tf: int,
    input_tf: str,
) -> tuple[int, Bar, str, float, bool] | None:
    sig_p_idx = path_time_to_idx.get(sig_bar.time_key)
    if sig_p_idx is None:
        return None

    steps = ENTRY_LATENCY_1M_BARS if input_tf == '1m' else 1
    cur_idx = sig_p_idx
    for _ in range(steps):
        nxt_idx = cur_idx + 1
        if nxt_idx >= len(path_bars):
            return None
        cb = path_bars[cur_idx]
        nb = path_bars[nxt_idx]
        c_min = radar._parse_intraday_minute(cb.time_key)
        n_min = radar._parse_intraday_minute(nb.time_key)
        if c_min is None or n_min is None:
            return None
        if nb.day == cb.day:
            slots = session_cal.minute_to_slot(cb.day, path_tf, source_tf=path_tf)
            cs = slots.get(c_min)
            ns = slots.get(n_min)
            if cs is None or ns is None or ns != cs + 1:
                return None
        else:
            if cb.day not in session_cal.day_to_idx:
                return None
            if c_min != session_cal.close_minute(cb.day, path_tf, source_tf=path_tf):
                return None
            if not session_cal.is_immediate_next_day(cb.day, nb.day, as_of_ts=nb.time_key):
                return None
            n_slots = session_cal.minute_to_slot(nb.day, path_tf, source_tf=path_tf)
            if n_slots.get(n_min) != 0:
                return None
        cur_idx = nxt_idx

    eb = path_bars[cur_idx]
    entered_at_open = (input_tf != '1m')
    entry_px = eb.open if entered_at_open else eb.close
    if not math.isfinite(entry_px) or entry_px <= 0:
        return None
    return cur_idx, eb, eb.day, entry_px, entered_at_open


def _simulate_symmetric_triple_barrier(
    path_bars: list[Bar],
    path_entry_idx: int,
    entry_day: str,
    entry_px: float,
    entered_at_open: bool,
    barrier_dist: float,
    cost_dec: float,
    session_cal: SessionCalendar,
    complete_path_days: set[str],
    max_hold_days: int,
    *,
    path_tf: int,
) -> tuple[float | None, float | None, float | None, int | None, bool, bool]:
    """Symmetric +/- barrier_dist triple-barrier walk with explicit dual-touch bounds!

    Returns `(r_mid, r_lower_bound, r_upper_bound, outcome_sign, censored, ambiguous_dual_touch)`:
      - Unambiguous path: `r_mid == r_lower_bound == r_upper_bound`.
      - Ambiguous single-bar dual-touch: `r_lower_bound = -1 - cost_r`, `r_upper_bound = +1 - cost_r`,
        `r_mid` resolved directly against `entry_px` (zero float subtraction drift), `ambiguous=True`.
    """
    none_ret = (None, None, None, None, False, False)
    cens_ret = (None, None, None, None, True, False)
    if not math.isfinite(barrier_dist) or barrier_dist <= 0 or entry_px <= 0:
        return none_ret
    if path_entry_idx < 0 or path_entry_idx >= len(path_bars):
        return cens_ret

    upper = entry_px + barrier_dist
    lower = entry_px - barrier_dist
    cost_r = (cost_dec * entry_px) / barrier_dist
    eps = 1e-12 * max(1.0, entry_px)

    end_day = entry_day if max_hold_days == 0 else session_cal.target_day(entry_day, max_hold_days)
    if max_hold_days > 0 and end_day is None and entry_day not in session_cal.day_to_idx:
        return cens_ret

    scan_start = path_entry_idx if entered_at_open else path_entry_idx + 1
    prev_day = entry_day
    prev_min = radar._parse_intraday_minute(path_bars[path_entry_idx].time_key)
    if prev_min is None or prev_day not in session_cal.day_to_idx:
        return cens_ret
    if prev_min not in session_cal.minute_to_slot(prev_day, path_tf, source_tf=path_tf):
        return cens_ret

    bars_seen = 0
    last_close = entry_px

    def _exact(val: float, sign: int):
        return (val, val, val, sign, False, False)

    for j in range(scan_start, len(path_bars)):
        b = path_bars[j]
        cur_min = radar._parse_intraday_minute(b.time_key)
        if cur_min is None:
            return cens_ret

        if j > path_entry_idx:
            if b.day != prev_day:
                prev_close_min = session_cal.close_minute(prev_day, path_tf, source_tf=path_tf)
                if max_hold_days == 0 or (end_day is not None and prev_day == end_day):
                    if bars_seen > 0 and prev_min == prev_close_min and prev_day in complete_path_days:
                        return _exact(((last_close - entry_px) / barrier_dist) - cost_r, 0)
                    return cens_ret
                if not session_cal.is_immediate_next_day(prev_day, b.day):
                    return cens_ret
                if prev_min != prev_close_min or prev_day not in complete_path_days:
                    return cens_ret
                if session_cal.minute_to_slot(b.day, path_tf, source_tf=path_tf).get(cur_min) != 0:
                    return cens_ret
            else:
                slots = session_cal.minute_to_slot(b.day, path_tf, source_tf=path_tf)
                ps = slots.get(prev_min)
                cs = slots.get(cur_min)
                if ps is None or cs is None or cs != ps + 1:
                    return cens_ret

        if b.open <= lower:
            return _exact(((b.open - entry_px) / barrier_dist) - cost_r, -1)
        if b.open >= upper:
            return _exact(((b.open - entry_px) / barrier_dist) - cost_r, 1)

        hit_lo = b.low <= lower
        hit_hi = b.high >= upper
        if hit_lo and hit_hi:
            r_lo = -1.0 - cost_r
            r_hi = 1.0 - cost_r
            if b.open < entry_px - eps:
                return (r_lo, r_lo, r_hi, -1, False, True)
            if b.open > entry_px + eps:
                return (r_hi, r_lo, r_hi, 1, False, True)
            return (0.0 - cost_r, r_lo, r_hi, 0, False, True)
        if hit_lo:
            return _exact(-1.0 - cost_r, -1)
        if hit_hi:
            return _exact(1.0 - cost_r, 1)

        bars_seen += 1
        last_close = b.close
        prev_day = b.day
        prev_min = cur_min

        cur_close_min = session_cal.close_minute(prev_day, path_tf, source_tf=path_tf)
        if (max_hold_days == 0 or (end_day is not None and prev_day == end_day)):
            if prev_min == cur_close_min and prev_day in complete_path_days:
                return _exact(((last_close - entry_px) / barrier_dist) - cost_r, 0)

    if bars_seen == 0:
        return cens_ret
    prev_close_min = session_cal.close_minute(prev_day, path_tf, source_tf=path_tf)
    if (max_hold_days == 0 or (end_day is not None and prev_day == end_day)):
        if prev_min == prev_close_min and prev_day in complete_path_days:
            return _exact(((last_close - entry_px) / barrier_dist) - cost_r, 0)
    return cens_ret


def _pick_scale_matched_swing_stop(
    entry_px: float,
    htf_low: float | None,
    mid_atr14: float | None,
    daily_atr14: float | None,
) -> float | None:
    if entry_px <= 0:
        return None
    min_risk = entry_px * SWING_MIN_RISK_PCT
    max_risk = entry_px * SWING_MAX_RISK_PCT

    atr_risk = None
    if mid_atr14 is not None and math.isfinite(mid_atr14) and mid_atr14 > 0:
        atr_risk = SWING_STOP_ATR_MULT * mid_atr14
    elif daily_atr14 is not None and math.isfinite(daily_atr14) and daily_atr14 > 0:
        atr_risk = 0.75 * daily_atr14

    struct_risk = None
    if htf_low is not None and math.isfinite(htf_low) and 0 < htf_low < entry_px:
        struct_risk = entry_px - htf_low

    if struct_risk is not None and min_risk <= struct_risk <= max_risk:
        risk = struct_risk
    elif atr_risk is not None:
        risk = min(max(atr_risk, min_risk), max_risk)
    elif struct_risk is not None:
        risk = min(max(struct_risk, min_risk), max_risk)
    else:
        return None
    stop_px = entry_px - risk
    return stop_px if stop_px > 0 else None


def _simulate_complete_trade(
    path_bars: list[Bar],
    path_entry_idx: int,
    entry_day: str,
    entry_px: float,
    entered_at_open: bool,
    stop_price: float | None,
    cost_dec: float,
    session_cal: SessionCalendar,
    complete_path_days: set[str],
    max_hold_days: int,
    *,
    path_tf: int,
    breakdown_exit_tks: set[str] | None = None,
    record_daily_mtm: bool = False,
) -> dict:
    empty = {
        'r': None, 'net_ret': None, 'censored': False, 'hold_days': None,
        'exit_reason': None, 'exit_idx': None, 'last_idx': path_entry_idx,
        'exit_day': None, 'max_end_day': None, 'daily_mtm': (),
    }
    if stop_price is None or not math.isfinite(stop_price) or stop_price >= entry_px or entry_px <= 0:
        return empty
    risk = entry_px - stop_price
    if risk <= 0:
        return empty
    if path_entry_idx < 0 or path_entry_idx >= len(path_bars):
        return dict(empty, censored=True)

    end_day = entry_day if max_hold_days == 0 else session_cal.target_day(entry_day, max_hold_days)
    entry_day_idx = session_cal.day_to_idx.get(entry_day)
    if entry_day_idx is None:
        return dict(empty, censored=True)

    cost_r = (cost_dec * entry_px) / risk
    scan_start = path_entry_idx if entered_at_open else path_entry_idx + 1
    prev_day = entry_day
    prev_min = radar._parse_intraday_minute(path_bars[path_entry_idx].time_key)
    if prev_min is None or prev_min not in session_cal.minute_to_slot(prev_day, path_tf, source_tf=path_tf):
        return dict(empty, censored=True, max_end_day=end_day)

    bars_seen = 0
    last_close = entry_px
    last_idx = path_entry_idx
    mtm_pairs: list[tuple[str, float]] = []
    day_mark_start = entry_px

    def _finish(exit_px: float, exit_idx: int, exit_day: str, reason: str) -> dict:
        gross_ret = exit_px / entry_px - 1.0
        net_ret = gross_ret - cost_dec
        realized_r = ((exit_px - entry_px) / risk) - cost_r
        if record_daily_mtm:
            day_r = ((exit_px - cost_dec * entry_px) / day_mark_start) - 1.0
            mtm_pairs.append((exit_day, day_r))
        ex_idx_cal = session_cal.day_to_idx.get(exit_day)
        hold_d = (ex_idx_cal - entry_day_idx) if ex_idx_cal is not None else None
        return {
            'r': realized_r,
            'net_ret': net_ret,
            'censored': False,
            'hold_days': hold_d,
            'exit_reason': reason,
            'exit_idx': exit_idx,
            'last_idx': exit_idx,
            'exit_day': exit_day,
            'max_end_day': end_day,
            'daily_mtm': tuple(mtm_pairs),
        }

    def _censor(reason: str) -> dict:
        if record_daily_mtm and bars_seen > 0:
            mtm_pairs.append((prev_day, last_close / day_mark_start - 1.0))
        return {
            'r': None,
            'net_ret': None,
            'censored': True,
            'hold_days': None,
            'exit_reason': reason,
            'exit_idx': None,
            'last_idx': last_idx,
            'exit_day': prev_day,
            'max_end_day': end_day,
            'daily_mtm': tuple(mtm_pairs),
        }

    for j in range(scan_start, len(path_bars)):
        b = path_bars[j]
        cur_min = radar._parse_intraday_minute(b.time_key)
        if cur_min is None:
            return _censor('censored_bad_ts')

        if j > path_entry_idx:
            if b.day != prev_day:
                prev_close_min = session_cal.close_minute(prev_day, path_tf, source_tf=path_tf)
                if max_hold_days == 0 or (end_day is not None and prev_day == end_day):
                    if bars_seen > 0 and prev_min == prev_close_min and prev_day in complete_path_days:
                        reason = 'session_close' if max_hold_days == 0 else 'max_hold_close'
                        return _finish(last_close, last_idx, prev_day, reason)
                    return _censor('censored_close_gap')
                if not session_cal.is_immediate_next_day(prev_day, b.day):
                    return _censor('censored_missing_day')
                if prev_min != prev_close_min or prev_day not in complete_path_days:
                    return _censor('censored_truncated_day')
                if session_cal.minute_to_slot(b.day, path_tf, source_tf=path_tf).get(cur_min) != 0:
                    return _censor('censored_missing_open')
                if record_daily_mtm:
                    mtm_pairs.append((prev_day, last_close / day_mark_start - 1.0))
                    day_mark_start = last_close
            else:
                slots = session_cal.minute_to_slot(b.day, path_tf, source_tf=path_tf)
                ps = slots.get(prev_min)
                cs = slots.get(cur_min)
                if ps is None or cs is None or cs != ps + 1:
                    return _censor('censored_intraday_gap')

        # 1. Gap-down through stop at open
        if b.open <= stop_price:
            return _finish(b.open, j, b.day, 'stop_gap')
        # 2. Coarse mode: open breakdown exit precedes intrabar stop
        if breakdown_exit_tks and entered_at_open and j > path_entry_idx and b.time_key in breakdown_exit_tks:
            return _finish(b.open, j, b.day, 'breakdown_exit')
        # 3. Intrabar hard stop
        if b.low <= stop_price:
            return _finish(stop_price, j, b.day, 'stop_hit')
        # 4. 1m mode: close breakdown exit follows intrabar stop
        if breakdown_exit_tks and not entered_at_open and j > path_entry_idx and b.time_key in breakdown_exit_tks:
            return _finish(b.close, j, b.day, 'breakdown_exit')

        bars_seen += 1
        last_close = b.close
        last_idx = j
        prev_day = b.day
        prev_min = cur_min

        cur_close_min = session_cal.close_minute(prev_day, path_tf, source_tf=path_tf)
        if max_hold_days == 0 or (end_day is not None and prev_day == end_day):
            if prev_min == cur_close_min and prev_day in complete_path_days:
                reason = 'session_close' if max_hold_days == 0 else 'max_hold_close'
                return _finish(last_close, j, prev_day, reason)

    if bars_seen == 0:
        return _censor('censored_no_bars')
    prev_close_min = session_cal.close_minute(prev_day, path_tf, source_tf=path_tf)
    if max_hold_days == 0 or (end_day is not None and prev_day == end_day):
        if prev_min == prev_close_min and prev_day in complete_path_days:
            reason = 'session_close' if max_hold_days == 0 else 'max_hold_close'
            return _finish(last_close, last_idx, prev_day, reason)
    return _censor('censored_end_of_data')


# ---------------------------------------------------------------------------
# Econometric Statistics: Aligned Influence-Function Newey-West HAC & Bootstrap
# ---------------------------------------------------------------------------

def newey_west_clustered(
    day_to_vals: dict[str, list[float]],
    calendar_day_to_idx: dict[str, int],
    max_lag: int,
) -> tuple[float | None, float | None, float | None]:
    """Exact day-clustered, calendar-gap Bartlett Newey-West HAC for the signal-weighted mean."""
    active = [(d, vs) for d, vs in day_to_vals.items() if vs]
    k = len(active)
    if k == 0:
        return None, None, None
    if any(d not in calendar_day_to_idx for d, _ in active):
        raise ValueError('All active dates must exist in calendar_day_to_idx for HAC')

    active.sort(key=lambda item: calendar_day_to_idx[item[0]])
    positions = [calendar_day_to_idx[d] for d, _ in active]
    day_sums = [sum(vs) for _, vs in active]
    day_cnts = [len(vs) for _, vs in active]
    total_n = sum(day_cnts)
    mu = sum(day_sums) / total_n
    if k < 2:
        return mu, None, None

    scores = [(s - c * mu) / total_n for s, c in zip(day_sums, day_cnts)]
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
                w = 1.0 - (gap / (lag + 1.0))
                quad += 2.0 * w * ui * scores[j]

    if quad <= 1e-30:
        return (0.0 if abs(mu) <= ZERO_EPS_RET else mu), 0.0, None
    se = math.sqrt((k / (k - 1.0)) * quad)
    if se <= 0.0 or not math.isfinite(se):
        return mu, 0.0, None
    return mu, se, mu / se


def newey_west_t(
    dated_means: list[tuple[str, float]],
    calendar_day_to_idx: dict[str, int],
    max_lag: int,
) -> tuple[float | None, float | None, float | None]:
    grouped: dict[str, list[float]] = defaultdict(list)
    for d, v in dated_means:
        grouped[d].append(v)
    return newey_west_clustered(grouped, calendar_day_to_idx, max_lag)


def block_bootstrap_ci(
    day_to_vals: dict[str, list[float]],
    covered_days: list[str],
    *,
    block_days: int = BOOTSTRAP_BLOCK_DAYS,
    n_draws: int = BOOTSTRAP_DRAWS,
    seed: int = DEFAULT_SEED,
    tag: str = '',
) -> dict:
    """Deterministic circular block bootstrap 95% CI covering ALL grouped event dates."""
    deg_out = {'valid_draws': 0, 'ci_low': None, 'median': None, 'ci_high': None, 'degenerate': True}
    if not covered_days or not day_to_vals:
        return deg_out

    day_set = set(covered_days)
    active_days = [d for d, vs in day_to_vals.items() if vs]
    missing = [d for d in active_days if d not in day_set]
    if missing:
        raise ValueError(f'Bootstrap calendar missing grouped dates: {missing[:5]}')

    n_days = len(covered_days)
    # Degenerate if <= block_days OR fewer than 2 active observation days (point interval!)
    if n_days <= int(block_days) or len(active_days) < 2:
        return deg_out

    blk = max(1, int(block_days))
    n_blocks = max(1, math.ceil(n_days / blk))
    day_sums = [sum(day_to_vals[d]) if d in day_to_vals else 0.0 for d in covered_days]
    day_cnts = [len(day_to_vals[d]) if d in day_to_vals else 0 for d in covered_days]
    if sum(day_cnts) == 0:
        return deg_out

    digest = hashlib.sha256(f'{seed}|boot|{tag}|{n_days}'.encode('utf-8')).digest()
    rng = random.Random(int.from_bytes(digest[:8], 'big'))

    means: list[float] = []
    for _ in range(n_draws):
        tot_s = 0.0
        tot_c = 0
        taken = 0
        for _b in range(n_blocks):
            start = rng.randrange(n_days)
            for off in range(blk):
                if taken >= n_days:
                    break
                idx = (start + off) % n_days
                tot_s += day_sums[idx]
                tot_c += day_cnts[idx]
                taken += 1
        if tot_c > 0:
            means.append(tot_s / tot_c)

    if not means:
        return deg_out
    means.sort()
    return {
        'valid_draws': len(means),
        'ci_low': _quantile(means, 0.025),
        'median': _quantile(means, 0.5),
        'ci_high': _quantile(means, 0.975),
        'degenerate': False,
    }


def _quantile(sorted_vals: list[float], q: float) -> float | None:
    n = len(sorted_vals)
    if n == 0:
        return None
    if n == 1:
        return sorted_vals[0]
    pos = max(0.0, min(1.0, q)) * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    frac = pos - lo
    return sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo])


# ---------------------------------------------------------------------------
# Streaming Cross-Sectional, Unconditional & Two-Sample Daily Tail Accumulators
# ---------------------------------------------------------------------------

class UniverseAccumulators:
    """Memory-bounded accumulators with compact bitmask provenance for scored comparisons."""

    def __init__(self) -> None:
        # horizon -> (entry_tk, target_day) -> [sum_ret, count, sym_bitmask]
        self.pool_ts: dict[str, dict[tuple[str, str], list]] = {
            'ret_close': {},
            'ret_1d': {},
            'ret_3d': {},
            'ret_5d': {},
        }
        self.uncond_day: dict[str, dict[str, list]] = {
            'ret_close': {},
            'ret_1d': {},
            'ret_3d': {},
            'ret_5d': {},
        }
        self.tail_fixed_hits = 0
        self.tail_fixed_total = 0
        self.tail_atr_hits = 0
        self.tail_atr_total = 0
        # Per-day pool tail rates for honest two-sample clustered inference in W-G7b!
        self.tail_fixed_by_day: dict[str, list[int]] = {}
        self.tail_atr_by_day: dict[str, list[int]] = {}
        self.crash_stock_days_fixed: set[tuple[str, str]] = set()
        self.crash_stock_days_atr: set[tuple[str, str]] = set()
        self.eligible_symbols: set[str] = set()
        self._sym_to_id: dict[str, int] = {}
        self._id_to_sym: list[str] = []

    def _sym_id(self, code: str) -> int:
        sid = self._sym_to_id.get(code)
        if sid is None:
            sid = len(self._id_to_sym)
            self._sym_to_id[code] = sid
            self._id_to_sym.append(code)
        return sid

    def add_point(
        self,
        code: str,
        horizon: str,
        entry_tk: str,
        target_day: str,
        entry_day: str,
        ret: float,
    ) -> None:
        if not math.isfinite(ret):
            return
        self.eligible_symbols.add(code)
        bit = 1 << self._sym_id(code)
        key = (entry_tk, target_day)
        ts_map = self.pool_ts[horizon]
        acc = ts_map.get(key)
        # Store [neumaier_sum, count, sym_bitmask, neumaier_comp, exact_uniform_ret_or_None]
        if acc is None:
            ts_map[key] = [ret, 1, bit, 0.0, ret]
        elif (acc[2] & bit) == 0:
            s = acc[0]
            t = s + ret
            acc[3] += (s - t) + ret if abs(s) >= abs(ret) else (ret - t) + s
            acc[0] = t
            acc[1] += 1
            acc[2] |= bit
            if acc[4] is not None and ret != acc[4]:
                acc[4] = None

        d_map = self.uncond_day[horizon]
        d_acc = d_map.get(entry_day)
        if d_acc is None:
            d_map[entry_day] = [ret, 1]
        else:
            d_acc[0] += ret
            d_acc[1] += 1

    def slot_symbol_mask(self, horizon: str, entry_tk: str, target_day: str) -> int:
        acc = self.pool_ts[horizon].get((entry_tk, target_day))
        if acc is None or acc[1] < 2:
            return 0
        return acc[2]

    def decode_symbol_mask(self, mask: int) -> set[str]:
        out: set[str] = set()
        m = mask
        while m:
            lsb = m & -m
            idx = lsb.bit_length() - 1
            if idx < len(self._id_to_sym):
                out.add(self._id_to_sym[idx])
            m ^= lsb
        return out

    def add_tail_obs(self, entry_day: str, *, fixed_hit: bool | None, atr_hit: bool | None) -> None:
        if fixed_hit is not None:
            self.tail_fixed_total += 1
            if fixed_hit:
                self.tail_fixed_hits += 1
            fd = self.tail_fixed_by_day.get(entry_day)
            if fd is None:
                self.tail_fixed_by_day[entry_day] = [1 if fixed_hit else 0, 1]
            else:
                fd[0] += (1 if fixed_hit else 0)
                fd[1] += 1
        if atr_hit is not None:
            self.tail_atr_total += 1
            if atr_hit:
                self.tail_atr_hits += 1
            ad = self.tail_atr_by_day.get(entry_day)
            if ad is None:
                self.tail_atr_by_day[entry_day] = [1 if atr_hit else 0, 1]
            else:
                ad[0] += (1 if atr_hit else 0)
                ad[1] += 1

    def leave_one_out_pool_mean(
        self,
        horizon: str,
        entry_tk: str | None,
        target_day: str | None,
        own_ret: float | None,
    ) -> float | None:
        if entry_tk is None or target_day is None or own_ret is None:
            return None
        acc = self.pool_ts[horizon].get((entry_tk, target_day))
        if acc is None or acc[1] < 2:
            return None
        # Exact zero-roundoff fast path when every symbol in the slot has identical return!
        if acc[4] is not None and own_ret == acc[4]:
            return acc[4]
        return ((acc[0] + acc[3]) - own_ret) / (acc[1] - 1)

    def unconditional_mean(self, horizon: str) -> float | None:
        d_map = self.uncond_day[horizon]
        tot_s = sum(v[0] for v in d_map.values())
        tot_c = sum(v[1] for v in d_map.values())
        return (tot_s / tot_c) if tot_c > 0 else None


# ---------------------------------------------------------------------------
# Per-Symbol Streaming Evaluation
# ---------------------------------------------------------------------------

def _in_window(day: str, start_date: str | None, end_date: str | None) -> bool:
    if start_date and day < start_date:
        return False
    if end_date and day > end_date:
        return False
    return True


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


def _merge_prefix_invariant_daily(
    official_daily_bars: list[Bar],
    raw_bars: list[Bar] | None,
    profile: radar.MarketProfile,
    source_tf_int: int,
    session_cal: SessionCalendar | None = None,
) -> list[Bar]:
    """Prefix-invariant per-day official + schedule-verified derived daily merge."""
    merged: dict[str, Bar] = {}
    if raw_bars is not None:
        if session_cal is not None:
            path_clean = _filter_continuous_path_bars(raw_bars, profile, source_tf_int)
            by_day: dict[str, list[Bar]] = defaultdict(list)
            for b in path_clean:
                by_day[b.day].append(b)
            for d in sorted(by_day):
                if d not in session_cal.day_to_idx:
                    continue
                seq = by_day[d]
                mins = [m for b in seq if (m := radar._parse_intraday_minute(b.time_key)) is not None]
                if session_cal.has_full_coverage(d, mins, source_tf_int, source_tf=source_tf_int):
                    merged[d] = Bar(
                        d,
                        seq[0].open,
                        max(b.high for b in seq),
                        min(b.low for b in seq),
                        seq[-1].close,
                        sum(b.volume for b in seq),
                    )
        else:
            derived = radar.aggregate_daily_from_intraday(
                raw_bars, profile.market, source_tf=source_tf_int, require_complete=True
            )
            for db in derived:
                merged[db.day] = db
    for db in official_daily_bars:
        merged[db.day] = Bar(db.day, db.open, db.high, db.low, db.close, db.volume)
    return [merged[d] for d in sorted(merged)]


def _build_non_overlapping_portfolio(
    code: str,
    signal_specs: list[tuple[int, Bar, str, float, bool, float | None]],
    path_bars: list[Bar],
    cost_dec: float,
    session_cal: SessionCalendar,
    complete_path_days: set[str],
    max_hold_days: int,
    *,
    path_tf: int,
    breakdown_exit_tks: set[str] | None,
) -> list[PortfolioTrade]:
    """Causal single-position-per-symbol replay blocking overlap through full unknown horizon on gaps."""
    trades: list[PortfolioTrade] = []
    busy_until_idx = -1
    busy_until_day: str | None = None

    for p_idx, _eb, e_day, e_px, at_open, stop_px in signal_specs:
        if p_idx <= busy_until_idx:
            continue
        if busy_until_day is not None and e_day <= busy_until_day:
            continue
        res = _simulate_complete_trade(
            path_bars, p_idx, e_day, e_px, at_open, stop_px, cost_dec,
            session_cal, complete_path_days, max_hold_days,
            path_tf=path_tf, breakdown_exit_tks=breakdown_exit_tks,
            record_daily_mtm=True,
        )
        if res['exit_idx'] is not None:
            busy_until_idx = res['exit_idx']
            busy_until_day = None
        elif res['censored']:
            busy_until_idx = max(busy_until_idx, res['last_idx'])
            # On internal gap, block through max_end_day (or finite weekday horizon if gap hid target_day — NEVER 9999-12-31!)
            busy_until_day = res['max_end_day'] or (
                _advance_weekdays(e_day, max_hold_days) if max_hold_days > 0 else e_day
            )
        else:
            continue

        if res['daily_mtm']:
            trades.append(
                PortfolioTrade(
                    code=code,
                    entry_day=e_day,
                    exit_day=res['exit_day'] or e_day,
                    net_ret=res['net_ret'],
                    net_r=res['r'],
                    censored=bool(res['censored']),
                    exit_reason=res['exit_reason'] or 'unknown',
                    daily_returns=res['daily_mtm'],
                )
            )
    return trades


def _scheduled_pool_entry_slots(
    path_bars: list[Bar],
    session_cal: SessionCalendar,
    profile: radar.MarketProfile,
    path_tf: int,
    input_tf: str,
) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    seen_p_idx: set[int] = set()
    step = ENTRY_LATENCY_1M_BARS if input_tf == '1m' else 1
    for idx, b in enumerate(path_bars):
        if b.day not in session_cal.day_to_idx:
            continue
        m = radar._parse_intraday_minute(b.time_key)
        if m is None:
            continue
        low_mins = set(session_cal.scheduled_minutes(b.day, profile.low_tf, source_tf=path_tf))
        sched_path = session_cal.scheduled_minutes(b.day, path_tf, source_tf=path_tf)
        path_slots = session_cal.minute_to_slot(b.day, path_tf, source_tf=path_tf)
        p_slot = path_slots.get(m)
        if p_slot is None:
            continue
        if p_slot >= step and sched_path[p_slot - step] in low_mins:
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
    cost_bp_override: float | None = None,
    smc_mod=None,
    index_bench: IndexBenchmark | None = None,
    session_cal: SessionCalendar | None = None,
    universe_accum: UniverseAccumulators | None = None,
) -> dict:
    """Evaluate one symbol strictly causally in streaming mode."""
    default_cost = MARKET_COST_BP.get(profile.market, profile.cost_bp)
    base_cost_bp = default_cost if cost_bp_override is None else float(cost_bp_override)
    coarse_slip_bp = (COARSE_OPEN_SLIPPAGE_BP if (input_tf != '1m' and base_cost_bp > 0) else 0.0)
    cost_dec = (base_cost_bp + coarse_slip_bp) / 1e4
    legacy_cost_dec = base_cost_bp / 1e4

    pre_aligned_cn = raw_bars is None
    source_tf_int = _validate_eval_tf(profile, input_tf, pre_aligned_cn=pre_aligned_cn)

    official_daily_bars = [
        nb for b in daily_bars
        if (nb := _normalize_valid_bar(b, daily=True)) is not None
        and (
            (nb.day in session_cal.day_to_idx)
            if (session_cal is not None and session_cal.explicit_schedule)
            else (date.fromisoformat(nb.day).weekday() < 5)
        )
    ]

    if raw_bars is not None:
        clean_raw = _filter_continuous_path_bars(raw_bars, profile, source_tf_int, session_cal=session_cal)
        mid_list = radar.resample_bars(clean_raw, profile.market, profile.mid_tf, source_tf=source_tf_int)
        low_list = radar.resample_bars(clean_raw, profile.market, profile.low_tf, source_tf=source_tf_int)
        aux_list = (
            radar.resample_bars(clean_raw, profile.market, profile.aux_mid_tf, source_tf=source_tf_int)
            if profile.aux_mid_tf
            else []
        )
        path_bars = clean_raw
        path_tf = source_tf_int
    else:
        assert low_bars is not None and mid_bars is not None
        clean_low = _filter_continuous_path_bars(low_bars, profile, profile.low_tf, session_cal=session_cal)
        clean_mid = _filter_continuous_path_bars(mid_bars, profile, profile.mid_tf, session_cal=session_cal)
        low_list = radar.resample_bars(clean_low, profile.market, profile.low_tf, source_tf=profile.low_tf)
        mid_list = radar.resample_bars(clean_mid, profile.market, profile.mid_tf, source_tf=profile.mid_tf)
        aux_list = (
            radar.resample_bars(mid_list, profile.market, profile.aux_mid_tf, source_tf=profile.mid_tf)
            if profile.aux_mid_tf
            else []
        )
        path_bars = low_list
        path_tf = profile.low_tf

    observed_days = sorted({b.day for b in path_bars} | {b.day for b in official_daily_bars})
    if session_cal is None:
        session_cal = SessionCalendar(profile.market, observed_days, is_authoritative=False)

    # Pass `path_bars` + `path_tf` so prealigned CN 15m streams ALSO derive complete daily history!
    replay_daily_bars = _merge_prefix_invariant_daily(
        official_daily_bars, path_bars, profile, path_tf, session_cal=session_cal
    )

    day_close_map, complete_path_days = _build_symbol_day_closes(
        path_bars, official_daily_bars, session_cal, path_tf
    )
    path_time_to_idx = {b.time_key: idx for idx, b in enumerate(path_bars)}
    path_day_end: dict[str, int] = {}
    for idx, b in enumerate(path_bars):
        path_day_end[b.day] = idx

    def _is_scheduled_eval_day(day_str: str) -> bool:
        if not _in_window(day_str, start_date, end_date):
            return False
        if session_cal.explicit_schedule:
            return day_str in session_cal.day_to_idx
        return date.fromisoformat(day_str).weekday() < 5

    daily_by_day: dict[str, Bar] = {b.day: b for b in replay_daily_bars}
    eval_days = sorted({b.day for b in low_list if _is_scheduled_eval_day(b.day)})
    path_eval_days = sorted({b.day for b in path_bars if _is_scheduled_eval_day(b.day)})
    entered_at_open_mode = (input_tf != '1m')

    # Populate UniverseAccumulators directly from scheduled path entry slots
    if universe_accum is not None:
        d_atr_cache: dict[str, float | None] = {}
        for p_idx, sig_day in _scheduled_pool_entry_slots(path_bars, session_cal, profile, path_tf, input_tf):
            if not _in_window(sig_day, start_date, end_date):
                continue
            eb = path_bars[p_idx]
            e_day = eb.day
            e_px = eb.open if entered_at_open_mode else eb.close
            if e_px <= 0:
                continue

            e_day_end = path_day_end.get(e_day)
            if e_day in complete_path_days and e_day_end is not None:
                scan_0 = p_idx if entered_at_open_mode else p_idx + 1
                if scan_0 <= e_day_end:
                    rc = path_bars[e_day_end].close / e_px - 1.0
                    universe_accum.add_point(code, 'ret_close', eb.time_key, e_day, e_day, rc)

            for h_name, off in (('ret_1d', 1), ('ret_3d', 3), ('ret_5d', 5)):
                ret_k, t_day_k = _advance_calendar_return(e_day, off, e_px, session_cal, day_close_map)
                if ret_k is not None and t_day_k is not None:
                    universe_accum.add_point(code, h_name, eb.time_key, t_day_k, e_day, ret_k)
                    if h_name == 'ret_3d':
                        t_fix = (ret_k <= -TAIL_DROP_FIXED_PCT)
                        if t_fix:
                            universe_accum.crash_stock_days_fixed.add((code, sig_day))
                        t_atr = None
                        if sig_day not in d_atr_cache:
                            d_atr_cache[sig_day] = radar.compute_daily_context(replay_daily_bars, sig_day).get('atr14')
                        da = d_atr_cache[sig_day]
                        if da is not None and da > 0:
                            atr_pct = da / e_px
                            if atr_pct > 0:
                                t_atr = (ret_k <= -(TAIL_DROP_ATR_MULT * atr_pct))
                                if t_atr:
                                    universe_accum.crash_stock_days_atr.add((code, sig_day))
                        universe_accum.add_tail_obs(e_day, fixed_hit=t_fix, atr_hit=t_atr)

    # Warmed-up single replay pass over ALL low_list bars (setup state updates BEFORE window filter!)
    snaps_meta: list[dict] = []
    breakdown_exit_tks: set[str] = set()
    prev_d1_day: str | None = None
    last_wait_idx = -10**9
    last_d1mid_idx = -10**9
    prev_wait_setup = False
    prev_d1mid_setup = False
    active_wait_ep_in_window = False
    active_wait_ep_turned = False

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
        day = snap['day']
        st = snap['state']
        if st == 'BREAKDOWN_RISK' and snap['prev_state'] != 'BREAKDOWN_RISK':
            res_ex = _resolve_honest_entry(
                low_list[i], path_bars, path_time_to_idx, session_cal,
                path_tf=path_tf, input_tf=input_tf,
            )
            if res_ex is not None:
                breakdown_exit_tks.add(res_ex[1].time_key)

        d_bias = snap['daily']['daily_bias']
        d_atr14 = snap['daily']['atr14']
        m_atr14 = snap['mid']['atr14']
        htf_low = snap['mid']['htf_low']
        is_tight = snap['mid']['is_tight']
        is_extended = snap['mid']['is_extended']
        mid_trend = snap['mid']['mid_trend']
        in_sup = snap['mid']['in_support_zone']
        bar_close = snap['close']
        above_htf_low = (htf_low is None) or (bar_close >= htf_low)

        # Warmed-up D1/Mid/Wait episode state transitions (ALWAYS evaluated prior to start_date filter!)
        is_d1_only = (day != prev_d1_day and d_bias == 'BULL')
        if day != prev_d1_day:
            prev_d1_day = day

        d1_mid_setup = (
            d_bias == 'BULL'
            and not is_extended
            and above_htf_low
            and ((mid_trend in ('UP', 'RANGE') and in_sup) or is_tight)
        )
        is_d1_mid = False
        if d1_mid_setup and not prev_d1mid_setup and (i - last_d1mid_idx) >= radar.ALERT_COOLDOWN_BARS:
            is_d1_mid = True
            last_d1mid_idx = i
        prev_d1mid_setup = d1_mid_setup

        in_win = _is_scheduled_eval_day(day)
        wait_setup = (
            d_bias != 'BEAR'
            and (mid_trend == 'UP' or (d_bias == 'BULL' and mid_trend == 'RANGE'))
            and in_sup
            and not is_extended
            and above_htf_low
        )
        is_pullback_wait = False
        if not wait_setup:
            # Close current prospective pullback episode cleanly when leaving setup
            active_wait_ep_in_window = False
            active_wait_ep_turned = False
        elif not prev_wait_setup and (i - last_wait_idx) >= radar.ALERT_COOLDOWN_BARS:
            # Start a fresh prospective pullback episode (both wait & turn branches replay this exact episode)
            last_wait_idx = i
            active_wait_ep_in_window = in_win
            active_wait_ep_turned = False
            is_pullback_wait = in_win
        prev_wait_setup = wait_setup

        # At most 1 first-turn confirmation per open in-window prospective pullback episode!
        is_ep_first_turn = False
        if (
            in_win
            and wait_setup
            and active_wait_ep_in_window
            and not active_wait_ep_turned
            and st == 'PULLBACK_TURN'
            and bool(snap['alert'])
        ):
            is_ep_first_turn = True
            active_wait_ep_turned = True

        if not in_win:
            continue

        snaps_meta.append({
            'i': i,
            'day': day,
            'time_key': snap['time_key'],
            'state': st,
            'alert': bool(snap['alert']),
            'daily_bias': d_bias,
            'd_atr14': d_atr14,
            'm_atr14': m_atr14,
            'htf_low': htf_low,
            'is_d1_only': is_d1_only,
            'is_d1_mid': is_d1_mid,
            'is_pullback_wait': is_pullback_wait,
            'is_ep_first_turn': is_ep_first_turn,
        })

    def _forward_basics(sig_bar: Bar, d_atr14: float | None):
        resolved = _resolve_honest_entry(
            sig_bar, path_bars, path_time_to_idx, session_cal,
            path_tf=path_tf, input_tf=input_tf,
        )
        if resolved is None:
            return None
        p_idx, e_bar, e_day, e_px, at_open = resolved
        e_day_end = path_day_end.get(e_day)
        r_close = mfe_c = mae_c = None
        if e_day in complete_path_days and e_day_end is not None:
            scan_0 = p_idx if at_open else p_idx + 1
            if scan_0 <= e_day_end:
                r_close = path_bars[e_day_end].close / e_px - 1.0
                fut = path_bars[scan_0:e_day_end + 1]
                mfe_c = max(0.0, max(b.high for b in fut) / e_px - 1.0)
                mae_c = max(0.0, 1.0 - min(b.low for b in fut) / e_px)

        r_1d, td_1d = _advance_calendar_return(e_day, 1, e_px, session_cal, day_close_map)
        r_3d, td_3d = _advance_calendar_return(e_day, 3, e_px, session_cal, day_close_map)
        r_5d, td_5d = _advance_calendar_return(e_day, 5, e_px, session_cal, day_close_map)

        tail_fixed = (r_3d <= -TAIL_DROP_FIXED_PCT) if r_3d is not None else None
        tail_atr = None
        if r_3d is not None and d_atr14 is not None and d_atr14 > 0 and e_px > 0:
            atr_pct = d_atr14 / e_px
            if atr_pct > 0:
                tail_atr = (r_3d <= -(TAIL_DROP_ATR_MULT * atr_pct))

        return (
            p_idx, e_bar, e_day, e_px, at_open,
            r_close, r_1d, r_3d, r_5d, td_1d, td_3d, td_5d,
            mfe_c, mae_c, tail_fixed, tail_atr,
        )

    def _build_entry_event(sm: dict, archetype: str) -> tuple[EntryEvent, tuple | None]:
        sig_bar = low_list[sm['i']]
        idx_reg = (
            index_bench.causal_regime_at(sm['day'], sm['time_key'])
            if index_bench is not None
            else 'UNKNOWN'
        )
        fb = _forward_basics(sig_bar, sm['d_atr14'])
        if fb is None:
            return (
                EntryEvent(
                    code=code, sig_day=sm['day'], sig_time_key=sm['time_key'],
                    entry_day=None, entry_time_key=None, entry_px=None, archetype=archetype,
                    has_entry=False, daily_bias=sm['daily_bias'], index_regime=idx_reg,
                    ret_close=None, ret_1d=None, ret_3d=None, ret_5d=None,
                    target_day_1d=None, target_day_3d=None, target_day_5d=None,
                    idx_ret_close=None, idx_ret_1d=None, idx_ret_3d=None, idx_ret_5d=None,
                    mfe_close=None, mae_close=None,
                    intraday_tb_r=None, intraday_tb_r_lo=None, intraday_tb_r_hi=None,
                    intraday_tb_win=None, intraday_tb_censored=False, intraday_tb_ambig=False,
                    swing_tb_r=None, swing_tb_r_lo=None, swing_tb_r_hi=None,
                    swing_tb_win=None, swing_tb_censored=False, swing_tb_ambig=False,
                    intraday_trade_r=None, intraday_trade_ret=None, intraday_trade_censored=False,
                    swing_trade_r=None, swing_trade_ret=None, swing_trade_censored=False,
                    swing_hold_days=None, swing_exit_reason=None,
                ),
                None,
            )

        (
            p_idx, e_bar, e_day, e_px, at_open,
            r_c, r_1, r_3, r_5, td_1, td_3, td_5,
            mfe_c, mae_c, _tf, _ta,
        ) = fb
        ir_c = ir_1 = ir_3 = ir_5 = None
        if index_bench is not None:
            ir_c, ir_1, ir_3, ir_5 = index_bench.forward_returns(
                e_bar.time_key, e_day, at_open, session_cal
            )

        m_atr = sm['m_atr14']
        d_atr = sm['d_atr14']
        intra_atr = (
            m_atr if (m_atr is not None and m_atr > 0)
            else ((d_atr / 3.0) if (d_atr is not None and d_atr > 0) else None)
        )
        intra_dist = (
            max(INTRADAY_BARRIER_ATR_MULT * intra_atr, e_px * INTRADAY_MIN_BARRIER_PCT)
            if intra_atr is not None
            else (e_px * INTRADAY_MIN_BARRIER_PCT * 2.0)
        )
        swing_dist = (
            max(SWING_TB_ATR_MULT * intra_atr, e_px * SWING_MIN_RISK_PCT)
            if intra_atr is not None
            else (e_px * SWING_MIN_RISK_PCT * 2.0)
        )

        # Intraday eligibility determined PURELY from scheduled session grid (NEVER future data availability!)
        itb_r = itb_lo = itb_hi = itb_w = None
        itb_cens = False
        itb_amb = False
        it_r = it_ret = None
        it_cens = False
        if e_day == sm['day'] and e_day in session_cal.day_to_idx:
            sched_path = session_cal.scheduled_minutes(e_day, path_tf, source_tf=path_tf)
            e_min = radar._parse_intraday_minute(e_bar.time_key)
            e_slot = session_cal.minute_to_slot(e_day, path_tf, source_tf=path_tf).get(e_min) if e_min is not None else None
            if e_slot is not None:
                sched_bars_left = len(sched_path) - (e_slot if at_open else e_slot + 1)
                min_path_bars_left = INTRADAY_MIN_BARS_LEFT * max(1, profile.low_tf // path_tf)
                if sched_bars_left >= min_path_bars_left:
                    itb_r, itb_lo, itb_hi, itb_w, itb_cens, itb_amb = _simulate_symmetric_triple_barrier(
                        path_bars, p_idx, e_day, e_px, at_open, intra_dist, cost_dec,
                        session_cal, complete_path_days, 0, path_tf=path_tf,
                    )
                    it_res = _simulate_complete_trade(
                        path_bars, p_idx, e_day, e_px, at_open, e_px - intra_dist, cost_dec,
                        session_cal, complete_path_days, 0, path_tf=path_tf,
                        breakdown_exit_tks=breakdown_exit_tks, record_daily_mtm=False,
                    )
                    it_r, it_ret, it_cens = it_res['r'], it_res['net_ret'], it_res['censored']

        stb_r, stb_lo, stb_hi, stb_w, stb_cens, stb_amb = _simulate_symmetric_triple_barrier(
            path_bars, p_idx, e_day, e_px, at_open, swing_dist, cost_dec,
            session_cal, complete_path_days, SWING_MAX_HOLD_DAYS, path_tf=path_tf,
        )
        swing_stop = _pick_scale_matched_swing_stop(e_px, sm['htf_low'], m_atr, d_atr)
        sw_res = _simulate_complete_trade(
            path_bars, p_idx, e_day, e_px, at_open, swing_stop, cost_dec,
            session_cal, complete_path_days, SWING_MAX_HOLD_DAYS, path_tf=path_tf,
            breakdown_exit_tks=breakdown_exit_tks, record_daily_mtm=False,
        )

        ev = EntryEvent(
            code=code, sig_day=sm['day'], sig_time_key=sm['time_key'],
            entry_day=e_day, entry_time_key=e_bar.time_key, entry_px=e_px, archetype=archetype,
            has_entry=True, daily_bias=sm['daily_bias'], index_regime=idx_reg,
            ret_close=r_c, ret_1d=r_1, ret_3d=r_3, ret_5d=r_5,
            target_day_1d=td_1, target_day_3d=td_3, target_day_5d=td_5,
            idx_ret_close=ir_c, idx_ret_1d=ir_1, idx_ret_3d=ir_3, idx_ret_5d=ir_5,
            mfe_close=mfe_c, mae_close=mae_c,
            intraday_tb_r=itb_r, intraday_tb_r_lo=itb_lo, intraday_tb_r_hi=itb_hi,
            intraday_tb_win=itb_w, intraday_tb_censored=itb_cens, intraday_tb_ambig=itb_amb,
            swing_tb_r=stb_r, swing_tb_r_lo=stb_lo, swing_tb_r_hi=stb_hi,
            swing_tb_win=stb_w, swing_tb_censored=stb_cens, swing_tb_ambig=stb_amb,
            intraday_trade_r=it_r, intraday_trade_ret=it_ret, intraday_trade_censored=it_cens,
            swing_trade_r=sw_res['r'], swing_trade_ret=sw_res['net_ret'],
            swing_trade_censored=sw_res['censored'],
            swing_hold_days=sw_res['hold_days'], swing_exit_reason=sw_res['exit_reason'],
        )
        return ev, (p_idx, e_bar, e_day, e_px, at_open, swing_stop)

    def _build_warn_event(sm: dict) -> WarnEvent:
        sig_bar = low_list[sm['i']]
        idx_reg = (
            index_bench.causal_regime_at(sm['day'], sm['time_key'])
            if index_bench is not None
            else 'UNKNOWN'
        )
        fb = _forward_basics(sig_bar, sm['d_atr14'])
        if fb is None:
            return WarnEvent(
                code=code, sig_day=sm['day'], sig_time_key=sm['time_key'],
                entry_day=None, entry_time_key=None, entry_px=None, state=sm['state'],
                has_entry=False, daily_bias=sm['daily_bias'], index_regime=idx_reg,
                ret_close=None, ret_1d=None, ret_3d=None, ret_5d=None,
                target_day_1d=None, target_day_3d=None, target_day_5d=None,
                idx_ret_close=None, idx_ret_1d=None, idx_ret_3d=None, idx_ret_5d=None,
                mfe_3d=None, mae_3d=None, tail_fixed_3d=None, tail_atr_3d=None,
            )
        (
            p_idx, e_bar, e_day, e_px, at_open,
            r_c, r_1, r_3, r_5, td_1, td_3, td_5,
            _mfe_c, _mae_c, t_fix, t_atr,
        ) = fb
        ir_c = ir_1 = ir_3 = ir_5 = None
        if index_bench is not None:
            ir_c, ir_1, ir_3, ir_5 = index_bench.forward_returns(
                e_bar.time_key, e_day, at_open, session_cal
            )

        mfe_3d = mae_3d = None
        d1 = session_cal.target_day(e_day, 1)
        d2 = session_cal.target_day(e_day, 2)
        d3 = session_cal.target_day(e_day, 3)
        if d1 and d2 and d3:
            fut_dbars = [daily_by_day[d] for d in (d1, d2, d3) if d in daily_by_day]
            if len(fut_dbars) == 3:
                hi_list = [b.high for b in fut_dbars]
                lo_list = [b.low for b in fut_dbars]
                e_day_end = path_day_end.get(e_day)
                if e_day_end is not None:
                    scan_0 = p_idx if at_open else p_idx + 1
                    if scan_0 <= e_day_end:
                        intra_fut = path_bars[scan_0:e_day_end + 1]
                        hi_list.append(max(b.high for b in intra_fut))
                        lo_list.append(min(b.low for b in intra_fut))
                mfe_3d = max(0.0, max(hi_list) / e_px - 1.0)
                mae_3d = max(0.0, 1.0 - min(lo_list) / e_px)

        return WarnEvent(
            code=code, sig_day=sm['day'], sig_time_key=sm['time_key'],
            entry_day=e_day, entry_time_key=e_bar.time_key, entry_px=e_px, state=sm['state'],
            has_entry=True, daily_bias=sm['daily_bias'], index_regime=idx_reg,
            ret_close=r_c, ret_1d=r_1, ret_3d=r_3, ret_5d=r_5,
            target_day_1d=td_1, target_day_3d=td_3, target_day_5d=td_5,
            idx_ret_close=ir_c, idx_ret_1d=ir_1, idx_ret_3d=ir_3, idx_ret_5d=ir_5,
            mfe_3d=mfe_3d, mae_3d=mae_3d, tail_fixed_3d=t_fix, tail_atr_3d=t_atr,
        )

    mtf_bull: list[EntryEvent] = []
    mtf_warn: list[WarnEvent] = []
    d1_only_evts: list[EntryEvent] = []
    d1_mid_evts: list[EntryEvent] = []
    full_bull_d1_evts: list[EntryEvent] = []
    wait_evts: list[EntryEvent] = []
    ep_turn_evts: list[EntryEvent] = []
    mtf_port_specs: list[tuple] = []
    d1_only_port_specs: list[tuple] = []
    d1_mid_port_specs: list[tuple] = []
    full_d1_port_specs: list[tuple] = []
    breakdown_hit_days_fixed: set[tuple[str, str]] = set()
    breakdown_hit_days_atr: set[tuple[str, str]] = set()

    for sm in snaps_meta:
        st = sm['state']
        if sm['alert'] and st in radar.BULL_ACTION_STATES:
            ev, pspec = _build_entry_event(sm, st)
            mtf_bull.append(ev)
            if pspec is not None:
                mtf_port_specs.append(pspec)
            if sm['daily_bias'] == 'BULL':
                full_bull_d1_evts.append(ev)
                if pspec is not None:
                    full_d1_port_specs.append(pspec)
            if sm['is_ep_first_turn']:
                ep_turn_evts.append(ev)
        elif sm['alert'] and st in radar.WARN_ACTION_STATES:
            wev = _build_warn_event(sm)
            mtf_warn.append(wev)
            if st == 'BREAKDOWN_RISK' and wev.has_entry:
                if wev.tail_fixed_3d is True:
                    breakdown_hit_days_fixed.add((code, wev.sig_day))
                if wev.tail_atr_3d is True:
                    breakdown_hit_days_atr.add((code, wev.sig_day))

        if sm['is_d1_only']:
            ev, pspec = _build_entry_event(sm, 'D1_ONLY')
            d1_only_evts.append(ev)
            if pspec is not None:
                d1_only_port_specs.append(pspec)
        if sm['is_d1_mid']:
            ev, pspec = _build_entry_event(sm, 'D1_MID')
            d1_mid_evts.append(ev)
            if pspec is not None:
                d1_mid_port_specs.append(pspec)
        if sm['is_pullback_wait']:
            ev, _ = _build_entry_event(sm, 'PULLBACK_WAIT')
            wait_evts.append(ev)

    mtf_port_trades = _build_non_overlapping_portfolio(
        code, mtf_port_specs, path_bars, cost_dec, session_cal, complete_path_days,
        SWING_MAX_HOLD_DAYS, path_tf=path_tf, breakdown_exit_tks=breakdown_exit_tks,
    )
    d1_only_port_trades = _build_non_overlapping_portfolio(
        code, d1_only_port_specs, path_bars, cost_dec, session_cal, complete_path_days,
        SWING_MAX_HOLD_DAYS, path_tf=path_tf, breakdown_exit_tks=breakdown_exit_tks,
    )
    d1_mid_port_trades = _build_non_overlapping_portfolio(
        code, d1_mid_port_specs, path_bars, cost_dec, session_cal, complete_path_days,
        SWING_MAX_HOLD_DAYS, path_tf=path_tf, breakdown_exit_tks=breakdown_exit_tks,
    )
    full_d1_port_trades = _build_non_overlapping_portfolio(
        code, full_d1_port_specs, path_bars, cost_dec, session_cal, complete_path_days,
        SWING_MAX_HOLD_DAYS, path_tf=path_tf, breakdown_exit_tks=breakdown_exit_tks,
    )

    # Legacy 1m smc_watch.py strategy-level portfolio & HK tpb>=2 / tpb<2 standalone portfolios
    legacy_buy_count = 0
    legacy_buy_tpb2_count = 0
    legacy_buy_tpb_lt2_count = 0
    legacy_exec_count = 0
    legacy_port_trades: list[PortfolioTrade] = []
    legacy_tpb2_port_trades: list[PortfolioTrade] = []
    legacy_tpb_lt2_port_trades: list[PortfolioTrade] = []
    legacy_sig_audit: list[tuple[str, str | None, float | None]] = []
    if input_tf == '1m' and raw_bars is not None and smc_mod is not None:
        tick_fn = smc_mod.us_tick if profile.market == 'US' else (
            smc_mod.a_tick if profile.market == 'CN' else smc_mod.hk_tick
        )
        # Use continuous session path_bars (strictly excludes HK 09:30/16:00 auctions AND lunch 12:01..13:00!)
        m1_smc = path_bars
        m1_day_indices: dict[str, list[int]] = defaultdict(list)
        for idx, b in enumerate(m1_smc):
            m1_day_indices[b.day].append(idx)

        # Strictly causal legacy days: driven by scheduled 1m sessions directly (NEVER gated on future 15m bar completion!)
        legacy_days = sorted({d for d in m1_day_indices if _is_scheduled_eval_day(d)})
        d_atr_by_day = {
            d: radar.compute_daily_context(replay_daily_bars, d).get('atr14')
            for d in legacy_days
        }
        legacy_specs: list[tuple] = []
        legacy_tpb2_specs: list[tuple] = []
        legacy_tpb_lt2_specs: list[tuple] = []
        for day in legacy_days:
            idxs = m1_day_indices.get(day)
            if not idxs:
                continue
            d_start = idxs[0]
            day_tuples = [
                (b.time_key, b.open, b.high, b.low, b.close, b.volume)
                for b in m1_smc[d_start:idxs[-1] + 1]
            ]
            ms, _ = smc_mod.marks(day_tuples, tick=tick_fn)
            for m in ms:
                if m['side'] != 'BUY':
                    continue
                legacy_buy_count += 1
                is_fine = not m.get('coarse', False)
                if is_fine:
                    legacy_buy_tpb2_count += 1
                else:
                    legacy_buy_tpb_lt2_count += 1
                sig_b = m1_smc[d_start + m['i']]
                res_e = _resolve_honest_entry(
                    sig_b, path_bars, path_time_to_idx, session_cal,
                    path_tf=1, input_tf='1m',
                )
                if res_e is None:
                    legacy_sig_audit.append((sig_b.time_key, None, None))
                    continue
                p_idx, e_bar, e_day, e_px, at_open = res_e
                legacy_exec_count += 1
                legacy_sig_audit.append((sig_b.time_key, e_bar.time_key, e_px))
                stop_px = _pick_scale_matched_swing_stop(e_px, m.get('stop'), None, d_atr_by_day.get(day))
                spec = (p_idx, e_bar, e_day, e_px, at_open, stop_px)
                legacy_specs.append(spec)
                if is_fine:
                    legacy_tpb2_specs.append(spec)
                else:
                    legacy_tpb_lt2_specs.append(spec)

        legacy_port_trades = _build_non_overlapping_portfolio(
            code, legacy_specs, path_bars, legacy_cost_dec, session_cal, complete_path_days,
            SWING_MAX_HOLD_DAYS, path_tf=1, breakdown_exit_tks=None,
        )
        legacy_tpb2_port_trades = _build_non_overlapping_portfolio(
            code, legacy_tpb2_specs, path_bars, legacy_cost_dec, session_cal, complete_path_days,
            SWING_MAX_HOLD_DAYS, path_tf=1, breakdown_exit_tks=None,
        )
        legacy_tpb_lt2_port_trades = _build_non_overlapping_portfolio(
            code, legacy_tpb_lt2_specs, path_bars, legacy_cost_dec, session_cal, complete_path_days,
            SWING_MAX_HOLD_DAYS, path_tf=1, breakdown_exit_tks=None,
        )

    return {
        'code': code,
        'stock_days': len(eval_days),
        'eval_days': eval_days,
        'path_eval_days': path_eval_days,
        'observed_days': observed_days,
        'mtf_bull': mtf_bull,
        'mtf_warn': mtf_warn,
        'd1_only': d1_only_evts,
        'd1_mid': d1_mid_evts,
        'full_bull_d1': full_bull_d1_evts,
        'pullback_wait': wait_evts,
        'pullback_turn_episode_first': ep_turn_evts,
        'mtf_port_trades': mtf_port_trades,
        'd1_only_port_trades': d1_only_port_trades,
        'd1_mid_port_trades': d1_mid_port_trades,
        'full_d1_port_trades': full_d1_port_trades,
        'legacy_buy_count': legacy_buy_count,
        'legacy_buy_tpb2_count': legacy_buy_tpb2_count,
        'legacy_buy_tpb_lt2_count': legacy_buy_tpb_lt2_count,
        'legacy_exec_count': legacy_exec_count,
        'legacy_port_trades': legacy_port_trades,
        'legacy_tpb2_port_trades': legacy_tpb2_port_trades,
        'legacy_tpb_lt2_port_trades': legacy_tpb_lt2_port_trades,
        'legacy_sig_audit': legacy_sig_audit,
        'breakdown_hit_days_fixed': breakdown_hit_days_fixed,
        'breakdown_hit_days_atr': breakdown_hit_days_atr,
    }


# ---------------------------------------------------------------------------
# Statistical Aggregation, Fixed-Weight Portfolio Replay & Gate Verdict Engine
# ---------------------------------------------------------------------------

def _event_target_day(ev: EntryEvent | WarnEvent, horizon: str) -> str | None:
    if horizon == 'ret_close':
        return ev.entry_day
    if horizon == 'ret_1d':
        return ev.target_day_1d
    if horizon == 'ret_3d':
        return ev.target_day_3d
    if horizon == 'ret_5d':
        return ev.target_day_5d
    return None


def _event_primary_excess(
    ev: EntryEvent | WarnEvent,
    horizon: str,
    cost_dec: float,
    universe_accum: UniverseAccumulators | None,
) -> tuple[float | None, str | None]:
    r = getattr(ev, horizon)
    if r is None:
        return None, None
    t_day = _event_target_day(ev, horizon)
    p_mean = (
        universe_accum.leave_one_out_pool_mean(horizon, ev.entry_time_key, t_day, r)
        if universe_accum is not None
        else None
    )
    if p_mean is not None:
        return (r - p_mean) - cost_dec, 'cross_section_pool'
    i_ret = getattr(ev, f'idx_{horizon}', None)
    if i_ret is not None:
        return (r - i_ret) - cost_dec, 'market_index'
    return None, None


def _summarize_return_series(
    events: list[EntryEvent] | list[WarnEvent],
    horizon: str,
    cost_dec: float,
    universe_accum: UniverseAccumulators | None,
    calendar_day_to_idx: dict[str, int],
    covered_days: list[str],
    *,
    seed: int,
    tag: str,
) -> dict:
    nw_lag = NW_LAGS_BY_HORIZON[horizon]

    raw_vals: list[float] = []
    raw_by_day: dict[str, list[float]] = defaultdict(list)

    pool_vals: list[float] = []
    pool_by_day: dict[str, list[float]] = defaultdict(list)

    idx_vals: list[float] = []
    idx_by_day: dict[str, list[float]] = defaultdict(list)

    uncond_mean = universe_accum.unconditional_mean(horizon) if universe_accum is not None else None
    uncond_vals: list[float] = []
    uncond_by_day: dict[str, list[float]] = defaultdict(list)

    prim_vals: list[float] = []
    prim_by_day: dict[str, list[float]] = defaultdict(list)
    prim_sources: set[str] = set()

    for ev in events:
        r = getattr(ev, horizon)
        if r is None:
            continue
        day_key = ev.entry_day or ev.sig_day
        net = r - cost_dec
        raw_vals.append(net)
        raw_by_day[day_key].append(net)

        t_day = _event_target_day(ev, horizon)
        p_mean = (
            universe_accum.leave_one_out_pool_mean(horizon, ev.entry_time_key, t_day, r)
            if universe_accum is not None
            else None
        )
        if p_mean is not None:
            pe = (r - p_mean) - cost_dec
            pool_vals.append(pe)
            pool_by_day[day_key].append(pe)

        i_ret = getattr(ev, f'idx_{horizon}', None)
        if i_ret is not None:
            ie = (r - i_ret) - cost_dec
            idx_vals.append(ie)
            idx_by_day[day_key].append(ie)

        if uncond_mean is not None:
            ue = (r - uncond_mean) - cost_dec
            uncond_vals.append(ue)
            uncond_by_day[day_key].append(ue)

        prim_val, prim_src = _event_primary_excess(ev, horizon, cost_dec, universe_accum)
        if prim_val is not None and prim_src is not None:
            prim_vals.append(prim_val)
            prim_by_day[day_key].append(prim_val)
            prim_sources.add(prim_src)

    def _stats_block(vals: list[float], by_day: dict[str, list[float]], sub_tag: str) -> dict:
        n = len(vals)
        if n == 0:
            return {
                'n': 0, 'days': 0, 'mean_bp': None, '_raw_mean_bp': None, 'median_bp': None,
                'hit_rate': None, 'nw_t': None, '_raw_nw_t': None, '_raw_se_zero': False,
                'boot_ci_low_bp': None, 'boot_ci_high_bp': None, 'boot_degenerate': True,
            }
        sv = sorted(vals)
        mu, se, nw_t = newey_west_clustered(by_day, calendar_day_to_idx, nw_lag)
        boot = block_bootstrap_ci(by_day, covered_days, seed=seed, tag=f'{tag}|{horizon}|{sub_tag}')
        raw_mu_bp = mu * 1e4 if mu is not None else None
        return {
            'n': n,
            'days': len(by_day),
            'mean_bp': round(raw_mu_bp, 2) if raw_mu_bp is not None else None,
            '_raw_mean_bp': raw_mu_bp,
            'median_bp': round(_quantile(sv, 0.5) * 1e4, 2),
            'hit_rate': round(sum(1 for x in vals if x > 0) / n, 4),
            'nw_t': round(nw_t, 3) if nw_t is not None else None,
            '_raw_nw_t': nw_t,
            '_raw_se_zero': bool(se == 0.0),
            'boot_ci_low_bp': round(boot['ci_low'] * 1e4, 2) if boot['ci_low'] is not None else None,
            'boot_ci_high_bp': round(boot['ci_high'] * 1e4, 2) if boot['ci_high'] is not None else None,
            'boot_degenerate': boot['degenerate'],
        }

    return {
        'raw_net': _stats_block(raw_vals, raw_by_day, 'raw'),
        'primary_excess': _stats_block(prim_vals, prim_by_day, 'prim'),
        'primary_benchmark': (
            sorted(prim_sources)[0] if len(prim_sources) == 1
            else ('+'.join(sorted(prim_sources)) if prim_sources else None)
        ),
        'pool_excess': _stats_block(pool_vals, pool_by_day, 'pool'),
        'index_excess': _stats_block(idx_vals, idx_by_day, 'idx'),
        'unconditional_excess': _stats_block(uncond_vals, uncond_by_day, 'uncond'),
    }


def _floor_4dp(x: float) -> float:
    """Exact Decimal outward floor to 4dp: mathematically guarantees `_floor_4dp(x) <= x`."""
    return float(Decimal(x).quantize(Decimal('0.0001'), rounding=ROUND_FLOOR))


def _ceil_4dp(x: float) -> float:
    """Exact Decimal outward ceil to 4dp: mathematically guarantees `_ceil_4dp(x) >= x`."""
    return float(Decimal(x).quantize(Decimal('0.0001'), rounding=ROUND_CEILING))


def _summarize_r_block(
    events: list[EntryEvent],
    r_attr: str,
    cens_attr: str | None,
    win_attr: str | None,
    ambig_attr: str | None,
    bounds_attrs: tuple[str, str] | None,
    nw_lag: int,
    calendar_day_to_idx: dict[str, int],
    covered_days: list[str],
    *,
    seed: int,
    tag: str,
) -> dict:
    vals: list[float] = []
    lo_vals: list[float] = []
    hi_vals: list[float] = []
    by_day: dict[str, list[float]] = defaultdict(list)
    cens_cnt = 0
    ambig_cnt = 0
    up_cnt = dn_cnt = 0

    for ev in events:
        if cens_attr and getattr(ev, cens_attr):
            cens_cnt += 1
        if ambig_attr and getattr(ev, ambig_attr):
            ambig_cnt += 1
        r = getattr(ev, r_attr)
        if r is None:
            continue
        vals.append(r)
        if bounds_attrs:
            lo_vals.append(getattr(ev, bounds_attrs[0]))
            hi_vals.append(getattr(ev, bounds_attrs[1]))
        by_day[ev.entry_day or ev.sig_day].append(r)
        if win_attr:
            w = getattr(ev, win_attr)
            if w == 1:
                up_cnt += 1
            elif w == -1:
                dn_cnt += 1

    n = len(vals)
    denom = n + cens_cnt
    raw_cens_rate = (cens_cnt / denom) if denom > 0 else 0.0
    if n == 0:
        return {
            'n': 0, 'days': 0, 'censored_count': cens_cnt,
            'censored_rate': round(raw_cens_rate, 4), '_raw_censored_rate': raw_cens_rate,
            'ambiguous_dual_touch_count': ambig_cnt,
            'win_rate': None, 'avg_win_r': None, 'avg_loss_r': None, 'payoff_ratio': None,
            'profit_factor': None, '_raw_profit_factor': None,
            'expectancy_r': None, '_raw_expectancy_r': None,
            'expectancy_r_lower_bound': None, 'expectancy_r_upper_bound': None,
            'median_r': None, 'big_winner_2r_rate': None, 'big_winner_3r_rate': None,
            'nw_t': None, '_raw_nw_t': None, 'boot_ci_low_r': None, 'boot_ci_high_r': None,
            'boot_degenerate': True, 'upper_first_rate': None,
        }

    wins = [v for v in vals if v > 0]
    losses = [v for v in vals if v <= 0]
    avg_w = (sum(wins) / len(wins)) if wins else None
    avg_l = (abs(sum(losses) / len(losses))) if losses else None
    payoff = (avg_w / avg_l) if (avg_w is not None and avg_l is not None and avg_l > 0) else None
    gross_w = sum(wins)
    gross_l = abs(sum(losses))
    raw_pf = (gross_w / gross_l) if gross_l > 0 else (99.0 if gross_w > 0 else None)

    sv = sorted(vals)
    mu, _se, nw_t = newey_west_clustered(by_day, calendar_day_to_idx, nw_lag)
    boot = block_bootstrap_ci(by_day, covered_days, seed=seed, tag=f'{tag}|{r_attr}')

    return {
        'n': n,
        'days': len(by_day),
        'censored_count': cens_cnt,
        'censored_rate': round(raw_cens_rate, 4),
        '_raw_censored_rate': raw_cens_rate,
        'ambiguous_dual_touch_count': ambig_cnt,
        'win_rate': round(len(wins) / n, 4),
        'avg_win_r': round(avg_w, 4) if avg_w is not None else None,
        'avg_loss_r': round(avg_l, 4) if avg_l is not None else None,
        'payoff_ratio': round(payoff, 3) if payoff is not None else None,
        'profit_factor': round(raw_pf, 3) if raw_pf is not None else None,
        '_raw_profit_factor': raw_pf,
        'expectancy_r': round(mu, 4) if mu is not None else None,
        '_raw_expectancy_r': mu,
        # Conservative outward-rounded 4dp bounds (NEVER rounded inward, always bracket both raw & 4dp expectancy_r!)
        'expectancy_r_lower_bound': _floor_4dp(sum(lo_vals) / n) if lo_vals else (_floor_4dp(mu) if mu is not None else None),
        'expectancy_r_upper_bound': _ceil_4dp(sum(hi_vals) / n) if hi_vals else (_ceil_4dp(mu) if mu is not None else None),
        'median_r': round(_quantile(sv, 0.5), 4),
        'big_winner_2r_rate': round(sum(1 for v in vals if v >= 2.0) / n, 4),
        'big_winner_3r_rate': round(sum(1 for v in vals if v >= 3.0) / n, 4),
        'nw_t': round(nw_t, 3) if nw_t is not None else None,
        '_raw_nw_t': nw_t,
        'boot_ci_low_r': round(boot['ci_low'], 4) if boot['ci_low'] is not None else None,
        'boot_ci_high_r': round(boot['ci_high'], 4) if boot['ci_high'] is not None else None,
        'boot_degenerate': boot['degenerate'],
        'upper_first_rate': round(up_cnt / (up_cnt + dn_cnt), 4) if (win_attr and (up_cnt + dn_cnt) > 0) else None,
    }


def _summarize_entry_group(
    events: list[EntryEvent],
    stock_days: int,
    cost_dec: float,
    universe_accum: UniverseAccumulators | None,
    calendar_day_to_idx: dict[str, int],
    covered_days: list[str],
    *,
    seed: int,
    tag: str,
) -> dict:
    mfe_vals = sorted([e.mfe_close for e in events if e.mfe_close is not None])
    mae_vals = sorted([e.mae_close for e in events if e.mae_close is not None])
    mfe_mae = {
        'n': len(mfe_vals),
        'mfe_mean_bp': round(sum(mfe_vals) / len(mfe_vals) * 1e4, 2) if mfe_vals else None,
        'mae_mean_bp': round(sum(mae_vals) / len(mae_vals) * 1e4, 2) if mae_vals else None,
        'mfe_p50_bp': round(_quantile(mfe_vals, 0.5) * 1e4, 2) if mfe_vals else None,
        'mae_p50_bp': round(_quantile(mae_vals, 0.5) * 1e4, 2) if mae_vals else None,
        'mfe_p75_bp': round(_quantile(mfe_vals, 0.75) * 1e4, 2) if mfe_vals else None,
        'mae_p75_bp': round(_quantile(mae_vals, 0.75) * 1e4, 2) if mae_vals else None,
        'mfe_mae_mean_ratio': (
            round((sum(mfe_vals) / len(mfe_vals)) / (sum(mae_vals) / len(mae_vals)), 3)
            if (mfe_vals and mae_vals and sum(mae_vals) > 0)
            else None
        ),
    }
    return {
        'n_emitted': len(events),
        'events_per_stock_day': round(len(events) / stock_days, 4) if stock_days > 0 else None,
        'horizons': {
            h: _summarize_return_series(
                events, h, cost_dec, universe_accum, calendar_day_to_idx, covered_days,
                seed=seed, tag=tag,
            )
            for h in ('ret_close', 'ret_1d', 'ret_3d', 'ret_5d')
        },
        'mfe_mae_intraday': mfe_mae,
        'intraday_triple_barrier': _summarize_r_block(
            events, 'intraday_tb_r', 'intraday_tb_censored', 'intraday_tb_win', 'intraday_tb_ambig',
            ('intraday_tb_r_lo', 'intraday_tb_r_hi'),
            NW_LAGS_BY_HORIZON['intraday_tb'], calendar_day_to_idx, covered_days,
            seed=seed, tag=f'{tag}|itb',
        ),
        'swing_triple_barrier': _summarize_r_block(
            events, 'swing_tb_r', 'swing_tb_censored', 'swing_tb_win', 'swing_tb_ambig',
            ('swing_tb_r_lo', 'swing_tb_r_hi'),
            NW_LAGS_BY_HORIZON['swing_tb'], calendar_day_to_idx, covered_days,
            seed=seed, tag=f'{tag}|stb',
        ),
        'intraday_trade': _summarize_r_block(
            events, 'intraday_trade_r', 'intraday_trade_censored', None, None, None,
            NW_LAGS_BY_HORIZON['intraday_trade'], calendar_day_to_idx, covered_days,
            seed=seed, tag=f'{tag}|itrade',
        ),
        'swing_trade': _summarize_r_block(
            events, 'swing_trade_r', 'swing_trade_censored', None, None, None,
            NW_LAGS_BY_HORIZON['swing_trade'], calendar_day_to_idx, covered_days,
            seed=seed, tag=f'{tag}|strade',
        ),
    }


def _summarize_warnings(
    warns: list[WarnEvent],
    stock_days: int,
    universe_accum: UniverseAccumulators | None,
    breakdown_hit_days_fixed: set[tuple[str, str]],
    breakdown_hit_days_atr: set[tuple[str, str]],
    calendar_day_to_idx: dict[str, int],
    covered_days: list[str],
    *,
    seed: int,
) -> dict:
    ext = [w for w in warns if w.state == 'EXTENDED_WARN']
    brk = [w for w in warns if w.state == 'BREAKDOWN_RISK']

    ext_horizons = {
        h: _summarize_return_series(
            ext, h, 0.0, universe_accum, calendar_day_to_idx, covered_days,
            seed=seed, tag='ext_warn',
        )
        for h in ('ret_close', 'ret_1d', 'ret_3d')
    }
    ext_dd_pairs = [w for w in ext if w.mfe_3d is not None and w.mae_3d is not None]
    ext_avoid_rate = (
        round(sum(1 for w in ext_dd_pairs if w.mae_3d > w.mfe_3d) / len(ext_dd_pairs), 4)
        if ext_dd_pairs
        else None
    )

    brk_horizons = {
        h: _summarize_return_series(
            brk, h, 0.0, universe_accum, calendar_day_to_idx, covered_days,
            seed=seed, tag='brk_risk',
        )
        for h in ('ret_close', 'ret_1d', 'ret_3d', 'ret_5d')
    }

    def _tail_block(
        attr: str,
        base_hits: int,
        base_total: int,
        pool_by_day: dict[str, list[int]],
        crash_days: set[tuple[str, str]],
        hit_days: set[tuple[str, str]],
    ) -> dict:
        valid = [w for w in brk if getattr(w, attr) is not None]
        n = len(valid)
        base_rate = (base_hits / base_total) if base_total > 0 else None
        if n == 0 or base_rate is None:
            return {
                'n': 0, 'days': 0, 'signal_rate': None,
                'base_rate': round(base_rate, 4) if base_rate is not None else None,
                'lift': None, '_raw_lift': None,
                'excess_rate_nw_t': None, '_raw_excess_rate_nw_t': None,
                'stock_day_recall': None,
            }
        sig_rate = sum(1 for w in valid if getattr(w, attr)) / n
        raw_lift = (sig_rate / base_rate) if base_rate > 0 else None

        # Honest two-sample day-clustered inference: compare each active day's warning tail rate
        # against THAT EXACT SAME DAY'S pool tail rate `r_warn(d) - r_pool(d)`!
        warn_by_day: dict[str, list[float]] = defaultdict(list)
        for w in valid:
            warn_by_day[w.entry_day or w.sig_day].append(1.0 if getattr(w, attr) else 0.0)
        paired_day_diffs: list[tuple[str, float]] = []
        for d, w_flags in sorted(warn_by_day.items()):
            p_acc = pool_by_day.get(d)
            if p_acc and p_acc[1] > 0:
                r_w = sum(w_flags) / len(w_flags)
                r_p = p_acc[0] / p_acc[1]
                paired_day_diffs.append((d, r_w - r_p))

        mu_diff, se_diff, nw_t = newey_west_t(paired_day_diffs, calendar_day_to_idx, NW_LAGS_BY_HORIZON['tail_3d'])
        recall = (len(hit_days & crash_days) / len(crash_days)) if crash_days else None
        return {
            'n': n,
            'days': len(paired_day_diffs),
            'signal_rate': round(sig_rate, 4),
            'base_rate': round(base_rate, 4),
            'lift': round(raw_lift, 3) if raw_lift is not None else None,
            '_raw_lift': raw_lift,
            '_raw_excess_rate_diff': mu_diff,
            '_raw_excess_rate_se_zero': bool(se_diff == 0.0),
            'excess_rate_nw_t': round(nw_t, 3) if nw_t is not None else None,
            '_raw_excess_rate_nw_t': nw_t,
            'stock_day_recall': round(recall, 4) if recall is not None else None,
        }

    return {
        'extended_warn': {
            'n_emitted': len(ext),
            'events_per_stock_day': round(len(ext) / stock_days, 4) if stock_days > 0 else None,
            'horizons': ext_horizons,
            'drawdown_exceeds_upside_3d_rate': ext_avoid_rate,
            'drawdown_3d_n': len(ext_dd_pairs),
        },
        'breakdown_risk': {
            'n_emitted': len(brk),
            'events_per_stock_day': round(len(brk) / stock_days, 4) if stock_days > 0 else None,
            'horizons': brk_horizons,
            'tail_fixed_3d': _tail_block(
                'tail_fixed_3d',
                universe_accum.tail_fixed_hits if universe_accum else 0,
                universe_accum.tail_fixed_total if universe_accum else 0,
                universe_accum.tail_fixed_by_day if universe_accum else {},
                universe_accum.crash_stock_days_fixed if universe_accum else set(),
                breakdown_hit_days_fixed,
            ),
            'tail_atr_3d': _tail_block(
                'tail_atr_3d',
                universe_accum.tail_atr_hits if universe_accum else 0,
                universe_accum.tail_atr_total if universe_accum else 0,
                universe_accum.tail_atr_by_day if universe_accum else {},
                universe_accum.crash_stock_days_atr if universe_accum else set(),
                breakdown_hit_days_atr,
            ),
        },
    }


def _summarize_portfolio(
    trades: list[PortfolioTrade],
    port_days: list[str],
    calendar_day_to_idx: dict[str, int],
    *,
    universe_size: int,
) -> tuple[dict, dict[str, float]]:
    """Decision-time fixed-slot equal-weight (`1 / N_universe`) portfolio on fixed `port_days`.

    Each symbol has a pre-committed capital weight `1 / max(1, universe_size)` (idle slots sit
    in 0% cash), so a completed morning trade's portfolio weight NEVER shifts retroactively
    based on which other symbols enter later that afternoon! Sequential same-symbol trades
    on the same day compound multiplicatively. Exact unrounded daily decimals are exported.
    """
    denom = max(1, int(universe_size))
    day_sym_eq: dict[tuple[str, str], float] = {}
    for tr in trades:
        for d, r in tr.daily_returns:
            key = (d, tr.code)
            day_sym_eq[key] = day_sym_eq.get(key, 1.0) * max(0.0, 1.0 + r)

    by_day_sym_rets: dict[str, list[float]] = defaultdict(list)
    for (d, _sym), eq_mult in day_sym_eq.items():
        by_day_sym_rets[d].append(eq_mult - 1.0)

    daily_series: dict[str, float] = {}
    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    active_days = 0
    invested_frac_sum = 0.0
    for d in port_days:
        rs = by_day_sym_rets.get(d)
        if rs:
            active_days += 1
            day_r = sum(rs) / denom
            invested_frac_sum += len(rs) / denom
        else:
            day_r = 0.0
        daily_series[d] = day_r
        equity *= max(0.0, 1.0 + day_r)
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd

    dated = [(d, daily_series[d]) for d in port_days]
    mu_d, _se_d, nw_t = newey_west_t(dated, calendar_day_to_idx, NW_LAGS_BY_HORIZON['portfolio'])
    vals = [v for _, v in dated]
    sd_d = None
    if len(vals) >= 2 and mu_d is not None:
        var = sum((x - mu_d) ** 2 for x in vals) / (len(vals) - 1)
        sd_d = math.sqrt(var) if var > 0 else 0.0
    sharpe = ((mu_d / sd_d) * math.sqrt(252.0)) if (mu_d is not None and sd_d and sd_d > 0) else None

    completed = [tr for tr in trades if not tr.censored and tr.net_ret is not None]
    censored_n = sum(1 for tr in trades if tr.censored)
    trade_rets = [tr.net_ret for tr in completed if tr.net_ret is not None]
    trade_rs = [tr.net_r for tr in completed if tr.net_r is not None]
    wins = [r for r in trade_rets if r > 0]
    losses = [r for r in trade_rets if r <= 0]
    pf = (sum(wins) / abs(sum(losses))) if losses and sum(losses) < 0 else (99.0 if wins else None)

    summary = {
        'allocation_scheme': f'fixed_equal_slot_1_over_{denom}',
        'universe_slots': denom,
        'n_trades': len(completed),
        'censored_trades': censored_n,
        'port_days': len(port_days),
        'active_days': active_days,
        'active_day_ratio': round(active_days / len(port_days), 4) if port_days else None,
        'avg_invested_fraction': round(invested_frac_sum / len(port_days), 4) if port_days else None,
        'total_return_pct': round((equity - 1.0) * 100.0, 2),
        'max_drawdown_pct': round(max_dd * 100.0, 2),
        'daily_mean_bp': round(mu_d * 1e4, 2) if mu_d is not None else None,
        'daily_nw_t': round(nw_t, 3) if nw_t is not None else None,
        'annualized_sharpe': round(sharpe, 3) if sharpe is not None else None,
        'trade_win_rate': round(len(wins) / len(completed), 4) if completed else None,
        'trade_profit_factor': round(pf, 3) if pf is not None else None,
        'trade_expectancy_r': round(sum(trade_rs) / len(trade_rs), 4) if trade_rs else None,
        # Exact unrounded float daily returns for machine-precision W-G5 recomputation!
        'daily_series': {d: daily_series[d] for d in port_days},
    }
    return summary, daily_series


def _compare_portfolio_series(
    a_series: dict[str, float],
    b_series: dict[str, float],
    port_days: list[str],
    calendar_day_to_idx: dict[str, int],
) -> dict:
    diffs = [(d, a_series.get(d, 0.0) - b_series.get(d, 0.0)) for d in port_days]
    mu, se, nw_t = newey_west_t(diffs, calendar_day_to_idx, NW_LAGS_BY_HORIZON['portfolio'])
    return {
        'port_days': len(diffs),
        'daily_diff_bp': round(mu * 1e4, 2) if mu is not None else None,
        '_raw_daily_diff_bp': (mu * 1e4) if mu is not None else None,
        'daily_diff_se_zero': bool(se == 0.0),
        'daily_diff_nw_t': round(nw_t, 3) if nw_t is not None else None,
        '_raw_daily_diff_nw_t': nw_t,
    }


def _metric_robustness(
    events: list[EntryEvent],
    *,
    horizon: str,
    trade_branch: str,
    cost_dec: float,
    universe_accum: UniverseAccumulators | None,
    covered_days: list[str],
) -> dict:
    r_attr = 'swing_trade_r' if trade_branch == 'swing_trade' else 'intraday_trade_r'

    def _excess_mean(evts: list[EntryEvent]) -> tuple[float | None, int]:
        vals = [v for e in evts if (v := _event_primary_excess(e, horizon, cost_dec, universe_accum)[0]) is not None]
        return (sum(vals) / len(vals) * 1e4, len(vals)) if vals else (None, 0)

    def _trade_mean(evts: list[EntryEvent]) -> tuple[float | None, int]:
        vals = [v for e in evts if (v := getattr(e, r_attr)) is not None]
        return (sum(vals) / len(vals), len(vals)) if vals else (None, 0)

    if len(covered_days) < 2:
        split_half = {'status': 'INSUFFICIENT', 'first_half': None, 'second_half': None}
    else:
        mid = len(covered_days) // 2
        d_h1 = set(covered_days[:mid])
        d_h2 = set(covered_days[mid:])
        ev_h1 = [e for e in events if (e.entry_day or e.sig_day) in d_h1]
        ev_h2 = [e for e in events if (e.entry_day or e.sig_day) in d_h2]
        ex1, ex1_n = _excess_mean(ev_h1)
        ex2, ex2_n = _excess_mean(ev_h2)
        tr1, tr1_n = _trade_mean(ev_h1)
        tr2, tr2_n = _trade_mean(ev_h2)
        split_half = {
            'status': 'OK' if (ex1_n > 0 and ex2_n > 0 and tr1_n > 0 and tr2_n > 0) else 'INSUFFICIENT',
            'first_half': {
                'n': len(ev_h1), 'excess_n': ex1_n,
                'excess_bp': round(ex1, 2) if ex1 is not None else None, '_raw_excess_bp': ex1,
                'trade_n': tr1_n,
                'trade_expectancy_r': round(tr1, 4) if tr1 is not None else None, '_raw_trade_r': tr1,
            },
            'second_half': {
                'n': len(ev_h2), 'excess_n': ex2_n,
                'excess_bp': round(ex2, 2) if ex2 is not None else None, '_raw_excess_bp': ex2,
                'trade_n': tr2_n,
                'trade_expectancy_r': round(tr2, 4) if tr2 is not None else None, '_raw_trade_r': tr2,
            },
        }

    by_sym: dict[str, list[EntryEvent]] = defaultdict(list)
    for e in events:
        by_sym[e.code].append(e)

    def _lbso_for_excess() -> dict:
        sym_contribs: dict[str, float] = {}
        for sym, sevs in by_sym.items():
            vals = [v for e in sevs if (v := _event_primary_excess(e, horizon, cost_dec, universe_accum)[0]) is not None]
            if vals:
                sym_contribs[sym] = sum(vals)
        if len(sym_contribs) < 2:
            return {'removed_symbol': None, 'remaining_n': 0, 'remaining_excess_bp': None, '_raw_remaining_excess_bp': None}
        best_sym = max(sym_contribs, key=lambda s: sym_contribs[s])
        rem_mean, rem_n = _excess_mean([e for e in events if e.code != best_sym])
        return {
            'removed_symbol': best_sym,
            'remaining_n': rem_n,
            'remaining_excess_bp': round(rem_mean, 2) if rem_mean is not None else None,
            '_raw_remaining_excess_bp': rem_mean,
        }

    def _lbso_for_trade() -> dict:
        sym_contribs: dict[str, float] = {}
        for sym, sevs in by_sym.items():
            vals = [v for e in sevs if (v := getattr(e, r_attr)) is not None]
            if vals:
                sym_contribs[sym] = sum(vals)
        if len(sym_contribs) < 2:
            return {'removed_symbol': None, 'remaining_n': 0, 'remaining_trade_r': None, '_raw_remaining_trade_r': None}
        best_sym = max(sym_contribs, key=lambda s: sym_contribs[s])
        rem_mean, rem_n = _trade_mean([e for e in events if e.code != best_sym])
        return {
            'removed_symbol': best_sym,
            'remaining_n': rem_n,
            'remaining_trade_r': round(rem_mean, 4) if rem_mean is not None else None,
            '_raw_remaining_trade_r': rem_mean,
        }

    by_daily_bias = {}
    for bias in ('BULL', 'NEUTRAL', 'EXTENDED', 'BEAR'):
        sub = [e for e in events if e.daily_bias == bias]
        if sub:
            em, _ = _excess_mean(sub)
            tm, _ = _trade_mean(sub)
            by_daily_bias[bias] = {
                'n': len(sub),
                'excess_bp': round(em, 2) if em is not None else None,
                'trade_expectancy_r': round(tm, 4) if tm is not None else None,
            }

    by_index_regime = {}
    for reg in ('BULL', 'RANGE', 'BEAR', 'UNKNOWN'):
        sub = [e for e in events if e.index_regime == reg]
        if sub:
            em, _ = _excess_mean(sub)
            tm, _ = _trade_mean(sub)
            by_index_regime[reg] = {
                'n': len(sub),
                'excess_bp': round(em, 2) if em is not None else None,
                'trade_expectancy_r': round(tm, 4) if tm is not None else None,
            }

    return {
        'locked_horizon': horizon,
        'locked_trade_branch': trade_branch,
        'split_half': split_half,
        'leave_best_symbol_out_excess': _lbso_for_excess(),
        'leave_best_symbol_out_trade': _lbso_for_trade(),
        'by_daily_bias': by_daily_bias,
        'by_index_regime': by_index_regime,
    }


def _used_sync_symbols(
    events: list[EntryEvent],
    horizons: tuple[str, ...],
    cost_dec: float,
    accum: UniverseAccumulators | None,
) -> set[str]:
    """Distinct symbols that actually supplied or received a scored synchronized comparison."""
    used_mask = 0
    used_syms: set[str] = set()
    for ev in events:
        for h in horizons:
            val, src = _event_primary_excess(ev, h, cost_dec, accum)
            if val is None or src is None:
                continue
            used_syms.add(ev.code)
            if src == 'cross_section_pool' and accum is not None:
                t_day = _event_target_day(ev, h)
                if ev.entry_time_key is not None and t_day is not None:
                    used_mask |= accum.slot_symbol_mask(h, ev.entry_time_key, t_day)
    if accum is not None and used_mask:
        used_syms.update(accum.decode_symbol_mask(used_mask))
    return used_syms


def _evaluate_gates(
    *,
    by_archetype: dict[str, dict],
    events_by_arch: dict[str, list[EntryEvent]],
    cost_dec: float,
    universe_accum: UniverseAccumulators | None,
    covered_days: list[str],
    warnings_summary: dict,
    portfolio_summary: dict,
    raw_noise_ratio: float | None,
    is_1m_track: bool,
    has_legacy_baseline: bool,
    legacy_exec_total: int,
    synchronized_symbol_count: int,
    eval_days_count: int,
    causality_status: str,
    causality_detail: str,
    is_oos: bool,
) -> tuple[dict, str, dict]:
    """Compute W-G1..W-G8 using UNROUNDED floats and return `(gates, verdict, robustness)`."""
    gates: dict[str, dict] = {}
    gates['W-G1_causality'] = {
        'status': causality_status,
        'detail': causality_detail,
    }

    # W-G2: Applicability determined strictly by `is_1m_track` (unrounded float comparison!)
    if not is_1m_track:
        gates['W-G2_noise_reduction'] = {'status': 'NA', 'detail': 'Inapplicable on coarse 5m/15m track'}
    elif not has_legacy_baseline or raw_noise_ratio is None:
        gates['W-G2_noise_reduction'] = {'status': 'INSUFFICIENT', 'detail': 'Missing legacy 1m baseline or 0 legacy BUY'}
    elif raw_noise_ratio <= GATE_MAX_NOISE_RATIO:
        gates['W-G2_noise_reduction'] = {
            'status': 'PASS',
            'detail': f'noise_ratio={raw_noise_ratio:.6f} <= {GATE_MAX_NOISE_RATIO}',
        }
    else:
        gates['W-G2_noise_reduction'] = {
            'status': 'FAIL',
            'detail': f'noise_ratio={raw_noise_ratio:.6f} > {GATE_MAX_NOISE_RATIO}',
        }

    arch_g3: dict[str, str] = {}
    arch_g4: dict[str, str] = {}
    arch_g6: dict[str, str] = {}
    robustness_by_arch: dict[str, dict] = {}
    qualifying_details: dict[str, dict] = {}

    for arch in PRIMARY_BULL_ARCHETYPES:
        blk = by_archetype[arch]
        evts = events_by_arch[arch]

        # W-G3: Synchronized benchmark excess, explicitly classifying constant-loss horizons!
        core_evals = [(h, blk['horizons'][h]['primary_excess']) for h in CORE_EXCESS_HORIZONS]
        obs_hs = [(h, x) for h, x in core_evals if x['n'] > 0 and x['_raw_mean_bp'] is not None]
        winning_h = None
        if not obs_hs:
            arch_g3[arch] = 'NA'
        else:
            any_crash = False
            passing_hs: list[tuple[str, float]] = []
            for h, x in obs_hs:
                mu_bp = x['_raw_mean_bp']
                t_val = x['_raw_nw_t']
                if t_val is not None:
                    if mu_bp < -ZERO_EPS_BP and t_val <= -2.0:
                        any_crash = True
                    elif mu_bp > ZERO_EPS_BP and t_val >= GATE_MIN_EXCESS_NW_T:
                        passing_hs.append((h, t_val))
                elif x['days'] >= 2 and x['_raw_se_zero']:
                    # Zero-variance constant synchronized excess: guard against IEEE-754 summation noise!
                    if mu_bp < -ZERO_EPS_BP:
                        any_crash = True
                    elif mu_bp > ZERO_EPS_BP:
                        passing_hs.append((h, float('inf')))

            if passing_hs and not any_crash:
                winning_h = max(passing_hs, key=lambda pair: pair[1])[0]
                arch_g3[arch] = 'PASS'
            elif any(x['days'] >= 2 for _, x in obs_hs):
                arch_g3[arch] = 'FAIL'
            else:
                arch_g3[arch] = 'INSUFFICIENT'

        # W-G4: Complete-trade expectancy (unrounded floats)
        sw = blk['swing_trade']
        it = blk['intraday_trade']

        def _branch_ok(b: dict) -> bool:
            return bool(
                b['_raw_expectancy_r'] is not None
                and b['_raw_profit_factor'] is not None
                and b['_raw_expectancy_r'] > GATE_MIN_EXPECTANCY_R + ZERO_EPS_R
                and b['_raw_profit_factor'] >= GATE_MIN_PROFIT_FACTOR
                and b['_raw_censored_rate'] <= GATE_MAX_CENSORED_RATE
            )

        winning_tb = None
        if sw['_raw_expectancy_r'] is None and it['_raw_expectancy_r'] is None:
            arch_g4[arch] = 'NA'
        elif _branch_ok(sw):
            winning_tb = 'swing_trade'
            arch_g4[arch] = 'PASS'
        elif _branch_ok(it):
            winning_tb = 'intraday_trade'
            arch_g4[arch] = 'PASS'
        else:
            arch_g4[arch] = 'FAIL'

        locked_h = winning_h or 'ret_3d'
        locked_tb = winning_tb or 'swing_trade'
        rob = _metric_robustness(
            evts, horizon=locked_h, trade_branch=locked_tb,
            cost_dec=cost_dec, universe_accum=universe_accum, covered_days=covered_days,
        )
        robustness_by_arch[arch] = rob

        sh = rob['split_half']
        lb_ex = rob['leave_best_symbol_out_excess']
        lb_tr = rob['leave_best_symbol_out_trade']
        if (
            sh['status'] != 'OK'
            or lb_ex['_raw_remaining_excess_bp'] is None
            or lb_tr['_raw_remaining_trade_r'] is None
        ):
            arch_g6[arch] = 'INSUFFICIENT' if evts else 'NA'
        else:
            ex_robust = (
                sh['first_half']['_raw_excess_bp'] > ZERO_EPS_BP
                and sh['second_half']['_raw_excess_bp'] > ZERO_EPS_BP
                and lb_ex['_raw_remaining_excess_bp'] > ZERO_EPS_BP
            )
            tr_robust = (
                sh['first_half']['_raw_trade_r'] > ZERO_EPS_R
                and sh['second_half']['_raw_trade_r'] > ZERO_EPS_R
                and lb_tr['_raw_remaining_trade_r'] > ZERO_EPS_R
            )
            arch_g6[arch] = 'PASS' if (ex_robust and tr_robust) else 'FAIL'

        if arch_g3[arch] == 'PASS' and arch_g4[arch] == 'PASS' and arch_g6[arch] == 'PASS':
            assert winning_h is not None and winning_tb is not None
            h_sync_syms = _used_sync_symbols(evts, (winning_h,), cost_dec, universe_accum)
            qualifying_details[arch] = {
                'winning_horizon': winning_h,
                'horizon_valid_n': blk['horizons'][winning_h]['primary_excess']['n'],
                'horizon_sync_symbols': len(h_sync_syms),
                'winning_trade_branch': winning_tb,
                'trade_valid_n': blk[winning_tb]['n'],
            }

    robustness_by_arch['ALL_BULL_COMBINED'] = _metric_robustness(
        events_by_arch['ALL_BULL_COMBINED'], horizon='ret_3d', trade_branch='swing_trade',
        cost_dec=cost_dec, universe_accum=universe_accum, covered_days=covered_days,
    )

    def _agg_arch_gate(m: dict[str, str], desc: str) -> dict:
        if any(v == 'PASS' for v in m.values()):
            st = 'PASS'
        elif any(v == 'FAIL' for v in m.values()):
            st = 'FAIL'
        elif any(v == 'INSUFFICIENT' for v in m.values()):
            st = 'INSUFFICIENT'
        else:
            st = 'NA'
        return {'status': st, 'by_archetype': m, 'detail': desc}

    gates['W-G3_unbiased_excess'] = _agg_arch_gate(
        arch_g3, f'Synchronized benchmark excess mean>0 & NW-t>={GATE_MIN_EXCESS_NW_T} (per archetype)'
    )
    gates['W-G4_complete_trade'] = _agg_arch_gate(
        arch_g4, f'Expectancy R>{GATE_MIN_EXPECTANCY_R} & PF>={GATE_MIN_PROFIT_FACTOR} & cens<={GATE_MAX_CENSORED_RATE}'
    )

    # W-G5: Applicability strictly by `is_1m_track`; requires >= 1 executable legacy fill/active day!
    vs_leg = portfolio_summary.get('mtf_vs_legacy_1m')
    leg_port = portfolio_summary.get('legacy_1m')
    leg_active_ok = (
        legacy_exec_total > 0
        and leg_port is not None
        and (leg_port.get('active_days') or 0) > 0
    )
    if not is_1m_track:
        gates['W-G5_portfolio_vs_legacy'] = {'status': 'NA', 'detail': 'Inapplicable on coarse 5m/15m track'}
    elif not has_legacy_baseline or vs_leg is None or vs_leg['port_days'] < 2 or vs_leg['_raw_daily_diff_bp'] is None:
        gates['W-G5_portfolio_vs_legacy'] = {'status': 'INSUFFICIENT', 'detail': 'Missing or insufficient 1m legacy baseline'}
    elif not leg_active_ok:
        gates['W-G5_portfolio_vs_legacy'] = {
            'status': 'INSUFFICIENT',
            'detail': f'Legacy 1m baseline has 0 executable fills or active days (exec={legacy_exec_total})',
        }
    elif vs_leg['_raw_daily_diff_nw_t'] is None:
        if vs_leg['_raw_daily_diff_bp'] < -ZERO_EPS_BP:
            gates['W-G5_portfolio_vs_legacy'] = {
                'status': 'FAIL',
                'detail': f"Constant negative daily_diff={vs_leg['_raw_daily_diff_bp']:.6f}bp (zero variance)",
            }
        elif vs_leg['_raw_daily_diff_bp'] > ZERO_EPS_BP:
            gates['W-G5_portfolio_vs_legacy'] = {
                'status': 'PASS',
                'detail': f"Constant positive daily_diff={vs_leg['_raw_daily_diff_bp']:.6f}bp (zero variance)",
            }
        else:
            gates['W-G5_portfolio_vs_legacy'] = {
                'status': 'INSUFFICIENT',
                'detail': 'Zero paired daily difference (0bp, zero variance)',
            }
    else:
        ok5 = vs_leg['_raw_daily_diff_nw_t'] > GATE_PORTFOLIO_MIN_DIFF_T
        gates['W-G5_portfolio_vs_legacy'] = {
            'status': 'PASS' if ok5 else 'FAIL',
            'detail': f"daily_diff={vs_leg['daily_diff_bp']}bp (NW-t={vs_leg['daily_diff_nw_t']})",
        }

    gates['W-G6_robustness'] = _agg_arch_gate(
        arch_g6, 'Metric-locked split-half & leave-best-symbol-out positive on BOTH excess & trade branch'
    )

    # W-G7: Role-separated warnings with usable counts + two-sample day-clustered uncertainty
    ext_w = warnings_summary['extended_warn']
    ext_cands = [ext_w['horizons'][h]['primary_excess'] for h in ('ret_close', 'ret_3d')]
    ext_usable = [
        x for x in ext_cands
        if x['n'] >= MIN_WARN_SIGNALS and x['days'] >= MIN_WARN_DAYS and x['_raw_mean_bp'] is not None
    ]
    if not ext_usable:
        g7a = 'INSUFFICIENT' if ext_w['n_emitted'] > 0 else 'NA'
    else:
        g7a = 'PASS' if any(
            x['_raw_mean_bp'] < GATE_EXTENDED_WARN_MAX_EXCESS_BP - ZERO_EPS_BP
            and (
                (x['_raw_nw_t'] is not None and x['_raw_nw_t'] <= GATE_EXTENDED_WARN_MAX_NW_T)
                or (x['_raw_nw_t'] is None and x['_raw_se_zero'])
            )
            for x in ext_usable
        ) else 'FAIL'

    brk_w = warnings_summary['breakdown_risk']
    brk_cands = [brk_w['tail_atr_3d'], brk_w['tail_fixed_3d']]
    brk_usable = [
        x for x in brk_cands
        if x['n'] >= MIN_WARN_SIGNALS and x['days'] >= MIN_WARN_DAYS and x['_raw_lift'] is not None
    ]
    if not brk_usable:
        g7b = 'INSUFFICIENT' if brk_w['n_emitted'] > 0 else 'NA'
    else:
        g7b = 'PASS' if any(
            x['_raw_lift'] >= GATE_BREAKDOWN_MIN_TAIL_LIFT
            and (
                (x['_raw_excess_rate_nw_t'] is not None and x['_raw_excess_rate_nw_t'] >= GATE_BREAKDOWN_MIN_NW_T)
                or (
                    x['_raw_excess_rate_nw_t'] is None
                    and x.get('_raw_excess_rate_se_zero', False)
                    and x.get('_raw_excess_rate_diff') is not None
                    and x['_raw_excess_rate_diff'] > ZERO_EPS_RET
                )
            )
            for x in brk_usable
        ) else 'FAIL'

    if 'PASS' in (g7a, g7b) and 'FAIL' not in (g7a, g7b):
        g7_status = 'PASS'
    elif 'PASS' in (g7a, g7b):
        g7_status = 'PARTIAL'
    elif 'FAIL' in (g7a, g7b):
        g7_status = 'FAIL'
    elif 'INSUFFICIENT' in (g7a, g7b):
        g7_status = 'INSUFFICIENT'
    else:
        g7_status = 'NA'

    gates['W-G7_warning_roles'] = {
        'status': g7_status,
        'extended_warn': g7a,
        'breakdown_risk': g7b,
        'detail': f'EXTENDED_WARN={g7a}, BREAKDOWN_RISK(Lift>={GATE_BREAKDOWN_MIN_TAIL_LIFT}, 2-sample NW-t>={GATE_BREAKDOWN_MIN_NW_T})={g7b}',
    }

    # W-G8: Strict valid outcomes + distinct symbols actually supplying/receiving scored comparisons!
    qualified_archetypes = sorted(qualifying_details)
    sufficient_archetypes = [
        a for a, det in qualifying_details.items()
        if det['horizon_valid_n'] >= MIN_VALID_SIGNALS
        and det['trade_valid_n'] >= MIN_VALID_SIGNALS
        and det['horizon_sync_symbols'] >= MIN_CROSS_SECTION_SYMBOLS
    ]
    suf_ok = (
        bool(sufficient_archetypes)
        and eval_days_count >= MIN_OOS_TRADING_DAYS
        and is_oos
    )
    best_sync = max((d['horizon_sync_symbols'] for d in qualifying_details.values()), default=synchronized_symbol_count)
    gates['W-G8_sufficiency'] = {
        'status': 'PASS' if suf_ok else 'INSUFFICIENT',
        'qualified_archetypes': qualified_archetypes,
        'sufficient_archetypes': sufficient_archetypes,
        'qualifying_details': qualifying_details,
        'detail': (
            f'qualified={qualified_archetypes or "NONE"}, sufficient={sufficient_archetypes or "NONE"}, '
            f'days={eval_days_count} (req>={MIN_OOS_TRADING_DAYS}), '
            f'scored_sync_syms={best_sync} (req>={MIN_CROSS_SECTION_SYMBOLS}), is_oos={is_oos}'
        ),
    }

    g2_st = gates['W-G2_noise_reduction']['status']
    g5_st = gates['W-G5_portfolio_vs_legacy']['status']
    if gates['W-G1_causality']['status'] != 'PASS':
        verdict = 'INVALID'
    elif g2_st == 'FAIL' or g5_st == 'FAIL':
        verdict = 'REJECT'
    elif qualified_archetypes:
        if g2_st == 'INSUFFICIENT' or g5_st == 'INSUFFICIENT' or gates['W-G8_sufficiency']['status'] != 'PASS':
            verdict = 'PROVISIONAL'
        else:
            verdict = 'ACCEPT'
    elif g2_st == 'PASS' or g7a == 'PASS' or g7b == 'PASS':
        verdict = 'RADAR_ONLY'
    elif all(
        arch_g3[a] != 'FAIL'
        and arch_g4[a] != 'FAIL'
        and arch_g6[a] != 'FAIL'
        for a in PRIMARY_BULL_ARCHETYPES
    ):
        verdict = 'PROVISIONAL'
    else:
        verdict = 'REJECT'

    return gates, verdict, robustness_by_arch


def _strip_internal_fields(obj):
    if isinstance(obj, dict):
        return {k: _strip_internal_fields(v) for k, v in obj.items() if not k.startswith('_raw_')}
    if isinstance(obj, list):
        return [_strip_internal_fields(x) for x in obj]
    return obj


def build_report_markdown(report: dict) -> str:
    meta = report['meta']
    gates = report['gates']
    verdict = report['verdict']
    lines = [
        f"# 盯盘信号评测报告（`{meta['standard_version']}`）",
        '',
        f"- **最终结论**：**`{verdict}`**",
        f"- **市场与周期**：`{meta['market']}`（`D1 + {meta['mid_tf']}m + {meta['low_tf']}m`，输入 `{meta['input_tf']}`，成本 `{meta['cost_bp']}bp`，粗粒度滑点 `{meta['coarse_slippage_bp']}bp`）",
        f"- **样本规模**：`{meta['synchronized_symbol_count']}` 同步标的（合格 `{meta['eligible_symbol_count']}` / 输入 `{meta['symbol_count']}`）· `{meta['eval_days_count']}` 交易日 · `{meta['stock_days']}` stock-days（窗口 `{meta['start_date'] or 'ALL'} .. {meta['end_date'] or 'ALL'}`，`is_oos={meta['is_oos']}`）",
        f"- **代码指纹**：`watch_eval.py={meta['eval_sha256'][:12]}` · `mtf_radar.py={meta['radar_sha256'][:12]}`"
        + (f" · `smc_watch.py={meta['legacy_sha256'][:12]}`" if meta.get('legacy_sha256') else ''),
        '',
        '## 一、门禁核对（`W-G1 .. W-G8`）',
        '',
        '| 门禁 | 状态 | 说明 |',
        '|---|---|---|',
    ]
    for k, v in gates.items():
        lines.append(f"| `{k}` | **{v['status']}** | {v['detail']} |")

    lines += [
        '',
        '## 二、看多入场形态分桶表现（同步无偏基准超额 + 完整交易结构）',
        '',
        '| 形态 | 触发数 (日均) | `to_close` 超额 (NW-t) | `+3d` 超额 (NW-t, 95% CI) | `+5d` 超额 (NW-t) | 对称三垒(波段) R [下界, 上界] | 完整波段交易 期望R / 胜率 / 盈亏比 / PF / `≥2R` |',
        '|---|---:|---|---|---|---|---|',
    ]
    for arch, blk in report['entry_by_archetype'].items():
        hc = blk['horizons']['ret_close']['primary_excess']
        h3 = blk['horizons']['ret_3d']['primary_excess']
        h5 = blk['horizons']['ret_5d']['primary_excess']
        stb = blk['swing_triple_barrier']
        sw = blk['swing_trade']
        lb_txt = f'{stb["expectancy_r_lower_bound"]:.4f}' if stb['expectancy_r_lower_bound'] is not None else 'None'
        ub_txt = f'{stb["expectancy_r_upper_bound"]:.4f}' if stb['expectancy_r_upper_bound'] is not None else 'None'
        lines.append(
            f"| `{arch}` | {blk['n_emitted']} ({blk['events_per_stock_day']}/d) "
            f"| `{hc['mean_bp']}bp` (t={hc['nw_t']}, n={hc['n']}) "
            f"| `{h3['mean_bp']}bp` (t={h3['nw_t']}, [{h3['boot_ci_low_bp']}, {h3['boot_ci_high_bp']}]) "
            f"| `{h5['mean_bp']}bp` (t={h5['nw_t']}) "
            f"| `{stb['expectancy_r']}R` [{lb_txt}, {ub_txt}] (amb={stb['ambiguous_dual_touch_count']}, cens={stb['censored_count']}) "
            f"| `{sw['expectancy_r']}R` (n={sw['n']}) / {sw['win_rate']} / {sw['payoff_ratio']} / PF={sw['profit_factor']} / {sw['big_winner_2r_rate']} |"
        )

    lines += [
        '',
        '## 三、严格嵌套三层消融与同段回踩微择时对照（统一退出规则）',
        '',
        '| 消融层 / 对照分支 | 笔数 | `+3d` 同步超额 (NW-t) | 完整波段 期望R / PF | 组合总收益 / 最大回撤 / Sharpe |',
        '|---|---:|---|---|---|',
    ]
    ab = report['ablation']
    port = report['portfolio']
    for key, label, pkey in (
        ('D1_ONLY', 'Layer 1: 仅日线多头 (`D1_ONLY`)', 'd1_only'),
        ('D1_MID', 'Layer 2: 日线多头 + 中层就绪 (`D1_MID`)', 'd1_mid'),
        ('FULL_MTF_BULL_D1', 'Layer 3: 日线多头 + 完整三层 (`FULL_MTF_BULL_D1`)', 'full_d1'),
        ('PULLBACK_WAIT', '微择时分支 A: 同段回踩前瞻即买 (`PULLBACK_WAIT`)', None),
        ('PULLBACK_TURN_EPISODE_FIRST', '微择时分支 B: 同段首次 15m 确认 (`PULLBACK_TURN_EPISODE_FIRST`)', None),
        ('FULL_MTF', '全量雷达看多 (`FULL_MTF`)', 'mtf'),
    ):
        blk = ab[key]
        h3 = blk['horizons']['ret_3d']['primary_excess']
        sw = blk['swing_trade']
        p_txt = '-'
        if pkey and pkey in port and port[pkey] is not None:
            ps = port[pkey]
            p_txt = f"{ps['total_return_pct']}% / -{ps['max_drawdown_pct']}% / {ps['annualized_sharpe']}"
        lines.append(
            f"| {label} | {blk['n_emitted']} | `{h3['mean_bp']}bp` (t={h3['nw_t']}) "
            f"| `{sw['expectancy_r']}R` / PF={sw['profit_factor']} | {p_txt} |"
        )

    w = report['warnings']
    ew = w['extended_warn']
    bw = w['breakdown_risk']
    lines += [
        '',
        '## 四、预警信号按角色独立评测',
        '',
        f"- **`EXTENDED_WARN`（高位滞涨减仓/做 T 预警，发射={ew['n_emitted']}）**："
        f"`to_close` 超额 `{ew['horizons']['ret_close']['primary_excess']['mean_bp']}bp` (t={ew['horizons']['ret_close']['primary_excess']['nw_t']}, n={ew['horizons']['ret_close']['primary_excess']['n']})，"
        f"`+3d` 超额 `{ew['horizons']['ret_3d']['primary_excess']['mean_bp']}bp` (t={ew['horizons']['ret_3d']['primary_excess']['nw_t']}, n={ew['horizons']['ret_3d']['primary_excess']['n']})，"
        f"3 日含当日尾盘最大回撤大于最大涨幅占比 `{ew['drawdown_exceeds_upside_3d_rate']}`。",
        f"- **`BREAKDOWN_RISK`（结构破位防守止损灯，发射={bw['n_emitted']}）**："
        f"`+3d` 波动归一化左尾深跌（≤−{TAIL_DROP_ATR_MULT}×D1_ATR）发生率 `{bw['tail_atr_3d']['signal_rate']}` vs 基率 `{bw['tail_atr_3d']['base_rate']}`，"
        f"**Lift = `{bw['tail_atr_3d']['lift']}x`**（两样本日聚类 NW-t=`{bw['tail_atr_3d']['excess_rate_nw_t']}`，n=`{bw['tail_atr_3d']['n']}`，Recall `{bw['tail_atr_3d']['stock_day_recall']}`）；"
        f"固定 −{int(TAIL_DROP_FIXED_PCT * 100)}% 深跌 **Lift = `{bw['tail_fixed_3d']['lift']}x`**（NW-t=`{bw['tail_fixed_3d']['excess_rate_nw_t']}`）。",
    ]

    if port.get('legacy_1m') is not None:
        lp = port['legacy_1m']
        lp2 = port.get('legacy_1m_tpb2')
        lp_lt2 = port.get('legacy_1m_tpb_lt2')
        mp = port['mtf']
        diff = port['mtf_vs_legacy_1m']
        lines += [
            '',
            '## 五、策略级组合对比（MTF vs 旧 1m，固定仓位权重 `1/N`）',
            '',
            f"- **MTF 组合**：`{mp['n_trades']}` 笔（截断 `{mp['censored_trades']}`），总收益 `{mp['total_return_pct']}%`，最大回撤 `-{mp['max_drawdown_pct']}%`，Sharpe `{mp['annualized_sharpe']}`，PF `{mp['trade_profit_factor']}`。",
            f"- **旧 1m 组合（全量）**：`{lp['n_trades']}` 笔（降噪比 `{report['noise_ratio_vs_legacy_1m']}`），总收益 `{lp['total_return_pct']}%`，最大回撤 `-{lp['max_drawdown_pct']}%`，Sharpe `{lp['annualized_sharpe']}`，PF `{lp['trade_profit_factor']}`。",
        ]
        if lp2 is not None:
            lines.append(
                f"- **旧 1m 组合（`tpb>=2` 独立子集）**：`{lp2['n_trades']}` 笔（降噪比 `{report['noise_ratio_vs_legacy_1m_tpb2']}`），总收益 `{lp2['total_return_pct']}%`，最大回撤 `-{lp2['max_drawdown_pct']}%`，Sharpe `{lp2['annualized_sharpe']}`，PF `{lp2['trade_profit_factor']}`。"
            )
        if lp_lt2 is not None:
            lines.append(
                f"- **旧 1m 组合（`tpb<2` 独立子集）**：`{lp_lt2['n_trades']}` 笔（总收益 `{lp_lt2['total_return_pct']}%`，最大回撤 `-{lp_lt2['max_drawdown_pct']}%`，Sharpe `{lp_lt2['annualized_sharpe']}`，PF `{lp_lt2['trade_profit_factor']}`）。"
            )
        lines.append(
            f"- **固定窗口日收益配对差 (`MTF - 旧 1m`)**：`{diff['daily_diff_bp']}bp/日`（Newey-West `t={diff['daily_diff_nw_t']}`，`{diff['port_days']}` 交易日）。"
        )

    lines.append('')
    return '\n'.join(lines)


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def audit_evaluator_prefix_invariance(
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
    session_cal: SessionCalendar | None = None,
    index_bench: IndexBenchmark | None = None,
    smc_mod=None,
    checkpoints: int = 2,
    full_res: dict | None = None,
) -> tuple[str, int, int]:
    """Runtime W-G1 prefix-invariance audit on the ACTUAL evaluator signal, fill & legacy 1m paths.

    Truncates intraday bars (`time_key <= cut_ts`), daily bars (`day < cut_day`),
    IndexBenchmark (`<= cut_ts` / `< cut_day`), and SessionCalendar (`<= cut_day`) at each
    checkpoint; compares signal timestamps, archetypes, regimes, entry timestamps AND exact
    entry prices (plus legacy 1m marks when `smc_mod` is present).

    Returns `(status, n_checkpoints_verified, n_compared_events)` where `status` is:
      - `'FAIL'`: ANY checkpoint detected a mismatch (caller MUST latch failure!)
      - `'PASS'`: >= 1 checkpoint verified AND >= 1 emitted signal/event actually compared
      - `'EMPTY'`: 0 mismatches, but 0 emitted events existed to compare on this symbol
    """
    pre_aligned_cn = raw_bars is None
    source_tf = _validate_eval_tf(profile, input_tf, pre_aligned_cn=pre_aligned_cn)
    if full_res is None:
        full_res = evaluate_symbol(
            code=code, profile=profile, input_tf=input_tf, daily_bars=daily_bars,
            raw_bars=raw_bars, low_bars=low_bars, mid_bars=mid_bars,
            start_date=start_date, end_date=end_date, cost_bp_override=0.0,
            smc_mod=smc_mod, index_bench=index_bench, session_cal=session_cal,
        )
    if raw_bars is not None:
        clean_raw = _filter_continuous_path_bars(raw_bars, profile, source_tf, session_cal=session_cal)
        low_list = radar.resample_bars(clean_raw, profile.market, profile.low_tf, source_tf=source_tf)
    else:
        assert low_bars is not None
        clean_raw = []
        clean_low = _filter_continuous_path_bars(low_bars, profile, profile.low_tf, session_cal=session_cal)
        low_list = radar.resample_bars(clean_low, profile.market, profile.low_tf, source_tf=profile.low_tf)

    def _in_audit_win(day_str: str) -> bool:
        if not _in_window(day_str, start_date, end_date):
            return False
        if session_cal is not None and session_cal.explicit_schedule:
            return day_str in session_cal.day_to_idx
        return date.fromisoformat(day_str).weekday() < 5

    win_lows = [b for b in low_list if _in_audit_win(b.day)]
    win_m1 = (
        [b for b in clean_raw if _in_audit_win(b.day)]
        if (input_tf == '1m' and smc_mod is not None)
        else []
    )
    if not win_lows and not win_m1:
        return 'EMPTY', 0, 0

    def _sig_fingerprint(res: dict, cut_ts: str) -> tuple[tuple, int]:
        def _ent(evts: list[EntryEvent]):
            return [
                (
                    e.sig_time_key, e.archetype, e.daily_bias, e.index_regime,
                    e.entry_time_key if (e.entry_time_key and e.entry_time_key <= cut_ts) else None,
                    e.entry_px if (e.entry_time_key and e.entry_time_key <= cut_ts) else None,
                )
                for e in evts if e.sig_time_key <= cut_ts
            ]
        def _wrn(evts: list[WarnEvent]):
            return [
                (
                    w.sig_time_key, w.state, w.daily_bias, w.index_regime,
                    w.entry_time_key if (w.entry_time_key and w.entry_time_key <= cut_ts) else None,
                    w.entry_px if (w.entry_time_key and w.entry_time_key <= cut_ts) else None,
                )
                for w in evts if w.sig_time_key <= cut_ts
            ]
        def _leg(items: list[tuple[str, str | None, float | None]]):
            return [
                (
                    s_tk,
                    e_tk if (e_tk and e_tk <= cut_ts) else None,
                    e_px if (e_tk and e_tk <= cut_ts) else None,
                )
                for s_tk, e_tk, e_px in items if s_tk <= cut_ts
            ]
        parts = (
            _ent(res['mtf_bull']),
            _wrn(res['mtf_warn']),
            _ent(res['d1_only']),
            _ent(res['d1_mid']),
            _ent(res['pullback_wait']),
            _ent(res['pullback_turn_episode_first']),
            _leg(res['legacy_sig_audit']),
        )
        return parts, sum(len(p) for p in parts)

    def _check_cut(cut_ts: str) -> tuple[bool, int]:
        cut_day = cut_ts[:10]
        # Normalize timestamps BEFORE prefix slicing so ISO `T`-separated timestamps slice identically to CSV!
        trunc_daily = [
            nb for b in daily_bars
            if (nb := _normalize_valid_bar(b, daily=True)) is not None and nb.day < cut_day
        ]
        trunc_raw = (
            [nb for b in raw_bars if (nb := _normalize_valid_bar(b, daily=False)) is not None and nb.time_key <= cut_ts]
            if raw_bars is not None
            else None
        )
        trunc_low = (
            [nb for b in low_bars if (nb := _normalize_valid_bar(b, daily=False)) is not None and nb.time_key <= cut_ts]
            if low_bars is not None
            else None
        )
        trunc_mid = (
            [nb for b in mid_bars if (nb := _normalize_valid_bar(b, daily=False)) is not None and nb.time_key <= cut_ts]
            if mid_bars is not None
            else None
        )
        trunc_idx = index_bench.truncate_to(cut_ts) if index_bench is not None else None
        if session_cal is not None:
            if session_cal.explicit_schedule:
                trunc_cal = session_cal.truncate_to(cut_day)
            else:
                # Causally exclude any day already observed trading past half-day close <= cut_ts!
                hd_close_1m = _half_day_close_minute(profile)
                t_full_days: set[str] = {
                    d for d, tk in session_cal.first_post_hd_ts.items() if tk <= cut_ts
                }
                if hd_close_1m is not None:
                    for b in (trunc_raw or trunc_low or ()):
                        m = radar._parse_intraday_minute(b.time_key)
                        if m is not None and m > hd_close_1m:
                            t_full_days.add(b.day)
                t_half = (set(trunc_idx.inferred_half_days) if trunc_idx is not None else set()) - t_full_days
                if trunc_idx is not None and (trunc_idx.inferred_half_days & t_full_days):
                    trunc_idx = trunc_idx.with_schedule(
                        explicit_days=trunc_idx._explicit_days,
                        explicit_half_days=t_half,
                        allow_infer_half_days=False,
                    )
                t_idx_days = set(trunc_idx.days) if trunc_idx is not None else set()
                t_auth_since = dict(trunc_idx.authoritative_since_map) if trunc_idx is not None else {}
                if index_bench is not None:
                    # Official daily index calendar membership is known on `cut_day` itself (`<= cut_day`),
                    # while `trunc_idx._raw_daily` strictly excludes `cut_day`'s closing price (`< cut_day`).
                    for d in index_bench._official_daily_close_map:
                        if d <= cut_day:
                            t_idx_days.add(d)
                            t_auth_since[d] = ''
                trunc_cal = SessionCalendar(
                    session_cal.market,
                    [d for d in session_cal.days if d <= cut_day],
                    half_days=t_half,
                    is_authoritative=bool(t_idx_days),
                    explicit_schedule=False,
                    authoritative_days=t_idx_days,
                    authoritative_since=t_auth_since,
                    first_post_hd_ts={d: tk for d, tk in session_cal.first_post_hd_ts.items() if tk <= cut_ts},
                )
        else:
            trunc_cal = None
        pref_res = evaluate_symbol(
            code=code, profile=profile, input_tf=input_tf, daily_bars=trunc_daily,
            raw_bars=trunc_raw, low_bars=trunc_low, mid_bars=trunc_mid,
            start_date=start_date, end_date=end_date, cost_bp_override=0.0,
            smc_mod=smc_mod, index_bench=trunc_idx, session_cal=trunc_cal,
        )
        fp_full, cnt_full = _sig_fingerprint(full_res, cut_ts)
        fp_pref, _cnt_pref = _sig_fingerprint(pref_res, cut_ts)
        return fp_pref == fp_full, cnt_full

    cut_ts_list: list[str] = []
    if len(win_lows) >= 2:
        step = max(1, len(win_lows) // (checkpoints + 1))
        idxs_set = {min(len(win_lows) - 2, step * k) for k in range(1, checkpoints + 1)}
        if len(win_lows) >= 3:
            idxs_set.add(len(win_lows) - 2)
        cut_ts_list = [win_lows[i].time_key for i in sorted(i for i in idxs_set if 0 <= i < len(win_lows) - 1)]
    elif len(win_lows) == 1:
        cut_ts_list = [win_lows[0].time_key]
    elif len(win_m1) >= 2:
        cut_ts_list = [win_m1[len(win_m1) // 2].time_key, win_m1[-2].time_key]
    elif len(win_m1) == 1:
        cut_ts_list = [win_m1[0].time_key]

    # On 1m track with legacy marks, audit EVERY 1m-only session day (whether win_lows is empty OR non-empty!)
    if win_m1:
        win_low_days = {b.day for b in win_lows}
        first_low_ts = win_lows[0].time_key if win_lows else None
        extra_leg_by_day: dict[str, str] = {}
        for s_tk, e_tk, _p in full_res['legacy_sig_audit']:
            s_day = s_tk[:10]
            if first_low_ts is not None and s_tk < first_low_ts:
                cand_ts = e_tk if (e_tk and e_tk < first_low_ts) else s_tk
                if s_day not in extra_leg_by_day or cand_ts > extra_leg_by_day[s_day]:
                    extra_leg_by_day[s_day] = cand_ts
            elif s_day not in win_low_days:
                cand_ts = e_tk if (e_tk and e_tk[:10] == s_day) else s_tk
                if s_day not in extra_leg_by_day or cand_ts > extra_leg_by_day[s_day]:
                    extra_leg_by_day[s_day] = cand_ts
        for d in sorted(extra_leg_by_day):
            cut_ts_list.append(extra_leg_by_day[d])

    # ALWAYS audit the final emitted signal, its executable fill timestamp, EVERY missing-weekday gap-crossing fill,
    # AND EVERY expected next-bar fill slot of unfilled signals (no sampling cap!) so no future-dependent or erased fill can escape W-G1!
    path_tks = [b.time_key for b in (clean_raw if raw_bars is not None else low_list)]
    next_offset = (ENTRY_LATENCY_1M_BARS - 1) if input_tf == '1m' else 0
    all_sig_tks: list[str] = []
    all_fill_tks: list[str] = []
    gap_fill_tks: set[str] = set()
    unfilled_next_tks: set[str] = set()
    for key in ('mtf_bull', 'd1_only', 'd1_mid', 'pullback_wait', 'pullback_turn_episode_first'):
        for e in full_res[key]:
            all_sig_tks.append(e.sig_time_key)
            if e.entry_time_key:
                all_fill_tks.append(e.entry_time_key)
                if e.entry_day and e.entry_day != e.sig_day and _has_missing_weekday(e.sig_day, e.entry_day):
                    gap_fill_tks.add(e.entry_time_key)
            else:
                nxt_i = bisect_right(path_tks, e.sig_time_key) + next_offset
                if 0 <= nxt_i < len(path_tks):
                    unfilled_next_tks.add(path_tks[nxt_i])
    for w in full_res['mtf_warn']:
        all_sig_tks.append(w.sig_time_key)
        if w.entry_time_key:
            all_fill_tks.append(w.entry_time_key)
            if w.entry_day and w.entry_day != w.sig_day and _has_missing_weekday(w.sig_day, w.entry_day):
                gap_fill_tks.add(w.entry_time_key)
        else:
            nxt_i = bisect_right(path_tks, w.sig_time_key) + next_offset
            if 0 <= nxt_i < len(path_tks):
                unfilled_next_tks.add(path_tks[nxt_i])
    for s_tk, e_tk, _p in full_res['legacy_sig_audit']:
        all_sig_tks.append(s_tk)
        if e_tk:
            all_fill_tks.append(e_tk)
            if e_tk[:10] != s_tk[:10] and _has_missing_weekday(s_tk[:10], e_tk[:10]):
                gap_fill_tks.add(e_tk)
        else:
            nxt_i = bisect_right(path_tks, s_tk) + next_offset
            if 0 <= nxt_i < len(path_tks):
                unfilled_next_tks.add(path_tks[nxt_i])
    if all_sig_tks:
        cut_ts_list.append(max(all_sig_tks))
    if all_fill_tks:
        cut_ts_list.append(max(all_fill_tks))
    for g_tk in sorted(gap_fill_tks):
        cut_ts_list.append(g_tk)
    for u_tk in sorted(unfilled_next_tks):
        cut_ts_list.append(u_tk)

    verified = 0
    compared_events = 0
    checked_set: set[str] = set()
    for cut_ts in cut_ts_list:
        if cut_ts in checked_set:
            continue
        checked_set.add(cut_ts)
        ok, cnt = _check_cut(cut_ts)
        if not ok:
            return 'FAIL', verified, compared_events
        verified += 1
        compared_events += cnt

    if verified > 0 and compared_events > 0:
        return 'PASS', verified, compared_events
    return 'EMPTY', verified, 0


def _finalize_report(
    *,
    profile: radar.MarketProfile,
    input_tf: str,
    base_cost_bp: float,
    coarse_slip_bp: float,
    cost_dec: float,
    seed: int,
    start_date: str | None,
    end_date: str | None,
    is_oos: bool,
    causality_status: str,
    causality_detail: str,
    symbols_done: list[str],
    total_stock_days: int,
    all_eval_days: set[str],
    all_path_eval_days: set[str] | None = None,
    session_cal: SessionCalendar,
    accum: UniverseAccumulators,
    mtf_bull: list[EntryEvent],
    mtf_warn: list[WarnEvent],
    d1_only: list[EntryEvent],
    d1_mid: list[EntryEvent],
    full_bull_d1: list[EntryEvent],
    pb_wait: list[EntryEvent],
    pb_ep_turn: list[EntryEvent],
    mtf_trades: list[PortfolioTrade],
    d1_only_trades: list[PortfolioTrade],
    d1_mid_trades: list[PortfolioTrade],
    full_d1_trades: list[PortfolioTrade],
    legacy_trades: list[PortfolioTrade],
    legacy_tpb2_trades: list[PortfolioTrade],
    legacy_tpb_lt2_trades: list[PortfolioTrade] | None = None,
    legacy_buy_total: int,
    legacy_buy_tpb2_total: int,
    legacy_buy_tpb_lt2_total: int = 0,
    legacy_exec_total: int | None = None,
    is_1m_track: bool,
    has_legacy_baseline: bool,
    legacy_sha256: str | None,
    breakdown_hit_days_fixed: set[tuple[str, str]],
    breakdown_hit_days_atr: set[tuple[str, str]],
) -> dict:
    eval_days = sorted(all_eval_days)
    # Fixed, strategy-independent calendar anchored to explicit schedule / [start_date, end_date] when specified,
    # or to ALL observed in-window scheduled path sessions (including 1m-only sessions with 0 complete 15m bars) —
    # NEVER anchored to realized trade dates!
    fixed_port_days: list[str] = []
    covered_event_days: list[str] = []
    win_cal = [d for d in session_cal.days if _in_window(d, start_date, end_date)]
    port_obs_days = sorted(set(eval_days) | set(all_path_eval_days or ()))
    if port_obs_days or (session_cal.explicit_schedule and win_cal):
        anchor_start = (
            win_cal[0]
            if (win_cal and (session_cal.explicit_schedule or start_date is not None))
            else (port_obs_days[0] if port_obs_days else None)
        )
        anchor_end = (
            win_cal[-1]
            if (win_cal and (session_cal.explicit_schedule or end_date is not None))
            else (port_obs_days[-1] if port_obs_days else None)
        )
        if anchor_start is not None and anchor_end is not None and anchor_start <= anchor_end:
            i0 = session_cal.day_to_idx.get(anchor_start, 0)
            i1 = session_cal.day_to_idx.get(anchor_end, len(session_cal.days) - 1)
            fixed_port_days = session_cal.days[i0:min(len(session_cal.days), i1 + SWING_MAX_HOLD_DAYS + 2)]
            covered_event_days = session_cal.days[i0:min(len(session_cal.days), i1 + 2)]

    admitted_days = {
        e.entry_day or e.sig_day
        for seq in (mtf_bull, mtf_warn, d1_only, d1_mid, full_bull_d1, pb_wait, pb_ep_turn)
        for e in seq
    }
    covered_event_days = sorted(set(covered_event_days) | admitted_days)
    cal_all = sorted(set(session_cal.days) | set(covered_event_days) | set(fixed_port_days))
    cal_to_idx = {d: i for i, d in enumerate(cal_all)}

    events_by_arch: dict[str, list[EntryEvent]] = {
        arch: [e for e in mtf_bull if e.archetype == arch]
        for arch in PRIMARY_BULL_ARCHETYPES
    }
    events_by_arch['ALL_BULL_COMBINED'] = mtf_bull

    entry_by_arch: dict[str, dict] = {}
    for arch in (*PRIMARY_BULL_ARCHETYPES, 'ALL_BULL_COMBINED'):
        entry_by_arch[arch] = _summarize_entry_group(
            events_by_arch[arch], total_stock_days, cost_dec, accum, cal_to_idx,
            covered_event_days, seed=seed, tag=arch,
        )

    ablation = {
        'D1_ONLY': _summarize_entry_group(
            d1_only, total_stock_days, cost_dec, accum, cal_to_idx,
            covered_event_days, seed=seed, tag='D1_ONLY',
        ),
        'D1_MID': _summarize_entry_group(
            d1_mid, total_stock_days, cost_dec, accum, cal_to_idx,
            covered_event_days, seed=seed, tag='D1_MID',
        ),
        'FULL_MTF_BULL_D1': _summarize_entry_group(
            full_bull_d1, total_stock_days, cost_dec, accum, cal_to_idx,
            covered_event_days, seed=seed, tag='FULL_D1',
        ),
        'PULLBACK_WAIT': _summarize_entry_group(
            pb_wait, total_stock_days, cost_dec, accum, cal_to_idx,
            covered_event_days, seed=seed, tag='PB_WAIT',
        ),
        'PULLBACK_TURN_EPISODE_FIRST': _summarize_entry_group(
            pb_ep_turn, total_stock_days, cost_dec, accum, cal_to_idx,
            covered_event_days, seed=seed, tag='PB_EP_TURN',
        ),
        'FULL_MTF': entry_by_arch['ALL_BULL_COMBINED'],
        'pullback_episode_confirm_rate': (
            round(len(pb_ep_turn) / len(pb_wait), 4) if pb_wait else None
        ),
    }
    warnings_summary = _summarize_warnings(
        mtf_warn, total_stock_days, accum,
        breakdown_hit_days_fixed, breakdown_hit_days_atr,
        cal_to_idx, covered_event_days, seed=seed,
    )

    u_slots = max(1, len(set(symbols_done)))
    mtf_port, mtf_series = _summarize_portfolio(mtf_trades, fixed_port_days, cal_to_idx, universe_size=u_slots)
    d1_port, d1_series = _summarize_portfolio(d1_only_trades, fixed_port_days, cal_to_idx, universe_size=u_slots)
    d1m_port, d1m_series = _summarize_portfolio(d1_mid_trades, fixed_port_days, cal_to_idx, universe_size=u_slots)
    fd1_port, fd1_series = _summarize_portfolio(full_d1_trades, fixed_port_days, cal_to_idx, universe_size=u_slots)

    portfolio_block: dict = {
        'mtf': mtf_port,
        'd1_only': d1_port,
        'd1_mid': d1m_port,
        'full_d1': fd1_port,
        'mtf_vs_d1_only': _compare_portfolio_series(mtf_series, d1_series, fixed_port_days, cal_to_idx),
        'mtf_vs_d1_mid': _compare_portfolio_series(mtf_series, d1m_series, fixed_port_days, cal_to_idx),
        'full_d1_vs_d1_only': _compare_portfolio_series(fd1_series, d1_series, fixed_port_days, cal_to_idx),
        'legacy_1m': None,
        'legacy_1m_tpb2': None,
        'legacy_1m_tpb_lt2': None,
        'mtf_vs_legacy_1m': None,
    }
    eff_legacy_exec = len(legacy_trades) if legacy_exec_total is None else int(legacy_exec_total)
    raw_noise_ratio = None
    noise_ratio = None
    noise_ratio_tpb2 = None
    if has_legacy_baseline:
        leg_port, leg_series = _summarize_portfolio(legacy_trades, fixed_port_days, cal_to_idx, universe_size=u_slots)
        leg2_port, _ = _summarize_portfolio(legacy_tpb2_trades, fixed_port_days, cal_to_idx, universe_size=u_slots)
        leg_lt2_port, _ = _summarize_portfolio(
            legacy_tpb_lt2_trades or [], fixed_port_days, cal_to_idx, universe_size=u_slots
        )
        portfolio_block['legacy_1m'] = leg_port
        portfolio_block['legacy_1m_tpb2'] = leg2_port
        portfolio_block['legacy_1m_tpb_lt2'] = leg_lt2_port
        portfolio_block['mtf_vs_legacy_1m'] = _compare_portfolio_series(
            mtf_series, leg_series, fixed_port_days, cal_to_idx
        )
        portfolio_block['mtf_vs_legacy_1m']['legacy_buy_emitted'] = legacy_buy_total
        portfolio_block['mtf_vs_legacy_1m']['legacy_buy_tpb2_emitted'] = legacy_buy_tpb2_total
        portfolio_block['mtf_vs_legacy_1m']['legacy_buy_tpb_lt2_emitted'] = legacy_buy_tpb_lt2_total
        portfolio_block['mtf_vs_legacy_1m']['legacy_executable_fills'] = eff_legacy_exec
        if legacy_buy_total > 0:
            raw_noise_ratio = len(mtf_bull) / legacy_buy_total
            noise_ratio = round(raw_noise_ratio, 4)
        if legacy_buy_tpb2_total > 0:
            noise_ratio_tpb2 = round(len(mtf_bull) / legacy_buy_tpb2_total, 4)

    # Synchronized symbol count: ONLY distinct symbols supplying or receiving scored comparisons!
    sync_syms = _used_sync_symbols(mtf_bull, CORE_EXCESS_HORIZONS, cost_dec, accum)
    sync_sym_count = len(sync_syms)
    eligible_sym_count = len(accum.eligible_symbols)

    per_symbol: dict[str, dict] = {}
    for sym in symbols_done:
        s_bull = [e for e in mtf_bull if e.code == sym]
        s_sw = [e.swing_trade_r for e in s_bull if e.swing_trade_r is not None]
        s_r3 = [e.ret_3d - cost_dec for e in s_bull if e.ret_3d is not None]
        per_symbol[sym] = {
            'bull_n': len(s_bull),
            'day3_net_mean_bp': round(sum(s_r3) / len(s_r3) * 1e4, 2) if s_r3 else None,
            'swing_expectancy_r': round(sum(s_sw) / len(s_sw), 4) if s_sw else None,
        }

    gates, verdict, robustness_by_arch = _evaluate_gates(
        by_archetype=entry_by_arch,
        events_by_arch=events_by_arch,
        cost_dec=cost_dec,
        universe_accum=accum,
        covered_days=covered_event_days,
        warnings_summary=warnings_summary,
        portfolio_summary=portfolio_block,
        raw_noise_ratio=raw_noise_ratio,
        is_1m_track=is_1m_track,
        has_legacy_baseline=has_legacy_baseline,
        legacy_exec_total=eff_legacy_exec,
        synchronized_symbol_count=sync_sym_count,
        eval_days_count=len(eval_days),
        causality_status=causality_status,
        causality_detail=causality_detail,
        is_oos=is_oos,
    )

    raw_report = {
        'meta': {
            'standard_version': STANDARD_VERSION,
            'market': profile.market,
            'input_tf': input_tf,
            'mid_tf': profile.mid_tf,
            'low_tf': profile.low_tf,
            'aux_mid_tf': profile.aux_mid_tf,
            'cost_bp': base_cost_bp,
            'coarse_slippage_bp': coarse_slip_bp,
            'seed': seed,
            'start_date': start_date,
            'end_date': end_date,
            'is_oos': is_oos,
            'symbol_count': len(set(symbols_done)),
            'eligible_symbol_count': eligible_sym_count,
            'synchronized_symbol_count': sync_sym_count,
            'symbols': symbols_done,
            'eval_days_count': len(eval_days),
            'stock_days': total_stock_days,
            'calendar_is_authoritative': session_cal.is_authoritative,
            'half_days_count': len(session_cal.half_days),
            'eval_sha256': _file_sha256(Path(__file__).resolve()),
            'radar_sha256': _file_sha256(Path(radar.__file__).resolve()),
            'legacy_sha256': legacy_sha256,
        },
        'verdict': verdict,
        'gates': gates,
        'noise_ratio_vs_legacy_1m': noise_ratio,
        'noise_ratio_vs_legacy_1m_tpb2': noise_ratio_tpb2,
        'unconditional_universe': {
            h: round(m * 1e4, 2) if (m := accum.unconditional_mean(h)) is not None else None
            for h in ('ret_close', 'ret_1d', 'ret_3d', 'ret_5d')
        },
        'entry_by_archetype': entry_by_arch,
        'ablation': ablation,
        'warnings': warnings_summary,
        'portfolio': portfolio_block,
        'robustness': robustness_by_arch,
        'per_symbol': per_symbol,
    }
    return _strip_internal_fields(raw_report)


def run_evaluation_from_streams(
    *,
    symbol_items: list[dict],
    profile: radar.MarketProfile,
    input_tf: str,
    start_date: str | None = None,
    end_date: str | None = None,
    cost_bp_override: float | None = None,
    index_bench: IndexBenchmark | None = None,
    market_calendar: list[str] | None = None,
    half_days: set[str] | None = None,
    smc_mod=None,
    seed: int = DEFAULT_SEED,
    is_oos: bool = False,
    run_causality_audit: bool = True,
) -> dict:
    if cost_bp_override is not None and (not math.isfinite(cost_bp_override) or cost_bp_override < 0):
        raise ValueError(f'cost_bp_override must be finite and >= 0, got {cost_bp_override!r}')
    default_cost = MARKET_COST_BP.get(profile.market, profile.cost_bp)
    base_cost_bp = default_cost if cost_bp_override is None else float(cost_bp_override)
    coarse_slip_bp = (COARSE_OPEN_SLIPPAGE_BP if (input_tf != '1m' and base_cost_bp > 0) else 0.0)
    cost_dec = (base_cost_bp + coarse_slip_bp) / 1e4

    seen_codes: set[str] = set()
    pre_aligned_cn = bool(symbol_items and symbol_items[0].get('raw_bars') is None)
    source_tf_int = _validate_eval_tf(profile, input_tf, pre_aligned_cn=pre_aligned_cn)
    path_tf = profile.low_tf if pre_aligned_cn else source_tf_int

    explicit_cal = market_calendar is not None
    all_cal_dates: set[str] = set(market_calendar or ())
    all_half_days: set[str] = set(half_days or ())
    eff_index_bench = index_bench
    if eff_index_bench is not None:
        # Always align prebuilt IndexBenchmark to the replay's actual `path_tf` AND explicit calendar/half-days!
        if explicit_cal or eff_index_bench.path_tf != path_tf:
            eff_index_bench = IndexBenchmark(
                eff_index_bench._raw_intraday,
                eff_index_bench._raw_daily,
                profile,
                path_tf,
                index_source_tf=eff_index_bench._explicit_source_tf,
                explicit_days=(all_cal_dates if explicit_cal else eff_index_bench._explicit_days),
                explicit_half_days=(all_half_days if explicit_cal else eff_index_bench._explicit_half_days),
                allow_infer_half_days=(False if explicit_cal else eff_index_bench._allow_infer),
            )
        if not explicit_cal:
            all_cal_dates.update(eff_index_bench.days)
            all_half_days.update(eff_index_bench.inferred_half_days)

    first_post_hd_ts: dict[str, str] = {}
    hd_close_1m = _half_day_close_minute(profile)
    for item in symbol_items:
        c = _canonical_for_market(item['code'], profile.market)
        if c in seen_codes:
            raise ValueError(f'Duplicate canonical symbol in stream: {c}')
        seen_codes.add(c)
        if not explicit_cal:
            if item.get('daily_bars'):
                all_cal_dates.update(
                    nb.day for b in item['daily_bars']
                    if (nb := _normalize_valid_bar(b, daily=True)) is not None and date.fromisoformat(nb.day).weekday() < 5
                )
            stock_intra = item.get('raw_bars') or item.get('low_bars') or ()
            intra_tf = source_tf_int if item.get('raw_bars') else profile.low_tf
            for b in stock_intra:
                nb = _normalize_valid_bar(b, daily=False)
                if nb is None or not _is_valid_continuous_bar(nb, profile, intra_tf):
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

    # Never infer a half-day from an index outage when stocks traded continuously past half-day close!
    if not explicit_cal and first_post_hd_ts:
        all_half_days.difference_update(first_post_hd_ts)
        if eff_index_bench is not None and (eff_index_bench.inferred_half_days & set(first_post_hd_ts)):
            eff_index_bench = eff_index_bench.with_schedule(
                explicit_days=eff_index_bench._explicit_days,
                explicit_half_days=all_half_days,
                allow_infer_half_days=False,
            )

    # Authoritative ONLY on explicit calendar days OR actual aligned market index dates!
    idx_days = set(eff_index_bench.days) if eff_index_bench is not None else set()
    is_auth = bool(explicit_cal or idx_days)
    auth_days = set(all_cal_dates) if explicit_cal else (idx_days if idx_days else set())
    auth_since = None if explicit_cal else (eff_index_bench.authoritative_since_map if eff_index_bench is not None else {})
    session_cal = SessionCalendar(
        profile.market, sorted(all_cal_dates), half_days=all_half_days,
        is_authoritative=is_auth, explicit_schedule=explicit_cal,
        authoritative_days=auth_days, authoritative_since=auth_since,
        first_post_hd_ts=first_post_hd_ts,
    )

    accum = UniverseAccumulators()
    mtf_bull: list[EntryEvent] = []
    mtf_warn: list[WarnEvent] = []
    d1_only: list[EntryEvent] = []
    d1_mid: list[EntryEvent] = []
    full_bull_d1: list[EntryEvent] = []
    pb_wait: list[EntryEvent] = []
    pb_ep_turn: list[EntryEvent] = []
    mtf_trades: list[PortfolioTrade] = []
    d1_only_trades: list[PortfolioTrade] = []
    d1_mid_trades: list[PortfolioTrade] = []
    full_d1_trades: list[PortfolioTrade] = []
    legacy_trades: list[PortfolioTrade] = []
    legacy_tpb2_trades: list[PortfolioTrade] = []
    legacy_tpb_lt2_trades: list[PortfolioTrade] = []
    legacy_buy_total = 0
    legacy_buy_tpb2_total = 0
    legacy_buy_tpb_lt2_total = 0
    legacy_exec_total = 0
    breakdown_hit_fixed: set[tuple[str, str]] = set()
    breakdown_hit_atr: set[tuple[str, str]] = set()
    all_eval_days: set[str] = set()
    all_path_eval_days: set[str] = set()
    total_stock_days = 0
    symbols_done: list[str] = []

    causality_state = 'PENDING'
    causality_checkpoints = 0
    causality_events = 0
    causality_syms = 0

    for item in symbol_items:
        code_norm = _canonical_for_market(item['code'], profile.market)
        res = evaluate_symbol(
            code=code_norm, profile=profile, input_tf=input_tf,
            daily_bars=item.get('daily_bars', []),
            raw_bars=item.get('raw_bars'),
            low_bars=item.get('low_bars'),
            mid_bars=item.get('mid_bars'),
            start_date=start_date, end_date=end_date,
            cost_bp_override=cost_bp_override, smc_mod=smc_mod,
            index_bench=eff_index_bench, session_cal=session_cal,
            universe_accum=accum,
        )
        # Audit EVERY symbol (order-invariant; stops only if FAIL already latched!)
        if run_causality_audit and causality_state != 'FAIL':
            st_aud, n_chk, n_ev = audit_evaluator_prefix_invariance(
                code=code_norm, profile=profile, input_tf=input_tf,
                daily_bars=item.get('daily_bars', []),
                raw_bars=item.get('raw_bars'),
                low_bars=item.get('low_bars'),
                mid_bars=item.get('mid_bars'),
                start_date=start_date, end_date=end_date,
                session_cal=session_cal, index_bench=eff_index_bench, smc_mod=smc_mod,
                full_res=res,
            )
            if st_aud == 'FAIL':
                causality_state = 'FAIL'
            elif st_aud == 'PASS':
                causality_state = 'PASS'
                causality_checkpoints += n_chk
                causality_events += n_ev
                causality_syms += 1

        symbols_done.append(res['code'])
        total_stock_days += res['stock_days']
        all_eval_days.update(res['eval_days'])
        all_path_eval_days.update(res['path_eval_days'])
        mtf_bull.extend(res['mtf_bull'])
        mtf_warn.extend(res['mtf_warn'])
        d1_only.extend(res['d1_only'])
        d1_mid.extend(res['d1_mid'])
        full_bull_d1.extend(res['full_bull_d1'])
        pb_wait.extend(res['pullback_wait'])
        pb_ep_turn.extend(res['pullback_turn_episode_first'])
        mtf_trades.extend(res['mtf_port_trades'])
        d1_only_trades.extend(res['d1_only_port_trades'])
        d1_mid_trades.extend(res['d1_mid_port_trades'])
        full_d1_trades.extend(res['full_d1_port_trades'])
        legacy_trades.extend(res['legacy_port_trades'])
        legacy_tpb2_trades.extend(res['legacy_tpb2_port_trades'])
        legacy_tpb_lt2_trades.extend(res['legacy_tpb_lt2_port_trades'])
        legacy_buy_total += res['legacy_buy_count']
        legacy_buy_tpb2_total += res['legacy_buy_tpb2_count']
        legacy_buy_tpb_lt2_total += res['legacy_buy_tpb_lt2_count']
        legacy_exec_total += res['legacy_exec_count']
        breakdown_hit_fixed.update(res['breakdown_hit_days_fixed'])
        breakdown_hit_atr.update(res['breakdown_hit_days_atr'])

    if not run_causality_audit:
        causality_status = 'SKIPPED'
        causality_detail = 'Prefix audit skipped by caller (cannot certify ACCEPT/RADAR_ONLY)'
    elif causality_state == 'PASS':
        causality_status = 'PASS'
        causality_detail = (
            f'Evaluator prefix-invariance verified across {causality_syms} symbols / '
            f'{causality_checkpoints} checkpoints ({causality_events} signal/fill comparisons)'
        )
    elif causality_state == 'FAIL':
        causality_status = 'FAIL'
        causality_detail = 'Evaluator prefix-invariance FAILED (future bars/daily/index altered prior signals or fills)'
    else:
        causality_status = 'FAIL'
        causality_detail = 'No emitted signals/fills available to audit (cannot pass W-G1)'

    legacy_sha = (
        _file_sha256(Path(smc_mod.__file__).resolve())
        if (input_tf == '1m' and smc_mod is not None and getattr(smc_mod, '__file__', None))
        else None
    )
    return _finalize_report(
        profile=profile, input_tf=input_tf, base_cost_bp=base_cost_bp,
        coarse_slip_bp=coarse_slip_bp, cost_dec=cost_dec, seed=seed,
        start_date=start_date, end_date=end_date, is_oos=is_oos,
        causality_status=causality_status, causality_detail=causality_detail,
        symbols_done=symbols_done, total_stock_days=total_stock_days,
        all_eval_days=all_eval_days, all_path_eval_days=all_path_eval_days,
        session_cal=session_cal, accum=accum,
        mtf_bull=mtf_bull, mtf_warn=mtf_warn, d1_only=d1_only, d1_mid=d1_mid,
        full_bull_d1=full_bull_d1, pb_wait=pb_wait, pb_ep_turn=pb_ep_turn,
        mtf_trades=mtf_trades, d1_only_trades=d1_only_trades,
        d1_mid_trades=d1_mid_trades, full_d1_trades=full_d1_trades,
        legacy_trades=legacy_trades, legacy_tpb2_trades=legacy_tpb2_trades,
        legacy_tpb_lt2_trades=legacy_tpb_lt2_trades,
        legacy_buy_total=legacy_buy_total, legacy_buy_tpb2_total=legacy_buy_tpb2_total,
        legacy_buy_tpb_lt2_total=legacy_buy_tpb_lt2_total,
        legacy_exec_total=legacy_exec_total,
        is_1m_track=(input_tf == '1m'),
        has_legacy_baseline=(input_tf == '1m' and smc_mod is not None),
        legacy_sha256=legacy_sha,
        breakdown_hit_days_fixed=breakdown_hit_fixed,
        breakdown_hit_days_atr=breakdown_hit_atr,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description='Watch Signal Evaluation Standard v1 (watch-eval-v1).')
    p.add_argument('--market', required=True, choices=('hk', 'us', 'cn'))
    p.add_argument('--pack-dir', type=Path, help='Unified dataset pack dir (<pack>/{hk,us,cn}/...)')
    p.add_argument('--bars-file', type=Path, help='Multi-symbol CSV/CSV.gz')
    p.add_argument('--bars-dir', type=Path, help='Per-symbol CSV/CSV.gz directory')
    p.add_argument('--daily-file', type=Path, help='Multi-symbol daily CSV/CSV.gz')
    p.add_argument('--daily-dir', type=Path, help='Per-symbol daily CSV/CSV.gz directory')
    p.add_argument('--index-file', type=Path, help='Optional market index intraday CSV/CSV.gz')
    p.add_argument('--calendar-file', type=Path, help='Optional exchange session calendar JSON ({days, half_days})')
    p.add_argument('--hk-low-tf', type=int, choices=(5, 15), default=None)
    p.add_argument('--input-tf', choices=('1m', '5m', '15m'), default=None)
    p.add_argument('--symbols', help='Comma-separated symbol filter')
    p.add_argument('--max-symbols', type=int, default=None)
    p.add_argument('--start-date', default=None, help='Inclusive start date YYYY-MM-DD')
    p.add_argument('--end-date', default=None, help='Inclusive end date YYYY-MM-DD')
    p.add_argument('--cost-bp', type=float, default=None, help='Override round-trip cost (bp, >= 0)')
    p.add_argument('--is-oos', action='store_true', help='Caller attestation of strictly isolated OOS blind run')
    p.add_argument('--seed', type=int, default=DEFAULT_SEED)
    p.add_argument('--out', type=Path, required=True, help='Output directory or .json path')
    return p


def main(argv: list[str] | None = None) -> int:
    t0 = time.time()
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.cost_bp is not None and (not math.isfinite(args.cost_bp) or args.cost_bp < 0):
        parser.error('--cost-bp must be finite and >= 0')
    if args.start_date is not None and not _is_valid_iso_date(args.start_date):
        parser.error('--start-date must be valid YYYY-MM-DD')
    if args.end_date is not None and not _is_valid_iso_date(args.end_date):
        parser.error('--end-date must be valid YYYY-MM-DD')
    if args.pack_dir is not None:
        conflicts = [
            flag for flag, val in (
                ('--bars-dir', args.bars_dir), ('--bars-file', args.bars_file),
                ('--daily-dir', args.daily_dir), ('--daily-file', args.daily_file),
            ) if val is not None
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
    index_source_tf: int | None = None
    cal_file = args.calendar_file

    if args.pack_dir is not None:
        pack = _resolve_pack_paths(args.pack_dir, mkt, args.input_tf)
        input_tf = pack['input_tf']
        bars_file = bars_file or pack['bars_file']
        bars_60m_file = pack['bars_60m_file']
        if daily_file is None and daily_dir is None:
            daily_file = pack['daily_file']
        if index_file is None:
            index_file = pack['index_file']
            index_source_tf = pack['index_tf']
        cal_file = cal_file or pack['calendar_file']
    elif args.input_tf is not None:
        input_tf = args.input_tf
    else:
        input_tf = '15m' if mkt == 'CN' else '1m'

    pre_aligned_cn = (mkt == 'CN' and input_tf == '15m')
    source_tf_int = _validate_eval_tf(prof, input_tf, pre_aligned_cn=pre_aligned_cn)
    path_tf = prof.low_tf if pre_aligned_cn else source_tf_int

    sym_filter = (
        {_canonical_for_market(s, mkt) for s in args.symbols.split(',') if s.strip()}
        if args.symbols
        else None
    )

    cal_file_days, cal_half_days = _load_calendar_file(cal_file)
    # Explicit calendar file is NEVER silently discarded even if it contains 0 valid dates!
    has_explicit_cal = (cal_file is not None)
    market_cal_dates: set[str] = set(cal_file_days)
    index_daily_bars: list[Bar] = []
    daily_map = (
        _load_daily_from_file(
            daily_file, mkt, sym_filter=sym_filter, index_code=prof.index_code,
            dates_out=(None if has_explicit_cal else market_cal_dates),
            index_daily_out=index_daily_bars,
            start_date=args.start_date, end_date=args.end_date,
        )
        if daily_file
        else None
    )
    if daily_dir is not None:
        if not has_explicit_cal:
            market_cal_dates.update(
                _collect_dir_daily_dates(
                    daily_dir, cn_mode=pre_aligned_cn,
                    start_date=args.start_date, end_date=args.end_date,
                )
            )
        if not index_daily_bars:
            index_daily_bars = _find_daily_for_code(
                prof.index_code, None, daily_dir, pop_from_map=False,
                start_date=args.start_date, end_date=args.end_date,
            )
    elif pre_aligned_cn and bars_dir is not None and not has_explicit_cal:
        market_cal_dates.update(
            _collect_dir_daily_dates(
                bars_dir, cn_mode=True, start_date=args.start_date, end_date=args.end_date
            )
        )

    # Include observed valid continuous-session stock dates & post-half-day evidence!
    first_post_hd_ts: dict[str, str] = {}
    if not has_explicit_cal:
        market_cal_dates.update(
            _collect_stream_intraday_dates(
                bars_file=bars_file, bars_dir=bars_dir, pre_aligned_cn=pre_aligned_cn,
                profile=prof, source_tf=path_tf, sym_filter=sym_filter,
                start_date=args.start_date, end_date=args.end_date,
                post_hd_out=first_post_hd_ts,
            )
        )

    index_bench = _load_index_benchmark(
        index_file, index_daily_bars, prof, path_tf,
        index_source_tf=index_source_tf,
        explicit_days=(market_cal_dates if has_explicit_cal else None),
        explicit_half_days=cal_half_days,
        allow_infer_half_days=(not has_explicit_cal),
    )
    if (index_bench is None or not index_bench._raw_intraday) and args.pack_dir is not None and bars_file is not None:
        pack_idx = _load_index_benchmark(
            bars_file, index_daily_bars, prof, path_tf,
            index_source_tf=source_tf_int,
            explicit_days=(market_cal_dates if has_explicit_cal else None),
            explicit_half_days=cal_half_days,
            allow_infer_half_days=(not has_explicit_cal),
        )
        if pack_idx is not None:
            index_bench = pack_idx
    if index_bench is not None and not has_explicit_cal:
        cal_half_days.update(index_bench.inferred_half_days)
        if first_post_hd_ts:
            cal_half_days.difference_update(first_post_hd_ts)
            if index_bench.inferred_half_days & set(first_post_hd_ts):
                index_bench = index_bench.with_schedule(
                    explicit_days=None,
                    explicit_half_days=cal_half_days,
                    allow_infer_half_days=False,
                )
    idx_days = set(index_bench.days) if index_bench is not None else set()
    if index_bench is not None and not has_explicit_cal:
        market_cal_dates.update(idx_days)

    is_auth = bool(has_explicit_cal or idx_days)
    auth_days = set(market_cal_dates) if has_explicit_cal else (idx_days if idx_days else set())
    auth_since = None if has_explicit_cal else (index_bench.authoritative_since_map if index_bench is not None else {})
    session_cal = (
        SessionCalendar(
            mkt, sorted(market_cal_dates), half_days=cal_half_days,
            is_authoritative=is_auth, explicit_schedule=has_explicit_cal,
            authoritative_days=auth_days, authoritative_since=auth_since,
            first_post_hd_ts=first_post_hd_ts,
        )
        if (has_explicit_cal or market_cal_dates)
        else None
    )

    smc_mod = _load_smc_watch() if input_tf == '1m' else None
    default_cost = MARKET_COST_BP.get(prof.market, prof.cost_bp)
    base_cost_bp = default_cost if args.cost_bp is None else float(args.cost_bp)
    coarse_slip_bp = (COARSE_OPEN_SLIPPAGE_BP if (input_tf != '1m' and base_cost_bp > 0) else 0.0)
    cost_dec = (base_cost_bp + coarse_slip_bp) / 1e4

    accum = UniverseAccumulators()
    mtf_bull: list[EntryEvent] = []
    mtf_warn: list[WarnEvent] = []
    d1_only: list[EntryEvent] = []
    d1_mid: list[EntryEvent] = []
    full_bull_d1: list[EntryEvent] = []
    pb_wait: list[EntryEvent] = []
    pb_ep_turn: list[EntryEvent] = []
    mtf_trades: list[PortfolioTrade] = []
    d1_only_trades: list[PortfolioTrade] = []
    d1_mid_trades: list[PortfolioTrade] = []
    full_d1_trades: list[PortfolioTrade] = []
    legacy_trades: list[PortfolioTrade] = []
    legacy_tpb2_trades: list[PortfolioTrade] = []
    legacy_tpb_lt2_trades: list[PortfolioTrade] = []
    legacy_buy_total = 0
    legacy_buy_tpb2_total = 0
    legacy_buy_tpb_lt2_total = 0
    legacy_exec_total = 0
    breakdown_hit_fixed: set[tuple[str, str]] = set()
    breakdown_hit_atr: set[tuple[str, str]] = set()
    all_eval_days: set[str] = set()
    all_path_eval_days: set[str] = set()
    all_observed_days: set[str] = set()
    total_stock_days = 0
    symbols_done: list[str] = []
    causality_state = 'PENDING'
    causality_checkpoints = 0
    causality_events = 0
    causality_syms = 0

    def _consume(res: dict) -> None:
        nonlocal total_stock_days, legacy_buy_total, legacy_buy_tpb2_total
        nonlocal legacy_buy_tpb_lt2_total, legacy_exec_total
        symbols_done.append(res['code'])
        total_stock_days += res['stock_days']
        all_eval_days.update(res['eval_days'])
        all_path_eval_days.update(res['path_eval_days'])
        all_observed_days.update(res['observed_days'])
        mtf_bull.extend(res['mtf_bull'])
        mtf_warn.extend(res['mtf_warn'])
        d1_only.extend(res['d1_only'])
        d1_mid.extend(res['d1_mid'])
        full_bull_d1.extend(res['full_bull_d1'])
        pb_wait.extend(res['pullback_wait'])
        pb_ep_turn.extend(res['pullback_turn_episode_first'])
        mtf_trades.extend(res['mtf_port_trades'])
        d1_only_trades.extend(res['d1_only_port_trades'])
        d1_mid_trades.extend(res['d1_mid_port_trades'])
        full_d1_trades.extend(res['full_d1_port_trades'])
        legacy_trades.extend(res['legacy_port_trades'])
        legacy_tpb2_trades.extend(res['legacy_tpb2_port_trades'])
        legacy_tpb_lt2_trades.extend(res['legacy_tpb_lt2_port_trades'])
        legacy_buy_total += res['legacy_buy_count']
        legacy_buy_tpb2_total += res['legacy_buy_tpb2_count']
        legacy_buy_tpb_lt2_total += res['legacy_buy_tpb_lt2_count']
        legacy_exec_total += res['legacy_exec_count']
        breakdown_hit_fixed.update(res['breakdown_hit_days_fixed'])
        breakdown_hit_atr.update(res['breakdown_hit_days_atr'])

    def _run_audit_step(**kwargs) -> None:
        nonlocal causality_state, causality_checkpoints, causality_events, causality_syms
        if causality_state == 'FAIL':
            return
        st_aud, n_chk, n_ev = audit_evaluator_prefix_invariance(**kwargs)
        if st_aud == 'FAIL':
            causality_state = 'FAIL'
        elif st_aud == 'PASS':
            causality_state = 'PASS'
            causality_checkpoints += n_chk
            causality_events += n_ev
            causality_syms += 1

    if pre_aligned_cn:
        if bars_60m_file is not None and bars_file is not None:
            for code, m15, m60 in _iter_multi_symbol_cn_files(
                bars_file, bars_60m_file, prof.index_code, sym_filter, max_symbols=args.max_symbols
            ):
                if args.max_symbols is not None and len(symbols_done) >= args.max_symbols:
                    break
                d_bars = _find_daily_for_code(
                    code, daily_map, daily_dir, start_date=args.start_date, end_date=args.end_date
                )
                res = evaluate_symbol(
                    code=code, profile=prof, input_tf='15m', daily_bars=d_bars,
                    low_bars=m15, mid_bars=m60, start_date=args.start_date, end_date=args.end_date,
                    cost_bp_override=args.cost_bp, index_bench=index_bench,
                    session_cal=session_cal, universe_accum=accum,
                )
                _run_audit_step(
                    code=code, profile=prof, input_tf='15m',
                    daily_bars=d_bars, low_bars=m15, mid_bars=m60,
                    start_date=args.start_date, end_date=args.end_date,
                    session_cal=session_cal, index_bench=index_bench, full_res=res,
                )
                _consume(res)
                del m15, m60, d_bars, res
        elif bars_dir is not None:
            for code, m15, m60, d_bars in _iter_cn_dir_symbols(
                bars_dir, daily_dir, prof.index_code, sym_filter,
                start_date=args.start_date, end_date=args.end_date,
            ):
                if args.max_symbols is not None and len(symbols_done) >= args.max_symbols:
                    break
                if not d_bars:
                    d_bars = _find_daily_for_code(
                        code, daily_map, daily_dir, start_date=args.start_date, end_date=args.end_date
                    )
                res = evaluate_symbol(
                    code=code, profile=prof, input_tf='15m', daily_bars=d_bars,
                    low_bars=m15, mid_bars=m60, start_date=args.start_date, end_date=args.end_date,
                    cost_bp_override=args.cost_bp, index_bench=index_bench,
                    session_cal=session_cal, universe_accum=accum,
                )
                _run_audit_step(
                    code=code, profile=prof, input_tf='15m',
                    daily_bars=d_bars, low_bars=m15, mid_bars=m60,
                    start_date=args.start_date, end_date=args.end_date,
                    session_cal=session_cal, index_bench=index_bench, full_res=res,
                )
                _consume(res)
                del m15, m60, d_bars, res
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
            d_bars = _find_daily_for_code(
                code, daily_map, daily_dir, start_date=args.start_date, end_date=args.end_date
            )
            res = evaluate_symbol(
                code=code, profile=prof, input_tf=input_tf, daily_bars=d_bars,
                raw_bars=raw_bars, start_date=args.start_date, end_date=args.end_date,
                cost_bp_override=args.cost_bp, smc_mod=smc_mod, index_bench=index_bench,
                session_cal=session_cal, universe_accum=accum,
            )
            _run_audit_step(
                code=code, profile=prof, input_tf=input_tf,
                daily_bars=d_bars, raw_bars=raw_bars,
                start_date=args.start_date, end_date=args.end_date,
                session_cal=session_cal, index_bench=index_bench, smc_mod=smc_mod, full_res=res,
            )
            _consume(res)
            del raw_bars, d_bars, res

    if session_cal is None:
        # Preserve ALL observed intraday/runout days (NOT just window eval_days) so tail-day portfolio runout is never dropped!
        mtm_days = {
            d
            for seq in (mtf_trades, d1_only_trades, d1_mid_trades, full_d1_trades, legacy_trades, legacy_tpb2_trades, legacy_tpb_lt2_trades)
            for tr in seq
            for d, _ in tr.daily_returns
        }
        session_cal = SessionCalendar(
            mkt, sorted(all_observed_days | all_eval_days | mtm_days), is_authoritative=False
        )

    if causality_state == 'PASS':
        causality_status = 'PASS'
        causality_detail = (
            f'Evaluator prefix-invariance verified across {causality_syms} symbols / '
            f'{causality_checkpoints} checkpoints ({causality_events} signal/fill comparisons)'
        )
    elif causality_state == 'FAIL':
        causality_status = 'FAIL'
        causality_detail = 'Evaluator prefix-invariance FAILED (future bars/daily/index altered prior signals or fills)'
    else:
        causality_status = 'FAIL'
        causality_detail = 'No emitted signals/fills available to audit (cannot pass W-G1)'

    legacy_sha = (
        _file_sha256(Path(smc_mod.__file__).resolve())
        if (input_tf == '1m' and smc_mod is not None and getattr(smc_mod, '__file__', None))
        else None
    )

    report = _finalize_report(
        profile=prof, input_tf=input_tf, base_cost_bp=base_cost_bp,
        coarse_slip_bp=coarse_slip_bp, cost_dec=cost_dec, seed=args.seed,
        start_date=args.start_date, end_date=args.end_date, is_oos=bool(args.is_oos),
        causality_status=causality_status, causality_detail=causality_detail,
        symbols_done=symbols_done, total_stock_days=total_stock_days,
        all_eval_days=all_eval_days, all_path_eval_days=all_path_eval_days,
        session_cal=session_cal, accum=accum,
        mtf_bull=mtf_bull, mtf_warn=mtf_warn, d1_only=d1_only, d1_mid=d1_mid,
        full_bull_d1=full_bull_d1, pb_wait=pb_wait, pb_ep_turn=pb_ep_turn,
        mtf_trades=mtf_trades, d1_only_trades=d1_only_trades,
        d1_mid_trades=d1_mid_trades, full_d1_trades=full_d1_trades,
        legacy_trades=legacy_trades, legacy_tpb2_trades=legacy_tpb2_trades,
        legacy_tpb_lt2_trades=legacy_tpb_lt2_trades,
        legacy_buy_total=legacy_buy_total, legacy_buy_tpb2_total=legacy_buy_tpb2_total,
        legacy_buy_tpb_lt2_total=legacy_buy_tpb_lt2_total,
        legacy_exec_total=legacy_exec_total,
        is_1m_track=(input_tf == '1m'),
        has_legacy_baseline=(input_tf == '1m' and smc_mod is not None),
        legacy_sha256=legacy_sha,
        breakdown_hit_days_fixed=breakdown_hit_fixed,
        breakdown_hit_days_atr=breakdown_hit_atr,
    )
    verdict = report['verdict']

    if args.out.suffix == '.json':
        json_path = args.out
        md_path = args.out.with_name(f'{args.out.stem}_REPORT.md')
    else:
        args.out.mkdir(parents=True, exist_ok=True)
        json_path = args.out / 'report.json'
        md_path = args.out / 'REPORT.md'

    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    md_path.write_text(build_report_markdown(report), encoding='utf-8')

    elapsed = round(time.time() - t0, 2)
    print(
        f"[{STANDARD_VERSION} | {prof.market} {prof.mid_tf}m+{prof.low_tf}m | {input_tf}] "
        f"verdict={verdict} sync_syms={report['meta']['synchronized_symbol_count']}/{report['meta']['symbol_count']} "
        f"days={report['meta']['eval_days_count']} bull={len(mtf_bull)} warn={len(mtf_warn)} "
        f"elapsed={elapsed}s -> {json_path}"
    )
    return 0


if __name__ == '__main__':
    sys.exit(main())
