"""Unified pure daily-K public benchmark ETF interface for studies/trader_data (no options/IV, no auto-refresh).

Every trader system on the pure-stock base may read the official daily-K public benchmark ETFs through this module
(or via `studies.trader_data.{benchmark,benchmark_ohlc,load_benchmarks}` and `A['benchmarks']` populated by
`panels.arrays`):

    US.QQQ, US.IWM, US.SPY, US.SMH, US.XLF, US.XLE, US.XLU, US.GDX, US.JETS, US.IBIT

Data layout (read-only, never refreshed automatically):
    frozen  data/trader-benchmarks-v1/      unadjusted raw daily-K CSVs + actions.csv strictly <= 2026-10-16
                                            (+ metadata.json, CHECKSUMS.sha256)
    live    data/trader-benchmarks-live/    append-only raw daily-K CSVs + actions.csv strictly > 2026-10-16
                                            (manual refresh via `python -m studies.trader_data.benchmarks_live refresh`)

Causality & pre-adjustment truncation contract:
- `mode='frozen'` NEVER opens `data/trader-benchmarks-live/`.
- Frozen rows always take precedence over live rows on any duplicate date.
- Missing / provisional sessions return NaN (no forward-fill or stale-price substitution).
- Passing `end='YYYY-MM-DD'` (default: `max(days)` when `days` is non-empty) ignores every bar AND corporate action
  strictly after `end` BEFORE forward-adjusting OHLC prices (using `studies.trend_breakout.panel.factors`), and hashes
  only raw rows + corporate actions `<= end` into the causal digest. Appending future bars, splits, or cash dividends
  after `end` leaves historical arrays and digests bit-for-bit identical.
"""
from __future__ import annotations

import csv
import hashlib
import re
from pathlib import Path

import numpy as np

from studies.trend_breakout import panel as TP

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TAG = 'trader-benchmarks-v1'
BENCHMARKS = ROOT / 'data' / DEFAULT_TAG
LIVE_BENCHMARKS = ROOT / 'data' / 'trader-benchmarks-live'
SYMBOLS = (
    'US.QQQ', 'US.IWM', 'US.SPY', 'US.SMH', 'US.XLF',
    'US.XLE', 'US.XLU', 'US.GDX', 'US.JETS', 'US.IBIT',
)
_OHLC = ('open', 'high', 'low', 'close')
_CODE_RE = re.compile(r'^[A-Z]{2}\.[A-Z0-9._-]+$')
_ISO_DAY_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def sha(path) -> str:
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        while block := stream.read(1024 * 1024):
            h.update(block)
    return h.hexdigest()


def normalize_code(code: str) -> str:
    if not isinstance(code, str) or not code.strip():
        raise ValueError(f'benchmark code must be a non-empty string, got {code!r}')
    c = code.strip().upper()
    if '.' not in c:
        c = 'US.' + c
    if not _CODE_RE.fullmatch(c) or '..' in c or '/' in c or '\\' in c:
        raise ValueError(f'invalid benchmark code: {code!r}')
    return c


def _validate_end(end) -> str | None:
    if end is None:
        return None
    s = str(end)
    if not _ISO_DAY_RE.fullmatch(s):
        raise ValueError(f'end must be ISO YYYY-MM-DD, got {end!r}')
    return s


def available(mode='frozen') -> tuple[str, ...]:
    """Sorted benchmark codes present on disk for `mode` (`frozen` never inspects `LIVE_BENCHMARKS`)."""
    from . import resolve_mode
    roots = (BENCHMARKS, LIVE_BENCHMARKS) if resolve_mode(mode) == 'live' else (BENCHMARKS,)
    found = set()
    for root in roots:
        if not root.is_dir():
            continue
        for p in root.glob('*.csv'):
            if p.is_file() and _CODE_RE.fullmatch(p.stem.upper()):
                found.add(p.stem.upper())
    return tuple(sorted(found))


def _load_actions(roots, code: str, cutoff: str | None, bar_roots=()):
    """Load corporate actions `(ex_date, factor_a, factor_b)` strictly <= `cutoff`, one per `ex_date` (frozen precedence).

    Every directory that supplies benchmark bars MUST also carry `actions.csv` (even if empty with header only);
    a missing `actions.csv` fails closed with `FileNotFoundError` instead of silently returning unadjusted prices.
    """
    acts = {}
    sources = {}
    required = set(bar_roots)
    for root in roots:
        path = root / 'actions.csv'
        if not path.is_file():
            if root in required:
                raise FileNotFoundError(f'missing benchmark corporate actions file: {path}')
            continue
        used = 0
        act_hash = hashlib.sha256()
        with path.open(encoding='utf-8') as stream:
            for row in csv.DictReader(stream):
                if row.get('code', '').strip().upper() != code:
                    continue
                ex_date = row['ex_date'][:10]
                if cutoff is not None and ex_date > cutoff:
                    continue
                val = (float(row['factor_a']), float(row['factor_b']))
                if ex_date not in acts:
                    acts[ex_date] = val
                    used += 1
                    act_hash.update(f'{ex_date}:{val[0]!r}:{val[1]!r}\n'.encode('ascii'))
        if used > 0:
            rel = str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)
            sources[rel] = act_hash.hexdigest()
    return [(ex_date, fa, fb) for ex_date, (fa, fb) in sorted(acts.items())], sources


def _load_rows(code: str, mode, fields: tuple[str, ...], *, end=None):
    """Return `(adjusted_values_by_day, sources, causal_digest)` strictly <= `end` with pre-adjustment truncation."""
    from . import resolve_mode
    c = normalize_code(code)
    m = resolve_mode(mode)
    cutoff = _validate_end(end)
    roots = (BENCHMARKS, LIVE_BENCHMARKS) if m == 'live' else (BENCHMARKS,)
    read_fields = fields if 'close' in fields else fields + ('close',)
    raw_values, sources = {}, {}
    found_roots = []
    for root in roots:
        path = root / f'{c}.csv'
        if not path.is_file():
            continue
        found_roots.append(root)
        used_rows = 0
        row_hash = hashlib.sha256()
        with path.open(encoding='utf-8') as stream:
            for row in csv.DictReader(stream):
                day = row['time_key'][:10]
                if cutoff is not None and day > cutoff:
                    continue
                if day not in raw_values:
                    vals = tuple(float(row[f]) for f in read_fields)
                    raw_values[day] = vals
                    used_rows += 1
                    row_hash.update(f'{day}:{vals!r}\n'.encode('ascii'))
        if used_rows > 0:
            rel = str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)
            sources[rel] = row_hash.hexdigest()
    if not found_roots:
        raise FileNotFoundError(f'No benchmark file for {c} under {[str(r) for r in roots]}')

    acts, act_sources = _load_actions(roots, c, cutoff, bar_roots=found_roots)
    sources.update(act_sources)

    sorted_days = sorted(raw_values)
    values = {}
    if sorted_days:
        close_idx = read_fields.index('close')
        raw_close = np.array([raw_values[d][close_idx] for d in sorted_days], dtype=float)
        mult = TP.factors(raw_close, np.array(sorted_days), acts) if acts else np.ones(len(sorted_days), dtype=float)
        out_indices = [read_fields.index(f) for f in fields]
        is_price = [f in _OHLC for f in fields]
        for i, day in enumerate(sorted_days):
            row = raw_values[day]
            fac = float(mult[i])
            values[day] = tuple(row[idx] * fac if adj else row[idx] for idx, adj in zip(out_indices, is_price))

    h = hashlib.sha256()
    h.update(f'{c}|{"|".join(fields)}|{cutoff or ""}\n'.encode('ascii'))
    for day in sorted_days:
        h.update(f'{day}:{values[day]!r}\n'.encode('ascii'))
    for ex_date, fa, fb in acts:
        h.update(f'act:{ex_date}:{fa!r}:{fb!r}\n'.encode('ascii'))
    return values, sources, h.hexdigest()


def benchmark(code: str, days, mode='frozen', *, end=None):
    """Observed daily-K closes aligned to `days` (forward-adjusted strictly <= `end`); missing sessions are NaN."""
    day_list = [str(d) for d in days]
    cutoff = _validate_end(end) if end is not None else (max(day_list) if day_list else None)
    values, sources, _ = _load_rows(code, mode, ('close',), end=cutoff)
    out = np.array([values.get(d, (np.nan,))[0] for d in day_list], dtype=float)
    return out, sources


def benchmark_ohlc(code: str, days, mode='frozen', *, end=None):
    """Observed daily-K (`open`, `high`, `low`, `close`) forward-adjusted strictly <= `end`; missing sessions NaN."""
    day_list = [str(d) for d in days]
    cutoff = _validate_end(end) if end is not None else (max(day_list) if day_list else None)
    values, sources, _ = _load_rows(code, mode, _OHLC, end=cutoff)
    arr = np.array([values.get(d, (np.nan,) * 4) for d in day_list], dtype=float).reshape(len(day_list), 4)
    return {f: arr[:, i].copy() for i, f in enumerate(_OHLC)}, sources


def benchmarks(days, symbols=SYMBOLS, mode='frozen', *, end=None):
    """Load official daily-K benchmarks forward-adjusted strictly <= `end`, returning `(bars_by_code, causal_digest)`."""
    day_list = [str(d) for d in days]
    cutoff = _validate_end(end) if end is not None else (max(day_list) if day_list else None)
    bars = {}
    h = hashlib.sha256()
    h.update(f'benchmarks|{cutoff or ""}\n'.encode('ascii'))
    for raw_sym in symbols:
        sym = normalize_code(raw_sym)
        values, _, sym_digest = _load_rows(sym, mode, _OHLC, end=cutoff)
        arr = np.array([values.get(d, (np.nan,) * 4) for d in day_list], dtype=float).reshape(len(day_list), 4)
        bars[sym] = {f: arr[:, i].copy() for i, f in enumerate(_OHLC)}
        h.update(f'{sym}:{sym_digest}\n'.encode('ascii'))
    return bars, h.hexdigest()
