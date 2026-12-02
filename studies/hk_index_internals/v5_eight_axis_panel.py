"""V5 Raw-to-8-Axis Institutional Derivatives & Microstructure Feature Panel Builder.

Directly parses raw HKEX files (.cache/hk_index_internals/hkex_raw/*), 160 constituent 1m OHLCV,
and HSImain/HTImain/HSI/ETF 1m OHLCV to construct 8 orthogonal, strictly causal feature axes:
  AX1_OPTIONS        : Full-strike BS Gamma Profile, Zero-Gamma (HVL) flip, Charm, Vanna, Call/Put walls, Settlement DTE
  AX2_CBBC_DW        : Full-ladder CBBC kill-yield ratio (150/300pt), heaviest-cluster magnet dist, 3d retail accel, DW-vs-CBBC div, KO pulse
  AX3_REBAL_CLOCK    : Deterministic 2x/-2x LETF close rebalance impulse, Gao IMOM (30m & morning), Quarter-hour & HKEX session clock
  AX4_VOL_JUMP       : VRP (5d/20d), Near-vs-Next IV term structure, Skew/ΔSkew/Butterfly, Patton-Sheppard RS+/RS- & BPV Jump ratio, Roughness
  AX5_PRICE_DISC     : HSImain basis Z-score, hsif Near-Next Roll Spread, ETF 2800/3033 intraday mispricing, A50/CSI300 & Top-5 lead-lag
  AX6_INTERNALS      : 160-stock Average Correlation (herding), Cap-vs-EW spread, Top10-vs-Rest, 60m NH-NL, Open-TRIN, Arms EMV, Chande Thrust, Vol-McClellan
  AX7_PATH_TOX       : Truncated Level-2 Path Signatures (Lévy areas for Fut-Spot, EW-Fut, Basis-Fut, Tech-Fin), Volume-Clock VPIN, Kyle's Lambda, Amihud, Hawkes
  AX8_AUCTION_REGIME : Lo-MacKinlay Variance Ratio, Kaufman ER, Crabel NR7+Stretch, Fisher Pivot Range, Camarilla, Williams Oops, DeMark TD9, TTM Squeeze, Cross-day AVWAP
"""
from __future__ import annotations

import csv
import gzip
import json
import math
import zipfile
from pathlib import Path
from typing import Any

import numpy as np

from studies.hk_index_internals.deep_trader_panel import V4_FULL_META, V4_FULL_NPZ, _ema_1d, _exact_rolling_mean
from studies.hk_index_internals.panel import _load_aligned_1m

HKEX_RAW_DIR = Path(".cache/hk_index_internals/hkex_raw")
HKEX_DERIV_GZ = Path(".cache/hk_index_internals/hkex_deriv_2026.json.gz")
UNIVERSE_1M_DIR = Path("data/hk-options-universe-v1/bars_1m")

V5_PANEL_NPZ = Path(".cache/hk_index_internals/panel_v5_8axis_full.npz")
V5_PANEL_META = Path(".cache/hk_index_internals/panel_v5_8axis_full_meta.json")

TOP5_SYMS = ("HK.00700", "HK.09988", "HK.00005", "HK.01299", "HK.03690")
TOP10_SYMS = (
    "HK.00700", "HK.09988", "HK.00005", "HK.01299", "HK.03690",
    "HK.00939", "HK.01398", "HK.00388", "HK.00941", "HK.01810",
)

MONTH_MAP = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}


def _month_ord(cm: str) -> int:
    """Parse HKEX contract month like 'NOV-26' -> sortable int YYYYMM."""
    parts = cm.strip().upper().split("-")
    if len(parts) != 2 or parts[0] not in MONTH_MAP:
        return 999999
    yr = 2000 + int(parts[1])
    return yr * 100 + MONTH_MAP[parts[0]]


def _parse_float(s: str) -> float:
    s = s.strip().replace(",", "").replace("+", "")
    if not s or s == "-":
        return np.nan
    try:
        return float(s)
    except ValueError:
        return np.nan


def _norm_pdf(x: np.ndarray) -> np.ndarray:
    return np.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def _bs_greeks_vec(
    spot: float,
    strikes: np.ndarray,
    ivs: np.ndarray,
    t_yr: float,
    is_call: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Compute BS Gamma, Vanna (dDelta/dSigma), and Charm (-dDelta/dt) per unit contract."""
    if spot <= 0 or t_yr <= 1e-5 or len(strikes) == 0:
        z = np.zeros_like(strikes, dtype=np.float64)
        return z, z, z
    sig = np.clip(ivs, 0.08, 1.50)
    sqrt_t = math.sqrt(t_yr)
    vol_t = sig * sqrt_t
    d1 = (np.log(spot / strikes) + 0.5 * sig * sig * t_yr) / vol_t
    d2 = d1 - vol_t
    pdf = _norm_pdf(d1)
    gamma = pdf / (spot * vol_t)
    # Vanna = -phi(d1) * d2 / sig
    vanna = -pdf * d2 / sig
    # Charm (r=0) = -phi(d1) * (-d2 / (2*t_yr)) = phi(d1) * d2 / (2*t_yr) (same sign for call & put at r=0!)
    charm = pdf * d2 / (2.0 * t_yr)
    return gamma, vanna, charm


def _parse_raw_hsif_term_by_date(dates: list[str]) -> dict[str, dict[str, float]]:
    """Parse raw hsif26MMDD.zip for near-month vs next-month settle roll spread (bp)."""
    out: dict[str, dict[str, float]] = {}
    for d in dates:
        ym = d[2:4] + d[5:7] + d[8:10]
        zp = HKEX_RAW_DIR / f"hsif{ym}.zip"
        if not zp.exists():
            continue
        rows: list[tuple[int, float, float]] = []
        with zipfile.ZipFile(zp) as zf:
            lines = zf.read(zf.namelist()[0]).decode("utf-8", errors="ignore").splitlines()
        in_tbl = False
        for line in lines:
            if line.startswith('"Contract Month"'):
                in_tbl = True
                continue
            if not in_tbl:
                continue
            if "All Contracts" in line:
                break
            if not line.strip():
                continue
            cols = next(csv.reader([line]))
            if len(cols) < 16:
                continue
            mo = _month_ord(cols[0])
            if mo >= 999999:
                continue
            settle = _parse_float(cols[10])
            oi = _parse_float(cols[15])
            if np.isfinite(settle) and settle > 0:
                rows.append((mo, settle, oi if np.isfinite(oi) else 0.0))
        rows.sort(key=lambda x: x[0])
        if len(rows) >= 2:
            # Pick active front (highest OI among first 2 months) vs next month
            s0, s1 = rows[0][1], rows[1][1]
            out[d] = {
                "roll_bp": (s0 - s1) / s0 * 10000.0,
                "front_settle": s0,
                "next_settle": s1,
            }
    return out


def _parse_raw_hsio_term_surface_by_date(dates: list[str]) -> dict[str, dict[str, float]]:
    """Parse raw hsio26MMDD.zip for near-month vs next-month ATM IV, 25D-proxy skew, & butterfly."""
    out: dict[str, dict[str, float]] = {}
    for d in dates:
        ym = d[2:4] + d[5:7] + d[8:10]
        zp = HKEX_RAW_DIR / f"hsio{ym}.zip"
        if not zp.exists():
            continue
        by_m: dict[int, list[tuple[float, str, float, float]]] = {}
        with zipfile.ZipFile(zp) as zf:
            lines = zf.read(zf.namelist()[0]).decode("utf-8", errors="ignore").splitlines()
        in_tbl = False
        for line in lines:
            if line.startswith('"CONTRACT MONTH"'):
                in_tbl = True
                continue
            if not in_tbl:
                continue
            if "TOTAL" in line.upper() or not line.strip():
                continue
            cols = next(csv.reader([line]))
            if len(cols) < 19:
                continue
            mo = _month_ord(cols[0])
            if mo >= 999999:
                continue
            k = _parse_float(cols[1])
            cp = cols[2].strip().upper()
            iv = _parse_float(cols[13])  # IV% column in HKEX hsio daily report
            oi = _parse_float(cols[18])
            if cp in ("C", "P") and np.isfinite(k) and k > 0 and np.isfinite(iv) and 5.0 <= iv <= 150.0:
                by_m.setdefault(mo, []).append((k, cp, iv / 100.0, oi if np.isfinite(oi) else 0.0))

        # Keep months with >=10 quoted strikes
        valid_ms = sorted([mo for mo, lst in by_m.items() if len(lst) >= 10])
        if not valid_ms:
            continue

        def _atm_iv_for_month(mo: int, ref_spot: float) -> tuple[float, float, float]:
            lst = by_m[mo]
            ks = np.array([x[0] for x in lst])
            cps = [x[1] for x in lst]
            ivs = np.array([x[2] for x in lst])
            if ref_spot <= 0:
                ref_spot = float(np.median(ks))
            dist = np.abs(ks - ref_spot)
            near = dist <= ref_spot * 0.02
            atm = float(np.median(ivs[near])) if np.any(near) else float(ivs[int(np.argmin(dist))])
            put_otm = [iv for k, cp, iv, _ in lst if cp == "P" and 0.93 * ref_spot <= k <= 0.97 * ref_spot]
            call_otm = [iv for k, cp, iv, _ in lst if cp == "C" and 1.03 * ref_spot <= k <= 1.07 * ref_spot]
            iv_p = float(np.median(put_otm)) if put_otm else np.nan
            iv_c = float(np.median(call_otm)) if call_otm else np.nan
            skew = (iv_p - iv_c) if (np.isfinite(iv_p) and np.isfinite(iv_c)) else np.nan
            bfly = (0.5 * (iv_p + iv_c) - atm) if (np.isfinite(iv_p) and np.isfinite(iv_c)) else np.nan
            return atm, skew, bfly

        # Estimate spot from front-month OI-weighted strike median
        m0 = valid_ms[0]
        ois0 = np.array([x[3] for x in by_m[m0]])
        ks0 = np.array([x[0] for x in by_m[m0]])
        spot_est = float(np.average(ks0, weights=np.maximum(ois0, 1.0)))
        atm0, skew0, bfly0 = _atm_iv_for_month(m0, spot_est)
        term_slope = np.nan
        if len(valid_ms) >= 2:
            atm1, _, _ = _atm_iv_for_month(valid_ms[1], spot_est)
            if np.isfinite(atm0) and np.isfinite(atm1):
                term_slope = atm0 - atm1  # >0 backwardation (panic), <0 contango (calm)
        out[d] = {
            "atm_iv": atm0,
            "term_slope": term_slope,
            "skew": skew0,
            "butterfly": bfly0,
        }
    return out


# Official pre-published HKEX / Hong Kong public holidays (independent of dataset truncation!)
_HKEX_HOLIDAYS: frozenset[str] = frozenset({
    # 2025 (for any lookback boundary)
    "2025-01-01", "2025-01-29", "2025-01-30", "2025-01-31", "2025-04-04",
    "2025-04-18", "2025-04-21", "2025-05-01", "2025-05-05", "2025-07-01",
    "2025-10-01", "2025-10-07", "2025-10-29", "2025-12-25", "2025-12-26",
    # 2026 official HKEX public holidays
    "2026-01-01", "2026-02-17", "2026-02-18", "2026-02-19", "2026-04-03",
    "2026-04-06", "2026-04-07", "2026-05-01", "2026-05-25", "2026-06-19",
    "2026-07-01", "2026-10-01", "2026-10-19", "2026-12-25",
    # 2027 Q1 boundary
    "2027-01-01",
})


def _compute_settlement_dte_map(dates: list[str]) -> dict[str, int]:
    """HKEX monthly futures/options settle on the 2nd-to-last HK trading day of each month.

    Computed strictly from the pre-published calendar of HKEX trading days (weekdays minus
    official HKEX holidays), NEVER from the truncation endpoint of `dates`, so appending
    future dates to a dataset NEVER alters any historical date's DTE.
    """
    import datetime as _dt

    if not dates:
        return {}
    years = sorted({int(d[:4]) for d in dates})
    start_d = _dt.date(min(years), 1, 1)
    end_d = _dt.date(max(years) + 1, 2, 28)

    cal: list[str] = []
    cur = start_d
    while cur <= end_d:
        ds = cur.isoformat()
        if cur.weekday() < 5 and ds not in _HKEX_HOLIDAYS:
            cal.append(ds)
        cur += _dt.timedelta(days=1)

    by_ym: dict[str, list[int]] = {}
    for idx, ds in enumerate(cal):
        by_ym.setdefault(ds[:7], []).append(idx)
    settle_idxs = sorted(idxs[-2] for idxs in by_ym.values() if len(idxs) >= 2)
    cal_pos = {ds: idx for idx, ds in enumerate(cal)}

    out: dict[str, int] = {}
    for d in dates:
        pos = cal_pos.get(d)
        if pos is None:
            # Fallback for unexpected non-calendar date: find first calendar day >= d
            pos = next((i for i, c in enumerate(cal) if c >= d), len(cal) - 1)
        nxt = [si for si in settle_idxs if si >= pos]
        out[d] = int(nxt[0] - pos) if nxt else 15
    return out


def _compute_ax1_ax2_ax4_deriv_layers(
    arrays: dict[str, np.ndarray],
    dates: list[str],
    day_starts: np.ndarray,
    day_ends: np.ndarray,
) -> dict[str, np.ndarray]:
    """Compute AX1 (Options Gamma/HVL/Charm/Vanna/DTE), AX2 (Full-Ladder CBBC/DW), AX4 (VRP/Term/Skew/Bfly)."""
    n = len(arrays["hhmm"])
    out = {
        "ax1_hvl_dist_atr": np.full(n, np.nan),
        "ax1_net_gex_live": np.full(n, np.nan),
        "ax1_charm_flow": np.full(n, np.nan),
        "ax1_vanna_flow": np.full(n, np.nan),
        "ax1_call_wall_dist_atr": np.full(n, np.nan),
        "ax1_put_wall_dist_atr": np.full(n, np.nan),
        "ax1_dte_monthly": np.full(n, np.nan),
        "ax1_is_settle_week": np.zeros(n, dtype=np.float64),
        "ax2_cbbc_kill_ratio_150": np.full(n, np.nan),
        "ax2_cbbc_kill_ratio_300": np.full(n, np.nan),
        "ax2_cbbc_bull_mag_atr": np.full(n, np.nan),
        "ax2_cbbc_bear_mag_atr": np.full(n, np.nan),
        "ax2_cbbc_retail_acc3d": np.full(n, np.nan),
        "ax2_dw_vs_cbbc_div": np.full(n, np.nan),
        "ax2_cbbc_ko_imbal_15m": np.zeros(n, dtype=np.float64),
        "ax4_vrp_5d": np.full(n, np.nan),
        "ax4_vrp_20d": np.full(n, np.nan),
        "ax4_iv_term_slope": np.full(n, np.nan),
        "ax4_iv_skew": np.full(n, np.nan),
        "ax4_iv_skew_chg3d": np.full(n, np.nan),
        "ax4_iv_butterfly": np.full(n, np.nan),
        "ax5_hsif_roll_bp": np.full(n, np.nan),
        "ax5_hsif_roll_chg3d": np.full(n, np.nan),
    }

    with gzip.open(HKEX_DERIV_GZ, "rt", encoding="utf-8") as f:
        hkex = json.load(f)
    hsio_map = hkex.get("hsio", {})
    cbbc_map = hkex.get("cbbc_hsi", {})
    hsif_term = _parse_raw_hsif_term_by_date(dates)
    hsio_surf = _parse_raw_hsio_term_surface_by_date(dates)
    dte_map = _compute_settlement_dte_map(dates)

    # Strictly causal T-1 daily histories
    day_close_ret_hist: list[float] = []
    prev_day_close = np.nan
    skew_hist: list[float] = []
    roll_hist: list[float] = []
    cbbc_ret_hist: list[float] = []
    dw_net_hist: list[float] = []

    for di, (s, e) in enumerate(zip(day_starts, day_ends)):
        d = dates[di]
        m = e - s
        cl = arrays["hsi_close"][s:e]
        hi = arrays["hsi_high"][s:e]
        lo = arrays["hsi_low"][s:e]
        atr = float(arrays["hsi_day_atr14"][s])
        if not np.isfinite(atr) or atr <= 0:
            atr = float(cl[0]) * 0.015 if np.isfinite(cl[0]) else 350.0
        dte = dte_map.get(d, 15)
        out["ax1_dte_monthly"][s:e] = float(dte)
        out["ax1_is_settle_week"][s:e] = 1.0 if dte <= 3 else 0.0

        # T-1 day key (strictly < di!)
        prev_d = dates[di - 1] if di >= 1 else None
        if prev_d is not None:
            # --- AX1: Full-strike BS Gamma Profile, Zero-Gamma Flip (HVL), Charm, Vanna ---
            ho = hsio_map.get(prev_d)
            if ho and ho.get("call_oi_by_k") and ho.get("put_oi_by_k"):
                c_oi_d = {float(k): float(v) for k, v in ho["call_oi_by_k"].items() if float(v) > 0}
                p_oi_d = {float(k): float(v) for k, v in ho["put_oi_by_k"].items() if float(v) > 0}
                iv_c_d = {float(k): float(v) for k, v in ho.get("iv_c", {}).items() if float(v) > 0}
                iv_p_d = {float(k): float(v) for k, v in ho.get("iv_p", {}).items() if float(v) > 0}
                all_ks = sorted(set(c_oi_d.keys()) | set(p_oi_d.keys()))
                if all_ks:
                    ks_arr = np.array(all_ks, dtype=np.float64)
                    c_oi = np.array([c_oi_d.get(k, 0.0) for k in all_ks], dtype=np.float64)
                    p_oi = np.array([p_oi_d.get(k, 0.0) for k in all_ks], dtype=np.float64)
                    med_iv = float(arrays["t1_hsio_atm_iv"][s])
                    if not np.isfinite(med_iv) or med_iv <= 0.05:
                        med_iv = 0.22
                    ivc = np.array([iv_c_d.get(k, med_iv) for k in all_ks], dtype=np.float64)
                    ivp = np.array([iv_p_d.get(k, med_iv) for k in all_ks], dtype=np.float64)
                    # Note: HKEX iv_c/iv_p in json may be 0.20 or 20.0; normalize safely
                    if np.nanmedian(ivc) > 3.0:
                        ivc = ivc / 100.0
                    if np.nanmedian(ivp) > 3.0:
                        ivp = ivp / 100.0

                    t_yr = max(1.0, float(dte)) / 252.0
                    call_wall = float(ks_arr[int(np.argmax(c_oi))]) if np.sum(c_oi) > 0 else np.nan
                    put_wall = float(ks_arr[int(np.argmax(p_oi))]) if np.sum(p_oi) > 0 else np.nan
                    if np.isfinite(call_wall):
                        out["ax1_call_wall_dist_atr"][s:e] = (call_wall - cl) / atr
                    if np.isfinite(put_wall):
                        out["ax1_put_wall_dist_atr"][s:e] = (cl - put_wall) / atr

                    # Compute HVL (Zero-Gamma Flip) on a 41-point grid around T-1 close (strictly causal!)
                    ref_px = prev_day_close if np.isfinite(prev_day_close) else float(cl[0])
                    grid = np.linspace(ref_px * 0.90, ref_px * 1.10, 41)
                    g_vals = np.empty(len(grid), dtype=np.float64)
                    for gi, gp in enumerate(grid):
                        gc, _, _ = _bs_greeks_vec(gp, ks_arr, ivc, t_yr, np.ones_like(ks_arr))
                        gp_, _, _ = _bs_greeks_vec(gp, ks_arr, ivp, t_yr, np.zeros_like(ks_arr))
                        # Standard dealer convention: dealers long calls / short puts -> net GEX = sum(c_oi*gc - p_oi*gp_)
                        g_vals[gi] = float(np.sum(c_oi * gc - p_oi * gp_))
                    sign_chg = np.where(np.diff(np.sign(g_vals)) != 0)[0]
                    if len(sign_chg) > 0:
                        # Closest zero crossing to ref_px
                        cross_pxs = []
                        for idx_c in sign_chg:
                            g0, g1 = g_vals[idx_c], g_vals[idx_c + 1]
                            frac = abs(g0) / (abs(g0) + abs(g1) + 1e-12)
                            cross_pxs.append(grid[idx_c] + frac * (grid[idx_c + 1] - grid[idx_c]))
                        hvl = min(cross_pxs, key=lambda x: abs(x - ref_px))
                    else:
                        hvl = float(grid[int(np.argmin(np.abs(g_vals)))])
                    out["ax1_hvl_dist_atr"][s:e] = np.clip((cl - hvl) / atr, -4.0, 4.0)

                    # Evaluate live intraday Net GEX, Vanna, Charm at every 5th bar (interpolated/held causally)
                    tot_oi = max(float(np.sum(c_oi) + np.sum(p_oi)), 1.0)
                    cur_gex = cur_van = cur_chm = np.nan
                    for i in range(m):
                        if i % 5 == 0 and np.isfinite(cl[i]) and cl[i] > 0:
                            px = float(cl[i])
                            gc, vc, chc = _bs_greeks_vec(px, ks_arr, ivc, t_yr, np.ones_like(ks_arr))
                            gp_, vp, chp = _bs_greeks_vec(px, ks_arr, ivp, t_yr, np.zeros_like(ks_arr))
                            cur_gex = float(np.sum(c_oi * gc - p_oi * gp_)) * (px * px * 0.01) / tot_oi
                            cur_van = float(np.sum(c_oi * vc - p_oi * vp)) / tot_oi
                            cur_chm = float(np.sum(c_oi * chc - p_oi * chp)) / tot_oi
                        out["ax1_net_gex_live"][s + i] = cur_gex
                        out["ax1_vanna_flow"][s + i] = cur_van
                        out["ax1_charm_flow"][s + i] = cur_chm

            # --- AX2: Full-Ladder CBBC Kill-Yield Ratio & Magnet Distance (strictly causal alive filter!) ---
            cb = cbbc_map.get(prev_d)
            if cb:
                b_bins = [(float(k), float(v)) for k, v in cb.get("bull_bins", {}).items() if float(v) > 0]
                s_bins = [(float(k), float(v)) for k, v in cb.get("bear_bins", {}).items() if float(v) > 0]
                if b_bins or s_bins:
                    bk = np.array([x[0] for x in b_bins], dtype=np.float64) if b_bins else np.array([])
                    bv = np.array([x[1] for x in b_bins], dtype=np.float64) if b_bins else np.array([])
                    sk = np.array([x[0] for x in s_bins], dtype=np.float64) if s_bins else np.array([])
                    sv = np.array([x[1] for x in s_bins], dtype=np.float64) if s_bins else np.array([])
                    run_lo = np.minimum.accumulate(np.where(np.isfinite(lo), lo, np.inf))
                    run_hi = np.maximum.accumulate(np.where(np.isfinite(hi), hi, -np.inf))
                    for i in range(m):
                        px = float(cl[i])
                        if not np.isfinite(px) or px <= 0:
                            continue
                        # Alive causally: bull call < running low up to bar i; bear call > running high up to bar i
                        ab = (bk < run_lo[i]) if len(bk) else np.array([], dtype=bool)
                        as_ = (sk > run_hi[i]) if len(sk) else np.array([], dtype=bool)
                        for pts, key in ((150.0, "ax2_cbbc_kill_ratio_150"), (300.0, "ax2_cbbc_kill_ratio_300")):
                            b_in = float(np.sum(bv[ab & (bk >= px - pts)])) if len(bk) else 0.0
                            s_in = float(np.sum(sv[as_ & (sk <= px + pts)])) if len(sk) else 0.0
                            out[key][s + i] = math.log((10.0 + b_in) / (10.0 + s_in))
                        if len(bk) and np.any(ab):
                            idx_b = np.where(ab)[0]
                            top_b = idx_b[int(np.argmax(bv[idx_b]))]
                            out["ax2_cbbc_bull_mag_atr"][s + i] = (px - bk[top_b]) / atr
                        if len(sk) and np.any(as_):
                            idx_s = np.where(as_)[0]
                            top_s = idx_s[int(np.argmax(sv[idx_s]))]
                            out["ax2_cbbc_bear_mag_atr"][s + i] = (sk[top_s] - px) / atr

                # 3-day retail CBBC accumulation acceleration & DW-vs-CBBC sharp-vs-square divergence
                tot_eq = float(cb.get("bull_total_eq", 0.0)) + float(cb.get("bear_total_eq", 0.0))
                r_net = (float(cb.get("bull_retail_net_eq", 0.0)) - float(cb.get("bear_retail_net_eq", 0.0))) / max(tot_eq, 100.0)
                cbbc_ret_hist.append(r_net)
                if len(cbbc_ret_hist) >= 3:
                    out["ax2_cbbc_retail_acc3d"][s:e] = float(np.sum(cbbc_ret_hist[-3:]))
                dw_v = float(arrays["t1_dw_retail_net_diff"][s])
                if np.isfinite(dw_v):
                    dw_net_hist.append(dw_v)
                if len(cbbc_ret_hist) >= 10 and len(dw_net_hist) >= 10:
                    zc = (cbbc_ret_hist[-1] - float(np.mean(cbbc_ret_hist[:-1]))) / (float(np.std(cbbc_ret_hist[:-1])) + 1e-6)
                    zd = (dw_net_hist[-1] - float(np.mean(dw_net_hist[:-1]))) / (float(np.std(dw_net_hist[:-1])) + 1e-6)
                    out["ax2_dw_vs_cbbc_div"][s:e] = np.clip(zd - zc, -5.0, 5.0)

            out["ax2_cbbc_ko_imbal_15m"][s:e] = (
                arrays["cbbc_bull_killed_15m"][s:e] - arrays["cbbc_bear_killed_15m"][s:e]
            )

            # --- AX4: VRP, IV Term Structure, Skew, ΔSkew, Butterfly ---
            sf = hsio_surf.get(prev_d)
            if sf:
                atm_iv = sf["atm_iv"]
                out["ax4_iv_term_slope"][s:e] = sf["term_slope"]
                out["ax4_iv_skew"][s:e] = sf["skew"]
                out["ax4_iv_butterfly"][s:e] = sf["butterfly"]
                if np.isfinite(sf["skew"]):
                    skew_hist.append(sf["skew"])
                    if len(skew_hist) >= 4:
                        out["ax4_iv_skew_chg3d"][s:e] = skew_hist[-1] - skew_hist[-4]
                if np.isfinite(atm_iv):
                    if len(day_close_ret_hist) >= 5:
                        rv5 = float(np.std(day_close_ret_hist[-5:])) * math.sqrt(252.0)
                        out["ax4_vrp_5d"][s:e] = atm_iv * atm_iv - rv5 * rv5
                    if len(day_close_ret_hist) >= 20:
                        rv20 = float(np.std(day_close_ret_hist[-20:])) * math.sqrt(252.0)
                        out["ax4_vrp_20d"][s:e] = atm_iv * atm_iv - rv20 * rv20

            # --- AX5: hsif Near-vs-Next Roll Spread ---
            rt = hsif_term.get(prev_d)
            if rt and np.isfinite(rt["roll_bp"]):
                out["ax5_hsif_roll_bp"][s:e] = rt["roll_bp"]
                roll_hist.append(rt["roll_bp"])
                if len(roll_hist) >= 4:
                    out["ax5_hsif_roll_chg3d"][s:e] = roll_hist[-1] - roll_hist[-4]

        # Update strictly-past daily return history AFTER day di finishes
        day_c = float(cl[-1]) if np.isfinite(cl[-1]) else np.nan
        if np.isfinite(prev_day_close) and np.isfinite(day_c) and prev_day_close > 0:
            day_close_ret_hist.append(math.log(day_c / prev_day_close))
        if np.isfinite(day_c):
            prev_day_close = day_c

    return out


def _compute_ax6_160stock_internals(
    arrays: dict[str, np.ndarray],
    dates: list[str],
    day_starts: np.ndarray,
    day_ends: np.ndarray,
) -> dict[str, np.ndarray]:
    """Compute AX6 (Average Correlation/Herding, Cap-vs-EW, Top10-vs-Rest, 60m NH-NL, Open-TRIN, Chande Thrust, Vol-McClellan) & AX5 Top5 lead."""
    n = len(arrays["hhmm"])
    hhmm_full = arrays["hhmm"]
    uniq_tks = [
        f"{dates[di]} {int(hh) // 100:02d}:{int(hh) % 100:02d}:00"
        for di, (s, e) in enumerate(zip(day_starts, day_ends))
        for hh in hhmm_full[s:e]
    ]
    tk_to_idx = {tk: i for i, tk in enumerate(uniq_tks)}

    stock_files = sorted(
        p for p in UNIVERSE_1M_DIR.glob("HK.*.csv.gz")
        if p.stem.replace(".csv", "") not in {
            "HK.800000", "HK.800700", "HK.02800", "HK.03033", "HK.02828", "HK.02822", "HK.03188",
            "HK.07200", "HK.07500", "HK.07226", "HK.07552",
        }
    )

    ew_ret_sum = np.zeros(n, dtype=np.float64)
    ew_ret_cnt = np.zeros(n, dtype=np.float64)
    top10_sum = np.zeros(n, dtype=np.float64)
    top10_cnt = np.zeros(n, dtype=np.float64)
    rest_sum = np.zeros(n, dtype=np.float64)
    rest_cnt = np.zeros(n, dtype=np.float64)
    top5_r5_sum = np.zeros(n, dtype=np.float64)
    top5_r5_cnt = np.zeros(n, dtype=np.float64)

    # 30m herding / average correlation accumulators: mean(r30_i) & mean(|r30_i|) & Chande thrust
    r30_sum = np.zeros(n, dtype=np.float64)
    r30_abs_sum = np.zeros(n, dtype=np.float64)
    r30_cnt = np.zeros(n, dtype=np.float64)
    thrust_up = np.zeros(n, dtype=np.float64)
    thrust_dn = np.zeros(n, dtype=np.float64)
    nh60_cnt = np.zeros(n, dtype=np.float64)
    nl60_cnt = np.zeros(n, dtype=np.float64)
    hl_tot = np.zeros(n, dtype=np.float64)

    # 1m Open-TRIN & Vol-McClellan accumulators
    adv_1m = np.zeros(n, dtype=np.float64)
    dec_1m = np.zeros(n, dtype=np.float64)
    upv_1m = np.zeros(n, dtype=np.float64)
    dnv_1m = np.zeros(n, dtype=np.float64)

    top10_set = set(TOP10_SYMS)
    top5_set = set(TOP5_SYMS)

    for p in stock_files:
        sym = p.name.replace(".csv.gz", "")
        op, hi, lo, cl, vol, _hb = _load_aligned_1m(p, tk_to_idx, n, day_starts, day_ends, ffill_close=True)
        for s, e in zip(day_starts, day_ends):
            m = e - s
            so, sc, sv = op[s:e], cl[s:e], vol[s:e]
            sh, sl = hi[s:e], lo[s:e]
            valid = np.isfinite(sc) & (sc > 0)
            if not np.any(valid):
                continue
            f_rel = int(np.argmax(valid))
            do = float(so[f_rel])
            if not np.isfinite(do) or do <= 0:
                continue
            ret_open = np.where(valid, np.clip((sc / do - 1.0) * 10000.0, -1500.0, 1500.0), 0.0)
            v_f = valid.astype(np.float64)
            ew_ret_sum[s:e] += ret_open
            ew_ret_cnt[s:e] += v_f
            if sym in top10_set:
                top10_sum[s:e] += ret_open
                top10_cnt[s:e] += v_f
            else:
                rest_sum[s:e] += ret_open
                rest_cnt[s:e] += v_f

            # 1m delta & dollar volume for Open-TRIN / Vol-McClellan
            if m > 1:
                dv = np.where(valid & np.isfinite(sv) & (sv > 0), sv * sc, 0.0)
                d1 = np.zeros(m, dtype=np.float64)
                d1[1:] = sc[1:] - sc[:-1]
                up_m = valid & (d1 > 0)
                dn_m = valid & (d1 < 0)
                adv_1m[s:e] += up_m.astype(np.float64)
                dec_1m[s:e] += dn_m.astype(np.float64)
                upv_1m[s:e] += np.where(up_m, dv, 0.0)
                dnv_1m[s:e] += np.where(dn_m, dv, 0.0)

            # 5m return for Top-5 lead-lag
            if sym in top5_set and m > 5:
                ok5 = valid[5:] & valid[:-5]
                r5 = np.where(ok5, np.clip((sc[5:] / sc[:-5] - 1.0) * 10000.0, -500.0, 500.0), 0.0)
                top5_r5_sum[s + 5 : e] += r5
                top5_r5_cnt[s + 5 : e] += ok5.astype(np.float64)

            # 30m return for Average Correlation / Herding & Chande Thrust
            if m > 30:
                ok30 = valid[30:] & valid[:-30]
                r30 = np.where(ok30, np.clip((sc[30:] / sc[:-30] - 1.0) * 10000.0, -800.0, 800.0), 0.0)
                r30_sum[s + 30 : e] += r30
                r30_abs_sum[s + 30 : e] += np.abs(r30)
                r30_cnt[s + 30 : e] += ok30.astype(np.float64)
                # 30m rolling dollar volume
                dv_arr = np.where(valid & np.isfinite(sv) & (sv > 0), sv * sc, 0.0)
                cs_dv = np.cumsum(dv_arr)
                dv30 = cs_dv[30:] - cs_dv[:-30]
                thrust_up[s + 30 : e] += np.where(ok30 & (r30 > 0), dv30 * r30, 0.0)
                thrust_dn[s + 30 : e] += np.where(ok30 & (r30 < 0), dv30 * (-r30), 0.0)

            # 60m Intraday New Highs / New Lows (strictly causal sliding window max/min)
            if m > 60:
                # Vectorized causal 60-bar max/min using stride tricks
                h_clean = np.where(valid & np.isfinite(sh), sh, -np.inf)
                l_clean = np.where(valid & np.isfinite(sl), sl, np.inf)
                win_h = np.lib.stride_tricks.sliding_window_view(h_clean, 60)
                win_l = np.lib.stride_tricks.sliding_window_view(l_clean, 60)
                prev_max = np.max(win_h[:-1], axis=1)
                prev_min = np.min(win_l[:-1], axis=1)
                ok60 = valid[60:] & np.isfinite(prev_max) & np.isfinite(prev_min)
                nh60_cnt[s + 60 : e] += (ok60 & (sc[60:] >= prev_max)).astype(np.float64)
                nl60_cnt[s + 60 : e] += (ok60 & (sc[60:] <= prev_min)).astype(np.float64)
                hl_tot[s + 60 : e] += ok60.astype(np.float64)

    ew_bp = np.where(ew_ret_cnt >= 30, ew_ret_sum / np.maximum(ew_ret_cnt, 1.0), np.nan)
    top10_bp = np.where(top10_cnt >= 5, top10_sum / np.maximum(top10_cnt, 1.0), np.nan)
    rest_bp = np.where(rest_cnt >= 25, rest_sum / np.maximum(rest_cnt, 1.0), np.nan)

    # Cap-weighted HSI open return
    hsi_open_bp = np.full(n, np.nan)
    hsi_r5 = np.full(n, np.nan)
    for s, e in zip(day_starts, day_ends):
        m = e - s
        hc = arrays["hsi_close"][s:e]
        ho = float(arrays["hsi_open"][s])
        if np.isfinite(ho) and ho > 0:
            hsi_open_bp[s:e] = (hc / ho - 1.0) * 10000.0
        if m > 5:
            hsi_r5[s + 5 : e] = (hc[5:] / np.where(hc[:-5] > 0, hc[:-5], np.nan) - 1.0) * 10000.0

    top5_r5 = np.where(top5_r5_cnt >= 3, top5_r5_sum / np.maximum(top5_r5_cnt, 1.0), np.nan)

    out = {
        "ax6_ew160_bp": ew_bp,
        "ax6_cap_minus_ew_bp": hsi_open_bp - ew_bp,
        "ax6_top10_minus_rest_bp": top10_bp - rest_bp,
        "ax5_top5_lead_hsi_5m": np.clip(top5_r5 - hsi_r5, -200.0, 200.0),
        "ax6_avg_corr_30m": np.where(
            (r30_cnt >= 30) & (r30_abs_sum > 1e-6),
            np.abs(r30_sum) / np.maximum(r30_abs_sum, 1e-6),
            np.nan,
        ),
        "ax6_chande_thrust_30m": np.where(
            (thrust_up + thrust_dn) > 1e-6,
            (thrust_up - thrust_dn) / np.maximum(thrust_up + thrust_dn, 1e-6),
            np.nan,
        ),
        "ax6_inhl_60m": np.where(hl_tot >= 30, (nh60_cnt - nl60_cnt) / np.maximum(hl_tot, 1.0), np.nan),
        "ax6_open_trin_30m": np.full(n, np.nan),
        "ax6_mcclellan_vol": np.full(n, np.nan),
    }

    # Day-by-day Open-TRIN (30m cumulative ratio) & Volume-Weighted McClellan
    for s, e in zip(day_starts, day_ends):
        m = e - s
        if m > 30:
            ca = np.cumsum(adv_1m[s:e])
            cd = np.cumsum(dec_1m[s:e])
            cu = np.cumsum(upv_1m[s:e])
            cv = np.cumsum(dnv_1m[s:e])
            sa = ca[30:] - ca[:-30]
            sd = cd[30:] - cd[:-30]
            su = cu[30:] - cu[:-30]
            sv_ = cv[30:] - cv[:-30]
            num = (sa + 1.0) / (sd + 1.0)
            den = (su + 1e4) / (sv_ + 1e4)
            out["ax6_open_trin_30m"][s + 30 : e] = np.clip(np.log(num / den), -2.5, 2.5)
        tot_v = upv_1m[s:e] + dnv_1m[s:e]
        v_imb = np.where(tot_v > 1e3, (upv_1m[s:e] - dnv_1m[s:e]) / np.maximum(tot_v, 1.0), 0.0)
        out["ax6_mcclellan_vol"][s:e] = _ema_1d(v_imb, 0.10) - _ema_1d(v_imb, 0.05)

    return out


def _rolling_levy_area(x: np.ndarray, y: np.ndarray, win: int = 30) -> np.ndarray:
    """Exact causal Level-2 Path Signature Lévy Area over rolling `win` bars.

    A^{x,y}_{[t-w,t]} = 0.5 * sum_{k=t-w+1..t} ((X_{k-1} - X_{t-w})*dY_k - (Y_{k-1} - Y_{t-w})*dX_k),
    normalized by local path L2 scale so it is dimensionless & regime-stable.
    Positive A^{x,y} => x systematically moved BEFORE y (x leads y).
    """
    m = len(x)
    out = np.full(m, np.nan, dtype=np.float64)
    if m <= win + 1:
        return out
    for i in range(win, m):
        xs = x[i - win : i + 1]
        ys = y[i - win : i + 1]
        if not (np.all(np.isfinite(xs)) and np.all(np.isfinite(ys))):
            continue
        dx = np.diff(xs)
        dy = np.diff(ys)
        sx = float(np.sqrt(np.sum(dx * dx)))
        sy = float(np.sqrt(np.sum(dy * dy)))
        if sx < 1e-9 or sy < 1e-9:
            out[i] = 0.0
            continue
        x0 = (xs[:-1] - xs[0]) / sx
        y0 = (ys[:-1] - ys[0]) / sy
        levy = 0.5 * float(np.sum(x0 * (dy / sy) - y0 * (dx / sx)))
        out[i] = np.clip(levy, -5.0, 5.0)
    return out


def _compute_ax3_ax4m_ax5m_ax7_ax8(
    arrays: dict[str, np.ndarray],
    day_starts: np.ndarray,
    day_ends: np.ndarray,
) -> dict[str, np.ndarray]:
    """Compute AX3 (LETF/IMOM/Clock), AX4m (Signed Jumps/Roughness), AX5m (Basis Z/ETF mispricing), AX7 (Path Signatures/VPIN/Kyle/Amihud/Hawkes), AX8 (VR/ER/Crabel/Fisher/Camarilla/Oops/TD9/TTM/AVWAP)."""
    n = len(arrays["hhmm"])
    out = {
        # AX3
        "ax3_letf_rebal_hsi": np.full(n, np.nan),
        "ax3_letf_rebal_tech": np.full(n, np.nan),
        "ax3_imom_first30_bp": np.full(n, np.nan),
        "ax3_imom_morn_bp": np.full(n, np.nan),
        "ax3_qhour_mark": np.zeros(n, dtype=np.float64),
        "ax3_session_phase": np.zeros(n, dtype=np.float64),
        # AX4 minute-level
        "ax4_rs_asym_30m": np.full(n, np.nan),
        "ax4_rs_asym_60m": np.full(n, np.nan),
        "ax4_jump_ratio_30m": np.full(n, np.nan),
        "ax4_rough_hurst_60m": np.full(n, np.nan),
        # AX5 minute-level
        "ax5_hsim_basis_z": np.full(n, np.nan),
        "ax5_etf2800_prem_bp": np.full(n, np.nan),
        "ax5_etf3033_prem_bp": np.full(n, np.nan),
        "ax5_a50_lead_hsi_5m": np.full(n, np.nan),
        "ax5_csi300_lead_hsi_5m": np.full(n, np.nan),
        # AX6 futures EMV
        "ax6_arms_emv_15m": np.full(n, np.nan),
        # AX7 Path Signatures & Toxicity
        "ax7_levy_fut_spot_30m": np.full(n, np.nan),
        "ax7_levy_ew_fut_30m": np.full(n, np.nan),
        "ax7_levy_basis_fut_30m": np.full(n, np.nan),
        "ax7_levy_tech_fin_30m": np.full(n, np.nan),
        "ax7_vpin_volclock": np.full(n, np.nan),
        "ax7_kyle_lambda_30m": np.full(n, np.nan),
        "ax7_amihud_30m": np.full(n, np.nan),
        "ax7_hawkes_burst": np.zeros(n, dtype=np.float64),
        # AX8 Auction, Contraction-Expansion & Regime
        "ax8_var_ratio_5m": np.full(n, np.nan),
        "ax8_kaufman_er_30m": np.full(n, np.nan),
        "ax8_nr7_flag": np.zeros(n, dtype=np.float64),
        "ax8_crabel_stretch_z": np.full(n, np.nan),
        "ax8_fisher_pivot_width": np.full(n, np.nan),
        "ax8_vs_fisher_pivot": np.full(n, np.nan),
        "ax8_camarilla_pos": np.full(n, np.nan),
        "ax8_williams_oops": np.zeros(n, dtype=np.float64),
        "ax8_td9_15m": np.zeros(n, dtype=np.float64),
        "ax8_ttm_squeeze": np.zeros(n, dtype=np.float64),
        "ax8_ttm_mom": np.full(n, np.nan),
        "ax8_avwap_prev_hi_atr": np.full(n, np.nan),
        "ax8_avwap_prev_lo_atr": np.full(n, np.nan),
    }

    # Strictly-past cross-day rolling histories
    range_hist: list[float] = []
    stretch_hist: list[float] = []
    daily_vol_hist: list[float] = []
    prev_h = prev_l = prev_c = np.nan
    prev_hi_pv = prev_hi_v = 0.0
    prev_lo_pv = prev_lo_v = 0.0
    # Strictly causal 15m completed closes for DeMark TD9 & 5m completed bars for TTM Squeeze
    c15_hist: list[float] = []
    td_count = 0.0
    b5_c: list[float] = []
    b5_tr: list[float] = []
    # Volume-clock VPIN bucket state (strictly causal)
    vpin_imb_q: list[float] = []
    cur_b_vol = 0.0
    cur_b_buy = 0.0
    cur_b_sell = 0.0

    for di, (s, e) in enumerate(zip(day_starts, day_ends)):
        m = e - s
        hh = arrays["hhmm"][s:e]
        ho = arrays["hsi_open"][s:e]
        hc = arrays["hsi_close"][s:e]
        hpc = float(arrays["hsi_prev_close"][s])
        tc = arrays["hstech_close"][s:e]
        tpc = float(arrays["hstech_prev_close"][s])
        fo = arrays["hsim_open"][s:e]
        fh = arrays["hsim_high"][s:e]
        fl = arrays["hsim_low"][s:e]
        fc = arrays["hsim_close"][s:e]
        fv = np.where(np.isfinite(arrays["hsim_volume"][s:e]) & (arrays["hsim_volume"][s:e] > 0), arrays["hsim_volume"][s:e], 0.0)
        atr = float(arrays["hsi_day_atr14"][s])
        if not np.isfinite(atr) or atr <= 0:
            atr = float(fc[0]) * 0.015 if np.isfinite(fc[0]) else 350.0

        # --- AX3: LETF close rebalance impulse, IMOM, Quarter-Hour & Session Phase ---
        if np.isfinite(hpc) and hpc > 0:
            out["ax3_letf_rebal_hsi"][s:e] = (hc / hpc - 1.0) * 10000.0
        if np.isfinite(tpc) and tpc > 0:
            out["ax3_letf_rebal_tech"][s:e] = (tc / tpc - 1.0) * 10000.0
        m30 = np.where(hh <= 959)[0]
        if len(m30) > 0 and np.isfinite(ho[0]) and ho[0] > 0:
            r_first30 = (float(hc[m30[-1]]) / float(ho[0]) - 1.0) * 10000.0
            out["ax3_imom_first30_bp"][s:e] = np.where(hh >= 1000, r_first30, np.nan)
        mmorn = np.where(hh <= 1159)[0]
        if len(mmorn) > 0 and np.isfinite(ho[0]) and ho[0] > 0:
            r_morn = (float(hc[mmorn[-1]]) / float(ho[0]) - 1.0) * 10000.0
            out["ax3_imom_morn_bp"][s:e] = np.where(hh >= 1300, r_morn, np.nan)
        mins = hh % 100
        out["ax3_qhour_mark"][s:e] = ((mins % 15 == 14) | (mins % 15 == 0)).astype(np.float64)
        phase = np.where(hh <= 1015, 0.0, np.where(hh <= 1159, 1.0, np.where(hh <= 1330, 2.0, np.where(hh <= 1459, 3.0, 4.0))))
        out["ax3_session_phase"][s:e] = phase

        # --- AX4m: Patton-Sheppard Signed Semivariance, BPV Jump Ratio, Roughness Hurst ---
        r1 = np.zeros(m, dtype=np.float64)
        if m > 1:
            ok1 = (fc[1:] > 0) & (fc[:-1] > 0) & np.isfinite(fc[1:]) & np.isfinite(fc[:-1])
            r1[1:] = np.where(ok1, np.log(fc[1:] / np.where(ok1, fc[:-1], 1.0)) * 10000.0, 0.0)
        rp2 = np.where(r1 > 0, r1 * r1, 0.0)
        rn2 = np.where(r1 < 0, r1 * r1, 0.0)
        cs_rp = np.cumsum(rp2)
        cs_rn = np.cumsum(rn2)
        for w, key in ((30, "ax4_rs_asym_30m"), (60, "ax4_rs_asym_60m")):
            if m > w:
                up_s = cs_rp[w:] - cs_rp[:-w]
                dn_s = cs_rn[w:] - cs_rn[:-w]
                out[key][s + w : e] = (up_s - dn_s) / (up_s + dn_s + 1e-6)
        if m > 31:
            abs_r = np.abs(r1)
            bp_term = np.zeros(m, dtype=np.float64)
            bp_term[1:] = (math.pi / 2.0) * abs_r[1:] * abs_r[:-1]
            cs_bp = np.cumsum(bp_term)
            cs_rv = cs_rp + cs_rn
            rv30 = cs_rv[30:] - cs_rv[:-30]
            bp30 = cs_bp[30:] - cs_bp[:-30]
            out["ax4_jump_ratio_30m"][s + 30 : e] = np.clip(1.0 - bp30 / (rv30 + 1e-6), -0.5, 1.0)
        if m > 60:
            r5_log = np.zeros(m, dtype=np.float64)
            r5_log[5:] = np.log(np.where(fc[5:] > 0, fc[5:], 1.0) / np.where(fc[:-5] > 0, fc[:-5], 1.0)) * 10000.0
            for i in range(60, m):
                s1 = float(np.std(r1[i - 59 : i + 1]))
                s5 = float(np.std(r5_log[i - 55 : i + 1 : 5]))
                if s1 > 1e-6 and s5 > 1e-6:
                    out["ax4_rough_hurst_60m"][s + i] = np.clip(math.log(s5 / s1) / math.log(5.0), 0.0, 1.0)
                    out["ax8_var_ratio_5m"][s + i] = np.clip((s5 * s5) / (5.0 * s1 * s1), 0.1, 3.0)

        # --- AX5m: HSImain Basis Z-score, ETF 2800/3033 Premium/Discount, A50/CSI300 5m Lead ---
        bas = arrays["hsim_basis_bp"][s:e]
        b_ma = _exact_rolling_mean(bas, 60)
        b_sq = _exact_rolling_mean(bas * bas, 60)
        b_sd = np.sqrt(np.maximum(b_sq - b_ma * b_ma, 1.0))
        out["ax5_hsim_basis_z"][s:e] = np.clip((bas - b_ma) / np.maximum(b_sd, 3.0), -5.0, 5.0)
        e28_c, e28_o = arrays["etf2800_close"][s:e], float(arrays["etf2800_open"][s])
        e30_c, e30_o = arrays["etf3033_close"][s:e], float(arrays["etf3033_open"][s])
        to0 = float(arrays["hstech_open"][s])
        if np.isfinite(e28_o) and e28_o > 0 and np.isfinite(ho[0]) and ho[0] > 0:
            out["ax5_etf2800_prem_bp"][s:e] = np.clip(((e28_c / e28_o) - (hc / ho[0])) * 10000.0, -150.0, 150.0)
        if np.isfinite(e30_o) and e30_o > 0 and np.isfinite(to0) and to0 > 0:
            out["ax5_etf3033_prem_bp"][s:e] = np.clip(((e30_c / e30_o) - (tc / to0)) * 10000.0, -200.0, 200.0)
        if m > 5:
            h5 = (hc[5:] / np.where(hc[:-5] > 0, hc[:-5], np.nan) - 1.0) * 10000.0
            a50c = arrays["a50_close"][s:e]
            c300c = arrays["csi300_close"][s:e]
            a50_5 = (a50c[5:] / np.where(a50c[:-5] > 0, a50c[:-5], np.nan) - 1.0) * 10000.0
            c300_5 = (c300c[5:] / np.where(c300c[:-5] > 0, c300c[:-5], np.nan) - 1.0) * 10000.0
            out["ax5_a50_lead_hsi_5m"][s + 5 : e] = np.clip(a50_5 - h5, -200.0, 200.0)
            out["ax5_csi300_lead_hsi_5m"][s + 5 : e] = np.clip(c300_5 - h5, -200.0, 200.0)

        # --- AX6: Richard Arms Ease of Movement (EMV) on HSImain ---
        if m > 1:
            mid = 0.5 * (fh + fl)
            dm = np.zeros(m, dtype=np.float64)
            dm[1:] = mid[1:] - mid[:-1]
            br = (fv / 100.0) / np.maximum(fh - fl, 1.0)
            emv1 = np.where(br > 1e-6, dm / br, 0.0)
            out["ax6_arms_emv_15m"][s:e] = np.clip(_exact_rolling_mean(emv1, 15), -50.0, 50.0)

        # --- AX7: Path Signatures (Lévy Areas), Volume-Clock VPIN, Kyle's Lambda, Amihud, Hawkes ---
        f_bp = (fc / float(fc[0]) - 1.0) * 10000.0 if (np.isfinite(fc[0]) and fc[0] > 0) else np.full(m, np.nan)
        h_bp = (hc / float(ho[0]) - 1.0) * 10000.0 if (np.isfinite(ho[0]) and ho[0] > 0) else np.full(m, np.nan)
        ew_bp = arrays["ax6_ew160_bp"][s:e]
        t_bp = arrays["sec_tech_bp"][s:e]
        fin_bp = arrays["sec_fin_bp"][s:e]
        out["ax7_levy_fut_spot_30m"][s:e] = _rolling_levy_area(f_bp, h_bp, 30)
        out["ax7_levy_ew_fut_30m"][s:e] = _rolling_levy_area(ew_bp, f_bp, 30)
        out["ax7_levy_basis_fut_30m"][s:e] = _rolling_levy_area(bas, f_bp, 30)
        out["ax7_levy_tech_fin_30m"][s:e] = _rolling_levy_area(t_bp, fin_bp, 30)

        # Signed volume (CLV * vol) for VPIN & Kyle's Lambda
        rng_b = fh - fl
        clv = np.where(rng_b > 1e-6, (2.0 * fc - fh - fl) / rng_b, np.sign(fc - fo))
        clv = np.clip(np.nan_to_num(clv), -1.0, 1.0)
        svol = clv * fv
        buy_v = 0.5 * (1.0 + clv) * fv
        sell_v = 0.5 * (1.0 - clv) * fv

        # Equal-volume-bucket VPIN using causal trailing 5d median daily volume / 50 buckets
        bucket_sz = float(np.median(daily_vol_hist[-5:])) / 50.0 if len(daily_vol_hist) >= 3 else 1200.0
        bucket_sz = max(bucket_sz, 200.0)
        for i in range(m):
            cur_b_vol += fv[i]
            cur_b_buy += buy_v[i]
            cur_b_sell += sell_v[i]
            while cur_b_vol >= bucket_sz:
                frac = bucket_sz / cur_b_vol
                vpin_imb_q.append(abs(cur_b_buy * frac - cur_b_sell * frac) / bucket_sz)
                if len(vpin_imb_q) > 25:
                    vpin_imb_q.pop(0)
                rem = 1.0 - frac
                cur_b_vol *= rem
                cur_b_buy *= rem
                cur_b_sell *= rem
            if len(vpin_imb_q) >= 10:
                out["ax7_vpin_volclock"][s + i] = float(np.mean(vpin_imb_q))

        # Kyle's Lambda (30m rolling slope of dP on signed volume) & Amihud (|r1|/vol)
        if m > 30:
            amihud_raw = np.abs(r1) / np.maximum(fv, 1.0)
            out["ax7_amihud_30m"][s:e] = np.clip(_exact_rolling_mean(amihud_raw, 30) * 100.0, 0.0, 50.0)
            dp1 = np.zeros(m, dtype=np.float64)
            dp1[1:] = fc[1:] - fc[:-1]
            for i in range(30, m):
                xv = svol[i - 29 : i + 1]
                yv = dp1[i - 29 : i + 1]
                denom = float(np.sum(xv * xv))
                if denom > 1.0:
                    out["ax7_kyle_lambda_30m"][s + i] = np.clip(float(np.sum(xv * yv)) / denom * 100.0, -20.0, 20.0)

        # Hawkes self-exciting burst intensity (tau = 10m)
        rv_slot = arrays["hsim_rvol_slot"][s:e]
        ko_any = (arrays["cbbc_bull_killed_15m"][s:e] > 0) | (arrays["cbbc_bear_killed_15m"][s:e] > 0)
        decay = math.exp(-1.0 / 10.0)
        lam = 0.0
        for i in range(m):
            evt = 1.0 if ((np.isfinite(rv_slot[i]) and rv_slot[i] >= 2.0) or ko_any[i]) else 0.0
            lam = lam * decay + evt
            out["ax7_hawkes_burst"][s + i] = lam

        # --- AX8: Kaufman ER, Crabel NR7+Stretch, Fisher Pivot, Camarilla, Williams Oops, TD9, TTM Squeeze, Cross-Day AVWAP ---
        if m > 30:
            abs_dp = np.abs(np.diff(fc, prepend=fc[0]))
            cs_abs = np.cumsum(abs_dp)
            path_len = cs_abs[30:] - cs_abs[:-30]
            net_move = np.abs(fc[30:] - fc[:-30])
            out["ax8_kaufman_er_30m"][s + 30 : e] = np.clip(net_move / np.maximum(path_len, 1e-6), 0.0, 1.0)

        if len(range_hist) >= 7:
            out["ax8_nr7_flag"][s:e] = 1.0 if range_hist[-1] <= min(range_hist[-7:]) + 1e-6 else 0.0
        if len(stretch_hist) >= 5 and np.isfinite(fo[0]):
            st10 = float(np.mean(stretch_hist[-10:]))
            if st10 > 1.0:
                out["ax8_crabel_stretch_z"][s:e] = np.clip((fc - float(fo[0])) / st10, -5.0, 5.0)
        if np.isfinite(prev_h) and np.isfinite(prev_l) and np.isfinite(prev_c) and prev_h > prev_l:
            pp = (prev_h + prev_l + prev_c) / 3.0
            bc = 0.5 * (prev_h + prev_l)
            tc_p = 2.0 * pp - bc
            p_wid = abs(tc_p - bc)
            out["ax8_fisher_pivot_width"][s:e] = p_wid / atr
            out["ax8_vs_fisher_pivot"][s:e] = np.clip((fc - pp) / atr, -4.0, 4.0)
            prng = prev_h - prev_l
            # Camarilla H4 = prev_c + prng * 1.1 / 2 -> pos = +/-1 at H4/L4, +/-0.5 at H3/L3
            out["ax8_camarilla_pos"][s:e] = np.clip((fc - prev_c) / (prng * 0.55 + 1e-6), -3.0, 3.0)
            # Larry Williams Oops: gapped below prev_l then reclaimed > prev_l (+1); gapped above prev_h then fell < prev_h (-1)
            op0 = float(fo[0])
            if np.isfinite(op0):
                if op0 < prev_l:
                    out["ax8_williams_oops"][s:e] = (fc > prev_l).astype(np.float64)
                elif op0 > prev_h:
                    out["ax8_williams_oops"][s:e] = -(fc < prev_h).astype(np.float64)

        # Cross-day Anchored VWAP from yesterday's high & yesterday's low (strictly causal carry-forward!)
        tp_f = (fh + fl + fc) / 3.0
        if prev_hi_v > 0 and prev_lo_v > 0:
            c_pv = np.cumsum(tp_f * fv)
            c_v = np.cumsum(fv)
            av_hi = (prev_hi_pv + c_pv) / (prev_hi_v + c_v)
            av_lo = (prev_lo_pv + c_pv) / (prev_lo_v + c_v)
            out["ax8_avwap_prev_hi_atr"][s:e] = np.clip((fc - av_hi) / atr, -4.0, 4.0)
            out["ax8_avwap_prev_lo_atr"][s:e] = np.clip((fc - av_lo) / atr, -4.0, 4.0)

        # Strictly causal completed 5m (TTM Squeeze) & 15m (DeMark TD9) bars
        cur_sq = 0.0
        cur_mom = np.nan
        for i in range(m):
            if not np.isfinite(fc[i]):
                continue
            mm = int(hh[i]) % 100
            if mm % 5 == 4 and i >= 4:
                h5 = float(np.nanmax(fh[i - 4 : i + 1]))
                l5 = float(np.nanmin(fl[i - 4 : i + 1]))
                c5 = float(fc[i])
                p5 = b5_c[-1] if b5_c else c5
                tr5 = max(h5 - l5, abs(h5 - p5), abs(l5 - p5))
                b5_c.append(c5)
                b5_tr.append(tr5)
                if len(b5_c) >= 20:
                    w20 = np.array(b5_c[-20:], dtype=np.float64)
                    atr20 = float(np.mean(b5_tr[-20:]))
                    sd20 = float(np.std(w20))
                    # BB(20, 2.0) strictly inside KC(20, 1.5)
                    cur_sq = 1.0 if (2.0 * sd20 < 1.5 * atr20 and atr20 > 1e-6) else 0.0
                    mid20 = 0.5 * (float(np.max(w20)) + float(np.min(w20)))
                    cur_mom = (c5 - 0.5 * (mid20 + float(np.mean(w20)))) / (atr20 + 1e-6)
            out["ax8_ttm_squeeze"][s + i] = cur_sq
            out["ax8_ttm_mom"][s + i] = np.clip(cur_mom, -4.0, 4.0) if np.isfinite(cur_mom) else np.nan

            if mm % 15 == 14 and i >= 14:
                c15 = float(fc[i])
                c15_hist.append(c15)
                if len(c15_hist) >= 5:
                    if c15 > c15_hist[-5]:
                        td_count = min(9.0, td_count + 1.0) if td_count > 0 else 1.0
                    elif c15 < c15_hist[-5]:
                        td_count = max(-9.0, td_count - 1.0) if td_count < 0 else -1.0
                    else:
                        td_count = 0.0
            out["ax8_td9_15m"][s + i] = td_count

        # Update strictly-past daily states AFTER day di finishes
        ok_f = np.isfinite(fc) & (fc > 0)
        if np.any(ok_f):
            dh = float(np.nanmax(fh[ok_f]))
            dl = float(np.nanmin(fl[ok_f]))
            dc = float(fc[ok_f][-1])
            do_f = float(fo[ok_f][0])
            range_hist.append(dh - dl)
            stretch_hist.append(min(abs(dh - do_f), abs(do_f - dl)))
            daily_vol_hist.append(float(np.sum(fv)))
            prev_h, prev_l, prev_c = dh, dl, dc
            # Anchor VWAP from today's high bar and low bar for tomorrow
            i_hi = int(np.nanargmax(np.where(ok_f, fh, -np.inf)))
            i_lo = int(np.nanargmin(np.where(ok_f, fl, np.inf)))
            prev_hi_pv = float(np.sum(tp_f[i_hi:] * fv[i_hi:]))
            prev_hi_v = float(np.sum(fv[i_hi:]))
            prev_lo_pv = float(np.sum(tp_f[i_lo:] * fv[i_lo:]))
            prev_lo_v = float(np.sum(fv[i_lo:]))

    return out


def build_v5_eight_axis_panel(force_rebuild: bool = False) -> tuple[dict[str, np.ndarray], dict[str, Any]]:
    if not force_rebuild and V5_PANEL_NPZ.exists() and V5_PANEL_META.exists():
        meta = json.loads(V5_PANEL_META.read_text(encoding="utf-8"))
        with np.load(V5_PANEL_NPZ, allow_pickle=False) as z:
            return {k: z[k] for k in z.files}, meta

    meta = json.loads(V4_FULL_META.read_text(encoding="utf-8"))
    with np.load(V4_FULL_NPZ, allow_pickle=False) as z:
        arrays = {k: z[k] for k in z.files}

    dates: list[str] = meta["dates"]
    ds, de = arrays["day_starts"], arrays["day_ends"]

    print("[V5 1/3] Parsing raw HKEX hsio/hsif/cbbc/dw -> AX1, AX2, AX4(surface), AX5(roll)...")
    arrays.update(_compute_ax1_ax2_ax4_deriv_layers(arrays, dates, ds, de))

    print("[V5 2/3] Scanning 160 constituent 1m files -> AX6(AvgCorr/Cap-EW/NH-NL/OpenTRIN/Thrust) & AX5(Top5)...")
    arrays.update(_compute_ax6_160stock_internals(arrays, dates, ds, de))

    print("[V5 3/3] Computing AX3(LETF/IMOM/Clock), AX4m(SignedJumps/Rough), AX7(PathSig/VPIN/Kyle/Amihud/Hawkes), AX8(VR/Crabel/Fisher/Camarilla/Oops/TD9/TTM/AVWAP)...")
    arrays.update(_compute_ax3_ax4m_ax5m_ax7_ax8(arrays, ds, de))

    v5_keys = sorted(k for k in arrays if k.startswith("ax"))
    meta_out = dict(meta)
    meta_out["dataset"] = "hk-index-intraday-v5-8axis"
    meta_out["n_features"] = len(arrays)
    meta_out["v5_new_features"] = v5_keys
    meta_out["n_v5_new"] = len(v5_keys)

    V5_PANEL_NPZ.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(V5_PANEL_NPZ, **arrays)
    V5_PANEL_META.write_text(json.dumps(meta_out, indent=2, ensure_ascii=False), encoding="utf-8")
    print(
        f"DONE V5 8-Axis Panel: {len(arrays)} total features ({len(v5_keys)} brand-new V5 features) | "
        f"size={V5_PANEL_NPZ.stat().st_size / 1e6:.2f} MB"
    )
    return arrays, meta_out


if __name__ == "__main__":
    build_v5_eight_axis_panel(force_rebuild=True)
