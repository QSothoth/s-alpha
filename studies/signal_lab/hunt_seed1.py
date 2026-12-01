"""Seed 1 High-Freedom Multi-Family Hunt (Colab 8-core, strict Verify v1 + Intraday MFE/Tail Stats).

Explores 8+ structurally distinct families built strictly on the 5 whitelisted sources
(hkex_options, opend_vol, opend_flow, daily_bars, intraday_bars) across all 15 horizons
(15m..10d), adding same-day intraday MFE / tail-explosion statistics (0DTE option perspective),
Benjamini-Hochberg q_bh alongside strict Sidak p_adj (1-5 grade), and immutable trial ledger.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import math
import multiprocessing as mp
import os
from pathlib import Path
import pickle
import time
from typing import Any, Mapping, Sequence

import numpy as np

from .signal_spec import SignalSpec, evaluate_signal_vectorized, validate_signal_spec
from .sources import (
    DEFAULT_CACHE_DIR,
    DEFAULT_DATA_ROOT,
    DEV_END,
    DEV_START,
    SEALED_TEST_START,
    DayPanel,
    SealedTestAccessError,
    SplitLeakageError,
    guard_label_horizon,
    load_dev_panels,
)
from .verify import (
    HORIZONS,
    PreparedPanel,
    VerifyUniverse,
    _barrel_grade_and_score,
    _record_ledger,
    count_ledger_hypotheses,
    verify_signal,
)

DEFAULT_SEED1_LEDGER = Path(__file__).resolve().parent / "trial_ledger_seed1.jsonl"
DEFAULT_N_PERM_HUNT = 10000


# ---------------------------------------------------------------------------
# Intraday MFE / MAE & 0DTE Tail-Explosion Precomputation (strictly post-entry)
# ---------------------------------------------------------------------------

@dataclass
class IntradayMfeTables:
    """Precomputed post-entry same-day MFE/MAE arrays aligned with VerifyUniverse.prepared."""
    long_mfe: list[np.ndarray]   # per prepared panel: float32 (N,) NaN if unfillable
    short_mfe: list[np.ndarray]
    long_mae: list[np.ndarray]
    short_mae: list[np.ndarray]
    pool_long_mfe: dict[tuple[str, int], np.ndarray]   # (date, slot) -> 1D float32 of all fillable stocks
    pool_short_mfe: dict[tuple[str, int], np.ndarray]


def build_intraday_mfe_tables(universe: VerifyUniverse) -> IntradayMfeTables:
    """Compute exact same-day post-entry MFE/MAE from entry bar j0 (s_i + 1) open to day end.

    Invariant: uses ONLY bars >= j0 (strictly after trigger bar i) and exact same fillability
    criterion as VerifyUniverse._prepare_one.
    """
    long_mfe_list: list[np.ndarray] = []
    short_mfe_list: list[np.ndarray] = []
    long_mae_list: list[np.ndarray] = []
    short_mae_list: list[np.ndarray] = []
    pool_l_acc: dict[tuple[str, int], list[float]] = {}
    pool_s_acc: dict[tuple[str, int], list[float]] = {}

    for prep in universe.prepared:
        p = prep.panel
        n = len(p.closes)
        lmfe = np.full(n, np.nan, dtype=np.float32)
        smfe = np.full(n, np.nan, dtype=np.float32)
        lmae = np.full(n, np.nan, dtype=np.float32)
        smae = np.full(n, np.nan, dtype=np.float32)
        if n > 0:
            # Suffix max(highs) and suffix min(lows) in O(N), ignoring NaN prices safely
            hi_clean = np.where(np.isfinite(p.highs), p.highs, -np.inf)
            lo_clean = np.where(np.isfinite(p.lows) & (p.lows > 0), p.lows, np.inf)
            suf_hi = np.maximum.accumulate(hi_clean[::-1])[::-1]
            suf_lo = np.minimum.accumulate(lo_clean[::-1])[::-1]
            slot_to_idx: dict[int, int] = {}
            for idx in range(n):
                s = int(prep.minute_slots[idx])
                if s >= 0 and s not in slot_to_idx:
                    slot_to_idx[s] = idx

            for i in range(n):
                if not prep.fillable_0m[i]:
                    continue
                s_i = int(prep.minute_slots[i])
                j0 = slot_to_idx.get(s_i + 1)
                if j0 is None:
                    continue
                ep0 = float(p.opens[j0])
                hi_after = float(suf_hi[j0])
                lo_after = float(suf_lo[j0])
                if ep0 <= 0.0 or not (math.isfinite(hi_after) and math.isfinite(lo_after)):
                    continue
                lv = max(0.0, hi_after / ep0 - 1.0)
                sv = max(0.0, 1.0 - lo_after / ep0)
                lmfe[i] = np.float32(lv)
                smfe[i] = np.float32(sv)
                lmae[i] = np.float32(lo_after / ep0 - 1.0)  # <= 0
                smae[i] = np.float32(1.0 - hi_after / ep0)  # <= 0
                key = (p.date, s_i)
                pool_l_acc.setdefault(key, []).append(lv)
                pool_s_acc.setdefault(key, []).append(sv)

        long_mfe_list.append(lmfe)
        short_mfe_list.append(smfe)
        long_mae_list.append(lmae)
        short_mae_list.append(smae)

    pool_long = {k: np.array(v, dtype=np.float32) for k, v in pool_l_acc.items()}
    pool_short = {k: np.array(v, dtype=np.float32) for k, v in pool_s_acc.items()}
    return IntradayMfeTables(
        long_mfe=long_mfe_list,
        short_mfe=short_mfe_list,
        long_mae=long_mae_list,
        short_mae=short_mae_list,
        pool_long_mfe=pool_long,
        pool_short_mfe=pool_short,
    )


def _weighted_quantile(values: np.ndarray, weights: np.ndarray, q: float) -> float:
    """Exact weighted quantile for equal-trigger-weighted pool mixture."""
    if len(values) == 0:
        return 0.0
    order = np.argsort(values)
    v_s = values[order]
    w_s = weights[order]
    cdf = np.cumsum(w_s) / max(1e-12, float(np.sum(w_s)))
    return float(np.interp(q, cdf, v_s))


def compute_candidate_mfe_stats(
    spec: SignalSpec,
    universe: VerifyUniverse,
    mfe_tables: IntradayMfeTables,
) -> dict[str, Any]:
    """Compute intraday MFE tail-explosion stats vs exact same-(date, slot, dir) pool baseline."""
    tr_mfe: list[float] = []
    tr_mae: list[float] = []
    pool_ge2: list[float] = []
    pool_ge3: list[float] = []
    pool_ge5: list[float] = []
    pool_mix_vals: list[np.ndarray] = []
    pool_mix_wts: list[np.ndarray] = []
    n_long = 0
    n_short = 0

    for p_idx, prep in enumerate(universe.prepared):
        p = prep.panel
        sig_arr = evaluate_signal_vectorized(
            spec, p.features, p.available_sources, len(p.closes), scalar_features=p.scalar_features
        )
        if not np.any(sig_arr):
            continue
        seen_dir: set[int] = set()
        for idx in np.flatnonzero(sig_arr):
            d_val = int(sig_arr[idx])
            if d_val in seen_dir:
                continue
            seen_dir.add(d_val)
            if not prep.fillable_0m[idx]:
                continue
            s_i = int(prep.minute_slots[idx])
            key = (p.date, s_i)
            if d_val > 0:
                mv = float(mfe_tables.long_mfe[p_idx][idx])
                av = float(mfe_tables.long_mae[p_idx][idx])
                pool_arr = mfe_tables.pool_long_mfe.get(key)
            else:
                mv = float(mfe_tables.short_mfe[p_idx][idx])
                av = float(mfe_tables.short_mae[p_idx][idx])
                pool_arr = mfe_tables.pool_short_mfe.get(key)
            if not (math.isfinite(mv) and math.isfinite(av)):
                continue
            if d_val > 0:
                n_long += 1
            else:
                n_short += 1
            tr_mfe.append(mv)
            tr_mae.append(av)
            if pool_arr is not None and len(pool_arr) > 0:
                # Promote pool to identical float64 precision before thresholding!
                pa64 = pool_arr.astype(np.float64)
                pa64 = pa64[np.isfinite(pa64)]
                if len(pa64) > 0:
                    pool_ge2.append(float(np.mean(pa64 >= 0.02)))
                    pool_ge3.append(float(np.mean(pa64 >= 0.03)))
                    pool_ge5.append(float(np.mean(pa64 >= 0.05)))
                    pool_mix_vals.append(pa64)
                    pool_mix_wts.append(np.full(len(pa64), 1.0 / len(pa64), dtype=np.float64))

    if not tr_mfe:
        return {
            "n_filled": 0, "n_long": 0, "n_short": 0,
            "mfe_ge_2pct": None, "pool_mfe_ge_2pct": None, "lift_ge_2pct": None,
            "mfe_ge_3pct": None, "pool_mfe_ge_3pct": None, "lift_ge_3pct": None,
            "mfe_ge_5pct": None, "pool_mfe_ge_5pct": None, "lift_ge_5pct": None,
            "mfe_p50_bp": None, "mfe_p75_bp": None, "mfe_p90_bp": None, "pool_mfe_p90_bp": None,
            "mae_p50_bp": None, "mfe_mae_p50_ratio": None,
        }

    arr = np.array(tr_mfe, dtype=np.float64)
    mae_arr = np.array(tr_mae, dtype=np.float64)
    r2 = float(np.mean(arr >= 0.02))
    r3 = float(np.mean(arr >= 0.03))
    r5 = float(np.mean(arr >= 0.05))
    p2 = float(np.mean(pool_ge2)) if pool_ge2 else 0.0
    p3 = float(np.mean(pool_ge3)) if pool_ge3 else 0.0
    p5 = float(np.mean(pool_ge5)) if pool_ge5 else 0.0
    m50 = float(np.percentile(arr, 50))
    m75 = float(np.percentile(arr, 75))
    m90 = float(np.percentile(arr, 90))
    if pool_mix_vals:
        pp90 = _weighted_quantile(np.concatenate(pool_mix_vals), np.concatenate(pool_mix_wts), 0.90)
    else:
        pp90 = 0.0
    mae50 = float(np.percentile(np.abs(mae_arr), 50))

    return {
        "n_filled": len(tr_mfe),
        "n_long": n_long,
        "n_short": n_short,
        "mfe_ge_2pct": round(r2, 4),
        "pool_mfe_ge_2pct": round(p2, 4),
        "lift_ge_2pct": round(r2 / max(1e-4, p2), 2),
        "mfe_ge_3pct": round(r3, 4),
        "pool_mfe_ge_3pct": round(p3, 4),
        "lift_ge_3pct": round(r3 / max(1e-4, p3), 2),
        "mfe_ge_5pct": round(r5, 4),
        "pool_mfe_ge_5pct": round(p5, 4),
        "lift_ge_5pct": round(r5 / max(1e-4, p5), 2),
        "mfe_p50_bp": round(m50 * 10000.0, 1),
        "mfe_p75_bp": round(m75 * 10000.0, 1),
        "mfe_p90_bp": round(m90 * 10000.0, 1),
        "pool_mfe_p90_bp": round(pp90 * 10000.0, 1),
        "mae_p50_bp": round(mae50 * 10000.0, 1),
        "mfe_mae_p50_ratio": round(m50 / max(1e-4, mae50), 2),
    }


def classify_horizon_style(plateau_window: str | None) -> str:
    if not plateau_window:
        return "none"
    start_h, end_h = plateau_window.split("..")
    intraday = {"15m", "30m", "45m", "60m", "90m", "120m", "180m", "close"}
    if end_h in intraday:
        return "intraday_0dte"
    if start_h in intraday and end_h in {"1d", "2d", "3d"}:
        return "intraday_to_overnight"
    if start_h in intraday:
        return "full_span_burst_to_swing"
    if end_h in {"1d", "2d", "3d"}:
        return "short_1_3d"
    return "swing_2_10d"


# ---------------------------------------------------------------------------
# Wave 1: 52 Structurally Distinct White-Box Candidates Across 8+ Families
# ---------------------------------------------------------------------------

def build_wave1_specs() -> list[SignalSpec]:
    """52 diverse hypotheses across 8 structurally different families (all 5 whitelisted sources)."""
    specs: list[SignalSpec] = [
        # === Family 1: IV-Normalized Deep-OTM Call-Only vs Put-Only Asymmetry ===
        SignalSpec(
            signal_id="f1_mon_1dte_iv10_call_only",
            name="F1: Monthly 1DTE IV-OTM z>=1.0 Call-Only + 5m VWAP",
            description="Pure long monthly 1DTE IV-normalized deep-OTM call surge with early 5m VWAP confirmation.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_monthly >= 1 and opt_dte1_mon_iv10_cv_ratio >= vr_min "
                "and opt_dte1_mon_iv10_call_share >= share_min "
                "and m5_closed >= 1 and m5_ret > m5_min and m5_vwap_above > 0 and intra_min_of_day <= max_min"
            ),
            params={"vr_min": 2.0, "share_min": 0.68, "m5_min": 0.002, "max_min": 120.0},
            metadata={"family": "F1_iv_otm_asymmetry", "wave": 1},
        ),
        SignalSpec(
            signal_id="f1_mon_1dte_iv10_call_open15",
            name="F1: Monthly 1DTE IV-OTM z>=1.0 Call-Only + 15m Momentum",
            description="Pure long monthly 1DTE IV-OTM call surge confirmed by 15m positive bar above VWAP.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_monthly >= 1 and opt_dte1_mon_iv10_cv_ratio >= vr_min "
                "and opt_dte1_mon_iv10_call_share >= share_min "
                "and m15_closed >= 1 and m15_ret > m15_min and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
            ),
            params={"vr_min": 1.8, "share_min": 0.65, "m15_min": 0.002, "max_min": 150.0},
            metadata={"family": "F1_iv_otm_asymmetry", "wave": 1},
        ),
        SignalSpec(
            signal_id="f1_mon_1dte_iv10_put_only",
            name="F1: Monthly 1DTE IV-OTM z>=1.0 Put-Only Short",
            description="Pure short mirror testing Call vs Put asymmetry on monthly 1DTE IV-OTM.",
            sources=("hkex_options", "intraday_bars"),
            short_expr=(
                "opt_has_1dte_monthly >= 1 and opt_dte1_mon_iv10_pv_ratio >= vr_min "
                "and opt_dte1_mon_iv10_put_share >= share_min "
                "and m5_closed >= 1 and m5_ret < -m5_min and m5_vwap_above < 0 and intra_min_of_day <= max_min"
            ),
            params={"vr_min": 2.0, "share_min": 0.68, "m5_min": 0.002, "max_min": 120.0},
            metadata={"family": "F1_iv_otm_asymmetry", "wave": 1},
        ),
        SignalSpec(
            signal_id="f1_mon_1dte_iv10_put_hedge_long",
            name="F1: Monthly 1DTE IV-OTM Put Hedge Contrarian Long",
            description="Treats monthly 1DTE IV-OTM put surge as institutional protection -> long when intraday holds VWAP.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_monthly >= 1 and opt_dte1_mon_iv10_pv_ratio >= vr_min "
                "and opt_dte1_mon_iv10_put_share >= share_min "
                "and m15_closed >= 1 and m15_ret > m15_min and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
            ),
            params={"vr_min": 1.8, "share_min": 0.65, "m15_min": 0.002, "max_min": 150.0},
            metadata={"family": "F1_iv_otm_asymmetry", "wave": 1},
        ),
        SignalSpec(
            signal_id="f1_all_1dte_iv10_call_only",
            name="F1: All 1DTE (Weekly+Monthly) IV-OTM z>=1.0 Call-Only",
            description="Exact same params as monthly Call-only to isolate Weekly+Monthly vs Monthly-only cleanly.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_all >= 1 and opt_dte1_all_iv10_cv_ratio >= vr_min "
                "and opt_dte1_all_iv10_call_share >= share_min "
                "and m5_closed >= 1 and m5_ret > m5_min and m5_vwap_above > 0 and intra_min_of_day <= max_min"
            ),
            params={"vr_min": 2.0, "share_min": 0.68, "m5_min": 0.002, "max_min": 120.0},
            metadata={"family": "F1_iv_otm_asymmetry", "wave": 1},
        ),
        SignalSpec(
            signal_id="f1_wk_only_1dte_iv10_call",
            name="F1: Weekly-Only 1DTE IV-OTM Call Surge Long",
            description="Isolates weekly-only 1DTE IV-OTM calls (excluding monthly expiry).",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_is_weekly_only_1dte >= 1 and opt_dte1_all_iv10_cv_ratio >= vr_min "
                "and opt_dte1_all_iv10_call_share >= share_min "
                "and m5_closed >= 1 and m5_ret > m5_min and m5_vwap_above > 0 and intra_min_of_day <= max_min"
            ),
            params={"vr_min": 1.5, "share_min": 0.62, "m5_min": 0.001, "max_min": 150.0},
            metadata={"family": "F1_iv_otm_asymmetry", "wave": 1},
        ),
        SignalSpec(
            signal_id="f1_anyday_iv15_call_only",
            name="F1: Any-Day Deep IV-OTM z>=1.5 Call-Only Surge",
            description="Extreme z>=1.5 IV-normalized Call surge on any trading day + 5m VWAP momentum.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_iv_otm15_cv >= min_ct and opt_iv_otm15_cv_ratio >= vr_min "
                "and opt_iv_otm15_call_share >= share_min "
                "and m5_closed >= 1 and m5_ret > m5_min and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
            ),
            params={"min_ct": 50.0, "vr_min": 2.5, "share_min": 0.72, "m5_min": 0.003, "max_min": 120.0},
            metadata={"family": "F1_iv_otm_asymmetry", "wave": 1},
        ),
        SignalSpec(
            signal_id="f1_pre_expiry_warmup_3d_call",
            name="F1: 2-4DTE Pre-Expiry Warmup 3d IV-OTM Call Build",
            description="Multi-day IV-OTM call accumulation during pre-monthly-expiry warmup window.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_days_since_mon_1dte >= day_min and opt_days_since_mon_1dte <= 25 "
                "and opt_iv10_cv_3d_ratio >= vr_min and opt_iv_otm10_call_share >= share_min "
                "and m15_closed >= 1 and m15_ret > m15_min and intra_vwap_dev > 0 and intra_min_of_day <= 150"
            ),
            params={"day_min": 16.0, "vr_min": 1.8, "share_min": 0.65, "m15_min": 0.002},
            metadata={"family": "F1_iv_otm_asymmetry", "wave": 1},
        ),

        # === Family 2: Dealer Gamma Pin/Unpin & OI Fresh-Opening Shock ===
        SignalSpec(
            signal_id="f2_fresh_open_otm5_call",
            name="F2: OTM5 Fresh-Opening Call OI Surge + 15m Break",
            description="Requires OTM5 call volume to convert into new open interest (fresh opening, not closing).",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_otm5_cv >= min_ct and opt_otm5_cv_ratio >= vr_min "
                "and opt_otm5_fresh_open_call >= fresh_min and opt_otm5_oi_chg_diff >= oi_min "
                "and m15_closed >= 1 and m15_ret > m15_min and intra_vwap_dev > 0 and intra_min_of_day <= 150"
            ),
            params={"min_ct": 150.0, "vr_min": 2.0, "fresh_min": 0.25, "oi_min": 0.30, "m15_min": 0.003},
            metadata={"family": "F2_gamma_oi_unpin", "wave": 1},
        ),
        SignalSpec(
            signal_id="f2_vol_oi_shock_call_break",
            name="F2: Vol/OI Turnover Shock + Call OI Build + ORB15",
            description="High option turnover/OI ratio with expanding Call OI confirmed by 15m ORB upside breakout.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_vol_oi_ratio >= voi_min and opt_call_share >= share_min "
                "and opt_oi_call_chg_ratio >= oic_min and intra_orb15_break >= 1 "
                "and m5_closed >= 1 and intra_vwap_dev > 0 and intra_min_of_day <= 120"
            ),
            params={"voi_min": 0.30, "share_min": 0.62, "oic_min": 0.04},
            metadata={"family": "F2_gamma_oi_unpin", "wave": 1},
        ),
        SignalSpec(
            signal_id="f2_deep_otm10_oi_build_long",
            name="F2: Deep OTM10 Net Call OI Build + VWAP Hold",
            description="Deep OTM>=10% Call volume surge backed by net positive deep-OTM OI build.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_otm10_cv >= min_ct and opt_otm10_cv_ratio >= vr_min "
                "and opt_otm10_oi_chg_diff >= oi_min and opt_otm10_call_share >= share_min "
                "and m5_closed >= 1 and m5_ret > 0.002 and intra_vwap_dev > 0 and intra_min_of_day <= 150"
            ),
            params={"min_ct": 100.0, "vr_min": 2.0, "oi_min": 0.35, "share_min": 0.65},
            metadata={"family": "F2_gamma_oi_unpin", "wave": 1},
        ),
        SignalSpec(
            signal_id="f2_post_mon_unpin_drift_long",
            name="F2: Post-Monthly-Expiry Unpin Drift (T+1/T+2)",
            description="Post-monthly-expiry gamma pin release after strong expiry-1 call activity.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "(opt_was_1dte_mon_prev1 >= 1 or opt_was_1dte_mon_prev2 >= 1) "
                "and opt_prev_dte1_mon_iv10_call_share >= share_min "
                "and m15_closed >= 1 and m15_ret > m15_min and intra_vwap_dev > 0 and intra_min_of_day <= 150"
            ),
            params={"share_min": 0.58, "m15_min": 0.002},
            metadata={"family": "F2_gamma_oi_unpin", "wave": 1},
        ),
        SignalSpec(
            signal_id="f2_post_mon_unpin_orb30",
            name="F2: Post-Monthly-Expiry T+1..T+2 ORB30 Release",
            description="Days 1-2 after monthly expiry with 30m ORB breakout and volume surge.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_days_since_mon_1dte >= 1 and opt_days_since_mon_1dte <= 2 "
                "and opt_tot_vol_ratio >= vr_min and intra_orb30_break >= 1 "
                "and m5_closed >= 1 and m5_vol_ratio >= m5_vr and intra_vwap_dev > 0 and intra_min_of_day <= 180"
            ),
            params={"vr_min": 1.2, "m5_vr": 1.3},
            metadata={"family": "F2_gamma_oi_unpin", "wave": 1},
        ),
        SignalSpec(
            signal_id="f2_oi_put_wall_call_flip_squeeze",
            name="F2: Put-OI Wall + Sudden Call-Share Flip Squeeze",
            description="Heavy Put OI wall with sudden 1-day flip toward Calls + intraday VWAP reclaim.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_oi_pc_ratio >= pc_min and opt_call_share_chg_1d >= flip_min "
                "and opt_tot_vol_ratio >= vr_min and intra_vwap_reclaim >= 1 "
                "and intra_min_of_day >= 20 and intra_min_of_day <= 180"
            ),
            params={"pc_min": 1.05, "flip_min": 0.14, "vr_min": 1.3},
            metadata={"family": "F2_gamma_oi_unpin", "wave": 1},
        ),
        SignalSpec(
            signal_id="f2_post_all_1dte_unpin_break",
            name="F2: Post-Any-1DTE Unpin + 15m Breakout",
            description="Day after any weekly/monthly expiry with 15m upside momentum and HSI relative strength.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_was_1dte_all_prev1 >= 1 and opt_call_share >= share_min "
                "and m15_closed >= 1 and m15_ret >= m15_min and intra_rel_hsi >= rs_min "
                "and intra_vwap_dev > 0 and intra_min_of_day <= 150"
            ),
            params={"share_min": 0.55, "m15_min": 0.003, "rs_min": 0.005},
            metadata={"family": "F2_gamma_oi_unpin", "wave": 1},
        ),

        # === Family 3: Retail Deep-OTM Lottery Mania Contrarian Fade ===
        SignalSpec(
            signal_id="f3_deep_otm_gap_up_fade_short",
            name="F3: Deep-OTM Call Mania + Gap-Up Fail Short",
            description="High deep-OTM call lottery share followed by next-day gap-up that fails below open & VWAP.",
            sources=("hkex_options", "daily_bars", "intraday_bars"),
            short_expr=(
                "opt_has_1dte_monthly < 1 and opt_deep_otm_share >= dsh_min and opt_otm10_call_share >= share_min "
                "and (intra_day_open / d1_prev_close - 1.0) >= gap_min "
                "and intra_ret_open <= -drop_min and intra_vwap_dev < 0 "
                "and m5_closed >= 1 and intra_min_of_day >= 15 and intra_min_of_day <= 150"
            ),
            params={"dsh_min": 0.20, "share_min": 0.68, "gap_min": 0.008, "drop_min": 0.005},
            metadata={"family": "F3_retail_lottery_fade", "wave": 1},
        ),
        SignalSpec(
            signal_id="f3_otm10_call_frenzy_orb_fail_short",
            name="F3: Deep-OTM10 Call Frenzy After Green Day + ORB15 Break Short",
            description="Retail chases deep-OTM10 calls on an up day; next day breaks ORB15 low.",
            sources=("hkex_options", "daily_bars", "intraday_bars"),
            short_expr=(
                "opt_otm10_cv >= min_ct and opt_otm10_cv_ratio >= vr_min and opt_otm10_call_share >= share_min "
                "and d1_ret_1d >= d1_up and intra_orb15_break <= -1 "
                "and intra_vwap_dev < 0 and m5_closed >= 1 and intra_min_of_day <= 120"
            ),
            params={"min_ct": 100.0, "vr_min": 2.2, "share_min": 0.70, "d1_up": 0.015},
            metadata={"family": "F3_retail_lottery_fade", "wave": 1},
        ),
        SignalSpec(
            signal_id="f3_iv15_call_lottery_pm_exhaust_short",
            name="F3: Extreme IV-OTM z>=1.5 Call Mania + PM Exhaustion Short",
            description="Extreme z>=1.5 call mania rolling over from intraday HoD in afternoon session.",
            sources=("hkex_options", "intraday_bars"),
            short_expr=(
                "opt_iv_otm15_cv_ratio >= vr_min and opt_iv_otm15_call_share >= share_min "
                "and intra_min_of_day >= 150 and intra_min_of_day <= 270 "
                "and intra_pullback_from_hod <= -pb_min and intra_vwap_dev < 0 and m15_closed >= 1 and m15_ret < 0"
            ),
            params={"vr_min": 2.5, "share_min": 0.70, "pb_min": 0.012},
            metadata={"family": "F3_retail_lottery_fade", "wave": 1},
        ),
        SignalSpec(
            signal_id="f3_otm10_put_panic_reclaim_long",
            name="F3: Deep-OTM10 Put Panic After Red Day + VWAP Reclaim Long",
            description="Contrarian long when T-1 deep-OTM10 put panic fails and T-day reclaims VWAP.",
            sources=("hkex_options", "daily_bars", "intraday_bars"),
            long_expr=(
                "opt_otm10_pv >= min_ct and opt_otm10_pv_ratio >= vr_min and opt_otm10_put_share >= share_min "
                "and d1_ret_1d <= -d1_dn and intra_vwap_reclaim >= 1 "
                "and m5_closed >= 1 and intra_min_of_day >= 15 and intra_min_of_day <= 180"
            ),
            params={"min_ct": 80.0, "vr_min": 2.0, "share_min": 0.68, "d1_dn": 0.012},
            metadata={"family": "F3_retail_lottery_fade", "wave": 1},
        ),
        SignalSpec(
            signal_id="f3_iv15_put_panic_orb_long",
            name="F3: Extreme IV-OTM z>=1.5 Put Panic + ORB15 Reversal Long",
            description="Contrarian long when extreme z>=1.5 put buying meets next-day ORB15 upside break.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_iv_otm15_pv >= min_ct and opt_iv_otm15_pv_ratio >= vr_min and opt_iv_otm15_put_share >= share_min "
                "and intra_orb15_break >= 1 and intra_vwap_dev > 0 and m5_closed >= 1 and intra_min_of_day <= 120"
            ),
            params={"min_ct": 50.0, "vr_min": 2.2, "share_min": 0.68},
            metadata={"family": "F3_retail_lottery_fade", "wave": 1},
        ),
        SignalSpec(
            signal_id="f3_otm10_fade_two_sided_vwap",
            name="F3: Deep-OTM10 Two-Sided Lottery Fade on VWAP Failure",
            description="Two-sided contrarian: Put panic + VWAP strength -> Long; Call mania + VWAP break -> Short.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_monthly < 1 and opt_otm10_pv >= min_ct and opt_otm10_pv_ratio >= vr_min "
                "and opt_otm10_put_share >= share_min and m15_closed >= 1 and m15_ret >= m15_min "
                "and intra_vwap_dev > 0.002 and intra_min_of_day <= 150"
            ),
            short_expr=(
                "opt_has_1dte_monthly < 1 and opt_otm10_cv >= min_ct and opt_otm10_cv_ratio >= vr_min "
                "and opt_otm10_call_share >= share_min and m15_closed >= 1 and m15_ret <= -m15_min "
                "and intra_vwap_dev < -0.002 and intra_min_of_day <= 150"
            ),
            params={"min_ct": 100.0, "vr_min": 2.2, "share_min": 0.72, "m15_min": 0.004},
            metadata={"family": "F3_retail_lottery_fade", "wave": 1},
        ),

        # === Family 4: Volatility Structure & Skew (IV/HV, IV Rank, Skew + Minute) ===
        SignalSpec(
            signal_id="f4_cheap_iv_call_orb15_long",
            name="F4: Cheap IV/HV + Low IV Rank + OTM Call + ORB15 Long",
            description="Coiled spring: cheap IV relative to HV and 20d range + OTM5 call surge + ORB15 break.",
            sources=("hkex_options", "opend_vol", "intraday_bars"),
            long_expr=(
                "vol_iv_hv_ratio <= ivhv_max and vol_iv_rank_20d <= ivr_max "
                "and opt_otm5_cv_ratio >= vr_min and opt_otm5_call_share >= share_min "
                "and intra_orb15_break >= 1 and intra_vwap_dev > 0 and m5_closed >= 1 and intra_min_of_day <= 120"
            ),
            params={"ivhv_max": 0.95, "ivr_max": 0.40, "vr_min": 1.6, "share_min": 0.60},
            metadata={"family": "F4_vol_skew_structure", "wave": 1},
        ),
        SignalSpec(
            signal_id="f4_cheap_iv_d1_squeeze_break",
            name="F4: Cheap IV + Narrow D1 Range Compression + 15m Break",
            description="Low IV/HV + narrow T-1 bar compression + Call lean breaking out on 15m.",
            sources=("hkex_options", "opend_vol", "daily_bars", "intraday_bars"),
            long_expr=(
                "vol_iv_hv_ratio <= ivhv_max and d1_range_atr_ratio <= rng_max "
                "and opt_call_share >= share_min and m15_closed >= 1 and m15_ret >= m15_min "
                "and m15_vol_ratio >= m15_vr and intra_vwap_dev > 0 and intra_min_of_day <= 150"
            ),
            params={"ivhv_max": 0.92, "rng_max": 0.85, "share_min": 0.58, "m15_min": 0.005, "m15_vr": 1.4},
            metadata={"family": "F4_vol_skew_structure", "wave": 1},
        ),
        SignalSpec(
            signal_id="f4_iv_crush_rebound_long",
            name="F4: Expensive IV Crushing Lower + VWAP Reclaim Long",
            description="Post-fear IV crush (high IV/HV starting to drop) with intraday VWAP reclaim.",
            sources=("opend_vol", "intraday_bars"),
            long_expr=(
                "vol_iv_hv_ratio >= ivhv_min and vol_iv_chg_1d <= -iv_drop "
                "and intra_vwap_reclaim >= 1 and m5_closed >= 1 and intra_rel_hsi > 0 "
                "and intra_min_of_day >= 20 and intra_min_of_day <= 180"
            ),
            params={"ivhv_min": 1.20, "iv_drop": 1.0},
            metadata={"family": "F4_vol_skew_structure", "wave": 1},
        ),
        SignalSpec(
            signal_id="f4_expensive_iv_call_exhaust_short",
            name="F4: Expensive Surging IV + Call Chase Fail Short",
            description="Overpriced expanding IV with call chase breaking below VWAP.",
            sources=("hkex_options", "opend_vol", "intraday_bars"),
            short_expr=(
                "vol_iv_hv_ratio >= ivhv_min and vol_iv_chg_3d >= iv_up "
                "and opt_call_share >= share_min and intra_vwap_dev <= -vdev_min "
                "and m15_closed >= 1 and m15_ret < -0.003 and intra_min_of_day <= 180"
            ),
            params={"ivhv_min": 1.25, "iv_up": 2.5, "share_min": 0.62, "vdev_min": 0.004},
            metadata={"family": "F4_vol_skew_structure", "wave": 1},
        ),
        SignalSpec(
            signal_id="f4_pos_skew_z_surge_long",
            name="F4: Extreme Positive Call-Skew Z-Score + 15m Momentum",
            description="Smart money bidding up OTM Call IV vs Put IV (skew z >= 1.2) + 15m confirm.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_iv_skew_z >= skew_min and opt_call_share >= share_min "
                "and opt_tot_vol_ratio >= vr_min and m15_closed >= 1 and m15_ret >= m15_min "
                "and intra_vwap_dev > 0 and intra_min_of_day <= 150"
            ),
            params={"skew_min": 1.2, "share_min": 0.60, "vr_min": 1.3, "m15_min": 0.003},
            metadata={"family": "F4_vol_skew_structure", "wave": 1},
        ),
        SignalSpec(
            signal_id="f4_neg_skew_panic_fade_long",
            name="F4: Extreme Put-Skew Fear After Pullback + Intraday Strength",
            description="Extreme negative IV skew z-score after 3d drop + T-day strength above VWAP.",
            sources=("hkex_options", "daily_bars", "intraday_bars"),
            long_expr=(
                "opt_iv_skew_z <= -skew_min and d1_ret_3d <= -d3_dn "
                "and intra_ret_open >= ro_min and intra_vwap_dev > 0 "
                "and m15_closed >= 1 and intra_min_of_day >= 15 and intra_min_of_day <= 150"
            ),
            params={"skew_min": 1.2, "d3_dn": 0.02, "ro_min": 0.004},
            metadata={"family": "F4_vol_skew_structure", "wave": 1},
        ),
        SignalSpec(
            signal_id="f4_iv_expand_1dte_call_long",
            name="F4: 1DTE Expanding IV + IV-OTM Call Surge Long",
            description="Event/gamma repricing: IV jumping on 1DTE alongside IV-OTM call surge.",
            sources=("hkex_options", "opend_vol", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_all >= 1 and vol_iv_chg_1d >= iv_up "
                "and opt_dte1_all_iv10_cv_ratio >= vr_min and opt_dte1_all_iv10_call_share >= share_min "
                "and m5_closed >= 1 and m5_ret > 0.001 and intra_vwap_dev > 0 and intra_min_of_day <= 150"
            ),
            params={"iv_up": 0.8, "vr_min": 1.5, "share_min": 0.60},
            metadata={"family": "F4_vol_skew_structure", "wave": 1},
        ),

        # === Family 5: OpenD Main/Super Flow x Deep-OTM Resonance & Divergence ===
        SignalSpec(
            signal_id="f5_inst_flow_iv_otm_resonance_long",
            name="F5: Main Flow Z-Score x IV-OTM Call Resonance Long",
            description="True institutional sweep: strong T-1 main flow z-score + IV-OTM call surge + VWAP.",
            sources=("hkex_options", "opend_flow", "intraday_bars"),
            long_expr=(
                "flow_main_z15 >= fz_min and flow_divergence > 0 "
                "and opt_iv_otm10_cv_ratio >= vr_min and opt_iv_otm10_call_share >= share_min "
                "and m15_closed >= 1 and m15_ret > m15_min and intra_vwap_dev > 0 and intra_min_of_day <= 150"
            ),
            params={"fz_min": 1.0, "vr_min": 1.6, "share_min": 0.60, "m15_min": 0.002},
            metadata={"family": "F5_flow_option_resonance", "wave": 1},
        ),
        SignalSpec(
            signal_id="f5_super_flow_3d_otm_call_long",
            name="F5: 3-Day Super-Order Inflow x OTM5 Call Lean Long",
            description="Persistent 3-day super-large order inflow aligned with OTM5 call demand.",
            sources=("hkex_options", "opend_flow", "intraday_bars"),
            long_expr=(
                "flow_super_3d_ratio >= sf_min and opt_otm5_call_share >= share_min "
                "and opt_otm5_cv_ratio >= vr_min and m15_closed >= 1 and m15_ret > m15_min "
                "and intra_vwap_dev > 0 and intra_min_of_day <= 150"
            ),
            params={"sf_min": 0.015, "share_min": 0.60, "vr_min": 1.4, "m15_min": 0.002},
            metadata={"family": "F5_flow_option_resonance", "wave": 1},
        ),
        SignalSpec(
            signal_id="f5_flow_bull_div_put_hedge_long",
            name="F5: Bullish Divergence (Main Inflow + OTM Put Hedge) Long",
            description="Institutions buying stock (main flow z>=1) while hedging via OTM puts -> long on VWAP hold.",
            sources=("hkex_options", "opend_flow", "intraday_bars"),
            long_expr=(
                "flow_main_z15 >= fz_min and opt_otm5_pv_ratio >= vr_min "
                "and opt_otm5_put_share >= share_min "
                "and m15_closed >= 1 and m15_ret > m15_min and intra_vwap_dev > 0 and intra_min_of_day <= 150"
            ),
            params={"fz_min": 1.0, "vr_min": 1.8, "share_min": 0.60, "m15_min": 0.002},
            metadata={"family": "F5_flow_option_resonance", "wave": 1},
        ),
        SignalSpec(
            signal_id="f5_fake_call_distribution_short",
            name="F5: Bearish Divergence (Deep-OTM Call Bait + Main Outflow) Short",
            description="Fake call pump while main capital dumps and retail buys -> short on VWAP break.",
            sources=("hkex_options", "opend_flow", "intraday_bars"),
            short_expr=(
                "opt_otm10_cv_ratio >= vr_min and opt_otm10_call_share >= share_min "
                "and flow_main_z15 <= -fz_min and flow_retail_ratio > 0 "
                "and m15_closed >= 1 and m15_ret < -m15_min and intra_vwap_dev < 0 and intra_min_of_day <= 180"
            ),
            params={"vr_min": 1.8, "share_min": 0.65, "fz_min": 0.8, "m15_min": 0.003},
            metadata={"family": "F5_flow_option_resonance", "wave": 1},
        ),
        SignalSpec(
            signal_id="f5_flow_accel_1dte_call_long",
            name="F5: 1DTE + Main Flow Acceleration + IV-OTM Call Long",
            description="1DTE IV-OTM call activity backed by positive accelerating T-1 main capital flow.",
            sources=("hkex_options", "opend_flow", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_all >= 1 and opt_dte1_all_iv10_cv_ratio >= vr_min "
                "and opt_dte1_all_iv10_call_share >= share_min and flow_main_ratio >= fm_min "
                "and m5_closed >= 1 and m5_ret > 0.001 and intra_vwap_dev > 0 and intra_min_of_day <= 150"
            ),
            params={"vr_min": 1.5, "share_min": 0.60, "fm_min": 0.01},
            metadata={"family": "F5_flow_option_resonance", "wave": 1},
        ),
        SignalSpec(
            signal_id="f5_retail_frenzy_fade_short",
            name="F5: 3-Day Retail Frenzy + OTM Call Chase + ORB15 Fail Short",
            description="Retail buying frenzy against main outflow + OTM call chase breaking ORB15 low.",
            sources=("hkex_options", "opend_flow", "intraday_bars"),
            short_expr=(
                "flow_retail_3d_ratio >= rf_min and flow_divergence <= -div_min "
                "and opt_otm5_call_share >= share_min and intra_orb15_break <= -1 "
                "and intra_vwap_dev < 0 and m5_closed >= 1 and intra_min_of_day <= 150"
            ),
            params={"rf_min": 0.015, "div_min": 0.015, "share_min": 0.60},
            metadata={"family": "F5_flow_option_resonance", "wave": 1},
        ),

        # === Family 6: Option-Active Stocks x Intraday Microstructure ===
        SignalSpec(
            signal_id="f6_opt_active_orb15_long",
            name="F6: Option-Active + Early 15m ORB Breakout Long",
            description="Elevated T-1 option volume & call lean breaking 15m opening range high with volume.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_tot_vol_ratio >= vr_min and opt_call_share >= share_min "
                "and intra_orb15_break >= 1 and m5_closed >= 1 and m5_vol_ratio >= m5_vr "
                "and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
            ),
            params={"vr_min": 1.5, "share_min": 0.60, "m5_vr": 1.4, "max_min": 75.0},
            metadata={"family": "F6_intraday_microstructure", "wave": 1},
        ),
        SignalSpec(
            signal_id="f6_opt_otm5_orb30_rs_long",
            name="F6: OTM5 Call Surge + 30m ORB Breakout + HSI RS Long",
            description="OTM5 call surge confirming 30m opening range breakout with positive HSI relative strength.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_otm5_cv_ratio >= vr_min and opt_otm5_call_share >= share_min "
                "and intra_orb30_break >= 1 and intra_rel_hsi >= rs_min "
                "and intra_vwap_dev > 0 and m5_closed >= 1 and intra_min_of_day <= 120"
            ),
            params={"vr_min": 1.8, "share_min": 0.65, "rs_min": 0.005},
            metadata={"family": "F6_intraday_microstructure", "wave": 1},
        ),
        SignalSpec(
            signal_id="f6_opt_vwap_sweep_reclaim_long",
            name="F6: IV-OTM Call Active + Intraday VWAP Sweep & Reclaim Long",
            description="Fake dip below VWAP swept and reclaimed on stocks with T-1 IV-OTM call activity.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_iv_otm10_cv_ratio >= vr_min and opt_iv_otm10_call_share >= share_min "
                "and intra_vwap_reclaim >= 1 and m5_closed >= 1 and m5_ret > m5_min "
                "and intra_min_of_day >= 25 and intra_min_of_day <= 180"
            ),
            params={"vr_min": 1.6, "share_min": 0.62, "m5_min": 0.002},
            metadata={"family": "F6_intraday_microstructure", "wave": 1},
        ),
        SignalSpec(
            signal_id="f6_opt_pm_amhigh_accel_long",
            name="F6: Option OTM5 Call + PM Breakout of AM High + Vol Accel",
            description="Afternoon breakout above morning high with accelerating PM volume on OTM5 call stocks.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_otm5_cv_ratio >= vr_min and opt_otm5_call_share >= share_min "
                "and intra_am_high_break >= 1 and intra_pm_vol_accel >= pm_vr "
                "and m5_closed >= 1 and intra_vwap_dev > 0 and intra_min_of_day >= 155 and intra_min_of_day <= 270"
            ),
            params={"vr_min": 1.6, "share_min": 0.60, "pm_vr": 1.2},
            metadata={"family": "F6_intraday_microstructure", "wave": 1},
        ),
        SignalSpec(
            signal_id="f6_opt_late_day_overnight_long",
            name="F6: IV-OTM Call Surge + Late-Day Push into Close (Overnight)",
            description="Strong late-day push near HoD into close on IV-OTM call surge stocks (captures overnight/1d-5d).",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_iv_otm10_cv_ratio >= vr_min and opt_iv_otm10_call_share >= share_min "
                "and intra_min_of_day >= 240 and intra_min_of_day <= 310 "
                "and intra_pos_in_day_range >= pos_min and intra_close_rally_30m >= r30_min "
                "and m5_closed >= 1 and intra_vwap_dev > 0"
            ),
            params={"vr_min": 1.8, "share_min": 0.64, "pos_min": 0.80, "r30_min": 0.005},
            metadata={"family": "F6_intraday_microstructure", "wave": 1},
        ),
        SignalSpec(
            signal_id="f6_opt_hod_shallow_pullback_5m_cov",
            name="F6: Option Call Active + Shallow HoD Pullback + 5m Override 15m",
            description="Morning surge off LoD, shallow pullback from HoD, and 5m overriding 15m back up.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_tot_vol_ratio >= vr_min and opt_call_share >= share_min "
                "and intra_bounce_from_lod >= bnc_min and intra_pullback_from_hod >= -pb_max "
                "and m5_closed >= 1 and cov_5m_over_15m >= 1 and intra_vwap_dev > 0 and intra_min_of_day <= 210"
            ),
            params={"vr_min": 1.5, "share_min": 0.60, "bnc_min": 0.015, "pb_max": 0.015},
            metadata={"family": "F6_intraday_microstructure", "wave": 1},
        ),

        # === Family 7: Expiry Timing Windows (Pre-Expiry Late vs Open vs PM) ===
        SignalSpec(
            signal_id="f7_mon_1dte_early_burst_35m",
            name="F7: Monthly 1DTE IV-OTM Call + First-35m Early Burst",
            description="Fast early-open 0DTE ignition on monthly expiry day (first 35 min).",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_monthly >= 1 and opt_dte1_mon_iv10_cv_ratio >= vr_min "
                "and opt_dte1_mon_iv10_call_share >= share_min "
                "and intra_min_of_day >= 5 and intra_min_of_day <= max_min "
                "and intra_ret_open >= ro_min and intra_vwap_dev > 0"
            ),
            params={"vr_min": 1.8, "share_min": 0.65, "max_min": 35.0, "ro_min": 0.004},
            metadata={"family": "F7_expiry_timing_windows", "wave": 1},
        ),
        SignalSpec(
            signal_id="f7_mon_1dte_pm_reignite",
            name="F7: Monthly 1DTE IV-OTM Call + PM Secondary Ignition",
            description="Afternoon secondary push above VWAP / AM high on monthly expiry day.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_monthly >= 1 and opt_dte1_mon_iv10_cv_ratio >= vr_min "
                "and opt_dte1_mon_iv10_call_share >= share_min "
                "and intra_min_of_day >= 150 and intra_min_of_day <= 265 "
                "and m15_closed >= 1 and m15_ret >= m15_min and intra_vwap_dev > 0"
            ),
            params={"vr_min": 1.6, "share_min": 0.62, "m15_min": 0.002},
            metadata={"family": "F7_expiry_timing_windows", "wave": 1},
        ),
        SignalSpec(
            signal_id="f7_mon_1dte_late_sneak_close",
            name="F7: Monthly 1DTE IV-OTM Call + Late-Day Sneak Into Unpin",
            description="Late-day entry (14:30-15:40) on monthly expiry day holding into post-expiry unpinning.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_monthly >= 1 and opt_dte1_mon_iv10_cv_ratio >= vr_min "
                "and opt_dte1_mon_iv10_call_share >= share_min "
                "and intra_min_of_day >= 240 and intra_min_of_day <= 310 "
                "and intra_pos_in_day_range >= pos_min and intra_vwap_dev > 0"
            ),
            params={"vr_min": 1.6, "share_min": 0.62, "pos_min": 0.60},
            metadata={"family": "F7_expiry_timing_windows", "wave": 1},
        ),
        SignalSpec(
            signal_id="f7_all_1dte_orb15_burst",
            name="F7: All 1DTE IV-OTM Call + 15m ORB Breakout Burst",
            description="0DTE morning breakout: any 1DTE IV-OTM call surge breaking ORB15 high.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_all >= 1 and opt_dte1_all_iv10_cv_ratio >= vr_min "
                "and opt_dte1_all_iv10_call_share >= share_min "
                "and intra_orb15_break >= 1 and intra_vwap_dev > 0 and m5_closed >= 1 and intra_min_of_day <= 90"
            ),
            params={"vr_min": 1.8, "share_min": 0.65},
            metadata={"family": "F7_expiry_timing_windows", "wave": 1},
        ),
        SignalSpec(
            signal_id="f7_pre_mon_late_sneak",
            name="F7: Pre-Monthly-Expiry Window Late-Day Call Sneak",
            description="Late-day sneak-in during days 17..23 since last monthly expiry on OTM5 call surge.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_days_since_mon_1dte >= day_min and opt_days_since_mon_1dte <= 25 "
                "and opt_otm5_cv_ratio >= vr_min and opt_otm5_call_share >= share_min "
                "and intra_min_of_day >= 210 and intra_min_of_day <= 310 "
                "and intra_pos_in_day_range >= pos_min and intra_vwap_dev > 0"
            ),
            params={"day_min": 17.0, "vr_min": 1.8, "share_min": 0.65, "pos_min": 0.72},
            metadata={"family": "F7_expiry_timing_windows", "wave": 1},
        ),
        SignalSpec(
            signal_id="f7_mon_1dte_gap_hold_long",
            name="F7: Monthly 1DTE IV-OTM Call + Gap-Up & Hold VWAP",
            description="Monthly expiry gap-up that holds above VWAP after first 10 minutes.",
            sources=("hkex_options", "daily_bars", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_monthly >= 1 and opt_dte1_mon_iv10_cv_ratio >= vr_min "
                "and opt_dte1_mon_iv10_call_share >= share_min "
                "and (intra_day_open / d1_prev_close - 1.0) >= gap_min "
                "and intra_vwap_dev > 0 and m5_closed >= 1 and intra_min_of_day >= 10 and intra_min_of_day <= 90"
            ),
            params={"vr_min": 1.6, "share_min": 0.62, "gap_min": 0.003},
            metadata={"family": "F7_expiry_timing_windows", "wave": 1},
        ),

        # === Family 8: Market Regime Switching (HSI / HSTECH, RS, High/Low Vol) ===
        SignalSpec(
            signal_id="f8_bull_regime_iv_otm_call_rs",
            name="F8: Bull/Broad Regime + IV-OTM Call + HSTECH Outperformer",
            description="Risk-on market regime + IV-OTM call surge + strong intraday RS vs HSTECH.",
            sources=("hkex_options", "daily_bars", "intraday_bars"),
            long_expr=(
                "d1_hsi_trend >= 0 and d1_market_breadth >= br_min "
                "and opt_iv_otm10_cv_ratio >= vr_min and opt_iv_otm10_call_share >= share_min "
                "and intra_rel_hstech >= rs_min and intra_vwap_dev > 0 and m15_closed >= 1 and intra_min_of_day <= 150"
            ),
            params={"br_min": 0.45, "vr_min": 1.8, "share_min": 0.65, "rs_min": 0.008},
            metadata={"family": "F8_market_regime_switch", "wave": 1},
        ),
        SignalSpec(
            signal_id="f8_bear_washout_put_rebound_long",
            name="F8: Bear Washout Regime + OTM Put Panic + RS Reversal Long",
            description="Oversold HSI regime + OTM5 put surge + stock outperforming HSI intraday -> contrarian long.",
            sources=("hkex_options", "daily_bars", "intraday_bars"),
            long_expr=(
                "(d1_hsi_dist_ma20 <= -hsi_dn or d1_market_breadth <= br_max) "
                "and opt_otm5_pv_ratio >= vr_min and opt_otm5_put_share >= share_min "
                "and intra_rel_hsi >= rs_min and intra_vwap_dev > 0 and m15_closed >= 1 and intra_min_of_day <= 150"
            ),
            params={"hsi_dn": 0.015, "br_max": 0.38, "vr_min": 1.8, "share_min": 0.62, "rs_min": 0.008},
            metadata={"family": "F8_market_regime_switch", "wave": 1},
        ),
        SignalSpec(
            signal_id="f8_low_vol_regime_coiled_call_orb",
            name="F8: Low-Vol Market Regime + IV-OTM Call + ORB15 Long",
            description="Quiet HSI volatility regime where deep-OTM call surges + ORB15 trigger clean trends.",
            sources=("hkex_options", "daily_bars", "intraday_bars"),
            long_expr=(
                "d1_hsi_vol_20d <= hv_max and opt_iv_otm10_cv_ratio >= vr_min "
                "and opt_iv_otm10_call_share >= share_min and intra_orb15_break >= 1 "
                "and intra_vwap_dev > 0 and m5_closed >= 1 and intra_min_of_day <= 120"
            ),
            params={"hv_max": 0.22, "vr_min": 1.8, "share_min": 0.64},
            metadata={"family": "F8_market_regime_switch", "wave": 1},
        ),
        SignalSpec(
            signal_id="f8_high_vol_regime_call_fade_short",
            name="F8: High-Vol Market Regime + OTM10 Call Chase Fail Short",
            description="High HSI volatility regime where deep-OTM10 call chasing fails relative to HSI.",
            sources=("hkex_options", "daily_bars", "intraday_bars"),
            short_expr=(
                "d1_hsi_vol_20d >= hv_min and opt_otm10_cv_ratio >= vr_min "
                "and opt_otm10_call_share >= share_min and intra_rel_hsi <= -rs_min "
                "and intra_vwap_dev < 0 and m15_closed >= 1 and intra_min_of_day <= 150"
            ),
            params={"hv_min": 0.20, "vr_min": 2.0, "share_min": 0.68, "rs_min": 0.008},
            metadata={"family": "F8_market_regime_switch", "wave": 1},
        ),
        SignalSpec(
            signal_id="f8_hstech_leader_1dte_call_long",
            name="F8: HSTECH Momentum + 1DTE IV-OTM Call Leader Long",
            description="1DTE IV-OTM call surge on stocks outperforming HSTECH when HSTECH 5d trend is positive.",
            sources=("hkex_options", "daily_bars", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_all >= 1 and d1_hstech_ret_5d >= hst_min "
                "and opt_dte1_all_iv10_cv_ratio >= vr_min and opt_dte1_all_iv10_call_share >= share_min "
                "and intra_rel_hstech >= rs_min and intra_vwap_dev > 0 and m5_closed >= 1 and intra_min_of_day <= 150"
            ),
            params={"hst_min": -0.01, "vr_min": 1.6, "share_min": 0.62, "rs_min": 0.004},
            metadata={"family": "F8_market_regime_switch", "wave": 1},
        ),
        SignalSpec(
            signal_id="f8_weak_hsi_put_continuation_short",
            name="F8: Weak HSI Regime + IV-OTM Put Surge Continuation Short",
            description="Bearish HSI trend + red intraday HSI + IV-OTM put surge + weak RS -> short continuation.",
            sources=("hkex_options", "daily_bars", "intraday_bars"),
            short_expr=(
                "d1_hsi_trend <= 0 and intra_hsi_ret <= -hsi_min "
                "and opt_iv_otm10_pv_ratio >= vr_min and opt_iv_otm10_put_share >= share_min "
                "and intra_rel_hsi <= -rs_min and intra_vwap_dev < 0 and m15_closed >= 1 and intra_min_of_day <= 150"
            ),
            params={"hsi_min": 0.003, "vr_min": 2.0, "share_min": 0.68, "rs_min": 0.006},
            metadata={"family": "F8_market_regime_switch", "wave": 1},
        ),
    ]
    for sp in specs:
        validate_signal_spec(sp)
    return specs


# ---------------------------------------------------------------------------
# Parallel Evaluation Worker & Multiple-Testing Reconciliation (Sidak + BH)
# ---------------------------------------------------------------------------

_W_UNIVERSE: VerifyUniverse | None = None
_W_MFE: IntradayMfeTables | None = None


def _eval_one_worker(args: tuple[dict[str, Any], int, int, int]) -> dict[str, Any]:
    spec_dict, n_perm, trial_count, seed = args
    assert _W_UNIVERSE is not None and _W_MFE is not None
    spec = SignalSpec.from_dict(spec_dict)
    res = verify_signal(
        spec,
        _W_UNIVERSE,
        n_perm=n_perm,
        ledger_path=None,  # Parent appends centrally in deterministic order
        trial_count_override=trial_count,
        seed=seed,
    )
    res["family"] = spec.metadata.get("family", "unknown")
    res["wave"] = spec.metadata.get("wave", 1)
    res["intraday_mfe"] = compute_candidate_mfe_stats(spec, _W_UNIVERSE, _W_MFE)
    res["abs_horizon_style"] = classify_horizon_style(res["absolute"]["plateau_window"])
    res["exc_horizon_style"] = classify_horizon_style(res["excess"]["plateau_window"])
    return res


def _eval_one_worker_idx(item: tuple[int, tuple[dict[str, Any], int, int, int]]) -> tuple[int, dict[str, Any]]:
    return item[0], _eval_one_worker(item[1])


def _run_parallel_eval(
    universe: VerifyUniverse,
    mfe_tables: IntradayMfeTables,
    tasks: list[tuple[dict[str, Any], int, int, int]],
    workers: int,
) -> list[dict[str, Any]]:
    global _W_UNIVERSE, _W_MFE
    _W_UNIVERSE = universe
    _W_MFE = mfe_tables
    if workers <= 1 or len(tasks) <= 2:
        return [_eval_one_worker(t) for t in tasks]
    t0 = time.time()
    ctx = mp.get_context("fork") if "fork" in mp.get_all_start_methods() else mp.get_context()
    if ctx.get_start_method() != "fork":
        return [_eval_one_worker(t) for t in tasks]
    indexed = list(enumerate(tasks))

    out: list[dict[str, Any] | None] = [None] * len(tasks)
    done = 0
    with ctx.Pool(processes=workers) as pool:
        for idx, res in pool.imap_unordered(_eval_one_worker_idx, indexed, chunksize=1):
            out[idx] = res
            done += 1
            if done == 1 or done % 5 == 0 or done == len(tasks):
                print(
                    f"[hunt] {done}/{len(tasks)} done ({time.time() - t0:.1f}s) "
                    f"last={res['signal_id']} n={res['absolute']['n_trades']} "
                    f"abs_p={res['absolute']['p_raw']} exc_p={res['excess']['p_raw']}",
                    flush=True,
                )
    return [r for r in out if r is not None]


def compute_bh_qvalues(p_values: Sequence[float], total_m: int | None = None) -> list[float]:
    """Standard Benjamini-Hochberg step-up FDR q-values over m hypotheses."""
    n = len(p_values)
    if n == 0:
        return []
    m = max(n, int(total_m or n))
    order = sorted(range(n), key=lambda i: float(p_values[i]))
    q = [1.0] * n
    running_min = 1.0
    for rank_rev in range(n - 1, -1, -1):
        idx = order[rank_rev]
        rank = rank_rev + 1
        val = min(1.0, float(p_values[idx]) * m / rank)
        running_min = min(running_min, val)
        q[idx] = round(running_min, 5)
    return q


def _validate_dev_universe_cache(universe: VerifyUniverse) -> None:
    """Enforce sealed-holdout & dynamic-embargo invariants before trusting any cached universe."""
    if universe.split != "dev":
        raise SealedTestAccessError(f"Cached universe split must be 'dev', got {universe.split!r}.")
    for d in universe.eval_dates:
        if d < DEV_START or d > DEV_END or d >= SEALED_TEST_START:
            raise SplitLeakageError(f"Cached eval_date {d!r} violates dev split [{DEV_START}, {DEV_END}].")
    for prep in universe.prepared:
        p = prep.panel
        if p.date < DEV_START or p.date > DEV_END or p.date >= SEALED_TEST_START:
            raise SplitLeakageError(f"Cached panel date {p.date!r} violates dev split.")
        for fdate in p.future_dates.values():
            guard_label_horizon(p.date, fdate, split="dev", allow_sealed=False)


def _read_ledger_pvalues(ledger_path: Path | None) -> dict[str, dict[str, float]]:
    """Read distinct expr_hash -> {absolute, excess} p_raw from immutable ledger for exact full-ledger BH."""
    out: dict[str, dict[str, float]] = {}
    if ledger_path is None or not ledger_path.is_file():
        return out
    for ln in ledger_path.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        try:
            rec = json.loads(ln)
            eh = rec.get("expr_hash")
            if eh:
                out[str(eh)] = {
                    "absolute": float(rec.get("abs_p_raw", 1.0)),
                    "excess": float(rec.get("exc_p_raw", 1.0)),
                }
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
    return out


def reconcile_multiple_testing(
    results: list[dict[str, Any]],
    total_hypotheses: int,
    *,
    ledger_pvalues: Mapping[str, Mapping[str, float]] | None = None,
) -> None:
    """Recompute Sidak p_adj, strict 1-5 barrel dev_grade, and full-ledger BH q_bh."""
    extra_map = dict(ledger_pvalues or {})
    present_hashes = {str(r.get("expr_hash") or "") for r in results}
    missing_hashes = [h for h in sorted(extra_map.keys()) if h and h not in present_hashes]
    n_eff = max(len(results) + len(missing_hashes), int(total_hypotheses))

    for board in ("absolute", "excess"):
        p_raws_all = [float(r[board]["p_raw"]) for r in results] + [
            float(extra_map[h].get(board, 1.0)) for h in missing_hashes
        ]
        q_bhs_all = compute_bh_qvalues(p_raws_all, total_m=n_eff)
        q_bhs = q_bhs_all[:len(results)]
        for r, qv in zip(results, q_bhs):
            b = r[board]
            p_raw = float(b["p_raw"])
            p_adj = min(1.0, 1.0 - (1.0 - p_raw) ** n_eff)
            b["p_adj"] = round(p_adj, 5)
            b["q_bh"] = qv
            b["n_trials_correction"] = n_eff

            # Rebuild fail_reasons cleanly for p_adj threshold without altering other verify floors
            base_fails = [f for f in b["fail_reasons"] if not f.startswith("p_adj>0.10")]
            if b["plateau_window"] is not None and p_adj > 0.10:
                base_fails.append(f"p_adj>0.10 ({p_adj:.4f}, raw={p_raw:.4f}, n_eff={n_eff})")
            b["fail_reasons"] = base_fails

            floors_ok = (len(base_fails) == 0 and b["plateau_window"] is not None)
            grade, rank_score = _barrel_grade_and_score(
                floors_ok=floors_ok,
                pf=float(b["profit_factor"]),
                cscv=float(b["cscv_pos_share"]),
                param_surv=float(b["param_survival"]),
                p_adj=p_adj,
                delay_ret=float(b["delay_retention"]),
            )
            b["grade"] = grade
            b["rank_score"] = rank_score

    for r in results:
        a = r["absolute"]
        e = r["excess"]
        best_board = "absolute" if (a["grade"], a["rank_score"]) >= (e["grade"], e["rank_score"]) else "excess"
        best = a if best_board == "absolute" else e
        r["best_board"] = best_board
        r["best_grade"] = best["grade"]
        r["best_rank_score"] = best["rank_score"]


def _load_or_build_universe(
    data_root: Path,
    cache_dir: Path,
    universe_cache: Path | None,
    symbols_limit: int = 0,
    workers: int = 1,
) -> tuple[VerifyUniverse, IntradayMfeTables, dict[str, int]]:
    t0 = time.time()
    if universe_cache is not None and universe_cache.is_file() and symbols_limit == 0:
        try:
            print(f"[load] loading cached universe {universe_cache}...", flush=True)
            with universe_cache.open("rb") as f:
                payload = pickle.load(f)
            _validate_dev_universe_cache(payload["universe"])
            print(f"[load] cache loaded in {time.time() - t0:.1f}s ({payload['meta']})", flush=True)
            return payload["universe"], payload["mfe_tables"], payload["meta"]
        except (SealedTestAccessError, SplitLeakageError):
            raise
        except Exception as exc:
            print(f"[load] cache invalid ({exc}), rebuilding...", flush=True)

    manifest = json.loads((data_root / "manifest.json").read_text(encoding="utf-8"))
    syms = list(manifest["universe_symbols"])
    if symbols_limit > 0:
        syms = syms[:symbols_limit]

    print(f"[load] building panels for {len(syms)} symbols on {workers} workers...", flush=True)
    panels, eval_dates = load_dev_panels(
        data_root=data_root,
        cache_dir=cache_dir,
        symbols=syms,
        start_date=DEV_START,
        end_date=DEV_END,
        split="dev",
        workers=workers,
    )
    print(f"[load] panels built ({len(panels)}) in {time.time() - t0:.1f}s; building VerifyUniverse...", flush=True)
    universe = VerifyUniverse(panels, eval_dates, split="dev")
    mfe_tables = build_intraday_mfe_tables(universe)
    meta = {
        "eval_days_count": len(eval_dates),
        "symbols_count": len(syms),
        "panels_count": len(panels),
    }
    print(f"[load] VerifyUniverse + MFE ready in {time.time() - t0:.1f}s", flush=True)
    if universe_cache is not None and symbols_limit == 0:
        universe_cache.parent.mkdir(parents=True, exist_ok=True)
        tmp_cache = universe_cache.with_suffix(".tmp")
        with tmp_cache.open("wb") as f:
            pickle.dump({"universe": universe, "mfe_tables": mfe_tables, "meta": meta}, f, protocol=pickle.HIGHEST_PROTOCOL)
        tmp_cache.replace(universe_cache)
        print(f"[load] cached universe saved in {time.time() - t0:.1f}s", flush=True)
    return universe, mfe_tables, meta


def _summarize_board(results: list[dict[str, Any]], board: str) -> list[dict[str, Any]]:
    ranked = sorted(
        results,
        key=lambda r: (
            r[board]["grade"],
            r[board]["rank_score"],
            -float(r[board]["p_raw"]),
            float(r[board]["mean_0m_bp"]) if r[board]["mean_0m_bp"] is not None else -9999.0,
        ),
        reverse=True,
    )
    out = []
    for r in ranked:
        b = r[board]
        mfe = r.get("intraday_mfe") or {}
        out.append({
            "signal_id": r["signal_id"],
            "family": r.get("family"),
            "wave": r.get("wave"),
            "name": r["name"],
            "sources": r["sources"],
            "dev_grade": b["grade"],
            "rank_score": b["rank_score"],
            "n_trades": b["n_trades"],
            "active_days": b["active_days"],
            "plateau": b["plateau_window"],
            "horizon_style": classify_horizon_style(b["plateau_window"]),
            "mean_0m_bp": b["mean_0m_bp"],
            "mean_2m_bp": b["mean_2m_bp"],
            "delay_ret": b["delay_retention"],
            "pf": b["profit_factor"],
            "win_rate": b["win_rate"],
            "cscv": b["cscv_pos_share"],
            "param_surv": b["param_survival"],
            "p_raw": b["p_raw"],
            "q_bh": b.get("q_bh"),
            "p_adj": b["p_adj"],
            "excl_sym_bp": b.get("excl_top_sym_bp"),
            "excl_day_bp": b.get("excl_top_day_bp"),
            "mfe_ge_2pct": mfe.get("mfe_ge_2pct"),
            "pool_mfe_ge_2pct": mfe.get("pool_mfe_ge_2pct"),
            "mfe_ge_3pct": mfe.get("mfe_ge_3pct"),
            "pool_mfe_ge_3pct": mfe.get("pool_mfe_ge_3pct"),
            "mfe_ge_5pct": mfe.get("mfe_ge_5pct"),
            "pool_mfe_ge_5pct": mfe.get("pool_mfe_ge_5pct"),
            "mfe_p90_bp": mfe.get("mfe_p90_bp"),
            "pool_mfe_p90_bp": mfe.get("pool_mfe_p90_bp"),
            "fail_reasons": b["fail_reasons"],
        })
    return out


def run_seed1_hunt(
    *,
    wave: int,
    data_root: Path,
    cache_dir: Path,
    out_path: Path,
    ledger_path: Path,
    workers: int,
    n_perm: int,
    universe_cache: Path | None = None,
    prior_results_path: Path | None = None,
    extra_specs_json: Path | None = None,
    symbols_limit: int = 0,
) -> dict[str, Any]:
    t0 = time.time()
    universe, mfe_tables, meta = _load_or_build_universe(
        data_root, cache_dir, universe_cache, symbols_limit=symbols_limit, workers=workers
    )
    t_load = time.time() - t0

    prior_results: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()
    if prior_results_path is not None and prior_results_path.is_file():
        prior_payload = json.loads(prior_results_path.read_text(encoding="utf-8"))
        pr_range = prior_payload.get("dev_range")
        if pr_range != [DEV_START, DEV_END]:
            raise SplitLeakageError(
                f"Prior results dev_range {pr_range!r} does not match [{DEV_START!r}, {DEV_END!r}]."
            )
        prior_results = list(prior_payload.get("results") or [])
        for pr in prior_results:
            if pr.get("split") != "dev":
                raise SealedTestAccessError(
                    f"Prior result {pr.get('signal_id')!r} has non-dev split {pr.get('split')!r}."
                )
            if pr.get("expr_hash"):
                seen_hashes.add(str(pr["expr_hash"]))

    new_specs: list[SignalSpec] = []
    if wave == 1:
        new_specs.extend(build_wave1_specs())
    if extra_specs_json is not None and extra_specs_json.is_file():
        raw_extra = json.loads(extra_specs_json.read_text(encoding="utf-8"))
        for item in raw_extra:
            sp = SignalSpec.from_dict(item)
            new_specs.append(sp)

    dedup_specs: list[SignalSpec] = []
    for sp in new_specs:
        eh = sp.expr_hash()
        if eh not in seen_hashes:
            seen_hashes.add(eh)
            dedup_specs.append(sp)

    prior_ledger_n = count_ledger_hypotheses(ledger_path)
    provisional_n = max(1, prior_ledger_n + len(dedup_specs))

    tasks = [
        (sp.to_dict(), n_perm, provisional_n, 1000 * wave + 42 + i * 13)
        for i, sp in enumerate(dedup_specs)
    ]
    new_results = _run_parallel_eval(universe, mfe_tables, tasks, workers)

    for sp, res in zip(dedup_specs, new_results):
        _record_ledger(ledger_path, sp, "dev", res["absolute"], res["excess"])

    combined = prior_results + new_results
    ledger_pvals = _read_ledger_pvalues(ledger_path)
    total_hypotheses = max(len(combined), len(ledger_pvals), count_ledger_hypotheses(ledger_path))
    reconcile_multiple_testing(combined, total_hypotheses, ledger_pvalues=ledger_pvals)

    abs_lb = _summarize_board(combined, "absolute")
    exc_lb = _summarize_board(combined, "excess")
    mfe_lb = sorted(
        [r for r in abs_lb if r["n_trades"] >= 15 and r["mfe_ge_3pct"] is not None],
        key=lambda r: (
            (r["mfe_ge_3pct"] - (r["pool_mfe_ge_3pct"] or 0.0)),
            (r["mfe_p90_bp"] or 0.0) - (r["pool_mfe_p90_bp"] or 0.0),
        ),
        reverse=True,
    )

    payload = {
        "dev_range": [DEV_START, DEV_END],
        "wave": wave,
        "eval_days_count": meta["eval_days_count"],
        "symbols_count": meta["symbols_count"],
        "panels_count": meta["panels_count"],
        "n_perm": n_perm,
        "new_evaluated": len(new_results),
        "total_candidates": len(combined),
        "total_hypotheses_ledger": total_hypotheses,
        "elapsed_sec": round(time.time() - t0, 2),
        "load_sec": round(t_load, 2),
        "absolute_leaderboard": abs_lb,
        "excess_leaderboard": exc_lb,
        "intraday_mfe_leaderboard": mfe_lb[:25],
        "results": combined,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return payload


def main() -> None:
    ap = argparse.ArgumentParser(description="Seed 1 Multi-Family High-Freedom Hunt")
    ap.add_argument("--wave", type=int, default=1)
    ap.add_argument("--data-root", default=str(DEFAULT_DATA_ROOT))
    ap.add_argument("--cache-dir", default=str(DEFAULT_CACHE_DIR))
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "reports" / "seed1_hunt.json"))
    ap.add_argument("--ledger", default=str(DEFAULT_SEED1_LEDGER))
    ap.add_argument("--workers", type=int, default=max(1, min(8, os.cpu_count() or 1)))
    ap.add_argument("--n-perm", type=int, default=DEFAULT_N_PERM_HUNT)
    ap.add_argument("--universe-cache", default="")
    ap.add_argument("--prior-results", default="")
    ap.add_argument("--extra-specs-json", default="")
    ap.add_argument("--symbols-limit", type=int, default=0)
    args = ap.parse_args()

    res = run_seed1_hunt(
        wave=args.wave,
        data_root=Path(args.data_root),
        cache_dir=Path(args.cache_dir),
        out_path=Path(args.out),
        ledger_path=Path(args.ledger),
        workers=args.workers,
        n_perm=args.n_perm,
        universe_cache=Path(args.universe_cache) if args.universe_cache else None,
        prior_results_path=Path(args.prior_results) if args.prior_results else None,
        extra_specs_json=Path(args.extra_specs_json) if args.extra_specs_json else None,
        symbols_limit=args.symbols_limit,
    )
    print(json.dumps({
        "wave": res["wave"],
        "elapsed_sec": res["elapsed_sec"],
        "load_sec": res["load_sec"],
        "total_candidates": res["total_candidates"],
        "total_hypotheses_ledger": res["total_hypotheses_ledger"],
        "top_abs": res["absolute_leaderboard"][:12],
        "top_exc": res["excess_leaderboard"][:12],
        "top_mfe": res["intraday_mfe_leaderboard"][:10],
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
