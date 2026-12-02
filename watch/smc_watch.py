#!/usr/bin/env python3
"""Legacy 1m SMC structure marks & tick-density engine (pure math, zero futu import).

Retained as an opt-in unverified 1m factor for watch/market_watch.py and as the
pinned legacy 1m baseline imported by studies/watch_signal/.
"""
from __future__ import annotations

from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from math import exp, isfinite, log, log2
from zoneinfo import ZoneInfo

from pathlib import Path
import sys

_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
from watch.feeds import canonical_code, tencent_symbol

INDEX = {"HK": "HK.800000", "US": "US.SPY", "A": "SH.000300"}
LAST_BARS = {"HK": " 16:00", "A": " 16:00", "US": " 16:01"}
SESSIONS = {"HK": ((570, 720), (780, 960)), "A": ((570, 690), (780, 900)), "US": ((570, 960),)}
SWING_LEFT = 3
VOL_MULT = 1.5
VOL_LOOKBACK = 20
FVG_ATR = 0.25
ATR_LEN = 14
PREMIUM = 0.5
WARMUP_BARS = 25
DEDUP_BARS = 15
GATE_TPB = 2.0
FINE_TPB = 5.0
GRADE_CUTS = (0.40, 0.57, 0.73, 0.86)
HK_TICK_BANDS = (
    (0.25, 0.001), (0.5, 0.005), (10, 0.01), (20, 0.02), (100, 0.05),
    (200, 0.1), (500, 0.2), (1000, 0.5), (2000, 1.0), (5000, 2.0),
)
RANGE_MODEL = (
    ("10:00", 30, 1.0265, 0.6363, 0.2306, -0.4816, 0.4990),
    ("10:30", 60, 1.5006, 0.7525, 0.1455, -0.4669, 0.4913),
    ("11:00", 90, 1.6593, 0.7946, 0.1106, -0.4664, 0.4851),
    ("11:30", 120, 1.6151, 0.7943, 0.1029, -0.4639, 0.4859),
    ("13:30", 150, 1.4673, 0.8298, 0.0737, -0.4609, 0.4995),
    ("14:00", 180, 1.2360, 0.8087, 0.0821, -0.4592, 0.4910),
    ("14:30", 210, 0.9164, 0.7855, 0.0712, -0.4636, 0.4755),
    ("15:00", 240, 0.3957, 0.7525, 0.0384, -0.4683, 0.4787),
)
HKT = timezone(timedelta(hours=8))
ET = ZoneInfo("America/New_York")


def now_hkt() -> datetime:
    return datetime.now(HKT)


def now_in(mkt: str) -> datetime:
    return datetime.now(ET) if mkt == "US" else now_hkt()


def market(code: str) -> str:
    if tencent_symbol(code):
        return "A"
    return "US" if code.strip().upper().startswith("US.") else "HK"


def closed_session(bars, mkt: str = "HK"):
    now = now_in(mkt)
    day = now.strftime("%Y-%m-%d")
    cutoff = min(now.strftime("%Y-%m-%d %H:%M"), day + LAST_BARS[mkt])
    return [b for b in bars if day <= b[0] < cutoff]


def hk_tick(price: float, day: str | None = None) -> float:
    day = day or now_hkt().strftime("%Y-%m-%d")
    if day >= "2026-08-03" and 0.5 < price <= 10:
        return 0.005
    if day >= "2025-08-04":
        if 10 < price <= 20:
            return 0.01
        if 20 < price <= 50:
            return 0.02
    for upper, tick in HK_TICK_BANDS:
        if price <= upper:
            return tick
    return 5.0


def us_tick(price: float, _day: str | None = None) -> float:
    return 0.01 if price >= 1 else 0.0001


def a_tick(_price: float) -> float:
    return 0.01


def ticks_per_bar(bars, tick=hk_tick) -> list[float]:
    out, total = [], 0.0
    for i, b in enumerate(bars):
        if i:
            step = hk_tick(b[4], b[0][:10]) if tick is hk_tick else tick(b[4])
            total += (b[2] - b[3]) / step if step > 0 else 0.0
        out.append(total / max(i, 1))
    return out


def atr20(rows):
    rows = rows[-21:]
    if len(rows) < 21 or any(not isfinite(x) or x <= 0 for r in rows for x in r[2:5]):
        return None
    return sum((max(h, c0) - min(lo, c0)) / c0 for (_, _, _, _, c0, _), (_, _, h, lo, _, _) in zip(rows, rows[1:])) / 20


def daily_context(rows, day: str):
    rows = sorted(r for r in rows if r[0] < day)
    prev = rows[-6:]
    if len(prev) < 6 or any(not isfinite(x) or x <= 0 for r in prev for x in r[1:5]):
        return None
    return {
        "ret5d": prev[-1][4] / prev[-6][4] - 1.0,
        "pdh": prev[-1][2], "pdl": prev[-1][3], "pdo": prev[-1][1],
        "day": prev[-1][0], "atr20": atr20(rows),
    }


def range_left(bars, dctx, tick=None):
    if not bars or not dctx or not dctx.get("pdo"):
        return None
    prev_range = (dctx["pdh"] - dctx["pdl"]) / dctx["pdo"]
    index = {b[0][11:16]: i for i, b in enumerate(bars)}
    done = [m for m in RANGE_MODEL if m[0] in index]
    if not done or prev_range <= 0:
        return None
    cp, minutes, a, b, c, lo, hi = done[-1]
    i = index[cp]
    if ticks_per_bar(bars[:i + 1], tick or hk_tick)[-1] < GATE_TPB:
        return None
    rv = sum(abs(log(bars[k][4] / bars[k - 1][4])) for k in range(1, i + 1))
    if rv <= 0:
        return None
    mid = a + b * log(rv / minutes) + c * log(prev_range)
    return {"cp": cp, "half": exp(mid) * 50.0, "lo": exp(mid + lo) * 50.0, "hi": exp(mid + hi) * 50.0}


def daily_support(m, dctx):
    if not dctx:
        return None
    return (dctx["ret5d"] <= 0 and m["close"] <= dctx["pdh"]) if m["side"] == "BUY" else (dctx["ret5d"] >= 0 and m["close"] >= dctx["pdl"])


def with_daily(ms, dctx):
    return [dict(m, daily=daily_support(m, dctx)) for m in ms]


def signal_grade(side, vol_ratio, index_ret, index_atr, stock_ret, stock_atr):
    if None in (vol_ratio, index_ret, index_atr, stock_ret, stock_atr) or vol_ratio <= 0 or index_atr <= 0 or stock_atr <= 0:
        return None
    sign = 1 if side == "BUY" else -1
    clip = lambda x, lo, hi: max(lo, min(hi, x))
    v = (clip(log2(vol_ratio), -1, 2) + 1) / 3
    m = (clip(sign * index_ret / index_atr, -1, 1) + 1) / 2
    p = (clip(sign * stock_ret / stock_atr, -1, 1) + 1) / 2
    return 1 + bisect_right(GRADE_CUTS, (v + m + p) / 3)


def with_grade(ms, dctx, index_atr):
    stock_atr = dctx.get("atr20") if dctx else None
    return [
        dict(m, grade=signal_grade(
            m["side"], m.get("vol_ratio"),
            None if m.get("hsi_pct") is None else m["hsi_pct"] / 100.0, index_atr,
            None if m.get("stock_pct") is None else m["stock_pct"] / 100.0, stock_atr,
        ))
        for m in ms
    ]


def ema_last(closes, period: int):
    if len(closes) < period:
        return None
    k = 2.0 / (period + 1)
    prev = sum(closes[:period]) / period
    for v in closes[period:]:
        prev = v * k + prev * (1.0 - k)
    return prev


def rsi_last(closes, period: int = 14):
    if len(closes) <= period:
        return None
    avg_g = sum(max(closes[i] - closes[i - 1], 0.0) for i in range(1, period + 1)) / period
    avg_l = sum(max(closes[i - 1] - closes[i], 0.0) for i in range(1, period + 1)) / period
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        avg_g = (avg_g * (period - 1) + max(d, 0.0)) / period
        avg_l = (avg_l * (period - 1) + max(-d, 0.0)) / period
    return 100.0 if avg_l == 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)


def vwap_last(bars):
    pv = sum(((h + l + c) / 3.0) * v for _t, _o, h, l, c, v in bars)
    vol = sum(b[5] for b in bars)
    return pv / vol if vol > 0 else None


def last_swing(highs, lows, left: int = SWING_LEFT):
    sh = sl = None
    for j in range(left, len(highs) - left):
        if highs[j] == max(highs[j - left:j + left + 1]):
            sh = highs[j]
        if lows[j] == min(lows[j - left:j + left + 1]):
            sl = lows[j]
    return sh, sl


def swing_points(highs, lows, left: int = SWING_LEFT):
    s = max(0, len(highs) - 24)
    sh = sl = jh = jl = None
    for j in range(s + left, len(highs) - left):
        if highs[j] == max(highs[j - left:j + left + 1]):
            sh, jh = highs[j], j
        if lows[j] == min(lows[j - left:j + left + 1]):
            sl, jl = lows[j], j
    return sh, jh, sl, jl


def read(bars):
    closes, highs, lows = [b[4] for b in bars], [b[2] for b in bars], [b[3] for b in bars]
    win = bars[-VOL_LOOKBACK - 1:-1]
    avg_v = sum(b[5] for b in win) / len(win) if win else 0.0
    atr_win = bars[-ATR_LEN:]
    hi, lo = max(highs), min(lows)
    sh, sl = last_swing(highs[-24:], lows[-24:])
    return {
        "t": bars[-1][0], "close": closes[-1], "n": len(bars),
        "vwap": vwap_last(bars), "ema9": ema_last(closes, 9), "ema21": ema_last(closes, 21), "rsi": rsi_last(closes),
        "vol_ratio": bars[-1][5] / avg_v if avg_v > 0 else None,
        "atr": sum(b[2] - b[3] for b in atr_win) / len(atr_win),
        "day_hi": hi, "day_lo": lo, "pos": (closes[-1] - lo) / (hi - lo) if hi > lo else 0.5,
        "swing_high": sh, "swing_low": sl,
    }


def structure(bars, d):
    if d["atr"] <= 0:
        return [], []
    highs, lows, close = [b[2] for b in bars], [b[3] for b in bars], d["close"]
    bull, bear = [], []
    sh, sl = d["swing_high"], d["swing_low"]
    if sh is not None and close > sh:
        bull.append("BOS")
    if sl is not None and close < sl:
        bear.append("BOS")
    if len(bars) >= 3:
        if lows[-1] - highs[-3] > FVG_ATR * d["atr"]:
            bull.append("FVG")
        elif lows[-3] - highs[-1] > FVG_ATR * d["atr"]:
            bear.append("FVG")
    if sl is not None and lows[-1] < sl <= close:
        bull.append("SWEEP")
    if sh is not None and highs[-1] > sh >= close:
        bear.append("SWEEP")
    return bull, bear


def turn(bars, arm, prev):
    i = len(bars) - 1
    highs, lows, close = [b[2] for b in bars], [b[3] for b in bars], bars[i][4]
    fired = {}
    for side, a in list(arm.items()):
        if a is None:
            continue
        if (highs[i] > a[0]) if side == "SELL" else (lows[i] < a[0]):
            arm[side] = None
        elif (close < a[1]) if side == "SELL" else (close > a[1]):
            fired[side] = a[0]
            arm[side] = None
    sh, jh, sl, jl = swing_points(highs, lows)
    if sh is not None and highs[i] > sh >= close and jh + 1 <= i - 1 and max(highs[prev.get("BUY") or 0:i]) == sh:
        arm["SELL"] = (highs[i], min(lows[jh + 1:i]))
    if sl is not None and lows[i] < sl <= close and jl + 1 <= i - 1 and min(lows[prev.get("SELL") or 0:i]) == sl:
        arm["BUY"] = (lows[i], max(highs[jl + 1:i]))
    return next(iter(fired.items())) if len(fired) == 1 else None


def _emit_ok(rule: str, i: int, side: str, tier: str, d, last, anchor) -> bool:
    if rule == "episode":
        return not (anchor and anchor[0] == side)
    if rule == "extend2" and anchor and anchor[0] == side:
        moved = (d["close"] - anchor[1]) if side == "BUY" else (anchor[1] - d["close"])
        if d["atr"] > 0 and moved > 2.0 * d["atr"]:
            return False
    return i - last.get((side, tier), -10**9) >= (30 if rule == "repeat30" else DEDUP_BARS)


def marks(bars, rule: str = "repeat15", tick=hk_tick):
    if rule not in ("repeat15", "repeat30", "episode", "extend2"):
        raise ValueError(f"unknown mark rule {rule!r}")
    out, last, anchor, d = [], {}, None, None
    arm, prev = {"SELL": None, "BUY": None}, {}
    tpb = ticks_per_bar(bars, tick)
    for end in range(1, len(bars) + 1):
        i = end - 1
        d = read(bars[:end])
        if i < WARMUP_BARS:
            continue
        fired = turn(bars[:end], arm, prev)
        side = trig = stop = None
        if None not in (d["vwap"], d["ema9"], d["ema21"], d["rsi"]):
            bull, bear = structure(bars[:end], d)
            if d["close"] > d["vwap"] and d["ema9"] > d["ema21"] and d["rsi"] >= 50 and bull:
                side, trig = "BUY", "+".join(bull)
            elif d["close"] < d["vwap"] and d["ema9"] < d["ema21"] and d["rsi"] <= 50 and bear:
                side, trig = "SELL", "+".join(bear)
        if fired and side in (None, fired[0]):
            trig = "TURN+" + trig if side else "TURN"
            side, stop = fired
        if side is None:
            continue
        ok_zone = d["pos"] <= PREMIUM if side == "BUY" else d["pos"] >= 1 - PREMIUM
        vr = d["vol_ratio"]
        tier = "vol" if (vr is not None and vr >= VOL_MULT and ok_zone) else "plain"
        if not _emit_ok(rule, i, side, tier, d, last, anchor):
            continue
        last[(side, tier)] = i
        prev[side] = i
        anchor = (side, d["close"])
        if stop is None:
            stop = d["swing_low"] if side == "BUY" else d["swing_high"]
        out.append({
            "i": i, "t": bars[i][0][11:16], "side": side, "tier": tier,
            "tpb": round(tpb[i], 2), "fine": tpb[i] >= FINE_TPB, "coarse": tpb[i] < GATE_TPB,
            "trigger": trig, "close": d["close"],
            "rsi": round(d["rsi"], 1) if d["rsi"] is not None else None,
            "vwap": round(d["vwap"], 3) if d["vwap"] is not None else None,
            "vol_ratio": round(vr, 2) if vr is not None else None,
            "pos": round(d["pos"], 2), "stop": stop,
        })
    if d is not None and tpb:
        d["tpb"] = tpb[-1]
    return out, d
