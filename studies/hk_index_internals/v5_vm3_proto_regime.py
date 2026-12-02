"""V5 VM3 (Colab 8-Core): Prototype 2 — Regime-Gated Cross-Axis Search (15-Path CPCV + PBO + DSR + Passive Limit).

Tests 8 economically grounded Regime Gates (Variance Ratio / Zero-Gamma HVL / Close-LETF / Lunch-Reopen / VPIN-Toxicity)
crossed with 56 crisp institutional structural triggers across ALL 8 orthogonal axes (ZERO US macro!):
  - Evaluates BOTH HSImain 3bp Taker AND HSImain 1bp Passive Pullback Limit + HSI 6bp + 2800.HK + HTImain 3bp
  - Computes exact 15-path CPCV PBO, Bailey-Lopez de Prado DSR, H1 vs H2, Up vs Dn, LT2, and B=1000 slot p-value!
"""
from __future__ import annotations

import json
import os
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np

from studies.hk_index_internals.v5_cpcv_core import (
    COST_CASH_TAKER,
    COST_HSIM_MAKER,
    COST_HSIM_TAKER,
    H1_END,
    V5_START,
    build_v5_execution_bundle,
    compute_pbo_from_matrix,
    deflated_sharpe_ratio,
    make_cpcv_splits,
)

NPZ_PATH = Path(".cache/hk_index_internals/panel_v5_8axis_full.npz")
META_PATH = Path(".cache/hk_index_internals/panel_v5_8axis_full_meta.json")
OUT_JSON = Path("studies/hk_index_internals/reports/v5_vm3_proto_regime.json")


def _build_gates_and_triggers(
    days: list[dict[str, np.ndarray]],
    elig: np.ndarray,
) -> tuple[list[str], np.ndarray, list[tuple[str, str]], np.ndarray]:
    """Build 8 Regime Gates [G, D, M] and 56 Structural Triggers across Axes 1..8 [T, D, M]."""
    d_n, m_n = elig.shape
    gate_names = [
        "G0_ALL",
        "G1_LOW_VR_MEANREV",
        "G2_HIGH_VR_TREND",
        "G3_BELOW_HVL_NEGGEX",
        "G4_ABOVE_HVL_POSGEX",
        "G5_CLOSE_LETF_WIN",
        "G6_LUNCH_REOPEN",
        "G7_HIGH_VPIN_BURST",
    ]
    trig_specs: list[tuple[str, str]] = [
        # AX1 Options
        ("T01_hvl_far_below", "AX1"),
        ("T02_hvl_far_above", "AX1"),
        ("T03_charm_pos", "AX1"),
        ("T04_charm_neg", "AX1"),
        ("T05_vanna_pos", "AX1"),
        ("T06_vanna_neg", "AX1"),
        ("T07_near_call_wall", "AX1"),
        ("T08_near_put_wall", "AX1"),
        ("T09_settle_week", "AX1"),
        # AX2 CBBC / DW
        ("T10_cbbc_kill150_bull", "AX2"),
        ("T11_cbbc_kill150_bear", "AX2"),
        ("T12_cbbc_kill300_bull", "AX2"),
        ("T13_cbbc_kill300_bear", "AX2"),
        ("T14_cbbc_bull_mag_near", "AX2"),
        ("T15_cbbc_bear_mag_near", "AX2"),
        ("T16_cbbc_retail_acc3_hi", "AX2"),
        ("T17_cbbc_retail_acc3_lo", "AX2"),
        ("T18_dw_gt_cbbc_div", "AX2"),
        ("T19_dw_lt_cbbc_div", "AX2"),
        ("T20_cbbc_ko_bull", "AX2"),
        ("T21_cbbc_ko_bear", "AX2"),
        # AX3 Rebal / Clock
        ("T22_letf_up_big", "AX3"),
        ("T23_letf_dn_big", "AX3"),
        ("T24_imom30_up", "AX3"),
        ("T25_imom30_dn", "AX3"),
        ("T26_imom_morn_up", "AX3"),
        ("T27_imom_morn_dn", "AX3"),
        # AX4 Vol Surface & Signed Jumps
        ("T28_vrp5_hi", "AX4"),
        ("T29_vrp5_lo", "AX4"),
        ("T30_iv_backwardation", "AX4"),
        ("T31_iv_contango", "AX4"),
        ("T32_skew_steep", "AX4"),
        ("T33_skew_rising3d", "AX4"),
        ("T34_rs_asym_up", "AX4"),
        ("T35_rs_asym_dn", "AX4"),
        ("T36_jump_hi", "AX4"),
        # AX5 Price Discovery
        ("T37_basis_z_hi", "AX5"),
        ("T38_basis_z_lo", "AX5"),
        ("T39_roll_spread_hi", "AX5"),
        ("T40_roll_spread_lo", "AX5"),
        ("T41_etf2800_prem", "AX5"),
        ("T42_etf2800_disc", "AX5"),
        ("T43_top5_lead_up", "AX5"),
        ("T44_top5_lead_dn", "AX5"),
        # AX6 Internals
        ("T45_avg_corr_hi", "AX6"),
        ("T46_cap_gt_ew", "AX6"),
        ("T47_cap_lt_ew", "AX6"),
        ("T48_inhl60_hi", "AX6"),
        ("T49_inhl60_lo", "AX6"),
        ("T50_open_trin_hi", "AX6"),
        ("T51_open_trin_lo", "AX6"),
        ("T52_chande_up", "AX6"),
        ("T53_chande_dn", "AX6"),
        # AX7 Path Signatures & Toxicity
        ("T54_levy_fut_leads", "AX7"),
        ("T55_levy_spot_leads", "AX7"),
        ("T56_levy_ew_leads", "AX7"),
        ("T57_levy_fut_over_ew", "AX7"),
        ("T58_kyle_lam_hi", "AX7"),
        ("T59_amihud_thin", "AX7"),
        # AX8 Auction / Classical
        ("T60_nr7_stretch_up", "AX8"),
        ("T61_nr7_stretch_dn", "AX8"),
        ("T62_cam_above_h3", "AX8"),
        ("T63_cam_below_l3", "AX8"),
        ("T64_oops_bull", "AX8"),
        ("T65_oops_bear", "AX8"),
        ("T66_td9_ob", "AX8"),
        ("T67_td9_os", "AX8"),
        ("T68_ttm_sq_up", "AX8"),
        ("T69_ttm_sq_dn", "AX8"),
        ("T70_rsi15m_ob", "AX8"),
        ("T71_rsi15m_os", "AX8"),
    ]

    gmat = np.zeros((len(gate_names), d_n, m_n), dtype=np.bool_)
    tmat = np.zeros((len(trig_specs), d_n, m_n), dtype=np.bool_)

    for di, day in enumerate(days):
        m = len(day["hhmm"])
        hh = day["hhmm"]
        el = elig[di, :m]

        def g(k: str) -> np.ndarray:
            return day[k]

        gates = [
            np.ones(m, dtype=bool),
            g("ax8_var_ratio_5m") <= 0.90,
            g("ax8_var_ratio_5m") >= 1.10,
            (g("ax1_hvl_dist_atr") < 0.0) | (g("ax1_net_gex_live") < 0.0),
            (g("ax1_hvl_dist_atr") > 0.0) & (g("ax1_net_gex_live") > 0.0),
            (hh >= 1430) & (hh <= 1535),
            (hh >= 1300) & (hh <= 1345),
            (g("ax7_vpin_volclock") >= 0.28) | (g("ax7_hawkes_burst") >= 2.0),
        ]
        for gi, ga in enumerate(gates):
            gmat[gi, di, :m] = ga & el

        trigs = [
            # AX1
            g("ax1_hvl_dist_atr") <= -0.8,
            g("ax1_hvl_dist_atr") >= 0.8,
            g("ax1_charm_flow") >= -0.55,
            g("ax1_charm_flow") <= -1.80,
            g("ax1_vanna_flow") >= 0.05,
            g("ax1_vanna_flow") <= -0.05,
            (g("ax1_call_wall_dist_atr") >= 0.0) & (g("ax1_call_wall_dist_atr") <= 0.5),
            (g("ax1_put_wall_dist_atr") >= 0.0) & (g("ax1_put_wall_dist_atr") <= 0.5),
            g("ax1_is_settle_week") > 0.5,
            # AX2
            g("ax2_cbbc_kill_ratio_150") >= 0.7,
            g("ax2_cbbc_kill_ratio_150") <= -0.7,
            g("ax2_cbbc_kill_ratio_300") >= 0.6,
            g("ax2_cbbc_kill_ratio_300") <= -0.6,
            (g("ax2_cbbc_bull_mag_atr") >= 0.0) & (g("ax2_cbbc_bull_mag_atr") <= 1.0),
            (g("ax2_cbbc_bear_mag_atr") >= 0.0) & (g("ax2_cbbc_bear_mag_atr") <= 1.0),
            g("ax2_cbbc_retail_acc3d") >= 0.03,
            g("ax2_cbbc_retail_acc3d") <= -0.03,
            g("ax2_dw_vs_cbbc_div") >= 1.0,
            g("ax2_dw_vs_cbbc_div") <= -1.0,
            g("ax2_cbbc_ko_imbal_15m") > 0.0,
            g("ax2_cbbc_ko_imbal_15m") < 0.0,
            # AX3
            g("ax3_letf_rebal_hsi") >= 80.0,
            g("ax3_letf_rebal_hsi") <= -80.0,
            g("ax3_imom_first30_bp") >= 40.0,
            g("ax3_imom_first30_bp") <= -40.0,
            g("ax3_imom_morn_bp") >= 60.0,
            g("ax3_imom_morn_bp") <= -60.0,
            # AX4
            g("ax4_vrp_5d") >= 0.015,
            g("ax4_vrp_5d") <= -0.015,
            g("ax4_iv_term_slope") >= 0.01,
            g("ax4_iv_term_slope") <= -0.01,
            g("ax4_iv_skew") >= 0.03,
            g("ax4_iv_skew_chg3d") >= 0.01,
            g("ax4_rs_asym_60m") >= 0.35,
            g("ax4_rs_asym_60m") <= -0.35,
            g("ax4_jump_ratio_30m") >= 0.35,
            # AX5
            g("ax5_hsim_basis_z") >= 1.8,
            g("ax5_hsim_basis_z") <= -1.8,
            g("ax5_hsif_roll_chg3d") >= 5.0,
            g("ax5_hsif_roll_chg3d") <= -5.0,
            g("ax5_etf2800_prem_bp") >= 12.0,
            g("ax5_etf2800_prem_bp") <= -12.0,
            g("ax5_top5_lead_hsi_5m") >= 12.0,
            g("ax5_top5_lead_hsi_5m") <= -12.0,
            # AX6
            g("ax6_avg_corr_30m") >= 0.65,
            g("ax6_cap_minus_ew_bp") >= 45.0,
            g("ax6_cap_minus_ew_bp") <= -45.0,
            g("ax6_inhl_60m") >= 0.12,
            g("ax6_inhl_60m") <= -0.12,
            g("ax6_open_trin_30m") >= 0.45,
            g("ax6_open_trin_30m") <= -0.45,
            g("ax6_chande_thrust_30m") >= 0.60,
            g("ax6_chande_thrust_30m") <= -0.60,
            # AX7
            g("ax7_levy_fut_spot_30m") >= 0.22,
            g("ax7_levy_fut_spot_30m") <= 0.00,
            g("ax7_levy_ew_fut_30m") >= 0.22,
            g("ax7_levy_ew_fut_30m") <= -0.22,
            g("ax7_kyle_lambda_30m") >= 8.0,
            g("ax7_amihud_30m") >= 0.30,
            # AX8
            (g("ax8_nr7_flag") > 0.5) & (g("ax8_crabel_stretch_z") >= 1.0),
            (g("ax8_nr7_flag") > 0.5) & (g("ax8_crabel_stretch_z") <= -1.0),
            g("ax8_camarilla_pos") >= 0.55,
            g("ax8_camarilla_pos") <= -0.55,
            g("ax8_williams_oops") > 0.5,
            g("ax8_williams_oops") < -0.5,
            g("ax8_td9_15m") >= 7.0,
            g("ax8_td9_15m") <= -7.0,
            (g("ax8_ttm_squeeze") > 0.5) & (g("ax8_ttm_mom") >= 0.5),
            (g("ax8_ttm_squeeze") > 0.5) & (g("ax8_ttm_mom") <= -0.5),
            g("hsim_15m_rsi6") >= 85.0,
            g("hsim_15m_rsi6") <= 15.0,
        ]
        assert len(trigs) == len(trig_specs)
        for ti, ta in enumerate(trigs):
            tmat[ti, di, :m] = ta & el

    return gate_names, gmat, trig_specs, tmat


def _regime_worker(args: tuple) -> dict[str, Any]:
    tname, side, gate_names, gmat, trig_specs, tmat, fut_r, fut_mfe, pas_r, hsi_r, etf_r, htim_r, h1_mask, day_up, splits = args
    side_str = "LONG" if side == 1 else "SHORT"
    d_n = gmat.shape[1]
    rng = np.random.default_rng(20265300 + sum(ord(c) for c in tname) + (0 if side == 1 else 50))

    cands: list[dict[str, Any]] = []
    is_cols: list[np.ndarray] = []
    oos_cols: list[np.ndarray] = []

    for gi, gname in enumerate(gate_names):
        gm = gmat[gi]
        for ti, (t_id, t_ax) in enumerate(trig_specs):
            fire = gm & tmat[ti]
            has = fire.any(axis=1)
            d_hit = np.where(has)[0]
            if len(d_hit) < 20:
                continue
            m_hit = np.argmax(fire[d_hit], axis=1)
            rf_raw = fut_r[d_hit, m_hit]
            ok = np.isfinite(rf_raw)
            if int(ok.sum()) < 20:
                continue
            dh, mh = d_hit[ok], m_hit[ok]
            net_fut = rf_raw[ok] - COST_HSIM_TAKER

            # CPCV 15-split IS/OOS (IS written strictly from train count ONLY, zero OOS-availability leakage!)
            is_v = np.full(len(splits), np.nan)
            oos_v = np.full(len(splits), np.nan)
            for si_s, (tr_m, te_m) in enumerate(splits):
                in_tr = tr_m[dh]
                in_te = te_m[dh]
                if int(in_tr.sum()) >= 10:
                    is_v[si_s] = float(np.mean(net_fut[in_tr]))
                    oos_v[si_s] = float(np.mean(net_fut[in_te])) if int(in_te.sum()) >= 1 else 0.0
            is_cols.append(is_v)
            oos_cols.append(oos_v)

            pos_sp = int(np.sum(np.nan_to_num(oos_v, nan=-1.0) > 0))
            mean_f = float(np.mean(net_fut))
            if mean_f < 3.0 or pos_sp < 10:
                continue

            h1_v = net_fut[h1_mask[dh]]
            h2_v = net_fut[~h1_mask[dh]]
            up_v = net_fut[day_up[dh]]
            dn_v = net_fut[~day_up[dh]]
            if len(h1_v) < 5 or len(h2_v) < 5:
                continue

            rh = hsi_r[dh, mh] - COST_CASH_TAKER
            re = etf_r[dh, mh] - COST_CASH_TAKER
            rt = htim_r[dh, mh] - COST_HSIM_TAKER
            rp_raw = pas_r[dh, mh]
            ok_p = np.isfinite(rp_raw)
            net_p = rp_raw[ok_p] - COST_HSIM_MAKER

            # Slot permutation p-value (B=1000)
            ge = 0
            for _ in range(1000):
                pd = rng.choice(d_n, size=len(dh), replace=False)
                pv = fut_r[pd, mh] - COST_HSIM_TAKER
                okp = np.isfinite(pv)
                if np.any(okp) and float(np.mean(pv[okp])) >= mean_f:
                    ge += 1
            p_slot = round((ge + 1) / 1001.0, 4)

            cands.append({
                "template": tname,
                "side": side_str,
                "gate": gname,
                "trigger": t_id,
                "axis": t_ax,
                "n": int(len(net_fut)),
                "pos_splits": pos_sp,
                "fut_taker_3bp": round(mean_f, 2),
                "fut_maker_1bp": round(float(np.mean(net_p)), 2) if len(net_p) >= 10 else None,
                "maker_fill": round(float(np.mean(ok_p)), 3),
                "hsi_6bp": round(float(np.nanmean(rh)), 2),
                "etf2800_6bp": round(float(np.nanmean(re)), 2),
                "htim_3bp": round(float(np.nanmean(rt)), 2),
                "mfe_bp": round(float(np.nanmean(fut_mfe[dh, mh])), 1),
                "lt2_fut_3bp": round(float(np.mean(np.sort(net_fut)[:-2])), 2),
                "h1_3bp": round(float(np.mean(h1_v)), 2),
                "h2_3bp": round(float(np.mean(h2_v)), 2),
                "up_3bp": round(float(np.mean(up_v)), 2) if len(up_v) >= 3 else None,
                "dn_3bp": round(float(np.mean(dn_v)), 2) if len(dn_v) >= 3 else None,
                "p_slot": p_slot,
                "_net_arr": net_fut,
            })

    # Recompute order-independent DSR using the final block trial count `total_trials`!
    total_trials = max(1, len(is_cols))
    for c in cands:
        arr = c.pop("_net_arr")
        c["dsr"] = deflated_sharpe_ratio(arr, n_trials=total_trials)

    pbo = compute_pbo_from_matrix(np.column_stack(is_cols), np.column_stack(oos_cols)) if len(is_cols) >= 2 else {"pbo": 1.0, "med_oos_rank": 0.5, "mean_oos_top1": 0.0}
    cands.sort(key=lambda r: (r["h1_3bp"] > 0 and r["h2_3bp"] > 0, r["pos_splits"], r["fut_taker_3bp"]), reverse=True)
    return {
        "template": tname,
        "side": side_str,
        "n_trials": len(is_cols),
        "cpcv_pbo": pbo,
        "top_cands": cands[:12],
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
    max_m = max(int(de[i] - ds[i]) for i in use_idx)

    days = [{k: v[int(ds[di]):int(de[di])] for k, v in panel.items() if k not in ("day_starts", "day_ends")} for di in use_idx]
    elig = np.zeros((d_n, max_m), dtype=np.bool_)
    h1_mask = np.array([d <= H1_END for d in use_dates], dtype=np.bool_)
    day_up = np.zeros(d_n, dtype=np.bool_)
    for r, day in enumerate(days):
        hh = day["hhmm"]
        max_hh = 1130 if int(hh[-1]) <= 1205 else 1535
        elig[r, : len(hh)] = (hh >= 945) & (hh <= max_hh)
        day_up[r] = bool(day["hsi_close"][-1] > day["hsi_open"][0])

    ex_bundle = build_v5_execution_bundle(NPZ_PATH, use_idx)
    splits = make_cpcv_splits(d_n, n_blocks=6, k_test=2, embargo=3)
    gate_names, gmat, trig_specs, tmat = _build_gates_and_triggers(days, elig)

    jobs = []
    for tname in ("E1_fast_scalp", "E2_swing_trail", "E4_hold_60m", "E5_hold_eod"):
        for side in (+1, -1):
            jobs.append((
                tname, side, gate_names, gmat, trig_specs, tmat,
                ex_bundle["hsim"][(tname, side)][0],
                ex_bundle["hsim"][(tname, side)][1],
                ex_bundle["hsim_passive"][(tname, side)],
                ex_bundle["hsi"][(tname, side)][0],
                ex_bundle["etf2800"][(tname, side)][0],
                ex_bundle["htim"][(tname, side)][0],
                h1_mask, day_up, splits,
            ))

    with ProcessPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as pool:
        blocks = list(pool.map(_regime_worker, jobs))

    print("\n=== VM3 PROTOTYPE 2 (REGIME-GATED CROSS-AXIS SEARCH) ===")
    for b in blocks:
        pbo = b["cpcv_pbo"]
        print(f"\n[{b['template']} {b['side']}] trials={b['n_trials']} | CPCV PBO={pbo['pbo']:.3f} med_rank={pbo['med_oos_rank']:.2f} top1_oos={pbo['mean_oos_top1']:+.2f}bp")
        for c in b["top_cands"][:4]:
            print(
                f"  {c['gate']:19s} x {c['trigger']:23s} [{c['axis']}] | n={c['n']:3d} sp={c['pos_splits']:2d}/15 | "
                f"FUT3={c['fut_taker_3bp']:+5.1f} MK1={str(c['fut_maker_1bp']):>5s}({c['maker_fill']:.0%}) "
                f"HSI6={c['hsi_6bp']:+5.1f} H1/H2={c['h1_3bp']}/{c['h2_3bp']} p={c['p_slot']:.3f} DSR={c['dsr']:.2f}"
            )

    payload = {
        "vm": "VM3_PROTO2_REGIME_GATED",
        "elapsed_sec": round(time.time() - t0, 1),
        "blocks": blocks,
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nDONE VM3 in {time.time() - t0:.1f}s -> {OUT_JSON}")


if __name__ == "__main__":
    main()
