"""Seed-driven high-freedom signal evolution (Colab 8-core terrain, error anatomy,
fork prototype comparisons, and zero-leak multi-model proposer).
"""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Mapping, Sequence

import numpy as np

from .signal_spec import SignalSpec, SourceContractError, SignalComplexityError, validate_signal_spec
from .sources import (
    DEFAULT_CACHE_DIR,
    DEFAULT_DATA_ROOT,
    DEV_END,
    DEV_START,
    SOURCE_REGISTRY,
    load_dev_panels,
)
from .verify import (
    DEFAULT_N_PERM,
    VerifyUniverse,
    extract_trades,
    verify_signal,
)


# ---------------------------------------------------------------------------
# User Seed 1 & Seed 2 + Fork Prototypes
# ---------------------------------------------------------------------------

def seed_and_fork_specs() -> dict[str, list[SignalSpec]]:
    """Return canonical Seed 1 & Seed 2 naked baselines plus fork prototypes."""
    seed1_specs = [
        # Seed 1 Naked X-Ray (Raw T-1 expiry deep-OTM options + simple 5m direction)
        SignalSpec(
            signal_id="seed1_raw_xray",
            name="Seed 1 Raw X-Ray: 1DTE Deep-OTM (All) + 5m",
            description="Naked baseline: T-1 expiry (weekly+monthly) OTM>=5% surge + one-sided call/put share + 5m alignment.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_all >= 1 and opt_dte1_all_otm5_cv_ratio >= vr_min "
                "and opt_dte1_all_otm5_call_share >= share_min "
                "and m5_closed >= 1 and m5_ret > m5_ret_min and intra_min_of_day <= max_min"
            ),
            short_expr=(
                "opt_has_1dte_all >= 1 and opt_dte1_all_otm5_pv_ratio >= vr_min "
                "and opt_dte1_all_otm5_call_share <= (1.0 - share_min) "
                "and m5_closed >= 1 and m5_ret < -m5_ret_min and intra_min_of_day <= max_min"
            ),
            params={"vr_min": 2.0, "share_min": 0.70, "m5_ret_min": 0.002, "max_min": 90.0},
            metadata={"family": "seed1", "stage": "raw_xray"},
        ),
        # Fork 1A-Fixed10: Fixed deep-OTM >= 10% strike deviation (all 1DTE)
        SignalSpec(
            signal_id="seed1_fork_fixed_otm10_all",
            name="Seed 1 Fork: Fixed Deep-OTM >=10% (Weekly+Monthly 1DTE)",
            description="Fixed >=10% strike deviation on 1DTE (weekly+monthly) + 5m/15m confirmation.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_all >= 1 and opt_dte1_all_otm10_cv_ratio >= vr_min "
                "and opt_dte1_all_otm10_call_share >= share_min "
                "and m5_closed >= 1 and m5_ret > m5_ret_min and m5_vwap_above > 0 and intra_min_of_day <= max_min"
            ),
            short_expr=(
                "opt_has_1dte_all >= 1 and opt_dte1_all_otm10_pv_ratio >= vr_min "
                "and opt_dte1_all_otm10_call_share <= (1.0 - share_min) "
                "and m5_closed >= 1 and m5_ret < -m5_ret_min and m5_vwap_above < 0 and intra_min_of_day <= max_min"
            ),
            params={"vr_min": 2.0, "share_min": 0.72, "m5_ret_min": 0.002, "max_min": 120.0},
            metadata={"family": "seed1", "stage": "fork", "otm_def": "fixed_10pct", "expiry_def": "all_1dte"},
        ),
        # Fork 1A-IV: IV-normalized deep-OTM (z >= 1.0) on all 1DTE
        SignalSpec(
            signal_id="seed1_fork_iv_otm_all",
            name="Seed 1 Fork: IV-Normalized Deep-OTM z>=1.0 (Weekly+Monthly 1DTE)",
            description="IV*sqrt(T)-normalized deep-OTM on 1DTE (weekly+monthly) + 5m VWAP confirmation.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_all >= 1 and opt_dte1_all_iv10_cv_ratio >= vr_min "
                "and opt_dte1_all_iv10_call_share >= share_min "
                "and m5_closed >= 1 and m5_ret > m5_ret_min and m5_vwap_above > 0 and intra_min_of_day <= max_min"
            ),
            short_expr=(
                "opt_has_1dte_all >= 1 and opt_dte1_all_iv10_pv_ratio >= vr_min "
                "and opt_dte1_all_iv10_call_share <= (1.0 - share_min) "
                "and m5_closed >= 1 and m5_ret < -m5_ret_min and m5_vwap_above < 0 and intra_min_of_day <= max_min"
            ),
            params={"vr_min": 2.0, "share_min": 0.72, "m5_ret_min": 0.002, "max_min": 120.0},
            metadata={"family": "seed1", "stage": "fork", "otm_def": "iv_z1", "expiry_def": "all_1dte"},
        ),
        # Fork 1B-MonthlyFixed: Monthly-only 1DTE fixed OTM>=5%
        SignalSpec(
            signal_id="seed1_fork_fixed_otm5_monthly",
            name="Seed 1 Fork: Fixed OTM>=5% (Monthly-Only 1DTE)",
            description="Monthly expiry T-1 only with fixed OTM>=5% surge + 5m confirmation.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_monthly >= 1 and opt_dte1_mon_otm5_cv_ratio >= vr_min "
                "and opt_dte1_mon_otm5_call_share >= share_min "
                "and m5_closed >= 1 and m5_ret > m5_ret_min and m5_vwap_above > 0 and intra_min_of_day <= max_min"
            ),
            short_expr=(
                "opt_has_1dte_monthly >= 1 and opt_dte1_mon_otm5_pv_ratio >= vr_min "
                "and opt_dte1_mon_otm5_call_share <= (1.0 - share_min) "
                "and m5_closed >= 1 and m5_ret < -m5_ret_min and m5_vwap_above < 0 and intra_min_of_day <= max_min"
            ),
            params={"vr_min": 2.0, "share_min": 0.70, "m5_ret_min": 0.002, "max_min": 120.0},
            metadata={"family": "seed1", "stage": "fork", "otm_def": "fixed_5pct", "expiry_def": "monthly_only"},
        ),
        # Fork 1B-MonthlyIV: Monthly-only 1DTE IV-normalized OTM z>=1.0
        SignalSpec(
            signal_id="seed1_fork_iv_otm_monthly",
            name="Seed 1 Fork: IV-Normalized Deep-OTM z>=1.0 (Monthly-Only 1DTE)",
            description="Monthly expiry T-1 only with IV-normalized deep-OTM + 5m confirmation.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_monthly >= 1 and opt_dte1_mon_iv10_cv_ratio >= vr_min "
                "and opt_dte1_mon_iv10_call_share >= share_min "
                "and m5_closed >= 1 and m5_ret > m5_ret_min and m5_vwap_above > 0 and intra_min_of_day <= max_min"
            ),
            short_expr=(
                "opt_has_1dte_monthly >= 1 and opt_dte1_mon_iv10_pv_ratio >= vr_min "
                "and opt_dte1_mon_iv10_call_share <= (1.0 - share_min) "
                "and m5_closed >= 1 and m5_ret < -m5_ret_min and m5_vwap_above < 0 and intra_min_of_day <= max_min"
            ),
            params={"vr_min": 2.0, "share_min": 0.70, "m5_ret_min": 0.002, "max_min": 120.0},
            metadata={"family": "seed1", "stage": "fork", "otm_def": "iv_z1", "expiry_def": "monthly_only"},
        ),
        # Fork 1C-AllDaysDeepOTM: General deep-OTM >=10% surge (any expiry) + 5m/15m
        SignalSpec(
            signal_id="seed1_fork_anyday_deep_otm10",
            name="Seed 1 Fork: Any-Day Deep-OTM >=10% + Multi-Minute",
            description="Tests whether deep-OTM surge works across all days vs strictly 1DTE.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_otm10_cv >= min_ct and opt_otm10_cv_ratio >= vr_min "
                "and opt_otm10_call_share >= share_min "
                "and m5_closed >= 1 and m5_ret > m5_ret_min and m5_vol_ratio >= m5_vr and intra_min_of_day <= max_min"
            ),
            short_expr=(
                "opt_otm10_pv >= min_ct and opt_otm10_pv_ratio >= vr_min "
                "and opt_otm10_call_share <= (1.0 - share_min) "
                "and m5_closed >= 1 and m5_ret < -m5_ret_min and m5_vol_ratio >= m5_vr and intra_min_of_day <= max_min"
            ),
            params={"min_ct": 200.0, "vr_min": 3.0, "share_min": 0.78, "m5_ret_min": 0.003, "m5_vr": 1.3, "max_min": 120.0},
            metadata={"family": "seed1", "stage": "fork", "otm_def": "fixed_10pct", "expiry_def": "any_day"},
        ),
        # Fork 1D-ReverseFade: Contrarian check (what if T-1 deep-OTM lottery buying is a fade/dealer pin?)
        SignalSpec(
            signal_id="seed1_fork_1dte_fade",
            name="Seed 1 Fork: 1DTE Deep-OTM Contrarian / Dealer Pin",
            description="Tests opposite direction when 1DTE OTM lottery chase fails to hold VWAP.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_all >= 1 and opt_dte1_all_otm5_pv_ratio >= vr_min "
                "and opt_dte1_all_otm5_call_share <= (1.0 - share_min) "
                "and m5_closed >= 1 and m5_ret > m5_ret_min and m5_vwap_above > 0 and intra_min_of_day <= max_min"
            ),
            short_expr=(
                "opt_has_1dte_all >= 1 and opt_dte1_all_otm5_cv_ratio >= vr_min "
                "and opt_dte1_all_otm5_call_share >= share_min "
                "and m5_closed >= 1 and m5_ret < -m5_ret_min and m5_vwap_above < 0 and intra_min_of_day <= max_min"
            ),
            params={"vr_min": 2.0, "share_min": 0.72, "m5_ret_min": 0.002, "max_min": 120.0},
            metadata={"family": "seed1", "stage": "fork", "otm_def": "fixed_5pct", "expiry_def": "all_1dte_fade"},
        ),
    ]

    seed2_specs = [
        # Seed 2 Naked X-Ray: Pure intraday 5m overriding 30m + volume-price
        SignalSpec(
            signal_id="seed2_raw_xray",
            name="Seed 2 Raw X-Ray: 5m Overrides 30m + Volume-Price",
            description="Naked baseline: closed 5m bar overrides closed 30m high/low with volume expansion (pure intraday_bars).",
            sources=("intraday_bars",),
            long_expr=(
                "m5_closed >= 1 and cov_5m_over_30m >= 1 "
                "and m5_vol_ratio >= vr_min and m5_body_ratio >= body_min "
                "and intra_min_of_day >= min_start and intra_min_of_day <= min_end"
            ),
            short_expr=(
                "m5_closed >= 1 and cov_5m_over_30m <= -1 "
                "and m5_vol_ratio >= vr_min and m5_body_ratio >= body_min "
                "and intra_min_of_day >= min_start and intra_min_of_day <= min_end"
            ),
            params={"vr_min": 1.6, "body_min": 0.50, "min_start": 35.0, "min_end": 280.0},
            metadata={"family": "seed2", "stage": "raw_xray", "tf_pair": "5m_over_30m"},
        ),
        # Fork 2A: 15m overriding 60m + volume-price (pure intraday)
        SignalSpec(
            signal_id="seed2_fork_15m_over_60m",
            name="Seed 2 Fork: 15m Overrides 60m + Volume-Price",
            description="Higher-TF pair: closed 15m overrides closed 60m bar with volume and body confirmation.",
            sources=("intraday_bars",),
            long_expr=(
                "m15_closed >= 1 and cov_15m_over_60m >= 1 "
                "and m15_vol_ratio >= vr_min and m15_body_ratio >= body_min "
                "and intra_vwap_dev > 0 and intra_min_of_day >= min_start"
            ),
            short_expr=(
                "m15_closed >= 1 and cov_15m_over_60m <= -1 "
                "and m15_vol_ratio >= vr_min and m15_body_ratio >= body_min "
                "and intra_vwap_dev < 0 and intra_min_of_day >= min_start"
            ),
            params={"vr_min": 1.5, "body_min": 0.50, "min_start": 65.0},
            metadata={"family": "seed2", "stage": "fork", "tf_pair": "15m_over_60m"},
        ),
        # Fork 2B: 15m overriding D1 (daily_bars + intraday_bars, non-option universal!)
        SignalSpec(
            signal_id="seed2_fork_15m_over_d1",
            name="Seed 2 Fork: 15m Overrides D1 + Volume-Price",
            description="Intraday 15m reversal overriding prior-day D1 trend with volume surge (daily_bars + intraday_bars).",
            sources=("daily_bars", "intraday_bars"),
            long_expr=(
                "m15_closed >= 1 and d1_ret_1d <= -d1_thr "
                "and m15_ret >= m15_thr and m15_vol_ratio >= vr_min "
                "and intra_vwap_dev > 0 and m15_close_pos >= 0.70 and intra_min_of_day >= min_start"
            ),
            short_expr=(
                "m15_closed >= 1 and d1_ret_1d >= d1_thr "
                "and m15_ret <= -m15_thr and m15_vol_ratio >= vr_min "
                "and intra_vwap_dev < 0 and m15_close_pos <= 0.30 and intra_min_of_day >= min_start"
            ),
            params={"d1_thr": 0.02, "m15_thr": 0.008, "vr_min": 1.6, "min_start": 30.0},
            metadata={"family": "seed2", "stage": "fork", "tf_pair": "15m_over_D1"},
        ),
        # Fork 2C: 5m engulfing 30m + daily trend alignment (pullback override)
        SignalSpec(
            signal_id="seed2_fork_5m_over_30m_d1trend",
            name="Seed 2 Fork: 5m Overrides 30m in D1 Trend Direction",
            description="5m overrides 30m pullback back into D1 trend direction with volume-price agreement.",
            sources=("daily_bars", "intraday_bars"),
            long_expr=(
                "m5_closed >= 1 and cov_5m_over_30m >= 1 and d1_dist_ma20 >= ma_thr "
                "and m5_vol_ratio >= vr_min and m5_close_pos >= cpos_min "
                "and intra_rel_hsi > 0 and intra_min_of_day >= 35"
            ),
            short_expr=(
                "m5_closed >= 1 and cov_5m_over_30m <= -1 and d1_dist_ma20 <= -ma_thr "
                "and m5_vol_ratio >= vr_min and m5_close_pos <= (1.0 - cpos_min) "
                "and intra_rel_hsi < 0 and intra_min_of_day >= 35"
            ),
            params={"ma_thr": 0.01, "vr_min": 1.6, "cpos_min": 0.70},
            metadata={"family": "seed2", "stage": "fork", "tf_pair": "5m_over_30m_with_D1"},
        ),
        # Fork 2D: 5m overrides 15m + relative strength + volume surge (pure intraday)
        SignalSpec(
            signal_id="seed2_fork_5m_over_15m_rs",
            name="Seed 2 Fork: 5m Overrides 15m + Rel Strength + Vol",
            description="Fast small-over-big override with HSI relative strength and 5m volume surge.",
            sources=("intraday_bars",),
            long_expr=(
                "m5_closed >= 1 and cov_5m_over_15m >= 1 and m5_vol_ratio >= vr_min "
                "and m5_body_ratio >= body_min and intra_rel_hsi >= rs_min "
                "and m5_vwap_above > 0 and intra_min_of_day >= 20 and intra_min_of_day <= 270"
            ),
            short_expr=(
                "m5_closed >= 1 and cov_5m_over_15m <= -1 and m5_vol_ratio >= vr_min "
                "and m5_body_ratio >= body_min and intra_rel_hsi <= -rs_min "
                "and m5_vwap_above < 0 and intra_min_of_day >= 20 and intra_min_of_day <= 270"
            ),
            params={"vr_min": 1.8, "body_min": 0.55, "rs_min": 0.005},
            metadata={"family": "seed2", "stage": "fork", "tf_pair": "5m_over_15m"},
        ),
    ]
    return {"seed1": seed1_specs, "seed2": seed2_specs}


# ---------------------------------------------------------------------------
# Error-case anatomy & parameter terrain explorer
# ---------------------------------------------------------------------------

def analyze_error_cases(spec: SignalSpec, universe: VerifyUniverse, board: str = "absolute") -> dict[str, Any]:
    """Dissect winning vs losing trades to guide high-freedom evolution."""
    tr = extract_trades(spec, universe)
    if tr.filled_count == 0:
        return {"n_trades": 0, "summary": "No filled trades."}
    # Use 60m / close / 3d representative returns for quick anatomy
    mat = tr.abs_net_0m if board == "absolute" else tr.exc_net_0m
    r_60m = mat[:, 3]
    r_close = mat[:, 7]
    r_3d = mat[:, 10]
    by_dir = {}
    for dval, lbl in ((1, "long"), (-1, "short")):
        mask = tr.directions == dval
        if np.any(mask):
            by_dir[lbl] = {
                "n": int(np.sum(mask)),
                "mean_60m_bp": round(float(np.nanmean(r_60m[mask])) * 10000.0, 1),
                "mean_close_bp": round(float(np.nanmean(r_close[mask])) * 10000.0, 1),
                "mean_3d_bp": round(float(np.nanmean(r_3d[mask])) * 10000.0, 1),
            }
    # Morning (slot 0..149) vs Afternoon (slot 150..329) split
    am_mask = np.array([s < 150 for s in tr.minute_slots], dtype=bool)
    pm_mask = ~am_mask
    by_session = {}
    for mask, lbl in ((am_mask, "AM"), (pm_mask, "PM")):
        if np.any(mask):
            by_session[lbl] = {
                "n": int(np.sum(mask)),
                "mean_close_bp": round(float(np.nanmean(r_close[mask])) * 10000.0, 1),
                "mean_3d_bp": round(float(np.nanmean(r_3d[mask])) * 10000.0, 1),
            }
    return {
        "n_trades": tr.filled_count,
        "active_days": len(set(tr.dates)),
        "by_direction": by_dir,
        "by_session": by_session,
    }


def generate_evolved_candidates() -> list[SignalSpec]:
    """High-freedom white-box evolutionary candidates combining whitelisted sources
    (options + multi-TF + daily regime + flow/vol, plus pure non-option multi-TF variants).
    """
    cands = [
        # --- Seed 1 evolved variants (option + multi-TF + daily/flow/vol) ---
        SignalSpec(
            signal_id="evo_s1_1dte_otm5_long_trend",
            name="Evolved S1: 1DTE OTM Call Surge + Early 5m Breakout + D1 Trend",
            description="Long-only 1DTE OTM call surge confirmed by 5m positive momentum & above VWAP.",
            sources=("hkex_options", "daily_bars", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_all >= 1 and opt_dte1_all_otm5_cv_ratio >= vr_min "
                "and opt_dte1_all_otm5_call_share >= share_min "
                "and m5_closed >= 1 and m5_ret > m5_ret_min and m5_vwap_above > 0 "
                "and d1_dist_ma20 > -0.05 and intra_min_of_day <= max_min"
            ),
            short_expr="",
            params={"vr_min": 1.8, "share_min": 0.68, "m5_ret_min": 0.002, "max_min": 120.0},
            metadata={"family": "seed1", "stage": "evolved"},
        ),
        SignalSpec(
            signal_id="evo_s1_1dte_otm5_short_weak",
            name="Evolved S1: 1DTE OTM Put Surge + Early 5m Breakdown",
            description="Short-only 1DTE OTM put surge confirmed by 5m breakdown below VWAP.",
            sources=("hkex_options", "intraday_bars"),
            long_expr="",
            short_expr=(
                "opt_has_1dte_all >= 1 and opt_dte1_all_otm5_pv_ratio >= vr_min "
                "and opt_dte1_all_otm5_call_share <= (1.0 - share_min) "
                "and m5_closed >= 1 and m5_ret < -m5_ret_min and m5_vwap_above < 0 "
                "and intra_min_of_day <= max_min"
            ),
            params={"vr_min": 1.8, "share_min": 0.68, "m5_ret_min": 0.002, "max_min": 120.0},
            metadata={"family": "seed1", "stage": "evolved"},
        ),
        SignalSpec(
            signal_id="evo_s1_otm10_flow_confirm",
            name="Evolved S1: Deep-OTM >=10% + Main Flow + 15m Momentum",
            description="Combines deep-OTM >=10% directional surge with T-1 main capital flow and 15m confirmation.",
            sources=("hkex_options", "opend_flow", "intraday_bars"),
            long_expr=(
                "opt_otm10_cv >= min_ct and opt_otm10_cv_ratio >= vr_min "
                "and opt_otm10_call_share >= share_min and flow_main_ratio >= flow_min "
                "and m15_closed >= 1 and m15_ret >= m15_min and intra_vwap_dev > 0 and intra_min_of_day <= 150"
            ),
            short_expr=(
                "opt_otm10_pv >= min_ct and opt_otm10_pv_ratio >= vr_min "
                "and opt_otm10_call_share <= (1.0 - share_min) and flow_main_ratio <= -flow_min "
                "and m15_closed >= 1 and m15_ret <= -m15_min and intra_vwap_dev < 0 and intra_min_of_day <= 150"
            ),
            params={"min_ct": 150.0, "vr_min": 2.5, "share_min": 0.72, "flow_min": 0.02, "m15_min": 0.003},
            metadata={"family": "seed1", "stage": "evolved"},
        ),
        SignalSpec(
            signal_id="evo_s1_iv_otm_contrarian_pullback",
            name="Evolved S1: IV-OTM Put Spike Fade on Intraday Reclaim",
            description="When T-1 IV-normalized OTM puts surge after a D1 drop, intraday 15m VWAP reclaim triggers long.",
            sources=("hkex_options", "daily_bars", "intraday_bars"),
            long_expr=(
                "opt_iv_otm10_pv >= min_ct and opt_iv_otm10_pv_ratio >= vr_min "
                "and opt_iv_otm10_call_share <= (1.0 - share_min) and d1_ret_1d <= -d1_drop "
                "and m15_closed >= 1 and m15_ret >= m15_min and intra_vwap_dev > 0 and intra_min_of_day <= 150"
            ),
            short_expr="",
            params={"min_ct": 100.0, "vr_min": 2.5, "share_min": 0.70, "d1_drop": 0.015, "m15_min": 0.004},
            metadata={"family": "seed1", "stage": "evolved"},
        ),
        SignalSpec(
            signal_id="evo_s1_otm5_oi_surge_rel_hsi",
            name="Evolved S1: OTM5 Volume + OI Surge + Intraday Rel Strength",
            description="OTM5 directional surge backed by OI build and intraday relative strength vs HSI.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_otm5_cv >= min_ct and opt_otm5_cv_ratio >= vr_min "
                "and opt_otm5_call_share >= share_min and opt_otm5_oi_chg_diff >= oi_min "
                "and m15_closed >= 1 and intra_rel_hsi >= rs_min and intra_vwap_dev > 0 and intra_min_of_day <= 120"
            ),
            short_expr=(
                "opt_otm5_pv >= min_ct and opt_otm5_pv_ratio >= vr_min "
                "and opt_otm5_call_share <= (1.0 - share_min) and opt_otm5_oi_chg_diff <= -oi_min "
                "and m15_closed >= 1 and intra_rel_hsi <= -rs_min and intra_vwap_dev < 0 and intra_min_of_day <= 120"
            ),
            params={"min_ct": 200.0, "vr_min": 2.5, "share_min": 0.72, "oi_min": 0.25, "rs_min": 0.005},
            metadata={"family": "seed1", "stage": "evolved"},
        ),
        SignalSpec(
            signal_id="evo_s1_1dte_iv_skew_momentum",
            name="Evolved S1: 1DTE Deep-OTM Call/Put + IV Skew + 5m Override",
            description="Combines Seed 1 (1DTE deep-OTM) with Seed 2 (5m overriding 15m) and IV skew.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_has_1dte_all >= 1 and opt_dte1_all_otm5_vol_ratio >= vr_min "
                "and opt_dte1_all_otm5_call_share >= share_min "
                "and m5_closed >= 1 and cov_5m_over_15m >= 1 and m5_vwap_above > 0"
            ),
            short_expr=(
                "opt_has_1dte_all >= 1 and opt_dte1_all_otm5_vol_ratio >= vr_min "
                "and opt_dte1_all_otm5_call_share <= (1.0 - share_min) "
                "and m5_closed >= 1 and cov_5m_over_15m <= -1 and m5_vwap_above < 0"
            ),
            params={"vr_min": 1.2, "share_min": 0.65},
            metadata={"family": "seed1", "stage": "evolved"},
        ),
        SignalSpec(
            signal_id="evo_s1_deep_otm10_fade_weak_open",
            name="Evolved S1: Deep-OTM >=10% Lottery Chase Fade",
            description="When retail chases deep-OTM calls on T-1 yet T-day breaks below VWAP & loses relative strength.",
            sources=("hkex_options", "intraday_bars"),
            long_expr=(
                "opt_otm10_pv >= min_ct and opt_otm10_pv_ratio >= vr_min "
                "and opt_otm10_call_share <= (1.0 - share_min) "
                "and m15_closed >= 1 and intra_vwap_dev >= vwap_thr and intra_rel_hsi >= rs_thr and intra_min_of_day <= 150"
            ),
            short_expr=(
                "opt_otm10_cv >= min_ct and opt_otm10_cv_ratio >= vr_min "
                "and opt_otm10_call_share >= share_min "
                "and m15_closed >= 1 and intra_vwap_dev <= -vwap_thr and intra_rel_hsi <= -rs_thr and intra_min_of_day <= 150"
            ),
            params={"min_ct": 150.0, "vr_min": 2.5, "share_min": 0.72, "vwap_thr": 0.004, "rs_thr": 0.004},
            metadata={"family": "seed1", "stage": "evolved"},
        ),
        SignalSpec(
            signal_id="evo_s1_iv_crush_otm_breakout",
            name="Evolved S1: OTM Call Surge + Low IV Rank + 15m Breakout",
            description="OTM call expansion when IV is still compressed (not priced in yet), confirmed by 15m breakout.",
            sources=("hkex_options", "opend_vol", "intraday_bars"),
            long_expr=(
                "opt_otm5_cv >= min_ct and opt_otm5_cv_ratio >= vr_min "
                "and opt_otm5_call_share >= share_min and vol_iv_rank_20d <= iv_rank_max "
                "and m15_closed >= 1 and m15_break_high_4 >= 1 and intra_vwap_dev > 0"
            ),
            short_expr="",
            params={"min_ct": 200.0, "vr_min": 2.5, "share_min": 0.72, "iv_rank_max": 0.45},
            metadata={"family": "seed1", "stage": "evolved"},
        ),
        # --- Seed 2 evolved variants (pure K-line / non-option universal!) ---
        SignalSpec(
            signal_id="evo_s2_5m_over_30m_long_oversold",
            name="Evolved S2: 5m Overrides 30m Long After D1 Pullback",
            description="Universal (no options): after D1 pullback, 5m overrides 30m high with strong volume & VWAP reclaim.",
            sources=("daily_bars", "intraday_bars"),
            long_expr=(
                "m5_closed >= 1 and cov_5m_over_30m >= 1 "
                "and d1_ret_3d <= -d1_drop and d1_dist_ma60 >= -0.08 "
                "and m5_vol_ratio >= vr_min and m5_close_pos >= cpos_min and intra_vwap_dev > 0 "
                "and intra_min_of_day >= 35 and intra_min_of_day <= 270"
            ),
            short_expr="",
            params={"d1_drop": 0.02, "vr_min": 1.6, "cpos_min": 0.65},
            metadata={"family": "seed2", "stage": "evolved"},
        ),
        SignalSpec(
            signal_id="evo_s2_15m_over_60m_long_rs",
            name="Evolved S2: 15m Overrides 60m + Relative Strength Leader",
            description="Universal (pure intraday): closed 15m overrides 60m with strong volume & positive HSI relative strength.",
            sources=("intraday_bars",),
            long_expr=(
                "m15_closed >= 1 and cov_15m_over_60m >= 1 "
                "and m15_vol_ratio >= vr_min and m15_close_pos >= cpos_min "
                "and intra_rel_hsi >= rs_min and intra_vwap_dev > 0"
            ),
            short_expr="",
            params={"vr_min": 1.5, "cpos_min": 0.70, "rs_min": 0.008},
            metadata={"family": "seed2", "stage": "evolved"},
        ),
        SignalSpec(
            signal_id="evo_s2_15m_over_60m_short_laggard",
            name="Evolved S2: 15m Overrides 60m Short Breakdown (Laggard)",
            description="Universal (pure intraday): closed 15m breaks below 60m low with heavy volume & negative HSI RS.",
            sources=("intraday_bars",),
            long_expr="",
            short_expr=(
                "m15_closed >= 1 and cov_15m_over_60m <= -1 "
                "and m15_vol_ratio >= vr_min and m15_close_pos <= (1.0 - cpos_min) "
                "and intra_rel_hsi <= -rs_min and intra_vwap_dev < 0"
            ),
            params={"vr_min": 1.5, "cpos_min": 0.70, "rs_min": 0.008},
            metadata={"family": "seed2", "stage": "evolved"},
        ),
        SignalSpec(
            signal_id="evo_s2_5m_engulf_30m_high_vol",
            name="Evolved S2: 5m Engulfs 30m + High Vol Surge + Market Breadth",
            description="Universal (daily+intraday): 5m engulfs 30m against weak/strong breadth with high volume surge.",
            sources=("daily_bars", "intraday_bars"),
            long_expr=(
                "m5_closed >= 1 and cov_5m_engulf_30m >= 1 and m5_vol_ratio >= vr_min "
                "and m5_body_ratio >= body_min and d1_market_breadth <= br_low "
                "and intra_vwap_dev > 0 and intra_rel_hsi >= rs_min and intra_min_of_day >= 35"
            ),
            short_expr=(
                "m5_closed >= 1 and cov_5m_engulf_30m <= -1 and m5_vol_ratio >= vr_min "
                "and m5_body_ratio >= body_min and d1_market_breadth >= (1.0 - br_low) "
                "and intra_vwap_dev < 0 and intra_rel_hsi <= -rs_min and intra_min_of_day >= 35"
            ),
            params={"vr_min": 2.0, "body_min": 0.55, "br_low": 0.40, "rs_min": 0.006},
            metadata={"family": "seed2", "stage": "evolved"},
        ),
        SignalSpec(
            signal_id="evo_s2_morning_dip_5m_reclaim",
            name="Evolved S2: Morning Washout + 5m Overrides 15m/30m + D1 Uptrend",
            description="Universal (daily+intraday): uptrend stock dips intraday then 5m overrides 15m on volume.",
            sources=("daily_bars", "intraday_bars"),
            long_expr=(
                "m5_closed >= 1 and cov_5m_over_15m >= 1 and d1_dist_ma20 >= ma_min "
                "and d1_drawdown_20d >= -0.08 and intra_ret_open <= dip_max "
                "and m5_vol_ratio >= vr_min and m5_close_pos >= 0.70 and intra_min_of_day >= 25 and intra_min_of_day <= 145"
            ),
            short_expr="",
            params={"ma_min": 0.01, "dip_max": -0.008, "vr_min": 1.8},
            metadata={"family": "seed2", "stage": "evolved"},
        ),
        SignalSpec(
            signal_id="evo_s2_exhaustion_fade_5m_over_30m",
            name="Evolved S2: Overextended Rally Breakdown (5m Overrides 30m Short)",
            description="Universal (daily+intraday): after sharp 5d rally, 5m overrides 30m downward on heavy volume.",
            sources=("daily_bars", "intraday_bars"),
            long_expr="",
            short_expr=(
                "m5_closed >= 1 and cov_5m_over_30m <= -1 and d1_ret_5d >= rally_min "
                "and m5_vol_ratio >= vr_min and m5_body_ratio >= body_min "
                "and intra_vwap_dev < 0 and intra_min_of_day >= 35"
            ),
            params={"rally_min": 0.06, "vr_min": 1.6, "body_min": 0.50},
            metadata={"family": "seed2", "stage": "evolved"},
        ),
        SignalSpec(
            signal_id="evo_s2_afternoon_breakout_15m_60m",
            name="Evolved S2: Afternoon 15m Breaks 60m + Volume-Price Agreement",
            description="Universal (pure intraday): PM session 15m breakout above 60m with strong PV agreement.",
            sources=("intraday_bars",),
            long_expr=(
                "m15_closed >= 1 and intra_is_morning < 1 and cov_15m_vs_60m_hi > hi_buf "
                "and m15_pv_agree >= pv_min and m15_close_pos >= 0.75 and intra_rel_hsi >= rs_min"
            ),
            short_expr=(
                "m15_closed >= 1 and intra_is_morning < 1 and cov_15m_vs_60m_lo < -hi_buf "
                "and m15_pv_agree <= -pv_min and m15_close_pos <= 0.25 and intra_rel_hsi <= -rs_min"
            ),
            params={"hi_buf": 0.002, "pv_min": 0.9, "rs_min": 0.008},
            metadata={"family": "seed2", "stage": "evolved"},
        ),
        SignalSpec(
            signal_id="evo_s2_5m_turn_momentum_vol",
            name="Evolved S2: Multi-Bar 5m Reversal Turn + 30m Override + D1 Vol",
            description="Universal (daily+intraday): >=2 consecutive 5m bars turning against 30m with volume confirmation.",
            sources=("daily_bars", "intraday_bars"),
            long_expr=(
                "m5_closed >= 1 and cov_5m_turn_count >= turns_min and m30_ret <= -m30_min "
                "and m5_vol_ratio >= vr_min and intra_vwap_dev > 0 and d1_vol_ratio_15d >= d1_vr "
                "and intra_min_of_day >= 40"
            ),
            short_expr=(
                "m5_closed >= 1 and cov_5m_turn_count <= -turns_min and m30_ret >= m30_min "
                "and m5_vol_ratio >= vr_min and intra_vwap_dev < 0 and d1_vol_ratio_15d >= d1_vr "
                "and intra_min_of_day >= 40"
            ),
            params={"turns_min": 3.0, "m30_min": 0.005, "vr_min": 1.4, "d1_vr": 1.1},
            metadata={"family": "seed2", "stage": "evolved"},
        ),
    ]
    for c in cands:
        validate_signal_spec(c)
    return cands


# ---------------------------------------------------------------------------
# Zero-leak multi-model proposer (agy / codex / pi, graceful quota skip)
# ---------------------------------------------------------------------------

def _build_zero_leak_prompt(seed_summaries: list[dict[str, Any]]) -> str:
    """Build compact prompt containing ONLY whitelisted schema + dev X-ray summaries (0 sealed data)."""
    schema_lines = []
    for sname, sdef in SOURCE_REGISTRY.items():
        schema_lines.append(f"- {sname} ({sdef.ready_time}): {', '.join(sorted(sdef.fields))}")
    return (
        "You are proposing white-box intraday/swing trading signals for HK stocks (dev period ONLY).\n"
        "Allowed sources and fields:\n" + "\n".join(schema_lines) + "\n\n"
        "Current seed X-ray results on dev period (2025-12-01..2026-07-31):\n"
        + json.dumps(seed_summaries, ensure_ascii=False)[:3500]
        + "\n\nRules:\n"
        "1. Return ONLY a single valid JSON object with keys: "
        '`"candidates"` (list of up to 4 signal dicts with keys: signal_id, name, description, sources, long_expr, short_expr, params) '
        'and `"data_source_requests"` (list of objects with source_name, reason, expected_edge, cost_note; empty list if none needed).\n'
        "2. Expressions may ONLY use arithmetic, comparisons, and/or/not, abs/min/max, numeric constants, declared params, and fields from declared sources. NO string literals, NO hardcoded tickers/dates.\n"
        "3. Include both Seed 1 (options + multi-TF) and Seed 2 (pure daily_bars + intraday_bars, no options) improvements.\n"
    )


def _extract_json_object(text: str) -> dict[str, Any] | None:
    s = text.strip()
    start = s.find("{")
    end = s.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(s[start:end + 1])
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def propose_with_models(
    seed_summaries: list[dict[str, Any]],
    *,
    models: Sequence[str] = ("codex", "pi", "agy"),
    timeout_sec: int = 45,
) -> tuple[list[SignalSpec], list[dict[str, Any]], dict[str, str]]:
    """Invoke available CLI models in zero-leak isolated mode; gracefully skip missing/rate-limited ones."""
    prompt = _build_zero_leak_prompt(seed_summaries)
    accepted: list[SignalSpec] = []
    ds_requests: list[dict[str, Any]] = []
    model_status: dict[str, str] = {}

    cmd_templates: dict[str, list[str]] = {
        "codex": ["codex", "exec", "--skip-git-repo-check", "-s", "read-only", prompt],
        "pi": ["pi", "-p", prompt],
        "agy": ["agy", "-p", prompt],
    }

    for m in models:
        exe = shutil.which(m)
        if not exe:
            model_status[m] = "skipped:not_installed"
            continue
        cmd = cmd_templates.get(m)
        if not cmd:
            model_status[m] = "skipped:unsupported"
            continue
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                cwd="/tmp",  # Zero workspace / sealed-file access!
            )
            if proc.returncode != 0:
                err_tail = (proc.stderr or proc.stdout or "").strip().splitlines()
                msg = err_tail[-1][:120] if err_tail else f"rc={proc.returncode}"
                model_status[m] = f"skipped:error({msg})"
                continue
            obj = _extract_json_object(proc.stdout)
            if not obj:
                model_status[m] = "skipped:no_json"
                continue
            added_m = 0
            for raw_c in obj.get("candidates", [])[:6]:
                try:
                    raw_c["signal_id"] = f"ai_{m}_{raw_c['signal_id']}"
                    raw_c.setdefault("metadata", {})["proposer_model"] = m
                    spec = SignalSpec.from_dict(raw_c)
                    accepted.append(spec)
                    added_m += 1
                except (KeyError, ValueError, SourceContractError, SignalComplexityError):
                    continue
            for req in obj.get("data_source_requests", [])[:3]:
                if isinstance(req, dict) and req.get("source_name"):
                    req["proposer_model"] = m
                    ds_requests.append(req)
            model_status[m] = f"ok:{added_m}_valid"
        except subprocess.TimeoutExpired:
            model_status[m] = "skipped:timeout"
        except Exception as exc:
            model_status[m] = f"skipped:{type(exc).__name__}"

    return accepted, ds_requests, model_status


# ---------------------------------------------------------------------------
# Parallel Colab 8-core terrain + campaign runner
# ---------------------------------------------------------------------------

_WORKER_UNIVERSE: VerifyUniverse | None = None


def _init_worker(universe: VerifyUniverse) -> None:
    global _WORKER_UNIVERSE
    _WORKER_UNIVERSE = universe


def _verify_worker(args: tuple[dict[str, Any], int, int, int]) -> dict[str, Any]:
    spec_dict, n_perm, trial_count, seed = args
    assert _WORKER_UNIVERSE is not None
    spec = SignalSpec.from_dict(spec_dict)
    return verify_signal(
        spec,
        _WORKER_UNIVERSE,
        n_perm=n_perm,
        ledger_path=None,  # Parent logs centrally in deterministic order
        trial_count_override=trial_count,
        seed=seed,
    )


def _run_parallel_verify(
    universe: VerifyUniverse,
    tasks: list[tuple[dict[str, Any], int, int, int]],
    workers: int,
) -> list[dict[str, Any]]:
    """Use Linux fork copy-on-write to share read-only VerifyUniverse across workers without pickling."""
    global _WORKER_UNIVERSE
    _WORKER_UNIVERSE = universe
    if workers <= 1 or len(tasks) <= 2:
        return [_verify_worker(t) for t in tasks]
    import multiprocessing as mp
    ctx = mp.get_context("fork") if "fork" in mp.get_all_start_methods() else mp.get_context()
    if ctx.get_start_method() == "fork":
        with ctx.Pool(processes=workers) as pool:
            return pool.map(_verify_worker, tasks)
    with ProcessPoolExecutor(max_workers=workers, initializer=_init_worker, initargs=(universe,)) as ex:
        return list(ex.map(_verify_worker, tasks))


def run_terrain_grid(
    base_spec: SignalSpec,
    param_grid: Mapping[str, Sequence[float]],
    universe: VerifyUniverse,
    *,
    workers: int = 4,
    n_perm: int = 2000,
    total_trials_for_correction: int | None = None,
    ledger_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Evaluate a compact parameter terrain grid in parallel across CPU cores and log every trial."""
    keys = list(param_grid.keys())
    import itertools
    combos = list(itertools.product(*(param_grid[k] for k in keys)))
    n_eff = max(len(combos), int(total_trials_for_correction or len(combos)))
    specs_out: list[SignalSpec] = []
    tasks: list[tuple[dict[str, Any], int, int, int]] = []
    for idx, vals in enumerate(combos):
        p = dict(base_spec.params)
        for k, v in zip(keys, vals):
            p[k] = float(v)
        sp = base_spec.with_params(p, suffix=f"_g{idx}")
        specs_out.append(sp)
        tasks.append((sp.to_dict(), n_perm, n_eff, 100 + idx))

    results = _run_parallel_verify(universe, tasks, workers)

    if ledger_path is not None:
        from .verify import _record_ledger
        for sp, res in zip(specs_out, results):
            _record_ledger(ledger_path, sp, universe.split, res["absolute"], res["excess"])
    return results


def run_full_campaign(
    *,
    data_root: Path = DEFAULT_DATA_ROOT,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    output_path: Path,
    ledger_path: Path,
    workers: int = 1,
    n_perm: int = DEFAULT_N_PERM,
    enable_models: bool = False,
    symbols_limit: int | None = None,
) -> dict[str, Any]:
    """Run complete dev-only campaign: naked X-ray -> fork comparisons -> terrain -> evolution."""
    manifest = json.loads((data_root / "manifest.json").read_text(encoding="utf-8"))
    syms = list(manifest["universe_symbols"])
    if symbols_limit:
        syms = syms[:symbols_limit]

    panels, eval_dates = load_dev_panels(
        data_root=data_root,
        cache_dir=cache_dir,
        symbols=syms,
        start_date=DEV_START,
        end_date=DEV_END,
        split="dev",
    )
    universe = VerifyUniverse(panels, eval_dates, split="dev")

    groups = seed_and_fork_specs()
    evolved = generate_evolved_candidates()

    # Stage 1: Naked X-rays + Forks
    seed_results: list[dict[str, Any]] = []
    anatomies: dict[str, Any] = {}
    all_initial = groups["seed1"] + groups["seed2"]

    # Evaluate initial specs cleanly with honest multiple-testing ledger count
    all_specs: list[SignalSpec] = list(all_initial) + list(evolved)

    # Optional multi-model proposal step (zero chat/sealed leak)
    ds_requests: list[dict[str, Any]] = []
    model_status: dict[str, str] = {}
    if enable_models:
        quick_summaries = []
        for sp in all_initial[:6]:
            r_quick = verify_signal(sp, universe, n_perm=1000, ledger_path=None, trial_count_override=len(all_initial))
            quick_summaries.append({
                "signal_id": sp.signal_id,
                "sources": list(sp.sources),
                "abs_grade": r_quick["absolute"]["grade"],
                "abs_bp": r_quick["absolute"]["mean_0m_bp"],
                "exc_grade": r_quick["excess"]["grade"],
                "exc_bp": r_quick["excess"]["mean_0m_bp"],
                "plateau": r_quick["absolute"]["plateau_window"] or r_quick["excess"]["plateau_window"],
                "n_trades": r_quick["absolute"]["n_trades"],
                "anatomy": analyze_error_cases(sp, universe),
            })
        ai_cands, ds_requests, model_status = propose_with_models(quick_summaries)
        all_specs.extend(ai_cands)

    # Deduplicate by expr_hash & include prior ledger + terrain grid in multiple-testing denominator!
    from .verify import _record_ledger, count_ledger_hypotheses

    dedup_specs: list[SignalSpec] = []
    seen_h: set[str] = set()
    for sp in all_specs:
        h = sp.expr_hash()
        if h not in seen_h:
            seen_h.add(h)
            dedup_specs.append(sp)

    s1_grid = {"vr_min": [1.5, 2.0, 2.5, 3.0], "share_min": [0.65, 0.72, 0.80]}
    s2_grid = {"vr_min": [1.3, 1.6, 2.0, 2.4], "body_min": [0.40, 0.50, 0.60]}
    terrain_count = (len(s1_grid["vr_min"]) * len(s1_grid["share_min"])) + (
        len(s2_grid["vr_min"]) * len(s2_grid["body_min"])
    )
    prior_ledger_count = count_ledger_hypotheses(ledger_path)
    total_hypotheses = prior_ledger_count + len(dedup_specs) + terrain_count

    tasks = [
        (sp.to_dict(), n_perm, total_hypotheses, 42 + i * 7)
        for i, sp in enumerate(dedup_specs)
    ]

    all_results = _run_parallel_verify(universe, tasks, workers)

    # Log centrally to immutable ledger
    for sp, res in zip(dedup_specs, all_results):
        _record_ledger(ledger_path, sp, "dev", res["absolute"], res["excess"])
        if sp.metadata.get("stage") in ("raw_xray", "fork"):
            anatomies[sp.signal_id] = analyze_error_cases(sp, universe)

    # Stage 2: Compact terrain maps around Seed 1 & Seed 2 (also logged in ledger!)
    terrain_s1 = run_terrain_grid(
        groups["seed1"][0],
        s1_grid,
        universe,
        workers=workers,
        n_perm=2000,
        total_trials_for_correction=total_hypotheses,
        ledger_path=ledger_path,
    )
    terrain_s2 = run_terrain_grid(
        groups["seed2"][0],
        s2_grid,
        universe,
        workers=workers,
        n_perm=2000,
        total_trials_for_correction=total_hypotheses,
        ledger_path=ledger_path,
    )

    # Rank dual leaderboards
    abs_board = sorted(
        all_results,
        key=lambda r: (r["absolute"]["grade"], r["absolute"]["rank_score"], r["absolute"]["mean_0m_bp"] or -9999.0),
        reverse=True,
    )
    exc_board = sorted(
        all_results,
        key=lambda r: (r["excess"]["grade"], r["excess"]["rank_score"], r["excess"]["mean_0m_bp"] or -9999.0),
        reverse=True,
    )

    payload = {
        "dev_range": [DEV_START, DEV_END],
        "eval_days_count": len(eval_dates),
        "symbols_count": len(syms),
        "panels_count": len(panels),
        "total_hypotheses_evaluated": total_hypotheses,
        "n_perm": n_perm,
        "model_status": model_status,
        "data_source_requests": ds_requests,
        "anatomies": anatomies,
        "results": all_results,
        "absolute_leaderboard": [
            {
                "signal_id": r["signal_id"],
                "name": r["name"],
                "sources": r["sources"],
                "dev_grade": r["absolute"]["grade"],
                "rank_score": r["absolute"]["rank_score"],
                "n_trades": r["absolute"]["n_trades"],
                "active_days": r["absolute"]["active_days"],
                "plateau": r["absolute"]["plateau_window"],
                "mean_0m_bp": r["absolute"]["mean_0m_bp"],
                "mean_2m_bp": r["absolute"]["mean_2m_bp"],
                "pf": r["absolute"]["profit_factor"],
                "cscv": r["absolute"]["cscv_pos_share"],
                "param_surv": r["absolute"]["param_survival"],
                "p_adj": r["absolute"]["p_adj"],
                "fail_reasons": r["absolute"]["fail_reasons"],
            }
            for r in abs_board
        ],
        "excess_leaderboard": [
            {
                "signal_id": r["signal_id"],
                "name": r["name"],
                "sources": r["sources"],
                "dev_grade": r["excess"]["grade"],
                "rank_score": r["excess"]["rank_score"],
                "n_trades": r["excess"]["n_trades"],
                "active_days": r["excess"]["active_days"],
                "plateau": r["excess"]["plateau_window"],
                "mean_0m_bp": r["excess"]["mean_0m_bp"],
                "mean_2m_bp": r["excess"]["mean_2m_bp"],
                "pf": r["excess"]["profit_factor"],
                "cscv": r["excess"]["cscv_pos_share"],
                "param_surv": r["excess"]["param_survival"],
                "p_adj": r["excess"]["p_adj"],
                "fail_reasons": r["excess"]["fail_reasons"],
            }
            for r in exc_board
        ],
        "terrain_seed1": [
            {
                "params": r["spec"]["params"],
                "n_trades": r["absolute"]["n_trades"],
                "abs_grade": r["absolute"]["grade"],
                "abs_bp": r["absolute"]["mean_0m_bp"],
                "exc_grade": r["excess"]["grade"],
                "exc_bp": r["excess"]["mean_0m_bp"],
            }
            for r in terrain_s1
        ],
        "terrain_seed2": [
            {
                "params": r["spec"]["params"],
                "n_trades": r["absolute"]["n_trades"],
                "abs_grade": r["absolute"]["grade"],
                "abs_bp": r["absolute"]["mean_0m_bp"],
                "exc_grade": r["excess"]["grade"],
                "exc_bp": r["excess"]["mean_0m_bp"],
            }
            for r in terrain_s2
        ],
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return payload


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Run Signal Lab v1 dev campaign (seeds + forks + terrain + evolution).")
    ap.add_argument("--data-root", default=str(DEFAULT_DATA_ROOT))
    ap.add_argument("--cache-dir", default=str(DEFAULT_CACHE_DIR))
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "reports" / "campaign_v1.json"))
    ap.add_argument("--ledger", default=str(Path(__file__).resolve().parent / "trial_ledger.jsonl"))
    ap.add_argument("--workers", type=int, default=max(1, min(8, os.cpu_count() or 1)))
    ap.add_argument("--n-perm", type=int, default=DEFAULT_N_PERM)
    ap.add_argument("--enable-models", action="store_true")
    ap.add_argument("--symbols-limit", type=int, default=0)
    args = ap.parse_args()

    res = run_full_campaign(
        data_root=Path(args.data_root),
        cache_dir=Path(args.cache_dir),
        output_path=Path(args.out),
        ledger_path=Path(args.ledger),
        workers=args.workers,
        n_perm=args.n_perm,
        enable_models=args.enable_models,
        symbols_limit=args.symbols_limit or None,
    )
    print(json.dumps({
        "eval_days": res["eval_days_count"],
        "panels": res["panels_count"],
        "hypotheses": res["total_hypotheses_evaluated"],
        "top_abs": res["absolute_leaderboard"][:5],
        "top_exc": res["excess_leaderboard"][:5],
        "model_status": res["model_status"],
    }, indent=2, ensure_ascii=False))
