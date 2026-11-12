"""Causal indicator snapshots for any daily series or caller-supplied basket."""
from collections import Counter
from statistics import median

import numpy as np

from . import standard_indicators


DEFAULT_NAMES = ('ext_ema21_adr', 'ext_ema50_adr', 'smc_bos', 'smc_choch')


def indicators(arrays, benchmark, extras=None, *, names=DEFAULT_NAMES):
    """Return the standard indicators for a single aligned OHLCV series."""
    try:
        return standard_indicators.per_stock(arrays, benchmark, extras, names=names)
    except ValueError as exc:
        if str(exc) != 'unsupported indicator subset' or names is None:
            raise
        values = standard_indicators.per_stock(arrays, benchmark, extras)
        return {name: values[name] for name in names}


def snapshot(arrays, benchmark, at, extras=None, *, names=DEFAULT_NAMES):
    """Only pass observations through ``at`` to the indicator library."""
    if at < 0 or at >= len(arrays['c']):
        raise IndexError('snapshot outside the series')
    clipped = {key: np.asarray(value)[:at + 1] for key, value in arrays.items()}
    clipped_benchmark = ({key: np.asarray(value)[:at + 1] for key, value in benchmark.items()}
                         if isinstance(benchmark, dict) else np.asarray(benchmark)[:at + 1])
    clipped_extras = ({key: np.asarray(value)[:at + 1] for key, value in extras.items()} if extras else None)
    values = indicators(clipped, clipped_benchmark, clipped_extras, names=names)
    return {key: float(value[-1]) if np.isfinite(value[-1]) else None for key, value in values.items()}


def basket(panel, at, members, *, history):
    """Construct an equal-return daily series from supplied panel column indices."""
    if history < 1:
        raise ValueError('basket history must be positive')
    columns = np.asarray(list(members), dtype=int)
    if at < history or not len(columns):
        return None
    if np.any(columns < 0) or np.any(columns >= panel['close'].shape[1]):
        raise IndexError('basket member outside the panel')
    if len(np.unique(columns)) != len(columns):
        raise ValueError('basket members must be distinct')
    start = at-history
    closes = np.asarray(panel['close'][start:at+1, columns], dtype=float)
    if len(closes) != history+1 or not np.all(np.isfinite(closes) & (closes > 0)):
        return None
    for field in ('open', 'high', 'low', 'volume', 'turnover'):
        if not np.all(np.isfinite(panel[field][start:at+1, columns])):
            return None
    relative_close = np.mean(closes[1:] / closes[:-1], axis=1)
    basket_close = np.r_[100., 100. * np.cumprod(relative_close)]
    out = {'c': basket_close}
    for key, field in (('o', 'open'), ('h', 'high'), ('l', 'low')):
        values = np.asarray(panel[field][start+1:at+1, columns], dtype=float)
        out[key] = np.r_[100., basket_close[:-1] * np.mean(values / closes[:-1], axis=1)]
    for key, field in (('v', 'volume'), ('t', 'turnover')):
        out[key] = np.sum(np.asarray(panel[field][start:at+1, columns], dtype=float), axis=1)
    if 'days' in panel:
        out['days'] = np.asarray(panel['days'][start:at+1])
    return out


def peer_basket(panel, at, target, pool, *, correlation, lookback, history, minimum):
    """Build a fixed-membership, equal-return basket using only the supplied night's pool."""
    if at < history or at < lookback:
        return None, 0
    columns = np.asarray([j for j in pool if j != target], dtype=int)
    if not len(columns):
        return None, 0
    start = at - history
    closes = np.asarray(panel['close'][start:at + 1, columns], dtype=float)
    target_closes = np.asarray(panel['close'][at-lookback:at+1, target], dtype=float)
    if len(target_closes) != lookback+1 or not np.all(np.isfinite(target_closes) & (target_closes > 0)):
        return None, 0
    valid = np.all(np.isfinite(closes) & (closes > 0), axis=0)
    for field in ('open', 'high', 'low', 'volume', 'turnover'):
        values = np.asarray(panel[field][start:at+1, columns], dtype=float)
        valid &= np.all(np.isfinite(values), axis=0)
    columns, closes = columns[valid], closes[:, valid]
    if not len(columns):
        return None, 0
    returns = closes[-lookback:] / closes[-lookback-1:-1] - 1
    own = target_closes[1:] / target_closes[:-1] - 1
    centered, own = returns - returns.mean(axis=0), own - own.mean()
    denominator = np.sqrt(np.sum(centered * centered, axis=0) * np.sum(own * own))
    corr = np.divide(own @ centered, denominator, out=np.full(len(columns), np.nan), where=denominator > 0)
    selected = np.flatnonzero(corr >= correlation)
    count = len(selected)
    if count < minimum:
        return None, count
    return basket(panel, at, columns[selected], history=history), count


def distribution(rows, field):
    """Describe available continuous values without assigning trader-specific bins."""
    rows = list(rows)
    values = [float(row[field]) for row in rows if row.get(field) is not None and np.isfinite(row[field])]
    return {'n': len(rows), 'available': len(values),
            'median': median(values) if values else None,
            'mean': sum(values) / len(values) if values else None}


def state_distribution(values, labels):
    """Count states for calendar days or entry observations, including missing values."""
    counts = Counter(values)
    if set(counts) - set(labels) - {None}:
        raise ValueError('unknown state')
    available = sum(counts[label] for label in labels)
    return {'n': available + counts[None], 'available': available, 'missing': counts[None],
            'stages': {label: {'count': counts[label],
                               'share': counts[label] / available if available else None}
                       for label in labels}}
