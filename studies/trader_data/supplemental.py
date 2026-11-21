"""Read existing benchmark closes and exact-session option statistics; never refresh."""
from __future__ import annotations

import csv
import hashlib
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
BENCHMARKS = ROOT / 'data/martin-luk-benchmarks-v1'
LIVE_BENCHMARKS = ROOT / 'data/martin-luk-benchmarks-live'   # rows the release lacks (OpenD, append-only)
OPTIONS = ROOT / 'data/trader-options-v1/us'
LIVE_OPTIONS = ROOT / 'data/trader-options-live/us'


def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        while block := stream.read(1024 * 1024):
            h.update(block)
    return h.hexdigest()


def _benchmark_rows(code, mode, fields):
    """{day: tuple(fields)} from the frozen release, overlaid in live mode by LIVE_BENCHMARKS for days the
    release lacks (frozen rows take precedence on duplicate dates, as in option_volume)."""
    from . import resolve_mode
    roots = (BENCHMARKS, LIVE_BENCHMARKS) if resolve_mode(mode) == 'live' else (BENCHMARKS,)
    values, sources = {}, {}
    for root in roots:
        path = root / (code + '.csv')
        if not path.exists():
            continue
        sources[str(path.relative_to(ROOT))] = sha(path)
        with path.open(encoding='utf-8') as stream:
            for row in csv.DictReader(stream):
                day = row['time_key'][:10]
                if day not in values:
                    values[day] = tuple(float(row[f]) for f in fields)
    if not sources:
        raise FileNotFoundError(f'No benchmark file for {code} under {[str(r) for r in roots]}')
    return values, sources


def benchmark(code, days, mode='frozen'):
    """Require an observed close on each requested session; no stale-price substitution."""
    values, sources = _benchmark_rows(code, mode, ('close',))
    out = np.array([values.get(str(d), (np.nan,))[0] for d in days], float)
    return out, sources


def benchmark_ohlc(code, days, mode='frozen'):
    """({'close', 'high', 'low'}: arrays on days, sources) with benchmark()'s precedence; missing sessions NaN."""
    fields = ('close', 'high', 'low')
    values, sources = _benchmark_rows(code, mode, fields)
    arr = np.array([values.get(str(d), (np.nan,) * 3) for d in days], float).reshape(len(days), 3)
    return {f: arr[:, i].copy() for i, f in enumerate(fields)}, sources


def option_volume(codes, days, mode='frozen'):
    """Frozen rows take precedence over append-only live rows on duplicate dates."""
    from . import resolve_mode
    roots = (OPTIONS, LIVE_OPTIONS) if resolve_mode(mode) == 'live' else (OPTIONS,)
    out = np.full((len(days), len(codes)), np.nan, np.float32)
    di = {str(d): t for t, d in enumerate(days)}
    sources = {}
    for j, code in enumerate(codes):
        for root in roots:
            path = root / 'stat' / (str(code) + '.csv')
            if not path.exists():
                continue
            sources[str(path.relative_to(ROOT))] = sha(path)
            with path.open(encoding='utf-8') as stream:
                for row in csv.DictReader(stream):
                    t = di.get(row['time'][:10])
                    if t is None or (root != OPTIONS and np.isfinite(out[t, j])):
                        continue
                    try:
                        value = float(row['option_volume'])
                    except (ValueError, TypeError):
                        continue
                    if np.isfinite(value) and value >= 0:
                        out[t, j] = value
    return out, sources
