"""Deep Institutional Derivatives-Trader Indicator Panel Builder (V4).

Adds 5 major institutional pit/prop-trader indicator families strictly causally on top of
data/hk-index-intraday-v1/panels/panel_full_2026.npz (ZERO new downloads or OpenD quota):

1. Deep Arms & Breadth Dynamics:
   - Symmetric log(TRIN), 15m rolling mean & inflection slope
   - Arms TRIN x ADD 4-quadrant Hidden Accumulation & Hidden Distribution
   - Cumulative 1m-TICK (Cum-TICK) & 30m/60m Price-vs-Cum-TICK Divergence
   - Intraday McClellan Oscillator (EMA19 - EMA39 of A-D ratio)
   - Zweig 30m Intraday Breadth Thrust & Lowry 85%/90% Up/Down Dollar Volume Ratio
2. Real Futures Volume Microstructure (HSImain & HTImain 1m real contract volume):
   - Volume-weighted VWAP & rolling intraday +/- sigma VWAP bands
   - Intraday Cumulative Volume Delta (CVD proxy) & 30m/60m Price-vs-CVD Divergence
   - Time-of-day Slot Relative Volume (RVOL vs trailing 10 prior days at same HHMM)
   - Wyckoff Effort-vs-Result (high-RVOL low-progress / long-wick absorption & upthrust)
3. Market Profile (Volume Profile) + Initial Balance (IB 60m) + Overnight High/Low (ONH/ONL):
   - T-1 HSImain Volume Profile POC, VAH (70% high), VAL (70% low) -> 80% Rule signals
   - Overnight T+1 session ONH / ONL -> Stop-Run Sweep & Reclaim signals
   - Causal Initial Balance (09:30-10:29) width/ATR, breakouts, and failed-breakout fades
4. HK 3-Pillar Real-Time 1m Sector Rotation (Tech-12 vs Financials-9 vs SOE-8):
   - 1m intraday open-returns, 15m momentum spreads, pillar divergence & 3-pillar resonance
"""
from __future__ import annotations

import csv
import gzip
import json
from pathlib import Path
from typing import Any

import numpy as np

from studies.hk_index_internals.panel import DEV_END, _load_aligned_1m

UNIVERSE_1M_DIR = Path("data/hk-options-universe-v1/bars_1m")
V1_DIR = Path("data/hk-index-intraday-v1")
FULL_IN_NPZ = V1_DIR / "panels" / "panel_full_2026.npz"
FULL_IN_META = V1_DIR / "panels" / "panel_full_2026_meta.json"

V4_FULL_NPZ = Path(".cache/hk_index_internals/panel_v4_deep_full.npz")
V4_FULL_META = Path(".cache/hk_index_internals/panel_v4_deep_full_meta.json")
V4_DEV_NPZ = Path(".cache/hk_index_internals/panel_v4_deep_dev_only.npz")
V4_DEV_META = Path(".cache/hk_index_internals/panel_v4_deep_dev_only_meta.json")

SECTOR_GROUPS = {
    "tech": (
        "HK.00700", "HK.09988", "HK.03690", "HK.01810", "HK.09618", "HK.09999",
        "HK.09888", "HK.01024", "HK.00981", "HK.02015", "HK.09868", "HK.09866",
    ),
    "fin": (
        "HK.00005", "HK.01299", "HK.00939", "HK.01398", "HK.03988",
        "HK.02318", "HK.00388", "HK.03968", "HK.02628",
    ),
    "soe": (
        "HK.00941", "HK.00883", "HK.00857", "HK.00386",
        "HK.01088", "HK.00728", "HK.00762", "HK.00998",
    ),
}


def _compute_volume_profile_poc_va(
    prices: np.ndarray,
    volumes: np.ndarray,
    bin_size: float = 25.0,
) -> tuple[float, float, float]:
    """Compute CME/CBOT Volume Profile POC, VAH, VAL (70% value area) from 1m bars."""
    ok = np.isfinite(prices) & (prices > 0) & np.isfinite(volumes) & (volumes > 0)
    if not np.any(ok):
        return np.nan, np.nan, np.nan
    p = prices[ok]
    v = volumes[ok]
    bins = np.round(p / bin_size) * bin_size
    uniq_b, inv = np.unique(bins, return_inverse=True)
    vol_by_bin = np.bincount(inv, weights=v)
    tot_v = float(np.sum(vol_by_bin))
    if tot_v <= 0:
        return np.nan, np.nan, np.nan

    poc_i = int(np.argmax(vol_by_bin))
    lo_i = hi_i = poc_i
    acc = float(vol_by_bin[poc_i])
    target = 0.70 * tot_v
    n_b = len(uniq_b)
    while acc < target and (lo_i > 0 or hi_i < n_b - 1):
        v_lo = float(vol_by_bin[lo_i - 1]) if lo_i > 0 else -1.0
        v_hi = float(vol_by_bin[hi_i + 1]) if hi_i < n_b - 1 else -1.0
        if v_hi >= v_lo and hi_i < n_b - 1:
            hi_i += 1
            acc += v_hi
        elif lo_i > 0:
            lo_i -= 1
            acc += v_lo
        else:
            break
    return float(uniq_b[poc_i]), float(uniq_b[hi_i]), float(uniq_b[lo_i])


def _extract_overnight_hl_by_day(
    fut_csv_gz: Path,
    dates: list[str],
) -> tuple[dict[str, float], dict[str, float]]:
    """Extract strictly pre-open overnight T+1 High (ONH) & Low (ONL) per HK trading day."""
    date_set = set(dates)
    next_td = {dates[i]: dates[i + 1] for i in range(len(dates) - 1)}
    on_hi: dict[str, float] = {}
    on_lo: dict[str, float] = {}

    with gzip.open(fut_csv_gz, "rt", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            tk = r["time_key"].strip()
            d_part, hm = tk[:10], tk[11:16]
            if hm >= "17:00":
                td = next_td.get(d_part)
            elif hm <= "04:00":
                if d_part in date_set:
                    td = d_part
                else:
                    later = [x for x in dates if x > d_part]
                    td = later[0] if later else None
            else:
                continue
            if not td:
                continue
            h, l = float(r["high"]), float(r["low"])
            if h > 0 and l > 0:
                on_hi[td] = max(on_hi.get(td, -np.inf), h)
                on_lo[td] = min(on_lo.get(td, np.inf), l)
    return on_hi, on_lo


def _ema_1d(arr: np.ndarray, alpha: float) -> np.ndarray:
    """True exponential moving average (e.g. McClellan alpha=0.10 / 0.05)."""
    out = np.full(len(arr), np.nan, dtype=np.float64)
    prev = np.nan
    for i, x in enumerate(arr):
        if not np.isfinite(x):
            out[i] = prev
            continue
        prev = x if not np.isfinite(prev) else (alpha * x + (1.0 - alpha) * prev)
        out[i] = prev
    return out


def _exact_rolling_mean(arr: np.ndarray, win: int) -> np.ndarray:
    """Exact sliding-window mean using prefix sums (zero EMA drift)."""
    n = len(arr)
    ok = np.isfinite(arr)
    vals = np.where(ok, arr, 0.0)
    cs_v = np.cumsum(vals)
    cs_c = np.cumsum(ok.astype(np.int32))
    out = np.full(n, np.nan, dtype=np.float64)
    for i in range(n):
        j = i - win
        s_v = cs_v[i] - (cs_v[j] if j >= 0 else 0.0)
        s_c = cs_c[i] - (cs_c[j] if j >= 0 else 0)
        if s_c >= max(3, win // 3):
            out[i] = s_v / s_c
    return out


def _compute_futures_microstructure(
    arrays: dict[str, np.ndarray],
    dates: list[str],
    day_starts: np.ndarray,
    day_ends: np.ndarray,
    fkey: str,
    bin_size: float,
    on_hi_map: dict[str, float],
    on_lo_map: dict[str, float],
) -> dict[str, np.ndarray]:
    """Compute real-volume VWAP bands, CVD & divergence, slot RVOL, Wyckoff, Volume Profile, ONH/ONL, IB."""
    n = len(arrays["hhmm"])
    out = {
        f"{fkey}_real_vwap": np.full(n, np.nan),
        f"{fkey}_vwap_z": np.full(n, np.nan),
        f"{fkey}_cvd_ratio": np.full(n, np.nan),
        f"{fkey}_cvd_div30": np.full(n, np.nan),
        f"{fkey}_cvd_div60": np.full(n, np.nan),
        f"{fkey}_rvol_slot": np.full(n, np.nan),
        f"{fkey}_rvol5": np.full(n, np.nan),
        f"{fkey}_wyckoff_bull": np.zeros(n, dtype=np.float64),
        f"{fkey}_wyckoff_bear": np.zeros(n, dtype=np.float64),
        f"{fkey}_t1_poc": np.full(n, np.nan),
        f"{fkey}_t1_vah": np.full(n, np.nan),
        f"{fkey}_t1_val": np.full(n, np.nan),
        f"{fkey}_dist_poc_atr": np.full(n, np.nan),
        f"{fkey}_mp80_dn": np.zeros(n, dtype=np.float64),
        f"{fkey}_mp80_up": np.zeros(n, dtype=np.float64),
        f"{fkey}_on_hi": np.full(n, np.nan),
        f"{fkey}_on_lo": np.full(n, np.nan),
        f"{fkey}_onh_sweep_fail": np.zeros(n, dtype=np.float64),
        f"{fkey}_onl_sweep_reclaim": np.zeros(n, dtype=np.float64),
        f"{fkey}_onh_brk": np.zeros(n, dtype=np.float64),
        f"{fkey}_onl_brk": np.zeros(n, dtype=np.float64),
        f"{fkey}_ib_width_atr": np.full(n, np.nan),
        f"{fkey}_ib_brk_up": np.zeros(n, dtype=np.float64),
        f"{fkey}_ib_brk_dn": np.zeros(n, dtype=np.float64),
        f"{fkey}_ib_fail_up": np.zeros(n, dtype=np.float64),
        f"{fkey}_ib_fail_dn": np.zeros(n, dtype=np.float64),
        f"{fkey}_pdh_sweep_fail": np.zeros(n, dtype=np.float64),
        f"{fkey}_pdl_sweep_reclaim": np.zeros(n, dtype=np.float64),
        f"{fkey}_pdh_brk": np.zeros(n, dtype=np.float64),
        f"{fkey}_pdl_brk": np.zeros(n, dtype=np.float64),
        f"{fkey}_or30_brk_up": np.zeros(n, dtype=np.float64),
        f"{fkey}_or30_brk_dn": np.zeros(n, dtype=np.float64),
        f"{fkey}_or30_fail_up": np.zeros(n, dtype=np.float64),
        f"{fkey}_or30_fail_dn": np.zeros(n, dtype=np.float64),
        f"{fkey}_lunch_gap_bp": np.full(n, np.nan),
        f"{fkey}_15m_rsi6": np.full(n, np.nan),
        f"{fkey}_15m_consec": np.zeros(n, dtype=np.float64),
        f"{fkey}_5m_rev_bull": np.zeros(n, dtype=np.float64),
        f"{fkey}_5m_rev_bear": np.zeros(n, dtype=np.float64),
    }

    atr_key = "hsi_day_atr14" if fkey == "hsim" else "hstech_day_atr14"
    # Track trailing 10 prior days' volume by exact HHMM slot (strictly causal < di!)
    slot_vol_hist: dict[int, list[float]] = {}
    prev_poc = prev_vah = prev_val = np.nan
    prev_pdh = prev_pdl = np.nan
    # Strictly causal completed 15m bar history across days (for 15m RSI-6 & consec runs)
    c15_deltas: list[float] = []
    c15_consec = 0.0

    for di, (s, e) in enumerate(zip(day_starts, day_ends)):
        d = dates[di]
        m = e - s
        hhmm = arrays["hhmm"][s:e]
        op = arrays[f"{fkey}_open"][s:e]
        hi = arrays[f"{fkey}_high"][s:e]
        lo = arrays[f"{fkey}_low"][s:e]
        cl = arrays[f"{fkey}_close"][s:e]
        vol = arrays[f"{fkey}_volume"][s:e]
        atr = float(arrays[atr_key][s])
        if not np.isfinite(atr) or atr <= 0:
            atr = float(cl[0]) * 0.015 if np.isfinite(cl[0]) else 300.0

        valid = np.isfinite(cl) & (cl > 0)
        tp = np.where(valid, (hi + lo + cl) / 3.0, 0.0)
        v_ok = np.where(valid & (vol > 0), vol, 0.0)

        # 1. Real volume-weighted VWAP & rolling VWAP std band
        cum_v = np.cumsum(v_ok)
        cum_pv = np.cumsum(tp * v_ok)
        cum_p2v = np.cumsum(tp * tp * v_ok)
        with np.errstate(divide="ignore", invalid="ignore"):
            vwap = np.where(cum_v > 0, cum_pv / cum_v, np.nan)
            var = np.where(cum_v > 0, np.maximum(0.0, cum_p2v / cum_v - np.nan_to_num(vwap) ** 2), np.nan)
            sd = np.sqrt(var)
            vwap_z = np.where(np.isfinite(sd) & (sd > atr * 0.03), (cl - vwap) / sd, np.nan)
        out[f"{fkey}_real_vwap"][s:e] = vwap
        out[f"{fkey}_vwap_z"][s:e] = np.clip(vwap_z, -5.0, 5.0)

        # 2. Intraday CVD proxy & 30m/60m price-vs-CVD divergence
        rng_bar = hi - lo
        with np.errstate(divide="ignore", invalid="ignore"):
            clv = np.where(rng_bar > 1e-6, (2.0 * cl - hi - lo) / rng_bar, np.sign(cl - op))
        clv = np.where(valid, np.clip(np.nan_to_num(clv), -1.0, 1.0), 0.0)
        cvd = np.cumsum(v_ok * clv)
        with np.errstate(divide="ignore", invalid="ignore"):
            cvd_ratio = np.where(cum_v > 0, cvd / cum_v, np.nan)
        out[f"{fkey}_cvd_ratio"][s:e] = cvd_ratio

        for w in (30, 60):
            if m > w:
                dp = (cl[w:] - cl[:-w]) / max(atr, 1e-6)
                dv = cvd[w:] - cvd[:-w]
                vwin = np.maximum(cum_v[w:] - cum_v[:-w], 1.0)
                dcvd_norm = dv / vwin  # in [-1, +1]
                # Positive div = CVD stronger than price (bullish absorption); Negative = price up but CVD weak (bearish)
                out[f"{fkey}_cvd_div{w}"][s + w : e] = dcvd_norm - np.clip(dp * 2.0, -2.0, 2.0)

        # 3. Time-of-day slot RVOL (strictly using prior <=10 days at same HHMM)
        rvol = np.full(m, np.nan, dtype=np.float64)
        for i in range(m):
            hm = int(hhmm[i])
            hist = slot_vol_hist.get(hm)
            if hist and len(hist) >= 5:
                med = float(np.median(hist[-10:]))
                if med > 0:
                    rvol[i] = v_ok[i] / med
        out[f"{fkey}_rvol_slot"][s:e] = np.clip(rvol, 0.0, 15.0)
        rvol5 = _exact_rolling_mean(rvol, 5)
        out[f"{fkey}_rvol5"][s:e] = rvol5

        # Wyckoff Effort-vs-Result on 5m rolling window
        if m > 5:
            for i in range(5, m):
                rv = rvol5[i]
                if not np.isfinite(rv) or rv < 1.8:
                    continue
                o5 = float(op[i - 4])
                c5 = float(cl[i])
                h5 = float(np.nanmax(hi[i - 4 : i + 1]))
                l5 = float(np.nanmin(lo[i - 4 : i + 1]))
                span = h5 - l5
                if span <= 1e-6:
                    continue
                low_wick = (min(o5, c5) - l5) / span
                up_wick = (h5 - max(o5, c5)) / span
                # Bullish absorption: heavy futures volume + long lower wick + close in upper 45% of 5m bar
                if low_wick >= 0.45 and (c5 - l5) / span >= 0.55:
                    out[f"{fkey}_wyckoff_bull"][s + i] = 1.0
                # Bearish distribution/upthrust: heavy futures volume + long upper wick + close in lower 45%
                if up_wick >= 0.45 and (h5 - c5) / span >= 0.55:
                    out[f"{fkey}_wyckoff_bear"][s + i] = 1.0

        # 4. Yesterday's Volume Profile (POC / VAH / VAL) & Market Profile 80% Rule
        if np.isfinite(prev_poc):
            out[f"{fkey}_t1_poc"][s:e] = prev_poc
            out[f"{fkey}_t1_vah"][s:e] = prev_vah
            out[f"{fkey}_t1_val"][s:e] = prev_val
            out[f"{fkey}_dist_poc_atr"][s:e] = (cl - prev_poc) / max(atr, 1e-6)
            open0 = float(op[0])
            if np.isfinite(open0):
                # 80% Rule Down: opened above VAH, then closed back inside VA (below VAH) for >=2 consecutive bars
                if open0 > prev_vah:
                    inside = valid & (cl < prev_vah) & (cl > prev_val)
                    prev_in = np.concatenate(([False], inside[:-1]))
                    out[f"{fkey}_mp80_dn"][s:e] = (inside & prev_in).astype(np.float64)
                # 80% Rule Up: opened below VAL, then closed back inside VA (above VAL) for >=2 consecutive bars
                if open0 < prev_val:
                    inside = valid & (cl > prev_val) & (cl < prev_vah)
                    prev_in = np.concatenate(([False], inside[:-1]))
                    out[f"{fkey}_mp80_up"][s:e] = (inside & prev_in).astype(np.float64)

        # 5. Overnight High / Low (ONH / ONL) Sweep-Fail & Breakout
        onh = on_hi_map.get(d, np.nan)
        onl = on_lo_map.get(d, np.nan)
        if np.isfinite(onh) and np.isfinite(onl) and onh > onl:
            out[f"{fkey}_on_hi"][s:e] = onh
            out[f"{fkey}_on_lo"][s:e] = onl
            run_hi = np.maximum.accumulate(np.where(valid, hi, -np.inf))
            run_lo = np.minimum.accumulate(np.where(valid, lo, np.inf))
            # Sweep & fail: today's high poked above ONH, but current close fell back below ONH
            out[f"{fkey}_onh_sweep_fail"][s:e] = (valid & (run_hi > onh) & (cl < onh)).astype(np.float64)
            # Sweep & reclaim: today's low poked below ONL, but current close reclaimed above ONL
            out[f"{fkey}_onl_sweep_reclaim"][s:e] = (valid & (run_lo < onl) & (cl > onl)).astype(np.float64)
            out[f"{fkey}_onh_brk"][s:e] = (valid & (cl > onh)).astype(np.float64)
            out[f"{fkey}_onl_brk"][s:e] = (valid & (cl < onl)).astype(np.float64)

        # 6. Initial Balance (IB: 09:30..10:29 strictly causal from 10:30 onward)
        ib_m = (hhmm >= 930) & (hhmm <= 1029) & valid
        if np.any(ib_m):
            ib_hi = float(np.nanmax(hi[ib_m]))
            ib_lo = float(np.nanmin(lo[ib_m]))
            after_ib = hhmm >= 1030
            out[f"{fkey}_ib_width_atr"][s:e] = np.where(after_ib, (ib_hi - ib_lo) / max(atr, 1e-6), np.nan)
            # Running post-IB extremes
            post_hi = np.maximum.accumulate(np.where(after_ib & valid, hi, -np.inf))
            post_lo = np.minimum.accumulate(np.where(after_ib & valid, lo, np.inf))
            out[f"{fkey}_ib_brk_up"][s:e] = (after_ib & valid & (cl > ib_hi)).astype(np.float64)
            out[f"{fkey}_ib_brk_dn"][s:e] = (after_ib & valid & (cl < ib_lo)).astype(np.float64)
            out[f"{fkey}_ib_fail_up"][s:e] = (after_ib & valid & (post_hi > ib_hi) & (cl < ib_hi)).astype(np.float64)
            out[f"{fkey}_ib_fail_dn"][s:e] = (after_ib & valid & (post_lo < ib_lo) & (cl > ib_lo)).astype(np.float64)

        # 7. Previous Day High / Low (PDH / PDL) Sweep-Fail & Breakout
        if np.isfinite(prev_pdh) and np.isfinite(prev_pdl) and prev_pdh > prev_pdl:
            run_hi_pd = np.maximum.accumulate(np.where(valid, hi, -np.inf))
            run_lo_pd = np.minimum.accumulate(np.where(valid, lo, np.inf))
            out[f"{fkey}_pdh_sweep_fail"][s:e] = (valid & (run_hi_pd > prev_pdh) & (cl < prev_pdh)).astype(np.float64)
            out[f"{fkey}_pdl_sweep_reclaim"][s:e] = (valid & (run_lo_pd < prev_pdl) & (cl > prev_pdl)).astype(np.float64)
            out[f"{fkey}_pdh_brk"][s:e] = (valid & (cl > prev_pdh)).astype(np.float64)
            out[f"{fkey}_pdl_brk"][s:e] = (valid & (cl < prev_pdl)).astype(np.float64)

        # 8. Opening Range 30m (OR30: 09:30..09:59, strictly causal from 10:00 onward)
        or_m = (hhmm >= 930) & (hhmm <= 959) & valid
        if np.any(or_m):
            or_hi = float(np.nanmax(hi[or_m]))
            or_lo = float(np.nanmin(lo[or_m]))
            after_or = hhmm >= 1000
            post_or_hi = np.maximum.accumulate(np.where(after_or & valid, hi, -np.inf))
            post_or_lo = np.minimum.accumulate(np.where(after_or & valid, lo, np.inf))
            out[f"{fkey}_or30_brk_up"][s:e] = (after_or & valid & (cl > or_hi)).astype(np.float64)
            out[f"{fkey}_or30_brk_dn"][s:e] = (after_or & valid & (cl < or_lo)).astype(np.float64)
            out[f"{fkey}_or30_fail_up"][s:e] = (after_or & valid & (post_or_hi > or_hi) & (cl < or_hi)).astype(np.float64)
            out[f"{fkey}_or30_fail_dn"][s:e] = (after_or & valid & (post_or_lo < or_lo) & (cl > or_lo)).astype(np.float64)

        # 9. HK Afternoon Lunch-Reopen Gap (13:00 open vs 11:59 close, strictly causal from 13:00 onward)
        morn_idx = np.where((hhmm <= 1159) & valid)[0]
        aft_idx = np.where((hhmm >= 1300) & valid & np.isfinite(op) & (op > 0))[0]
        if len(morn_idx) > 0 and len(aft_idx) > 0:
            morn_c = float(cl[morn_idx[-1]])
            aft_o = float(op[aft_idx[0]])
            if morn_c > 0 and aft_o > 0:
                lgap = (aft_o / morn_c - 1.0) * 10000.0
                out[f"{fkey}_lunch_gap_bp"][s + aft_idx[0] : e] = lgap

        # 10. Multi-Timeframe strictly causal completed 5m & 15m bar indicators
        cur_rsi6 = np.nan
        if len(c15_deltas) >= 6:
            w6 = c15_deltas[-6:]
            g6 = sum(x for x in w6 if x > 0.0)
            l6 = sum(-x for x in w6 if x < 0.0)
            cur_rsi6 = 100.0 * g6 / (g6 + l6) if (g6 + l6) > 1e-9 else 50.0
        for i in range(m):
            if not valid[i]:
                continue
            mm = int(hhmm[i]) % 100
            # Completed 5m bar at mm % 5 == 4 (strictly causal: uses [i-4..i] and prev 5m [i-9..i-5])
            if mm % 5 == 4 and i >= 9 and valid[i - 4] and valid[i - 5] and valid[i - 9]:
                # Ensure same session (no lunch jump inside 10m window)
                if int(hhmm[i]) - int(hhmm[i - 9]) <= 55:
                    o_now, c_now = float(op[i - 4]), float(cl[i])
                    h_now, l_now = float(np.nanmax(hi[i - 4 : i + 1])), float(np.nanmin(lo[i - 4 : i + 1]))
                    o_prv, c_prv = float(op[i - 9]), float(cl[i - 5])
                    l_prv, h_prv = float(np.nanmin(lo[i - 9 : i - 4])), float(np.nanmax(hi[i - 9 : i - 4]))
                    rv = rvol5[i] if np.isfinite(rvol5[i]) else 0.0
                    # Bullish 5m outside/engulfing reversal on elevated volume
                    if rv >= 1.4 and c_prv < o_prv and l_now < l_prv and c_now > o_prv and c_now > o_now:
                        out[f"{fkey}_5m_rev_bull"][s + i] = 1.0
                    # Bearish 5m outside/engulfing reversal on elevated volume
                    if rv >= 1.4 and c_prv > o_prv and h_now > h_prv and c_now < o_prv and c_now < o_now:
                        out[f"{fkey}_5m_rev_bear"][s + i] = 1.0

            # Completed 15m bar at mm % 15 == 14
            if mm % 15 == 14 and i >= 14 and valid[i - 14]:
                if int(hhmm[i]) - int(hhmm[i - 14]) <= 55:
                    d15 = float(cl[i] - op[i - 14])
                    c15_deltas.append(d15)
                    if d15 > 0.0:
                        c15_consec = c15_consec + 1.0 if c15_consec > 0 else 1.0
                    elif d15 < 0.0:
                        c15_consec = c15_consec - 1.0 if c15_consec < 0 else -1.0
                    else:
                        c15_consec = 0.0
                    if len(c15_deltas) >= 6:
                        w6 = c15_deltas[-6:]
                        g6 = sum(x for x in w6 if x > 0.0)
                        l6 = sum(-x for x in w6 if x < 0.0)
                        cur_rsi6 = 100.0 * g6 / (g6 + l6) if (g6 + l6) > 1e-9 else 50.0
            out[f"{fkey}_15m_rsi6"][s + i] = cur_rsi6
            out[f"{fkey}_15m_consec"][s + i] = c15_consec

        # Update strictly-past histories AFTER day di finishes
        prev_poc, prev_vah, prev_val = _compute_volume_profile_poc_va(tp, v_ok, bin_size=bin_size)
        if np.any(valid):
            prev_pdh = float(np.nanmax(hi[valid]))
            prev_pdl = float(np.nanmin(lo[valid]))
        for i in range(m):
            if v_ok[i] > 0:
                slot_vol_hist.setdefault(int(hhmm[i]), []).append(float(v_ok[i]))

    return out


def _compute_deep_arms_and_breadth(
    arrays: dict[str, np.ndarray],
    day_starts: np.ndarray,
    day_ends: np.ndarray,
) -> dict[str, np.ndarray]:
    """Compute symmetric log-TRIN, TRINxADD hidden accum/distrib, Cum-TICK & divergence, McClellan, Zweig, Lowry."""
    n = len(arrays["hhmm"])
    out = {
        "log_trin": np.full(n, np.nan),
        "log_trin_ma15": np.full(n, np.nan),
        "log_trin_slope15": np.full(n, np.nan),
        "arms_hidden_accum": np.zeros(n, dtype=np.float64),
        "arms_hidden_distrib": np.zeros(n, dtype=np.float64),
        "cum_tick": np.full(n, np.nan),
        "cum_tick_div30": np.full(n, np.nan),
        "cum_tick_div60": np.full(n, np.nan),
        "mcclellan_intra": np.full(n, np.nan),
        "zweig_thrust30": np.full(n, np.nan),
        "lowry_uvol_frac": np.full(n, np.nan),
        "lowry_uvol30_frac": np.full(n, np.nan),
    }

    for s, e in zip(day_starts, day_ends):
        m = e - s
        tr = arrays["trin_dvol"][s:e]
        add = arrays["add_ratio"][s:e]
        t1 = arrays["tick1"][s:e]
        vo = arrays["vold"][s:e]
        rv30 = arrays["rvold30"][s:e]
        hsi_c = arrays["hsi_close"][s:e]
        atr = float(arrays["hsi_day_atr14"][s])
        if not np.isfinite(atr) or atr <= 0:
            atr = 300.0

        # 1. Symmetric log(TRIN) + exact 15m rolling mean + inflection slope
        lt = np.where(np.isfinite(tr) & (tr > 0), np.log(tr), np.nan)
        out["log_trin"][s:e] = lt
        lt15 = _exact_rolling_mean(lt, 15)
        out["log_trin_ma15"][s:e] = lt15
        if m > 15:
            out["log_trin_slope15"][s + 15 : e] = lt[15:] - lt[:-15]

        # 2. Classic Arms TRIN x ADD Hidden Accumulation & Distribution Quadrants
        ok_ta = np.isfinite(tr) & np.isfinite(add)
        out["arms_hidden_accum"][s:e] = (ok_ta & (add <= -0.10) & (tr <= 0.85)).astype(np.float64)
        out["arms_hidden_distrib"][s:e] = (ok_ta & (add >= 0.10) & (tr >= 1.25)).astype(np.float64)

        # 3. Cumulative 1m-TICK & 30m/60m Price-vs-Cum-TICK divergence
        ct = np.cumsum(np.where(np.isfinite(t1), t1, 0.0))
        out["cum_tick"][s:e] = ct
        for w in (30, 60):
            if m > w:
                dp = (hsi_c[w:] - hsi_c[:-w]) / max(atr, 1e-6)
                dct = (ct[w:] - ct[:-w]) / (w * 0.25)  # scaled ~[-2, +2]
                # Positive = Cum-TICK rising faster than price (bullish divergence); Negative = bearish divergence
                out[f"cum_tick_div{w}"][s + w : e] = dct - np.clip(dp * 2.0, -3.0, 3.0)

        # 4. Intraday McClellan Oscillator (true EMA19 alpha=0.10 minus EMA39 alpha=0.05)
        out["mcclellan_intra"][s:e] = _ema_1d(add, 0.10) - _ema_1d(add, 0.05)

        # 5. Zweig Intraday 30m Breadth Thrust (change in advancing fraction over 30m)
        adv_frac = (add + 1.0) * 0.5
        if m > 30:
            out["zweig_thrust30"][s + 30 : e] = adv_frac[30:] - adv_frac[:-30]

        # 6. Lowry 90% Up/Down Dollar Volume fraction
        out["lowry_uvol_frac"][s:e] = np.where(np.isfinite(vo) & (vo >= 0), vo / (1.0 + vo), np.nan)
        out["lowry_uvol30_frac"][s:e] = np.where(np.isfinite(rv30) & (rv30 >= 0), rv30 / (1.0 + rv30), np.nan)

    return out


def _compute_sector_rotation_1m(
    dates: list[str],
    hhmm_full: np.ndarray,
    day_starts: np.ndarray,
    day_ends: np.ndarray,
) -> dict[str, np.ndarray]:
    """Compute exact 1m intraday open-returns for HK Tech-12, Fin-9, SOE-8 pillars."""
    n = len(hhmm_full)
    uniq_tks: list[str] = []
    for di, (s, e) in enumerate(zip(day_starts, day_ends)):
        d = dates[di]
        for hh in hhmm_full[s:e]:
            hi_int = int(hh)
            uniq_tks.append(f"{d} {hi_int // 100:02d}:{hi_int % 100:02d}:00")
    tk_to_idx = {tk: i for i, tk in enumerate(uniq_tks)}

    sec_rets: dict[str, np.ndarray] = {}
    for gname, syms in SECTOR_GROUPS.items():
        ret_sum = np.zeros(n, dtype=np.float64)
        ret_cnt = np.zeros(n, dtype=np.float64)
        for sym in syms:
            p = UNIVERSE_1M_DIR / f"{sym}.csv.gz"
            if not p.exists():
                continue
            op, _hi, _lo, cl, _vol, _hb = _load_aligned_1m(p, tk_to_idx, n, day_starts, day_ends, ffill_close=True)
            for s, e in zip(day_starts, day_ends):
                sl_o, sl_c = op[s:e], cl[s:e]
                valid = np.isfinite(sl_c) & (sl_c > 0)
                if not np.any(valid):
                    continue
                f_rel = int(np.argmax(valid))
                do = float(sl_o[f_rel])
                if do <= 0:
                    continue
                r = np.where(valid, np.clip((sl_c / do - 1.0) * 10000.0, -1500.0, 1500.0), 0.0)
                ret_sum[s:e] += r
                ret_cnt[s:e] += valid.astype(np.float64)
        sec_rets[gname] = np.where(ret_cnt >= 4, ret_sum / np.maximum(ret_cnt, 1.0), np.nan)

    out = {
        "sec_tech_bp": sec_rets["tech"],
        "sec_fin_bp": sec_rets["fin"],
        "sec_soe_bp": sec_rets["soe"],
        "sec_tech_minus_fin_bp": sec_rets["tech"] - sec_rets["fin"],
        "sec_tech_minus_soe_bp": sec_rets["tech"] - sec_rets["soe"],
        "sec_tech_minus_fin_15m": np.full(n, np.nan),
        "sec_3pillar_agree": np.zeros(n, dtype=np.float64),  # +1 all 3 up 15m, -1 all 3 dn 15m
    }
    for s, e in zip(day_starts, day_ends):
        m = e - s
        if m <= 15:
            continue
        t15 = sec_rets["tech"][s + 15 : e] - sec_rets["tech"][s : e - 15]
        f15 = sec_rets["fin"][s + 15 : e] - sec_rets["fin"][s : e - 15]
        o15 = sec_rets["soe"][s + 15 : e] - sec_rets["soe"][s : e - 15]
        out["sec_tech_minus_fin_15m"][s + 15 : e] = t15 - f15
        all_up = (t15 >= 15.0) & (f15 >= 10.0) & (o15 >= 10.0)
        all_dn = (t15 <= -15.0) & (f15 <= -10.0) & (o15 <= -10.0)
        out["sec_3pillar_agree"][s + 15 : e] = np.where(all_up, 1.0, np.where(all_dn, -1.0, 0.0))
    return out


def _compute_cross_futures_lead(
    arrays: dict[str, np.ndarray],
    day_starts: np.ndarray,
    day_ends: np.ndarray,
) -> dict[str, np.ndarray]:
    """Compute strictly causal 5m & 15m HTImain-vs-HSImain lead-lag spread (bp)."""
    n = len(arrays["hhmm"])
    out = {
        "htim_lead_hsim_5m": np.full(n, np.nan),
        "htim_lead_hsim_15m": np.full(n, np.nan),
    }
    hc = arrays["hsim_close"]
    tc = arrays["htim_close"]
    for s, e in zip(day_starts, day_ends):
        m = e - s
        for w in (5, 15):
            if m > w:
                h_r = (hc[s + w : e] / np.where(hc[s : e - w] > 0, hc[s : e - w], np.nan) - 1.0) * 10000.0
                t_r = (tc[s + w : e] / np.where(tc[s : e - w] > 0, tc[s : e - w], np.nan) - 1.0) * 10000.0
                out[f"htim_lead_hsim_{w}m"][s + w : e] = np.clip(t_r - h_r, -300.0, 300.0)
    return out


def build_v4_deep_panel(force_rebuild: bool = False) -> tuple[dict[str, np.ndarray], dict[str, Any]]:
    if not force_rebuild and V4_FULL_NPZ.exists() and V4_FULL_META.exists():
        meta = json.loads(V4_FULL_META.read_text(encoding="utf-8"))
        with np.load(V4_FULL_NPZ, allow_pickle=False) as z:
            return {k: z[k] for k in z.files}, meta

    meta_in = json.loads(FULL_IN_META.read_text(encoding="utf-8"))
    with np.load(FULL_IN_NPZ, allow_pickle=False) as z:
        arrays = {k: z[k] for k in z.files}

    dates: list[str] = meta_in["dates"]
    day_starts = arrays["day_starts"]
    day_ends = arrays["day_ends"]

    print("[V4 1/4] Computing Deep Arms, Cum-TICK, McClellan, Zweig, Lowry indicators...")
    arrays.update(_compute_deep_arms_and_breadth(arrays, day_starts, day_ends))

    print("[V4 2/4] Computing HSImain & HTImain Volume Profile, ONH/ONL, IB, CVD, Slot-RVOL, Wyckoff...")
    hsi_onh, hsi_onl = _extract_overnight_hl_by_day(V1_DIR / "bars_1m" / "HK.HSImain_1m.csv.gz", dates)
    tech_onh, tech_onl = _extract_overnight_hl_by_day(V1_DIR / "bars_1m" / "HK.HTImain_1m.csv.gz", dates)
    arrays.update(_compute_futures_microstructure(arrays, dates, day_starts, day_ends, "hsim", 25.0, hsi_onh, hsi_onl))
    arrays.update(_compute_futures_microstructure(arrays, dates, day_starts, day_ends, "htim", 10.0, tech_onh, tech_onl))
    arrays.update(_compute_cross_futures_lead(arrays, day_starts, day_ends))

    print("[V4 3/4] Computing 1m HK 3-Pillar Sector Rotation (Tech-12 / Fin-9 / SOE-8)...")
    arrays.update(_compute_sector_rotation_1m(dates, arrays["hhmm"], day_starts, day_ends))

    print("[V4 4/4] Saving full & physically DEV-only V4 deep panels...")
    meta = dict(meta_in)
    meta["dataset"] = "hk-index-intraday-v4-deep"
    meta["n_features"] = len(arrays)
    meta["feature_keys"] = sorted(arrays.keys())

    V4_FULL_NPZ.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(V4_FULL_NPZ, **arrays)
    V4_FULL_META.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")

    keep_dev = [i for i, d in enumerate(dates) if d <= DEV_END]
    last_dev = keep_dev[-1]
    cut_min = int(day_ends[last_dev])
    dev_arrs = {
        k: (v[: last_dev + 1].copy() if k in ("day_starts", "day_ends") else v[:cut_min].copy())
        for k, v in arrays.items()
    }
    dev_meta = dict(meta)
    dev_meta["dates"] = dates[: last_dev + 1]
    dev_meta["n_days"] = len(dev_meta["dates"])
    dev_meta["n_minutes"] = cut_min
    dev_meta["physically_sealed_excluded"] = True
    np.savez_compressed(V4_DEV_NPZ, **dev_arrs)
    V4_DEV_META.write_text(json.dumps(dev_meta, indent=2, ensure_ascii=False), encoding="utf-8")

    print(
        f"DONE V4 Deep Panel: {len(arrays)} aligned minute features | "
        f"full={V4_FULL_NPZ.stat().st_size / 1e6:.2f} MB | dev={V4_DEV_NPZ.stat().st_size / 1e6:.2f} MB"
    )
    return arrays, meta


if __name__ == "__main__":
    build_v4_deep_panel(force_rebuild=True)
