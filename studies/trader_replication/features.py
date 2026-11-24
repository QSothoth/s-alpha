"""Features from the shared daily panel and its attached official benchmarks."""
from __future__ import annotations

import numpy as np

from studies.trader_screens import screens as S


def beta60(A, benchmark='qqq', *, include_next=False):
    """Beta of 60 paired daily returns through t-1, aligned to session t.

    Missing bars, an absent benchmark, and zero benchmark variance give NaN.
    Both inputs must already be bounded before adjustment for historical replay.
    include_next adds the next session's value to a resting book.
    """
    from .regime import benchmark_close

    close = A['close']
    n, m = close.shape
    out = np.full((n + include_next, m), np.nan, np.float32)
    index = benchmark_close(A, benchmark) if A.get('market', 'us') == 'us' else None
    if index is None or len(out) < 62:
        return out

    def returns(prices):
        prices = prices if include_next else prices[:-1]
        prev, curr = prices[:-1], prices[1:]
        valid = np.isfinite(prev) & np.isfinite(curr) & (prev > 0) & (curr > 0)
        return np.divide(curr, prev, out=np.full(curr.shape, np.nan), where=valid) - 1

    def sum60(values):
        acc = np.cumsum(values, axis=0, dtype=np.float64)
        acc[60:] -= acc[:-60].copy()
        return acc[59:]

    market = returns(index)
    windows = np.lib.stride_tricks.sliding_window_view(market, 60)
    mean, var = windows.mean(axis=1), windows.var(axis=1)
    # A complete 60-return window uses one market mean and variance for every name.
    for first in range(0, close.shape[1], 64):
        cols = slice(first, first + 64)
        stock = returns(close[:, cols])
        valid = np.isfinite(stock)
        stock[~valid] = 0
        cov = sum60(stock * np.nan_to_num(market)[:, None]) - sum60(stock) * mean[:, None]
        np.divide(cov, 60 * var[:, None], out=out[61:, cols],
                  where=(sum60(valid) == 60) & np.isfinite(var[:, None]) & (var[:, None] > 1e-24))
    return out


def pool_index(F):
    """The existing pool equal-weight index, computed one row at a time."""
    def f():
        pool = F.rank_pool
        returns = np.zeros(len(F.c))
        with np.errstate(invalid='ignore', divide='ignore'):
            for t in range(1, len(F.c)):
                prev = F.c[t - 1]
                row = np.where(pool[t] & np.isfinite(prev), F.c[t] / prev - 1, np.nan)
                if np.any(~np.isnan(row)):
                    returns[t] = np.nanmean(row)
        return np.cumprod(1 + np.nan_to_num(returns))
    return F.get('pool_index', f)


def index_above(F, n):
    """Pool equal-weight index closing above its EMA(n), as of each day's close."""
    def f():
        idx = pool_index(F)[:, None]
        return (idx > S.ema(idx, n))[:, 0]
    return F.get(('index_above', n), f)


# ----- stock structure and stage from daily bars (JS1), a day across every stock at once

def ema_rows(x, n):
    """EMA down the rows, seeded at the first finite value and carried over gaps (standard_indicators.ema)."""
    out = np.full(x.shape, np.nan)
    value = np.full(x.shape[1:], np.nan)
    alpha = 2 / (n + 1)
    for d, row in enumerate(np.asarray(x, float)):
        ok = np.isfinite(row)
        started = ok & np.isfinite(value)
        value[started] += alpha * (row[started] - value[started])
        first = ok & ~started
        value[first] = row[first]
        out[d, ok] = value[ok]
    return out


def chan_points(high, low, lookback=52, min_gap=4):
    """One stock's causal Chan points (buy3, buy2, cap, support): merged bars, confirmed fractals and stroke
    endpoints, as studies.trend_breakout.chan.chan_stock."""
    n = len(high)
    buy3, buy2 = np.zeros(n, bool), np.zeros(n, bool)
    cap, support = np.full(n, np.nan), np.full(n, np.nan)
    known = np.isfinite(high) & np.isfinite(low)
    highs, lows = high.tolist(), low.tolist()
    merged_high, merged_low, ends = [], [], []
    current = np.nan
    for w, valid in enumerate(known.tolist()):
        if valid:
            h, l = highs[w], lows[w]
            if merged_high and ((h <= merged_high[-1] and l >= merged_low[-1]) or
                                (h >= merged_high[-1] and l <= merged_low[-1])):
                pick = max if len(merged_high) < 2 or merged_high[-1] > merged_high[-2] else min
                merged_high[-1] = pick(merged_high[-1], h)
                merged_low[-1] = pick(merged_low[-1], l)
            else:
                merged_high.append(h)
                merged_low.append(l)
                k = len(merged_high) - 2
                point = None
                if k >= 1:
                    if merged_high[k] > merged_high[k - 1] and merged_high[k] > h:
                        point = 1, merged_high[k], k
                    elif merged_low[k] < merged_low[k - 1] and merged_low[k] < l:
                        point = -1, merged_low[k], k
                if point is not None:
                    kind, price, at = point
                    appended = not ends
                    if ends:
                        last_kind, last_price, last_at = ends[-1]
                        beyond = (kind > 0 and price > last_price) or (kind < 0 and price < last_price)
                        if kind == last_kind:
                            if beyond:
                                ends[-1] = point
                        else:
                            appended = at - last_at >= min_gap and beyond
                    if appended:
                        ends.append(point)
                        if len(ends) >= 2 and ends[-2][0] < 0:
                            current = ends[-2][1]
                        if kind < 0 and len(ends) >= 3:
                            cap[w] = ends[-2][1]
                            if len(ends) >= 6:
                                zg = min(ends[-6][1], ends[-4][1])
                                zd = max(ends[-5][1], ends[-3][1])
                                buy3[w] = zg > zd and ends[-2][1] > zg and price > zg
                            floor = np.nanmin(low[max(0, w - lookback + 1):w + 1])
                            buy2[w] = price > ends[-3][1] and ends[-3][1] <= floor + 1e-12
        support[w] = current
    return buy3, buy2, cap, support


def stock_states(high, low, close, adr_prior):
    """Each stock's structure on each day from bars through that day: 0 none, 1 up, 2 pullback, 3 extended,
    4 broken (JS1's cap state); NaN where the inputs are missing.  adr_prior: the prior session's ADR in percent."""
    h, l, c, adr = (np.asarray(v, float) for v in (high, low, close, adr_prior))
    n, m = c.shape
    out = np.full((n, m), np.nan, np.float32)
    if not n or not m:
        return out
    fast, mid, slow = (ema_rows(c, k) for k in (9, 21, 50))
    buy, caps, support = np.zeros((n, m), bool), np.full((n, m), np.nan), np.full((n, m), np.nan)
    for j in range(m):
        b3, b2, caps[:, j], support[:, j] = chan_points(h[:, j], l[:, j])
        buy[:, j] = b3 | b2
    pivot_high, pivot_low, peak = (np.full(m, np.nan) for _ in range(3))
    high_id, low_id, broken_high, broken_low = (np.full(m, -1) for _ in range(4))
    bias = np.zeros(m, np.int8)
    pulling = np.zeros(m, bool)
    with np.errstate(all='ignore'):
        for d in range(n):
            if d >= 4:
                p = d - 2
                peers = [p - 2, p - 1, p + 1, p + 2]
                top = (np.isfinite(h[p]) & np.isfinite(h[peers]).all(0)) & (h[p] > h[peers]).all(0)
                pivot_high[top], high_id[top] = h[p, top], p
                bottom = (np.isfinite(l[p]) & np.isfinite(l[peers]).all(0)) & (l[p] < l[peers]).all(0)
                pivot_low[bottom], low_id[bottom] = l[p, bottom], p
            on = (np.isfinite(c[d] + h[d] + l[d] + adr[d] + fast[d] + mid[d] + slow[d])
                  & (c[d] > 0) & (adr[d] > 0))
            unit = c[d] * adr[d] / 100.0
            up = on & (high_id != broken_high) & (c[d] > pivot_high)
            fell = on & (low_id != broken_low) & (c[d] < pivot_low)
            down = fell & ~up                           # a break up takes the bias; the day still reads as broken
            turned = up & (bias != 1)
            peak[turned] = h[d, turned]
            pulling[turned] = False
            bias[up] = 1
            broken_high[up] = high_id[up]
            bias[down] = -1
            broken_low[down] = low_id[down]
            started = on & np.isfinite(peak)
            peak[started] = np.where(h[d, started] > peak[started], h[d, started], peak[started])
            fresh = on & ~np.isfinite(peak)
            peak[fresh] = h[d, fresh]
            stacked = fast[d] > mid[d]
            touches = (l[d] <= fast[d] + 0.25 * unit) & (c[d] >= mid[d] - 0.25 * unit)
            pull = stacked & ((((peak - c[d]) / unit >= 1.0) & touches) | buy[d])
            pulling[on & pulling & (c[d] >= peak - 0.5 * unit)] = False
            pulling[on & pull] = True
            broken = (fell | ((bias < 0) & (c[d] < mid[d])) | ((c[d] < slow[d]) & (fast[d] < mid[d]))
                      | (np.isfinite(support[d]) & (c[d] < support[d]) & (bias == 1)))
            rising = up | (np.isfinite(caps[d]) & (c[d] > caps[d]) & buy[d])
            ordered = stacked & (mid[d] > slow[d])
            state = np.select([broken, rising, pulling & stacked, ordered & ((c[d] - fast[d]) / unit > 2.0),
                               ordered & (c[d] >= mid[d])], [4, 1, 2, 3, 1], 0)
            out[d, on] = state[on]
    return out


def stage_score(close, high, low, adr, fast=None, mid=None, slow=None, states=None):
    """JS1's stage score of completed closes (days x series): 9 / 21 / 50 EMA stack in ADR units, plus half the
    persistent five-bar break bias and, given stock_states, half the structure's value."""
    c, h, l, a = (np.asarray(v, float) for v in (close, high, low, adr))
    e9, e21, e50 = (ema_rows(c, k) if v is None else np.asarray(v, float)
                    for k, v in ((9, fast), (21, mid), (50, slow)))
    unit = c * a / 100
    smc = np.zeros(c.shape, np.float32)
    bias = np.zeros(c.shape[1], np.int8)
    with np.errstate(all='ignore'):
        score = ((e9 - e21) / unit + (e21 - e50) / unit + (c - e21) / unit) / 3
        for d in range(5, len(c)):
            ok = np.isfinite(c[d]) & np.isfinite(h[d-5:d]).all(0) & np.isfinite(l[d-5:d]).all(0)
            rose = ok & (c[d] > h[d-5:d].max(0))
            fell = ok & ~rose & (c[d] < l[d-5:d].min(0))
            bias[rose], bias[fell] = 1, -1
            smc[d, ok] = bias[ok]
        score = score + .5 * smc
        if states is not None:
            valid = np.isfinite(states) & (states >= 0) & (states < 5)
            score[valid] += .5 * np.array([0., 1., .5, .25, -1.])[states[valid].astype(int)]
        valid = np.isfinite(c + h + l + a + e9 + e21 + e50) & (c > 0) & (a > 0)
    score[~valid] = np.nan
    return score.astype(np.float32)


def winner_trim_signals(F, volume=3.0, extension=3.0):
    """(climax, extended): a volume climax that closes in the lower part of a new 20-day high's bar, and a close
    `extension` ADRs over the 9 EMA; AccountRules.winner_trims reads them only past winner_trim_r."""
    with np.errstate(invalid='ignore', divide='ignore'):
        where = np.where(F.h > F.l, (F.c - F.l) / (F.h - F.l), np.nan)
        climax = (F.v >= volume * S.lag(F.vol(20))) & (F.h > S.lag(F.hi(20))) & (where <= .4)
        extended = F.c >= F.ema(9) * (1 + extension * F.adr / 100)
    return climax, extended


# ----- moved unchanged from the trader studies (P5 batch A) -----
def rsi(c, n):
    """Wilder RSI of each column (NaN until n changes are known)."""
    d = np.diff(c, axis=0, prepend=np.nan)
    up, dn = np.where(d > 0, d, 0.0), np.where(d < 0, -d, 0.0)
    up[np.isnan(d)] = np.nan
    dn[np.isnan(d)] = np.nan
    out = np.full_like(c, np.nan)
    au = np.full(c.shape[1], np.nan)
    ad = np.full(c.shape[1], np.nan)
    cnt = np.zeros(c.shape[1])
    for t in range(len(c)):
        u, w = up[t], dn[t]
        ok = np.isfinite(u)
        cnt = np.where(ok, cnt + 1, 0)
        first = ok & (cnt <= n)
        au = np.where(first, np.where(cnt == 1, u, (np.nan_to_num(au) * (cnt - 1) + u) / cnt), au)
        ad = np.where(first, np.where(cnt == 1, w, (np.nan_to_num(ad) * (cnt - 1) + w) / cnt), ad)
        later = ok & (cnt > n)
        au = np.where(later, (au * (n - 1) + u) / n, au)
        ad = np.where(later, (ad * (n - 1) + w) / n, ad)
        au = np.where(ok, au, np.nan)
        ad = np.where(ok, ad, np.nan)
        with np.errstate(invalid='ignore', divide='ignore'):
            out[t] = np.where(cnt >= n, np.where(ad == 0, 100.0, 100 - 100 / (1 + au / ad)), np.nan)
    return out


def streak(c, sign):
    """Consecutive closes below (sign -1) or above (+1) the previous close, ending today."""
    d = np.sign(np.diff(c, axis=0, prepend=np.nan))
    out = np.zeros(c.shape)
    run = np.zeros(c.shape[1])
    for t in range(len(c)):
        run = np.where(d[t] == sign, run + 1, 0)
        out[t] = run
    return out


def _peak(h, n, skip):
    """Per row s: the highest high of rows s-skip-n+1 .. s-skip and its row (the latest one on a tie)."""
    best, row = np.full(h.shape, -np.inf), np.full(h.shape, np.nan)
    rows = np.arange(len(h), dtype=float)[:, None]
    for k in range(skip, skip + n):
        x = S.lag(h, k) if k else h
        up = x > best
        best, row = np.where(up, x, best), np.where(up, rows - k, row)
    return np.where(np.isfinite(best), best, np.nan), row


def trendline(h, span, recent, lower):
    """Per day t, from the highs of t-1 and earlier: the descending line through the highest high of the span
    before the last `recent` sessions and the highest high of those `recent` sessions (at least `lower` below
    it), extended to t; NaN where there is no such pair."""
    h1, i1 = _peak(h, span - recent, recent)
    h2, i2 = _peak(h, recent, 0)
    t = np.arange(len(h), dtype=float)[:, None] + 1          # the line is read one row later
    with np.errstate(invalid='ignore', divide='ignore'):
        line = h2 + (h2 - h1) / (i2 - i1) * (t - i2)
        ok = (h2 <= (1 - lower) * h1) & (i2 > i1)
    return S.lag(np.where(ok, line, np.nan))


def industry_group_rank(A, rs_of, *, rs_key=None):
    """Per day (as of t-1): the percentile of the name's industry among industries with three or more ranked
    members, by the members' median RS; NaN for names without an industry (OpenD INDUSTRY plates, a current
    snapshot: membership is taken as fixed over the window). rs_of() supplies the RS panel. Pass its stable
    provider as rs_key to reuse a rank on this panel; an anonymous calculation is evaluated on each call."""
    def f():
        from studies.trader_screens import data as TSD
        ind = TSD.industries([str(c) for c in A['codes']], A['market']) if A['market'] == 'us' else {}
        labels = [ind.get(str(c), '') for c in A['codes']]
        groups = {}
        for j, g in enumerate(labels):
            if g:
                groups.setdefault(g, []).append(j)
        groups = [np.array(ix) for ix in groups.values() if len(ix) >= 3]
        rs = rs_of()
        out = np.full(rs.shape, np.nan)
        for t in range(len(rs)):
            med = np.array([np.nanmedian(rs[t, ix]) if np.isfinite(rs[t, ix]).sum() >= 3 else np.nan
                            for ix in groups])
            ok = np.isfinite(med)
            if ok.sum() < 5:
                continue
            pct = np.full(len(groups), np.nan)
            pct[ok] = (np.argsort(np.argsort(med[ok])) + .5) / ok.sum()
            for ix, p in zip(groups, pct):
                out[t, ix] = p
        return S.lag(out)
    with np.errstate(invalid='ignore'):
        return f() if rs_key is None else A['F'].get(('industry_group_rank', rs_key), f)
