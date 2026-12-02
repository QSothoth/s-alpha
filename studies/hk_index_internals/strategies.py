"""Pre-registered 40 white-box Market Internals strategies (Families F1-F9).

All strategy functions are strictly causal: for any single-day slice of length m,
signal[t] depends ONLY on bars 0..t and T-1 daily/option metadata.
Verified by prefix-truncation and future open/close perturbation unit tests.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import numpy as np


@dataclass(frozen=True)
class StrategySpec:
    name: str
    family: str
    side: int  # +1 LONG, -1 SHORT
    description_cn: str
    fn: Callable[[dict[str, np.ndarray], str], np.ndarray]


def _rolling_max(arr: np.ndarray, window: int) -> np.ndarray:
    """Exact causal rolling max over [max(0, i-window+1)..i]."""
    m = len(arr)
    out = np.full(m, np.nan, dtype=np.float64)
    for i in range(m):
        lo = max(0, i - window + 1)
        sl = arr[lo : i + 1]
        ok = sl[np.isfinite(sl)]
        if len(ok):
            out[i] = float(np.max(ok))
    return out


def _rolling_min(arr: np.ndarray, window: int) -> np.ndarray:
    """Exact causal rolling min over [max(0, i-window+1)..i]."""
    m = len(arr)
    out = np.full(m, np.nan, dtype=np.float64)
    for i in range(m):
        lo = max(0, i - window + 1)
        sl = arr[lo : i + 1]
        ok = sl[np.isfinite(sl)]
        if len(ok):
            out[i] = float(np.min(ok))
    return out


def _rolling_any(cond: np.ndarray, window: int) -> np.ndarray:
    """True at i if cond was True at any j in [max(0, i-window+1)..i]."""
    cs = np.cumsum(cond.astype(np.int32))
    out = cs.copy()
    if len(cond) > window:
        out[window:] = cs[window:] - cs[:-window]
    return out > 0


def _shift(arr: np.ndarray, k: int) -> np.ndarray:
    out = np.full(len(arr), np.nan, dtype=np.float64)
    if k < len(arr):
        out[k:] = arr[:-k]
    return out


def _base_window(d: dict[str, np.ndarray], start_hhmm: int = 935, end_hhmm: int = 1525) -> np.ndarray:
    hhmm = d["hhmm"]
    # Half-day cutoff: if day ends at <= 1205, stop triggers at 1130
    # Note: to stay strictly causal on prefix slices, check hhmm only (not day length!)
    return (hhmm >= start_hhmm) & (hhmm <= end_hhmm)


def _ret5_up(d: dict[str, np.ndarray], target: str) -> np.ndarray:
    cl = d[f"{target}_close"]
    c5 = _shift(cl, 5)
    c1 = _shift(cl, 1)
    return np.isfinite(cl) & np.isfinite(c5) & np.isfinite(c1) & (cl > c5) & (cl > c1)


def _ret5_dn(d: dict[str, np.ndarray], target: str) -> np.ndarray:
    cl = d[f"{target}_close"]
    c5 = _shift(cl, 5)
    c1 = _shift(cl, 1)
    return np.isfinite(cl) & np.isfinite(c5) & np.isfinite(c1) & (cl < c5) & (cl < c1)


def _idx_open_ret(d: dict[str, np.ndarray], target: str) -> np.ndarray:
    cl = d[f"{target}_close"]
    do = d[f"{target}_day_open"]
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(np.isfinite(cl) & np.isfinite(do) & (do > 0), cl / do - 1.0, np.nan)


# --- F1: Classic TRIN (Arms Index, cumulative dollar-vol & share-vol) ---

def _f1a_trin_dvol_panic_long_raw(d, target):
    t = d["trin_dvol"]
    return _base_window(d, 945, 1515) & np.isfinite(t) & (t >= 2.0)


def _f1b_trin_dvol_panic_long_confirm(d, target):
    t = d["trin_dvol"]
    hit = np.isfinite(t) & (t >= 2.0)
    return _base_window(d, 945, 1515) & _rolling_any(hit, 15) & _ret5_up(d, target)


def _f1c_trin_vol_panic_long_confirm(d, target):
    t = d["trin_vol"]
    hit = np.isfinite(t) & (t >= 2.0)
    return _base_window(d, 945, 1515) & _rolling_any(hit, 15) & _ret5_up(d, target)


def _f1d_trin_dvol_euphoria_short_raw(d, target):
    t = d["trin_dvol"]
    return _base_window(d, 945, 1515) & np.isfinite(t) & (t <= 0.50)


def _f1e_trin_dvol_euphoria_short_confirm(d, target):
    t = d["trin_dvol"]
    hit = np.isfinite(t) & (t <= 0.50)
    return _base_window(d, 945, 1515) & _rolling_any(hit, 15) & _ret5_dn(d, target)


def _f1f_trin_vol_euphoria_short_confirm(d, target):
    t = d["trin_vol"]
    hit = np.isfinite(t) & (t <= 0.50)
    return _base_window(d, 945, 1515) & _rolling_any(hit, 15) & _ret5_dn(d, target)


def _f1g_trin_am_thrust_long(d, target):
    t = d["trin_dvol"]
    v = d["vold"]
    return _base_window(d, 945, 1130) & np.isfinite(t) & np.isfinite(v) & (t <= 0.55) & (v >= 2.5)


def _f1h_trin_am_breakdown_short(d, target):
    t = d["trin_dvol"]
    v = d["vold"]
    return _base_window(d, 945, 1130) & np.isfinite(t) & np.isfinite(v) & (t >= 2.0) & (v <= 0.40)


# --- F2: Rolling Incremental TRIN (15m / 30m, fixes afternoon cumulative dilution) ---

def _f2a_rtrin30_panic_long_confirm(d, target):
    t = d["rtrin30"]
    hit = np.isfinite(t) & (t >= 2.2)
    return _base_window(d, 1000, 1515) & _rolling_any(hit, 10) & _ret5_up(d, target)


def _f2b_rtrin30_euphoria_short_confirm(d, target):
    t = d["rtrin30"]
    hit = np.isfinite(t) & (t <= 0.45)
    return _base_window(d, 1000, 1515) & _rolling_any(hit, 10) & _ret5_dn(d, target)


def _f2c_rtrin15_thrust_long(d, target):
    t = d["rtrin15"]
    b = d["r15_breadth"]
    return _base_window(d, 950, 1510) & np.isfinite(t) & np.isfinite(b) & (t <= 0.45) & (b >= 0.70)


def _f2d_rtrin15_dump_short(d, target):
    t = d["rtrin15"]
    b = d["r15_breadth"]
    return _base_window(d, 950, 1510) & np.isfinite(t) & np.isfinite(b) & (t >= 2.2) & (b <= 0.30)


# --- F3: ADD (Advance-Decline Line & Divergence) ---

def _f3a_add_bear_div_short(d, target):
    cl = d[f"{target}_close"]
    add = d["add_ratio"]
    p_hi = _rolling_max(cl, 60)
    a_hi = _rolling_max(add, 60)
    a5 = _shift(add, 5)
    return (
        _base_window(d, 1030, 1515)
        & np.isfinite(cl) & np.isfinite(p_hi) & np.isfinite(add) & np.isfinite(a_hi) & np.isfinite(a5)
        & (cl >= p_hi * 0.9995)
        & (add <= a_hi - 0.10)
        & (add < a5)
    )


def _f3b_add_bull_div_long(d, target):
    cl = d[f"{target}_close"]
    add = d["add_ratio"]
    p_lo = _rolling_min(cl, 60)
    a_lo = _rolling_min(add, 60)
    a5 = _shift(add, 5)
    return (
        _base_window(d, 1030, 1515)
        & np.isfinite(cl) & np.isfinite(p_lo) & np.isfinite(add) & np.isfinite(a_lo) & np.isfinite(a5)
        & (cl <= p_lo * 1.0005)
        & (add >= a_lo + 0.10)
        & (add > a5)
    )


def _f3c_add_thrust_long(d, target):
    add = d["oadd_ratio"]
    a15 = _shift(add, 15)
    return _base_window(d, 1000, 1430) & np.isfinite(add) & np.isfinite(a15) & (add >= 0.60) & (add > a15)


def _f3d_add_flush_short(d, target):
    add = d["oadd_ratio"]
    a15 = _shift(add, 15)
    return _base_window(d, 1000, 1430) & np.isfinite(add) & np.isfinite(a15) & (add <= -0.60) & (add < a15)


# --- F4: VOLD (Advancing / Declining Turnover Ratio) ---

def _f4a_vold_vwap_pullback_long(d, target):
    v = d["vold"]
    cl = d[f"{target}_close"]
    vw = d[f"{target}_vwap"]
    lo = d[f"{target}_low"]
    return (
        _base_window(d, 1000, 1500)
        & np.isfinite(v) & np.isfinite(cl) & np.isfinite(vw) & np.isfinite(lo)
        & (v >= 3.0)
        & (lo <= vw * 1.001)
        & (cl > vw)
        & _ret5_up(d, target)
    )


def _f4b_vold_vwap_reject_short(d, target):
    v = d["vold"]
    cl = d[f"{target}_close"]
    vw = d[f"{target}_vwap"]
    hi = d[f"{target}_high"]
    return (
        _base_window(d, 1000, 1500)
        & np.isfinite(v) & np.isfinite(cl) & np.isfinite(vw) & np.isfinite(hi)
        & (v <= 0.33)
        & (hi >= vw * 0.999)
        & (cl < vw)
        & _ret5_dn(d, target)
    )


def _f4c_vold_pm_exhaust_short(d, target):
    v = d["vold"]
    rv = d["rvold30"]
    return (
        _base_window(d, 1315, 1515)
        & np.isfinite(v) & np.isfinite(rv)
        & (v >= 3.5)
        & (rv <= 0.75)
        & _ret5_dn(d, target)
    )


def _f4d_vold_pm_exhaust_long(d, target):
    v = d["vold"]
    rv = d["rvold30"]
    return (
        _base_window(d, 1315, 1515)
        & np.isfinite(v) & np.isfinite(rv)
        & (v <= 0.28)
        & (rv >= 1.35)
        & _ret5_up(d, target)
    )


# --- F5: 1m / 5m TICK (Synchronized Basket Sweeps) ---

def _f5a_tick1_washout_long(d, target):
    t1 = d["tick1"]
    hit = np.isfinite(t1) & (t1 <= -0.65)
    return _base_window(d, 945, 1515) & _rolling_any(hit, 10) & _ret5_up(d, target)


def _f5b_tick1_climax_short(d, target):
    t1 = d["tick1"]
    hit = np.isfinite(t1) & (t1 >= 0.65)
    return _base_window(d, 945, 1515) & _rolling_any(hit, 10) & _ret5_dn(d, target)


def _f5c_tick5_breakout_long(d, target):
    t5 = d["tick5"]
    cl = d[f"{target}_close"]
    p30 = _shift(_rolling_max(cl, 30), 1)
    return (
        _base_window(d, 1000, 1510)
        & np.isfinite(t5) & np.isfinite(cl) & np.isfinite(p30)
        & (t5 >= 0.65)
        & (cl > p30)
    )


def _f5d_tick5_breakdown_short(d, target):
    t5 = d["tick5"]
    cl = d[f"{target}_close"]
    p30 = _shift(_rolling_min(cl, 30), 1)
    return (
        _base_window(d, 1000, 1510)
        & np.isfinite(t5) & np.isfinite(cl) & np.isfinite(p30)
        & (t5 <= -0.65)
        & (cl < p30)
    )


# --- F6: VWAP Breadth (% Above Intraday VWAP, gap-neutral) ---

def _f6a_vwap_breadth_oversold_reclaim_long(d, target):
    vb = d["vwap_breadth"]
    hit = np.isfinite(vb) & (vb <= 0.15)
    return _base_window(d, 950, 1515) & np.isfinite(vb) & _rolling_any(hit, 20) & (vb >= 0.22)


def _f6b_vwap_breadth_overbought_fade_short(d, target):
    vb = d["vwap_breadth"]
    hit = np.isfinite(vb) & (vb >= 0.85)
    return _base_window(d, 950, 1515) & np.isfinite(vb) & _rolling_any(hit, 20) & (vb <= 0.78)


def _f6c_vwap_breadth_bear_div_short(d, target):
    vb = d["vwap_breadth"]
    cl = d[f"{target}_close"]
    vw = d[f"{target}_vwap"]
    p_hi = _rolling_max(cl, 60)
    return (
        _base_window(d, 1015, 1515)
        & np.isfinite(vb) & np.isfinite(cl) & np.isfinite(vw) & np.isfinite(p_hi)
        & (cl > vw) & (cl >= p_hi * 0.9995)
        & (vb <= 0.45)
    )


def _f6d_vwap_breadth_bull_div_long(d, target):
    vb = d["vwap_breadth"]
    cl = d[f"{target}_close"]
    vw = d[f"{target}_vwap"]
    p_lo = _rolling_min(cl, 60)
    return (
        _base_window(d, 1015, 1515)
        & np.isfinite(vb) & np.isfinite(cl) & np.isfinite(vw) & np.isfinite(p_lo)
        & (cl < vw) & (cl <= p_lo * 1.0005)
        & (vb >= 0.55)
    )


# --- F7: NH/NL Divergence, Cap-vs-EW Spread, PM Reopen Resonance ---

def _f7a_nhnl_bull_div_long(d, target):
    cl = d[f"{target}_close"]
    nl = d["nl_frac"]
    p_lo = _rolling_min(cl, 90)
    nl_peak = _rolling_max(nl, 90)
    return (
        _base_window(d, 1030, 1515)
        & np.isfinite(cl) & np.isfinite(p_lo) & np.isfinite(nl) & np.isfinite(nl_peak)
        & (cl <= p_lo * 1.0005)
        & (nl_peak >= 0.10)
        & (nl <= nl_peak * 0.40)
        & _ret5_up(d, target)
    )


def _f7b_nhnl_bear_div_short(d, target):
    cl = d[f"{target}_close"]
    nh = d["nh_frac"]
    p_hi = _rolling_max(cl, 90)
    nh_peak = _rolling_max(nh, 90)
    return (
        _base_window(d, 1030, 1515)
        & np.isfinite(cl) & np.isfinite(p_hi) & np.isfinite(nh) & np.isfinite(nh_peak)
        & (cl >= p_hi * 0.9995)
        & (nh_peak >= 0.10)
        & (nh <= nh_peak * 0.40)
        & _ret5_dn(d, target)
    )


def _f7c_cap_vs_ew_fade_short(d, target):
    idx_r = _idx_open_ret(d, target)
    ew_r = d["ew_open_ret"]
    spread = idx_r - ew_r
    return (
        _base_window(d, 1000, 1515)
        & np.isfinite(spread)
        & (spread >= 0.005)
        & _ret5_dn(d, target)
    )


def _f7d_cap_vs_ew_rebound_long(d, target):
    idx_r = _idx_open_ret(d, target)
    ew_r = d["ew_open_ret"]
    spread = idx_r - ew_r
    return (
        _base_window(d, 1000, 1515)
        & np.isfinite(spread)
        & (spread <= -0.005)
        & _ret5_up(d, target)
    )


def _f7e_pm_reopen_resonance_long(d, target):
    vb = d["vwap_breadth"]
    rt = d["rtrin15"]
    return (
        _base_window(d, 1305, 1335)
        & np.isfinite(vb) & np.isfinite(rt)
        & (vb >= 0.65)
        & (rt <= 0.65)
    )


def _f7f_pm_reopen_resonance_short(d, target):
    vb = d["vwap_breadth"]
    rt = d["rtrin15"]
    return (
        _base_window(d, 1305, 1335)
        & np.isfinite(vb) & np.isfinite(rt)
        & (vb <= 0.35)
        & (rt >= 1.8)
    )


# --- F8: T-1 HKEX Option Regime x Intraday Internals ---

def _f8a_opt_call_crowd_pm_short(d, target):
    z = d["t1_mkt_cp_z15"]
    cc = d["t1_mkt_call_crowd_frac"]
    vb = d["vwap_breadth"]
    return (
        _base_window(d, 1305, 1515)
        & np.isfinite(vb)
        & ((np.isfinite(z) & (z >= 1.0)) | (np.isfinite(cc) & (cc >= 0.35)))
        & (vb <= 0.45)
        & _ret5_dn(d, target)
    )


def _f8b_opt_put_crowd_reclaim_long(d, target):
    z = d["t1_mkt_cp_z15"]
    pc = d["t1_mkt_put_crowd_frac"]
    vb = d["vwap_breadth"]
    return (
        _base_window(d, 950, 1515)
        & np.isfinite(vb)
        & ((np.isfinite(z) & (z <= -1.0)) | (np.isfinite(pc) & (pc >= 0.35)))
        & (vb >= 0.55)
        & _ret5_up(d, target)
    )


def _f8c_1dte_expiry_vold_long(d, target):
    d1 = d["t1_has_1dte"]
    v = d["vold"]
    return _base_window(d, 950, 1430) & (d1 > 0.5) & np.isfinite(v) & (v >= 2.2)


def _f8d_1dte_expiry_vold_short(d, target):
    d1 = d["t1_has_1dte"]
    v = d["vold"]
    return _base_window(d, 950, 1430) & (d1 > 0.5) & np.isfinite(v) & (v <= 0.45)


# --- F9: Cross-Market A-Share Lead-Lag (A50 + CSI300 ETFs 1m) ---

def _f9a_ashare_lead_long(d, target):
    a50 = d["a50_close"]
    a50_15 = _shift(a50, 15)
    idx = d[f"{target}_close"]
    idx_15 = _shift(idx, 15)
    vb = d["vwap_breadth"]
    with np.errstate(divide="ignore", invalid="ignore"):
        ra = a50 / a50_15 - 1.0
        ri = idx / idx_15 - 1.0
    return (
        _base_window(d, 950, 1455)
        & np.isfinite(ra) & np.isfinite(ri) & np.isfinite(vb)
        & (ra >= 0.005)
        & (ra - ri >= 0.0025)
        & (vb >= 0.55)
    )


def _f9b_ashare_lead_short(d, target):
    a50 = d["a50_close"]
    a50_15 = _shift(a50, 15)
    idx = d[f"{target}_close"]
    idx_15 = _shift(idx, 15)
    vb = d["vwap_breadth"]
    with np.errstate(divide="ignore", invalid="ignore"):
        ra = a50 / a50_15 - 1.0
        ri = idx / idx_15 - 1.0
    return (
        _base_window(d, 950, 1455)
        & np.isfinite(ra) & np.isfinite(ri) & np.isfinite(vb)
        & (ra <= -0.005)
        & (ra - ri <= -0.0025)
        & (vb <= 0.45)
    )


ALL_STRATEGIES: tuple[StrategySpec, ...] = (
    # F1 Classic TRIN (8)
    StrategySpec("F1a_trin_dvol_panic_long_raw", "F1_TRIN", +1, "成交额TRIN>=2.0直接抄底", _f1a_trin_dvol_panic_long_raw),
    StrategySpec("F1b_trin_dvol_panic_long_confirm", "F1_TRIN", +1, "成交额TRIN>=2.0后5m企稳做多", _f1b_trin_dvol_panic_long_confirm),
    StrategySpec("F1c_trin_vol_panic_long_confirm", "F1_TRIN", +1, "成交量TRIN>=2.0后5m企稳做多", _f1c_trin_vol_panic_long_confirm),
    StrategySpec("F1d_trin_dvol_euphoria_short_raw", "F1_TRIN", -1, "成交额TRIN<=0.50直接做空", _f1d_trin_dvol_euphoria_short_raw),
    StrategySpec("F1e_trin_dvol_euphoria_short_confirm", "F1_TRIN", -1, "成交额TRIN<=0.50后5m拐头做空", _f1e_trin_dvol_euphoria_short_confirm),
    StrategySpec("F1f_trin_vol_euphoria_short_confirm", "F1_TRIN", -1, "成交量TRIN<=0.50后5m拐头做空", _f1f_trin_vol_euphoria_short_confirm),
    StrategySpec("F1g_trin_am_thrust_long", "F1_TRIN", +1, "早盘TRIN<=0.55+VOLD>=2.5买盘推力", _f1g_trin_am_thrust_long),
    StrategySpec("F1h_trin_am_breakdown_short", "F1_TRIN", -1, "早盘TRIN>=2.0+VOLD<=0.40砸盘推力", _f1h_trin_am_breakdown_short),
    # F2 Rolling TRIN (4)
    StrategySpec("F2a_rtrin30_panic_long_confirm", "F2_RTRIN", +1, "30m滚动TRIN>=2.2后5m企稳做多", _f2a_rtrin30_panic_long_confirm),
    StrategySpec("F2b_rtrin30_euphoria_short_confirm", "F2_RTRIN", -1, "30m滚动TRIN<=0.45后5m拐头做空", _f2b_rtrin30_euphoria_short_confirm),
    StrategySpec("F2c_rtrin15_thrust_long", "F2_RTRIN", +1, "15m滚动TRIN<=0.45+宽度>=70%顺势做多", _f2c_rtrin15_thrust_long),
    StrategySpec("F2d_rtrin15_dump_short", "F2_RTRIN", -1, "15m滚动TRIN>=2.2+宽度<=30%顺势做空", _f2d_rtrin15_dump_short),
    # F3 ADD (4)
    StrategySpec("F3a_add_bear_div_short", "F3_ADD", -1, "60m指数新高但腾落线顶背离做空", _f3a_add_bear_div_short),
    StrategySpec("F3b_add_bull_div_long", "F3_ADD", +1, "60m指数新低但腾落线底背离做多", _f3b_add_bull_div_long),
    StrategySpec("F3c_add_thrust_long", "F3_ADD", +1, "开盘基准腾落比>=+60%且走强顺势", _f3c_add_thrust_long),
    StrategySpec("F3d_add_flush_short", "F3_ADD", -1, "开盘基准腾落比<=-60%且走弱顺势", _f3d_add_flush_short),
    # F4 VOLD (4)
    StrategySpec("F4a_vold_vwap_pullback_long", "F4_VOLD", +1, "强资金日VOLD>=3.0回踩均价低吸", _f4a_vold_vwap_pullback_long),
    StrategySpec("F4b_vold_vwap_reject_short", "F4_VOLD", -1, "弱资金日VOLD<=0.33反弹均价受阻", _f4b_vold_vwap_reject_short),
    StrategySpec("F4c_vold_pm_exhaust_short", "F4_VOLD", -1, "午盘累计VOLD高但30m资金枯竭做空", _f4c_vold_pm_exhaust_short),
    StrategySpec("F4d_vold_pm_exhaust_long", "F4_VOLD", +1, "午盘累计VOLD低但30m杀跌枯竭做多", _f4d_vold_pm_exhaust_long),
    # F5 TICK (4)
    StrategySpec("F5a_tick1_washout_long", "F5_TICK", +1, "1m同步砸盘<=-65%后5m企稳做多", _f5a_tick1_washout_long),
    StrategySpec("F5b_tick1_climax_short", "F5_TICK", -1, "1m同步扫货>=+65%后5m拐头做空", _f5b_tick1_climax_short),
    StrategySpec("F5c_tick5_breakout_long", "F5_TICK", +1, "5m篮子共振>=+65%+突破30m高点", _f5c_tick5_breakout_long),
    StrategySpec("F5d_tick5_breakdown_short", "F5_TICK", -1, "5m篮子共振<=-65%+跌破30m低点", _f5d_tick5_breakdown_short),
    # F6 VWAP Breadth (4)
    StrategySpec("F6a_vwap_breadth_oversold_reclaim_long", "F6_VWAP_B", +1, "VWAP宽度<=15%后回升突破22%做多", _f6a_vwap_breadth_oversold_reclaim_long),
    StrategySpec("F6b_vwap_breadth_overbought_fade_short", "F6_VWAP_B", -1, "VWAP宽度>=85%后回落跌破78%做空", _f6b_vwap_breadth_overbought_fade_short),
    StrategySpec("F6c_vwap_breadth_bear_div_short", "F6_VWAP_B", -1, "指数强势新高但VWAP宽度<=45%做空", _f6c_vwap_breadth_bear_div_short),
    StrategySpec("F6d_vwap_breadth_bull_div_long", "F6_VWAP_B", +1, "指数弱势新低但VWAP宽度>=55%做多", _f6d_vwap_breadth_bull_div_long),
    # F7 NH/NL, Cap-vs-EW, PM Reopen (6)
    StrategySpec("F7a_nhnl_bull_div_long", "F7_STRUCT", +1, "指数新低但创新低家数腰斩收敛做多", _f7a_nhnl_bull_div_long),
    StrategySpec("F7b_nhnl_bear_div_short", "F7_STRUCT", -1, "指数新高但创新高家数腰斩收敛做空", _f7b_nhnl_bear_div_short),
    StrategySpec("F7c_cap_vs_ew_fade_short", "F7_STRUCT", -1, "指数跑赢等权>=+0.50%巨头硬拉回落", _f7c_cap_vs_ew_fade_short),
    StrategySpec("F7d_cap_vs_ew_rebound_long", "F7_STRUCT", +1, "指数跑输等权<=-0.50%个股抗跌反弹", _f7d_cap_vs_ew_rebound_long),
    StrategySpec("F7e_pm_reopen_resonance_long", "F7_STRUCT", +1, "13:05-13:35午盘宽度+15mTRIN共振多", _f7e_pm_reopen_resonance_long),
    StrategySpec("F7f_pm_reopen_resonance_short", "F7_STRUCT", -1, "13:05-13:35午盘宽度+15mTRIN共振空", _f7f_pm_reopen_resonance_short),
    # F8 T-1 Option Regime x Internals (4)
    StrategySpec("F8a_opt_call_crowd_pm_short", "F8_OPT", -1, "T-1看涨期权拥挤+午盘宽度走弱做空", _f8a_opt_call_crowd_pm_short),
    StrategySpec("F8b_opt_put_crowd_reclaim_long", "F8_OPT", +1, "T-1看跌期权拥挤+盘中宽度转强做多", _f8b_opt_put_crowd_reclaim_long),
    StrategySpec("F8c_1dte_expiry_vold_long", "F8_OPT", +1, "交割窗1DTE+强资金VOLD>=2.2做多", _f8c_1dte_expiry_vold_long),
    StrategySpec("F8d_1dte_expiry_vold_short", "F8_OPT", -1, "交割窗1DTE+弱资金VOLD<=0.45做空", _f8d_1dte_expiry_vold_short),
    # F9 Cross-Market A-Share Lead-Lag (2)
    StrategySpec("F9a_ashare_lead_long", "F9_ASHARE", +1, "A50急拉领先恒指+港股宽度共振多", _f9a_ashare_lead_long),
    StrategySpec("F9b_ashare_lead_short", "F9_ASHARE", -1, "A50急杀领先恒指+港股宽度共振空", _f9b_ashare_lead_short),
)
