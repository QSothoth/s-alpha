"""W41 daily option and spot predicates, causal checkpoint engine and stop accounting."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence
import numpy as np

import w41_data as w

FAMILIES = ('H1', 'H2', 'H3', 'H4', 'H5')
PREFIX = ('BX', 'SX', 'BV', 'BW', 'SW')
SIDES = (1, -1, 1, 1, -1)
HORIZONS = ((1, 2, 3), (1, 2, 3), (3, 4, 5), (2, 3, 4), (2, 3, 4))
MODES = ('E1_OPEN15', 'E1_AM_WINDOW', 'E1_ALLDAY')
STOPS = ('HOLD', 'FIXED_250BP', 'ATR_10')
COOLDOWN_SESSIONS = 5


def clock(minute):
    return f'{minute // 60:02}:{minute % 60:02}:00'


AM = tuple(clock(m) for m in range(585, 691, 15))
CHECKPOINTS = AM + ('11:45:00',) + tuple(clock(m) for m in range(795, 931, 15))

CHECKPOINT_OFFSETS = tuple((t, int(t[:2]) * 60 + int(t[3:5]) - 571 - (60 if t >= '13' else 0))
                           for t in CHECKPOINTS)


def signal_code(family: str, grade: int) -> str:
    if grade not in (1, 2):
        raise ValueError(grade)
    prefix = R2_PREFIX[R2_FAMILIES.index(family)] if family in R2_FAMILIES else PREFIX[FAMILIES.index(family)]
    code = prefix + str(grade)
    assert len(code) == 3 and code[0] in ('B', 'S') and code[1] in ('X', 'V', 'F', 'W') and code[2] in ('1', '2')
    return code


def gt(a, b):
    return a is not None and b is not None and a > b


def ge(a, b):
    return a is not None and b is not None and a >= b


def difference(a, b):
    return a - b if a is not None and b is not None else None


def pack(branch_a, branch_b=False, upgrade_a=False, upgrade_b=False):
    """Two admission clauses and two upgrade clauses, matched to the same spot bits."""
    return int(branch_a) + 2 * int(branch_b) + 4 * int(upgrade_a) + 8 * int(upgrade_b)


def option_masks(row, prev, prev2, features, baseline, rank):
    """All five donated option bundles exclude receiver spot flow, regime and prices."""
    cv, pv = row.get('otm_cv'), row.get('otm_pv')
    sc, sp = row.get('s_otm_cv'), row.get('s_otm_pv')
    flag = row.get('has_1dte')
    skew = difference(row.get('iv_c5'), row.get('iv_p5'))
    change = difference(skew, difference(prev.get('iv_c5'), prev.get('iv_p5')))
    call_growth = gt(row.get('tot_oi_c'), prev.get('tot_oi_c'))
    put_growth = gt(row.get('tot_oi_p'), prev.get('tot_oi_p'))
    cheap = gt(features.get('hv'), features.get('iv'))
    def above(key, index=1):
        band = baseline.get(key)
        return band is not None and gt(row.get(key), band[index])
    near_c = above('s_otm_cv') and gt(cv, 0) and ge(sc, 0.3 * cv)
    near_p = above('s_otm_pv') and gt(row.get('s_otm_pd'), 0)
    call_skew = gt(skew, 0) or ge(change, 1)
    x_call = ((flag == 1 or near_c) and gt(cv, pv) and gt(row.get('otm_cd'), 0)
              and call_skew and (rank is None or rank < .85))
    x_put = (flag == 1 or near_p) and gt(pv, cv) and gt(row.get('otm_pd'), 0)
    c_ratio = x_call and cv >= 1.5 * pv
    p_ratio = x_put and pv >= 1.5 * cv
    vol = flag == 0 and (cheap or ge(.30, rank)) and above('otm_cv') and call_growth and call_skew
    floor = above('otm_pv') and put_growth and ge(change, 0)
    wall = (gt(row.get('tot_oi_c'), prev2.get('tot_oi_c')) and above('otm_cv', 0)
            and ge(0, change) and ge(features.get('iv'), features.get('hv')))
    outflow = put_growth and ge(0, change)
    return (pack(x_call, upgrade_a=c_ratio and cheap, upgrade_b=c_ratio),
            pack(x_put, upgrade_a=p_ratio and put_growth, upgrade_b=p_ratio),
            pack(vol, upgrade_a=vol and cheap and ge(.35, rank)),
            pack(floor, upgrade_a=floor, upgrade_b=floor and cheap),
            pack(wall, outflow, wall, outflow and gt(pv, cv)))


def prior_options(day, i, calendar, hkex, features, *, predicates=option_masks):
    """Project own-security option history to the next exchange session."""
    if i < 3 or calendar[i] != day:
        raise ValueError('Expected signal session and prior exchange history')
    prior = calendar[i-1]
    w.require_available(prior, day + ' 09:30:00', calendar)
    obs = features.get(prior, {})
    iv = obs.get('iv')
    window = [features.get(d, {}).get('iv') for d in calendar[max(0,i-61):i-1]]
    rank = (sum(value <= iv for value in window) / 60
            if iv is not None and len(window) == 60 and None not in window else None)
    return predicates(hkex.get(prior, {}), hkex.get(calendar[i-2], {}),
                        hkex.get(calendar[i-3], {}), obs,
                        w.hkex_baselines(prior, calendar, hkex), rank)


@dataclass(frozen=True, slots=True)
class SpotDay:
    day: str
    prior: str
    close: float
    high: float
    low: float
    atr: float
    high3: float | None
    squeezed: bool
    pullback: bool
    near_high: bool
    main: float | None
    super_flow: float | None
    regime: str
    breadth: float


def prepare_spot(day, calendar, i, daily, atr, features, market):
    prior = calendar[i - 1]
    if day != calendar[i] or not atr or atr <= 0 or prior not in daily:
        return None
    w.require_available(prior, day + ' 09:30:00', calendar)
    prev = daily[prior]
    five = [daily.get(d) for d in calendar[i-5:i]]
    three = five[-3:]
    high3 = max(b.high for b in three) if None not in three else None
    squeezed = high3 is not None and sum(b.high - b.low for b in three) / 3 < atr
    pullback = near_high = False
    if len(five) == 5 and None not in five:
        pullback = max(b.high for b in five) - prev.close >= atr and prev.close - five[-2].close >= -2.5 * atr
        near_high = prev.close >= max(b.close for b in five) - .5 * atr
    return SpotDay(day, prior, prev.close, prev.high, prev.low, atr, high3, squeezed,
                   pullback, near_high, features.get('main_in_flow'), features.get('super_in_flow'),
                   market.label, market.breadth)


def spot_masks(spot, bar, opening_high, opening_low, vwap, cum_volume, calendar):
    if bar.ts[:10] != spot.day:
        raise ValueError('Wrong signal session')
    w.require_available(spot.prior, bar.ts, calendar)
    close = bar.close
    buy = close > opening_high and close > vwap
    sell = close < opening_low and close < vwap
    pos, neg = gt(spot.main, 0), gt(0, spot.main)
    bx = buy and spot.regime != 'DOWN' and cum_volume > 0 and bar.volume > 0
    sx = sell and (spot.regime != 'UP' or spot.breadth <= .55) and (close < spot.close or close < vwap)
    squeeze_break = spot.squeezed and gt(close, spot.high3)
    bv = (buy and spot.regime in ('UP', 'RANGE') and spot.breadth >= .45
          and (close > spot.high or squeeze_break))
    bw = buy and spot.pullback and spot.regime != 'DOWN' and close > spot.close
    breakdown = sell and (close < spot.low or (close < spot.close and close < vwap))
    a = breakdown and spot.near_high
    b = breakdown and (spot.regime == 'DOWN' or spot.breadth <= .45) and neg and gt(0, spot.super_flow)
    return (pack(bx, upgrade_a=bx, upgrade_b=bx and pos),
            pack(sx, upgrade_a=sx, upgrade_b=sx and neg),
            pack(bv, upgrade_a=bv and (pos or squeeze_break)),
            pack(bw, upgrade_a=bw and pos and ge(spot.super_flow, 0), upgrade_b=bw and pos),
            pack(a, b, a and neg, b and spot.regime == 'DOWN'))


def grades(spot, options, ablate_options=False):
    """Works on scalar or array masks. Ablation retains all spot clauses, fixes grade 1."""
    match = spot & (3 if ablate_options else options)
    return ((match & 3) != 0) * (1 + ((match & 28) != 0))


def checkpoint_arrays(spot, stamps, ohlcv, calendar):
    """One exchange day of continuous minutes. Only prefix aggregates enter a vote."""
    if not len(stamps):
        return
    volume = np.cumsum(ohlcv[:, 4])
    value = np.cumsum((ohlcv[:, 1] + ohlcv[:, 2] + ohlcv[:, 3]) / 3 * ohlcv[:, 4])
    ranges = {width: (ohlcv[:width, 1].max(), ohlcv[:width, 2].min())
              for width in (5, 10) if len(stamps) >= width}
    for t, pos in CHECKPOINT_OFFSETS:
        if pos >= len(stamps):
            break
        if stamps[pos] != spot.day + ' ' + t or not volume[pos] > 0:
            continue
        bar = w.Bar(stamps[pos], *ohlcv[pos])
        vwap = value[pos] / volume[pos]
        for width, bounds in ranges.items():
            if width == 5 and t != AM[0]:
                continue
            modes = (0,) if width == 5 else ((1, 2) if t in AM else (2,))
            yield modes, bar, spot_masks(spot, bar, *bounds, vwap, volume[pos], calendar)


def checkpoints(spot, bars: Sequence[w.Bar], calendar):
    continuous = [b for b in bars if b.ts[:10] == spot.day and w.session(b.ts) in ('am', 'pm')]
    prices = np.array([(b.open, b.high, b.low, b.close, b.volume) for b in continuous])
    yield from checkpoint_arrays(spot, [b.ts for b in continuous], prices, calendar)


def cooldown_allowed(session_index, last_session, new_grade, last_grade):
    return (session_index - last_session > COOLDOWN_SESSIONS) | (new_grade > last_grade)


def stop_paths(entry, side, atr, prices, start, ends, closes, exit_iv, initial_iv, *, round_two=False):
    """Compact labels [stop, horizon, (net bp, executable MFE/ATR, EOD delta IV)].
    Arrays follow the exchange minute clock. NaNs denote a missing minute. An overnight
    gap executes at the actual next continuous open. A stop bar contributes its open.
    """
    opens, highs, lows = (a[start:ends[-1]] for a in prices)
    favorable = highs if side == 1 else lows
    adverse = lows if side == 1 else highs
    mfe = np.maximum.accumulate(np.maximum(side * (favorable - entry), 0))
    loss = np.maximum.accumulate(np.maximum(side * (entry - adverse), 0))
    gaps = np.flatnonzero(~np.isfinite(opens))
    complete = int(gaps[0]) if gaps.size else len(opens)
    stop_prices = (None, entry * (1 - side * .025), entry - side * atr)
    if round_two:
        stop_prices += (entry - side * 1.2 * atr,)
    result = np.full((len(stop_prices), 5, 4 if round_two else 3), np.nan)
    for stop, stop_price in enumerate(stop_prices):
        if stop_price is None:
            hit = complete
        else:
            # Compare price levels directly, including touches at the quoted stop.
            boundary = side * (entry - stop_price)
            hit = int(loss[:complete].searchsorted(boundary))
        if hit < complete:
            hit_iv = exit_iv[int(np.searchsorted(ends, start + hit, side='right'))]
        for h, end in enumerate(ends):
            n = end - start
            if stop and hit < min(complete, n):
                price = opens[hit] if side * (opens[hit] - stop_price) <= 0 else stop_price
                peak = max(mfe[hit-1] if hit else 0, side * (opens[hit] - entry), 0)
                iv = hit_iv
            else:
                price = closes[h] if not stop or n <= complete else np.nan
                peak = mfe[n-1] if n <= complete else np.nan
                iv = exit_iv[h] if np.isfinite(price) else np.nan
            if round_two:
                result[stop, h, 3] = 100 * peak / entry
            result[stop, h, :3] = (side * (price / entry - 1) * 10000 - w.HK_COST_BP,
                               peak / atr, iv - initial_iv)
    return result


@dataclass
class CheckpointPanel:
    masks: np.ndarray
    clocks: np.ndarray
    events: np.ndarray
    options: np.ndarray


def replay(p, mode, families, *, permutations=None, ablated=(), merged=(), sides=SIDES, priority=range(5)):
    """Batch of portfolios. One winner per stock/day, cooldown starts even on a failed fill."""
    days, stocks = p.options.shape[:2]
    batch = 1 if permutations is None else len(permutations)
    shape = (batch, stocks)
    last = np.full((2, *shape), -100, dtype=np.int16)
    previous_grade = np.zeros_like(last)
    for d in range(days):
        donors = p.options[d][None] if permutations is None else p.options[d][permutations[:, d]]
        best = np.full(shape, 999, dtype=np.int16)
        event = np.zeros(shape, dtype=np.int32)
        family = np.full(shape, -1, dtype=np.int8)
        grade = np.zeros(shape, dtype=np.int8)
        raw_grade = np.zeros_like(grade)
        for f in families:
            direction = int(sides[f] < 0)
            for slot in range(p.masks.shape[-1]):
                spot = p.masks[mode, d, :, f, slot]
                if not spot.any():
                    continue
                raw = grades(spot, donors[:, :, f], f in ablated)
                g = np.minimum(raw, 1) if f in merged else raw
                allowed = (g > 0) & cooldown_allowed(d, last[direction], g, previous_grade[direction])
                # Cast before multiplying minutes, otherwise uint8 priority wraps.
                score = p.clocks[mode, d, :, f, slot].astype(np.int16) * 16 + (2 - g) * 5 + priority[f]
                take = allowed & (score < best)
                np.copyto(best, score, where=take, casting='unsafe')
                np.copyto(event, p.events[mode, d, :, f, slot], where=take)
                np.copyto(family, f, where=take)
                np.copyto(grade, g, where=take, casting='unsafe')
                np.copyto(raw_grade, raw, where=take, casting='unsafe')
        for f in families:
            choose = family == f
            direction = int(sides[f] < 0)
            np.copyto(last[direction], d, where=choose)
            np.copyto(previous_grade[direction], grade, where=choose)
        yield event, family, grade, raw_grade


R2_FAMILIES = tuple('R2-H' + str(i) for i in range(1, 6))
R2_PREFIX = ('BV', 'BF', 'BX', 'SX', 'SW')
R2_SIDES = (1, 1, 1, -1, -1)
R2_PRIORITY = (2, 3, 4, 0, 1)
R2_HORIZONS = ((3, 4, 5), (3, 4, 5), (2, 3), (2, 3), (2, 3, 4))
R2_MODES = ('C_SPLIT_1030_1430', 'C_ALL_0945', 'C_ALL_1030', 'C_ALL_1430')
R2_STOPS = STOPS + ('ATR_12',)
R2_TIMES = ('09:45:00', '10:30:00', '14:30:00')


def r2_options(row, prev, prev2, features, baseline, rank):
    cv, pv = row.get('otm_cv'), row.get('otm_pv')
    iv, hv = features.get('iv'), features.get('hv')
    cheap, premium = gt(hv, iv), ge(iv, hv)
    skew = difference(row.get('iv_c5'), row.get('iv_p5'))
    ds = difference(skew, difference(prev.get('iv_c5'), prev.get('iv_p5')))
    oi, prior_oi = row.get('tot_oi_c'), prev.get('tot_oi_c')
    c2 = gt(oi, prev2.get('tot_oi_c'))
    def above(key, index):
        band = baseline.get(key)
        return band is not None and gt(row.get(key), band[index])
    c50, c75 = above('otm_cv', 0), above('otm_cv', 1)
    bv = cheap and ge(.35, rank) and gt(oi, prior_oi) and c50 and (ge(skew, 0) or ge(ds, 1))
    bf = c2 and c50 and (cheap or ge(.45, rank)) and ge(ds, 0)
    call, put = row.get('dte1_cv'), row.get('dte1_pv')
    expiry = row.get('has_1dte') == 1
    bx = expiry and gt(call, 50) and gt(call, put) and gt(row.get('otm_cd'), 0) and (gt(skew, 0) or cheap)
    double = bx and call >= 2 * max(1., put)
    sx = expiry and c75 and gt(cv, pv) and premium and ge(0, ds)
    a = (gt(prior_oi, 0) and gt(-.01 * prior_oi, difference(oi, prior_oi))
         and gt(row.get('tot_oi_p'), prev.get('tot_oi_p')) and above('otm_pv', 0))
    b = c2 and c75 and pv is not None and ge(cv, 1.3 * pv) and premium and ge(0, ds)
    return (pack(bv, upgrade_a=bv and ge(.2, rank), upgrade_b=bv and c75),
            pack(bf, upgrade_a=bf and cheap and (c75 or ge(ds, 1))),
            pack(bx, upgrade_a=double and cheap, upgrade_b=double),
            pack(sx, upgrade_a=sx and cv >= 1.5 * pv),
            pack(a, b, a and above('otm_pv', 1), a) + 16 * int(a and b))


@dataclass(frozen=True, slots=True)
class R2Spot:
    day: str
    prior: str
    close: float
    above_ma: bool
    pullback: bool
    near_high: bool
    rally: bool
    main: float | None
    super_flow: float | None
    regime: str
    breadth: float


def r2_prepare_spot(day, calendar, i, daily, atr, features, market):
    prior = calendar[i-1]
    if day != calendar[i] or prior not in daily or not atr or atr <= 0:
        return None
    w.require_available(prior, day + ' 09:30:00', calendar)
    close = daily[prior].close
    history = [daily.get(d) for d in calendar[max(0, i-20):i]]
    above = len(history) == 20 and None not in history and close > sum(b.close for b in history)/20
    five = history[-5:]
    pullback = near = rally = False
    if len(five) == 5 and None not in five:
        pullback = max(b.high for b in five) - close >= .6 * atr
        near = close >= max(b.close for b in five) - .4 * atr
        rally = close - min(b.low for b in five) >= 1.5 * atr
    return R2Spot(day, prior, close, above, pullback, near, rally, features.get('main_in_flow'),
                  features.get('super_in_flow'), market.label, market.breadth)


def r2_spot_masks(spot, bar, vwap, calendar):
    if bar.ts[:10] != spot.day:
        raise ValueError('Wrong signal session')
    w.require_available(spot.prior, bar.ts, calendar)
    px, prev = bar.close, spot.close
    pos, neg = gt(spot.main, 0), gt(0, spot.main)
    trend = spot.above_ma and spot.regime != 'DOWN' and px > vwap
    bv = trend and prev < px <= prev * 1.03
    bf = trend and spot.pullback and pos and gt(spot.super_flow, 0) and px <= prev * 1.025
    bx = bv and spot.breadth >= .50
    sx = spot.near_high and px < vwap
    weak = px < vwap and px < prev
    a = weak and spot.rally
    b = weak and spot.near_high and spot.above_ma and (spot.regime != 'UP' or neg)
    return (pack(bv, upgrade_a=bv, upgrade_b=bv and pos), pack(bf, upgrade_a=bf),
            pack(bx, upgrade_a=bx, upgrade_b=bx and pos), pack(sx, upgrade_a=sx and (px < prev or neg)),
            pack(a, b, a, a and neg) + 16 * int(a and b))


def r2_checkpoint_arrays(spot, stamps, ohlcv, calendar):
    volume = np.cumsum(ohlcv[:, 4])
    value = np.cumsum((ohlcv[:, 1] + ohlcv[:, 2] + ohlcv[:, 3]) / 3 * ohlcv[:, 4])
    for mode, (t, pos) in enumerate(zip(R2_TIMES, (14, 59, 239)), 1):
        if pos >= len(stamps) or stamps[pos] != spot.day + ' ' + t or not volume[pos] > 0:
            continue
        bar = w.Bar(stamps[pos], *ohlcv[pos])
        votes = r2_spot_masks(spot, bar, value[pos]/volume[pos], calendar)
        yield (mode,), bar, votes
        if mode == 2:
            yield (0,), bar, (*votes[:3], 0, 0)
        if mode == 3:
            yield (0,), bar, (0, 0, 0, *votes[3:])
