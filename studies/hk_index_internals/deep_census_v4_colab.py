"""V4 Deep Institutional Derivatives-Trader Census & Pure-Local Miner (DEV-Only, Colab 8-Core).

Physically air-gapped on DEV (2026-01-16 .. 2026-06-15, 99d): ZERO sealed dates exist in input.
ZERO US macro directional factors (DXY/NQ/VIX/USDCNY excluded) — 100% pure local HK trader
microstructure, deep Arms/breadth, real HSImain/HTImain futures volume/CVD/Wyckoff,
Market Profile/ONH/ONL/PDH/PDL/OR30/IB, MTF 5m/15m tape, 3-pillar sector rotation, and HKEX derivatives.

Three passes:
  Pass 1: Exhaustive single-indicator deep census (57 mechanisms x BOTH sides x 5 conservative 1m exits)
  Pass 2: Exhaustive cross-family 2-factor confluence search (fam_i != fam_j) + 3-fold OOF + Westfall-Young FWER
  Pass 3: Pure-local 6-family Regime-Invariant Voting Ensemble (3-fold OOF CV, Up-Day/Down-Day balanced)
"""
from __future__ import annotations

import json
import os
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from studies.hk_index_internals.ensemble_features import (
    EXIT_TEMPLATES,
    precompute_exit_matrices,
)

DEV_NPZ_DEFAULT = Path(".cache/hk_index_internals/panel_v4_deep_dev_only.npz")
DEV_META_DEFAULT = Path(".cache/hk_index_internals/panel_v4_deep_dev_only_meta.json")
OUT_JSON_DEFAULT = Path("studies/hk_index_internals/reports/v4_deep_dev_results.json")

DEV_START = "2026-01-16"
DEV_END = "2026-06-15"
COST_CASH_BP = 6.0
COST_STRESS_BP = 12.0
COST_FUT_BP = 3.0


@dataclass(frozen=True)
class DeepCond:
    cid: str
    family: str
    desc: str


def build_deep_conditions_matrix(
    days: list[dict[str, np.ndarray]],
    elig_mask: np.ndarray,
) -> tuple[list[DeepCond], np.ndarray]:
    """Evaluate all 57 pure-local institutional conditions -> bool matrix (C, D, M)."""
    d_n, m_n = elig_mask.shape
    specs: list[DeepCond] = [
        # Family A: Deep Arms & Breadth Dynamics (13)
        DeepCond("A01_arms_hid_acc", "A_breadth", "Arms Hidden Accum (ADD<=-0.10 & TRIN<=0.85)"),
        DeepCond("A02_arms_hid_dis", "A_breadth", "Arms Hidden Distrib (ADD>=+0.10 & TRIN>=1.25)"),
        DeepCond("A03_ltrin_turn_dn", "A_breadth", "log(TRIN) High Turning Down (ma15>=0.35 & slope15<=-0.15)"),
        DeepCond("A04_ltrin_turn_up", "A_breadth", "log(TRIN) Low Turning Up (ma15<=-0.45 & slope15>=0.15)"),
        DeepCond("A05_trin_panic", "A_breadth", "HK High TRIN Panic (TRIN>=1.5 & ADD<=-0.20)"),
        DeepCond("A06_ctick_bdiv60", "A_breadth", "60m Cum-TICK Bull Divergence (>=+0.30)"),
        DeepCond("A07_ctick_sdiv60", "A_breadth", "60m Cum-TICK Bear Divergence (<=-0.35)"),
        DeepCond("A08_mcclellan_os", "A_breadth", "Intraday McClellan Oversold (<=-0.04)"),
        DeepCond("A09_mcclellan_ob", "A_breadth", "Intraday McClellan Overbought (>=+0.03)"),
        DeepCond("A10_zweig_up30", "A_breadth", "Zweig 30m Breadth Thrust Up (>=+0.06)"),
        DeepCond("A11_zweig_dn30", "A_breadth", "Zweig 30m Breadth Thrust Dn (<=-0.06)"),
        DeepCond("A12_lowry_85up", "A_breadth", "Lowry >=85% Up Dollar Volume"),
        DeepCond("A13_lowry_85dn", "A_breadth", "Lowry >=85% Down Dollar Volume"),
        # Family B: Real Futures Volume Microstructure (HSImain / HTImain) (10)
        DeepCond("B01_vwap_z_m16", "B_futvol", "HSImain Real VWAP Band <= -1.6 sigma"),
        DeepCond("B02_vwap_z_p16", "B_futvol", "HSImain Real VWAP Band >= +1.6 sigma"),
        DeepCond("B03_cvd_bdiv60", "B_futvol", "HSImain 60m CVD Bull Absorption Div (>=+0.35)"),
        DeepCond("B04_cvd_sdiv60", "B_futvol", "HSImain 60m CVD Bear Distrib Div (<=-0.35)"),
        DeepCond("B05_wyckoff_bull", "B_futvol", "HSImain Wyckoff High-RVOL Lower-Wick Absorption"),
        DeepCond("B06_wyckoff_bear", "B_futvol", "HSImain Wyckoff High-RVOL Upper-Wick Upthrust"),
        DeepCond("B07_rvol_surge_up", "B_futvol", "HSImain Slot-RVOL5 >= 1.8 & CVD >= +0.05"),
        DeepCond("B08_rvol_surge_dn", "B_futvol", "HSImain Slot-RVOL5 >= 1.8 & CVD <= -0.05"),
        DeepCond("B09_htim_lead_up", "B_futvol", "HTImain Leads HSImain Up 15m (>=+18bp)"),
        DeepCond("B10_htim_lead_dn", "B_futvol", "HTImain Leads HSImain Dn 15m (<=-18bp)"),
        # Family C: Auction Market Theory / Market Profile / Key Liquidity Sweeps (14)
        DeepCond("C01_mp80_up", "C_profile", "Market Profile 80% Rule Up (Open<VAL -> Re-enter VA)"),
        DeepCond("C02_mp80_dn", "C_profile", "Market Profile 80% Rule Dn (Open>VAH -> Re-enter VA)"),
        DeepCond("C03_onl_reclaim", "C_profile", "Overnight Low (ONL) Stop-Run Sweep & Reclaim"),
        DeepCond("C04_onh_fail", "C_profile", "Overnight High (ONH) Stop-Run Sweep & Fail"),
        DeepCond("C05_pdl_reclaim", "C_profile", "Prev-Day Low (PDL) Sweep & Reclaim"),
        DeepCond("C06_pdh_fail", "C_profile", "Prev-Day High (PDH) Sweep & Fail"),
        DeepCond("C07_or30_fail_dn", "C_profile", "OR30 Failed Breakdown Reclaim"),
        DeepCond("C08_or30_fail_up", "C_profile", "OR30 Failed Breakout Rejection"),
        DeepCond("C09_ib_nar_brkup", "C_profile", "Narrow IB (<=0.45 ATR) Upside Breakout"),
        DeepCond("C10_ib_nar_brkdn", "C_profile", "Narrow IB (<=0.45 ATR) Downside Breakout"),
        DeepCond("C11_ib_fail_dn", "C_profile", "IB60 Failed Breakdown Fade"),
        DeepCond("C12_ib_fail_up", "C_profile", "IB60 Failed Breakout Fade"),
        DeepCond("C13_lunch_gap_dn", "C_profile", "HK 13:00 Lunch-Reopen Gap Down (<=-6bp)"),
        DeepCond("C14_lunch_gap_up", "C_profile", "HK 13:00 Lunch-Reopen Gap Up (>=+6bp)"),
        # Family D: Multi-Timeframe 5m/15m Tape Patterns (6)
        DeepCond("D01_15m_rsi6_os", "D_mtf", "Connors 15m RSI-6 <= 15 Oversold"),
        DeepCond("D02_15m_rsi6_ob", "D_mtf", "Connors 15m RSI-6 >= 85 Overbought"),
        DeepCond("D03_15m_consec_dn", "D_mtf", "Raschke >=3 Consecutive Red 15m Bars"),
        DeepCond("D04_15m_consec_up", "D_mtf", "Raschke >=3 Consecutive Green 15m Bars"),
        DeepCond("D05_5m_rev_bull", "D_mtf", "High-RVOL 5m Outside Bull Reversal"),
        DeepCond("D06_5m_rev_bear", "D_mtf", "High-RVOL 5m Outside Bear Reversal"),
        # Family E: HK 3-Pillar 1m Sector Rotation (6)
        DeepCond("E01_tech_lead_up", "E_sector", "Tech-12 Leads Fin-9 Up 15m (>=+25bp)"),
        DeepCond("E02_tech_lag_dn", "E_sector", "Tech-12 Lags Fin-9 Dn 15m (<=-25bp)"),
        DeepCond("E03_tech_stretch_dn", "E_sector", "Tech-12 Stretched Below Fin-9 (<=-130bp)"),
        DeepCond("E04_tech_stretch_up", "E_sector", "Tech-12 Stretched Above Fin-9 (>=+130bp)"),
        DeepCond("E05_3pillar_up", "E_sector", "All 3 HK Pillars (Tech+Fin+SOE) Surge 15m"),
        DeepCond("E06_3pillar_dn", "E_sector", "All 3 HK Pillars (Tech+Fin+SOE) Drop 15m"),
        # Family F: Official HKEX Derivatives & Cash/Futures Structure (10)
        DeepCond("F01_hsio_neg_gex", "F_deriv", "HSIO Near-Term Negative GEX (Dealer Short Gamma)"),
        DeepCond("F02_hsio_pos_gex", "F_deriv", "HSIO Near-Term Positive GEX (Dealer Long Gamma)"),
        DeepCond("F03_hsio_high_iv", "F_deriv", "HSIO T-1 ATM IV >= 24%"),
        DeepCond("F04_cbbc_bear_wall", "F_deriv", "CBBC Near Bear Kill-Zone Heavy (imb<=-0.35)"),
        DeepCond("F05_cbbc_bull_wall", "F_deriv", "CBBC Near Bull Kill-Zone Heavy (imb>=+0.35)"),
        DeepCond("F06_basis_up15", "F_deriv", "HSImain Basis Jump 15m (>=+12bp)"),
        DeepCond("F07_basis_dn15", "F_deriv", "HSImain Basis Dump 15m (<=-12bp)"),
        DeepCond("F08_ah_gap_dn", "F_deriv", "Overnight T+1 Futures Selloff (<=-45bp)"),
        DeepCond("F09_ah_gap_up", "F_deriv", "Overnight T+1 Futures Rally (>=+45bp)"),
        DeepCond("F10_sb_inflow", "F_deriv", "T-1 Southbound Strong Net Buy (z10>=+0.8)"),
        DeepCond("F11_cbbc_bear_ko", "F_deriv", "Live Intraday CBBC Bear Knockout Cascade (15m>0)"),
        DeepCond("F12_cbbc_bull_ko", "F_deriv", "Live Intraday CBBC Bull Knockout Cascade (15m>0)"),
    ]
    c_n = len(specs)
    mat = np.zeros((c_n, d_n, m_n), dtype=np.bool_)

    for di, day in enumerate(days):
        m = len(day["hhmm"])
        hh = day["hhmm"]

        def g(k: str) -> np.ndarray:
            return day[k]

        b_bp = g("hsim_basis_bp")
        b_chg15 = np.full(m, np.nan, dtype=np.float64)
        if m > 15:
            b_chg15[15:] = b_bp[15:] - b_bp[:-15]

        conds = [
            # A
            g("arms_hidden_accum") > 0.5,
            g("arms_hidden_distrib") > 0.5,
            (g("log_trin_ma15") >= 0.35) & (g("log_trin_slope15") <= -0.15),
            (g("log_trin_ma15") <= -0.45) & (g("log_trin_slope15") >= 0.15),
            (g("trin_dvol") >= 1.5) & (g("add_ratio") <= -0.20),
            g("cum_tick_div60") >= 0.30,
            g("cum_tick_div60") <= -0.35,
            g("mcclellan_intra") <= -0.04,
            g("mcclellan_intra") >= 0.03,
            g("zweig_thrust30") >= 0.06,
            g("zweig_thrust30") <= -0.06,
            g("lowry_uvol_frac") >= 0.85,
            g("lowry_uvol_frac") <= 0.15,
            # B
            g("hsim_vwap_z") <= -1.6,
            g("hsim_vwap_z") >= 1.6,
            g("hsim_cvd_div60") >= 0.35,
            g("hsim_cvd_div60") <= -0.35,
            g("hsim_wyckoff_bull") > 0.5,
            g("hsim_wyckoff_bear") > 0.5,
            (g("hsim_rvol5") >= 1.8) & (g("hsim_cvd_ratio") >= 0.05),
            (g("hsim_rvol5") >= 1.8) & (g("hsim_cvd_ratio") <= -0.05),
            g("htim_lead_hsim_15m") >= 18.0,
            g("htim_lead_hsim_15m") <= -18.0,
            # C
            g("hsim_mp80_up") > 0.5,
            g("hsim_mp80_dn") > 0.5,
            g("hsim_onl_sweep_reclaim") > 0.5,
            g("hsim_onh_sweep_fail") > 0.5,
            g("hsim_pdl_sweep_reclaim") > 0.5,
            g("hsim_pdh_sweep_fail") > 0.5,
            g("hsim_or30_fail_dn") > 0.5,
            g("hsim_or30_fail_up") > 0.5,
            (g("hsim_ib_width_atr") <= 0.45) & (g("hsim_ib_brk_up") > 0.5),
            (g("hsim_ib_width_atr") <= 0.45) & (g("hsim_ib_brk_dn") > 0.5),
            g("hsim_ib_fail_dn") > 0.5,
            g("hsim_ib_fail_up") > 0.5,
            (g("hsim_lunch_gap_bp") <= -6.0) & (hh >= 1300) & (hh <= 1330),
            (g("hsim_lunch_gap_bp") >= 6.0) & (hh >= 1300) & (hh <= 1330),
            # D
            g("hsim_15m_rsi6") <= 15.0,
            g("hsim_15m_rsi6") >= 85.0,
            g("hsim_15m_consec") <= -3.0,
            g("hsim_15m_consec") >= 3.0,
            g("hsim_5m_rev_bull") > 0.5,
            g("hsim_5m_rev_bear") > 0.5,
            # E
            g("sec_tech_minus_fin_15m") >= 25.0,
            g("sec_tech_minus_fin_15m") <= -25.0,
            g("sec_tech_minus_fin_bp") <= -130.0,
            g("sec_tech_minus_fin_bp") >= 130.0,
            g("sec_3pillar_agree") > 0.5,
            g("sec_3pillar_agree") < -0.5,
            # F
            g("hsio_near_gex") < 0.0,
            g("hsio_near_gex") > 0.0,
            g("t1_hsio_atm_iv") >= 0.24,
            g("cbbc_near_imb") <= -0.35,
            g("cbbc_near_imb") >= 0.35,
            b_chg15 >= 12.0,
            b_chg15 <= -12.0,
            g("hsim_ah_ret_bp") <= -45.0,
            g("hsim_ah_ret_bp") >= 45.0,
            g("t1_sb_net_z10") >= 0.8,
            g("cbbc_bear_killed_15m") > 0.0,
            g("cbbc_bull_killed_15m") > 0.0,
        ]
        assert len(conds) == c_n
        el = elig_mask[di, :m]
        for ci, c_arr in enumerate(conds):
            mat[ci, di, :m] = c_arr & el

    return specs, mat


def _first_trig_eval(
    fire_dm: np.ndarray,
    hsi_raw: np.ndarray,
    hsi_mfe: np.ndarray,
    fut_raw: np.ndarray,
    etf_raw: np.ndarray,
    tech_raw: np.ndarray,
    fold_ids: np.ndarray,
    day_up: np.ndarray,
    n_perm: int = 0,
    rng: np.random.Generator | None = None,
    elig_mask: np.ndarray | None = None,
) -> dict[str, Any]:
    """Evaluate first-trigger-per-day boolean mask (D, M) on precomputed exit matrices."""
    has = fire_dm.any(axis=1)
    d_idx = np.where(has)[0]
    n = int(len(d_idx))
    if n == 0:
        return {"n": 0, "mean_hsi_6bp": -999.0}
    m_idx = np.argmax(fire_dm[d_idx], axis=1)

    r_hsi = hsi_raw[d_idx, m_idx]
    ok = np.isfinite(r_hsi)
    d_idx, m_idx, r_hsi = d_idx[ok], m_idx[ok], r_hsi[ok]
    n = int(len(d_idx))
    if n == 0:
        return {"n": 0, "mean_hsi_6bp": -999.0}

    net6 = r_hsi - COST_CASH_BP
    net12 = r_hsi - COST_STRESS_BP
    mfe = hsi_mfe[d_idx, m_idx]
    r_fut = fut_raw[d_idx, m_idx]
    r_etf = etf_raw[d_idx, m_idx]
    r_tech = tech_raw[d_idx, m_idx]

    mean6 = float(np.mean(net6))
    sum6 = float(np.sum(net6))
    win6 = float(np.mean(net6 > 0.0))
    gp = float(np.sum(net6[net6 > 0.0]))
    gl = float(-np.sum(net6[net6 < 0.0]))
    pf6 = gp / gl if gl > 1e-9 else (9.99 if gp > 0 else 0.0)
    lt2 = float(np.mean(np.sort(net6)[:-2])) if n > 2 else mean6

    # 3-fold chronological breakdown
    f_means = []
    f_ns = []
    for f in (0, 1, 2):
        fm = fold_ids[d_idx] == f
        f_ns.append(int(np.sum(fm)))
        f_means.append(float(np.mean(net6[fm])) if np.any(fm) else float("nan"))
    pos_folds = sum(1 for x in f_means if np.isfinite(x) and x > 0.0)

    # Regime balance: DEV Up-Days vs Down-Days
    um = day_up[d_idx]
    dm = ~um
    up_n, dn_n = int(np.sum(um)), int(np.sum(dm))
    up_mean = float(np.mean(net6[um])) if up_n > 0 else float("nan")
    dn_mean = float(np.mean(net6[dm])) if dn_n > 0 else float("nan")
    worst_regime = min(
        up_mean if np.isfinite(up_mean) else -999.0,
        dn_mean if np.isfinite(dn_mean) else -999.0,
    )

    p_slot = 1.0
    if n_perm > 0 and rng is not None and elig_mask is not None and n >= 8:
        # Exact time-slot permutation test: keep exact triggered minute-of-day m_idx, resample days without replacement
        d_total = hsi_raw.shape[0]
        obs = mean6
        ge = 0
        for _ in range(n_perm):
            perm_d = rng.choice(d_total, size=n, replace=False)
            vals = hsi_raw[perm_d, m_idx] - COST_CASH_BP
            okp = np.isfinite(vals)
            if np.any(okp) and float(np.mean(vals[okp])) >= obs:
                ge += 1
        p_slot = float((ge + 1) / (n_perm + 1))

    return {
        "n": n,
        "mean_hsi_6bp": round(mean6, 2),
        "mean_hsi_12bp": round(float(np.mean(net12)), 2),
        "sum_hsi_6bp": round(sum6, 1),
        "mean_fut_3bp": round(float(np.nanmean(r_fut - COST_FUT_BP)), 2) if np.any(np.isfinite(r_fut)) else None,
        "mean_2800_6bp": round(float(np.nanmean(r_etf - COST_CASH_BP)), 2) if np.any(np.isfinite(r_etf)) else None,
        "mean_tech_6bp": round(float(np.nanmean(r_tech - COST_CASH_BP)), 2) if np.any(np.isfinite(r_tech)) else None,
        "mean_mfe_bp": round(float(np.nanmean(mfe)), 1),
        "win_6bp": round(win6, 3),
        "pf_6bp": round(min(pf6, 9.99), 2),
        "lt2_6bp": round(lt2, 2),
        "fold_ns": f_ns,
        "fold_means": [round(x, 2) if np.isfinite(x) else None for x in f_means],
        "pos_folds": pos_folds,
        "up_n": up_n,
        "dn_n": dn_n,
        "up_mean_6bp": round(up_mean, 2) if np.isfinite(up_mean) else None,
        "dn_mean_6bp": round(dn_mean, 2) if np.isfinite(dn_mean) else None,
        "worst_regime_6bp": round(worst_regime, 2),
        "p_slot": round(p_slot, 4),
    }


def _pair_worker(args: tuple) -> dict[str, Any]:
    """Worker evaluating all cross-family 2F pairs for a single (template_idx, side_idx)."""
    ti, si, specs_meta, cmat, hsi_r, hsi_m, fut_r, etf_r, tech_r, fold_ids, day_up, elig_mask = args
    tname = EXIT_TEMPLATES[ti]["name"]
    side = +1 if si == 0 else -1
    side_str = "LONG" if side == 1 else "SHORT"
    c_n, d_n, _m_n = cmat.shape

    # Precompute cross-family pair indices
    pairs = [
        (i, j)
        for i in range(c_n)
        for j in range(i + 1, c_n)
        if specs_meta[i][1] != specs_meta[j][1]
    ]

    # Fast vectorized scan across all cross-family pairs
    # First collect all valid candidates (n >= 15, mean6 > 0, all 3 folds >= 3 trades)
    best_all: list[dict[str, Any]] = []
    # Also compute per-fold train scores so we can run true 3-Fold OOF selection!
    pair_day_ret = np.full((len(pairs), d_n), np.nan, dtype=np.float32)
    pair_day_min = np.full((len(pairs), d_n), -1, dtype=np.int16)

    for pi, (i, j) in enumerate(pairs):
        fire = cmat[i] & cmat[j]
        has = fire.any(axis=1)
        n = int(has.sum())
        if n < 12:
            continue
        d_idx = np.where(has)[0]
        m_idx = np.argmax(fire[d_idx], axis=1)
        r = hsi_r[d_idx, m_idx] - COST_CASH_BP
        ok = np.isfinite(r)
        if int(ok.sum()) < 12:
            continue
        d_idx, m_idx, r = d_idx[ok], m_idx[ok], r[ok]
        pair_day_ret[pi, d_idx] = r.astype(np.float32)
        pair_day_min[pi, d_idx] = m_idx.astype(np.int16)

        mean6 = float(np.mean(r))
        if mean6 < 5.0 or len(d_idx) < 15:
            continue
        # Quick 3-fold & regime check before detailed stats
        f0 = r[fold_ids[d_idx] == 0]
        f1 = r[fold_ids[d_idx] == 1]
        f2 = r[fold_ids[d_idx] == 2]
        pos_f = int(len(f0) >= 3 and np.mean(f0) > 0) + int(len(f1) >= 3 and np.mean(f1) > 0) + int(len(f2) >= 3 and np.mean(f2) > 0)
        if pos_f < 3:
            continue
        um = day_up[d_idx]
        if int(um.sum()) < 3 or int((~um).sum()) < 3:
            continue
        if float(np.mean(r[um])) <= -15.0 or float(np.mean(r[~um])) <= -15.0:
            continue
        best_all.append({
            "pi": pi,
            "c1": specs_meta[i][0],
            "f1": specs_meta[i][1],
            "c2": specs_meta[j][0],
            "f2": specs_meta[j][1],
            "mean6_quick": mean6,
            "n_quick": int(len(d_idx)),
        })

    # Re-evaluate top 25 candidates with exact p_slot (B=1000) & full multi-instrument stats
    best_all.sort(key=lambda x: x["mean6_quick"] * np.sqrt(x["n_quick"]), reverse=True)
    rng = np.random.default_rng(20261202 + ti * 100 + si * 10)
    top_detailed = []
    for cand in best_all[:25]:
        pi = cand["pi"]
        i, j = pairs[pi]
        st = _first_trig_eval(
            cmat[i] & cmat[j], hsi_r, hsi_m, fut_r, etf_r, tech_r,
            fold_ids, day_up, n_perm=1000, rng=rng, elig_mask=elig_mask,
        )
        top_detailed.append({
            "template": tname,
            "side": side_str,
            "c1": cand["c1"],
            "f1": cand["f1"],
            "c2": cand["c2"],
            "f2": cand["f2"],
            **st,
        })

    # True 3-Fold Chronological OOF Top-3 Consensus & Pure-Local Family-Capped Voting!
    # In each fold f, select top pairs strictly on train folds != f requiring BOTH train folds positive & regime balanced!
    oof_top1_days = np.full(d_n, np.nan, dtype=np.float64)
    oof_vote_results: dict[int, list[tuple[int, int]]] = {2: [], 3: [], 4: []}
    oof_selected_per_fold: dict[str, list[str]] = {}

    for f_val in (0, 1, 2):
        tr_mask = fold_ids != f_val
        va_mask = fold_ids == f_val
        tr_folds = [x for x in (0, 1, 2) if x != f_val]

        # Score every single condition (for Pass 3 pure-local voting) & every 2F pair (for Pass 2 OOF)
        tr_pair_scores: list[tuple[float, int]] = []
        for pi in range(len(pairs)):
            vals = pair_day_ret[pi]
            tr_ok = tr_mask & np.isfinite(vals)
            nt = int(tr_ok.sum())
            if nt < 10:
                continue
            r_tr = vals[tr_ok]
            m_tr = float(np.mean(r_tr))
            if m_tr <= 5.0:
                continue
            # Both train folds must be positive!
            ok_both = True
            for tf in tr_folds:
                tf_m = (fold_ids == tf) & np.isfinite(vals)
                if int(tf_m.sum()) < 3 or float(np.mean(vals[tf_m])) <= 0.0:
                    ok_both = False
                    break
            if not ok_both:
                continue
            # Regime balance on train folds: neither Up-Days nor Down-Days bleeding > -10bp
            up_m = tr_ok & day_up
            dn_m = tr_ok & (~day_up)
            if int(up_m.sum()) < 2 or int(dn_m.sum()) < 2:
                continue
            if float(np.mean(vals[up_m])) < -10.0 or float(np.mean(vals[dn_m])) < -10.0:
                continue
            sd = float(np.std(r_tr)) + 15.0
            score = (m_tr / sd) * np.sqrt(nt)
            tr_pair_scores.append((score, pi))

        tr_pair_scores.sort(reverse=True)
        if tr_pair_scores:
            best_pi = tr_pair_scores[0][1]
            bi, bj = pairs[best_pi]
            oof_selected_per_fold[f"fold{f_val}_top1"] = [f"{specs_meta[bi][0]}&{specs_meta[bj][0]}"]
            va_vals = pair_day_ret[best_pi]
            va_hit = va_mask & np.isfinite(va_vals)
            oof_top1_days[va_hit] = va_vals[va_hit]

        # Pass 3: Family-Capped Pure-Local Voting Ensemble (max 1 condition per family A..F!)
        best_per_fam: dict[str, tuple[float, int]] = {}
        for ci in range(c_n):
            fam = specs_meta[ci][1]
            # Evaluate single condition on train folds
            fire_tr = cmat[ci, tr_mask]
            has_tr = fire_tr.any(axis=1)
            nt = int(has_tr.sum())
            if nt < 10:
                continue
            tr_d_all = np.where(tr_mask)[0]
            d_hit = tr_d_all[has_tr]
            m_hit = np.argmax(cmat[ci, d_hit], axis=1)
            r_tr = hsi_r[d_hit, m_hit] - COST_CASH_BP
            ok = np.isfinite(r_tr)
            d_hit, r_tr = d_hit[ok], r_tr[ok]
            if len(r_tr) < 10:
                continue
            m_tr = float(np.mean(r_tr))
            if m_tr <= 2.0:
                continue
            # Both train folds positive & neither regime catastrophic
            ok_f = True
            for tf in tr_folds:
                tf_v = r_tr[fold_ids[d_hit] == tf]
                if len(tf_v) < 3 or float(np.mean(tf_v)) <= -2.0:
                    ok_f = False
                    break
            if not ok_f:
                continue
            up_v = r_tr[day_up[d_hit]]
            dn_v = r_tr[~day_up[d_hit]]
            if len(up_v) < 2 or len(dn_v) < 2:
                continue
            if float(np.mean(up_v)) < -15.0 or float(np.mean(dn_v)) < -15.0:
                continue
            sc = (m_tr / (float(np.std(r_tr)) + 15.0)) * np.sqrt(len(r_tr))
            if fam not in best_per_fam or sc > best_per_fam[fam][0]:
                best_per_fam[fam] = (sc, ci)

        chosen_cis = [ci for _sc, ci in sorted(best_per_fam.values(), reverse=True)]
        oof_selected_per_fold[f"fold{f_val}_vote_fams"] = [specs_meta[ci][0] for ci in chosen_cis]
        if len(chosen_cis) >= 2:
            va_ds = np.where(va_mask)[0]
            vote_sum = np.sum(cmat[chosen_cis][:, va_ds, :], axis=0)  # (D_va, M)
            for kv in (2, 3, 4):
                if len(chosen_cis) < kv:
                    continue
                hit_dm = vote_sum >= kv
                for idx_local, d_abs in enumerate(va_ds):
                    if hit_dm[idx_local].any():
                        m_first = int(np.argmax(hit_dm[idx_local]))
                        oof_vote_results[kv].append((int(d_abs), m_first))

    # Summarize OOF Top-1 2F
    oof_top1_ok = np.isfinite(oof_top1_days)
    oof_top1_n = int(oof_top1_ok.sum())
    oof_top1_mean = round(float(np.mean(oof_top1_days[oof_top1_ok])), 2) if oof_top1_n > 0 else None

    # Summarize OOF Family-Capped Pure-Local Voting for K=2,3,4
    vote_summaries = {}
    for kv in (2, 3, 4):
        pts = oof_vote_results[kv]
        if len(pts) < 8:
            vote_summaries[f"K{kv}"] = {"n": len(pts), "mean_hsi_6bp": None}
            continue
        fire_oof = np.zeros((d_n, elig_mask.shape[1]), dtype=np.bool_)
        for d_abs, m_first in pts:
            fire_oof[d_abs, m_first] = True
        vote_summaries[f"K{kv}"] = _first_trig_eval(
            fire_oof, hsi_r, hsi_m, fut_r, etf_r, tech_r,
            fold_ids, day_up, n_perm=1000, rng=rng, elig_mask=elig_mask,
        )

    # Westfall-Young max-stat FWER (B=500 fast exact day-permutation across ALL valid cross-family pairs!)
    # Compare best single 2F pair's t-like score (mean6 * sqrt(n)) against max over all pairs with n>=15 under day shuffle
    fwer_p = 1.0
    if top_detailed:
        # Collect pairs with >=15 hits for WY matrix
        valid_pis = [pi for pi in range(len(pairs)) if int(np.isfinite(pair_day_ret[pi]).sum()) >= 15]
        if valid_pis:
            # Observed max score among 3-fold positive regime-balanced top_detailed[0]
            obs_score = float(top_detailed[0]["mean_hsi_6bp"]) * np.sqrt(top_detailed[0]["n"])
            # Day-level sign/slot permutation: permute which day index maps to which return row!
            sub_m = pair_day_min[valid_pis]  # (P, D)
            has_p = sub_m >= 0
            p_cnt = np.sum(has_p, axis=1).astype(np.float64)
            sqrt_n = np.sqrt(p_cnt)
            # Precompute flat arrays for fast gather
            p_rows, p_days = np.where(has_p)
            p_mins = sub_m[p_rows, p_days]
            n_wy = 500
            ge_wy = 0
            for _ in range(n_wy):
                perm = rng.permutation(d_n)
                r_perm = hsi_r[perm[p_days], p_mins] - COST_CASH_BP
                r_perm = np.nan_to_num(r_perm, nan=0.0)
                sums = np.bincount(p_rows, weights=r_perm, minlength=len(valid_pis))
                sc_max = float(np.max((sums / p_cnt) * sqrt_n))
                if sc_max >= obs_score:
                    ge_wy += 1
            fwer_p = round(float((ge_wy + 1) / (n_wy + 1)), 4)

    return {
        "template": tname,
        "side": side_str,
        "n_pairs_tested": len(pairs),
        "n_pass_3fold_regime": len(best_all),
        "wy_fwer_p_top1": fwer_p,
        "top_2f_pairs": top_detailed[:10],
        "oof_top1_2f": {"n": oof_top1_n, "mean_hsi_6bp": oof_top1_mean},
        "oof_pure_local_vote": vote_summaries,
        "oof_selected_per_fold": oof_selected_per_fold,
    }


def _precomp_one_series(args: tuple) -> tuple[str, dict[tuple[str, int], tuple[np.ndarray, np.ndarray, np.ndarray]]]:
    npz_path_str, dev_idx, exec_s, atr_s = args
    with np.load(npz_path_str, allow_pickle=False) as z:
        panel = {k: z[k] for k in z.files}
    return exec_s, precompute_exit_matrices(panel, dev_idx, exec_series=exec_s, atr_series=atr_s)


def run_v4_deep_census(
    npz_path: Path = DEV_NPZ_DEFAULT,
    meta_path: Path = DEV_META_DEFAULT,
    out_json: Path = OUT_JSON_DEFAULT,
) -> dict[str, Any]:
    t0 = time.time()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    dates: list[str] = meta["dates"]
    # Strict air-gap verification
    assert max(dates) <= DEV_END, f"SAFETY VIOLATION: sealed date {max(dates)} found in DEV panel!"

    with np.load(npz_path, allow_pickle=False) as z:
        arrs = {k: z[k] for k in z.files}

    ds, de = arrs["day_starts"], arrs["day_ends"]
    dev_idx = [i for i, d in enumerate(dates) if DEV_START <= d <= DEV_END]
    dev_dates = [dates[i] for i in dev_idx]
    d_n = len(dev_idx)

    days: list[dict[str, np.ndarray]] = []
    max_m = 0
    for i in dev_idx:
        s, e = int(ds[i]), int(de[i])
        max_m = max(max_m, e - s)
        days.append({k: v[s:e] for k, v in arrs.items() if k not in ("day_starts", "day_ends")})

    # Eligible minute mask matching precompute_exit_matrices (09:45..15:35, half-day 11:30)
    elig_mask = np.zeros((d_n, max_m), dtype=np.bool_)
    day_up = np.zeros(d_n, dtype=np.bool_)
    for di, day in enumerate(days):
        hh = day["hhmm"]
        m = len(hh)
        is_half = int(hh[-1]) <= 1205
        el = (hh >= 945) & (hh <= (1130 if is_half else 1535))
        elig_mask[di, :m] = el
        hc = day["hsi_close"]
        ho = day["hsi_open"]
        day_up[di] = bool(hc[-1] > ho[0])

    # 3 equal chronological DEV folds (33d / 33d / 33d)
    fold_ids = np.array([min(2, (i * 3) // d_n) for i in range(d_n)], dtype=np.int32)
    print(
        f"[V4 DEV] {d_n} days ({dev_dates[0]}..{dev_dates[-1]}) | "
        f"UpDays={int(day_up.sum())} DnDays={int((~day_up).sum())} | "
        f"Folds={[int(np.sum(fold_ids == f)) for f in (0, 1, 2)]}"
    )

    # Precompute conservative 1m exit matrices in parallel across 4 instruments
    print("[V4 1/4] Precomputing 5 conservative 1m exit templates across 4 instruments (parallel)...")
    s_jobs = [
        (str(npz_path), dev_idx, "hsi", "hsi"),
        (str(npz_path), dev_idx, "hsim", "hsi"),
        (str(npz_path), dev_idx, "etf2800", "hsi"),
        (str(npz_path), dev_idx, "hstech", "hstech"),
    ]
    exits: dict[str, dict[tuple[str, int], tuple[np.ndarray, np.ndarray, np.ndarray]]] = {}
    with ProcessPoolExecutor(max_workers=min(4, os.cpu_count() or 2)) as pool:
        for s_name, res in pool.map(_precomp_one_series, s_jobs):
            exits[s_name] = res
    print(f"  Precomputed exits in {time.time() - t0:.1f}s")

    # Build 57 pure-local deep institutional conditions
    print("[V4 2/4] Building 57 pure-local institutional indicator masks (6 families, ZERO macro)...")
    specs, cmat = build_deep_conditions_matrix(days, elig_mask)
    specs_meta = [(s.cid, s.family, s.desc) for s in specs]

    # Pass 1: Exhaustive single-indicator census (57 x 2 sides x 5 templates = 570 evals)
    print("[V4 3/4] Running Pass 1: Full 57-Indicator Deep Census (BOTH directions x 5 exits)...")
    rng_p1 = np.random.default_rng(20261202)
    single_census: list[dict[str, Any]] = []
    for ci, sp in enumerate(specs):
        best_row = None
        best_sc = -1e9
        for ti, tpl in enumerate(EXIT_TEMPLATES):
            tname = tpl["name"]
            for side_val, side_str in ((+1, "LONG"), (-1, "SHORT")):
                st = _first_trig_eval(
                    cmat[ci],
                    exits["hsi"][(tname, side_val)][0],
                    exits["hsi"][(tname, side_val)][1],
                    exits["hsim"][(tname, side_val)][0],
                    exits["etf2800"][(tname, side_val)][0],
                    exits["hstech"][(tname, side_val)][0],
                    fold_ids,
                    day_up,
                    n_perm=0,
                )
                if st["n"] < 10:
                    continue
                sc = st["mean_hsi_6bp"] * np.sqrt(st["n"])
                if sc > best_sc:
                    best_sc = sc
                    best_row = (ti, side_val, tname, side_str)
        if best_row is not None:
            ti, side_val, tname, side_str = best_row
            st_full = _first_trig_eval(
                cmat[ci],
                exits["hsi"][(tname, side_val)][0],
                exits["hsi"][(tname, side_val)][1],
                exits["hsim"][(tname, side_val)][0],
                exits["etf2800"][(tname, side_val)][0],
                exits["hstech"][(tname, side_val)][0],
                fold_ids,
                day_up,
                n_perm=1000,
                rng=rng_p1,
                elig_mask=elig_mask,
            )
            single_census.append({
                "cid": sp.cid,
                "family": sp.family,
                "desc": sp.desc,
                "best_template": tname,
                "best_side": side_str,
                **st_full,
            })

    single_census.sort(key=lambda r: (r["pos_folds"], r["mean_hsi_6bp"]), reverse=True)
    print("\n=== PASS 1 TOP 20 SINGLE DEEP INDICATORS (sorted by pos_folds, mean_hsi_6bp) ===")
    for r in single_census[:20]:
        print(
            f"  {r['cid']:19s} [{r['family']:9s}] {r['best_side']:5s} {r['best_template']:15s} | "
            f"n={r['n']:2d} HSI6={r['mean_hsi_6bp']:+6.1f} FUT3={str(r['mean_fut_3bp']):>6s} "
            f"TECH6={str(r['mean_tech_6bp']):>6s} PF={r['pf_6bp']:4.2f} "
            f"Folds={r['pos_folds']}/3 {r['fold_means']} Up/Dn={r['up_mean_6bp']}/{r['dn_mean_6bp']} p={r['p_slot']:.3f}"
        )

    # Pass 2 & Pass 3 in parallel across 10 (template, side) jobs on 8-core Colab CPU!
    print("\n[V4 4/4] Running Pass 2 (Cross-Family 2F Composites + WY FWER) & Pass 3 (Pure-Local OOF Voting)...")
    jobs = []
    for ti, tpl in enumerate(EXIT_TEMPLATES):
        tname = tpl["name"]
        for si, side_val in enumerate((+1, -1)):
            jobs.append((
                ti, si, specs_meta, cmat,
                exits["hsi"][(tname, side_val)][0],
                exits["hsi"][(tname, side_val)][1],
                exits["hsim"][(tname, side_val)][0],
                exits["etf2800"][(tname, side_val)][0],
                exits["hstech"][(tname, side_val)][0],
                fold_ids, day_up, elig_mask,
            ))

    n_workers = min(len(jobs), os.cpu_count() or 4)
    with ProcessPoolExecutor(max_workers=n_workers) as pool:
        combo_blocks = list(pool.map(_pair_worker, jobs))

    print("\n=== PASS 2 & 3 SUMMARY BY TEMPLATE x SIDE ===")
    for b in combo_blocks:
        top1_s = ""
        if b["top_2f_pairs"]:
            t = b["top_2f_pairs"][0]
            top1_s = (
                f"TOP2F: {t['c1']}+{t['c2']} n={t['n']} HSI6={t['mean_hsi_6bp']:+.1f} "
                f"FUT3={t['mean_fut_3bp']} Folds={t['fold_means']} Up/Dn={t['up_mean_6bp']}/{t['dn_mean_6bp']} "
                f"p={t['p_slot']:.3f} WY={b['wy_fwer_p_top1']:.3f}"
            )
        vs = b["oof_pure_local_vote"]
        v_str = " | ".join(
            f"{k}:n={v['n']},HSI6={v.get('mean_hsi_6bp')},F={v.get('pos_folds')},p={v.get('p_slot')}"
            for k, v in vs.items()
        )
        print(f"  {b['template']:15s} {b['side']:5s} | pass3F={b['n_pass_3fold_regime']:3d} | {top1_s}")
        print(f"      OOF_TOP1={b['oof_top1_2f']} | OOF_VOTE: {v_str}")

    payload = {
        "meta": {
            "study": "HK-IDX-DEEP-V4-DEV",
            "dev_window": f"{dev_dates[0]}..{dev_dates[-1]}",
            "n_dev_days": d_n,
            "up_days": int(day_up.sum()),
            "dn_days": int((~day_up).sum()),
            "n_conditions": len(specs),
            "families": sorted({s.family for s in specs}),
            "macro_excluded": True,
            "elapsed_sec": round(time.time() - t0, 1),
        },
        "pass1_single_census": single_census,
        "pass2_pass3_blocks": combo_blocks,
    }
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nDONE V4 DEV Deep Census in {time.time() - t0:.1f}s -> {out_json}")
    return payload


if __name__ == "__main__":
    run_v4_deep_census()
