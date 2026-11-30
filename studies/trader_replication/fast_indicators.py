"""Selection-aware implementations of the frozen technical indicators."""
from dataclasses import dataclass
from datetime import date
from functools import cache

import numpy as np

from .standard_indicators import (
    LEGACY_ALIASES, LEGACY_NAMES, LEGACY_SPEC, PER_STOCK_NAMES, V1_CROSS_SECTION_NAMES,
    V1_PER_STOCK_NAMES, _chan, _chips, _rolling_anchor, _smc, _volume_profile,
    age, divide, ema, lag, legacy_cross_section, midrank, own_percentile, pin_bar,
    price_extremes, rma, roll, rsi, supertrend,
)

STRUCTURE_COLUMNS = {"unfilled_gap_above_distance_adr", "rising_swing_lows", "base_length", "base_depth_pct",
                     "darvas_breakout", "ema21_retest_count"}
CANDLE_COLUMNS = {"bullish_engulfing", "pin_bar", "upper_pin_bar", "doji", "bullish_marubozu", "morning_star"}
DAILY_CHAN_COLUMNS = {"chan_bottom_fractal", "chan_buy2", "chan_buy3", "chan_pivot_distance_adr"}
SMC_COLUMNS = {name for name in V1_PER_STOCK_NAMES if name.startswith("smc_")}
CHIP_COLUMNS = {name for name in V1_PER_STOCK_NAMES if name.startswith("chip_")}
WEEKLY_COLUMNS = {name for name in V1_PER_STOCK_NAMES if "week" in name} | {"weinstein_stage"}
EXTRA_COLUMNS = {"iv", "iv_percentile252", "iv_minus_hv", "option_relative_volume20", "put_call_volume_ratio",
                 "put_call_oi_ratio", "option_oi_change5_pct", "earnings_days", "earnings_gap_pct", "potent_days20"}
THEME_COLUMNS = {name for name in V1_CROSS_SECTION_NAMES if name.startswith("theme_")} | {"theme_peers_pool"}


@dataclass(frozen=True)
class Calendar:
    length: int
    starts: tuple
    stops: tuple
    closes: tuple


def prepare_calendar(days):
    """Prepare the ISO week boundaries once for stocks sharing one calendar."""
    if days is None:
        return None
    keys = [date.fromisoformat(str(d)).isocalendar()[:2] for d in days]
    starts = (0, *(i for i, (a, b) in enumerate(zip(keys, keys[1:]), 1) if a != b))
    stops = (*starts[1:], len(keys))
    return Calendar(len(keys), starts, stops, tuple(end-1 for end in stops))


def _legacy_columns(arrays, benchmark, extras, names):
    """Earlier library's exact units, warm-up and first-extremum anchors."""
    extras = extras or {}
    o, h, l, c, v, amount = (np.asarray(arrays[k], float) for k in ("o", "h", "l", "c", "v", "t"))
    q = np.asarray(benchmark["c"] if isinstance(benchmark, dict) else benchmark, float)
    n = len(c)
    raw_c = np.asarray(arrays.get('raw_c', np.full(n, np.nan)), float)
    if raw_c.shape != (n,):
        raise ValueError('raw_c must share the one-dimensional session axis')
    def rolling(x, window, minimum=None, kind="mean"):
        minimum = window if minimum is None else minimum
        if not n:
            return np.empty(0)
        blocks = np.lib.stride_tricks.sliding_window_view(np.pad(x, (window-1, 0), constant_values=np.nan), window)
        good = np.isfinite(blocks)
        count = good.sum(1)
        if kind in ("mean", "sum"):
            value = np.where(good, blocks, 0).sum(1)
            if kind == "mean":
                value = divide(value, count)
        else:
            value = getattr(np, kind)(np.where(good, blocks, -np.inf if kind == "max" else np.inf), axis=1)
        return np.where(count >= minimum, value, np.nan)
    def moving_average(x, length):
        alpha, current, weight = 2/(length+1), np.nan, 1.
        out = np.full(n, np.nan)
        for t, value in enumerate(x):
            if np.isfinite(current):
                weight *= 1-alpha
                if np.isfinite(value):
                    if value != current:
                        current = (weight*current+alpha*value)/(weight+alpha)
                    weight = 1.
            elif np.isfinite(value):
                current = value
            out[t] = current
        return out
    @cache
    def adr():
        return rolling(divide(h, l)-1, 20, 15)

    @cache
    def average(length):
        return moving_average(c, length)
    pc, ph = lag(c), lag(h)
    gap = divide(o, pc)-1
    @cache
    def totals():
        return (np.r_[0., np.cumsum(np.nan_to_num((h+l+c)/3)*np.nan_to_num(v))],
                np.r_[0., np.cumsum(np.nan_to_num(v))])

    def anchor(window, values, highest=False):
        pv, vv = totals()
        out = np.full(n, np.nan)
        values = np.where(np.isfinite(values), values, -np.inf if highest else np.inf)
        for t in range(window, n):
            start = t-window+1
            start += int((np.argmax if highest else np.argmin)(values[start:t+1]))
            if vv[t+1]-vv[start] > 0:
                out[t] = (pv[t+1]-pv[start])/(vv[t+1]-vv[start])
        return divide(divide(c, out)-1, adr())
    def since_gap():
        since, last = np.full(n, 120.), -n-120
        for t in range(n):
            if gap[t] >= .10:
                last = t
            since[t] = min(120, t-last)
        return since

    @cache
    def relative():
        return divide(c, q)

    @cache
    def rs21():
        return 100*(divide(c, lag(c, 21))-divide(q, lag(q, 21)))

    @cache
    def avg_volume():
        return rolling(v, 20, 15)

    @cache
    def avg_amount():
        return rolling(amount, 20, 15)

    def nr7():
        minimum = rolling(h-l, 7, kind='min')
        return (((h-l) <= minimum) | np.isclose(h-l, minimum, rtol=1e-12, atol=0)).astype(float)

    def option_ratio():
        option = np.asarray(extras.get("option_volume", np.full(n, np.nan)), float)
        return divide(option, rolling(option, 20, 10))

    get = dict(
        dollar_vol20_M=lambda: avg_amount()/1e6, price=raw_c.copy, adr20_pct=lambda: adr()*100,
        range_today_adr=lambda: divide(divide(h, l)-1, adr()), lod_stop_pct=lambda: 100*(divide(c, l)-1),
        ema_stack=lambda: (average(9) > average(21)).astype(float)+(average(21) > average(50)).astype(float),
        ema9_21_gap_adr=lambda: divide(divide(average(9), average(21))-1, adr()),
        from_high252_pct=lambda: 100*(divide(c, rolling(h, 252, 60, "max"))-1),
        from_high20_pct=lambda: 100*(divide(c, rolling(h, 20, kind="max"))-1),
        over_prior_high_adr=lambda: divide(divide(c, ph)-1, adr()), rs21_vs_qqq_pct=rs21,
        rs5_vs_qqq_pct=lambda: 100*(divide(c, lag(c, 5))-divide(q, lag(q, 5))),
        rs_line_from_high63_pct=lambda: 100*(divide(relative(), rolling(relative(), 63, kind="max"))-1),
        close_pos=lambda: divide(c-l, h-l), rvol20=lambda: divide(v, avg_volume()),
        rvol3_20=lambda: divide(rolling(v, 3), avg_volume()),
        dollar_vol_today_vs20=lambda: divide(amount, avg_amount()),
        gap_today_adr=lambda: divide(gap, lag(adr())), days_since_10pct_gap=since_gap,
        inside_day=lambda: ((h <= ph) & (l >= lag(l))).astype(float), nr7=nr7,
        contract3_adr=lambda: divide(rolling(divide(h, l)-1, 3), adr()),
        avwap_base_low_adr=lambda: anchor(50, l), avwap_base_high_adr=lambda: anchor(50, h, True),
        avwap_big_gap_adr=lambda: anchor(60, gap, True), option_rvol20=option_ratio,
        iv_pct=lambda: np.asarray(extras.get("iv", np.full(n, np.nan)), float),
        earn_days=lambda: np.minimum(np.asarray(extras.get("earn_days", np.full(n, np.nan)), float), 120),
        new_high252=lambda: (c >= rolling(ph, 252, 60, "max")).astype(float),
        new_high50=lambda: (c >= rolling(ph, 50, kind="max")).astype(float),
        from_high50_adr=lambda: divide(divide(c, rolling(h, 50, kind="max"))-1, adr()),
        above_ema21_days20=lambda: rolling((c > average(21)).astype(float), 20, 15, "sum"),
        rs_pos_days20=lambda: rolling((rs21() > 0).astype(float), 20, 15, "sum"),
        up_days20=lambda: rolling((c > pc).astype(float), 20, 15, "sum"))
    for length in (9, 21, 50):
        get[f"ext_ema{length}_adr"] = lambda length=length: divide(divide(c, average(length))-1, adr())
    for length in (1, 5, 21, 63):
        get[f"perf{length}_pct"] = lambda length=length: 100*(divide(c, lag(c, length))-1)
    return {name: get[name]() for name in names}


def _weekly(o, h, l, c, calendar, requested):
    names = ("weekly_rsi14", "weekly_macd_hist_pct", "inside_week", "weekly_pin_bar",
             "weekly_close_position", "weekly_pivot_position", "weinstein_stage", "chan_weekly_buy")
    out = {name: np.full(len(c), np.nan) for name in names}
    if calendar is None or not len(c):
        return out
    starts, stops = calendar.starts, calendar.stops
    wc = np.take(c, calendar.closes)
    wh, wl = np.full(len(starts), np.nan), np.full(len(starts), np.nan)
    for k, (a, b) in enumerate(zip(starts, stops)):
        if np.isfinite(h[a:b]).any():
            wh[k], wl[k] = np.nanmax(h[a:b]), np.nanmin(l[a:b])
    change = wc-lag(wc)
    up, down = rma(np.maximum(change, 0), 14), rma(np.maximum(-change, 0), 14)
    e12, e26 = ema(wc, 12), ema(wc, 26)
    signal = ema(e12-e26, 9)
    wma = roll(wc, 30)
    channel = "chan_weekly_buy" in requested
    if channel:
        _, wb2, wb3, _ = _chan(wh, wl)
    for k, (a, b) in enumerate(zip(starts, stops)):
        high = low = opening = np.nan
        for t in range(a, b):
            if not np.isfinite(c[t]+h[t]+l[t]+o[t]):
                continue
            opening = o[t] if not np.isfinite(opening) else opening
            high, low = np.fmax(high, h[t]), np.fmin(low, l[t])
            out["weekly_close_position"][t] = divide(c[t]-low, high-low)
            out["weekly_pin_bar"][t] = float(pin_bar(opening, high, low, c[t]))
            if not k:
                out["weekly_macd_hist_pct"][t] = 0.
                continue
            out["inside_week"][t] = float(high <= wh[k-1] and low >= wl[k-1]) if np.isfinite(wh[k-1]+wl[k-1]) else np.nan
            d = c[t]-wc[k-1]
            seed = change[max(1, k-13):k]
            if not np.isfinite(up[k-1]) and len(seed) == 13 and np.isfinite(seed).all():
                u, dn = (np.maximum(seed, 0).sum()+max(d, 0))/14, (np.maximum(-seed, 0).sum()+max(-d, 0))/14
            else:
                u, dn = (up[k-1]*13+max(d, 0))/14, (down[k-1]*13+max(-d, 0))/14
            out["weekly_rsi14"][t] = 50 if u == dn == 0 else 100*divide(u, u+dn)
            fast = e12[k-1]+2/13*(c[t]-e12[k-1]) if np.isfinite(e12[k-1]) else c[t]
            slow = e26[k-1]+2/27*(c[t]-e26[k-1]) if np.isfinite(e26[k-1]) else c[t]
            sig = signal[k-1]+2/10*(fast-slow-signal[k-1]) if np.isfinite(signal[k-1]) else fast-slow
            out["weekly_macd_hist_pct"][t] = 100*divide(fast-slow-sig, c[t])
            p = (wh[k-1]+wl[k-1]+wc[k-1])/3
            s1, r1 = 2*p-wh[k-1], 2*p-wl[k-1]
            out["weekly_pivot_position"][t] = divide(c[t]-s1, r1-s1)
            if channel:
                out["chan_weekly_buy"][t] = float(wb2[k-1] or wb3[k-1])
            if k >= 33:
                ma = (wc[k-29:k].sum()+c[t])/30
                slope = ma-wma[k-4]
                if np.isfinite(ma+slope):
                    out["weinstein_stage"][t] = 2 if c[t] > ma and slope > 0 else 4 if c[t] < ma and slope < 0 else 1 if c[t] <= ma else 3
    return out


def per_stock(arrays, benchmark, extras=None, *, version="v1.1", names=None, calendar_ctx=None):
    """Return all time-series representatives in SPEC order, never cross-sectional proxies."""
    extras = extras or {}
    o, h, l, c, v, amount = (np.asarray(arrays[k], float) for k in ("o", "h", "l", "c", "v", "t"))
    n = len(c)
    q = np.asarray(benchmark["c"] if isinstance(benchmark, dict) else benchmark, float)
    if any(x.shape != (n,) for x in (o, h, l, c, v, amount, q)):
        raise ValueError("all arrays and benchmark must share a one-dimensional session axis")
    if version not in ("v1", "v1.1"):
        raise ValueError("unknown indicator version: " + version)
    stock_names = PER_STOCK_NAMES if version == "v1.1" else V1_PER_STOCK_NAMES
    legacy_names = set(LEGACY_NAMES) if version == "v1.1" else set()
    names = stock_names if names is None else tuple(names)
    if not set(names) <= set(stock_names) | legacy_names:
        raise ValueError("requested columns must be time-series indicators")
    selected = set(names)
    legacy_requested = selected & legacy_names
    raw_names = {name for name in V1_PER_STOCK_NAMES
                 if (LEGACY_ALIASES.get(name, name) if version == "v1.1" else name) in selected - legacy_requested}
    if not raw_names:
        out = _legacy_columns(arrays, benchmark, extras, legacy_requested) if legacy_requested else {}
        return {name: np.where(np.isfinite(c) & np.isfinite(out[name]), out[name], np.nan) for name in names}

    nan = np.full(n, np.nan)

    def extra(key):
        value = np.asarray(extras.get(key, nan), float)
        if value.shape != (n,):
            raise ValueError("extra shape differs: " + key)
        return value

    out = {}
    pc, ph, pl = lag(c), lag(h), lag(l)
    change = c-pc
    adr = roll(divide(h, l)-1, 20)
    tr = np.fmax(h-l, np.fmax(abs(h-pc), abs(l-pc)))
    atr14, atr20 = rma(tr, 14), rma(tr, 20)
    e9, e21, e50 = (ema(c, k) for k in (9, 21, 50))
    ma50, ma150, ma200 = (roll(c, k) for k in (50, 150, 200))
    for k, e in ((9, e9), (21, e21), (50, e50)):
        out[f"ema{k}_distance_adr"] = divide(divide(c, e)-1, adr)
    out["sma150_distance_pct"], out["sma200_distance_pct"] = 100*(divide(c, ma150)-1), 100*(divide(c, ma200)-1)
    for name, ma in (("ema21", e21), ("sma50", ma50), ("sma200", ma200)):
        out[name+"_slope10_pct"] = 100*(divide(ma, lag(ma, 10))-1)
    out["ema_stack"] = ((e9 > e21) & (e21 > e50)).astype(float)
    out["above_ema21_days20"] = roll(np.where(np.isfinite(c+e21), (c > e21).astype(float), np.nan), 20, "sum")
    if raw_names & {"supertrend_distance", "supertrend_flip_days"}:
        out["supertrend_distance"], out["supertrend_flip_days"] = supertrend(h, l, c)
    if "ichimoku_cloud_position" in raw_names:
        mid = lambda k: (roll(h, k, "max")+roll(l, k, "min"))/2
        sa, sb = lag((mid(9)+mid(26))/2, 26), lag(mid(52), 26)
        out["ichimoku_cloud_position"] = divide(c-np.minimum(sa, sb), abs(sa-sb))
    if raw_names & {"adx14", "di_spread14"}:
        dh, dl = h-ph, pl-l
        plus = 100*divide(rma(np.where(np.isfinite(dh+dl), np.where((dh > dl) & (dh > 0), dh, 0), np.nan), 14), atr14)
        minus = 100*divide(rma(np.where(np.isfinite(dh+dl), np.where((dl > dh) & (dl > 0), dl, 0), np.nan), 14), atr14)
        dx = 100*divide(abs(plus-minus), plus+minus)
        dx = np.where((plus == 0) & (minus == 0), 0, dx)
        out["adx14"], out["di_spread14"] = rma(dx, 14), plus-minus
    out["choppiness14"] = 100*np.log10(divide(roll(tr, 14, "sum"), roll(h, 14, "max")-roll(l, 14, "min")))/np.log10(14)
    if raw_names & {"rsi14", "rsi2", "stochastic_k", "stochastic_rsi"}:
        out["rsi14"], out["rsi2"] = rsi(c, 14), rsi(c, 2)
        out["stochastic_k"] = 100*divide(c-roll(l, 14, "min"), roll(h, 14, "max")-roll(l, 14, "min"))
        r = out["rsi14"]
        out["stochastic_rsi"] = roll(100*divide(r-roll(r, 14, "min"), roll(r, 14, "max")-roll(r, 14, "min")), 3)
    if raw_names & {"macd_hist_pct", "macd_hist_change5"}:
        macd = ema(c, 12)-ema(c, 26)
        out["macd_hist_pct"] = 100*divide(macd-ema(macd, 9), c)
        out["macd_hist_change5"] = out["macd_hist_pct"]-lag(out["macd_hist_pct"], 5)
    tp = (h+l+c)/3
    if "cci20" in raw_names:
        mean = roll(tp, 20)
        mad = nan.copy()
        if n >= 20:
            mad[19:] = np.mean(abs(np.lib.stride_tricks.sliding_window_view(tp, 20)-mean[19:, None]), axis=1)
        out["cci20"] = divide(tp-mean, .015*mad)
    for k in (1, 5, 21, 63):
        out[f"return{k}_pct"] = 100*(divide(c, lag(c, k))-1)
    out["excess21_pct"] = out["return21_pct"]-100*(divide(q, lag(q, 21))-1)
    relative = divide(c, q)
    out["rs_line_high63_pct"] = 100*(divide(relative, roll(relative, 63, "max"))-1)
    out["outperform_days20"] = roll(np.where(np.isfinite(out["excess21_pct"]), (out["excess21_pct"] > 0).astype(float), np.nan), 20, "sum")
    out["up_days20"] = roll(np.where(np.isfinite(change), (change > 0).astype(float), np.nan), 20, "sum")
    lr, qr = np.log(divide(c, pc)), np.log(divide(q, lag(q)))
    out["beta60"] = divide(roll(lr*qr, 60)-roll(lr, 60)*roll(qr, 60), roll(qr, 60, "std")**2)
    out["close_position"] = divide(c-l, h-l)
    if "signed_streak" in raw_names:
        streak = np.zeros(n)
        for i in range(1, n):
            s = np.sign(change[i])
            streak[i] = streak[i-1]+s if np.sign(streak[i-1]) == s else s
        out["signed_streak"] = streak
    out["sma5_distance_atr"] = divide(c-roll(c, 5), atr14)
    ma20, sd20 = roll(c, 20), roll(c, 20, "std")
    out["bollinger_percent_b"] = divide(c-ma20+2*sd20, 4*sd20)
    out["adr20_pct"] = adr*100
    out["range_adr"], out["range3_adr"] = divide(divide(h, l)-1, adr), divide(roll(divide(h, l)-1, 3), adr)
    if "bollinger_width_percentile252" in raw_names:
        out["bollinger_width_percentile252"] = own_percentile(divide(4*sd20, ma20), relative_ties=1e-12 if version == 'v1.1' else 0)
    if "ttm_squeeze_days" in raw_names:
        squeeze = (2*sd20 < 1.5*atr20) & np.isfinite(sd20+atr20)
        out["ttm_squeeze_days"] = np.zeros(n)
        for i in range(n):
            if squeeze[i]:
                out["ttm_squeeze_days"][i] = (out["ttm_squeeze_days"][i-1] if i else 0)+1
        out["ttm_squeeze_days"] = np.where(np.isfinite(sd20+atr20), out["ttm_squeeze_days"], np.nan)
    hi20, lo20 = roll(h, 20, "max"), roll(l, 20, "min")
    out["donchian20_position"] = divide(c-lo20, hi20-lo20)
    for name, condition, valid in (
            ("breakout55", c > roll(ph, 55, "max"), roll(ph, 55, "max")),
            ("inside_day", (h <= ph) & (l >= pl), ph+pl),
            ("nr7", h-l <= roll(h-l, 7, "min"), roll(h-l, 7, "min")),
            ("outside_day", (h > ph) & (l < pl), ph+pl)):
        out[name] = np.where(np.isfinite(valid), condition.astype(float), np.nan)
    out["dollar_volume20"] = roll(amount, 20)
    out["relative_volume"], out["relative_volume3"] = divide(v, roll(v, 20)), divide(roll(v, 3), roll(v, 20))
    if "obv_high20_distance" in raw_names:
        obv = np.cumsum(np.nan_to_num(np.sign(change)*v))
        out["obv_high20_distance"] = divide(obv-roll(obv, 20, "max"), roll(v, 20, "sum"))
    if "cmf20" in raw_names:
        multiplier = np.where(h == l, 0., divide(2*c-h-l, h-l))
        out["cmf20"] = divide(roll(multiplier*v, 20, "sum"), roll(v, 20, "sum"))
    if "mfi14" in raw_names:
        flow = tp*v
        flow_valid = np.isfinite(tp+lag(tp)+v)
        pos = roll(np.where(flow_valid, np.where(tp > lag(tp), flow, 0), np.nan), 14, "sum")
        neg = roll(np.where(flow_valid, np.where(tp < lag(tp), flow, 0), np.nan), 14, "sum")
        out["mfi14"] = 100*divide(pos, pos+neg)
    out["up_down_volume50"] = divide(roll(np.where(change > 0, v, 0), 50, "sum"), roll(np.where(change < 0, v, 0), 50, "sum"))
    if "pvi_sma255_distance_pct" in raw_names:
        pvi = np.cumprod(1+np.where(v > lag(v), np.nan_to_num(divide(c, pc)-1), 0))*1000
        pvi = np.where(np.isfinite(c), pvi, np.nan)
        out["pvi_sma255_distance_pct"] = 100*(divide(pvi, roll(pvi, 255))-1)
    gap = divide(o, pc)-1
    big = age(gap >= .10) if raw_names & {"large_gap_days", "avwap_gap_distance_adr"} else nan
    anchors = {}
    for key, values, window, high in (("high252", h, 252, True), ("low252", l, 252, False),
                                      ("high50", h, 50, True), ("low50", l, 50, False)):
        if (f"avwap_{key}_distance_adr" in raw_names or
                (key == "high252" and raw_names & STRUCTURE_COLUMNS)):
            anchors[key] = _rolling_anchor(values, window, high)
    if "avwap_gap_distance_adr" in raw_names:
        anchors["gap"] = np.where(np.isfinite(big), np.arange(n)-np.nan_to_num(big), -1).astype(int)
    if raw_names & {"avwap_earnings_distance_adr", "earnings_gap_pct"}:
        earn = extra("earn_index")
        anchors["earnings"] = np.where(np.isfinite(earn) & (earn >= 0) & (earn <= np.arange(n)), earn, -1).astype(int)
    avwaps = {key: a for key, a in anchors.items() if f"avwap_{key}_distance_adr" in raw_names}
    if avwaps:
        pv, vv = np.r_[0., np.cumsum(np.nan_to_num(tp*v))], np.r_[0., np.cumsum(np.nan_to_num(v))]
        for key, anchor in avwaps.items():
            start = np.maximum(anchor, 0)
            value = divide(pv[1:]-pv[start], vv[1:]-vv[start])
            out[f"avwap_{key}_distance_adr"] = np.where(anchor >= 0, divide(divide(c, value)-1, adr), np.nan)
    if raw_names & {"volume_profile_poc_distance_adr", "volume_profile_value_position"}:
        out["volume_profile_poc_distance_adr"], out["volume_profile_value_position"] = _volume_profile(h, l, c, v, adr, stable_ties=version == 'v1.1')
    if raw_names & {"high252_distance_pct", "high50_distance_pct", "low252_distance_pct"}:
        out.update(price_extremes(c, h, l))
    for k in (252, 50):
        prev = roll(ph, k, "max")
        out[f"new_high{k}"] = np.where(np.isfinite(prev), (c >= prev).astype(float), np.nan)
    out["over_previous_high_adr"], out["gap_adr"] = divide(divide(c, ph)-1, adr), divide(gap, lag(adr))
    out["large_gap_days"] = big
    if raw_names & STRUCTURE_COLUMNS:
        for name in ("unfilled_gap_above_distance_adr", "rising_swing_lows", "base_length", "base_depth_pct", "darvas_breakout", "ema21_retest_count"):
            out[name] = nan.copy()
        gaps, lows, box = [], [], np.nan
        count, armed, started = 0, False, False
        for t in range(n):
            if not np.isfinite(c[t]+h[t]+l[t]):
                continue
            gaps = [(a, upper) for a, upper in gaps if t-a < 252 and h[t] < upper]
            if t and h[t] < l[t-1]:
                gaps.append((t, l[t-1]))
            above = [(a, upper) for a, upper in gaps if upper > c[t]]
            if above:
                out["unfilled_gap_above_distance_adr"][t] = divide(above[-1][1]/c[t]-1, adr[t])
            p = t-2
            if p >= 2 and l[p] < min(l[p-2:p]) and l[p] < min(l[p+1:p+3]):
                lows.append(l[p])
            rising = 0
            for j in range(len(lows)-1, max(0, len(lows)-3), -1):
                if lows[j] > lows[j-1]:
                    rising += 1
                else:
                    break
            out["rising_swing_lows"][t] = rising
            a = anchors["high252"][t]
            if a >= 0:
                out["base_length"][t] = t-a
                out["base_depth_pct"][t] = 100*(1-np.nanmin(l[a:t+1])/h[a])
            p = t-3
            if p >= 19 and np.isfinite(h[p-19:t+1]).all() and h[p] >= max(h[p-19:p+1]) and np.all(h[p+1:t+1] < h[p]):
                box = h[p]
            out["darvas_breakout"][t] = float(c[t] > box) if np.isfinite(box) else np.nan
            if t and c[t] > e50[t] and c[t-1] <= e50[t-1]:
                count, armed, started = 0, False, True
            if started:
                if armed and l[t] <= e21[t]:
                    count += 1
                    armed = False
                if c[t] > e21[t]*(1+adr[t]):
                    armed = True
                out["ema21_retest_count"][t] = count
    if "vcp_contractions" in raw_names:
        ranges = []
        for window, shift in ((5, 0), (5, 5), (10, 10), (20, 20)):
            high, low = roll(h, window, "max"), roll(l, window, "min")
            value = divide(high, low)-1
            ranges.append(lag(value, shift) if shift else value)
        out["vcp_contractions"] = np.where(np.isfinite(sum(ranges)), sum((a < b).astype(float) for a, b in zip(ranges, ranges[1:])), np.nan)
    out["high20_days"] = age(h >= roll(ph, 20, "max"))
    out["pullback_depth_adr"] = divide(divide(hi20, c)-1, adr)
    if raw_names & CANDLE_COLUMNS:
        body, span = abs(c-o), h-l
        upper, lower = h-np.maximum(o, c), np.minimum(o, c)-l
        avg, rng = roll(lag(body), 10), roll(lag(span), 10)
        flags = dict(bullish_engulfing=(c > o) & (pc < lag(o)) & (o <= pc) & (c >= lag(o)),
                     pin_bar=pin_bar(o, h, l, c),
                     upper_pin_bar=(span > 0) & (upper >= 2*body) & (upper >= .6*span) & (c <= (h+l)/2),
                     doji=body <= .1*rng,
                     bullish_marubozu=(c > o) & (body > avg) & (upper <= .1*rng) & (lower <= .1*rng),
                     morning_star=(lag(c, 2) < lag(o, 2)) & (lag(body) < lag(avg)) & (lag(o) < lag(c, 2)) & (c > o) & (c > (lag(o, 2)+lag(c, 2))/2))
        for name, flag in flags.items():
            valid = np.isfinite(rng) if name in ("doji", "bullish_marubozu", "morning_star") else np.isfinite(pc) if name == "bullish_engulfing" else np.isfinite(span)
            out[name] = np.where(valid, flag.astype(float), np.nan)
    if raw_names & DAILY_CHAN_COLUMNS:
        out["chan_bottom_fractal"], out["chan_buy2"], out["chan_buy3"], pivot = _chan(h, l)
        out["chan_pivot_distance_adr"] = divide(divide(c, pivot)-1, adr)
    if raw_names & SMC_COLUMNS:
        out.update(_smc(o, h, l, c, adr))
    if raw_names & CHIP_COLUMNS:
        out.update(_chips(h, l, c, v, stable_ties=version == 'v1.1'))
    if raw_names & WEEKLY_COLUMNS:
        days = arrays.get("days", extras.get("days"))
        calendar = calendar_ctx if calendar_ctx is not None else prepare_calendar(days)
        if calendar is not None and calendar.length != n:
            raise ValueError("calendar and price lengths differ")
        out.update(_weekly(o, h, l, c, calendar, raw_names & WEEKLY_COLUMNS))
    for key in ("h4_momentum", "h4_stack", "h4_coil", "h4_history"):
        out[key] = extra(key)
    if raw_names & EXTRA_COLUMNS:
        iv, hv, ov = extra("iv"), extra("hv"), extra("option_volume")
        out["iv"], out["iv_minus_hv"] = iv, iv-hv
        if "iv_percentile252" in raw_names:
            out["iv_percentile252"] = own_percentile(iv)
        out["option_relative_volume20"] = divide(ov, roll(ov, 20))
        out["put_call_volume_ratio"] = divide(extra("put_volume"), extra("call_volume"))
        out["put_call_oi_ratio"] = divide(extra("put_open_interest"), extra("call_open_interest"))
        oi = extra("option_open_interest")
        out["option_oi_change5_pct"] = 100*(divide(oi, lag(oi, 5))-1)
        out["earnings_days"], out["earnings_gap_pct"] = extra("earn_days"), nan.copy()
        for t, a in enumerate(anchors.get("earnings", ())):
            if a >= 0:
                out["earnings_gap_pct"][t] = gap[a]*100
        out["potent_days20"] = roll(extra("pot"), 20, "sum")
    out["price"] = c.copy()
    if version == "v1.1":
        out = {LEGACY_ALIASES.get(name, name): value for name, value in out.items()}
        if legacy_requested:
            out.update(_legacy_columns(arrays, benchmark, extras, legacy_requested))
    return {name: np.where(np.isfinite(c) & np.isfinite(out[name]), out[name], np.nan) for name in names}


def cross_section(close, high, low, rows=None, *, pool_mask=None, block_size=128,
                  version="v1.1", scope_mask=None, names=None):
    """One evening: market x trailing sessions (at least 253 for RS/template).

    Only requested market row indices are emitted. Correlations use pairwise
    common valid observations, in <=block_size by market temporary blocks.
    ``pool_mask`` requests the separate own-scan peer count (outside SPEC).
    """
    close, high, low = (np.asarray(x, float) for x in (close, high, low))
    if close.ndim != 2 or high.shape != close.shape or low.shape != close.shape:
        raise ValueError("close/high/low must be aligned market x session matrices")
    m, t = close.shape
    rows = np.arange(m) if rows is None else np.asarray(rows, int)
    if version not in ("v1", "v1.1"):
        raise ValueError("unknown indicator version: " + version)
    legacy = tuple(s["name"] for s in LEGACY_SPEC if s["layer"] == "cross_section") if version == "v1.1" else ()
    known = (*V1_CROSS_SECTION_NAMES, *legacy)
    if pool_mask is not None:
        pool_mask = np.asarray(pool_mask)
        if pool_mask.shape != (m,):
            raise ValueError("pool mask must have one item per market stock")
        known = (*known, "theme_peers_pool")
    names = known if names is None else tuple(names)
    if not set(names) <= set(known):
        raise ValueError("requested columns must be cross-sectional indicators")
    requested = set(names)
    out = {name: np.full(len(rows), np.nan) for name in names}
    if requested.intersection(legacy):
        legacy_values = legacy_cross_section(close, rows, scope_mask=scope_mask, block_size=block_size)
        out.update({name: legacy_values[name] for name in requested.intersection(legacy)})
    if not t:
        return out
    now = close[:, -1]
    rs = np.zeros(m)
    if t >= 253 and requested & {"ibd_rs_percentile", "minervini_score"}:
        for k, weight in ((63, .4), (126, .2), (189, .2), (252, .2)):
            rs += weight*(divide(now, close[:, -1-k])-1)
        pct = midrank(rs)
        if "ibd_rs_percentile" in requested:
            out["ibd_rs_percentile"] = pct[rows]
        if "minervini_score" in requested:
            ma50, ma150, ma200 = (np.mean(close[:, -k:], axis=1) for k in (50, 150, 200))
            old200 = np.mean(close[:, -220:-20], axis=1)
            floor, cap = np.min(low[:, -252:], axis=1), np.max(high[:, -252:], axis=1)
            conditions = (now > ma50, now > ma150, now > ma200, (ma50 > ma150) & (ma150 > ma200),
                          ma200 > old200, now >= 1.3*floor, now >= .75*cap, pct >= 70)
            score = sum(x.astype(float) for x in conditions)
            out["minervini_score"] = np.where(np.isfinite(ma200+old200+floor+cap+pct), score, np.nan)[rows]
    if t < 61 or not requested.intersection(THEME_COLUMNS):
        return out
    returns = np.log(divide(close[:, -60:], close[:, -61:-1]))
    finite = np.isfinite(returns)
    mask = finite.astype(float)
    raw = np.where(finite, returns, 0.)
    squared = raw*raw
    r1, r5, r21 = (100*(divide(now, close[:, -1-k])-1) for k in (1, 5, 21))
    for a in range(0, len(rows), block_size):
        chosen = rows[a:a+block_size]
        common = mask[chosen] @ mask.T
        sx, sy = raw[chosen] @ mask.T, mask[chosen] @ raw.T
        xx, yy = squared[chosen] @ mask.T, mask[chosen] @ squared.T
        xy = raw[chosen] @ raw.T
        covariance = xy-divide(sx*sy, common)
        denominator = np.sqrt(np.maximum(0, xx-divide(sx*sx, common))*np.maximum(0, yy-divide(sy*sy, common)))
        corr = divide(covariance, denominator)
        peers = (corr >= .5) & (common >= 40) & np.isfinite(now)[None, :]
        peers[np.arange(len(chosen)), chosen] = False
        for j, row in enumerate(chosen):
            dest = a+j
            if not np.isfinite(now[row]) or finite[row].sum() < 40:
                continue
            peer = peers[j]
            if "theme_peers" in requested:
                out["theme_peers"][dest] = peer.sum()
            if "theme_moving_peers" in requested:
                out["theme_moving_peers"][dest] = np.sum(peer & (r5 >= 10))
            for name, values in (("theme_peer_return5_pct", r5), ("theme_peer_return1_pct", r1)):
                if name not in requested:
                    continue
                good = peer & np.isfinite(values)
                if good.any():
                    out[name][dest] = values[good].mean()
            if "theme_strength_percentile" in requested and np.isfinite(r21[row]):
                members = np.flatnonzero(peer & np.isfinite(r21))
                out["theme_strength_percentile"][dest] = ((r21[members] < r21[row]).sum()+.5*(r21[members] == r21[row]).sum())/len(members)*100 if len(members) else 50
            if "theme_peers_pool" in requested:
                out["theme_peers_pool"][dest] = np.sum(peer & pool_mask)
    return out


def build_selective_features(panel, benchmark, *, days, stock_names, cross_names, sessions,
                             rows=None, extras=None, block_size=64):
    """Yield one stock history or one selected cross-section at a time.

    Panel arrays are session by stock. A consumer can write each result to its
    chosen storage without materializing a second feature panel in memory.
    """
    calendar = prepare_calendar(days)
    close = panel['c']
    if close.ndim != 2 or close.shape[0] != calendar.length:
        raise ValueError('panel must have a session by stock shape')
    keys = ('o', 'h', 'l', 'c', 'v', 't', 'raw_c')
    if stock_names:
        for j in range(close.shape[1]):
            arrays = {key: panel[key][:, j] for key in keys if key in panel}
            by_stock = {key: values[:, j] for key, values in (extras or {}).items()}
            yield 'stock', j, per_stock(arrays, benchmark, by_stock, names=stock_names, calendar_ctx=calendar)
    if cross_names:
        for d in sessions:
            if not 0 <= d < len(close):
                raise ValueError(f'Cross-section outside calendar: {d}')
            window = slice(max(0, d-252), d+1)
            selected = None if rows is None else rows[d]
            yield 'cross_section', d, cross_section(
                close[window].T, panel['h'][window].T, panel['l'][window].T, rows=selected,
                names=cross_names, block_size=block_size)
