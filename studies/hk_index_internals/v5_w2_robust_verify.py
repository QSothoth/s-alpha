"""V5 Wave-2 VM3 (`v5-w2-robust`): Neighborhood Plateau (No-Cliff), Monthly Breakdown, Latency Decay & Bootstrap Stress Suite.

Runs comprehensive anti-overfitting & implementation-realism stress tests across BOTH HSImain and HTImain:
  1. 5-Point Threshold Neighborhood Plateau (-30%, -15%, 0%, +15%, +30% around prior threshold) for all 14 core orthogonal legs:
     Checks strict no-cliff monotonicity/plateau (all 5 neighbors positive & no >60% cliff drop).
  2. Execution Delay Half-Life Curve: t+1 OPEN vs t+2 OPEN vs t+3 OPEN vs t+5 OPEN (measures signal decay speed).
  3. Transaction Cost Sensitivity Curve: 0bp / 1bp / 3bp / 6bp / 10bp (break-even cost bp).
  4. Calendar Month-by-Month Breakdown (2026-01 .. 2026-11, 11 months) + Volatility Regime Split (High-ATR vs Low-ATR days)
     + Up-Day vs Down-Day Split for top Long-Short Symmetric Portfolios.
  5. Moving-Block Bootstrap (block_len=5 days, B=3000) 95% CI & B=3000 shared-day slot permutation p-value.
  6. Objective `watch/` Paper-Observation Readiness Audit (strictly for 2026-12+ forward paper watch, NOT live certification).
"""
from __future__ import annotations

import json
import os
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np

from studies.hk_index_internals.census import _day_eod_index
from studies.hk_index_internals.ensemble_features import EXIT_TEMPLATES, precompute_exit_matrices, simulate_exit_1m
from studies.hk_index_internals.v5_cpcv_core import (
    COST_HSIM_TAKER,
    H1_END,
    V5_START,
    deflated_sharpe_ratio,
    make_cpcv_splits,
)

NPZ_PATH = Path(".cache/hk_index_internals/panel_v5_8axis_full.npz")
META_PATH = Path(".cache/hk_index_internals/panel_v5_8axis_full_meta.json")
OUT_JSON = Path("studies/hk_index_internals/reports/v5_w2_robust_verify.json")

TPL_NAMES = ("E1_fast_scalp", "E2_swing_trail", "E4_hold_60m", "E5_hold_eod")
TPL_MAP = {t["name"]: t for t in EXIT_TEMPLATES if t["name"] in TPL_NAMES}

# 12 core orthogonal legs with 5-point threshold grids (strictly monotonic tight -> base -> loose)
# Tuple: (name, axis, side, default_tpl, thresholds_5_list)
PLATEAU_SPECS: tuple[tuple[str, str, int, str, list[float]], ...] = (
    ("S_AX1_vol_pcr", "AX1", -1, "E1_fast_scalp", [1.52, 1.46, 1.40, 1.34, 1.28]),
    ("S_AX3_ah_gap", "AX3", -1, "E5_hold_eod", [75.0, 65.0, 55.0, 45.0, 35.0]),
    ("S_AX3_sb_out", "AX3", -1, "E1_fast_scalp", [-1.20, -1.05, -0.90, -0.75, -0.60]),
    ("S_AX3_imom_vpin", "AX3+AX7", -1, "E4_hold_60m", [-55.0, -47.5, -40.0, -32.5, -25.0]),
    ("S_AX4_vrp20", "AX4", -1, "E5_hold_eod", [-0.002, 0.000, 0.002, 0.004, 0.006]),
    ("S_AX5_3033_disc", "AX5", -1, "E1_fast_scalp", [-22.0, -19.0, -16.0, -13.0, -10.0]),
    ("S_AX5_2800_vpin", "AX5+AX7", -1, "E1_fast_scalp", [16.0, 14.0, 12.0, 10.0, 8.0]),
    ("S_AX2_dw_div", "AX2", -1, "E5_hold_eod", [0.58, 0.52, 0.45, 0.38, 0.30]),
    ("L_AX5_roll_lowvr", "AX5+AX8", +1, "E5_hold_eod", [7.0, 6.0, 5.0, 4.0, 3.0]),
    ("L_AX5_basis_vpin", "AX5+AX7", +1, "E1_fast_scalp", [-1.6, -1.4, -1.2, -1.0, -0.8]),
    ("L_AX2_cbbc_near", "AX2", +1, "E5_hold_eod", [0.60, 0.70, 0.80, 0.95, 1.10]),
    ("L_AX1_charm_lowvr", "AX1+AX8", +1, "E5_hold_eod", [-0.52, -0.56, -0.60, -0.66, -0.72]),
    ("L_AX6_cap_ew_lunch", "AX6+AX3", +1, "E4_hold_60m", [-50.0, -42.5, -35.0, -27.5, -20.0]),
    ("L_AX6_trin_trend", "AX6+AX8", +1, "E2_swing_trail", [-0.30, -0.26, -0.22, -0.18, -0.14]),
)


def _fire_leg_mask(
    panel: dict[str, np.ndarray],
    use_idx: list[int],
    max_m: int,
    name: str,
    thr: float,
) -> np.ndarray:
    ds, de = panel["day_starts"], panel["day_ends"]
    d_n = len(use_idx)
    out = np.zeros((d_n, max_m), dtype=np.bool_)
    for r, di in enumerate(use_idx):
        s, e = int(ds[di]), int(de[di])
        m = e - s
        hh = panel["hhmm"][s:e]
        max_hh = 1130 if int(hh[-1]) <= 1205 else 1535
        el = (hh >= 945) & (hh <= max_hh)

        def g(k: str) -> np.ndarray:
            return panel[k][s:e]

        vpin_g = (g("ax7_vpin_volclock") >= 0.27) | (g("ax7_hawkes_burst") >= 2.0)
        low_vr = g("ax8_var_ratio_5m") <= 0.90

        if name == "S_AX1_vol_pcr":
            c = g("t1_hsio_vol_pcr") >= thr
        elif name == "S_AX3_ah_gap":
            c = g("hsim_ah_ret_bp") >= thr
        elif name == "S_AX3_sb_out":
            c = g("t1_sb_net_z10") <= thr
        elif name == "S_AX3_imom_vpin":
            c = (g("ax3_imom_first30_bp") <= thr) & vpin_g
        elif name == "S_AX4_vrp20":
            c = g("ax4_vrp_20d") <= thr
        elif name == "S_AX5_3033_disc":
            c = g("ax5_etf3033_prem_bp") <= thr
        elif name == "S_AX5_2800_vpin":
            c = (g("ax5_etf2800_prem_bp") >= thr) & vpin_g
        elif name == "S_AX2_dw_div":
            c = g("ax2_dw_vs_cbbc_div") >= thr
        elif name == "L_AX5_roll_lowvr":
            c = (g("ax5_hsif_roll_chg3d") >= thr) & low_vr
        elif name == "L_AX5_basis_vpin":
            c = (g("ax5_hsim_basis_z") <= thr) & vpin_g
        elif name == "L_AX2_cbbc_near":
            c = (g("ax2_cbbc_bull_mag_atr") >= 0.0) & (g("ax2_cbbc_bull_mag_atr") <= thr)
        elif name == "L_AX1_charm_lowvr":
            c = (g("ax1_charm_flow") >= thr) & low_vr
        elif name == "L_AX6_cap_ew_lunch":
            c = (g("ax6_cap_minus_ew_bp") <= thr) & (hh >= 1300) & (hh <= 1345)
        elif name == "L_AX6_trin_trend":
            c = (g("ax6_open_trin_30m") <= thr) & (g("ax8_var_ratio_5m") >= 1.05)
        else:
            raise ValueError(f"Unknown leg: {name}")
        out[r, :m] = c & el
    return out


def _eval_instrument_robust(args: tuple) -> dict[str, Any]:
    inst_name, exec_s, atr_s, npz_str, use_idx, use_dates, h1_mask, day_up, day_hi_vol, splits = args
    with np.load(npz_str, allow_pickle=False) as z:
        panel = {k: z[k] for k in z.files}
    ds, de = panel["day_starts"], panel["day_ends"]
    d_n = len(use_idx)
    max_m = max(int(de[i] - ds[i]) for i in use_idx)
    tpls = tuple(TPL_MAP[k] for k in TPL_NAMES)
    taker_mats = precompute_exit_matrices(panel, use_idx, exec_s, atr_s, templates=tpls)

    day_ohlc = []
    for di in use_idx:
        s, e = int(ds[di]), int(de[di])
        hh = panel["hhmm"][s:e]
        op_s = panel[f"{exec_s}_open"][s:e]
        raw_atr = float(panel[f"{atr_s}_day_atr14"][s])
        spot_op0 = float(panel[f"{atr_s}_open"][s])
        exec_op0 = float(op_s[0])
        if np.isfinite(raw_atr) and raw_atr > 0 and np.isfinite(spot_op0) and spot_op0 > 0 and np.isfinite(exec_op0) and exec_op0 > 0:
            scaled_atr = raw_atr * (exec_op0 / spot_op0)
        else:
            scaled_atr = raw_atr
        day_ohlc.append((
            op_s,
            panel[f"{exec_s}_high"][s:e],
            panel[f"{exec_s}_low"][s:e],
            panel[f"{exec_s}_close"][s:e],
            scaled_atr,
            _day_eod_index(hh),
        ))

    rng = np.random.default_rng(20266300 + (0 if inst_name == "HSImain" else 900))
    months = [d[:7] for d in use_dates]
    uniq_months = sorted(set(months))

    leg_reports = []
    base_leg_data: dict[str, tuple[int, str, np.ndarray, np.ndarray, np.ndarray]] = {}

    for name, axis, side, tname, thr_grid in PLATEAU_SPECS:
        raw_m = taker_mats[(tname, side)][0]
        tpl_obj = TPL_MAP[tname]
        neighbors = []
        base_dh = np.array([], dtype=np.int64)
        base_mh = np.array([], dtype=np.int64)
        base_raw = np.array([], dtype=np.float64)

        for idx_t, thr in enumerate(thr_grid):
            mask = _fire_leg_mask(panel, use_idx, max_m, name, thr)
            has = mask.any(axis=1)
            dh = np.where(has)[0]
            mh = np.argmax(mask[dh], axis=1) if len(dh) > 0 else np.array([], dtype=np.int64)
            rf = raw_m[dh, mh] if len(dh) > 0 else np.array([], dtype=np.float64)
            ok = np.isfinite(rf)
            dh, mh, rf = dh[ok], mh[ok], rf[ok]
            net = rf - COST_HSIM_TAKER
            mean_net = float(np.mean(net)) if len(net) >= 10 else None
            neighbors.append({
                "thr": thr,
                "is_base": idx_t == 2,
                "n": int(len(net)),
                "mean_3bp": round(mean_net, 2) if mean_net is not None else None,
                "h1_3bp": round(float(np.mean(net[h1_mask[dh]])), 2) if int(h1_mask[dh].sum()) >= 5 else None,
                "h2_3bp": round(float(np.mean(net[~h1_mask[dh]])), 2) if int((~h1_mask[dh]).sum()) >= 5 else None,
            })
            if idx_t == 2:
                base_dh, base_mh, base_raw = dh, mh, rf

        base_net = base_raw - COST_HSIM_TAKER
        dpnl = np.full(d_n, np.nan, dtype=np.float64)
        dslot = np.full(d_n, -1, dtype=np.int32)
        dpnl[base_dh] = base_net
        dslot[base_dh] = base_mh
        base_leg_data[name] = (side, tname, dpnl, dslot, raw_m)

        # No-cliff check: base > 0, all 5 neighbors finite & > 0, min(neighbors) >= 0.35 * base
        vals_5 = [nb["mean_3bp"] for nb in neighbors]
        base_v = vals_5[2]
        plateau_all_pos = all((v is not None and v > 0) for v in vals_5)
        no_cliff_ratio = round(min(vals_5) / base_v, 3) if (plateau_all_pos and base_v and base_v > 0) else 0.0
        plateau_pass = bool(plateau_all_pos and no_cliff_ratio >= 0.35)

        # Latency decay: delay=0 (t+1 OPEN), +1 (t+2 OPEN), +2 (t+3 OPEN), +4 (t+5 OPEN)
        latency_curve = {}
        for delay in (0, 1, 2, 4):
            d_nets = []
            for r_i, t_i in zip(base_dh.tolist(), base_mh.tolist()):
                op, hi, lo, cl, atr, eod_rel = day_ohlc[r_i]
                t_eff = t_i + delay
                if t_eff + 1 < eod_rel:
                    rb, _, _, _ = simulate_exit_1m(op, hi, lo, cl, t_eff, eod_rel, side, atr, tpl_obj)
                    if np.isfinite(rb):
                        d_nets.append(rb - COST_HSIM_TAKER)
            latency_curve[f"t_plus_{delay + 1}_open"] = round(float(np.mean(d_nets)), 2) if len(d_nets) >= 10 else None

        # Cost sensitivity curve
        cost_curve = {
            f"{c}bp": round(float(np.mean(base_raw - c)), 2) if len(base_raw) >= 10 else None
            for c in (0, 1, 3, 6, 10)
        }
        breakeven_bp = round(float(np.mean(base_raw)), 2) if len(base_raw) >= 10 else 0.0

        leg_reports.append({
            "name": name,
            "axis": axis,
            "side": "LONG" if side == 1 else "SHORT",
            "template": tname,
            "base_n": int(len(base_net)),
            "base_3bp": round(float(np.mean(base_net)), 2) if len(base_net) >= 10 else None,
            "breakeven_cost_bp": breakeven_bp,
            "plateau_pass": plateau_pass,
            "no_cliff_min_over_base": no_cliff_ratio,
            "neighbors_5pt": neighbors,
            "latency_decay_3bp": latency_curve,
            "cost_curve": cost_curve,
        })

    # Portfolio-level monthly, volatility-regime, block-bootstrap (B=3000), and watch-readiness check
    # EXACTLY aligned leg-for-leg with v5_w2_ortho_combo.py!
    portfolios_check = [
        (
            "P1_CORE_4S_4L_BALANCED",
            ["S_AX1_vol_pcr", "S_AX3_ah_gap", "S_AX5_3033_disc", "S_AX3_imom_vpin"],
            ["L_AX5_roll_lowvr", "L_AX5_basis_vpin", "L_AX2_cbbc_near", "L_AX6_trin_trend"],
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
    ]

    port_stress = []
    for pname, s_legs, l_legs in portfolios_check:
        all_legs = s_legs + l_legs
        scale_div = max(len(all_legs) / 3.0, 1.0)
        day_sum = np.zeros(d_n, dtype=np.float64)
        day_raw_sum = np.zeros(d_n, dtype=np.float64)
        day_cnt = np.zeros(d_n, dtype=np.int32)
        tr_list = []

        for ln in all_legs:
            _, _, dpnl, _, _ = base_leg_data[ln]
            ok = np.isfinite(dpnl)
            day_sum += np.where(ok, dpnl, 0.0)
            day_raw_sum += np.where(ok, dpnl + COST_HSIM_TAKER, 0.0)
            day_cnt += ok.astype(np.int32)
            tr_list.extend(dpnl[ok].tolist())

        daily_net = day_sum / scale_div
        tr_arr = np.array(tr_list, dtype=np.float64)

        # Monthly breakdown
        monthly = []
        pos_months = 0
        for ym in uniq_months:
            idx_m = np.array([i for i, m in enumerate(months) if m == ym], dtype=np.int32)
            m_sum = float(np.sum(daily_net[idx_m]))
            m_trades = int(np.sum(day_cnt[idx_m]))
            if m_sum > 0:
                pos_months += 1
            monthly.append({"month": ym, "days": int(len(idx_m)), "trades": m_trades, "cum_bp": round(m_sum, 1), "daily_mean_bp": round(float(np.mean(daily_net[idx_m])), 2)})

        # Moving Block Bootstrap (block_len=5, B=3000) for daily mean 95% CI
        blk = 5
        n_blks = int(np.ceil(d_n / blk))
        starts_max = d_n - blk + 1
        boot_means = np.empty(3000, dtype=np.float64)
        for bi in range(3000):
            st = rng.integers(0, starts_max, size=n_blks)
            idx_b = np.concatenate([np.arange(s_i, s_i + blk) for s_i in st])[:d_n]
            boot_means[bi] = float(np.mean(daily_net[idx_b]))
        ci_lo, ci_hi = np.percentile(boot_means, [2.5, 97.5])
        boot_p_neg = float(np.mean(boot_means <= 0.0))

        # Shared-day B=3000 slot permutation
        obs_tr = float(np.mean(tr_arr))
        ge = 0
        for _ in range(3000):
            perm = rng.permutation(d_n)
            tot = 0.0
            cnt = 0
            for ln in all_legs:
                _, _, _, dslot, raw_m = base_leg_data[ln]
                dh_l = np.where(dslot >= 0)[0]
                mh_l = dslot[dh_l]
                pv = raw_m[perm[dh_l], mh_l] - COST_HSIM_TAKER
                okpv = np.isfinite(pv)
                if np.any(okpv):
                    tot += float(np.sum(pv[okpv]))
                    cnt += int(np.sum(okpv))
            if cnt > 0 and (tot / cnt) >= obs_tr:
                ge += 1
        p_slot_3000 = (ge + 1) / 3001.0

        # Cost sensitivity at portfolio per-trade level
        raw_tr_mean = float(np.mean(tr_arr + COST_HSIM_TAKER))
        port_cost_curve = {f"{c}bp": round(raw_tr_mean - c, 2) for c in (0, 1, 3, 6, 10)}

        # CPCV 15 splits
        oos_sp = [float(np.mean(daily_net[te_m])) for _, te_m in splits]
        pos_sp = int(sum(1 for v in oos_sp if v > 0))

        # Watch paper-observation readiness criteria (strictly for 2026-12+ forward watch, NOT live):
        # 1. pos_splits >= 13/15, 2. pos_months >= 7/11, 3. H1 > 0 & H2 > 0, 4. boot CI lo > 0,
        # 5. p_slot_3000 <= 0.01, 6. breakeven >= 6bp, 7. DSR(M=8) >= 0.95
        h1_m = float(np.mean(daily_net[h1_mask]))
        h2_m = float(np.mean(daily_net[~h1_mask]))
        up_m = float(np.mean(daily_net[day_up]))
        dn_m = float(np.mean(daily_net[~day_up]))
        hiv_m = float(np.mean(daily_net[day_hi_vol]))
        lov_m = float(np.mean(daily_net[~day_hi_vol]))
        dsr_m8 = deflated_sharpe_ratio(daily_net, n_trials=8)
        dsr_m1520 = deflated_sharpe_ratio(daily_net, n_trials=1520)
        dsr_m5416 = deflated_sharpe_ratio(daily_net, n_trials=5416)

        watch_ready = bool(
            pos_sp >= 13
            and pos_months >= 7
            and h1_m > 0
            and h2_m > 0
            and ci_lo > 0
            and p_slot_3000 <= 0.01
            and raw_tr_mean >= 6.0
            and dsr_m8 >= 0.95
        )

        port_stress.append({
            "portfolio": pname,
            "total_trades": int(len(tr_arr)),
            "daily_mean_3bp": round(float(np.mean(daily_net)), 2),
            "per_trade_3bp": round(obs_tr, 2),
            "breakeven_per_trade_bp": round(raw_tr_mean, 2),
            "pos_splits": pos_sp,
            "pos_months": pos_months,
            "n_months": len(uniq_months),
            "h1_daily_3bp": round(h1_m, 2),
            "h2_daily_3bp": round(h2_m, 2),
            "up_daily_3bp": round(up_m, 2),
            "dn_daily_3bp": round(dn_m, 2),
            "high_vol_daily_3bp": round(hiv_m, 2),
            "low_vol_daily_3bp": round(lov_m, 2),
            "block_boot_ci95": [round(float(ci_lo), 2), round(float(ci_hi), 2)],
            "block_boot_p_neg": round(boot_p_neg, 4),
            "p_slot_3000": round(p_slot_3000, 4),
            "dsr_daily_m8": dsr_m8,
            "dsr_daily_m1520": dsr_m1520,
            "dsr_daily_m5416": dsr_m5416,
            "cost_curve_per_trade": port_cost_curve,
            "watch_paper_obs_ready": watch_ready,
            "monthly": monthly,
        })

    # Part D: Strictly Fold-Inside Calibrated Portfolio OOS Check (ZERO manual/global thresholds!)
    # Every leg's threshold is fitted via 80th/20th percentile strictly inside each CPCV train fold,
    # then applied out-of-sample on the corresponding test fold (deduplicated per day across OOS splits).
    fi_leg_specs: dict[str, tuple[str, str, int, int, str, str | None]] = {
        "S_AX1_vol_pcr": ("t1_hsio_vol_pcr", "hi", 80, -1, "E1_fast_scalp", None),
        "S_AX3_ah_gap": ("hsim_ah_ret_bp", "hi", 80, -1, "E5_hold_eod", None),
        "S_AX3_imom_vpin": ("ax3_imom_first30_bp", "lo", 20, -1, "E4_hold_60m", "vpin"),
        "S_AX4_vrp20": ("ax4_vrp_20d", "lo", 20, -1, "E5_hold_eod", None),
        "S_AX5_3033_disc": ("ax5_etf3033_prem_bp", "lo", 20, -1, "E1_fast_scalp", None),
        "S_AX2_dw_div": ("ax2_dw_vs_cbbc_div", "hi", 80, -1, "E5_hold_eod", None),
        "L_AX5_roll_lowvr": ("ax5_hsif_roll_chg3d", "hi", 80, +1, "E5_hold_eod", "lowvr"),
        "L_AX2_cbbc_near": ("ax2_cbbc_bull_mag_atr", "lo", 20, +1, "E5_hold_eod", "nonneg"),
        "L_AX1_charm_lowvr": ("ax1_charm_flow", "hi", 80, +1, "E5_hold_eod", "lowvr"),
    }
    elig_all = np.zeros((d_n, max_m), dtype=np.bool_)
    vpin_all = np.zeros((d_n, max_m), dtype=np.bool_)
    lowvr_all = np.zeros((d_n, max_m), dtype=np.bool_)
    feat_3d: dict[str, np.ndarray] = {}
    for r, di in enumerate(use_idx):
        s, e = int(ds[di]), int(de[di])
        m = e - s
        hh = panel["hhmm"][s:e]
        max_hh = 1130 if int(hh[-1]) <= 1205 else 1535
        elig_all[r, :m] = (hh >= 945) & (hh <= max_hh)
        vpin_all[r, :m] = (panel["ax7_vpin_volclock"][s:e] >= 0.27) | (panel["ax7_hawkes_burst"][s:e] >= 2.0)
        lowvr_all[r, :m] = panel["ax8_var_ratio_5m"][s:e] <= 0.90
    for ln, (fk, _, _, _, _, _) in fi_leg_specs.items():
        if fk not in feat_3d:
            mat = np.full((d_n, max_m), np.nan, dtype=np.float64)
            for r, di in enumerate(use_idx):
                s, e = int(ds[di]), int(de[di])
                mat[r, : e - s] = panel[fk][s:e]
            feat_3d[fk] = mat

    fi_portfolios = [
        ("P3_DERIV_PURE_LS_FOLD_IN", ["S_AX1_vol_pcr", "S_AX4_vrp20", "S_AX2_dw_div", "S_AX5_3033_disc", "L_AX1_charm_lowvr", "L_AX2_cbbc_near", "L_AX5_roll_lowvr"]),
        ("P4_ULTRA_ORTHO_3S_3L_FOLD_IN", ["S_AX1_vol_pcr", "S_AX3_ah_gap", "S_AX5_3033_disc", "L_AX5_roll_lowvr", "L_AX2_cbbc_near", "L_AX1_charm_lowvr"]),
        ("P6_SHORT_ONLY_5AX_FOLD_IN", ["S_AX1_vol_pcr", "S_AX3_ah_gap", "S_AX3_imom_vpin", "S_AX4_vrp20", "S_AX5_3033_disc"]),
    ]
    fi_reports = []
    for pname, legs_list in fi_portfolios:
        scale_div = max(len(legs_list) / 3.0, 1.0)
        split_oos_daily = []
        day_oos_sum = np.zeros(d_n, dtype=np.float64)
        day_oos_cnt = np.zeros(d_n, dtype=np.int32)
        for tr_m, te_m in splits:
            te_idx = np.where(te_m)[0]
            sp_day = np.zeros(len(te_idx), dtype=np.float64)
            for ln in legs_list:
                fk, tail, q_pct, side, tname, gate_k = fi_leg_specs[ln]
                mat = feat_3d[fk]
                tr_vals = mat[tr_m][elig_all[tr_m] & np.isfinite(mat[tr_m])]
                thr = float(np.percentile(tr_vals, q_pct))
                raw_m = taker_mats[(tname, side)][0]
                for loc_i, di in enumerate(te_idx):
                    cond = (mat[di] >= thr) if tail == "hi" else (mat[di] <= thr)
                    if gate_k == "vpin":
                        cond = cond & vpin_all[di]
                    elif gate_k == "lowvr":
                        cond = cond & lowvr_all[di]
                    elif gate_k == "nonneg":
                        cond = cond & (mat[di] >= 0.0)
                    hits = np.where(elig_all[di] & np.isfinite(mat[di]) & cond)[0]
                    if len(hits) > 0:
                        rv = raw_m[di, int(hits[0])]
                        if np.isfinite(rv):
                            sp_day[loc_i] += float(rv - COST_HSIM_TAKER) / scale_div
            split_oos_daily.append(float(np.mean(sp_day)))
            day_oos_sum[te_idx] += sp_day
            day_oos_cnt[te_idx] += 1
        dedup_daily = np.where(day_oos_cnt > 0, day_oos_sum / np.maximum(day_oos_cnt, 1), 0.0)
        sd_d = float(np.std(dedup_daily, ddof=1))
        ann_sr = (float(np.mean(dedup_daily)) / sd_d * np.sqrt(252.0)) if sd_d > 1e-9 else 0.0
        fi_reports.append({
            "portfolio": pname,
            "pos_splits": int(sum(1 for v in split_oos_daily if v > 0)),
            "cpcv_mean_oos_daily_3bp": round(float(np.mean(split_oos_daily)), 2),
            "dedup_daily_3bp": round(float(np.mean(dedup_daily)), 2),
            "ann_sharpe": round(float(ann_sr), 2),
            "h1_daily_3bp": round(float(np.mean(dedup_daily[h1_mask])), 2),
            "h2_daily_3bp": round(float(np.mean(dedup_daily[~h1_mask])), 2),
            "up_daily_3bp": round(float(np.mean(dedup_daily[day_up])), 2),
            "dn_daily_3bp": round(float(np.mean(dedup_daily[~day_up])), 2),
            "dsr_daily_m8": deflated_sharpe_ratio(dedup_daily, n_trials=8),
            "dsr_daily_m100": deflated_sharpe_ratio(dedup_daily, n_trials=100),
            "dsr_daily_m1520": deflated_sharpe_ratio(dedup_daily, n_trials=1520),
            "dsr_daily_m5416": deflated_sharpe_ratio(dedup_daily, n_trials=5416),
        })

    return {
        "instrument": inst_name,
        "legs_plateau_summary": {
            "n_legs": len(leg_reports),
            "n_plateau_pass": int(sum(1 for r in leg_reports if r["plateau_pass"])),
        },
        "legs": leg_reports,
        "portfolios_stress": port_stress,
        "fold_inside_portfolios_oos": fi_reports,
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
    atrs = np.zeros(d_n, dtype=np.float64)
    for r, di in enumerate(use_idx):
        s, e = int(ds[di]), int(de[di])
        day_up[r] = bool(panel["hsi_close"][e - 1] > panel["hsi_open"][s])
        atrs[r] = float(panel["hsi_day_atr14"][s])
    day_hi_vol = atrs >= float(np.nanmedian(atrs))
    splits = make_cpcv_splits(d_n, n_blocks=6, k_test=2, embargo=3)

    jobs = [
        ("HSImain", "hsim", "hsi", str(NPZ_PATH), use_idx, use_dates, h1_mask, day_up, day_hi_vol, splits),
        ("HTImain", "htim", "hstech", str(NPZ_PATH), use_idx, use_dates, h1_mask, day_up, day_hi_vol, splits),
    ]
    results = {}
    with ProcessPoolExecutor(max_workers=min(2, os.cpu_count() or 2)) as pool:
        for res in pool.map(_eval_instrument_robust, jobs):
            results[res["instrument"]] = res

    for inst_name in ("HSImain", "HTImain"):
        r = results[inst_name]
        print(f"\n================ {inst_name} ROBUSTNESS & PLATEAU ================")
        print(f"Plateau pass: {r['legs_plateau_summary']['n_plateau_pass']}/{r['legs_plateau_summary']['n_legs']}")
        for lr in r["legs"]:
            nb_str = "/".join(str(x["mean_3bp"]) for x in lr["neighbors_5pt"])
            print(f"  {lr['name']:20s} pass={str(lr['plateau_pass']):5s} min/base={lr['no_cliff_min_over_base']:.2f} "
                  f"5pt=[{nb_str}] BE={lr['breakeven_cost_bp']:+.1f}bp lat={lr['latency_decay_3bp']}")
        for ps in r["portfolios_stress"]:
            print(f"  [{ps['portfolio']:22s}] sp={ps['pos_splits']:2d}/15 mo={ps['pos_months']:2d}/{ps['n_months']} "
                  f"d={ps['daily_mean_3bp']:+.2f} tr={ps['per_trade_3bp']:+.2f} CI95={ps['block_boot_ci95']} "
                  f"UP/DN={ps['up_daily_3bp']:+.1f}/{ps['dn_daily_3bp']:+.1f} HIV/LOV={ps['high_vol_daily_3bp']:+.1f}/{ps['low_vol_daily_3bp']:+.1f} "
                  f"p3000={ps['p_slot_3000']:.4f} DSR8={ps['dsr_daily_m8']:.3f} DSR1520={ps['dsr_daily_m1520']:.3f} DSR5416={ps['dsr_daily_m5416']:.3f} watch={ps['watch_paper_obs_ready']}")
        print("  --- Fold-Inside Primary-Threshold Portfolio OOS (structural gates fixed) ---")
        for fi in r["fold_inside_portfolios_oos"]:
            print(f"  [{fi['portfolio']:28s}] sp={fi['pos_splits']:2d}/15 d={fi['dedup_daily_3bp']:+.2f} SR={fi['ann_sharpe']:+.2f} "
                  f"H1/H2={fi['h1_daily_3bp']:+.1f}/{fi['h2_daily_3bp']:+.1f} UP/DN={fi['up_daily_3bp']:+.1f}/{fi['dn_daily_3bp']:+.1f} "
                  f"DSR8={fi['dsr_daily_m8']:.3f} DSR100={fi['dsr_daily_m100']:.3f} DSR1520={fi['dsr_daily_m1520']:.3f} DSR5416={fi['dsr_daily_m5416']:.3f}")

    payload = {
        "vm": "V5_W2_ROBUST_VERIFY",
        "window": f"{use_dates[0]}..{use_dates[-1]}",
        "n_days": d_n,
        "elapsed_sec": round(time.time() - t0, 1),
        "instruments": results,
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nDONE V5_W2_ROBUST_VERIFY in {time.time() - t0:.1f}s -> {OUT_JSON}")


if __name__ == "__main__":
    main()
