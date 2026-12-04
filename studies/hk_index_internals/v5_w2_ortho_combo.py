"""V5 Wave-2 VM2 (`v5-w2-ortho`): Low-DOF Orthogonal Cross-Axis Combos & Long-Short Symmetric Portfolios (Strict Fold-Inside CPCV).

Zero full-sample quantile leakage!
1. Part A — Strict Fold-Inside Quantile Calibration of Top Orthogonal Single Signals (12 signals across AX1..AX6):
   Inside EVERY CPCV split (15 splits, C(6,2), 3-day embargo), fits threshold ONLY on train_mask,
   applies strictly to test_mask, verifies whether VM1 top signals survive pure fold-inside OOS.
2. Part B — Low-DOF Cross-Axis Orthogonal 2F/3F Resonance & Additive Vote Combos (Pre-registered prior thresholds):
   Combines ONLY signals from distinct axes (e.g., AX1+AX3, AX1+AX5, AX3+AX5, AX4+AX5, AX2+AX5+AX8),
   testing both strict AND resonance and equal-weight vote score >= 2 (with 0 fitted weights!).
3. Part C — Long-Short Symmetric Intraday Portfolios (HSImain 3bp & HTImain 3bp independently):
   Pairs pre-registered orthogonal LONG book + orthogonal SHORT book (daily equal-risk / equal-notional),
   measuring:
     - Daily & per-trade net bp, Sharpe, exact Bailey-Lopez de Prado DSR (at portfolio & full-grid trial counts)
     - 15-split Purged CPCV PBO (<0.25 gate!) & positive split count
     - Up-day vs Down-day symmetry (proving edge is NOT mere market Beta!)
     - H1 vs H2 stability, LT2 (leave-top-2-days-out), and B=2000 slot-time permutation p-value!
"""
from __future__ import annotations

import itertools
import json
import os
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np

from studies.hk_index_internals.ensemble_features import EXIT_TEMPLATES, precompute_exit_matrices
from studies.hk_index_internals.v5_cpcv_core import (
    COST_HSIM_TAKER,
    H1_END,
    V5_START,
    compute_pbo_from_matrix,
    deflated_sharpe_ratio,
    make_cpcv_splits,
)

NPZ_PATH = Path(".cache/hk_index_internals/panel_v5_8axis_full.npz")
META_PATH = Path(".cache/hk_index_internals/panel_v5_8axis_full_meta.json")
OUT_JSON = Path("studies/hk_index_internals/reports/v5_w2_ortho_combo.json")

TPL_NAMES = ("E1_fast_scalp", "E2_swing_trail", "E4_hold_60m", "E5_hold_eod")
TPL_MAP = {t["name"]: t for t in EXIT_TEMPLATES if t["name"] in TPL_NAMES}


# ---------------------------------------------------------------------------
# Pre-registered Orthogonal Atomic Signals (Prior Physical Thresholds, ZERO leakage)
# ---------------------------------------------------------------------------
SHORT_ATOMS: tuple[tuple[str, str], ...] = (
    ("A_S_AX1_vol_pcr", "AX1"),
    ("A_S_AX1_vanna_hi", "AX1"),
    ("A_S_AX2_dw_div_hi", "AX2"),
    ("A_S_AX3_ah_gap_up", "AX3"),
    ("A_S_AX3_sb_outflow", "AX3"),
    ("A_S_AX3_imom30_vpin", "AX3"),
    ("A_S_AX3_lunch_dn", "AX3"),
    ("A_S_AX4_vrp20_lo", "AX4"),
    ("A_S_AX4_bfly_hi", "AX4"),
    ("A_S_AX5_etf3033_disc", "AX5"),
    ("A_S_AX5_etf2800_vpin", "AX5"),
    ("A_S_AX8_rsi15_cbbc", "AX8"),
)

LONG_ATOMS: tuple[tuple[str, str], ...] = (
    ("A_L_AX1_charm_lowvr", "AX1"),
    ("A_L_AX2_cbbc_bull_near", "AX2"),
    ("A_L_AX2_cbbc_ko_bear", "AX2"),
    ("A_L_AX5_roll_up", "AX5"),
    ("A_L_AX5_roll_lowvr", "AX5"),
    ("A_L_AX5_basis_lo_vpin", "AX5"),
    ("A_L_AX6_cap_lt_ew_lunch", "AX6"),
    ("A_L_AX6_open_trin_trend", "AX6"),
    ("A_L_AX8_ib_wide", "AX8"),
)


def _build_atomic_masks(
    panel: dict[str, np.ndarray],
    use_idx: list[int],
    max_m: int,
) -> tuple[dict[str, np.ndarray], dict[str, np.ndarray], np.ndarray]:
    """Return (short_masks, long_masks, elig) each shape [D, max_m] bool."""
    ds, de = panel["day_starts"], panel["day_ends"]
    d_n = len(use_idx)
    elig = np.zeros((d_n, max_m), dtype=np.bool_)
    s_masks = {k: np.zeros((d_n, max_m), dtype=np.bool_) for k, _ in SHORT_ATOMS}
    l_masks = {k: np.zeros((d_n, max_m), dtype=np.bool_) for k, _ in LONG_ATOMS}

    for r, di in enumerate(use_idx):
        s, e = int(ds[di]), int(de[di])
        m = e - s
        hh = panel["hhmm"][s:e]
        max_hh = 1130 if int(hh[-1]) <= 1205 else 1535
        el = (hh >= 945) & (hh <= max_hh)
        elig[r, :m] = el

        def g(k: str) -> np.ndarray:
            return panel[k][s:e]

        vpin_g = (g("ax7_vpin_volclock") >= 0.27) | (g("ax7_hawkes_burst") >= 2.0)
        low_vr = g("ax8_var_ratio_5m") <= 0.90
        hi_vr = g("ax8_var_ratio_5m") >= 1.05
        lunch = (hh >= 1300) & (hh <= 1345)

        sc = {
            "A_S_AX1_vol_pcr": g("t1_hsio_vol_pcr") >= 1.40,
            "A_S_AX1_vanna_hi": g("ax1_vanna_flow") >= 0.39,
            "A_S_AX2_dw_div_hi": g("ax2_dw_vs_cbbc_div") >= 0.45,
            "A_S_AX3_ah_gap_up": g("hsim_ah_ret_bp") >= 55.0,
            "A_S_AX3_sb_outflow": g("t1_sb_net_z10") <= -0.90,
            "A_S_AX3_imom30_vpin": (g("ax3_imom_first30_bp") <= -40.0) & vpin_g,
            "A_S_AX3_lunch_dn": (g("hsim_lunch_gap_bp") <= -3.5) & (hh >= 1300),
            "A_S_AX4_vrp20_lo": g("ax4_vrp_20d") <= 0.002,
            "A_S_AX4_bfly_hi": g("ax4_iv_butterfly") >= 0.025,
            "A_S_AX5_etf3033_disc": g("ax5_etf3033_prem_bp") <= -16.0,
            "A_S_AX5_etf2800_vpin": (g("ax5_etf2800_prem_bp") >= 12.0) & vpin_g,
            "A_S_AX8_rsi15_cbbc": (g("hsim_15m_rsi6") >= 85.0) & (g("ax2_cbbc_bull_mag_atr") >= 0.0) & (g("ax2_cbbc_bull_mag_atr") <= 1.2),
        }
        lc = {
            "A_L_AX1_charm_lowvr": (g("ax1_charm_flow") >= -0.60) & low_vr,
            "A_L_AX2_cbbc_bull_near": (g("ax2_cbbc_bull_mag_atr") >= 0.0) & (g("ax2_cbbc_bull_mag_atr") <= 0.80),
            "A_L_AX2_cbbc_ko_bear": (g("ax2_cbbc_ko_imbal_15m") < 0.0) & (g("ax8_var_ratio_5m") <= 0.95),
            "A_L_AX5_roll_up": g("ax5_hsif_roll_chg3d") >= 5.0,
            "A_L_AX5_roll_lowvr": (g("ax5_hsif_roll_chg3d") >= 5.0) & low_vr,
            "A_L_AX5_basis_lo_vpin": (g("ax5_hsim_basis_z") <= -1.2) & vpin_g,
            "A_L_AX6_cap_lt_ew_lunch": (g("ax6_cap_minus_ew_bp") <= -35.0) & lunch,
            "A_L_AX6_open_trin_trend": (g("ax6_open_trin_30m") <= -0.22) & hi_vr,
            "A_L_AX8_ib_wide": (g("hsim_ib_width_atr") >= 0.80) & (hh >= 1030),
        }
        for k, arr in sc.items():
            s_masks[k][r, :m] = arr & el
        for k, arr in lc.items():
            l_masks[k][r, :m] = arr & el
    return s_masks, l_masks, elig


def _eval_mask_trades(
    mask: np.ndarray,
    raw_mat: np.ndarray,
    splits: list[tuple[np.ndarray, np.ndarray]],
    h1_mask: np.ndarray,
    day_up: np.ndarray,
    rng: np.random.Generator,
    n_perm: int = 2000,
    n_trials_dsr: int = 1,
) -> tuple[dict[str, Any] | None, np.ndarray, np.ndarray, np.ndarray]:
    """Evaluate a 1-trade-per-day boolean trigger mask [D, M] on raw_mat [D, M]."""
    d_n = mask.shape[0]
    has = mask.any(axis=1)
    d_hit = np.where(has)[0]
    if len(d_hit) < 18:
        return None, np.full(len(splits), np.nan), np.full(len(splits), np.nan), np.zeros(d_n)
    m_hit = np.argmax(mask[d_hit], axis=1)
    rf = raw_mat[d_hit, m_hit]
    ok = np.isfinite(rf)
    if int(ok.sum()) < 18:
        return None, np.full(len(splits), np.nan), np.full(len(splits), np.nan), np.zeros(d_n)
    dh = d_hit[ok]
    mh = m_hit[ok]
    net = rf[ok] - COST_HSIM_TAKER

    daily_pnl = np.zeros(d_n, dtype=np.float64)
    daily_pnl[dh] = net

    is_v = np.full(len(splits), np.nan)
    oos_v = np.full(len(splits), np.nan)
    for si_s, (tr_m, te_m) in enumerate(splits):
        itr, ite = tr_m[dh], te_m[dh]
        # Write IS strictly from train count ONLY (zero OOS-availability leakage!)
        if int(itr.sum()) >= 8:
            is_v[si_s] = float(np.mean(net[itr]))
            oos_v[si_s] = float(np.mean(net[ite])) if int(ite.sum()) >= 1 else 0.0

    obs_m = float(np.mean(net))
    ge = 0
    for _ in range(n_perm):
        pd = rng.choice(d_n, size=len(dh), replace=False)
        pv = raw_mat[pd, mh] - COST_HSIM_TAKER
        okpv = np.isfinite(pv)
        if np.any(okpv) and float(np.mean(pv[okpv])) >= obs_m:
            ge += 1
    p_slot = (ge + 1) / (n_perm + 1.0)

    h1_v = net[h1_mask[dh]]
    h2_v = net[~h1_mask[dh]]
    up_v = net[day_up[dh]]
    dn_v = net[~day_up[dh]]
    lt2 = float(np.mean(np.sort(net)[:-2])) if len(net) > 2 else obs_m
    sd = float(np.std(net, ddof=1))
    sr_trade = obs_m / sd if sd > 1e-9 else 0.0

    rec = {
        "n": int(len(net)),
        "mean_3bp": round(obs_m, 2),
        "cum_bp": round(float(np.sum(net)), 1),
        "sr_trade": round(sr_trade, 3),
        "win_rate": round(float(np.mean(net > 0)), 3),
        "lt2_3bp": round(lt2, 2),
        "pos_splits": int(np.sum(np.nan_to_num(oos_v, nan=-1.0) > 0)),
        "h1_3bp": round(float(np.mean(h1_v)), 2) if len(h1_v) >= 5 else None,
        "h2_3bp": round(float(np.mean(h2_v)), 2) if len(h2_v) >= 5 else None,
        "up_3bp": round(float(np.mean(up_v)), 2) if len(up_v) >= 5 else None,
        "dn_3bp": round(float(np.mean(dn_v)), 2) if len(dn_v) >= 5 else None,
        "p_slot": round(p_slot, 4),
        "dsr": deflated_sharpe_ratio(net, n_trials=n_trials_dsr),
    }
    return rec, is_v, oos_v, daily_pnl


def _eval_fold_inside_quantiles(
    panel: dict[str, np.ndarray],
    use_idx: list[int],
    elig: np.ndarray,
    taker_mats: dict[tuple[str, int], Any],
    splits: list[tuple[np.ndarray, np.ndarray]],
    h1_mask: np.ndarray,
) -> list[dict[str, Any]]:
    """Part A: Strictly fit quantile thresholds ONLY inside each CPCV train fold and evaluate on test fold."""
    ds, de = panel["day_starts"], panel["day_ends"]
    d_n, max_m = elig.shape
    specs = [
        ("t1_hsio_vol_pcr", "hi", 80, -1, "E1_fast_scalp"),
        ("hsim_ah_ret_bp", "hi", 80, -1, "E5_hold_eod"),
        ("t1_sb_net_z10", "lo", 20, -1, "E1_fast_scalp"),
        ("ax4_vrp_20d", "lo", 20, -1, "E5_hold_eod"),
        ("ax4_iv_butterfly", "hi", 80, -1, "E2_swing_trail"),
        ("ax5_etf3033_prem_bp", "lo", 20, -1, "E1_fast_scalp"),
        ("ax2_dw_vs_cbbc_div", "hi", 80, -1, "E5_hold_eod"),
        ("ax5_hsif_roll_chg3d", "hi", 80, +1, "E5_hold_eod"),
        ("ax2_cbbc_bull_mag_atr", "lo", 20, +1, "E5_hold_eod"),
        ("ax1_charm_flow", "hi", 80, +1, "E5_hold_eod"),
        ("hsim_ib_width_atr", "hi", 80, +1, "E5_hold_eod"),
        ("hsim_lunch_gap_bp", "lo", 20, -1, "E5_hold_eod"),
    ]
    out = []
    for fname, tail, q_pct, side, tname in specs:
        mat = np.full((d_n, max_m), np.nan, dtype=np.float64)
        for r, di in enumerate(use_idx):
            s, e = int(ds[di]), int(de[di])
            mat[r, : e - s] = panel[fname][s:e]
        raw_m = taker_mats[(tname, side)][0]
        oos_sp = []
        oos_all_r = []
        oos_day_hit_cnt = np.zeros(d_n, dtype=np.int32)
        oos_day_pnl_sum = np.zeros(d_n, dtype=np.float64)
        thr_list = []

        for tr_m, te_m in splits:
            tr_vals = mat[tr_m][:, :][elig[tr_m] & np.isfinite(mat[tr_m])]
            if len(tr_vals) < 100:
                continue
            thr = float(np.percentile(tr_vals, q_pct))
            thr_list.append(thr)
            te_idx = np.where(te_m)[0]
            sp_r = []
            for di in te_idx:
                if tail == "hi":
                    hits = np.where(elig[di] & np.isfinite(mat[di]) & (mat[di] >= thr))[0]
                else:
                    hits = np.where(elig[di] & np.isfinite(mat[di]) & (mat[di] <= thr))[0]
                if len(hits) > 0:
                    rv = raw_m[di, int(hits[0])]
                    if np.isfinite(rv):
                        net = float(rv - COST_HSIM_TAKER)
                        sp_r.append(net)
                        oos_day_hit_cnt[di] += 1
                        oos_day_pnl_sum[di] += net
            if len(sp_r) >= 4:
                oos_sp.append(float(np.mean(sp_r)))
            oos_all_r.extend(sp_r)

        # Deduplicated per-day average across the 5 splits in which each day appears as OOS!
        hit_days = np.where(oos_day_hit_cnt > 0)[0]
        day_oos_net = oos_day_pnl_sum[hit_days] / oos_day_hit_cnt[hit_days]
        h1_v = day_oos_net[h1_mask[hit_days]]
        h2_v = day_oos_net[~h1_mask[hit_days]]
        out.append({
            "feature": fname,
            "tail": tail,
            "q_pct": q_pct,
            "side": "LONG" if side == 1 else "SHORT",
            "template": tname,
            "thr_train_mean": round(float(np.mean(thr_list)), 4) if thr_list else None,
            "thr_train_std": round(float(np.std(thr_list)), 4) if thr_list else None,
            "n_unique_oos_days": int(len(hit_days)),
            "cpcv_pos_splits": int(sum(1 for v in oos_sp if v > 0)),
            "n_valid_splits": len(oos_sp),
            "cpcv_mean_split_oos_3bp": round(float(np.mean(oos_sp)), 2) if oos_sp else None,
            "dedup_day_oos_3bp": round(float(np.mean(day_oos_net)), 2) if len(day_oos_net) else None,
            "h1_oos_3bp": round(float(np.mean(h1_v)), 2) if len(h1_v) >= 5 else None,
            "h2_oos_3bp": round(float(np.mean(h2_v)), 2) if len(h2_v) >= 5 else None,
            "dsr_12": deflated_sharpe_ratio(day_oos_net, n_trials=len(specs)) if len(day_oos_net) >= 10 else 0.0,
        })
    out.sort(key=lambda r: (r["cpcv_pos_splits"], r["dedup_day_oos_3bp"] or -999), reverse=True)
    return out


def _eval_instrument_ortho(args: tuple) -> dict[str, Any]:
    inst_name, exec_s, atr_s, npz_str, use_idx, h1_mask, day_up, splits = args
    with np.load(npz_str, allow_pickle=False) as z:
        panel = {k: z[k] for k in z.files}
    ds, de = panel["day_starts"], panel["day_ends"]
    d_n = len(use_idx)
    max_m = max(int(de[i] - ds[i]) for i in use_idx)
    tpls = tuple(TPL_MAP[k] for k in TPL_NAMES)
    taker_mats = precompute_exit_matrices(panel, use_idx, exec_s, atr_s, templates=tpls)

    s_masks, l_masks, elig = _build_atomic_masks(panel, use_idx, max_m)
    rng = np.random.default_rng(20266200 + (0 if inst_name == "HSImain" else 700))

    # Part A: Strict Fold-Inside Quantile Verification
    fold_inside = _eval_fold_inside_quantiles(panel, use_idx, elig, taker_mats, splits, h1_mask)

    # Part B: Pre-registered Cross-Axis Orthogonal 2F / 3F Votes (distinct axes ONLY, 0 fitted weights!)
    short_axis_map = dict(SHORT_ATOMS)
    long_axis_map = dict(LONG_ATOMS)

    combo_defs: list[tuple[str, int, str, np.ndarray]] = []

    # B1. Short 2F OR-union / 2-of-3 vote / 2F AND-resonance across distinct axes
    s_keys = [k for k, _ in SHORT_ATOMS]
    # Pre-registered clean 2F cross-axis AND resonance (all distinct-axis pairs among top 7 short axes)
    core_s = [
        "A_S_AX1_vol_pcr", "A_S_AX2_dw_div_hi", "A_S_AX3_ah_gap_up",
        "A_S_AX3_sb_outflow", "A_S_AX3_imom30_vpin", "A_S_AX4_vrp20_lo",
        "A_S_AX5_etf3033_disc", "A_S_AX5_etf2800_vpin",
    ]
    for a, b in itertools.combinations(core_s, 2):
        if short_axis_map[a] == short_axis_map[b]:
            continue
        # Union (broad coverage) & Intersection (high conviction)
        combo_defs.append((f"S_AND_{a[4:]}_x_{b[4:]}", -1, "E1_fast_scalp", s_masks[a] & s_masks[b]))
        combo_defs.append((f"S_OR_{a[4:]}_u_{b[4:]}", -1, "E1_fast_scalp", s_masks[a] | s_masks[b]))

    # B2. Pre-registered 3F / 4F Orthogonal Short Vote Bundles (>=1 vote & >=2 votes)
    s_bundle_5ax = [
        "A_S_AX1_vol_pcr", "A_S_AX3_ah_gap_up", "A_S_AX4_vrp20_lo", "A_S_AX5_etf3033_disc", "A_S_AX2_dw_div_hi",
    ]
    s_vote5 = sum(s_masks[k].astype(np.int16) for k in s_bundle_5ax)
    s_bundle_fast = [
        "A_S_AX1_vol_pcr", "A_S_AX3_sb_outflow", "A_S_AX3_imom30_vpin", "A_S_AX5_etf3033_disc", "A_S_AX5_etf2800_vpin",
    ]
    s_vote_fast = sum(s_masks[k].astype(np.int16) for k in s_bundle_fast)
    for tname in ("E1_fast_scalp", "E4_hold_60m", "E5_hold_eod"):
        combo_defs.append((f"S_5AX_VOTE>=1_{tname[:2]}", -1, tname, s_vote5 >= 1))
        combo_defs.append((f"S_5AX_VOTE>=2_{tname[:2]}", -1, tname, s_vote5 >= 2))
        combo_defs.append((f"S_FAST5_VOTE>=1_{tname[:2]}", -1, tname, s_vote_fast >= 1))
        combo_defs.append((f"S_FAST5_VOTE>=2_{tname[:2]}", -1, tname, s_vote_fast >= 2))

    # B3. Pre-registered Orthogonal Long 2F & Vote Bundles
    core_l = [
        "A_L_AX1_charm_lowvr", "A_L_AX2_cbbc_bull_near", "A_L_AX5_roll_lowvr",
        "A_L_AX5_basis_lo_vpin", "A_L_AX6_cap_lt_ew_lunch", "A_L_AX6_open_trin_trend",
    ]
    for a, b in itertools.combinations(core_l, 2):
        if long_axis_map[a] == long_axis_map[b]:
            continue
        combo_defs.append((f"L_OR_{a[4:]}_u_{b[4:]}", +1, "E5_hold_eod", l_masks[a] | l_masks[b]))
    l_vote4 = sum(
        l_masks[k].astype(np.int16)
        for k in ("A_L_AX1_charm_lowvr", "A_L_AX2_cbbc_bull_near", "A_L_AX5_roll_lowvr", "A_L_AX6_open_trin_trend")
    )
    l_vote_fast = sum(
        l_masks[k].astype(np.int16)
        for k in ("A_L_AX5_basis_lo_vpin", "A_L_AX5_roll_lowvr", "A_L_AX6_cap_lt_ew_lunch", "A_L_AX2_cbbc_bull_near")
    )
    for tname in ("E1_fast_scalp", "E4_hold_60m", "E5_hold_eod"):
        combo_defs.append((f"L_4AX_VOTE>=1_{tname[:2]}", +1, tname, l_vote4 >= 1))
        combo_defs.append((f"L_4AX_VOTE>=2_{tname[:2]}", +1, tname, l_vote4 >= 2))
        combo_defs.append((f"L_FAST4_VOTE>=1_{tname[:2]}", +1, tname, l_vote_fast >= 1))

    n_combo_trials = len(combo_defs)
    combo_results = []
    c_is_cols, c_oos_cols = [], []
    for cname, side, tname, mask in combo_defs:
        rec, iv, ov, _ = _eval_mask_trades(
            mask, taker_mats[(tname, side)][0], splits, h1_mask, day_up, rng,
            n_perm=2000, n_trials_dsr=n_combo_trials,
        )
        if rec is None:
            continue
        rec["name"] = cname
        rec["side"] = "LONG" if side == 1 else "SHORT"
        rec["template"] = tname
        combo_results.append(rec)
        c_is_cols.append(iv)
        c_oos_cols.append(ov)

    combo_pbo = (
        compute_pbo_from_matrix(np.column_stack(c_is_cols), np.column_stack(c_oos_cols))
        if len(c_is_cols) >= 2
        else {"pbo": 1.0, "med_oos_rank": 0.5, "mean_oos_top1": 0.0}
    )
    combo_results.sort(key=lambda r: (r["dsr"], r["pos_splits"], r["mean_3bp"]), reverse=True)

    # -----------------------------------------------------------------------
    # Part C: Strictly Pre-Registered Long-Short Symmetric Portfolios (ONLY 8 Portfolios -> tiny M=8!)
    # Each day runs active Long legs and Short legs independently (1 trade max per leg, equal weight across active legs)
    # -----------------------------------------------------------------------
    # Precompute daily PnL & trigger slot for each atomic leg on its native template
    atom_specs_ls: list[tuple[str, int, str, np.ndarray]] = [
        # Short legs (5 orthogonal axes)
        ("S_AX1_vol_pcr", -1, "E1_fast_scalp", s_masks["A_S_AX1_vol_pcr"]),
        ("S_AX3_ah_gap", -1, "E5_hold_eod", s_masks["A_S_AX3_ah_gap_up"]),
        ("S_AX3_sb_out", -1, "E1_fast_scalp", s_masks["A_S_AX3_sb_outflow"]),
        ("S_AX3_imom_vpin", -1, "E4_hold_60m", s_masks["A_S_AX3_imom30_vpin"]),
        ("S_AX4_vrp20", -1, "E5_hold_eod", s_masks["A_S_AX4_vrp20_lo"]),
        ("S_AX5_3033_disc", -1, "E1_fast_scalp", s_masks["A_S_AX5_etf3033_disc"]),
        ("S_AX5_2800_vpin", -1, "E1_fast_scalp", s_masks["A_S_AX5_etf2800_vpin"]),
        ("S_AX2_dw_div", -1, "E5_hold_eod", s_masks["A_S_AX2_dw_div_hi"]),
        # Long legs (4 orthogonal axes)
        ("L_AX5_roll_lowvr", +1, "E5_hold_eod", l_masks["A_L_AX5_roll_lowvr"]),
        ("L_AX5_basis_vpin", +1, "E1_fast_scalp", l_masks["A_L_AX5_basis_lo_vpin"]),
        ("L_AX2_cbbc_near", +1, "E5_hold_eod", l_masks["A_L_AX2_cbbc_bull_near"]),
        ("L_AX1_charm_lowvr", +1, "E5_hold_eod", l_masks["A_L_AX1_charm_lowvr"]),
        ("L_AX6_cap_ew_lunch", +1, "E4_hold_60m", l_masks["A_L_AX6_cap_lt_ew_lunch"]),
        ("L_AX6_trin_trend", +1, "E2_swing_trail", l_masks["A_L_AX6_open_trin_trend"]),
    ]

    leg_cache: dict[str, tuple[int, str, np.ndarray, np.ndarray, np.ndarray]] = {}
    for lname, side, tname, mask in atom_specs_ls:
        raw_m = taker_mats[(tname, side)][0]
        has = mask.any(axis=1)
        dh = np.where(has)[0]
        mh = np.argmax(mask[dh], axis=1)
        rf = raw_m[dh, mh]
        ok = np.isfinite(rf)
        dh, mh = dh[ok], mh[ok]
        net = rf[ok] - COST_HSIM_TAKER
        dpnl = np.full(d_n, np.nan, dtype=np.float64)
        dslot = np.full(d_n, -1, dtype=np.int32)
        dpnl[dh] = net
        dslot[dh] = mh
        leg_cache[lname] = (side, tname, dpnl, dslot, raw_m)

    portfolios_spec: list[tuple[str, list[str], list[str]]] = [
        (
            "P1_CORE_4S_4L_BALANCED",
            ["S_AX1_vol_pcr", "S_AX3_ah_gap", "S_AX5_3033_disc", "S_AX3_imom_vpin"],
            ["L_AX5_roll_lowvr", "L_AX5_basis_vpin", "L_AX2_cbbc_near", "L_AX6_trin_trend"],
        ),
        (
            "P2_FAST_SCALP_LS",
            ["S_AX1_vol_pcr", "S_AX3_sb_out", "S_AX5_3033_disc", "S_AX5_2800_vpin"],
            ["L_AX5_basis_vpin", "L_AX6_cap_ew_lunch", "L_AX6_trin_trend"],
        ),
        (
            "P3_DERIV_PURE_LS",
            ["S_AX1_vol_pcr", "S_AX4_vrp20", "S_AX2_dw_div", "S_AX5_3033_disc"],
            ["L_AX1_charm_lowvr", "L_AX2_cbbc_near", "L_AX5_roll_lowvr"],
        ),
        (
            "P4_ULTRA_ORTHO_3S_3L",
            ["S_AX1_vol_pcr", "S_AX3_ah_gap", "S_AX5_3033_disc"],
            ["L_AX5_roll_lowvr", "L_AX2_cbbc_near", "L_AX1_charm_lowvr"],
        ),
        (
            "P5_ALL_8S_6L_EQUAL",
            ["S_AX1_vol_pcr", "S_AX3_ah_gap", "S_AX3_sb_out", "S_AX3_imom_vpin", "S_AX4_vrp20", "S_AX5_3033_disc", "S_AX5_2800_vpin", "S_AX2_dw_div"],
            ["L_AX5_roll_lowvr", "L_AX5_basis_vpin", "L_AX2_cbbc_near", "L_AX1_charm_lowvr", "L_AX6_cap_ew_lunch", "L_AX6_trin_trend"],
        ),
        (
            "P6_SHORT_ONLY_5AX",
            ["S_AX1_vol_pcr", "S_AX3_ah_gap", "S_AX3_imom_vpin", "S_AX4_vrp20", "S_AX5_3033_disc"],
            [],
        ),
        (
            "P7_LONG_ONLY_4AX",
            [],
            ["L_AX5_roll_lowvr", "L_AX5_basis_vpin", "L_AX2_cbbc_near", "L_AX1_charm_lowvr", "L_AX6_trin_trend"],
        ),
        (
            "P8_VPIN_REGIME_LS",
            ["S_AX3_imom_vpin", "S_AX5_2800_vpin", "S_AX1_vol_pcr"],
            ["L_AX5_basis_vpin", "L_AX5_roll_lowvr", "L_AX6_cap_ew_lunch"],
        ),
    ]

    p_is_cols, p_oos_cols = [], []
    port_reports = []
    port_daily_series: list[np.ndarray] = []
    n_ports = len(portfolios_spec)

    for pname, s_legs, l_legs in portfolios_spec:
        all_legs = s_legs + l_legs
        # Active-day equal-weight return across firing legs on day d (strictly causal: each leg sized 1/K_total_legs or 1/K_active)
        # Use FIXED 1/len(all_legs) notional per leg (strictly causal! No knowing ahead how many legs fire later in day!)
        # Wait: report BOTH fixed-per-leg-notional (strictly causal!) and per-trade average across all leg trades!
        trade_pnls = []
        trade_days = []
        trade_sides = []
        day_sum = np.zeros(d_n, dtype=np.float64)
        day_cnt = np.zeros(d_n, dtype=np.int32)

        for lname in all_legs:
            side, _, dpnl, _, _ = leg_cache[lname]
            ok = np.isfinite(dpnl)
            for di in np.where(ok)[0]:
                v = float(dpnl[di])
                trade_pnls.append(v)
                trade_days.append(int(di))
                trade_sides.append(side)
                day_sum[di] += v
                day_cnt[di] += 1

        # Strictly causal daily PnL: fixed risk weight = 1 / 3.0 per leg (capped at 1x per leg, never looks ahead at day's total fires)
        # Normalize to "per active day average leg bp" ONLY for reporting; for daily Sharpe & DSR use fixed unit = day_sum / max(len(all_legs)/3, 1)
        scale_div = max(len(all_legs) / 3.0, 1.0)
        active_d = np.where(day_cnt > 0)[0]
        daily_fixed_all = day_sum / scale_div  # shape [d_n], 0 on non-active days (strictly causal!)
        daily_active = daily_fixed_all[active_d]
        tr_arr = np.array(trade_pnls, dtype=np.float64)
        td_arr = np.array(trade_days, dtype=np.int32)

        # CPCV 15 splits on strictly causal daily_fixed_all
        is_v = np.full(len(splits), np.nan)
        oos_v = np.full(len(splits), np.nan)
        for si_s, (tr_m, te_m) in enumerate(splits):
            is_v[si_s] = float(np.mean(daily_fixed_all[tr_m]))
            oos_v[si_s] = float(np.mean(daily_fixed_all[te_m]))
        p_is_cols.append(is_v)
        p_oos_cols.append(oos_v)

        # Exact B=2000 shared-day-permutation across all legs simultaneously (preserves cross-leg same-day covariance!)
        obs_trade_mean = float(np.mean(tr_arr))
        obs_daily_mean = float(np.mean(daily_fixed_all))
        ge = 0
        for _ in range(2000):
            perm = rng.permutation(d_n)
            tot = 0.0
            cnt = 0
            for lname in all_legs:
                _, _, _, dslot, raw_m = leg_cache[lname]
                dh_l = np.where(dslot >= 0)[0]
                mh_l = dslot[dh_l]
                pd = perm[dh_l]
                pv = raw_m[pd, mh_l] - COST_HSIM_TAKER
                okpv = np.isfinite(pv)
                if np.any(okpv):
                    tot += float(np.sum(pv[okpv]))
                    cnt += int(np.sum(okpv))
            if cnt > 0 and (tot / cnt) >= obs_trade_mean:
                ge += 1
        p_slot = (ge + 1) / 2001.0

        h1_d = daily_fixed_all[h1_mask]
        h2_d = daily_fixed_all[~h1_mask]
        up_d = daily_fixed_all[day_up]
        dn_d = daily_fixed_all[~day_up]
        lt2_d = float(np.mean(np.sort(daily_fixed_all)[:-2]))
        sd_d = float(np.std(daily_fixed_all, ddof=1))
        ann_sr = (obs_daily_mean / sd_d * np.sqrt(252.0)) if sd_d > 1e-9 else 0.0

        # Correlation between Long book and Short book daily PnL
        s_day = np.zeros(d_n)
        l_day = np.zeros(d_n)
        for ln in s_legs:
            v = leg_cache[ln][2]
            s_day += np.where(np.isfinite(v), v, 0.0)
        for ln in l_legs:
            v = leg_cache[ln][2]
            l_day += np.where(np.isfinite(v), v, 0.0)
        ls_corr = (
            round(float(np.corrcoef(s_day, l_day)[0, 1]), 3)
            if (len(s_legs) > 0 and len(l_legs) > 0 and np.std(s_day) > 1e-9 and np.std(l_day) > 1e-9)
            else None
        )

        port_daily_series.append(daily_fixed_all)
        port_reports.append({
            "portfolio": pname,
            "n_short_legs": len(s_legs),
            "n_long_legs": len(l_legs),
            "s_legs": s_legs,
            "l_legs": l_legs,
            "total_leg_trades": int(len(tr_arr)),
            "active_days": int(len(active_d)),
            "long_trade_frac": round(float(np.mean(np.array(trade_sides) > 0)), 3),
            "mean_per_trade_3bp": round(obs_trade_mean, 2),
            "mean_daily_fixed_3bp": round(obs_daily_mean, 2),
            "cum_daily_fixed_bp": round(float(np.sum(daily_fixed_all)), 1),
            "ann_sharpe": round(float(ann_sr), 2),
            "lt2_daily_3bp": round(lt2_d, 2),
            "pos_splits": int(np.sum(oos_v > 0)),
            "cpcv_mean_oos_daily_3bp": round(float(np.mean(oos_v)), 2),
            "h1_daily_3bp": round(float(np.mean(h1_d)), 2),
            "h2_daily_3bp": round(float(np.mean(h2_d)), 2),
            "up_daily_3bp": round(float(np.mean(up_d)), 2),
            "dn_daily_3bp": round(float(np.mean(dn_d)), 2),
            "ls_book_corr": ls_corr,
            "p_slot_2000": round(p_slot, 4),
            "dsr_daily_m8": deflated_sharpe_ratio(daily_fixed_all, n_trials=n_ports),
            "dsr_daily_m100": deflated_sharpe_ratio(daily_fixed_all, n_trials=100),
            "dsr_daily_m1520": deflated_sharpe_ratio(daily_fixed_all, n_trials=1520),
            "dsr_daily_m5416": deflated_sharpe_ratio(daily_fixed_all, n_trials=5416),
            "dsr_trade_m8": deflated_sharpe_ratio(tr_arr, n_trials=n_ports),
            "dsr_trade_m100": deflated_sharpe_ratio(tr_arr, n_trials=100),
            "dsr_trade_m1520": deflated_sharpe_ratio(tr_arr, n_trials=1520),
            "dsr_trade_m5416": deflated_sharpe_ratio(tr_arr, n_trials=5416),
        })

    # Compute empirical cross-portfolio daily SR variance (Bailey & Lopez de Prado 2014 Eq. 8)
    port_srs = np.array([
        float(np.mean(s) / np.std(s, ddof=1)) if float(np.std(s, ddof=1)) > 1e-12 else 0.0
        for s in port_daily_series
    ], dtype=np.float64)
    emp_sr_var = float(np.var(port_srs, ddof=1)) if len(port_srs) >= 2 else None
    for rep, s_arr in zip(port_reports, port_daily_series):
        rep["dsr_daily_m8_emp_var"] = deflated_sharpe_ratio(s_arr, n_trials=n_ports, sr_var=emp_sr_var)
        rep["emp_cross_port_sr_sd"] = round(float(np.sqrt(emp_sr_var)), 5) if emp_sr_var is not None else None

    port_pbo = compute_pbo_from_matrix(np.column_stack(p_is_cols), np.column_stack(p_oos_cols))
    port_reports.sort(key=lambda r: (r["dsr_daily_m8_emp_var"], r["ann_sharpe"]), reverse=True)

    return {
        "instrument": inst_name,
        "part_a_fold_inside_quantiles": fold_inside,
        "part_b_ortho_combos_pbo": combo_pbo,
        "part_b_n_combos": len(combo_results),
        "part_b_top_combos": combo_results[:25],
        "part_c_portfolios_pbo": port_pbo,
        "part_c_portfolios": port_reports,
    }


def main() -> None:
    t0 = time.time()
    meta = json.loads(META_PATH.read_text(encoding="utf-8"))
    dates: list[str] = meta["dates"]
    with np.load(NPZ_PATH, allow_pickle=False) as z:
        panel = {k: z[k] for k in z.files}
    ds, de = panel["day_starts"], panel["day_ends"]
    use_idx = [i for i, d in enumerate(dates) if d >= V5_START]
    use_dates = [dates[i] for i in use_idx]
    d_n = len(use_idx)

    h1_mask = np.array([d <= H1_END for d in use_dates], dtype=np.bool_)
    day_up = np.zeros(d_n, dtype=np.bool_)
    for r, di in enumerate(use_idx):
        s, e = int(ds[di]), int(de[di])
        day_up[r] = bool(panel["hsi_close"][e - 1] > panel["hsi_open"][s])
    splits = make_cpcv_splits(d_n, n_blocks=6, k_test=2, embargo=3)

    jobs = [
        ("HSImain", "hsim", "hsi", str(NPZ_PATH), use_idx, h1_mask, day_up, splits),
        ("HTImain", "htim", "hstech", str(NPZ_PATH), use_idx, h1_mask, day_up, splits),
    ]
    results = {}
    with ProcessPoolExecutor(max_workers=min(2, os.cpu_count() or 2)) as pool:
        for res in pool.map(_eval_instrument_ortho, jobs):
            results[res["instrument"]] = res

    for inst_name in ("HSImain", "HTImain"):
        r = results[inst_name]
        print(f"\n================ {inst_name} ORTHO & LONG-SHORT ================")
        print(f"Part B Combos PBO={r['part_b_ortho_combos_pbo']} | Part C Portfolios PBO={r['part_c_portfolios_pbo']}")
        print("  [Part A Fold-Inside Top 6]:")
        for a in r["part_a_fold_inside_quantiles"][:6]:
            print(f"    {a['feature']:24s} {a['side']:5s} {a['template']:14s} sp={a['cpcv_pos_splits']}/{a['n_valid_splits']} oos={a['dedup_day_oos_3bp']} h1/h2={a['h1_oos_3bp']}/{a['h2_oos_3bp']} dsr12={a['dsr_12']}")
        print("  [Part B Top 6 Combos]:")
        for c in r["part_b_top_combos"][:6]:
            print(f"    {c['name']:36s} n={c['n']:3d} sp={c['pos_splits']:2d}/15 mean={c['mean_3bp']:+6.2f} h1/h2={c['h1_3bp']}/{c['h2_3bp']} p={c['p_slot']:.4f} dsr={c['dsr']:.3f}")
        print("  [Part C Long-Short Portfolios]:")
        for p in r["part_c_portfolios"]:
            print(f"    {p['portfolio']:24s} tr={p['total_leg_trades']:3d} days={p['active_days']:3d} sp={p['pos_splits']:2d}/15 "
                  f"tr_bp={p['mean_per_trade_3bp']:+5.2f} d_bp={p['mean_daily_fixed_3bp']:+5.2f} SR={p['ann_sharpe']:+5.2f} "
                  f"H1/H2={p['h1_daily_3bp']:+.1f}/{p['h2_daily_3bp']:+.1f} UP/DN={p['up_daily_3bp']:+.1f}/{p['dn_daily_3bp']:+.1f} "
                  f"p={p['p_slot_2000']:.4f} DSR_d8={p['dsr_daily_m8']:.3f} DSR_d100={p['dsr_daily_m100']:.3f}")

    payload = {
        "vm": "V5_W2_ORTHO_COMBO",
        "window": f"{use_dates[0]}..{use_dates[-1]}",
        "n_days": d_n,
        "elapsed_sec": round(time.time() - t0, 1),
        "instruments": results,
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nDONE V5_W2_ORTHO_COMBO in {time.time() - t0:.1f}s -> {OUT_JSON}")


if __name__ == "__main__":
    main()
