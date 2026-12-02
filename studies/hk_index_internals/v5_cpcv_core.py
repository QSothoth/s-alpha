"""V5 Shared CPCV, DSR, PBO, Passive-Limit Execution & 8-Axis Registry Core.

Shared across all 4 parallel Colab VMs:
  VM1: 8-Axis Single-Factor Raw Signal & Execution Sensitivity Census
  VM2: Prototype 1 — Orthogonal 8-Axis Ridge/ElasticNet + Meta-Labeling (CPCV)
  VM3: Prototype 2 — Regime-Gated Cross-Axis Search (Variance Ratio / Clock / Gamma Gate, CPCV)
  VM4: Prototype 3 — Path-Signature (Level-2/3 Lévy Area) + HistGBT / Linear (CPCV)
"""
from __future__ import annotations

import itertools
import math
import os
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np

from studies.hk_index_internals.census import _day_eod_index
from studies.hk_index_internals.ensemble_features import (
    EXIT_TEMPLATES,
    precompute_exit_matrices,
    simulate_exit_1m,
)

V5_START = "2026-01-16"
H1_END = "2026-06-30"
H2_START = "2026-07-01"

COST_HSIM_TAKER = 3.0
COST_HSIM_MAKER = 1.0
COST_CASH_TAKER = 6.0

# Exact 8 Orthogonal Axes (ZERO US macro DXY/NQ/VIX!)
V5_AXES: dict[str, list[str]] = {
    "AX1_OPTIONS": [
        "ax1_hvl_dist_atr", "ax1_net_gex_live", "ax1_charm_flow", "ax1_vanna_flow",
        "ax1_call_wall_dist_atr", "ax1_put_wall_dist_atr", "ax1_dte_monthly",
        "hsio_near_gex", "t1_hsio_oi_pcr", "t1_hsio_vol_pcr",
    ],
    "AX2_CBBC_DW": [
        "ax2_cbbc_kill_ratio_150", "ax2_cbbc_kill_ratio_300",
        "ax2_cbbc_bull_mag_atr", "ax2_cbbc_bear_mag_atr",
        "ax2_cbbc_retail_acc3d", "ax2_dw_vs_cbbc_div", "ax2_cbbc_ko_imbal_15m",
        "cbbc_near_imb", "t1_cbbc_retail_z10", "t1_dw_retail_net_diff",
    ],
    "AX3_REBAL_CLOCK": [
        "ax3_letf_rebal_hsi", "ax3_letf_rebal_tech",
        "ax3_imom_first30_bp", "ax3_imom_morn_bp",
        "ax3_qhour_mark", "ax3_session_phase",
        "hsim_lunch_gap_bp", "hsim_ah_ret_bp", "t1_sb_net_z10",
    ],
    "AX4_VOL_JUMP": [
        "ax4_vrp_5d", "ax4_vrp_20d", "ax4_iv_term_slope",
        "ax4_iv_skew", "ax4_iv_skew_chg3d", "ax4_iv_butterfly",
        "ax4_rs_asym_30m", "ax4_rs_asym_60m", "ax4_jump_ratio_30m", "ax4_rough_hurst_60m",
        "t1_hsio_atm_iv",
    ],
    "AX5_PRICE_DISC": [
        "ax5_hsim_basis_z", "ax5_hsif_roll_bp", "ax5_hsif_roll_chg3d",
        "ax5_etf2800_prem_bp", "ax5_etf3033_prem_bp",
        "ax5_a50_lead_hsi_5m", "ax5_csi300_lead_hsi_5m", "ax5_top5_lead_hsi_5m",
        "hsim_basis_bp", "htim_lead_hsim_5m", "htim_lead_hsim_15m",
    ],
    "AX6_INTERNALS": [
        "ax6_avg_corr_30m", "ax6_cap_minus_ew_bp", "ax6_top10_minus_rest_bp",
        "ax6_inhl_60m", "ax6_open_trin_30m", "ax6_arms_emv_15m",
        "ax6_chande_thrust_30m", "ax6_mcclellan_vol",
        "log_trin", "log_trin_slope15", "cum_tick_div60", "mcclellan_intra",
        "zweig_thrust30", "lowry_uvol_frac", "sec_tech_minus_fin_15m",
    ],
    "AX7_PATH_TOX": [
        "ax7_levy_fut_spot_30m", "ax7_levy_ew_fut_30m",
        "ax7_levy_basis_fut_30m", "ax7_levy_tech_fin_30m",
        "ax7_vpin_volclock", "ax7_kyle_lambda_30m", "ax7_amihud_30m", "ax7_hawkes_burst",
        "hsim_vwap_z", "hsim_cvd_ratio", "hsim_cvd_div60", "hsim_rvol5",
    ],
    "AX8_AUCTION_REGIME": [
        "ax8_var_ratio_5m", "ax8_kaufman_er_30m", "ax8_nr7_flag", "ax8_crabel_stretch_z",
        "ax8_fisher_pivot_width", "ax8_vs_fisher_pivot", "ax8_camarilla_pos",
        "ax8_williams_oops", "ax8_td9_15m", "ax8_ttm_squeeze", "ax8_ttm_mom",
        "ax8_avwap_prev_hi_atr", "ax8_avwap_prev_lo_atr",
        "hsim_dist_poc_atr", "hsim_ib_width_atr", "hsim_15m_rsi6", "hsim_15m_consec",
    ],
}


def simulate_passive_pullback_1m(
    op: np.ndarray,
    hi: np.ndarray,
    lo: np.ndarray,
    cl: np.ndarray,
    trig_rel: int,
    eod_rel: int,
    side: int,
    atr: float,
    template: dict[str, Any],
    pullback_atr: float = 0.12,
    max_wait: int = 5,
) -> float:
    """Strictly conservative passive limit pullback entry on 1m bars.

    Places limit order at cl[trig_rel] - side * pullback_atr * atr for bars [t+1..t+max_wait].
    Requires bar k to STRICTLY trade THROUGH limit_px (lo < lim for LONG; hi > lim for SHORT).
    Returns raw_bp (before 1bp maker cost) or np.nan if unfilled.
    """
    ref_px = float(cl[trig_rel])
    if not np.isfinite(ref_px) or ref_px <= 0:
        return np.nan
    use_atr = atr if (np.isfinite(atr) and atr > 0) else (ref_px * 0.015)
    lim_px = ref_px - side * pullback_atr * use_atr

    fill_rel = -1
    fill_px = np.nan
    last_w = min(trig_rel + max_wait, eod_rel - 2)
    for k in range(trig_rel + 1, last_w + 1):
        ok_o, ok_h, ok_l = float(op[k]), float(hi[k]), float(lo[k])
        if not (np.isfinite(ok_o) and np.isfinite(ok_h) and np.isfinite(ok_l)):
            continue
        if side > 0 and ok_l < lim_px:
            fill_rel = k
            fill_px = min(ok_o, lim_px)
            break
        if side < 0 and ok_h > lim_px:
            fill_rel = k
            fill_px = max(ok_o, lim_px)
            break
    if fill_rel < 0 or not np.isfinite(fill_px) or fill_px <= 0:
        return np.nan

    # Simulate conservative exit starting strictly from fill_rel using fill_px as entry.
    # Align max_rel bar count with market simulate_exit_1m (entry_rel - 1 + max_bars).
    max_rel = min(fill_rel - 1 + int(template["max_bars"]), eod_rel)
    sl_atr = template["sl_atr"]
    tp_atr = template["tp_atr"]
    trail_act = template["trail_act"]
    trail_dist = template["trail_dist"]

    stop_px = (fill_px - side * sl_atr * use_atr) if sl_atr is not None else None
    tp_px = (fill_px + side * tp_atr * use_atr) if tp_atr is not None else None
    trail_active = False
    best_px = fill_px
    exit_px = float(cl[max_rel])

    for k in range(fill_rel, max_rel + 1):
        ok_o, ok_h, ok_l = float(op[k]), float(hi[k]), float(lo[k])
        if not (np.isfinite(ok_o) and np.isfinite(ok_h) and np.isfinite(ok_l)):
            continue
        # On fill bar itself (k == fill_rel), intra-bar OHLC ordering is unknown:
        # conservatively check STOP-LOSS against the adverse extreme ONLY, and NEVER allow
        # same-bar take-profit or trailing-stop best_px updates (which could use pre-fill extremes!).
        bar_o = fill_px if k == fill_rel else ok_o
        if side > 0:
            if stop_px is not None and ok_l <= stop_px:
                exit_px = min(bar_o, stop_px)
                break
            if k == fill_rel:
                continue
            if tp_px is not None and ok_h >= tp_px:
                exit_px = max(bar_o, tp_px)
                break
            if ok_h > best_px:
                best_px = ok_h
            if trail_act is not None and trail_dist is not None:
                if not trail_active and (best_px - fill_px) >= trail_act * use_atr:
                    trail_active = True
                if trail_active:
                    cand = best_px - trail_dist * use_atr
                    if stop_px is None or cand > stop_px:
                        stop_px = cand
        else:
            if stop_px is not None and ok_h >= stop_px:
                exit_px = max(bar_o, stop_px)
                break
            if k == fill_rel:
                continue
            if tp_px is not None and ok_l <= tp_px:
                exit_px = min(bar_o, tp_px)
                break
            if ok_l < best_px:
                best_px = ok_l
            if trail_act is not None and trail_dist is not None:
                if not trail_active and (fill_px - best_px) >= trail_act * use_atr:
                    trail_active = True
                if trail_active:
                    cand = best_px + trail_dist * use_atr
                    if stop_px is None or cand < stop_px:
                        stop_px = cand
    if not np.isfinite(exit_px) or exit_px <= 0:
        return np.nan
    return float(side * (exit_px / fill_px - 1.0) * 10000.0)


def precompute_passive_limit_matrix(
    panel: dict[str, np.ndarray],
    day_indices: list[int],
    exec_series: str = "hsim",
    atr_series: str = "hsi",
    templates: tuple[dict[str, Any], ...] = EXIT_TEMPLATES,
) -> dict[tuple[str, int], np.ndarray]:
    """Precompute [D, max_bars] raw_bp under conservative passive pullback limit entry."""
    ds, de = panel["day_starts"], panel["day_ends"]
    max_b = max(int(de[di] - ds[di]) for di in day_indices)
    n_d = len(day_indices)
    out = {(tpl["name"], side): np.full((n_d, max_b), np.nan, dtype=np.float64) for tpl in templates for side in (+1, -1)}

    for r, di in enumerate(day_indices):
        s, e = int(ds[di]), int(de[di])
        hh = panel["hhmm"][s:e]
        eod_rel = _day_eod_index(hh)
        max_hh = 1130 if int(hh[-1]) <= 1205 else 1535
        op = panel[f"{exec_series}_open"][s:e]
        hi = panel[f"{exec_series}_high"][s:e]
        lo = panel[f"{exec_series}_low"][s:e]
        cl = panel[f"{exec_series}_close"][s:e]
        raw_atr = float(panel[f"{atr_series}_day_atr14"][s])
        spot_op0 = float(panel[f"{atr_series}_open"][s])
        exec_op0 = float(op[0])
        if np.isfinite(raw_atr) and raw_atr > 0 and np.isfinite(spot_op0) and spot_op0 > 0 and np.isfinite(exec_op0) and exec_op0 > 0:
            atr = raw_atr * (exec_op0 / spot_op0)
        else:
            atr = raw_atr
        elig_ts = np.where((hh >= 945) & (hh <= max_hh))[0]
        elig_ts = elig_ts[elig_ts < eod_rel - 2]
        for t in elig_ts.tolist():
            for tpl in templates:
                for side in (+1, -1):
                    out[(tpl["name"], side)][r, t] = simulate_passive_pullback_1m(
                        op, hi, lo, cl, t, eod_rel, side, atr, tpl
                    )
    return out


def _ex_worker(args: tuple) -> tuple[str, Any]:
    npz_str, day_idx, mode, exec_s, atr_s, tpl_names = args
    with np.load(npz_str, allow_pickle=False) as z:
        panel = {k: z[k] for k in z.files}
    tpls = tuple(t for t in EXIT_TEMPLATES if t["name"] in tpl_names)
    if mode == "passive":
        return f"{exec_s}_passive", precompute_passive_limit_matrix(panel, day_idx, exec_s, atr_s, tpls)
    return exec_s, precompute_exit_matrices(panel, day_idx, exec_s, atr_s, templates=tpls)


def build_v5_execution_bundle(
    npz_path: Path,
    day_indices: list[int],
    tpl_names: tuple[str, ...] = ("E1_fast_scalp", "E2_swing_trail", "E4_hold_60m", "E5_hold_eod"),
) -> dict[str, Any]:
    """Parallel-precompute taker (hsim, hsi, etf2800, htim) + passive limit (hsim_passive) on Colab cores."""
    jobs = [
        (str(npz_path), day_indices, "taker", "hsim", "hsi", tpl_names),
        (str(npz_path), day_indices, "taker", "hsi", "hsi", tpl_names),
        (str(npz_path), day_indices, "taker", "etf2800", "hsi", tpl_names),
        (str(npz_path), day_indices, "taker", "htim", "hstech", tpl_names),
        (str(npz_path), day_indices, "passive", "hsim", "hsi", tpl_names),
    ]
    out: dict[str, Any] = {}
    with ProcessPoolExecutor(max_workers=min(len(jobs), os.cpu_count() or 4)) as pool:
        for name, res in pool.map(_ex_worker, jobs):
            out[name] = res
    return out


def make_cpcv_splits(n_days: int, n_blocks: int = 6, k_test: int = 2, embargo: int = 3) -> list[tuple[np.ndarray, np.ndarray]]:
    """Generate all C(n_blocks, k_test) Combinatorial Purged CV splits with `embargo`-day buffer."""
    block_ids = np.array([min(n_blocks - 1, (i * n_blocks) // n_days) for i in range(n_days)], dtype=np.int32)
    splits: list[tuple[np.ndarray, np.ndarray]] = []
    for test_blocks in itertools.combinations(range(n_blocks), k_test):
        test_mask = np.isin(block_ids, test_blocks)
        train_mask = ~test_mask
        # Purge/embargo `embargo` trading days on BOTH sides of every test block boundary
        t_idx = np.where(test_mask)[0]
        for idx in t_idx:
            lo = max(0, idx - embargo)
            hi = min(n_days, idx + embargo + 1)
            train_mask[lo:hi] = False
        splits.append((train_mask, test_mask))
    return splits


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def deflated_sharpe_ratio(
    returns: np.ndarray,
    n_trials: int = 1,
    sr_var: float | None = None,
) -> float:
    """Bailey & López de Prado (2014) Deflated Sharpe Ratio (DSR in [0, 1]).

    When `sr_var` (empirical cross-trial variance of per-observation SR) is supplied,
    uses Eq. 8 directly; otherwise uses the independent-null variance approximation `1 / (n - 1)`.
    """
    r = returns[np.isfinite(returns)]
    n = len(r)
    if n < 10:
        return 0.0
    mu = float(np.mean(r))
    sd = float(np.std(r, ddof=1))
    if sd <= 1e-12:
        return 0.0
    sr = mu / sd  # per-observation SR
    z = (r - mu) / sd
    skew = float(np.mean(z ** 3))
    kurt = float(np.mean(z ** 4))

    m = max(1, int(n_trials))
    if m <= 1:
        sr0 = 0.0
    else:
        euler_g = 0.5772156649

        def _inv_norm(p: float) -> float:
            p = min(max(p, 1e-9), 1.0 - 1e-9)
            if p < 0.5:
                return -_inv_norm(1.0 - p)
            t = math.sqrt(-2.0 * math.log(1.0 - p))
            c0, c1, c2 = 2.515517, 0.802853, 0.010328
            d1, d2, d3 = 1.432788, 0.189269, 0.001308
            return t - (c0 + c1 * t + c2 * t * t) / (1.0 + d1 * t + d2 * t * t + d3 * t * t * t)

        z1 = _inv_norm(1.0 - 1.0 / m)
        z2 = _inv_norm(1.0 - 1.0 / (m * math.e))
        use_var = float(sr_var) if (sr_var is not None and np.isfinite(sr_var) and sr_var > 0.0) else (1.0 / max(n - 1, 1))
        sr0 = math.sqrt(use_var) * ((1.0 - euler_g) * z1 + euler_g * z2)

    denom_sq = 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * sr * sr
    if denom_sq <= 1e-9:
        denom_sq = 1.0
    z_stat = (sr - sr0) * math.sqrt(n - 1) / math.sqrt(denom_sq)
    return round(_norm_cdf(z_stat), 4)


def compute_pbo_from_matrix(
    is_scores: np.ndarray,
    oos_scores: np.ndarray,
    oos_missing_fill: float = 0.0,
) -> dict[str, float]:
    """Bailey et al. (2017) Probability of Backtest Overfitting (PBO) with zero OOS-availability leakage.

    For each split s:
      1. Pick IS champion c* STRICTLY among candidates with finite `is_scores[s]` (NEVER peeking at OOS!).
      2. For any IS-eligible candidate with missing/NaN OOS score (e.g. 0 test trades), assign
         the pre-registered flat-cash return `oos_missing_fill` (default 0.0 bp).
      3. Compute c*'s mid-rank w_s in (0, 1) across all IS-eligible candidates' OOS scores.
    """
    n_splits, n_cand = is_scores.shape
    if n_cand < 2 or n_splits < 1:
        return {"pbo": 1.0, "med_oos_rank": 0.5, "mean_oos_top1": 0.0}
    logits = []
    ranks = []
    top_oos = []
    for s in range(n_splits):
        row_is = is_scores[s]
        row_oos = oos_scores[s]
        is_ok = np.isfinite(row_is)
        if int(np.sum(is_ok)) < 2:
            continue
        idx_ok = np.where(is_ok)[0]
        # Champion chosen STRICTLY from IS scores without peeking at OOS finiteness!
        best_c = idx_ok[int(np.argmax(row_is[idx_ok]))]
        oos_elig = np.where(np.isfinite(row_oos[idx_ok]), row_oos[idx_ok], float(oos_missing_fill))
        val_oos = float(row_oos[best_c]) if np.isfinite(row_oos[best_c]) else float(oos_missing_fill)
        top_oos.append(val_oos)
        less = float(np.sum(oos_elig < val_oos))
        eq = float(np.sum(oos_elig == val_oos))
        w = (less + 0.5 * eq) / len(idx_ok)
        w = min(max(w, 1e-4), 1.0 - 1e-4)
        ranks.append(w)
        logits.append(math.log(w / (1.0 - w)))
    if not logits:
        return {"pbo": 1.0, "med_oos_rank": 0.5, "mean_oos_top1": 0.0}
    return {
        "pbo": round(float(np.mean(np.array(logits) <= 0.0)), 4),
        "med_oos_rank": round(float(np.median(ranks)), 4),
        "mean_oos_top1": round(float(np.mean(top_oos)), 2),
    }
