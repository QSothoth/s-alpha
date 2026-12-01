"""Signal Lab v2 Dev-Only White-Box Multi-Horizon Mining Engine.

Strictly dev-isolated (`2025-12-01 .. 2026-06-15`):
- Calls `audit_dev_tree_zero_sealed` BEFORE loading any panel; refuses any tree touching >= 2026-07-01.
- Runs disciplined multi-wave white-box hypotheses across 6 economic families, both directions,
  all 3 horizon bands (`intraday`, `short`, `swing`), and both options & non-options universes.
- Records EVERY unique `expr_hash` honestly into `studies/signal_lab/trial_ledger_v2.jsonl`.
- Computes pairwise `(symbol, date, direction)` Jaccard overlap, regime balance, intraday MFE/MAE +
  TP/SL barrier stats, BH-FDR q-values, and freezes final candidates with deterministic `lock_sha256`.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import multiprocessing as mp
from pathlib import Path
import pickle
import time
from typing import Any, Mapping, Sequence

import numpy as np

from .diagnostics import (
    IntradayMfeTables,
    build_intraday_mfe_tables,
    compute_bh_qvalues,
    compute_candidate_mfe_stats,
)
from .signal_spec import SignalSpec, validate_signal_spec
from .sources import (
    DEFAULT_CACHE_DIR,
    DEV_DATA_SUBDIR,
    DEV_DQE_FILENAME,
    DEV_END,
    DEV_START,
    SEALED_TEST_START,
    SealedTestAccessError,
    audit_dev_tree_zero_sealed,
    load_dev_panels,
)
from .verify import (
    DEFAULT_LEDGER_PATH,
    DEFAULT_N_PERM,
    VerifyUniverse,
    _barrel_grade_and_score,
    count_ledger_hypotheses,
    extract_trades,
    resolve_horizon_band,
    verify_signal,
)

# ---------------------------------------------------------------------------
# Constants & Canonical Freezing Helpers
# ---------------------------------------------------------------------------

FROZEN_SCHEMA_VERSION = "signal_lab_frozen_v2"
DEFAULT_FROZEN_PATH = Path(__file__).resolve().parent / "frozen_candidates_v2.json"
DEFAULT_REPORTS_DIR = Path(__file__).resolve().parent / "reports"
EXPECTED_DEV_BUNDLE_SHA256 = "31bbf0f0c8090ac2a77e3851594af68a48840770a574c360617ae07cf4e76028"


def make_spec(
    *,
    signal_id: str,
    name: str,
    description: str,
    family: str,
    horizon_band: str,
    wave: int,
    sources: Sequence[str],
    long_expr: str = "",
    short_expr: str = "",
    params: Mapping[str, float] | None = None,
) -> SignalSpec:
    """Create and immediately AST-validate a white-box SignalSpec."""
    spec = SignalSpec(
        signal_id=signal_id,
        name=name,
        description=description,
        sources=tuple(sources),
        long_expr=long_expr.strip(),
        short_expr=short_expr.strip(),
        params={k: float(v) for k, v in (params or {}).items()},
        metadata={
            "horizon_band": horizon_band,
            "family": family,
            "wave": int(wave),
        },
    )
    validate_signal_spec(spec)
    return spec


def spec_direction(spec: SignalSpec) -> str:
    has_l = bool(spec.long_expr.strip())
    has_s = bool(spec.short_expr.strip())
    if has_l and has_s:
        return "both"
    return "long" if has_l else "short"


def compute_lock_sha256(candidates: Sequence[Mapping[str, Any]]) -> str:
    """Deterministic SHA-256 over frozen (signal_id, spec, dev_locked_windows) aligned with examiner."""
    payload = [
        {
            "signal_id": c["signal_id"],
            "spec": c["spec"],
            "dev_locked_windows": c["dev_locked_windows"],
        }
        for c in candidates
    ]
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def trigger_jaccard(
    keys_a: Sequence[Sequence[Any]],
    keys_b: Sequence[Sequence[Any]],
) -> float:
    """Exact Jaccard similarity of filled (symbol, date, direction) trade trigger sets."""
    sa = {tuple(x) for x in keys_a}
    sb = {tuple(x) for x in keys_b}
    if not sa and not sb:
        return 0.0
    union = len(sa | sb)
    return len(sa & sb) / union if union > 0 else 0.0


def sidak_adjust(p_raw: float, n_eff: int) -> float:
    return float(min(1.0, 1.0 - (1.0 - max(0.0, min(1.0, float(p_raw)))) ** max(1, int(n_eff))))


def validate_cached_dev_universe(universe: VerifyUniverse) -> None:
    """Verify every panel date and future label date inside a deserialized dev universe."""
    if getattr(universe, "split", None) != "dev":
        raise SealedTestAccessError(
            f"Cached universe split must be 'dev', got {getattr(universe, 'split', None)!r}."
        )
    eval_dates = list(getattr(universe, "eval_dates", ()))
    if not eval_dates or min(eval_dates) < DEV_START or max(eval_dates) > DEV_END:
        raise SealedTestAccessError(
            f"Cached universe eval_dates out of dev bounds: {eval_dates[:1]}..{eval_dates[-1:]}"
        )
    prepared = list(getattr(universe, "prepared", ()))
    if not prepared:
        raise SealedTestAccessError("Cached dev universe has 0 prepared panels.")
    for prep in prepared:
        p = prep.panel
        if p.date < DEV_START or p.date > DEV_END or p.date >= SEALED_TEST_START:
            raise SealedTestAccessError(
                f"Cached panel date {p.date!r} ({p.symbol}) breaches dev cutoff {DEV_END}."
            )
        for fd in p.future_dates.values():
            if fd >= SEALED_TEST_START:
                raise SealedTestAccessError(
                    f"Cached panel {p.symbol} {p.date} contains sealed future exit date {fd!r}."
                )


def ensure_dev_data_audited(data_dir: Path, cache_dir: Path) -> dict[str, Any]:
    """Mechanically audit dev_data_v2 + hkex_dqe_dev_v2.json.gz for ZERO sealed dates before load."""
    dqe_path = cache_dir / DEV_DQE_FILENAME
    if not data_dir.is_dir():
        raise FileNotFoundError(f"Dev data directory not found: {data_dir}")
    if not dqe_path.is_file():
        alt = data_dir.parent / DEV_DQE_FILENAME
        dqe_path = alt if alt.is_file() else dqe_path
    audit = audit_dev_tree_zero_sealed(data_dir, dqe_path if dqe_path.is_file() else None)
    if not audit.get("zero_sealed_verified"):
        raise RuntimeError(f"Dev tree zero-sealed audit failed: {audit}")
    return audit


# ---------------------------------------------------------------------------
# Wave 1 Broad White-Box Catalog (80 hypotheses across 6 mandatory families)
# ---------------------------------------------------------------------------


def wave1_hypotheses() -> list[SignalSpec]:
    """80 disciplined, economically grounded white-box hypotheses across 6 families."""
    specs: list[SignalSpec] = []

    def add(**kwargs: Any) -> None:
        specs.append(make_spec(wave=1, **kwargs))

    # =========================================================================
    # Family 1: Deep-OTM Call Mania Fade (Short · swing / short / intraday) [14]
    # =========================================================================
    opt_d1_intra = ("hkex_options", "daily_bars", "intraday_bars")

    add(
        signal_id="w1_f1_deep_call_overheat_gapfade_sw",
        name="Deep OTM Call Mania + 5d Overheat + Gap Fade (Swing)",
        description="High deep-OTM share & OTM10 call skew after 5d run-up, next-day gap-up fails below open & VWAP",
        family="f1_call_mania_short",
        horizon_band="swing",
        sources=opt_d1_intra,
        short_expr=(
            "opt_deep_otm_share >= min_deep_sh and opt_otm10_call_share >= min_c_sh "
            "and d1_ret_5d >= min_r5 and intra_gap_pct > 0 and intra_ret_open <= -min_fade "
            "and intra_vwap_dev < 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_deep_sh": 0.35, "min_c_sh": 0.70, "min_r5": 0.04, "min_fade": 0.005, "max_min": 140},
    )
    add(
        signal_id="w1_f1_deep_call_ma20_orb_dn_sw",
        name="Deep OTM Call Mania + MA20 Stretched + ORB15 Breakdown (Swing)",
        description="Deep-OTM call mania stretched above MA20 breaks below 15m opening range low",
        family="f1_call_mania_short",
        horizon_band="swing",
        sources=opt_d1_intra,
        short_expr=(
            "opt_deep_otm_share >= min_deep_sh and opt_otm10_call_share >= min_c_sh "
            "and d1_dist_ma20 >= min_ma20 and intra_orb15_break <= -1 "
            "and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_deep_sh": 0.35, "min_c_sh": 0.70, "min_ma20": 0.05, "max_min": 140},
    )
    add(
        signal_id="w1_f1_iv15_call_surge_fade_sw",
        name="IV-OTM15 Call Surge + Overheat + VWAP Rejection (Swing)",
        description="Extreme 1.5-sigma OTM call volume surge after rally, next day loses VWAP",
        family="f1_call_mania_short",
        horizon_band="swing",
        sources=opt_d1_intra,
        short_expr=(
            "opt_iv_otm15_vol_ratio >= min_vr and opt_iv_otm15_call_share >= min_c_sh "
            "and d1_ret_5d >= min_r5 and intra_vwap_dev <= -min_vdev "
            "and intra_ret_open < 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_vr": 3.0, "min_c_sh": 0.75, "min_r5": 0.04, "min_vdev": 0.005, "max_min": 210},
    )
    add(
        signal_id="w1_f1_iv15_call_surge_pm_fade_sh",
        name="IV-OTM15 Call Surge + Afternoon Breakdown (Short)",
        description="Extreme 1.5-sigma OTM call mania exhausts in afternoon below AM low",
        family="f1_call_mania_short",
        horizon_band="short",
        sources=opt_d1_intra,
        short_expr=(
            "opt_iv_otm15_vol_ratio >= min_vr and opt_iv_otm15_call_share >= min_c_sh "
            "and d1_dist_ma20 >= min_ma20 and intra_am_high_break <= -1 "
            "and intra_pm_open_ret < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_vr": 2.5, "min_c_sh": 0.70, "min_ma20": 0.04, "max_min": 290},
    )
    add(
        signal_id="w1_f1_skew_call_mania_orb_sh",
        name="Positive IV Skew + OTM10 Call Surge + ORB15 Down (Short)",
        description="Call IV premium over puts (positive skew) with OTM10 call surge breaks ORB15 low",
        family="f1_call_mania_short",
        horizon_band="short",
        sources=opt_d1_intra,
        short_expr=(
            "opt_iv_skew >= min_skew and opt_otm10_call_share >= min_c_sh "
            "and opt_iv_otm10_cv_ratio >= min_cvr and d1_ret_3d >= min_r3 "
            "and intra_orb15_break <= -1 and intra_min_of_day <= max_min"
        ),
        params={"min_skew": 1.0, "min_c_sh": 0.70, "min_cvr": 2.0, "min_r3": 0.02, "max_min": 150},
    )
    add(
        signal_id="w1_f1_skew_z_overheat_sw",
        name="IV Skew Z-Spike + 20d Runup + Intraday Weakness (Swing)",
        description="Abnormal call skew z-score after strong 20d runup fails intraday",
        family="f1_call_mania_short",
        horizon_band="swing",
        sources=opt_d1_intra,
        short_expr=(
            "opt_iv_skew_z >= min_skz and opt_call_share >= min_c_sh "
            "and d1_runup_20d >= min_runup and intra_ret_open <= -min_fade "
            "and intra_vwap_dev < 0 and intra_min_of_day >= 20 and intra_min_of_day <= max_min"
        ),
        params={"min_skz": 1.0, "min_c_sh": 0.65, "min_runup": 0.12, "min_fade": 0.005, "max_min": 210},
    )
    add(
        signal_id="w1_f1_otm10_call_3d_climax_sw",
        name="3-Day Sustained IV10 Call Climax + Overheat Fade (Swing)",
        description="3-day persistent OTM call buying climax after rally confirmed by intraday breakdown",
        family="f1_call_mania_short",
        horizon_band="swing",
        sources=opt_d1_intra,
        short_expr=(
            "opt_iv10_cv_3d_ratio >= min_cv3 and opt_otm10_call_share >= min_c_sh "
            "and d1_dist_ma20 >= min_ma20 and intra_vwap_dev <= -min_vdev "
            "and intra_min_of_day >= 20 and intra_min_of_day <= max_min"
        ),
        params={"min_cv3": 2.0, "min_c_sh": 0.70, "min_ma20": 0.05, "min_vdev": 0.005, "max_min": 240},
    )
    add(
        signal_id="w1_f1_deep_call_sweep_hi_in",
        name="Deep OTM Call Mania + M5 Sweep High Reject (Intraday)",
        description="Overheated deep-OTM call mania sweeps intraday high on 5m bar and closes back down",
        family="f1_call_mania_short",
        horizon_band="intraday",
        sources=opt_d1_intra,
        short_expr=(
            "opt_deep_otm_share >= min_deep_sh and opt_otm10_call_share >= min_c_sh "
            "and d1_ret_5d >= min_r5 and m5_closed >= 1 and m5_sweep_high_6 >= 1 "
            "and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_deep_sh": 0.30, "min_c_sh": 0.70, "min_r5": 0.03, "max_min": 240},
    )
    add(
        signal_id="w1_f1_deep_call_orb_dn_in",
        name="Deep OTM Call Mania + Early ORB15 Breakdown (Intraday)",
        description="Call mania stretched above MA20 breaks ORB15 low in first 90m while lagging HSI",
        family="f1_call_mania_short",
        horizon_band="intraday",
        sources=opt_d1_intra,
        short_expr=(
            "opt_deep_otm_share >= min_deep_sh and opt_otm10_call_share >= min_c_sh "
            "and d1_dist_ma20 >= min_ma20 and intra_orb15_break <= -1 "
            "and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_deep_sh": 0.30, "min_c_sh": 0.70, "min_ma20": 0.04, "min_rel": 0.005, "max_min": 120},
    )
    add(
        signal_id="w1_f1_iv15_call_vwap_reclaim_dn_in",
        name="IV-OTM15 Call Mania + VWAP Breakdown Reclaim Short (Intraday)",
        description="Deep IV-OTM15 call frenzy loses VWAP with negative relative strength",
        family="f1_call_mania_short",
        horizon_band="intraday",
        sources=opt_d1_intra,
        short_expr=(
            "opt_iv_otm15_vol_ratio >= min_vr and opt_iv_otm15_call_share >= min_c_sh "
            "and d1_ret_3d >= min_r3 and intra_vwap_reclaim <= -1 "
            "and intra_rel_hsi < 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_vr": 2.5, "min_c_sh": 0.70, "min_r3": 0.02, "max_min": 210},
    )
    add(
        signal_id="w1_f1_deep_call_pm_exhaust_in",
        name="Deep OTM Call Mania + Afternoon Exhaustion (Intraday)",
        description="Overbought call mania fades in afternoon below PM open and VWAP",
        family="f1_call_mania_short",
        horizon_band="intraday",
        sources=opt_d1_intra,
        short_expr=(
            "opt_deep_otm_share >= min_deep_sh and opt_call_share >= min_c_sh "
            "and d1_ret_5d >= min_r5 and intra_min_of_day >= 155 and intra_min_of_day <= max_min "
            "and intra_pm_open_ret <= -min_pm and intra_vwap_dev < 0"
        ),
        params={"min_deep_sh": 0.35, "min_c_sh": 0.65, "min_r5": 0.04, "min_pm": 0.005, "max_min": 270},
    )
    add(
        signal_id="w1_f1_otm15_call_climax_m15_dn_sh",
        name="OTM15 Call Climax + M15 Breakdown Below MA20 Stretch (Short)",
        description="OTM15 call surge after big 1d/5d jump breaks 15m 4-bar low",
        family="f1_call_mania_short",
        horizon_band="short",
        sources=opt_d1_intra,
        short_expr=(
            "opt_otm15_cv_ratio >= min_cvr and opt_otm15_call_share >= min_c_sh "
            "and d1_ret_5d >= min_r5 and m15_closed >= 1 and m15_break_low_4 >= 1 "
            "and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 2.5, "min_c_sh": 0.70, "min_r5": 0.04, "max_min": 240},
    )
    add(
        signal_id="w1_f1_call_mania_bull_safe_sw",
        name="Bull-Safe Call Mania Fade (Relative Weakness Required, Swing)",
        description="Deep OTM call mania short guarded by negative relative strength vs HSI to avoid bull squeezes",
        family="f1_call_mania_short",
        horizon_band="swing",
        sources=opt_d1_intra,
        short_expr=(
            "opt_deep_otm_share >= min_deep_sh and opt_otm10_call_share >= min_c_sh "
            "and d1_dist_ma20 >= min_ma20 and intra_rel_hsi <= -min_rel "
            "and intra_vwap_dev <= -min_vdev and intra_min_of_day >= 20 and intra_min_of_day <= max_min"
        ),
        params={"min_deep_sh": 0.35, "min_c_sh": 0.70, "min_ma20": 0.05, "min_rel": 0.01, "min_vdev": 0.004, "max_min": 240},
    )
    add(
        signal_id="w1_f1_call_share_jump_overheat_sh",
        name="1-Day Call Share Jump + Overheat + Weak Open (Short)",
        description="Sudden T-1 call share jump into an already stretched stock fails intraday",
        family="f1_call_mania_short",
        horizon_band="short",
        sources=opt_d1_intra,
        short_expr=(
            "opt_call_share_chg_1d >= min_chg and opt_otm5_call_share >= min_c_sh "
            "and opt_tot_vol_ratio >= min_tvr and d1_dist_ma20 >= min_ma20 "
            "and intra_ret_open <= -min_fade and intra_vwap_dev < 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_chg": 0.15, "min_c_sh": 0.70, "min_tvr": 1.5, "min_ma20": 0.04, "min_fade": 0.005, "max_min": 180},
    )

    # =========================================================================
    # Family 2: Pure Monthly 1DTE Morning Pulse (Long · intraday / short) [12]
    # Note: strictly excludes weekly-only 1DTE!
    # 6 strict expiry-day (`opt_has_1dte_monthly >= 1`) + 6 monthly 1DTE/T+1 window (`opt_days_since_mon_1dte <= 1`)
    # =========================================================================
    add(
        signal_id="w1_f2_mon1dte_strict_orb15_in",
        name="Strict Monthly 1DTE + ORB15 Breakout + VWAP (Intraday)",
        description="Pure monthly expiry day (excludes weeklies) with morning ORB15 breakout above VWAP",
        family="f2_monthly_1dte_pulse",
        horizon_band="intraday",
        sources=opt_d1_intra,
        long_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_call_share >= min_cs "
            "and intra_orb15_break >= 1 and intra_vwap_dev >= min_vdev "
            "and intra_vol_ratio_5m >= min_vr5 and intra_min_of_day <= max_min"
        ),
        params={"min_cs": 0.55, "min_vdev": 0.003, "min_vr5": 1.2, "max_min": 120},
    )
    add(
        signal_id="w1_f2_mon1dte_strict_iv10_orb_in",
        name="Strict Monthly 1DTE IV10 Call Surge + ORB15 (Intraday)",
        description="Pure monthly 1DTE with elevated IV10 call volume breaks morning ORB15 high",
        family="f2_monthly_1dte_pulse",
        horizon_band="intraday",
        sources=opt_d1_intra,
        long_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_iv10_cv_ratio >= min_cvr "
            "and intra_orb15_break >= 1 and intra_vwap_dev > 0 "
            "and intra_hsi_ret >= -max_hsi_dn and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 0.5, "max_hsi_dn": 0.005, "max_min": 120},
    )
    add(
        signal_id="w1_f2_mon1dte_strict_vwap_reclaim_in",
        name="Strict Monthly 1DTE + Morning VWAP Reclaim + Tailwind (Intraday)",
        description="Pure monthly 1DTE stock reclaims VWAP in morning with positive HSI tailwind",
        family="f2_monthly_1dte_pulse",
        horizon_band="intraday",
        sources=opt_d1_intra,
        long_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_vol_ratio >= min_dvr "
            "and intra_vwap_reclaim >= 1 and intra_hsi_ret > 0 "
            "and d1_dist_ma20 >= min_ma20 and intra_min_of_day <= max_min"
        ),
        params={"min_dvr": 0.25, "min_ma20": -0.05, "max_min": 140},
    )
    add(
        signal_id="w1_f2_mon1dte_strict_m5_break_in",
        name="Strict Monthly 1DTE + M5 Vol Breakout (Intraday)",
        description="Pure monthly 1DTE with active 1DTE call flow breaks 5m 6-bar high on volume",
        family="f2_monthly_1dte_pulse",
        horizon_band="intraday",
        sources=opt_d1_intra,
        long_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_call_share >= min_cs "
            "and m5_closed >= 1 and m5_break_high_6 >= 1 and m5_vol_ratio >= min_mvr "
            "and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_cs": 0.55, "min_mvr": 1.4, "max_min": 140},
    )
    add(
        signal_id="w1_f2_mon1dte_strict_orb15_sh",
        name="Strict Monthly 1DTE + ORB15 + Trend Follow-Through (Short)",
        description="Pure monthly 1DTE call-skewed stock breaks ORB15 above MA20 for multi-hour to 3d follow-through",
        family="f2_monthly_1dte_pulse",
        horizon_band="short",
        sources=opt_d1_intra,
        long_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_call_share >= min_cs "
            "and d1_dist_ma20 >= min_ma20 and intra_orb15_break >= 1 "
            "and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_cs": 0.55, "min_ma20": -0.02, "max_min": 140},
    )
    add(
        signal_id="w1_f2_mon1dte_strict_rel_strength_sh",
        name="Strict Monthly 1DTE + Relative Strength Surge (Short)",
        description="Pure monthly 1DTE stock outperforms HSI in morning above VWAP",
        family="f2_monthly_1dte_pulse",
        horizon_band="short",
        sources=opt_d1_intra,
        long_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_vol_ratio >= min_dvr "
            "and intra_rel_hsi >= min_rel and intra_vwap_dev >= min_vdev "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_dvr": 0.25, "min_rel": 0.01, "min_vdev": 0.003, "max_min": 140},
    )
    # Monthly 1DTE + immediate post-expiry unpinning window (opt_days_since_mon_1dte <= 1 -> 12 active days in DEV!)
    add(
        signal_id="w1_f2_mon_win_orb15_vwap_in",
        name="Monthly 1DTE Window (0-1d) + ORB15 + Vol Breakout (Intraday)",
        description="Monthly expiry & T+1 unpinning window (no weeklies) with morning ORB15 + volume + VWAP",
        family="f2_monthly_1dte_pulse",
        horizon_band="intraday",
        sources=opt_d1_intra,
        long_expr=(
            "opt_days_since_mon_1dte <= 1 and opt_is_weekly_only_1dte < 1 "
            "and opt_call_share >= min_cs and intra_orb15_break >= 1 "
            "and intra_vwap_dev >= min_vdev and intra_vol_ratio_5m >= min_vr5 "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_cs": 0.55, "min_vdev": 0.003, "min_vr5": 1.3, "max_min": 120},
    )
    add(
        signal_id="w1_f2_mon_win_hsi_orb15_in",
        name="Monthly 1DTE Window (0-1d) + HSI Tailwind + ORB15 (Intraday)",
        description="Monthly expiry/unpinning window with HSI positive and strong ORB15 breakout",
        family="f2_monthly_1dte_pulse",
        horizon_band="intraday",
        sources=opt_d1_intra,
        long_expr=(
            "opt_days_since_mon_1dte <= 1 and opt_is_weekly_only_1dte < 1 "
            "and intra_orb15_break >= 1 and intra_hsi_ret > 0 and intra_rel_hsi >= min_rel "
            "and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_rel": 0.008, "max_min": 120},
    )
    add(
        signal_id="w1_f2_mon_win_vwap_reclaim_in",
        name="Monthly 1DTE Window (0-1d) + VWAP Reclaim + Trend (Intraday)",
        description="Monthly expiry/unpinning window reclaims VWAP in morning on stocks near/above MA20",
        family="f2_monthly_1dte_pulse",
        horizon_band="intraday",
        sources=opt_d1_intra,
        long_expr=(
            "opt_days_since_mon_1dte <= 1 and opt_is_weekly_only_1dte < 1 "
            "and d1_dist_ma20 >= min_ma20 and intra_vwap_reclaim >= 1 "
            "and intra_rel_hsi > 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_ma20": -0.03, "max_min": 140},
    )
    add(
        signal_id="w1_f2_mon_win_m5_break_sh",
        name="Monthly 1DTE Window (0-1d) + M5 Breakout + Call Skew (Short)",
        description="Monthly expiry/unpinning window with OTM5 call volume breaks 5m high for 60m..3d pulse",
        family="f2_monthly_1dte_pulse",
        horizon_band="short",
        sources=opt_d1_intra,
        long_expr=(
            "opt_days_since_mon_1dte <= 1 and opt_is_weekly_only_1dte < 1 "
            "and opt_otm5_call_share >= min_cs and m5_closed >= 1 and m5_break_high_6 >= 1 "
            "and m5_vol_ratio >= min_mvr and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_cs": 0.58, "min_mvr": 1.5, "max_min": 140},
    )
    add(
        signal_id="w1_f2_mon_win_orb15_trend_sh",
        name="Monthly 1DTE Window (0-1d) + ORB15 + Uptrend (Short)",
        description="Monthly expiry/unpinning window above MA20 breaks ORB15 high",
        family="f2_monthly_1dte_pulse",
        horizon_band="short",
        sources=opt_d1_intra,
        long_expr=(
            "opt_days_since_mon_1dte <= 1 and opt_is_weekly_only_1dte < 1 "
            "and d1_dist_ma20 >= min_ma20 and opt_tot_vol_ratio >= min_tvr "
            "and intra_orb15_break >= 1 and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_ma20": 0.01, "min_tvr": 1.2, "max_min": 140},
    )
    add(
        signal_id="w1_f2_mon_win_pm_break_sh",
        name="Monthly 1DTE Window (0-1d) + PM AM-High Breakout (Short)",
        description="Monthly expiry/unpinning window breaks morning high in afternoon with volume acceleration",
        family="f2_monthly_1dte_pulse",
        horizon_band="short",
        sources=opt_d1_intra,
        long_expr=(
            "opt_days_since_mon_1dte <= 1 and opt_is_weekly_only_1dte < 1 "
            "and opt_call_share >= min_cs and intra_am_high_break >= 1 "
            "and intra_pm_vol_accel >= min_pva and intra_min_of_day <= max_min"
        ),
        params={"min_cs": 0.55, "min_pva": 1.2, "max_min": 280},
    )

    # =========================================================================
    # Family 3: Panic Deep-OTM Put Extreme Reversal (Long · intraday/short/swing) [14]
    # =========================================================================
    add(
        signal_id="w1_f3_panic_put_gap_reclaim_sw",
        name="Panic OTM10 Put + Oversold + Gap-Down Reclaim (Swing)",
        description="Deep OTM put panic after 3d drop, next day gaps down then reclaims open & VWAP",
        family="f3_panic_put_reversal",
        horizon_band="swing",
        sources=opt_d1_intra,
        long_expr=(
            "opt_otm10_put_share >= min_psh and opt_iv_otm10_pv_ratio >= min_pvr "
            "and d1_ret_3d <= -min_drop and intra_gap_pct < 0 and intra_ret_open >= min_rec "
            "and intra_vwap_dev > 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_psh": 0.65, "min_pvr": 2.0, "min_drop": 0.03, "min_rec": 0.005, "max_min": 210},
    )
    add(
        signal_id="w1_f3_panic_put_dd20_vwap_sw",
        name="Panic IV10 Put Surge + 20d Drawdown + VWAP Reclaim (Swing)",
        description="Deep 20d drawdown with surging OTM put panic reclaims VWAP intraday",
        family="f3_panic_put_reversal",
        horizon_band="swing",
        sources=opt_d1_intra,
        long_expr=(
            "opt_iv_otm10_pv_ratio >= min_pvr and opt_otm10_put_share >= min_psh "
            "and d1_drawdown_20d <= -min_dd and intra_vwap_reclaim >= 1 "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 2.0, "min_psh": 0.65, "min_dd": 0.10, "max_min": 240},
    )
    add(
        signal_id="w1_f3_panic_iv15_put_orb_sw",
        name="Panic IV-OTM15 Put Climax + Oversold + ORB15 Up (Swing)",
        description="1.5-sigma OTM put surge in oversold stock confirmed by morning ORB15 breakout",
        family="f3_panic_put_reversal",
        horizon_band="swing",
        sources=opt_d1_intra,
        long_expr=(
            "opt_iv_otm15_pv_ratio >= min_pvr and opt_iv_otm15_put_share >= min_psh "
            "and d1_ret_5d <= -min_drop and intra_orb15_break >= 1 "
            "and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 2.5, "min_psh": 0.65, "min_drop": 0.04, "max_min": 180},
    )
    add(
        signal_id="w1_f3_put_skew_fear_dd_sw",
        name="Negative IV Skew Fear + 20d Drawdown + Positive Open (Swing)",
        description="Put IV fear skew on deeply drawn-down stock holds above open & VWAP",
        family="f3_panic_put_reversal",
        horizon_band="swing",
        sources=opt_d1_intra,
        long_expr=(
            "opt_iv_skew <= -min_skew and opt_put_share >= min_psh "
            "and d1_drawdown_20d <= -min_dd and intra_ret_open >= min_rec "
            "and intra_vwap_dev > 0 and intra_min_of_day >= 20 and intra_min_of_day <= max_min"
        ),
        params={"min_skew": 1.2, "min_psh": 0.58, "min_dd": 0.10, "min_rec": 0.006, "max_min": 210},
    )
    add(
        signal_id="w1_f3_panic_put_sweep_lo_sw",
        name="Panic OTM Put + Oversold + M5 Sweep Low Reclaim (Swing)",
        description="Oversold put-panic stock sweeps intraday low on 5m bar and closes back up",
        family="f3_panic_put_reversal",
        horizon_band="swing",
        sources=opt_d1_intra,
        long_expr=(
            "opt_otm10_put_share >= min_psh and opt_tot_vol_ratio >= min_tvr "
            "and d1_ret_3d <= -min_drop and m5_closed >= 1 and m5_sweep_low_6 >= 1 "
            "and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_psh": 0.65, "min_tvr": 1.3, "min_drop": 0.03, "max_min": 240},
    )
    add(
        signal_id="w1_f3_panic_put_gap_reclaim_sh",
        name="Panic OTM Put + Oversold + Gap-Down Reclaim (Short)",
        description="Oversold put-panic stock gaps down then reclaims open & VWAP for 60m..3d bounce",
        family="f3_panic_put_reversal",
        horizon_band="short",
        sources=opt_d1_intra,
        long_expr=(
            "opt_otm10_put_share >= min_psh and opt_iv_otm10_pv_ratio >= min_pvr "
            "and d1_ret_3d <= -min_drop and intra_gap_pct < 0 and intra_ret_open >= min_rec "
            "and intra_vwap_dev > 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_psh": 0.65, "min_pvr": 2.0, "min_drop": 0.03, "min_rec": 0.005, "max_min": 180},
    )
    add(
        signal_id="w1_f3_panic_put_vwap_reclaim_sh",
        name="Panic Put Surge + MA20 Oversold + VWAP Reclaim (Short)",
        description="Below-MA20 oversold stock with put volume spike reclaims VWAP",
        family="f3_panic_put_reversal",
        horizon_band="short",
        sources=opt_d1_intra,
        long_expr=(
            "opt_otm5_put_share >= min_psh and opt_otm5_pv_ratio >= min_pvr "
            "and d1_dist_ma20 <= -min_ma20 and intra_vwap_reclaim >= 1 "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_psh": 0.65, "min_pvr": 1.8, "min_ma20": 0.04, "max_min": 210},
    )
    add(
        signal_id="w1_f3_panic_put_orb15_sh",
        name="Panic Put Climax + Oversold + ORB15 Breakout (Short)",
        description="Deep put-share oversold stock breaks above 15m opening range high",
        family="f3_panic_put_reversal",
        horizon_band="short",
        sources=opt_d1_intra,
        long_expr=(
            "opt_otm10_put_share >= min_psh and opt_iv_otm10_pv_ratio >= min_pvr "
            "and d1_ret_5d <= -min_drop and intra_orb15_break >= 1 "
            "and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_psh": 0.65, "min_pvr": 1.8, "min_drop": 0.04, "max_min": 150},
    )
    add(
        signal_id="w1_f3_panic_put_pm_reversal_sh",
        name="Panic Put + Oversold + PM AM-High Breakout (Short)",
        description="Oversold put-panic stock stages afternoon reversal above morning high",
        family="f3_panic_put_reversal",
        horizon_band="short",
        sources=opt_d1_intra,
        long_expr=(
            "opt_otm10_put_share >= min_psh and d1_drawdown_20d <= -min_dd "
            "and intra_am_high_break >= 1 and intra_vwap_dev > 0 "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_psh": 0.65, "min_dd": 0.10, "max_min": 280},
    )
    add(
        signal_id="w1_f3_panic_put_m15_sweep_in",
        name="Panic Put + Oversold + M15 Sweep Low Reclaim (Intraday)",
        description="Oversold put-panic stock prints 15m lower liquidity sweep & closes above prior low",
        family="f3_panic_put_reversal",
        horizon_band="intraday",
        sources=opt_d1_intra,
        long_expr=(
            "opt_otm5_put_share >= min_psh and d1_ret_3d <= -min_drop "
            "and m15_closed >= 1 and m15_sweep_low >= 1 and intra_vwap_dev > -max_vdev "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_psh": 0.62, "min_drop": 0.03, "max_vdev": 0.005, "max_min": 240},
    )
    add(
        signal_id="w1_f3_panic_put_vwap_reclaim_in",
        name="Panic Put Surge + Oversold + Morning VWAP Reclaim (Intraday)",
        description="Heavy put volume on oversold stock reclaims VWAP in morning session",
        family="f3_panic_put_reversal",
        horizon_band="intraday",
        sources=opt_d1_intra,
        long_expr=(
            "opt_iv_otm10_pv_ratio >= min_pvr and opt_otm10_put_share >= min_psh "
            "and d1_ret_3d <= -min_drop and intra_vwap_reclaim >= 1 "
            "and intra_rel_hsi > 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 1.8, "min_psh": 0.65, "min_drop": 0.025, "max_min": 180},
    )
    add(
        signal_id="w1_f3_panic_put_orb15_in",
        name="Panic Put + Oversold + Early ORB15 Breakout (Intraday)",
        description="Oversold put-panic stock breaks ORB15 high early with relative strength",
        family="f3_panic_put_reversal",
        horizon_band="intraday",
        sources=opt_d1_intra,
        long_expr=(
            "opt_otm10_put_share >= min_psh and d1_drawdown_20d <= -min_dd "
            "and intra_orb15_break >= 1 and intra_rel_hsi >= min_rel "
            "and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_psh": 0.65, "min_dd": 0.09, "min_rel": 0.006, "max_min": 140},
    )
    add(
        signal_id="w1_f3_panic_put_3d_capitulation_sw",
        name="3-Day Persistent Put Capitulation + Reversal (Swing)",
        description="3-day elevated IV10 put volume capitulation in deep drawdown turns positive intraday",
        family="f3_panic_put_reversal",
        horizon_band="swing",
        sources=opt_d1_intra,
        long_expr=(
            "opt_iv10_pv_3d_ratio >= min_pv3 and opt_otm10_put_share >= min_psh "
            "and d1_drawdown_20d <= -min_dd and intra_ret_open >= min_rec "
            "and intra_vwap_dev > 0 and intra_min_of_day >= 20 and intra_min_of_day <= max_min"
        ),
        params={"min_pv3": 1.8, "min_psh": 0.60, "min_dd": 0.10, "min_rec": 0.005, "max_min": 240},
    )
    add(
        signal_id="w1_f3_panic_put_gap_bounce_in",
        name="Panic Put + Gap Down Bounce Above Open (Intraday)",
        description="Put-heavy oversold stock gaps down and rebounds strongly above open & VWAP",
        family="f3_panic_put_reversal",
        horizon_band="intraday",
        sources=opt_d1_intra,
        long_expr=(
            "opt_put_share >= min_psh and opt_tot_vol_ratio >= min_tvr "
            "and d1_ret_3d <= -min_drop and intra_gap_pct <= -min_gap "
            "and intra_ret_open >= min_rec and intra_vwap_dev > 0 and intra_min_of_day >= 10 and intra_min_of_day <= max_min"
        ),
        params={"min_psh": 0.60, "min_tvr": 1.3, "min_drop": 0.03, "min_gap": 0.005, "min_rec": 0.006, "max_min": 140},
    )

    # =========================================================================
    # Family 4: Institutional Net OI Delta & Turnover Divergence (Long & Short · short/swing) [14]
    # =========================================================================
    # Long side (7)
    add(
        signal_id="w1_f4_fresh_call_oi_orb_sw",
        name="Fresh OTM5 Call OI Build + ORB15 Breakout (Swing Long)",
        description="High fresh call opening ratio & positive OTM5 OI diff confirmed by ORB15 breakout",
        family="f4_oi_delta_turnover",
        horizon_band="swing",
        sources=opt_d1_intra,
        long_expr=(
            "opt_otm5_fresh_open_call >= min_fo and opt_otm5_oi_chg_diff >= min_oid "
            "and opt_otm5_cv_ratio >= min_cvr and d1_dist_ma20 >= -max_below "
            "and intra_orb15_break >= 1 and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_fo": 0.55, "min_oid": 0.40, "min_cvr": 1.5, "max_below": 0.04, "max_min": 160},
    )
    add(
        signal_id="w1_f4_call_oi_surge_vwap_sw",
        name="Total Call OI Expansion + Relative Strength (Swing Long)",
        description="Large net call OI increase with high call turnover/OI confirmed intraday",
        family="f4_oi_delta_turnover",
        horizon_band="swing",
        sources=opt_d1_intra,
        long_expr=(
            "opt_oi_call_chg_ratio >= min_oic and opt_cv_oi_ratio >= min_cvoi "
            "and opt_otm5_oi_chg_diff >= min_oid and intra_rel_hsi >= min_rel "
            "and intra_vwap_dev > 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_oic": 0.03, "min_cvoi": 0.05, "min_oid": 0.30, "min_rel": 0.006, "max_min": 210},
    )
    add(
        signal_id="w1_f4_otm10_call_oi_pullback_sw",
        name="OTM10 Call OI Build on Pullback + VWAP Reclaim (Swing Long)",
        description="Institutional OTM10 call OI build while stock is not overextended, reclaims VWAP",
        family="f4_oi_delta_turnover",
        horizon_band="swing",
        sources=opt_d1_intra,
        long_expr=(
            "opt_otm10_oi_chg_diff >= min_oid and opt_otm5_fresh_open_call >= min_fo "
            "and d1_ret_5d <= max_r5 and intra_vwap_reclaim >= 1 "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_oid": 0.50, "min_fo": 0.50, "max_r5": 0.03, "max_min": 240},
    )
    add(
        signal_id="w1_f4_fresh_call_oi_orb_sh",
        name="Fresh OTM5 Call OI Build + ORB15 Breakout (Short Long)",
        description="Fresh OTM5 call accumulation confirmed by morning ORB15 breakout (60m..3d)",
        family="f4_oi_delta_turnover",
        horizon_band="short",
        sources=opt_d1_intra,
        long_expr=(
            "opt_otm5_fresh_open_call >= min_fo and opt_otm5_oi_chg_diff >= min_oid "
            "and opt_cv_oi_ratio >= min_cvoi and intra_orb15_break >= 1 "
            "and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_fo": 0.55, "min_oid": 0.40, "min_cvoi": 0.05, "max_min": 150},
    )
    add(
        signal_id="w1_f4_call_oi_m5_break_sh",
        name="Call OI Build + M5 Volume Breakout (Short Long)",
        description="Net call OI build + high call/OI turnover breaks 5m high on volume",
        family="f4_oi_delta_turnover",
        horizon_band="short",
        sources=opt_d1_intra,
        long_expr=(
            "opt_oi_call_chg_ratio >= min_oic and opt_otm5_fresh_open_call >= min_fo "
            "and m5_closed >= 1 and m5_break_high_6 >= 1 and m5_vol_ratio >= min_mvr "
            "and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_oic": 0.03, "min_fo": 0.50, "min_mvr": 1.4, "max_min": 210},
    )
    add(
        signal_id="w1_f4_put_unwind_squeeze_sw",
        name="Put OI Unwind (Short Covering) + Intraday Strength (Swing Long)",
        description="Heavy put volume with falling put OI (put liquidation/profit taking) + intraday strength",
        family="f4_oi_delta_turnover",
        horizon_band="swing",
        sources=opt_d1_intra,
        long_expr=(
            "opt_oi_put_chg_ratio <= -min_unw and opt_pv_oi_ratio >= min_pvoi "
            "and d1_ret_5d <= max_r5 and intra_ret_open >= min_rec "
            "and intra_vwap_dev > 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_unw": 0.03, "min_pvoi": 0.05, "max_r5": 0.02, "min_rec": 0.005, "max_min": 210},
    )
    add(
        signal_id="w1_f4_call_oi_pm_break_sh",
        name="Fresh Call OI Build + PM AM-High Break (Short Long)",
        description="Institutional call OI expansion breaks morning high in afternoon",
        family="f4_oi_delta_turnover",
        horizon_band="short",
        sources=opt_d1_intra,
        long_expr=(
            "opt_otm5_fresh_open_call >= min_fo and opt_oi_call_chg_ratio >= min_oic "
            "and intra_am_high_break >= 1 and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_fo": 0.55, "min_oic": 0.025, "max_min": 280},
    )

    # Short side (7)
    add(
        signal_id="w1_f4_fresh_put_oi_orb_dn_sw",
        name="Fresh OTM5 Put OI Build + ORB15 Breakdown (Swing Short)",
        description="Institutional fresh put opening & negative OTM5 OI diff confirmed by ORB15 breakdown",
        family="f4_oi_delta_turnover",
        horizon_band="swing",
        sources=opt_d1_intra,
        short_expr=(
            "opt_otm5_fresh_open_put >= min_fo and opt_otm5_oi_chg_diff <= -min_oid "
            "and opt_otm5_pv_ratio >= min_pvr and d1_dist_ma20 >= min_ma20 "
            "and intra_orb15_break <= -1 and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_fo": 0.55, "min_oid": 0.40, "min_pvr": 1.5, "min_ma20": -0.02, "max_min": 180},
    )
    add(
        signal_id="w1_f4_put_oi_surge_rel_weak_sw",
        name="Put OI Surge + High Put Turnover + Relative Weakness (Swing Short)",
        description="Net put OI build with high put turnover/OI & intraday weakness vs HSI",
        family="f4_oi_delta_turnover",
        horizon_band="swing",
        sources=opt_d1_intra,
        short_expr=(
            "opt_oi_put_chg_ratio >= min_oip and opt_pv_oi_ratio >= min_pvoi "
            "and opt_otm5_oi_chg_diff <= -min_oid and intra_rel_hsi <= -min_rel "
            "and intra_vwap_dev < 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_oip": 0.03, "min_pvoi": 0.05, "min_oid": 0.30, "min_rel": 0.006, "max_min": 210},
    )
    add(
        signal_id="w1_f4_call_liq_overheat_sw",
        name="Call OI Liquidation Divergence After Rally (Swing Short)",
        description="High call turnover/OI while call OI drops (long calls exiting!) after rally + weak intraday",
        family="f4_oi_delta_turnover",
        horizon_band="swing",
        sources=opt_d1_intra,
        short_expr=(
            "opt_cv_oi_ratio >= min_cvoi and opt_oi_call_chg_ratio <= -min_liq "
            "and d1_ret_5d >= min_r5 and intra_vwap_dev < 0 "
            "and intra_ret_open <= -min_fade and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_cvoi": 0.06, "min_liq": 0.02, "min_r5": 0.03, "min_fade": 0.004, "max_min": 240},
    )
    add(
        signal_id="w1_f4_otm10_put_oi_vwap_dn_sh",
        name="OTM10 Put OI Build + VWAP Breakdown (Short)",
        description="Deep OTM10 put net OI build confirmed by VWAP breakdown",
        family="f4_oi_delta_turnover",
        horizon_band="short",
        sources=opt_d1_intra,
        short_expr=(
            "opt_otm10_oi_chg_diff <= -min_oid and opt_otm5_fresh_open_put >= min_fo "
            "and intra_vwap_reclaim <= -1 and intra_rel_hsi < 0 "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_oid": 0.50, "min_fo": 0.50, "max_min": 210},
    )
    add(
        signal_id="w1_f4_fresh_put_oi_orb_dn_sh",
        name="Fresh OTM5 Put OI Build + ORB15 Breakdown (Short)",
        description="Fresh put opening + high put turnover/OI breaks ORB15 low",
        family="f4_oi_delta_turnover",
        horizon_band="short",
        sources=opt_d1_intra,
        short_expr=(
            "opt_otm5_fresh_open_put >= min_fo and opt_otm5_oi_chg_diff <= -min_oid "
            "and opt_pv_oi_ratio >= min_pvoi and intra_orb15_break <= -1 "
            "and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_fo": 0.55, "min_oid": 0.40, "min_pvoi": 0.04, "max_min": 150},
    )
    add(
        signal_id="w1_f4_call_liq_pm_fade_sh",
        name="Call Turnover/OI Spike + Call Unwind + PM Breakdown (Short)",
        description="Call volume surge with falling call OI breaks AM low in afternoon",
        family="f4_oi_delta_turnover",
        horizon_band="short",
        sources=opt_d1_intra,
        short_expr=(
            "opt_cv_oi_ratio >= min_cvoi and opt_oi_call_chg_ratio <= -min_liq "
            "and d1_dist_ma20 >= min_ma20 and intra_am_high_break <= -1 "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_cvoi": 0.05, "min_liq": 0.02, "min_ma20": 0.02, "max_min": 290},
    )
    add(
        signal_id="w1_f4_turnover_climax_oi_stall_sw",
        name="Extreme Call Turnover/OI + Stretched MA20 Fade (Swing Short)",
        description="Speculative call turnover/OI blowoff on stretched stock without new net call OI fails intraday",
        family="f4_oi_delta_turnover",
        horizon_band="swing",
        sources=opt_d1_intra,
        short_expr=(
            "opt_cv_oi_ratio >= min_cvoi and opt_otm5_fresh_open_call <= max_fo "
            "and d1_dist_ma20 >= min_ma20 and intra_orb15_break <= -1 "
            "and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_cvoi": 0.08, "max_fo": 0.35, "min_ma20": 0.05, "max_min": 180},
    )

    # =========================================================================
    # Family 5: Post-Monthly Unpinning + Flow / Vol Resonance (Long & Short · intraday/short/swing) [12]
    # =========================================================================
    flow_vol_d1_intra = ("opend_flow", "opend_vol", "daily_bars", "intraday_bars")
    flow_d1_intra = ("opend_flow", "daily_bars", "intraday_bars")
    opt_flow_d1_intra = ("hkex_options", "opend_flow", "daily_bars", "intraday_bars")
    opt_vol_d1_intra = ("hkex_options", "opend_vol", "daily_bars", "intraday_bars")

    add(
        signal_id="w1_f5_unpin_mon_flow_long_sh",
        name="Post-Monthly Unpin (1-3d) + Main Flow In + ORB15 (Short Long)",
        description="1-3 days after monthly expiry unpinning with positive main capital flow breaks ORB15",
        family="f5_unpin_flow_vol",
        horizon_band="short",
        sources=opt_flow_d1_intra,
        long_expr=(
            "opt_days_since_mon_1dte >= 1 and opt_days_since_mon_1dte <= 3 "
            "and flow_divergence >= min_fdiv and intra_orb15_break >= 1 "
            "and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_fdiv": 0.04, "max_min": 160},
    )
    add(
        signal_id="w1_f5_unpin_mon_flow_short_sh",
        name="Post-Monthly Unpin (1-3d) + Main Flow Out + ORB15 Dn (Short)",
        description="1-3 days after monthly expiry unpinning with main outflow & retail buying breaks ORB15 low",
        family="f5_unpin_flow_vol",
        horizon_band="short",
        sources=opt_flow_d1_intra,
        short_expr=(
            "opt_days_since_mon_1dte >= 1 and opt_days_since_mon_1dte <= 3 "
            "and flow_divergence <= -min_fdiv and intra_orb15_break <= -1 "
            "and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_fdiv": 0.04, "max_min": 160},
    )
    add(
        signal_id="w1_f5_unpin_mon_iv_crush_long_sw",
        name="Post-Monthly Unpin (1-3d) + Low IV-HV Spread + Breakout (Swing Long)",
        description="Post-monthly expiry unpinning when IV is cheap vs HV breaks upward",
        family="f5_unpin_flow_vol",
        horizon_band="swing",
        sources=opt_vol_d1_intra,
        long_expr=(
            "opt_days_since_mon_1dte >= 1 and opt_days_since_mon_1dte <= 3 "
            "and vol_iv_hv_diff <= max_ivhv and d1_dist_ma20 >= -max_below "
            "and intra_ret_open >= min_ret and intra_vwap_dev > 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"max_ivhv": 2.0, "max_below": 0.05, "min_ret": 0.005, "max_min": 210},
    )
    add(
        signal_id="w1_f5_unpin_mon_iv_rich_short_sw",
        name="Post-Monthly Unpin (1-3d) + Rich IV-HV Spread + Fade (Swing Short)",
        description="Post-monthly expiry unpinning with expensive IV over HV fades intraday",
        family="f5_unpin_flow_vol",
        horizon_band="swing",
        sources=opt_vol_d1_intra,
        short_expr=(
            "opt_days_since_mon_1dte >= 1 and opt_days_since_mon_1dte <= 3 "
            "and vol_iv_hv_diff >= min_ivhv and intra_ret_open <= -min_fade "
            "and intra_vwap_dev < 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_ivhv": 3.0, "min_fade": 0.005, "max_min": 210},
    )
    add(
        signal_id="w1_f5_flow_z_iv_cheap_long_sw",
        name="Main Flow Z-Spike + Cheap IV Rank + Pullback Reclaim (Swing Long)",
        description="Institutional main inflow spike while IV rank is still low reclaims VWAP",
        family="f5_unpin_flow_vol",
        horizon_band="swing",
        sources=flow_vol_d1_intra,
        long_expr=(
            "flow_main_z15 >= min_fz and flow_divergence >= min_fdiv "
            "and vol_iv_rank_20d <= max_ivr and intra_vwap_reclaim >= 1 "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_fz": 1.0, "min_fdiv": 0.06, "max_ivr": 0.55, "max_min": 210},
    )
    add(
        signal_id="w1_f5_flow_out_iv_spike_short_sw",
        name="Main Flow Outflow + IV Jump + Overheat Fade (Swing Short)",
        description="Main capital exits while retail buys and IV spikes on stretched stock, fails intraday",
        family="f5_unpin_flow_vol",
        horizon_band="swing",
        sources=flow_vol_d1_intra,
        short_expr=(
            "flow_divergence <= -min_fdiv and vol_iv_chg_1d >= min_ivc "
            "and vol_iv_hv_diff >= min_ivhv and d1_dist_ma20 >= min_ma20 "
            "and intra_ret_open <= -min_fade and intra_vwap_dev < 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_fdiv": 0.08, "min_ivc": 1.0, "min_ivhv": 3.0, "min_ma20": 0.03, "min_fade": 0.005, "max_min": 240},
    )
    add(
        signal_id="w1_f5_flow_main_z_orb15_in",
        name="Main Flow Z-Surge + ORB15 Breakout (Intraday Long, All Stocks)",
        description="Strong T-1 main capital inflow z-score breaks morning ORB15 high above VWAP",
        family="f5_unpin_flow_vol",
        horizon_band="intraday",
        sources=flow_d1_intra,
        long_expr=(
            "flow_main_z15 >= min_fz and flow_main_ratio >= min_mr "
            "and intra_orb15_break >= 1 and intra_vwap_dev >= min_vdev "
            "and intra_rel_hsi > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_fz": 1.2, "min_mr": 0.08, "min_vdev": 0.003, "max_min": 140},
    )
    add(
        signal_id="w1_f5_flow_div_neg_orb15_in",
        name="Main Outflow / Retail Trap + ORB15 Breakdown (Intraday Short, All Stocks)",
        description="Main outflow vs retail inflow trap breaks morning ORB15 low below VWAP",
        family="f5_unpin_flow_vol",
        horizon_band="intraday",
        sources=flow_d1_intra,
        short_expr=(
            "flow_divergence <= -min_fdiv and d1_ret_5d >= min_r5 "
            "and intra_orb15_break <= -1 and intra_vwap_dev <= -min_vdev "
            "and intra_rel_hsi < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_fdiv": 0.12, "min_r5": 0.03, "min_vdev": 0.003, "max_min": 150},
    )
    add(
        signal_id="w1_f5_iv_rich_overheat_orb_sh",
        name="High IV-HV Spread + High IV Rank + ORB15 Down (Short)",
        description="Expensive IV vs HV at high 20d IV rank on stretched stock breaks ORB15 low",
        family="f5_unpin_flow_vol",
        horizon_band="short",
        sources=flow_vol_d1_intra,
        short_expr=(
            "vol_iv_hv_diff >= min_ivhv and vol_iv_rank_20d >= min_ivr "
            "and d1_ret_5d >= min_r5 and flow_divergence < 0 "
            "and intra_orb15_break <= -1 and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_ivhv": 5.0, "min_ivr": 0.70, "min_r5": 0.03, "max_min": 180},
    )
    add(
        signal_id="w1_f5_iv_panic_flow_in_long_sh",
        name="High IV Rank + Main Inflow Divergence + VWAP Reclaim (Short Long)",
        description="Fearful IV rank on oversold stock where institutions are quietly buying (positive main flow)",
        family="f5_unpin_flow_vol",
        horizon_band="short",
        sources=flow_vol_d1_intra,
        long_expr=(
            "vol_iv_rank_20d >= min_ivr and flow_divergence >= min_fdiv "
            "and d1_ret_5d <= -min_drop and intra_vwap_reclaim >= 1 "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_ivr": 0.65, "min_fdiv": 0.06, "min_drop": 0.03, "max_min": 210},
    )
    add(
        signal_id="w1_f5_flow_3d_accum_dd_sw",
        name="3-Day Main Accumulation in Drawdown + Breakout (Swing Long, All Stocks)",
        description="3-day sustained main capital accumulation on drawn-down stock confirms intraday",
        family="f5_unpin_flow_vol",
        horizon_band="swing",
        sources=flow_d1_intra,
        long_expr=(
            "flow_main_3d_ratio >= min_m3 and flow_divergence >= min_fdiv "
            "and d1_drawdown_20d <= -min_dd and intra_orb15_break >= 1 "
            "and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_m3": 0.06, "min_fdiv": 0.06, "min_dd": 0.08, "max_min": 180},
    )
    add(
        signal_id="w1_f5_flow_3d_distrib_runup_sw",
        name="3-Day Main Distribution After Runup + Breakdown (Swing Short, All Stocks)",
        description="3-day sustained main outflow after 20d runup confirmed by intraday breakdown",
        family="f5_unpin_flow_vol",
        horizon_band="swing",
        sources=flow_d1_intra,
        short_expr=(
            "flow_main_3d_ratio <= -min_m3 and flow_divergence <= -min_fdiv "
            "and d1_runup_20d >= min_runup and intra_orb15_break <= -1 "
            "and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_m3": 0.04, "min_fdiv": 0.08, "min_runup": 0.12, "max_min": 180},
    )

    # =========================================================================
    # Family 6: No-Option Daily x Intraday Structural Resonance [14]
    # STRICTLY `sources=("daily_bars", "intraday_bars")` (all 163 HK stocks!)
    # =========================================================================
    d1_intra = ("daily_bars", "intraday_bars")

    # Long (7)
    add(
        signal_id="w1_f6_oversold_gap_reclaim_sw",
        name="Daily Oversold + Gap-Down Reclaim Open & VWAP (Swing Long)",
        description="3d/20d oversold stock gaps down then reclaims open & VWAP (pure Daily x Intraday)",
        family="f6_daily_intraday_no_opt",
        horizon_band="swing",
        sources=d1_intra,
        long_expr=(
            "d1_drawdown_20d <= -min_dd and d1_ret_3d <= -min_r3 "
            "and intra_gap_pct <= -min_gap and intra_ret_open >= min_rec "
            "and intra_vwap_dev > 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_dd": 0.12, "min_r3": 0.04, "min_gap": 0.005, "min_rec": 0.008, "max_min": 210},
    )
    add(
        signal_id="w1_f6_oversold_sweep_low_sh",
        name="Daily Oversold + M15 Liquidity Sweep Low Reclaim (Short Long)",
        description="Oversold stock below MA20 sweeps 15m low and reclaims above VWAP",
        family="f6_daily_intraday_no_opt",
        horizon_band="short",
        sources=d1_intra,
        long_expr=(
            "d1_dist_ma20 <= -min_ma20 and d1_ret_3d <= -min_r3 "
            "and m15_closed >= 1 and m15_sweep_low >= 1 and intra_vwap_dev > 0 "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_ma20": 0.06, "min_r3": 0.03, "max_min": 240},
    )
    add(
        signal_id="w1_f6_trend_rel_orb15_in",
        name="Daily Uptrend + Rel Strength + Early ORB15 Vol Break (Intraday Long)",
        description="Strong daily leader above MA20 breaks ORB15 high on 5m volume surge",
        family="f6_daily_intraday_no_opt",
        horizon_band="intraday",
        sources=d1_intra,
        long_expr=(
            "d1_dist_ma20 >= min_ma20 and d1_rel_hsi_5d >= min_drel "
            "and intra_orb15_break >= 1 and intra_vol_ratio_5m >= min_vr5 "
            "and intra_rel_hsi >= min_irel and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_ma20": 0.03, "min_drel": 0.03, "min_vr5": 1.6, "min_irel": 0.008, "max_min": 120},
    )
    add(
        signal_id="w1_f6_pullback_uptrend_vwap_sh",
        name="Uptrend Pullback + VWAP Reclaim + Rel Strength (Short Long)",
        description="Above MA60 uptrend pulls back 3d, then reclaims intraday VWAP with positive rel strength",
        family="f6_daily_intraday_no_opt",
        horizon_band="short",
        sources=d1_intra,
        long_expr=(
            "d1_dist_ma60 >= min_ma60 and d1_ret_3d <= -min_r3 "
            "and intra_vwap_reclaim >= 1 and intra_rel_hsi >= min_irel "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_ma60": 0.05, "min_r3": 0.03, "min_irel": 0.005, "max_min": 210},
    )
    add(
        signal_id="w1_f6_vol_capitulation_orb_sw",
        name="High-Vol Down Day Capitulation + Next-Day ORB15 Break (Swing Long)",
        description="Panic volume selloff closing near lows, next day breaks above ORB15 & VWAP",
        family="f6_daily_intraday_no_opt",
        horizon_band="swing",
        sources=d1_intra,
        long_expr=(
            "d1_ret_1d <= -min_r1 and d1_vol_ratio_15d >= min_dvr and d1_close_pos <= max_cpos "
            "and intra_orb15_break >= 1 and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_r1": 0.03, "min_dvr": 1.6, "max_cpos": 0.30, "max_min": 150},
    )
    add(
        signal_id="w1_f6_cov_5m30m_uptrend_in",
        name="Daily Trend Leader + 5m Overrides 30m Up (Intraday Long)",
        description="Small-over-big TF reversal (5m closes above negative 30m high) in daily uptrend",
        family="f6_daily_intraday_no_opt",
        horizon_band="intraday",
        sources=d1_intra,
        long_expr=(
            "d1_dist_ma20 >= min_ma20 and d1_rel_hsi_5d >= min_drel "
            "and m5_closed >= 1 and cov_5m_over_30m >= 1 and intra_vwap_dev > 0 "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_ma20": 0.02, "min_drel": 0.02, "max_min": 240},
    )
    add(
        signal_id="w1_f6_oversold_pm_accel_in",
        name="Oversold Stock + PM AM-High Break + Vol Accel (Intraday Long)",
        description="Oversold stock breaks morning high in afternoon with volume acceleration",
        family="f6_daily_intraday_no_opt",
        horizon_band="intraday",
        sources=d1_intra,
        long_expr=(
            "d1_drawdown_20d <= -min_dd and intra_am_high_break >= 1 "
            "and intra_pm_vol_accel >= min_pva and intra_rel_hsi >= min_irel "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_dd": 0.12, "min_pva": 1.4, "min_irel": 0.008, "max_min": 270},
    )

    # Short (7)
    add(
        signal_id="w1_f6_climax_gap_fade_sw",
        name="Daily Climax Overbought + Gap-Up Fade Below VWAP (Swing Short)",
        description="Stretched high-volume rally gaps up next day then fails below open & VWAP",
        family="f6_daily_intraday_no_opt",
        horizon_band="swing",
        sources=d1_intra,
        short_expr=(
            "d1_ret_5d >= min_r5 and d1_dist_ma20 >= min_ma20 and d1_vol_ratio_15d >= min_dvr "
            "and intra_gap_pct >= min_gap and intra_ret_open <= -min_fade "
            "and intra_vwap_dev < 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_r5": 0.07, "min_ma20": 0.07, "min_dvr": 1.4, "min_gap": 0.005, "min_fade": 0.008, "max_min": 180},
    )
    add(
        signal_id="w1_f6_overbought_orb15_dn_sw",
        name="Daily 20d Runup Blowoff + ORB15 Breakdown (Swing Short)",
        description="Large 20d runup stretched above MA20 breaks ORB15 low while lagging HSI",
        family="f6_daily_intraday_no_opt",
        horizon_band="swing",
        sources=d1_intra,
        short_expr=(
            "d1_runup_20d >= min_runup and d1_dist_ma20 >= min_ma20 "
            "and intra_orb15_break <= -1 and intra_rel_hsi <= -min_irel "
            "and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_runup": 0.18, "min_ma20": 0.08, "min_irel": 0.008, "max_min": 160},
    )
    add(
        signal_id="w1_f6_overbought_sweep_hi_sh",
        name="Daily Overbought + M15 Liquidity Sweep High Reject (Short)",
        description="Overextended stock sweeps 15m high and closes back down below VWAP",
        family="f6_daily_intraday_no_opt",
        horizon_band="short",
        sources=d1_intra,
        short_expr=(
            "d1_dist_ma20 >= min_ma20 and d1_ret_5d >= min_r5 "
            "and m15_closed >= 1 and m15_sweep_high >= 1 and intra_vwap_dev < 0 "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_ma20": 0.06, "min_r5": 0.05, "max_min": 240},
    )
    add(
        signal_id="w1_f6_weak_trend_orb15_dn_in",
        name="Daily Downtrend Laggard + ORB15 Vol Breakdown (Intraday Short)",
        description="Weak stock below MA20 lagging HSI breaks ORB15 low on volume surge",
        family="f6_daily_intraday_no_opt",
        horizon_band="intraday",
        sources=d1_intra,
        short_expr=(
            "d1_dist_ma20 <= -min_ma20 and d1_rel_hsi_5d <= -min_drel "
            "and intra_orb15_break <= -1 and intra_vol_ratio_5m >= min_vr5 "
            "and intra_rel_hsi <= -min_irel and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_ma20": 0.04, "min_drel": 0.03, "min_vr5": 1.5, "min_irel": 0.008, "max_min": 140},
    )
    add(
        signal_id="w1_f6_overbought_pm_fade_in",
        name="Overbought Rally + Afternoon Breakdown Below AM Low (Intraday Short)",
        description="Stretched stock breaks morning low in afternoon with negative relative strength",
        family="f6_daily_intraday_no_opt",
        horizon_band="intraday",
        sources=d1_intra,
        short_expr=(
            "d1_ret_5d >= min_r5 and d1_dist_ma20 >= min_ma20 "
            "and intra_am_high_break <= -1 and intra_rel_hsi <= -min_irel "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_r5": 0.05, "min_ma20": 0.05, "min_irel": 0.008, "max_min": 270},
    )
    add(
        signal_id="w1_f6_cov_5m30m_overbought_sh",
        name="Daily Overbought + 5m Overrides 30m Down (Short)",
        description="Small-over-big TF bearish reversal (5m closes below positive 30m low) in overbought stock",
        family="f6_daily_intraday_no_opt",
        horizon_band="short",
        sources=d1_intra,
        short_expr=(
            "d1_dist_ma20 >= min_ma20 and d1_ret_5d >= min_r5 "
            "and m5_closed >= 1 and cov_5m_over_30m <= -1 and intra_vwap_dev < 0 "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_ma20": 0.05, "min_r5": 0.04, "max_min": 240},
    )
    add(
        signal_id="w1_f6_exhaustion_bar_vwap_dn_sh",
        name="High-Vol Shooting/Upper-Wick Climax + VWAP Reject (Short)",
        description="High-volume surge day that failed to close near highs breaks below VWAP next day",
        family="f6_daily_intraday_no_opt",
        horizon_band="short",
        sources=d1_intra,
        short_expr=(
            "d1_ret_3d >= min_r3 and d1_vol_ratio_15d >= min_dvr and d1_close_pos <= max_cpos "
            "and intra_vwap_reclaim <= -1 and intra_rel_hsi < 0 "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_r3": 0.04, "min_dvr": 1.6, "max_cpos": 0.45, "max_min": 210},
    )

    return specs


def wave2_hypotheses() -> list[SignalSpec]:
    """30 surgical Wave 2 structural upgrades based on Wave 1 diagnostics & cross-band findings."""
    specs: list[SignalSpec] = []

    def add(**kwargs: Any) -> None:
        specs.append(make_spec(wave=2, **kwargs))

    opt_d1_intra = ("hkex_options", "daily_bars", "intraday_bars")
    flow_vol_d1_intra = ("opend_flow", "opend_vol", "daily_bars", "intraday_bars")
    flow_d1_intra = ("opend_flow", "daily_bars", "intraday_bars")
    d1_intra = ("daily_bars", "intraday_bars")

    # --- Family 1: Deep-OTM Call Mania Short (6) ---
    add(
        signal_id="w2_f1_deep_call_gapfade_rel_sw",
        name="Deep OTM Call Mania + Gap Fade + Rel Weakness (Swing Short)",
        description="Upgrade of Wave 1 G1 winner with relative weakness vs HSI and slightly broader overheat for power",
        family="f1_call_mania_short",
        horizon_band="swing",
        sources=opt_d1_intra,
        short_expr=(
            "opt_deep_otm_share >= min_deep_sh and opt_otm10_call_share >= min_c_sh "
            "and d1_ret_5d >= min_r5 and intra_gap_pct > 0 and intra_ret_open <= -min_fade "
            "and intra_vwap_dev < 0 and intra_rel_hsi < 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_deep_sh": 0.32, "min_c_sh": 0.68, "min_r5": 0.03, "min_fade": 0.004, "max_min": 150},
    )
    add(
        signal_id="w2_f1_deep_call_pm_exhaust_sw",
        name="Deep OTM Call Mania + Afternoon Exhaustion (Swing Short)",
        description="Re-banded Wave 1 hidden gem (+231bp ABS / +154bp EXC in 5d..10d) into its true swing horizon",
        family="f1_call_mania_short",
        horizon_band="swing",
        sources=opt_d1_intra,
        short_expr=(
            "opt_deep_otm_share >= min_deep_sh and opt_call_share >= min_c_sh "
            "and d1_ret_5d >= min_r5 and intra_min_of_day >= 155 and intra_min_of_day <= max_min "
            "and intra_pm_open_ret <= -min_pm and intra_vwap_dev < 0"
        ),
        params={"min_deep_sh": 0.35, "min_c_sh": 0.65, "min_r5": 0.04, "min_pm": 0.005, "max_min": 270},
    )
    add(
        signal_id="w2_f1_deep_call_pm_exhaust_sh",
        name="Deep OTM Call Mania + Afternoon Exhaustion + Rel Weak (Short)",
        description="Afternoon exhaustion on OTM10 call mania with negative relative strength for 1d..3d fade",
        family="f1_call_mania_short",
        horizon_band="short",
        sources=opt_d1_intra,
        short_expr=(
            "opt_deep_otm_share >= min_deep_sh and opt_otm10_call_share >= min_c_sh "
            "and d1_ret_5d >= min_r5 and intra_min_of_day >= 155 and intra_min_of_day <= max_min "
            "and intra_pm_open_ret <= -min_pm and intra_vwap_dev < 0 and intra_rel_hsi < 0"
        ),
        params={"min_deep_sh": 0.32, "min_c_sh": 0.68, "min_r5": 0.035, "min_pm": 0.004, "max_min": 270},
    )
    add(
        signal_id="w2_f1_skew_call_orb_sw",
        name="Positive IV Skew + OTM10 Call Surge + ORB15 Down (Swing Short)",
        description="Re-banded Wave 1 all-regime positive skew short into swing with broader sample power",
        family="f1_call_mania_short",
        horizon_band="swing",
        sources=opt_d1_intra,
        short_expr=(
            "opt_iv_skew >= min_skew and opt_otm10_call_share >= min_c_sh "
            "and opt_iv_otm10_cv_ratio >= min_cvr and d1_ret_3d >= min_r3 "
            "and intra_orb15_break <= -1 and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_skew": 0.8, "min_c_sh": 0.68, "min_cvr": 1.6, "min_r3": 0.02, "max_min": 160},
    )
    add(
        signal_id="w2_f1_skew_call_orb_in",
        name="Positive IV Skew + OTM10 Call Mania + ORB15 Down (Intraday Short)",
        description="All-regime positive call-skew mania short scoped to intraday (60m..180m + TP2 edge)",
        family="f1_call_mania_short",
        horizon_band="intraday",
        sources=opt_d1_intra,
        short_expr=(
            "opt_iv_skew >= min_skew and opt_otm10_call_share >= min_c_sh "
            "and d1_dist_ma20 >= min_ma20 and intra_orb15_break <= -1 "
            "and intra_vwap_dev < 0 and intra_rel_hsi < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_skew": 0.8, "min_c_sh": 0.68, "min_ma20": 0.03, "max_min": 140},
    )
    add(
        signal_id="w2_f1_iv15_call_gapfade_sw",
        name="IV-OTM15 Call Surge + MA20 Stretch + Gap Fade (Swing Short)",
        description="Combines Wave 1 IV-OTM15 call surge with bull-safe gap-up fade filter",
        family="f1_call_mania_short",
        horizon_band="swing",
        sources=opt_d1_intra,
        short_expr=(
            "opt_iv_otm15_vol_ratio >= min_vr and opt_iv_otm15_call_share >= min_c_sh "
            "and d1_dist_ma20 >= min_ma20 and intra_gap_pct > 0 and intra_ret_open <= -min_fade "
            "and intra_vwap_dev < 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_vr": 2.5, "min_c_sh": 0.70, "min_ma20": 0.04, "min_fade": 0.004, "max_min": 160},
    )

    # --- Family 2: Pure Monthly 1DTE Morning Pulse (5) ---
    add(
        signal_id="w2_f2_mon1dte_strict_orb15_in",
        name="Strict Monthly 1DTE + ORB15 + MA20 Trend (Intraday Long)",
        description="Pure monthly expiry day (excludes weeklies) scoped to true intraday 15m..close band (6 monthly dates)",
        family="f2_monthly_1dte_pulse",
        horizon_band="intraday",
        sources=opt_d1_intra,
        long_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_call_share >= min_cs "
            "and d1_dist_ma20 >= min_ma20 and intra_orb15_break >= 1 "
            "and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_cs": 0.55, "min_ma20": -0.02, "max_min": 140},
    )
    add(
        signal_id="w2_f2_mon_win_orb15_ma20_in",
        name="Monthly 1DTE Window (0-1d) + ORB15 + MA20 (Intraday Long)",
        description="Monthly expiry & T+1 unpinning (12 active days >= 8, excludes weeklies) with winning ORB15 + MA20 recipe",
        family="f2_monthly_1dte_pulse",
        horizon_band="intraday",
        sources=opt_d1_intra,
        long_expr=(
            "opt_days_since_mon_1dte <= 1 and opt_is_weekly_only_1dte < 1 "
            "and opt_call_share >= min_cs and d1_dist_ma20 >= min_ma20 "
            "and intra_orb15_break >= 1 and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_cs": 0.55, "min_ma20": -0.02, "max_min": 120},
    )
    add(
        signal_id="w2_f2_mon_win_orb15_rel_in",
        name="Monthly 1DTE Window (0-1d) + ORB15 + Rel Strength (Intraday Long)",
        description="Monthly expiry & T+1 unpinning with morning ORB15 breakout + positive relative strength vs HSI",
        family="f2_monthly_1dte_pulse",
        horizon_band="intraday",
        sources=opt_d1_intra,
        long_expr=(
            "opt_days_since_mon_1dte <= 1 and opt_is_weekly_only_1dte < 1 "
            "and opt_call_share >= min_cs and intra_orb15_break >= 1 "
            "and intra_vwap_dev >= min_vdev and intra_rel_hsi >= min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_cs": 0.55, "min_vdev": 0.003, "min_rel": 0.005, "max_min": 120},
    )
    add(
        signal_id="w2_f2_mon_win2d_orb15_in",
        name="Monthly Expiry Window (0-2d) + ORB15 + Vol Surge (Intraday Long)",
        description="Monthly expiry through T+2 unpinning (18 active days, excludes weeklies) with ORB15 + volume surge",
        family="f2_monthly_1dte_pulse",
        horizon_band="intraday",
        sources=opt_d1_intra,
        long_expr=(
            "opt_days_since_mon_1dte <= 2 and opt_is_weekly_only_1dte < 1 "
            "and opt_call_share >= min_cs and d1_dist_ma20 >= min_ma20 "
            "and intra_orb15_break >= 1 and intra_vwap_dev >= min_vdev "
            "and intra_vol_ratio_5m >= min_vr5 and intra_min_of_day <= max_min"
        ),
        params={"min_cs": 0.58, "min_ma20": -0.02, "min_vdev": 0.003, "min_vr5": 1.3, "max_min": 120},
    )
    add(
        signal_id="w2_f2_mon_win_hsi_vwap_sh",
        name="Monthly 1DTE Window (0-1d) + Vol + Rel Strength (Short Long)",
        description="Monthly expiry & T+1 unpinning with elevated option volume and morning relative strength (60m..3d)",
        family="f2_monthly_1dte_pulse",
        horizon_band="short",
        sources=opt_d1_intra,
        long_expr=(
            "opt_days_since_mon_1dte <= 1 and opt_is_weekly_only_1dte < 1 "
            "and opt_tot_vol_ratio >= min_tvr and intra_rel_hsi >= min_rel "
            "and intra_vwap_dev >= min_vdev and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_tvr": 1.2, "min_rel": 0.008, "min_vdev": 0.003, "max_min": 120},
    )

    # --- Family 3: Panic Deep-OTM Put Reversal (4) ---
    add(
        signal_id="w2_f3_panic_put_m15_sweep_sh",
        name="Panic Put + Drawdown + M15 Sweep Low Reclaim (Short Long)",
        description="Re-banded Wave 1 M15 sweep low put-panic reversal into short (1d..3d) with drawdown confirmation",
        family="f3_panic_put_reversal",
        horizon_band="short",
        sources=opt_d1_intra,
        long_expr=(
            "opt_otm5_put_share >= min_psh and d1_ret_3d <= -min_drop "
            "and d1_drawdown_20d <= -min_dd and m15_closed >= 1 and m15_sweep_low >= 1 "
            "and intra_vwap_dev > -max_vdev and intra_min_of_day <= max_min"
        ),
        params={"min_psh": 0.62, "min_drop": 0.03, "min_dd": 0.08, "max_vdev": 0.005, "max_min": 240},
    )
    add(
        signal_id="w2_f3_panic_put_m15_sweep_sw",
        name="Panic Put + Drawdown + M15 Sweep Low Reclaim (Swing Long)",
        description="Oversold put-panic stock prints 15m lower liquidity sweep for multi-day swing bounce",
        family="f3_panic_put_reversal",
        horizon_band="swing",
        sources=opt_d1_intra,
        long_expr=(
            "opt_otm5_put_share >= min_psh and d1_ret_3d <= -min_drop "
            "and d1_drawdown_20d <= -min_dd and m15_closed >= 1 and m15_sweep_low >= 1 "
            "and intra_vwap_dev > -max_vdev and intra_min_of_day <= max_min"
        ),
        params={"min_psh": 0.62, "min_drop": 0.03, "min_dd": 0.08, "max_vdev": 0.005, "max_min": 240},
    )
    add(
        signal_id="w2_f3_panic_put_gap_reclaim_sw",
        name="Panic Put + Deep Drawdown + Gap-Down Reclaim (Swing Long)",
        description="Re-banded Wave 1 gap-bounce put panic (+131..+163bp at 7d..10d) with broader sample size",
        family="f3_panic_put_reversal",
        horizon_band="swing",
        sources=opt_d1_intra,
        long_expr=(
            "opt_put_share >= min_psh and d1_drawdown_20d <= -min_dd and d1_ret_3d <= -min_drop "
            "and intra_gap_pct <= -min_gap and intra_ret_open >= min_rec "
            "and intra_vwap_dev > 0 and intra_min_of_day >= 10 and intra_min_of_day <= max_min"
        ),
        params={"min_psh": 0.58, "min_dd": 0.10, "min_drop": 0.025, "min_gap": 0.004, "min_rec": 0.005, "max_min": 180},
    )
    add(
        signal_id="w2_f3_panic_put_uptrend_pb_sw",
        name="Uptrend Pullback + Hedging Put Skew + VWAP Reclaim (Swing Long)",
        description="Institutional put-buying fear during a 3d pullback in an intact MA60 uptrend, confirmed by VWAP reclaim",
        family="f3_panic_put_reversal",
        horizon_band="swing",
        sources=opt_d1_intra,
        long_expr=(
            "d1_dist_ma60 >= min_ma60 and d1_ret_3d <= -min_drop "
            "and opt_otm5_put_share >= min_psh and intra_vwap_reclaim >= 1 "
            "and intra_rel_hsi > 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_ma60": 0.04, "min_drop": 0.025, "min_psh": 0.58, "max_min": 220},
    )

    # --- Family 4: Institutional OI Delta & Turnover Divergence (5) ---
    add(
        signal_id="w2_f4_call_liq_overheat_in",
        name="Call OI Liquidation Divergence After Rally (Intraday Short)",
        description="Re-banded Wave 1 hidden intraday star (+45..50bp 45m..close, TP2=+40.9bp) into intraday band",
        family="f4_oi_delta_turnover",
        horizon_band="intraday",
        sources=opt_d1_intra,
        short_expr=(
            "opt_cv_oi_ratio >= min_cvoi and opt_oi_call_chg_ratio <= -min_liq "
            "and d1_ret_5d >= min_r5 and intra_vwap_dev < 0 "
            "and intra_ret_open <= -min_fade and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_cvoi": 0.06, "min_liq": 0.02, "min_r5": 0.03, "min_fade": 0.004, "max_min": 240},
    )
    add(
        signal_id="w2_f4_call_liq_overheat_sh",
        name="Call OI Liquidation + Rel Weakness (Short)",
        description="High call turnover with dropping call OI + relative weakness vs HSI for 60m..1d short",
        family="f4_oi_delta_turnover",
        horizon_band="short",
        sources=opt_d1_intra,
        short_expr=(
            "opt_cv_oi_ratio >= min_cvoi and opt_oi_call_chg_ratio <= -min_liq "
            "and d1_ret_5d >= min_r5 and intra_vwap_dev < 0 and intra_rel_hsi < 0 "
            "and intra_ret_open <= -min_fade and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_cvoi": 0.055, "min_liq": 0.02, "min_r5": 0.03, "min_fade": 0.004, "max_min": 220},
    )
    add(
        signal_id="w2_f4_call_liq_ma20_orb_in",
        name="Call OI Liquidation + MA20 Stretch + ORB15 Down (Intraday Short)",
        description="Stretched stock with call OI liquidation breaks morning ORB15 low below VWAP",
        family="f4_oi_delta_turnover",
        horizon_band="intraday",
        sources=opt_d1_intra,
        short_expr=(
            "opt_cv_oi_ratio >= min_cvoi and opt_oi_call_chg_ratio <= -min_liq "
            "and d1_dist_ma20 >= min_ma20 and intra_orb15_break <= -1 "
            "and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_cvoi": 0.05, "min_liq": 0.02, "min_ma20": 0.03, "max_min": 180},
    )
    add(
        signal_id="w2_f4_call_liq_deep_otm_sw",
        name="Call OI Liquidation + Deep OTM + Rel Weakness (Swing Short)",
        description="Call OI exit combined with elevated deep OTM share and relative weakness for swing fade",
        family="f4_oi_delta_turnover",
        horizon_band="swing",
        sources=opt_d1_intra,
        short_expr=(
            "opt_cv_oi_ratio >= min_cvoi and opt_oi_call_chg_ratio <= -min_liq "
            "and opt_deep_otm_share >= min_deep and d1_dist_ma20 >= min_ma20 "
            "and intra_vwap_dev < 0 and intra_rel_hsi < 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_cvoi": 0.05, "min_liq": 0.02, "min_deep": 0.25, "min_ma20": 0.03, "max_min": 240},
    )
    add(
        signal_id="w2_f4_fresh_call_uptrend_pb_sw",
        name="Fresh OTM5 Call OI Build on Uptrend Pullback (Swing Long)",
        description="Institutional fresh OTM5 call opening during a pullback in MA60 uptrend, confirmed by VWAP reclaim",
        family="f4_oi_delta_turnover",
        horizon_band="swing",
        sources=opt_d1_intra,
        long_expr=(
            "opt_otm5_fresh_open_call >= min_fo and opt_otm5_oi_chg_diff >= min_oid "
            "and d1_dist_ma60 >= min_ma60 and d1_ret_3d <= -min_drop "
            "and intra_vwap_reclaim >= 1 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_fo": 0.45, "min_oid": 0.25, "min_ma60": 0.04, "min_drop": 0.02, "max_min": 220},
    )

    # --- Family 5: Unpinning + Flow / Vol Resonance (4) ---
    add(
        signal_id="w2_f5_iv_rich_overheat_orb_sw",
        name="Rich IV-HV + High IV Rank + Main Outflow + ORB15 Dn (Swing Short)",
        description="Re-banded Wave 1 all-regime gem (+95..157bp ABS, +99..184bp EXC in 5d..10d) into true swing band",
        family="f5_unpin_flow_vol",
        horizon_band="swing",
        sources=flow_vol_d1_intra,
        short_expr=(
            "vol_iv_hv_diff >= min_ivhv and vol_iv_rank_20d >= min_ivr "
            "and d1_ret_5d >= min_r5 and flow_divergence < 0 "
            "and intra_orb15_break <= -1 and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_ivhv": 5.0, "min_ivr": 0.70, "min_r5": 0.03, "max_min": 180},
    )
    add(
        signal_id="w2_f5_iv_rich_flow_fade_sw",
        name="Rich IV-HV + Strong Main Outflow + MA20 Stretch Fade (Swing Short)",
        description="Expensive IV + institutional outflow divergence on stretched stock failing below open & VWAP",
        family="f5_unpin_flow_vol",
        horizon_band="swing",
        sources=flow_vol_d1_intra,
        short_expr=(
            "vol_iv_hv_diff >= min_ivhv and vol_iv_rank_20d >= min_ivr "
            "and flow_divergence <= -min_fdiv and d1_dist_ma20 >= min_ma20 "
            "and intra_ret_open <= -min_fade and intra_vwap_dev < 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_ivhv": 4.0, "min_ivr": 0.65, "min_fdiv": 0.04, "min_ma20": 0.04, "min_fade": 0.004, "max_min": 210},
    )
    add(
        signal_id="w2_f5_iv_rich_overheat_rel_sh",
        name="Rich IV-HV + Main Outflow + ORB15 Dn + Rel Weak (Short)",
        description="Upgrade of Wave 1 all-regime short (EXC CS=1.00) with relative weakness vs HSI",
        family="f5_unpin_flow_vol",
        horizon_band="short",
        sources=flow_vol_d1_intra,
        short_expr=(
            "vol_iv_hv_diff >= min_ivhv and vol_iv_rank_20d >= min_ivr "
            "and d1_ret_5d >= min_r5 and flow_divergence < 0 "
            "and intra_orb15_break <= -1 and intra_vwap_dev < 0 and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_ivhv": 4.5, "min_ivr": 0.65, "min_r5": 0.03, "min_rel": 0.005, "max_min": 180},
    )
    add(
        signal_id="w2_f5_flow_accum_uptrend_pb_sw",
        name="Main Flow Accumulation on Uptrend Pullback (Swing Long, All Stocks)",
        description="Institutional main inflow during 3d pullback in MA60 uptrend confirmed by VWAP reclaim",
        family="f5_unpin_flow_vol",
        horizon_band="swing",
        sources=flow_d1_intra,
        long_expr=(
            "flow_main_ratio >= min_mr and flow_divergence >= min_fdiv "
            "and d1_dist_ma60 >= min_ma60 and d1_ret_3d <= -min_drop "
            "and intra_vwap_reclaim >= 1 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_mr": 0.04, "min_fdiv": 0.04, "min_ma60": 0.04, "min_drop": 0.025, "max_min": 220},
    )

    # --- Family 6: Zero-Option Daily x Intraday Resonance (6) ---
    add(
        signal_id="w2_f6_pullback_uptrend_vwap_sw",
        name="Uptrend Pullback + VWAP Reclaim + Rel Strength (Swing Long)",
        description="Re-banded Wave 1 superstar (+380..+535bp ABS / +320..+485bp EXC, n=443, all stocks) into true swing band",
        family="f6_daily_intraday_no_opt",
        horizon_band="swing",
        sources=d1_intra,
        long_expr=(
            "d1_dist_ma60 >= min_ma60 and d1_ret_3d <= -min_r3 "
            "and intra_vwap_reclaim >= 1 and intra_rel_hsi >= min_irel "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_ma60": 0.05, "min_r3": 0.03, "min_irel": 0.005, "max_min": 210},
    )
    add(
        signal_id="w2_f6_pullback_uptrend_orb_sw",
        name="Uptrend Pullback + ORB15 Breakout + Rel Strength (Swing Long)",
        description="Independent ORB15 breakout entry on MA60 uptrend 3d pullback (zero option gate, all stocks)",
        family="f6_daily_intraday_no_opt",
        horizon_band="swing",
        sources=d1_intra,
        long_expr=(
            "d1_dist_ma60 >= min_ma60 and d1_ret_3d <= -min_r3 "
            "and intra_orb15_break >= 1 and intra_vwap_dev > 0 "
            "and intra_rel_hsi >= min_irel and intra_min_of_day <= max_min"
        ),
        params={"min_ma60": 0.05, "min_r3": 0.03, "min_irel": 0.005, "max_min": 180},
    )
    add(
        signal_id="w2_f6_trend_leader_orb15_sw",
        name="Daily Trend Leader + Rel Strength + ORB15 Vol Break (Swing Long)",
        description="Re-banded Wave 1 giant (+208..+329bp ABS, +175..+280bp EXC) with tighter leadership filter",
        family="f6_daily_intraday_no_opt",
        horizon_band="swing",
        sources=d1_intra,
        long_expr=(
            "d1_dist_ma20 >= min_ma20 and d1_rel_hsi_5d >= min_drel "
            "and intra_orb15_break >= 1 and intra_vol_ratio_5m >= min_vr5 "
            "and intra_rel_hsi >= min_irel and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_ma20": 0.04, "min_drel": 0.04, "min_vr5": 1.5, "min_irel": 0.01, "max_min": 140},
    )
    add(
        signal_id="w2_f6_oversold_gap_reclaim_rel_sw",
        name="Daily Oversold + Gap-Down Reclaim + Rel Strength (Swing Long)",
        description="Upgrade of Wave 1 all-regime oversold bounce (CS=1.00) with relative strength vs HSI",
        family="f6_daily_intraday_no_opt",
        horizon_band="swing",
        sources=d1_intra,
        long_expr=(
            "d1_drawdown_20d <= -min_dd and d1_ret_3d <= -min_r3 "
            "and intra_gap_pct <= -min_gap and intra_ret_open >= min_rec "
            "and intra_vwap_dev > 0 and intra_rel_hsi >= min_irel "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_dd": 0.12, "min_r3": 0.04, "min_gap": 0.005, "min_rec": 0.008, "min_irel": 0.005, "max_min": 210},
    )
    add(
        signal_id="w2_f6_oversold_pm_accel_vwap_in",
        name="Oversold + PM AM-High Break + VWAP Above (Intraday Long)",
        description="Upgrade of Wave 1 G1 intraday winner adding VWAP cushion and <=240 cutoff for clean 90m..close fill",
        family="f6_daily_intraday_no_opt",
        horizon_band="intraday",
        sources=d1_intra,
        long_expr=(
            "d1_drawdown_20d <= -min_dd and intra_am_high_break >= 1 "
            "and intra_pm_vol_accel >= min_pva and intra_rel_hsi >= min_irel "
            "and intra_vwap_dev >= min_vdev and intra_min_of_day <= max_min"
        ),
        params={"min_dd": 0.12, "min_pva": 1.4, "min_irel": 0.008, "min_vdev": 0.003, "max_min": 240},
    )
    add(
        signal_id="w2_f6_oversold_pm_accel_dd_in",
        name="Deep Oversold + 3d Drop + PM AM-High Vol Surge (Intraday Long)",
        description="Higher-conviction intraday PM breakout on deeply oversold stocks with 3d pullback",
        family="f6_daily_intraday_no_opt",
        horizon_band="intraday",
        sources=d1_intra,
        long_expr=(
            "d1_drawdown_20d <= -min_dd and d1_ret_3d <= -min_r3 "
            "and intra_am_high_break >= 1 and intra_pm_vol_accel >= min_pva "
            "and intra_rel_hsi >= min_irel and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_dd": 0.14, "min_r3": 0.02, "min_pva": 1.5, "min_irel": 0.01, "max_min": 240},
    )

    return specs


def wave3_hypotheses() -> list[SignalSpec]:
    """12 surgical Wave 3 slot-fillers targeting Family 5, Monthly 1DTE (d>=12), Family 4 intraday, and short-band slots."""
    specs: list[SignalSpec] = []

    def add(**kwargs: Any) -> None:
        specs.append(make_spec(wave=3, **kwargs))

    opt_d1_intra = ("hkex_options", "daily_bars", "intraday_bars")
    flow_vol_d1_intra = ("opend_flow", "opend_vol", "daily_bars", "intraday_bars")
    d1_intra = ("daily_bars", "intraday_bars")

    # --- Family 5: Rich IV-HV + Main Outflow (Swing & Short) [4] ---
    add(
        signal_id="w3_f5_iv_rich_flow_fade_v2_sw",
        name="Rich IV-HV (>=5) + Main Outflow + 5d Overheat Fade (Swing Short)",
        description="Tighter IV-HV spread & 5d rally confirmation on Wave 2 EXC-star (PF=1.98, CS=0.99)",
        family="f5_unpin_flow_vol",
        horizon_band="swing",
        sources=flow_vol_d1_intra,
        short_expr=(
            "vol_iv_hv_diff >= min_ivhv and vol_iv_rank_20d >= min_ivr "
            "and flow_divergence <= -min_fdiv and d1_ret_5d >= min_r5 and d1_dist_ma20 >= min_ma20 "
            "and intra_ret_open <= -min_fade and intra_vwap_dev < 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_ivhv": 5.0, "min_ivr": 0.65, "min_fdiv": 0.04, "min_r5": 0.03, "min_ma20": 0.03, "min_fade": 0.004, "max_min": 210},
    )
    add(
        signal_id="w3_f5_iv_rich_flow_gapfade_sw",
        name="Rich IV-HV + Main Outflow + Gap-Up Fade (Swing Short)",
        description="Expensive IV + institutional outflow divergence with next-day gap-up failure",
        family="f5_unpin_flow_vol",
        horizon_band="swing",
        sources=flow_vol_d1_intra,
        short_expr=(
            "vol_iv_hv_diff >= min_ivhv and vol_iv_rank_20d >= min_ivr "
            "and flow_divergence <= -min_fdiv and d1_dist_ma20 >= min_ma20 "
            "and intra_gap_pct > 0 and intra_ret_open <= -min_fade and intra_vwap_dev < 0 "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_ivhv": 4.0, "min_ivr": 0.65, "min_fdiv": 0.04, "min_ma20": 0.03, "min_fade": 0.004, "max_min": 210},
    )
    add(
        signal_id="w3_f5_iv_rich_flow_short_sh",
        name="Rich IV-HV + Main Outflow + ORB15 Dn (Short)",
        description="All-regime positive short-band (2d..3d) IV-rich + main-outflow ORB15 breakdown",
        family="f5_unpin_flow_vol",
        horizon_band="short",
        sources=flow_vol_d1_intra,
        short_expr=(
            "vol_iv_hv_diff >= min_ivhv and vol_iv_rank_20d >= min_ivr "
            "and flow_divergence <= -min_fdiv and d1_dist_ma20 >= min_ma20 "
            "and intra_orb15_break <= -1 and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_ivhv": 5.0, "min_ivr": 0.70, "min_fdiv": 0.04, "min_ma20": 0.03, "max_min": 180},
    )
    add(
        signal_id="w3_f5_iv_spike_flow_out_sh",
        name="IV Jump + Rich IV-HV + Main Outflow Fade (Short)",
        description="Fresh T-1 IV jump into rich IV-HV regime with main outflow fails intraday (60m..3d)",
        family="f5_unpin_flow_vol",
        horizon_band="short",
        sources=flow_vol_d1_intra,
        short_expr=(
            "vol_iv_hv_diff >= min_ivhv and vol_iv_chg_1d >= min_ivc "
            "and flow_divergence <= -min_fdiv and d1_ret_5d >= min_r5 "
            "and intra_ret_open <= -min_fade and intra_vwap_dev < 0 and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_ivhv": 4.5, "min_ivc": 0.5, "min_fdiv": 0.05, "min_r5": 0.03, "min_fade": 0.004, "max_min": 210},
    )

    # --- Family 2: Monthly 1DTE + T+1 Unpinning (12 active days >= 8, zero weeklies) [3] ---
    add(
        signal_id="w3_f2_mon_1dte_prev1_orb15_in",
        name="Monthly 1DTE + T+1 Call-Dominant Unpin ORB15 (Intraday Long)",
        description="Exact monthly 1DTE call share on expiry day + T+1 post-1DTE call-dominant unpinning (12 days, no weeklies)",
        family="f2_monthly_1dte_pulse",
        horizon_band="intraday",
        sources=opt_d1_intra,
        long_expr=(
            "((opt_has_1dte_monthly >= 1 and opt_dte1_mon_call_share >= min_cs) "
            "or (opt_was_1dte_mon_prev1 >= 1 and opt_prev_dte1_mon_iv10_call_share >= min_cs)) "
            "and opt_is_weekly_only_1dte < 1 and d1_dist_ma20 >= min_ma20 "
            "and intra_orb15_break >= 1 and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_cs": 0.55, "min_ma20": -0.02, "max_min": 130},
    )
    add(
        signal_id="w3_f2_mon_win_orb15_vol_in",
        name="Monthly 1DTE Window (0-1d) + ORB15 + Vol + MA20 (Intraday Long)",
        description="Monthly expiry & T+1 unpinning with call skew, MA20 support, ORB15 & 5m volume surge",
        family="f2_monthly_1dte_pulse",
        horizon_band="intraday",
        sources=opt_d1_intra,
        long_expr=(
            "opt_days_since_mon_1dte <= 1 and opt_is_weekly_only_1dte < 1 "
            "and opt_call_share >= min_cs and d1_dist_ma20 >= min_ma20 "
            "and intra_orb15_break >= 1 and intra_vwap_dev >= min_vdev "
            "and intra_vol_ratio_5m >= min_vr5 and intra_min_of_day <= max_min"
        ),
        params={"min_cs": 0.58, "min_ma20": -0.02, "min_vdev": 0.002, "min_vr5": 1.2, "max_min": 120},
    )
    add(
        signal_id="w3_f2_mon_win_orb15_sh",
        name="Monthly 1DTE Window (0-1d) + ORB15 + MA20 (Short Long)",
        description="Monthly expiry & T+1 unpinning evaluated across 120m..1d short band (12 active days)",
        family="f2_monthly_1dte_pulse",
        horizon_band="short",
        sources=opt_d1_intra,
        long_expr=(
            "opt_days_since_mon_1dte <= 1 and opt_is_weekly_only_1dte < 1 "
            "and opt_call_share >= min_cs and d1_dist_ma20 >= min_ma20 "
            "and intra_orb15_break >= 1 and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_cs": 0.58, "min_ma20": -0.02, "max_min": 120},
    )

    # --- Family 4: Call OI Liquidation Intraday Short [2] ---
    add(
        signal_id="w3_f4_call_liq_rel_in",
        name="Call OI Liquidation + Rel Weakness vs HSI (Intraday Short)",
        description="High call turnover with net call OI drop + relative weakness for dual-board intraday short",
        family="f4_oi_delta_turnover",
        horizon_band="intraday",
        sources=opt_d1_intra,
        short_expr=(
            "opt_cv_oi_ratio >= min_cvoi and opt_oi_call_chg_ratio <= -min_liq "
            "and d1_ret_5d >= min_r5 and intra_vwap_dev < 0 and intra_rel_hsi <= -min_rel "
            "and intra_ret_open <= -min_fade and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_cvoi": 0.055, "min_liq": 0.02, "min_r5": 0.025, "min_rel": 0.005, "min_fade": 0.004, "max_min": 220},
    )
    add(
        signal_id="w3_f4_call_liq_strict_in",
        name="Heavy Call OI Unwind + Overheat Fade (Intraday Short)",
        description="Stronger call OI unwind (>=3%) + high call turnover/OI fails intraday",
        family="f4_oi_delta_turnover",
        horizon_band="intraday",
        sources=opt_d1_intra,
        short_expr=(
            "opt_cv_oi_ratio >= min_cvoi and opt_oi_call_chg_ratio <= -min_liq "
            "and d1_ret_5d >= min_r5 and intra_vwap_dev < 0 "
            "and intra_ret_open <= -min_fade and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_cvoi": 0.07, "min_liq": 0.03, "min_r5": 0.02, "min_fade": 0.004, "max_min": 210},
    )

    # --- Short-Band (60m..3d) Long Slot-Fillers [3] ---
    add(
        signal_id="w3_f6_oversold_pm_accel_sh",
        name="Deep Oversold + PM AM-High Vol Surge (Short Long, All Stocks)",
        description="Deep oversold PM AM-high breakout evaluated in 60m..3d short band (zero option gate)",
        family="f6_daily_intraday_no_opt",
        horizon_band="short",
        sources=d1_intra,
        long_expr=(
            "d1_drawdown_20d <= -min_dd and d1_ret_3d <= -min_r3 "
            "and intra_am_high_break >= 1 and intra_pm_vol_accel >= min_pva "
            "and intra_rel_hsi >= min_irel and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_dd": 0.13, "min_r3": 0.02, "min_pva": 1.4, "min_irel": 0.008, "max_min": 240},
    )
    add(
        signal_id="w3_f6_pullback_uptrend_vwap_tight_sh",
        name="Strong Uptrend Deeper Pullback + VWAP Reclaim (Short Long, All Stocks)",
        description="Higher-conviction MA60 uptrend pullback targeting 1d..3d short-band rebound",
        family="f6_daily_intraday_no_opt",
        horizon_band="short",
        sources=d1_intra,
        long_expr=(
            "d1_dist_ma60 >= min_ma60 and d1_ret_3d <= -min_r3 "
            "and intra_vwap_reclaim >= 1 and intra_rel_hsi >= min_irel "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_ma60": 0.06, "min_r3": 0.04, "min_irel": 0.008, "max_min": 210},
    )
    add(
        signal_id="w3_f3_panic_put_m15_rel_sh",
        name="Panic Put + Drawdown + M15 Sweep Low + Rel Strength (Short Long)",
        description="Upgrade of Wave 2 put-panic M15 sweep with positive relative strength vs HSI",
        family="f3_panic_put_reversal",
        horizon_band="short",
        sources=opt_d1_intra,
        long_expr=(
            "opt_otm5_put_share >= min_psh and d1_ret_3d <= -min_drop "
            "and d1_drawdown_20d <= -min_dd and m15_closed >= 1 and m15_sweep_low >= 1 "
            "and intra_rel_hsi >= min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_psh": 0.62, "min_drop": 0.03, "min_dd": 0.08, "min_rel": 0.005, "max_min": 240},
    )

    return specs


WAVE_BUILDERS = {
    1: wave1_hypotheses,
    2: wave2_hypotheses,
    3: wave3_hypotheses,
}


# ---------------------------------------------------------------------------
# Parallel Fork Worker Pool & Honest Cumulative Ledger Writer
# ---------------------------------------------------------------------------

_MINE_CTX: dict[str, Any] | None = None


def _eval_one_spec_worker(task: tuple[int, SignalSpec, int, int]) -> dict[str, Any]:
    assert _MINE_CTX is not None
    idx, spec, n_perm, n_eff = task
    universe: VerifyUniverse = _MINE_CTX["universe"]
    mfe_tables: IntradayMfeTables = _MINE_CTX["mfe_tables"]
    seed = 1000 + idx * 17

    res = verify_signal(
        spec,
        universe,
        n_perm=n_perm,
        ledger_path=None,
        trial_count_override=n_eff,
        seed=seed,
    )
    mfe = compute_candidate_mfe_stats(spec, universe, mfe_tables)
    trades = extract_trades(spec, universe)
    trigger_keys = [
        [trades.symbols[i], trades.dates[i], int(trades.directions[i])]
        for i in range(trades.filled_count)
    ]

    res["family"] = str(spec.metadata.get("family", "unknown"))
    res["wave"] = int(spec.metadata.get("wave", 0))
    res["direction"] = spec_direction(spec)
    res["mfe_stats"] = mfe
    res["trigger_keys"] = trigger_keys
    return res


def read_ledger_trial_keys(ledger_path: Path | None) -> set[tuple[str, str]]:
    if ledger_path is None or not ledger_path.is_file():
        return set()
    seen: set[tuple[str, str]] = set()
    for ln in ledger_path.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        try:
            rec = json.loads(ln)
            if rec.get("expr_hash"):
                seen.add((str(rec["expr_hash"]), str(rec.get("horizon_band", "all"))))
        except json.JSONDecodeError:
            continue
    return seen


def append_wave_to_ledger(
    ledger_path: Path | None,
    results: Sequence[Mapping[str, Any]],
) -> int:
    """Single-threaded deterministic append of every evaluated hypothesis to trial_ledger_v2.jsonl."""
    if ledger_path is None:
        return len({(r["expr_hash"], r["horizon_band"]) for r in results})
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    seen = read_ledger_trial_keys(ledger_path)
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with ledger_path.open("a", encoding="utf-8") as f:
        for r in results:
            eh = str(r["expr_hash"])
            hb = str(r["horizon_band"])
            seen.add((eh, hb))
            entry = {
                "ts_utc": ts,
                "signal_id": r["signal_id"],
                "expr_hash": eh,
                "sources": list(r["sources"]),
                "horizon_band": hb,
                "split": r["split"],
                "n_trades": int(r["absolute"]["n_trades"]),
                "abs_grade": int(r["absolute"]["grade"]),
                "abs_p_raw": float(r["absolute"]["p_raw"]),
                "exc_grade": int(r["excess"]["grade"]),
                "exc_p_raw": float(r["excess"]["p_raw"]),
            }
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return len(seen)


def run_wave(
    specs: Sequence[SignalSpec],
    universe: VerifyUniverse,
    mfe_tables: IntradayMfeTables,
    *,
    n_perm: int = DEFAULT_N_PERM,
    ledger_path: Path | None = DEFAULT_LEDGER_PATH,
    workers: int = 8,
) -> dict[str, Any]:
    """Evaluate a wave of SignalSpecs in parallel and honestly record all unique trials in ledger."""
    # Deduplicate within the wave by (expr_hash, horizon_band)
    dedup_specs: list[SignalSpec] = []
    seen_wave: set[tuple[str, str]] = set()
    for sp in specs:
        validate_signal_spec(sp)
        key = (sp.expr_hash(), resolve_horizon_band(sp))
        if key not in seen_wave:
            seen_wave.add(key)
            dedup_specs.append(sp)

    prior_keys = read_ledger_trial_keys(ledger_path)
    total_unique_after = len(prior_keys | seen_wave)
    n_eff = max(1, total_unique_after)

    tasks = [(i, sp, n_perm, n_eff) for i, sp in enumerate(dedup_specs)]
    t0 = time.time()

    global _MINE_CTX
    _MINE_CTX = {"universe": universe, "mfe_tables": mfe_tables}
    try:
        if workers > 1 and len(tasks) > 1 and "fork" in mp.get_all_start_methods():
            ctx = mp.get_context("fork")
            with ctx.Pool(processes=min(workers, len(tasks))) as pool:
                results = pool.map(_eval_one_spec_worker, tasks, chunksize=1)
        else:
            results = [_eval_one_spec_worker(t) for t in tasks]
    finally:
        _MINE_CTX = None

    elapsed = round(time.time() - t0, 2)
    final_unique = append_wave_to_ledger(ledger_path, results)

    # Compute wave BH-FDR q-values across both boards using total cumulative unique hypotheses
    abs_ps = [float(r["absolute"]["p_raw"]) for r in results]
    exc_ps = [float(r["excess"]["p_raw"]) for r in results]
    abs_qs = compute_bh_qvalues(abs_ps, total_m=final_unique)
    exc_qs = compute_bh_qvalues(exc_ps, total_m=final_unique)
    for r, qa, qe in zip(results, abs_qs, exc_qs):
        r["absolute"]["bh_q"] = round(qa, 5)
        r["excess"]["bh_q"] = round(qe, 5)

    return {
        "n_evaluated": len(results),
        "n_unique_cumulative": final_unique,
        "n_perm": n_perm,
        "elapsed_sec": elapsed,
        "results": results,
    }


# ---------------------------------------------------------------------------
# Freezing & Schema Verification
# ---------------------------------------------------------------------------


def build_frozen_candidate_entry(
    result: Mapping[str, Any],
    *,
    final_total_trials: int,
) -> dict[str, Any]:
    """Transform one mining result into a canonical frozen_candidates_v2.json candidate entry."""
    abs_b = result["absolute"]
    exc_b = result["excess"]
    spec_dict = dict(result["spec"])
    # Ensure expr_hash is present in spec dict
    if "expr_hash" not in spec_dict:
        spec_dict["expr_hash"] = result["expr_hash"]

    abs_p_adj_final = round(sidak_adjust(abs_b["p_raw"], final_total_trials), 5)
    exc_p_adj_final = round(sidak_adjust(exc_b["p_raw"], final_total_trials), 5)

    def _board_summary(b: Mapping[str, Any], p_adj_final: float) -> dict[str, Any]:
        reasons_final = [r for r in b.get("fail_reasons", []) if not str(r).startswith("p_adj>")]
        if p_adj_final > 0.10:
            reasons_final.append(
                f"p_adj>0.10 ({p_adj_final:.4f}, raw={b['p_raw']:.4f}, n_eff={int(final_total_trials)})"
            )
        if b.get("plateau_window") is None:
            grade_final, rank_final = 0, 0.0
        else:
            grade_final, rank_final = _barrel_grade_and_score(
                floors_ok=(len(reasons_final) == 0),
                pf=float(b["profit_factor"]),
                cscv=float(b["cscv_pos_share"]),
                param_surv=float(b["param_survival"]),
                p_adj=float(p_adj_final),
                delay_ret=float(b["delay_retention"]),
            )
        return {
            "grade": grade_final,
            "grade_wave": b["grade"],
            "rank_score": rank_final,
            "n_triggers": b["n_triggers"],
            "n_trades": b["n_trades"],
            "active_days": b["active_days"],
            "unfillable_rate": b["unfillable_rate"],
            "delay_fill_rate": b["delay_fill_rate"],
            "plateau_window": b["plateau_window"],
            "plateau_span_idx": b["plateau_span_idx"],
            "mean_0m_bp": b["mean_0m_bp"],
            "mean_2m_bp": b["mean_2m_bp"],
            "delay_retention": b["delay_retention"],
            "profit_factor": b["profit_factor"],
            "win_rate": b["win_rate"],
            "cscv_pos_share": b["cscv_pos_share"],
            "param_survival": b["param_survival"],
            "param_neighbors": b.get("param_neighbors"),
            "p_raw": b["p_raw"],
            "p_adj_wave": b["p_adj"],
            "p_adj_final": p_adj_final,
            "bh_q": b.get("bh_q"),
            "excl_top_sym_ok": b["excl_top_sym_ok"],
            "excl_top_sym_bp": b.get("excl_top_sym_bp"),
            "excl_top_day_ok": b["excl_top_day_ok"],
            "excl_top_day_bp": b.get("excl_top_day_bp"),
            "regime_breakdown": b.get("regime_breakdown"),
            "fail_reasons": reasons_final,
        }

    abs_sum = _board_summary(abs_b, abs_p_adj_final)
    exc_sum = _board_summary(exc_b, exc_p_adj_final)
    best_board = (
        "absolute"
        if (abs_sum["grade"], abs_sum["rank_score"]) >= (exc_sum["grade"], exc_sum["rank_score"])
        else "excess"
    )
    best_sum = abs_sum if best_board == "absolute" else exc_sum

    return {
        "signal_id": result["signal_id"],
        "direction": result["direction"],
        "horizon_band": result["horizon_band"],
        "family": result["family"],
        "spec": spec_dict,
        "dev_locked_windows": {
            "absolute": {
                "plateau_window": abs_b["plateau_window"],
                "plateau_span_idx": abs_b["plateau_span_idx"],
            },
            "excess": {
                "plateau_window": exc_b["plateau_window"],
                "plateau_span_idx": exc_b["plateau_span_idx"],
            },
        },
        "dev_summary": {
            "best_board": best_board,
            "best_grade": best_sum["grade"],
            "best_rank_score": best_sum["rank_score"],
            "uses_options_pool": result["uses_options_pool"],
            "final_total_trials": int(final_total_trials),
            "absolute": abs_sum,
            "excess": exc_sum,
            "mfe_stats": result.get("mfe_stats"),
        },
    }


def build_frozen_document(
    selected_results: Sequence[Mapping[str, Any]],
    *,
    final_total_trials: int,
    max_jaccard: float = 0.50,
) -> dict[str, Any]:
    """Build schema-verified frozen_candidates_v2.json payload enforcing pairwise Jaccard < max_jaccard."""
    # Check pairwise trigger overlap
    n = len(selected_results)
    overlap_pairs: list[dict[str, Any]] = []
    for i in range(n):
        ki = [tuple(x) for x in selected_results[i].get("trigger_keys", [])]
        for j in range(i + 1, n):
            kj = [tuple(x) for x in selected_results[j].get("trigger_keys", [])]
            jac = trigger_jaccard(ki, kj)
            overlap_pairs.append({
                "a": selected_results[i]["signal_id"],
                "b": selected_results[j]["signal_id"],
                "jaccard": round(jac, 4),
            })
            if jac >= max_jaccard:
                raise ValueError(
                    f"Pairwise trigger Jaccard {jac:.4f} >= {max_jaccard} between "
                    f"{selected_results[i]['signal_id']} and {selected_results[j]['signal_id']}."
                )

    candidates = [
        build_frozen_candidate_entry(r, final_total_trials=final_total_trials)
        for r in selected_results
    ]
    doc = {
        "schema_version": FROZEN_SCHEMA_VERSION,
        "frozen_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "dev_window": {"start_date": DEV_START, "end_date": DEV_END},
        "total_unique_dev_trials": int(final_total_trials),
        "max_pairwise_jaccard": round(max((p["jaccard"] for p in overlap_pairs), default=0.0), 4),
        "pairwise_overlaps": overlap_pairs,
        "lock_sha256": compute_lock_sha256(candidates),
        "candidates": candidates,
    }
    validate_frozen_document(doc, max_jaccard=max_jaccard)
    return doc


def validate_frozen_document(doc: Mapping[str, Any], *, max_jaccard: float = 0.50) -> None:
    """Validate frozen_candidates_v2.json structure, lock_sha256, SignalSpec validity, and overlap cap."""
    if doc.get("schema_version") != FROZEN_SCHEMA_VERSION:
        raise ValueError(f"Invalid schema_version: {doc.get('schema_version')!r}")
    dw = doc.get("dev_window") or {}
    if dw.get("start_date") != DEV_START or dw.get("end_date") != DEV_END:
        raise ValueError(f"Invalid dev_window: {dw!r}")
    cands = doc.get("candidates")
    if not isinstance(cands, list) or not cands:
        raise ValueError("Frozen document must contain a non-empty candidates list.")
    expected_sha = compute_lock_sha256(cands)
    if doc.get("lock_sha256") != expected_sha:
        raise ValueError(f"lock_sha256 mismatch: got {doc.get('lock_sha256')!r}, expected {expected_sha!r}")

    seen_ids: set[str] = set()
    for c in cands:
        sid = str(c["signal_id"])
        if sid in seen_ids:
            raise ValueError(f"Duplicate frozen signal_id: {sid!r}")
        seen_ids.add(sid)
        if c.get("direction") not in ("long", "short", "both"):
            raise ValueError(f"Invalid direction for {sid}: {c.get('direction')!r}")
        if c.get("horizon_band") not in ("intraday", "short", "swing", "all"):
            raise ValueError(f"Invalid horizon_band for {sid}: {c.get('horizon_band')!r}")
        spec = SignalSpec.from_dict(c["spec"])
        if c["spec"].get("expr_hash") != spec.expr_hash():
            raise ValueError(f"expr_hash mismatch in spec for {sid}")
        dlw = c.get("dev_locked_windows") or {}
        if "absolute" not in dlw or "excess" not in dlw:
            raise ValueError(f"dev_locked_windows missing absolute/excess for {sid}")
        if dlw["absolute"].get("plateau_span_idx") is None and dlw["excess"].get("plateau_span_idx") is None:
            raise ValueError(f"Both locked windows are None for {sid}")

    for ov in doc.get("pairwise_overlaps") or []:
        if float(ov.get("jaccard", 0.0)) >= max_jaccard:
            raise ValueError(f"Overlap breach in frozen doc: {ov}")


# ---------------------------------------------------------------------------
# Summary Printer & CLI Entrypoint
# ---------------------------------------------------------------------------


def _compact_row(r: Mapping[str, Any]) -> str:
    ab = r["absolute"]
    ex = r["excess"]
    mfe = r.get("mfe_stats") or {}
    return (
        f"{r['signal_id']:38s} | {r['direction']:5s} | {r['horizon_band']:8s} | "
        f"n={ab['n_trades']:3d} d={ab['active_days']:2d} | "
        f"ABS G{ab['grade']} ({ab['plateau_window'] or '-':11s} {ab['mean_0m_bp'] if ab['mean_0m_bp'] is not None else 0:+6.1f}bp "
        f"PF={ab['profit_factor']:4.2f} CS={ab['cscv_pos_share']:.2f} PS={ab['param_survival']:.2f} p={ab['p_raw']:.4f}) | "
        f"EXC G{ex['grade']} ({ex['plateau_window'] or '-':11s} {ex['mean_0m_bp'] if ex['mean_0m_bp'] is not None else 0:+6.1f}bp "
        f"PF={ex['profit_factor']:4.2f} CS={ex['cscv_pos_share']:.2f} p={ex['p_raw']:.4f}) | "
        f"TP2={mfe.get('barrier_tp2_sl15_bp') if mfe.get('barrier_tp2_sl15_bp') is not None else 0:+5.1f}bp"
    )


FROZEN_CANDIDATE_IDS: tuple[str, ...] = (
    "w2_f6_pullback_uptrend_vwap_sw",
    "w2_f6_trend_leader_orb15_sw",
    "w2_f6_oversold_pm_accel_dd_in",
    "w2_f1_deep_call_pm_exhaust_sw",
    "w1_f1_deep_call_overheat_gapfade_sw",
    "w3_f5_iv_rich_flow_gapfade_sw",
    "w2_f2_mon1dte_strict_orb15_in",
    "w2_f5_iv_rich_overheat_rel_sh",
)


def freeze_from_wave_reports(
    wave_paths: Sequence[Path],
    *,
    selected_ids: Sequence[str] = FROZEN_CANDIDATE_IDS,
    ledger_path: Path = DEFAULT_LEDGER_PATH,
    frozen_out: Path = DEFAULT_FROZEN_PATH,
    summary_out: Path = DEFAULT_REPORTS_DIR / "dev_mining_v2.json",
    max_jaccard: float = 0.50,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Aggregate all wave results, recompute global BH-FDR/Sidak, and freeze canonical candidates."""
    all_results: list[dict[str, Any]] = []
    wave_meta: list[dict[str, Any]] = []
    audit_snapshot: dict[str, Any] | None = None

    for wp in wave_paths:
        raw = json.loads(wp.read_text(encoding="utf-8"))
        if audit_snapshot is None and raw.get("audit"):
            audit_snapshot = raw["audit"]
        wave_meta.append({
            "wave": raw.get("wave"),
            "path": wp.name,
            "n_evaluated": raw.get("n_evaluated"),
            "n_unique_cumulative": raw.get("n_unique_cumulative"),
            "n_perm": raw.get("n_perm"),
            "elapsed_sec": raw.get("elapsed_sec"),
        })
        all_results.extend(raw.get("results", []))

    ledger_trials = len(read_ledger_trial_keys(ledger_path))
    final_total_trials = max(ledger_trials, len({(r["expr_hash"], r["horizon_band"]) for r in all_results}))

    # Recompute exact global BH-FDR q-values across all cumulative unique trials
    abs_qs = compute_bh_qvalues([float(r["absolute"]["p_raw"]) for r in all_results], total_m=final_total_trials)
    exc_qs = compute_bh_qvalues([float(r["excess"]["p_raw"]) for r in all_results], total_m=final_total_trials)
    for r, qa, qe in zip(all_results, abs_qs, exc_qs):
        r["absolute"]["bh_q"] = round(qa, 5)
        r["excess"]["bh_q"] = round(qe, 5)
        r["absolute"]["p_adj_final"] = round(sidak_adjust(r["absolute"]["p_raw"], final_total_trials), 5)
        r["excess"]["p_adj_final"] = round(sidak_adjust(r["excess"]["p_raw"], final_total_trials), 5)

    by_id = {r["signal_id"]: r for r in all_results}
    missing = [sid for sid in selected_ids if sid not in by_id]
    if missing:
        raise KeyError(f"Selected signal_ids missing from wave reports: {missing}")

    selected_results = [by_id[sid] for sid in selected_ids]
    frozen_doc = build_frozen_document(
        selected_results,
        final_total_trials=final_total_trials,
        max_jaccard=max_jaccard,
    )
    frozen_out.parent.mkdir(parents=True, exist_ok=True)
    frozen_out.write_text(json.dumps(frozen_doc, indent=2, ensure_ascii=False), encoding="utf-8")

    # Build concise (<500 KB, L13-compliant) machine summary preserving all 122 trials' full metrics
    def _compact_board(b: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "grade": b["grade"],
            "rank_score": b["rank_score"],
            "n_trades": b["n_trades"],
            "active_days": b["active_days"],
            "plateau_window": b["plateau_window"],
            "plateau_span_idx": b["plateau_span_idx"],
            "mean_0m_bp": b["mean_0m_bp"],
            "mean_2m_bp": b["mean_2m_bp"],
            "delay_retention": b["delay_retention"],
            "profit_factor": b["profit_factor"],
            "win_rate": b["win_rate"],
            "cscv_pos_share": b["cscv_pos_share"],
            "param_survival": b["param_survival"],
            "p_raw": b["p_raw"],
            "p_adj_final": b.get("p_adj_final"),
            "bh_q": b.get("bh_q"),
            "regime_by_regime": (b.get("regime_breakdown") or {}).get("by_regime"),
            "fail_reasons": list(b.get("fail_reasons", [])),
            "curve_0m_bp": [c.get("mean_0m_bp") for c in (b.get("horizon_curve") or [])],
        }

    compact_all = []
    for r in all_results:
        compact_all.append({
            "signal_id": r["signal_id"],
            "name": r["name"],
            "family": r["family"],
            "wave": r["wave"],
            "direction": r["direction"],
            "horizon_band": r["horizon_band"],
            "sources": list(r["sources"]),
            "expr_hash": r["expr_hash"],
            "best_board": r["best_board"],
            "best_grade": r["best_grade"],
            "best_rank_score": r["best_rank_score"],
            "n_trigger_keys": len(r.get("trigger_keys", [])),
            "absolute": _compact_board(r["absolute"]),
            "excess": _compact_board(r["excess"]),
            "mfe_stats": r.get("mfe_stats"),
            "params": r["spec"]["params"],
        })

    by_family: dict[str, dict[str, Any]] = {}
    for r in compact_all:
        fam = r["family"]
        st = by_family.setdefault(fam, {"n_tested": 0, "n_graded": 0, "n_bh_q_le_005": 0, "best_signal_id": None, "_best_key": (-1, -1.0, -1.0)})
        st["n_tested"] += 1
        g_best = max(r["absolute"]["grade"], r["excess"]["grade"])
        if g_best >= 1:
            st["n_graded"] += 1
        if min(r["absolute"]["bh_q"], r["excess"]["bh_q"]) <= 0.05:
            st["n_bh_q_le_005"] += 1
        key = (g_best, max(r["absolute"]["rank_score"], r["excess"]["rank_score"]), -min(r["absolute"]["p_raw"], r["excess"]["p_raw"]))
        if key > st["_best_key"]:
            st["_best_key"] = key
            st["best_signal_id"] = r["signal_id"]
    for st in by_family.values():
        st.pop("_best_key", None)

    summary_doc = {
        "schema_version": "signal_lab_dev_mining_v2",
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "dev_window": {"start_date": DEV_START, "end_date": DEV_END},
        "audit": audit_snapshot,
        "total_unique_dev_trials": final_total_trials,
        "ledger_unique_trials": ledger_trials,
        "waves": wave_meta,
        "family_summary": by_family,
        "frozen_lock_sha256": frozen_doc["lock_sha256"],
        "frozen_signal_ids": list(selected_ids),
        "frozen_max_pairwise_jaccard": frozen_doc["max_pairwise_jaccard"],
        "frozen_pairwise_overlaps": frozen_doc["pairwise_overlaps"],
        "all_results": compact_all,
    }
    summary_out.parent.mkdir(parents=True, exist_ok=True)
    summary_out.write_text(json.dumps(summary_doc, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    return frozen_doc, summary_doc


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Signal Lab v2 Dev-Only White-Box Mining Engine.")
    ap.add_argument("--data-dir", type=Path, default=DEFAULT_CACHE_DIR / DEV_DATA_SUBDIR)
    ap.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    ap.add_argument("--wave", type=int, choices=(1, 2, 3), default=1)
    ap.add_argument("--n-perm", type=int, default=DEFAULT_N_PERM)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER_PATH)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--universe-cache", type=Path, default=None, help="Optional dev-only pickle cache for Colab reuse.")
    ap.add_argument("--dry-run", action="store_true", help="Validate specs and audit dev tree without running.")
    ap.add_argument("--freeze", action="store_true", help="Aggregate wave1..3 reports and write frozen_candidates_v2.json.")
    args = ap.parse_args(argv)

    if args.freeze:
        wave_paths = [DEFAULT_REPORTS_DIR / f"wave{w}_results_v2.json" for w in (1, 2, 3)]
        frozen_doc, summary_doc = freeze_from_wave_reports(
            wave_paths,
            ledger_path=args.ledger,
            frozen_out=DEFAULT_FROZEN_PATH,
            summary_out=DEFAULT_REPORTS_DIR / "dev_mining_v2.json",
        )
        print(
            f"[mine_v2] Froze {len(frozen_doc['candidates'])} candidates "
            f"(trials={frozen_doc['total_unique_dev_trials']}, "
            f"max_jaccard={frozen_doc['max_pairwise_jaccard']:.4f}, "
            f"lock_sha256={frozen_doc['lock_sha256']})",
            flush=True,
        )
        return 0

    specs = WAVE_BUILDERS[args.wave]()
    print(f"[mine_v2] Wave {args.wave}: {len(specs)} validated white-box specs", flush=True)
    for sp in specs:
        validate_signal_spec(sp)

    audit = ensure_dev_data_audited(args.data_dir, args.cache_dir)
    print(
        f"[mine_v2] Zero-sealed audit PASSED: files={audit['files_checked']}, "
        f"max_daily={audit['max_daily_date']}, max_1m={audit['max_1m_date']}, "
        f"max_opt={audit['max_option_date']}",
        flush=True,
    )
    if args.dry_run:
        return 0
    if not specs:
        print(f"[mine_v2] Wave {args.wave} has 0 specs; nothing to run.", flush=True)
        return 0

    t0 = time.time()
    cache_ok = False
    if args.universe_cache is not None and args.universe_cache.is_file():
        with args.universe_cache.open("rb") as f:
            cached = pickle.load(f)
        if cached.get("audit") == audit and cached.get("dev_window") == [DEV_START, DEV_END]:
            universe = cached["universe"]
            validate_cached_dev_universe(universe)
            mfe_tables = cached["mfe_tables"]
            eval_dates = universe.eval_dates
            cache_ok = True
            print(
                f"[mine_v2] Loaded cached dev universe ({len(universe.prepared)} panels, "
                f"{len(eval_dates)} dates) in {time.time() - t0:.1f}s",
                flush=True,
            )
    if not cache_ok:
        panels, eval_dates = load_dev_panels(
            data_root=args.data_dir,
            cache_dir=args.cache_dir,
            start_date=DEV_START,
            end_date=DEV_END,
            split="dev",
            allow_sealed=False,
            workers=args.workers,
            require_prebuilt_dev=True,
        )
        universe = VerifyUniverse(panels, eval_dates, split="dev", allow_sealed=False)
        mfe_tables = build_intraday_mfe_tables(universe)
        print(
            f"[mine_v2] Loaded {len(panels)} panels across {len(eval_dates)} dev dates "
            f"({eval_dates[0]}..{eval_dates[-1]}) in {time.time() - t0:.1f}s",
            flush=True,
        )
        if args.universe_cache is not None:
            args.universe_cache.parent.mkdir(parents=True, exist_ok=True)
            with args.universe_cache.open("wb") as f:
                pickle.dump(
                    {"audit": audit, "dev_window": [DEV_START, DEV_END], "universe": universe, "mfe_tables": mfe_tables},
                    f,
                    protocol=pickle.HIGHEST_PROTOCOL,
                )
            print(f"[mine_v2] Cached dev universe -> {args.universe_cache}", flush=True)

    wave_out = run_wave(
        specs,
        universe,
        mfe_tables,
        n_perm=args.n_perm,
        ledger_path=args.ledger,
        workers=args.workers,
    )
    wave_out["wave"] = args.wave
    wave_out["audit"] = audit
    wave_out["dev_window"] = {"start_date": DEV_START, "end_date": DEV_END}

    out_path = args.out or (DEFAULT_REPORTS_DIR / f"wave{args.wave}_results_v2.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(wave_out, indent=2, ensure_ascii=False), encoding="utf-8")

    sorted_res = sorted(
        wave_out["results"],
        key=lambda r: (
            max(r["absolute"]["grade"], r["excess"]["grade"]),
            max(r["absolute"]["rank_score"], r["excess"]["rank_score"]),
            -min(r["absolute"]["p_raw"], r["excess"]["p_raw"]),
        ),
        reverse=True,
    )
    n_graded = sum(1 for r in sorted_res if max(r["absolute"]["grade"], r["excess"]["grade"]) >= 1)
    print(
        f"[mine_v2] Wave {args.wave} DONE in {wave_out['elapsed_sec']}s: "
        f"{wave_out['n_evaluated']} evaluated, {n_graded} graded (G>=1), "
        f"cumulative unique={wave_out['n_unique_cumulative']}, saved -> {out_path}",
        flush=True,
    )
    print("-" * 160, flush=True)
    for r in sorted_res[:30]:
        print(_compact_row(r), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
