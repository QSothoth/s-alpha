"""Causal stages of the market, themes and stocks from the daily panel, and indicator snapshots for any series."""
from collections import Counter
from dataclasses import dataclass
from datetime import date
from statistics import median

import numpy as np

from studies.trader_screens import screens

from . import features, regime, standard_indicators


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


# ----- market, theme and stock stages from the shared panel alone (JS1 without ETFs)

THEME_CORRELATION, THEME_UNIVERSE, THEME_DAYS = .65, 768, 60
BLOCK = 64


@dataclass(frozen=True)
class PanelStages:
    """Scores as of each day's completed close; a decision for session d reads row d - 1."""
    market: np.ndarray          # days: the equal-weight index of the liquid pool
    index_tier: np.ndarray      # days: how many of the index's EMAs it closed below (exposure index_gross)
    theme: np.ndarray           # days x stocks: the correlation group's basket, the stock itself outside a group
    stock: np.ndarray           # days x stocks


def rolling_blocks(x, n, how='mean'):
    out = np.empty(x.shape)
    for start in range(0, x.shape[1], BLOCK):
        part = slice(start, start + BLOCK)
        out[:, part] = screens.rolling(np.asarray(x[:, part], float), n, how)
    return out


def correlation_groups(returns, ids):
    """Connected groups of returns correlated at THEME_CORRELATION or more, compared a block at a time."""
    ids = np.asarray(ids, int)
    x = np.asarray(returns[:, ids], float)
    valid = np.isfinite(x).all(axis=0)
    ids, x = ids[valid], x[:, valid]
    if not len(ids):
        return []
    x -= x.mean(axis=0)
    scale = np.sqrt((x * x).sum(axis=0))
    keep = scale > 0
    ids, x = ids[keep], x[:, keep] / scale[keep]
    parent = list(range(len(ids)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for start in range(0, len(ids), BLOCK):
        rows, cols = np.nonzero(x[:, start:start + BLOCK].T @ x >= THEME_CORRELATION)
        above = cols > start + rows
        for a, b in zip((start + rows[above]).tolist(), cols[above].tolist()):
            ra, rb = root(a), root(b)
            if ra != rb:
                parent[rb] = ra
    groups = {}
    for k, j in enumerate(ids.tolist()):
        groups.setdefault(root(k), []).append(j)
    return [tuple(v) for v in groups.values() if len(v) >= 2]


def theme_groups(days, close, liquidity, eligible):
    """(membership, age): the groups of each ISO week, rebuilt on its first session from the 60 returns to the
    prior close, and how many closes in a row each group's five-day strength was positive and rising."""
    n, m = close.shape
    membership = np.empty((n, m), np.int32)
    age = np.full((n, m), np.nan, np.float32)
    groups, week_before, prior = [], None, {}
    grouped = np.zeros(m, bool)
    alone_strength, alone_age = np.full(m, np.inf), np.zeros(m, np.int32)
    for d, day in enumerate(days):
        week = date.fromisoformat(str(day)).isocalendar()[:2]
        if d >= THEME_DAYS + 1 and week != week_before:
            names = np.flatnonzero(eligible[d - 1] & np.isfinite(liquidity[d - 1]))
            ids = names[np.lexsort((names, -liquidity[d - 1, names].astype(float)))][:THEME_UNIVERSE]
            with np.errstate(invalid='ignore', divide='ignore'):
                returns = close[d - THEME_DAYS:d, ids] / close[d - THEME_DAYS - 1:d - 1, ids] - 1.0
            groups = [tuple(int(ids[i]) for i in g) for g in correlation_groups(returns, np.arange(len(ids)))]
            week_before = week
            grouped = np.zeros(m, bool)
            for group in groups:
                grouped[list(group)] = True
        membership[d] = np.arange(m)
        with np.errstate(invalid='ignore', divide='ignore'):
            strength = close[d] / close[d - 5] - 1.0 if d >= 5 else np.full(m, np.nan)
        finite = np.isfinite(strength)
        alone = finite & ~grouped
        rose = alone & (strength > 0) & (strength > alone_strength)
        alone_age = np.where(rose, alone_age + 1, 0)
        alone_strength = np.where(alone, strength.astype(float), np.inf)
        age[d, alone] = alone_age[alone]
        current = {}
        for group in groups:
            ids = np.array(group)
            membership[d, ids] = min(group)
            ids = ids[finite[ids]]
            if not len(ids):
                continue
            value = float(np.median(strength[ids]))
            before, count = prior.get(group, (np.inf, 0))
            count = count + 1 if value > 0 and value > before else 0
            current[group] = value, count
            age[d, ids] = count
        prior = current
    return membership, age


def theme_scores(close, high, low, adr, membership, stock, age):
    """Each group's median basket scored like a stock, over the sessions it was together without a break."""
    n, m = close.shape
    out = stock.copy()
    running, finished = {}, []
    for d in range(n):
        order = np.argsort(membership[d], kind='stable')
        bounds = np.r_[0, np.flatnonzero(np.diff(membership[d, order])) + 1, m]
        active = set()
        for start in np.flatnonzero(np.diff(bounds) >= 2):
            ids = np.sort(order[bounds[start]:bounds[start + 1]])
            key = tuple(ids.tolist())
            active.add(key)
            days, values = running.setdefault(key, ([], ([], [], [], [])))
            prev = close[d - 1, ids] if d else close[d, ids]
            with np.errstate(all='ignore'):
                ratios = [np.nanmedian(v[d, ids] / prev) for v in (close, high, low)]
                width = float(np.nanmedian(adr[d, ids]))
            base = values[0][-1] if values[0] else 100.
            days.append(d)
            for series, ratio in zip(values[:3], ratios):
                series.append(base * ratio)
            values[3].append(width)
        for key in [k for k in running if k not in active]:
            finished.append((key, running.pop(key)))
    for key, (days, values) in (*finished, *running.items()):
        score = features.stage_score(*(np.asarray(v, float)[:, None] for v in values))
        out[np.ix_(days, list(key))] = score
    out += np.clip(np.nan_to_num(age), 0, 10) * .025
    return out


def panel_stages(panel, spans=(50,)):
    """JS1's three levels from a trader_data panel (days, codes, OHLC, raw_close, volume, turnover) and nothing else.

    stock    stock_states and stage_score of each name
    theme    weekly correlation groups of the liquid names, their baskets and rising-strength age
    market   the liquid pool's equal-weight index (regime.market_stage) in place of QQQ / IWM"""
    close, high, low = (panel[k] for k in ('close', 'high', 'low'))
    with np.errstate(all='ignore'):
        money = (rolling_blocks(panel['turnover'], 20) / 1e6).astype(np.float32)
        basic = np.empty(close.shape, bool)
        for start in range(0, close.shape[1], BLOCK):
            part = slice(start, start + BLOCK)
            raw = screens.lag(np.asarray(panel['raw_close'][:, part], float))
            liquid = screens.lag(np.asarray(rolling_blocks(panel['turnover'][:, part], 20) / 1e6, float))
            bars = sum(np.asarray(panel[k][:, part], float) for k in ('close', 'high', 'low', 'open', 'volume'))
            basic[:, part] = ((raw >= 2.0) & (liquid >= 10.0) & np.isfinite(bars)
                              & (panel['low'][:, part] > 0) & (panel['volume'][:, part] > 0))
        adr = np.empty(close.shape)
        for start in range(0, close.shape[1], BLOCK):
            part = slice(start, start + BLOCK)
            ratio = np.asarray(high[:, part], float) / np.asarray(low[:, part], float) - 1.0
            adr[:, part] = screens.rolling(ratio, 20, 'mean') * 100.0
        stock = np.empty(close.shape, np.float32)
        for start in range(0, close.shape[1], 4 * BLOCK):
            part = slice(start, start + 4 * BLOCK)
            c, h, l, a = (v[:, part] for v in (close, high, low, adr))
            states = features.stock_states(h, l, c, screens.lag(a).astype(np.float32))
            stock[:, part] = features.stage_score(c, h, l, a, *(screens.ema(c, k) for k in (9, 21, 50)), states)
        membership, age = theme_groups(panel['days'], close, money, basic)
        theme = theme_scores(close, high, low, adr, membership, stock, age)
        market, tier = regime.market_stage(panel, to20=money * 1e6, spans=spans)
    return PanelStages(market, tier, theme, stock)
