"""Causal market-only, mutually exclusive three-state label producers.

Labels for session t use completed data through t-1. No ledger, leg labels,
account or probability enters this module. Equal-weight baskets stream by day
or stock; memory is O(days + stocks), beyond the caller's market panel.
"""
from __future__ import annotations

import hashlib
import json

import numpy as np

from . import features

NAMES = ('up', 'pullback', 'weak')
UP, PULLBACK, WEAK = range(3)
DEFAULTS = dict(version=1, frozen='2026-11-08', producer='idx_ema', source='equal_weight',
                fast=21, slow=50, band=.01, fractal=10, breadth_ratio=1.5,
                price=5., turnover=20e6, lag=1)
B4_DEFAULTS = dict(e9=9, e21=21, e50=50, width_fast=10, width_slow=30,
                   turnover=100e6, fraction=.30, feedback=.5)


def spec(options=None):
    out = dict(DEFAULTS, **(options or {}))
    b4 = out['producer'] == 'B4_PCT2'
    if b4:
        out = {**DEFAULTS, **B4_DEFAULTS, **(options or {})}
    if set(out)-(set(DEFAULTS) | (set(B4_DEFAULTS) if b4 else set())):
        raise ValueError('unknown regime specification field')
    if out['producer'] not in ('idx_ema', 'breadth', 'smc', 'B4_PCT2') or out['lag'] != 1:
        raise ValueError('one known producer and lag=1 required')
    for k in ('fast', 'slow', 'fractal'):
        if not isinstance(out[k], int) or isinstance(out[k], bool) or out[k] < 1:
            raise ValueError(k+' must be a positive integer')
    if not (out['fast'] < out['slow'] and np.isfinite(out['band']) and out['band'] >= 0
            and np.isfinite(out['breadth_ratio']) and out['breadth_ratio'] > 1
            and out['price'] > 0 and out['turnover'] > 0):
        raise ValueError('invalid regime thresholds')
    if out['producer'] == 'breadth' and out['source'] != 'equal_weight':
        raise ValueError('breadth uses the market basket, not an index price')
    if b4 and (not 0 < out['fraction'] <= 1 or not 0 <= out['feedback'] <= 1
               or any(not isinstance(out[k], int) or out[k] < 1
                      for k in ('e9', 'e21', 'e50', 'width_fast', 'width_slow'))):
        raise ValueError('invalid B4_PCT2 definition')
    return out


def spec_sha(options):
    return hashlib.sha256(json.dumps(spec(options), sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def ema(x, length):
    out = np.full(len(x), np.nan)
    value = np.nan
    for t, price in enumerate(x):
        if np.isfinite(price):
            value = price if not np.isfinite(value) else value+(price-value)*2/(length+1)
        out[t] = value
    return out


def benchmark_close(A, symbol='qqq'):
    """Observed daily-K close series for an official `studies.trader_data` benchmark ETF attached to `A['benchmarks']`,
    or `None` when `A` has no matching benchmark series (e.g. non-US or minimal synthetic test panels)."""
    bmap = A.get('benchmarks') or {}
    key = symbol.strip().upper()
    if '.' not in key:
        key = 'US.' + key
    bars = bmap.get(key)
    if bars is None:
        return None
    return np.asarray(bars['close'], float)


def benchmark_tier(A, symbols=('qqq', 'iwm'), ema_len=50):
    """Count of official daily-K benchmark ETFs in `symbols` closing below their `ema_len`-day EMA at each close.
    Returns `None` if any requested benchmark is absent from `A['benchmarks']`.

    Missing / provisional sessions NEVER silently relax the defensive tier to 0: when a benchmark close is NaN on
    session t, we carry forward the last known below-EMA state (or fail-safe defensive `True` if never observed yet).
    """
    series = [benchmark_close(A, s) for s in symbols]
    if any(s is None for s in series):
        return None
    n = len(A['days'])
    tier = np.zeros(n, np.int8)
    with np.errstate(invalid='ignore'):
        for index in series:
            line = ema(index, ema_len)
            below = np.zeros(n, dtype=bool)
            seen = False
            last = True
            for t in range(n):
                if np.isfinite(index[t]) and np.isfinite(line[t]):
                    last = bool(index[t] < line[t])
                    seen = True
                    below[t] = last
                else:
                    below[t] = last if seen else True
            tier += below.astype(np.int8)
    return tier


def etf_stages(A, *, include_next=False):
    """Session-t views of the official index and sector ETFs through t-1.

    The JS1 stage is in ADR units. Relative strength is 21-session relative
    return against SPY. Unknown values are NaN, including absent sector summaries.
    ETF adjustment must already respect the panel's replay cutoff.
    """
    from studies.trader_data.benchmarks import SYMBOLS

    n = len(A['days']) + include_next
    benchmarks = (A.get('benchmarks') or {}) if A.get('market', 'us') == 'us' else {}
    stage = {symbol: np.full(n, np.nan, np.float32) for symbol in SYMBOLS}
    relative = {symbol: np.full(n, np.nan, np.float32) for symbol in SYMBOLS}
    spy = benchmarks.get('US.SPY', {}).get('close')
    for symbol in SYMBOLS:
        bars = benchmarks.get(symbol)
        if not bars or not {'close', 'high', 'low'} <= bars.keys() or n < 21:
            continue
        use = slice(None) if include_next else slice(None, -1)
        c, h, l = (np.asarray(bars[name][use], float)[:, None] for name in ('close', 'high', 'low'))
        adr = np.full(c.shape, np.nan)
        with np.errstate(invalid='ignore', divide='ignore'):
            width = np.where((l > 0) & (h >= l), h / l - 1, np.nan)
            adr[19:, 0] = np.lib.stride_tricks.sliding_window_view(width[:, 0], 20).mean(1) * 100
            stage[symbol][1:] = features.stage_score(c, h, l, adr)[:, 0]
            if spy is not None and n > 22:
                a, b = c[21:, 0], c[:-21, 0]
                benchmark = np.asarray(spy[use], float)
                x, y = benchmark[21:], benchmark[:-21]
                valid = (a > 0) & (b > 0) & (x > 0) & (y > 0) & np.isfinite(a + b + x + y)
                relative[symbol][22:] = np.divide(a * y, b * x, out=np.full_like(a, np.nan), where=valid) - 1

    sectors = np.stack([stage[symbol] for symbol in SYMBOLS[3:]])
    known = np.isfinite(sectors)
    count = known.sum(0)
    mean = np.divide(np.nansum(sectors, axis=0), count, out=np.full(n, np.nan), where=count > 0)
    best = np.where(count > 0, np.where(known, sectors, -np.inf).max(0), np.nan)
    return dict(stage=stage, relative_strength=relative, sector_best=best, sector_mean=mean)


def _eligible(A, day, s):
    j = day-1
    return ((A.get('raw', A['close'])[j] >= s['price']) & (A['to20'][j] >= s['turnover'])
            & np.isfinite(A['close'][j]) & (A['close'][j] > 0)) if day else np.zeros(A['close'].shape[1], bool)


def index_prices(A, s):
    if s['source'] != 'equal_weight':
        sources = [s['source']] if isinstance(s['source'], str) else list(s['source'])
        if not sources:
            raise ValueError('empty index source')
        series = []
        for name in sources:
            bars = A['indices'][name]   # explicit input; never fetch or silently substitute
            c = np.asarray(bars['close'], float)
            valid = np.flatnonzero(np.isfinite(c) & (c > 0))
            scale = c[valid[0]] if len(valid) else np.nan
            series.append([np.asarray(bars.get(k, c), float)/scale for k in ('close', 'high', 'low')])
        return tuple(np.mean([row[k] for row in series], axis=0) for k in range(3))
    c, h, l = (np.ones(len(A['days'])) for _ in range(3))
    for t in range(1, len(c)):
        valid = _eligible(A, t, s) & np.isfinite(A['close'][t]) & (A['close'][t] > 0)
        if not valid.any():
            c[t] = h[t] = l[t] = c[t-1]
            continue
        previous = A['close'][t-1, valid].astype(float)
        c[t], h[t], l[t] = (c[t-1]*float(np.mean(A[k][t, valid]/previous)) for k in ('close', 'high', 'low'))
    return c, h, l


def idx_ema(A, s):
    c, _, _ = index_prices(A, s)
    fast, slow = ema(c, s['fast']), ema(c, s['slow'])
    return np.where(c < slow, WEAK, np.where(c > fast*(1+s['band']), UP, PULLBACK)).astype(np.int8)


def breadth(A, s):
    leaders, laggards = np.zeros(len(A['days']), int), np.zeros(len(A['days']), int)
    for j in range(A['close'].shape[1]):
        c = A['close'][:, j]
        fast, slow = ema(c, s['fast']), ema(c, s['slow'])
        eligible = np.r_[False, (A.get('raw', A['close'])[:-1, j] >= s['price']) &
                         (A['to20'][:-1, j] >= s['turnover'])]
        leaders += eligible & (c > fast) & (fast > slow)
        laggards += eligible & (c < fast) & (fast < slow)
    ratio = s['breadth_ratio']
    return np.where(leaders > ratio*laggards, UP,
                    np.where(laggards > ratio*leaders, WEAK, PULLBACK)).astype(np.int8)


def smc(A, s):
    c, high, low = index_prices(A, s)
    n, trend, upper, lower = s['fractal'], 0, None, None
    broken_up, broken_down = None, None
    label = np.full(len(c), PULLBACK, np.int8)
    for t in range(len(c)):
        p = t-n                 # the right half is now complete; never backdate the pivot
        if p >= n:
            if np.isfinite(high[p]) and high[p] == np.max(high[p-n:t+1]):
                upper = (p, high[p])
            if np.isfinite(low[p]) and low[p] == np.min(low[p-n:t+1]):
                lower = (p, low[p])
        if upper is not None and c[t] > upper[1] and broken_up != upper:
            broken_up, trend = upper, 1     # bullish BOS, or bullish CHoCH after a bearish structure
        elif lower is not None and c[t] < lower[1] and broken_down != lower:
            broken_down, trend = lower, -1
        if trend > 0 and c[t] > broken_up[1]:
            label[t] = UP
        elif trend < 0 and c[t] < broken_down[1]:
            label[t] = WEAK
    return label


def episodes(label, days):
    if len(label) != len(days):
        raise ValueError('states and calendar lengths differ')
    out = []
    for t, value in enumerate(label):
        state = NAMES[int(value)]
        if not out or out[-1]['state'] != state:
            out.append(dict(id=len(out), first=t, last=t, start=str(days[t]), end=str(days[t]), state=state))
        else:
            out[-1].update(last=t, end=str(days[t]))
    return out


class _Confirm:
    def __init__(self, initial=0):
        self.current, self.pending, self.count = initial, None, 0

    def update(self, value):
        if value is None:
            self.pending, self.count = None, 0
        else:
            self.count = self.count+1 if self.pending == value else 1
            self.pending = value
            if self.count >= 3:
                self.current = value
        return self.current


def b4_pct2(A, s):
    """P5's frozen two-state definition, using only bars and own nominations.

    Width and two completed closes of nomination feedback are known at t-1.
    The three confirmations and warmup match the historical P5 definition.
    """
    n, m = A['close'].shape
    means = [np.full(m, np.nan) for _ in range(3)]
    net = np.zeros(n)
    for t in range(n):
        c = np.asarray(A['close'][t], float)
        valid = np.isfinite(c) & (c > 0)
        for values, length in zip(means, (s['e9'], s['e21'], s['e50'])):
            fresh = valid & ~np.isfinite(values)
            values[fresh] = c[fresh]
            update = valid & ~fresh
            alpha = 2/(length+1)
            values[update] = alpha*c[update]+(1-alpha)*values[update]
        adr = np.asarray(A['adr'][t], float)
        liquid = valid & (A['to20'][t] >= s['turnover']) & np.isfinite(adr) & (adr > 0)
        eligible = liquid & (adr >= np.quantile(adr[liquid], 1-s['fraction'])) if liquid.any() else liquid
        a, b, c = means
        net[t] = np.sum(eligible & (a > b) & (b > c))-np.sum(eligible & (a < b) & (b < c))
    fast, slow = ema(net, s['width_fast']), ema(net, s['width_slow'])
    width, feedback, final = _Confirm(), _Confirm(), _Confirm(WEAK)
    columns = {str(c): j for j, c in enumerate(A['codes'])}
    picks = A['nominations']
    labels = np.full(n, WEAK, np.int8)
    for t in range(n):
        delta = fast[t-1]-slow[t-1] if t else 0.
        w = width.update(1 if delta > 0 else -1 if delta < 0 else None) if t else 0
        outcomes = []
        for night in range(max(0, t-10), t-2):
            for code in picks.get(night, ()):
                j = columns[code]
                opening, low = A['open'][night+1, j], A['low'][night+1, j]
                closes = A['close'][night+1:night+3, j]
                if np.isfinite(opening) and opening > 0 and np.isfinite(low) and low > 0 \
                        and np.all(np.isfinite(closes) & (closes > 0)):
                    outcomes.append(bool(np.all(closes >= low)))
        rate = np.mean(outcomes) if outcomes else None
        f = feedback.update((1 if rate >= s['feedback'] else -1) if len(outcomes) >= 5 else None)
        labels[t] = final.update(UP if w == 1 and f == 1 else WEAK)
    return labels


def states(A, options=None):
    s = spec(options)
    if s['producer'] == 'B4_PCT2':
        label = b4_pct2(A, s)
    else:
        raw = {'idx_ema': idx_ema, 'breadth': breadth, 'smc': smc}[s['producer']](A, s)
        label = np.r_[np.int8(PULLBACK), raw[:-1]] if len(raw) else raw
    parts = episodes(label, A['days'])
    return dict(label=label, episodes=parts, counts={name: dict(days=int(np.sum(label == k)),
        episodes=sum(p['state'] == name for p in parts)) for k, name in enumerate(NAMES)},
        spec=s, spec_sha=spec_sha(s))


def perturbations(options):
    s = spec(options)
    if s['producer'] == 'B4_PCT2':
        for key in ('e9', 'e21', 'e50', 'width_fast', 'width_slow'):
            for step in (-2, 2):
                yield f'{key}={s[key]+step}', dict(s, **{key: s[key]+step})
        for value in (.75, 1.25):
            yield f'turnover={s["turnover"]*value:g}', dict(s, turnover=s['turnover']*value)
        for value in (.4, .6):
            yield f'feedback={value}', dict(s, feedback=value)
        for value in (.25, .35):
            yield f'fraction={value}', dict(s, fraction=value)
        return
    keys = {'idx_ema': ('fast', 'slow', 'band'), 'breadth': ('fast', 'slow', 'breadth_ratio'),
            'smc': ('fractal',)}[s['producer']]
    for key in keys:
        values = (s[key]-2, s[key]+2) if key == 'fractal' else (
            (s[key]*.5, s[key]*1.5) if key == 'band' else (s[key]*.8, s[key]*1.2))
        for value in values:
            value = max(1, round(value)) if key in ('fast', 'slow') else value
            yield f'{key}={value}', dict(s, **{key: value})


def stability(A, options=None, window=None):
    base = states(A, options)['label']
    mask = np.ones(len(base), bool) if window is None else ((A['days'] >= window[0]) & (A['days'] <= window[1]))
    rows = []
    for name, variant in perturbations(options):
        other = states(A, variant)['label']
        rows.append(dict(variant=name, agreement=float(np.mean(base[mask] == other[mask])) if mask.any() else None,
            by_state={state: (float(np.sum(mask & (base == k) & (other == k)))/
                int(np.sum(mask & ((base == k) | (other == k))))
                if np.any(mask & ((base == k) | (other == k))) else None) for k, state in enumerate(NAMES)}))
    minimum = min((r['agreement'] for r in rows if r['agreement'] is not None), default=None)
    return dict(variants=rows, minimum=minimum, ok=minimum is not None and minimum >= .9)



def market_stage(panel, to20, spans=(50,), options=None):
    """(score, tier) per day of the liquid pool's equal-weight index, no ETF: features.stage_score of its bars and
    the number of `spans` EMAs it closed below.  Both belong to that completed close: decisions read the row before."""
    A = dict(days=panel['days'], close=panel['close'], high=panel['high'], low=panel['low'],
             raw=panel['raw_close'], to20=to20)
    c, h, l = index_prices(A, spec(options))
    with np.errstate(invalid='ignore', divide='ignore'):
        width = (h / l - 1)[:, None]
    adr = np.full(width.shape, np.nan)
    if len(c) >= 20:
        adr[19:, 0] = np.lib.stride_tricks.sliding_window_view(width[:, 0], 20).mean(axis=1) * 100
    score = features.stage_score(c[:, None], h[:, None], l[:, None], adr)[:, 0]
    tier = np.zeros(len(c), np.int8)
    for span in spans:
        tier += c < ema(c, span)
    return score, tier


def weighted_index(A, s):
    """Closes of the liquid pool's index weighted by each name's 20-day turnover as of the prior close (the large,
    liquid names lead it, as they lead the QQQ); the pool is index_prices' own, as of the prior close."""
    c = np.ones(len(A['days']))
    for t in range(1, len(c)):
        valid = _eligible(A, t, s) & np.isfinite(A['close'][t]) & (A['close'][t] > 0) & np.isfinite(A['to20'][t-1])
        if not valid.any():
            c[t] = c[t-1]
            continue
        weight = A['to20'][t-1, valid].astype(float)
        c[t] = c[t-1] * float(np.sum(weight * A['close'][t, valid] / A['close'][t-1, valid]) / np.sum(weight))
    return c
