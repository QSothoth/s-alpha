"""V5 Wave-2 VM1 (`v5-w2-exec`): Deep Execution Anatomy & HSImain vs HTImain Dedicated Audit.

Tests 18 prior-threshold structural rules (10 SHORT + 8 LONG, ZERO full-sample quantile leakage)
across BOTH HSImain (HSI futures) and HTImain (HSTECH futures):
  1. Market Taker (t+1 OPEN, 3bp)
  2. Pure Passive Limit Pullback (pullback_atr in {0.04, 0.08, 0.12, 0.20}, wait in {3, 5, 10}, 1bp maker, cancel unfilled)
  3. Hybrid Limit-then-Chase (wait N bars at limit 1bp; if unfilled, chase at t+N+1 OPEN 3bp)
  4. Exact Adverse Selection Decomposition:
     Compare Taker return on FILLED-by-limit trades vs UNFILLED (runaway) trades!
  5. Independent 15-split Purged CPCV PBO, Bailey-Lopez de Prado DSR, and B=2000 Slot Permutation
     for HSImain and HTImain separately.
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
from studies.hk_index_internals.ensemble_features import EXIT_TEMPLATES, precompute_exit_matrices
from studies.hk_index_internals.v5_cpcv_core import (
    COST_HSIM_MAKER,
    COST_HSIM_TAKER,
    H1_END,
    V5_START,
    compute_pbo_from_matrix,
    deflated_sharpe_ratio,
    make_cpcv_splits,
)

NPZ_PATH = Path(".cache/hk_index_internals/panel_v5_8axis_full.npz")
META_PATH = Path(".cache/hk_index_internals/panel_v5_8axis_full_meta.json")
OUT_JSON = Path("studies/hk_index_internals/reports/v5_w2_exec_deep.json")

TPL_NAMES = ("E1_fast_scalp", "E2_swing_trail", "E4_hold_60m", "E5_hold_eod")
TPL_MAP = {t["name"]: t for t in EXIT_TEMPLATES if t["name"] in TPL_NAMES}

EXEC_CONFIGS: tuple[tuple[str, float, int, bool], ...] = (
    ("lim_004_w3_cancel", 0.04, 3, False),
    ("lim_008_w5_cancel", 0.08, 5, False),
    ("lim_012_w5_cancel", 0.12, 5, False),
    ("lim_020_w10_cancel", 0.20, 10, False),
    ("hyb_004_w3_chase", 0.04, 3, True),
    ("hyb_008_w5_chase", 0.08, 5, True),
    ("hyb_012_w5_chase", 0.12, 5, True),
    ("hyb_020_w10_chase", 0.20, 10, True),
)


def simulate_limit_or_chase_1m(
    op: np.ndarray,
    hi: np.ndarray,
    lo: np.ndarray,
    cl: np.ndarray,
    trig_rel: int,
    eod_rel: int,
    side: int,
    atr: float,
    template: dict[str, Any],
    pullback_atr: float = 0.08,
    max_wait: int = 5,
    chase: bool = False,
) -> tuple[float, float, int]:
    """Strictly conservative 1m passive limit pullback (with optional timeout market chase).

    Returns (net_bp, raw_bp, status) where status: 1=maker_fill, 2=chased_taker, 0=unfilled.
    """
    ref_px = float(cl[trig_rel])
    if not np.isfinite(ref_px) or ref_px <= 0:
        return np.nan, np.nan, 0
    use_atr = atr if (np.isfinite(atr) and atr > 0) else (ref_px * 0.015)
    lim_px = ref_px - side * pullback_atr * use_atr

    fill_rel = -1
    fill_px = np.nan
    status = 0
    last_w = min(trig_rel + max_wait, eod_rel - 2)
    for k in range(trig_rel + 1, last_w + 1):
        ok_o, ok_h, ok_l = float(op[k]), float(hi[k]), float(lo[k])
        if not (np.isfinite(ok_o) and np.isfinite(ok_h) and np.isfinite(ok_l)):
            continue
        if side > 0 and ok_l < lim_px:
            fill_rel = k
            fill_px = min(ok_o, lim_px)
            status = 1
            break
        if side < 0 and ok_h > lim_px:
            fill_rel = k
            fill_px = max(ok_o, lim_px)
            status = 1
            break

    if status == 0:
        if not chase:
            return np.nan, np.nan, 0
        chase_rel = min(trig_rel + max_wait + 1, eod_rel - 1)
        if chase_rel >= eod_rel:
            return np.nan, np.nan, 0
        c_px = float(op[chase_rel])
        if not np.isfinite(c_px) or c_px <= 0:
            return np.nan, np.nan, 0
        fill_rel = chase_rel
        fill_px = c_px
        status = 2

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
        # On fill bar (k == fill_rel) when filled by passive limit (status == 1), intra-bar
        # path ordering is unknown: conservatively check SL ONLY, NEVER allow same-bar TP or
        # trailing-stop best_px updates from potentially pre-fill extremes.
        bar_o = fill_px if k == fill_rel else ok_o
        if side > 0:
            if stop_px is not None and ok_l <= stop_px:
                exit_px = min(bar_o, stop_px)
                break
            if k == fill_rel and status == 1:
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
            if k == fill_rel and status == 1:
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
        return np.nan, np.nan, 0
    raw_bp = float(side * (exit_px / fill_px - 1.0) * 10000.0)
    cost = COST_HSIM_MAKER if status == 1 else COST_HSIM_TAKER
    return raw_bp - cost, raw_bp, status


def build_18_prior_rules(
    panel: dict[str, np.ndarray],
    use_idx: list[int],
    max_m: int,
) -> list[dict[str, Any]]:
    """Build 18 strictly prior-threshold rules (ZERO full-sample quantile fitting!)."""
    ds, de = panel["day_starts"], panel["day_ends"]
    d_n = len(use_idx)

    specs: list[tuple[str, str, int, str]] = [
        # 10 SHORT rules across AX1..AX8
        ("S01_AX1_vol_pcr_hi", "AX1", -1, "E1_fast_scalp"),
        ("S02_AX3_ah_gap_up", "AX3", -1, "E5_hold_eod"),
        ("S03_AX3_sb_outflow", "AX3", -1, "E1_fast_scalp"),
        ("S04_AX3_imom30_dn_vpin", "AX3+AX7", -1, "E4_hold_60m"),
        ("S05_AX4_vrp20_lo", "AX4", -1, "E5_hold_eod"),
        ("S06_AX4_bfly_hi", "AX4", -1, "E2_swing_trail"),
        ("S07_AX5_etf3033_disc", "AX5", -1, "E1_fast_scalp"),
        ("S08_AX5_etf2800_prem_vpin", "AX5+AX7", -1, "E1_fast_scalp"),
        ("S09_AX2_dw_cbbc_div_hi", "AX2", -1, "E5_hold_eod"),
        ("S10_V4_rsi15m_cbbc_bull", "AX8+AX2", -1, "E4_hold_60m"),
        # 8 LONG rules across AX1..AX8
        ("L01_AX5_roll_up_lowvr", "AX5+AX8", +1, "E5_hold_eod"),
        ("L02_AX5_roll_up_all", "AX5", +1, "E5_hold_eod"),
        ("L03_AX5_basis_lo_vpin", "AX5+AX7", +1, "E1_fast_scalp"),
        ("L04_AX2_cbbc_bull_mag_near", "AX2", +1, "E5_hold_eod"),
        ("L05_AX2_cbbc_ko_bear_lowvr", "AX2+AX8", +1, "E5_hold_eod"),
        ("L06_AX1_charm_pos_lowvr", "AX1+AX8", +1, "E5_hold_eod"),
        ("L07_AX6_cap_lt_ew_lunch", "AX6+AX3", +1, "E4_hold_60m"),
        ("L08_AX6_open_trin_lo_trend", "AX6+AX8", +1, "E2_swing_trail"),
    ]

    trig_mats = {sp[0]: np.zeros((d_n, max_m), dtype=np.bool_) for sp in specs}

    for r, di in enumerate(use_idx):
        s, e = int(ds[di]), int(de[di])
        m = e - s
        hh = panel["hhmm"][s:e]
        max_hh = 1130 if int(hh[-1]) <= 1205 else 1535
        el = (hh >= 945) & (hh <= max_hh)

        def g(k: str) -> np.ndarray:
            return panel[k][s:e]

        vpin_gate = (g("ax7_vpin_volclock") >= 0.27) | (g("ax7_hawkes_burst") >= 2.0)
        low_vr = g("ax8_var_ratio_5m") <= 0.90
        hi_vr = g("ax8_var_ratio_5m") >= 1.05
        lunch_win = (hh >= 1300) & (hh <= 1345)

        conds = {
            "S01_AX1_vol_pcr_hi": g("t1_hsio_vol_pcr") >= 1.40,
            "S02_AX3_ah_gap_up": g("hsim_ah_ret_bp") >= 55.0,
            "S03_AX3_sb_outflow": g("t1_sb_net_z10") <= -0.90,
            "S04_AX3_imom30_dn_vpin": (g("ax3_imom_first30_bp") <= -40.0) & vpin_gate,
            "S05_AX4_vrp20_lo": g("ax4_vrp_20d") <= 0.002,
            "S06_AX4_bfly_hi": g("ax4_iv_butterfly") >= 0.025,
            "S07_AX5_etf3033_disc": g("ax5_etf3033_prem_bp") <= -16.0,
            "S08_AX5_etf2800_prem_vpin": (g("ax5_etf2800_prem_bp") >= 12.0) & vpin_gate,
            "S09_AX2_dw_cbbc_div_hi": g("ax2_dw_vs_cbbc_div") >= 0.45,
            "S10_V4_rsi15m_cbbc_bull": (g("hsim_15m_rsi6") >= 85.0) & (g("ax2_cbbc_bull_mag_atr") >= 0.0) & (g("ax2_cbbc_bull_mag_atr") <= 1.2),
            "L01_AX5_roll_up_lowvr": (g("ax5_hsif_roll_chg3d") >= 5.0) & low_vr,
            "L02_AX5_roll_up_all": g("ax5_hsif_roll_chg3d") >= 5.0,
            "L03_AX5_basis_lo_vpin": (g("ax5_hsim_basis_z") <= -1.2) & vpin_gate,
            "L04_AX2_cbbc_bull_mag_near": (g("ax2_cbbc_bull_mag_atr") >= 0.0) & (g("ax2_cbbc_bull_mag_atr") <= 0.80),
            "L05_AX2_cbbc_ko_bear_lowvr": (g("ax2_cbbc_ko_imbal_15m") < 0.0) & (g("ax8_var_ratio_5m") <= 0.95),
            "L06_AX1_charm_pos_lowvr": (g("ax1_charm_flow") >= -0.60) & low_vr,
            "L07_AX6_cap_lt_ew_lunch": (g("ax6_cap_minus_ew_bp") <= -35.0) & lunch_win,
            "L08_AX6_open_trin_lo_trend": (g("ax6_open_trin_30m") <= -0.22) & hi_vr,
        }
        for name, cond in conds.items():
            trig_mats[name][r, :m] = cond & el

    rules = []
    for name, axis, side, def_tpl in specs:
        mat = trig_mats[name]
        has = mat.any(axis=1)
        d_hit = np.where(has)[0]
        m_hit = np.argmax(mat[d_hit], axis=1) if len(d_hit) > 0 else np.array([], dtype=np.int64)
        rules.append({
            "name": name,
            "axis": axis,
            "side": side,
            "default_tpl": def_tpl,
            "d_hit": d_hit,
            "m_hit": m_hit,
        })
    return rules


def _eval_instrument_worker(args: tuple) -> dict[str, Any]:
    inst_name, exec_s, atr_s, npz_str, use_idx, h1_mask, day_up, splits, rules = args
    with np.load(npz_str, allow_pickle=False) as z:
        panel = {k: z[k] for k in z.files}
    ds, de = panel["day_starts"], panel["day_ends"]
    d_n = len(use_idx)
    tpls = tuple(TPL_MAP[k] for k in TPL_NAMES)
    taker_mats = precompute_exit_matrices(panel, use_idx, exec_s, atr_s, templates=tpls)

    # Cache OHLC & scaled ATR & eod_rel per active day (exact same ATR scaling as precompute_exit_matrices!)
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

    rng = np.random.default_rng(20266100 + (0 if inst_name == "HSImain" else 500))
    n_trials_total = len(rules) * len(TPL_NAMES)
    is_cols: list[np.ndarray] = []
    oos_cols: list[np.ndarray] = []
    rule_reports: list[dict[str, Any]] = []

    for rule in rules:
        name = rule["name"]
        side = int(rule["side"])
        d_hit = rule["d_hit"]
        m_hit = rule["m_hit"]
        if len(d_hit) < 15:
            continue

        # Evaluate all 4 templates on taker first for CPCV PBO matrix
        tpl_stats: dict[str, dict[str, Any]] = {}
        for tname in TPL_NAMES:
            raw_m = taker_mats[(tname, side)][0]
            rf = raw_m[d_hit, m_hit]
            ok = np.isfinite(rf)
            if int(ok.sum()) < 15:
                continue
            dh = d_hit[ok]
            mh = m_hit[ok]
            net = rf[ok] - COST_HSIM_TAKER

            is_v = np.full(len(splits), np.nan)
            oos_v = np.full(len(splits), np.nan)
            for si_s, (tr_m, te_m) in enumerate(splits):
                itr, ite = tr_m[dh], te_m[dh]
                # Write IS strictly from train count ONLY (never peeking at test availability!)
                if int(itr.sum()) >= 8:
                    is_v[si_s] = float(np.mean(net[itr]))
                    oos_v[si_s] = float(np.mean(net[ite])) if int(ite.sum()) >= 1 else 0.0
            is_cols.append(is_v)
            oos_cols.append(oos_v)

            # B=2000 slot permutation
            obs_m = float(np.mean(net))
            ge = 0
            for _ in range(2000):
                pd = rng.choice(d_n, size=len(dh), replace=False)
                pv = raw_m[pd, mh] - COST_HSIM_TAKER
                okpv = np.isfinite(pv)
                if np.any(okpv) and float(np.mean(pv[okpv])) >= obs_m:
                    ge += 1
            p_slot = (ge + 1) / 2001.0

            h1_v = net[h1_mask[dh]]
            h2_v = net[~h1_mask[dh]]
            up_v = net[day_up[dh]]
            dn_v = net[~day_up[dh]]
            lt2 = float(np.mean(np.sort(net)[:-2])) if len(net) > 2 else obs_m
            tpl_stats[tname] = {
                "n": int(len(net)),
                "gross_bp": round(float(np.mean(rf[ok])), 2),
                "taker_3bp": round(obs_m, 2),
                "lt2_3bp": round(lt2, 2),
                "win_rate": round(float(np.mean(net > 0)), 3),
                "pos_splits": int(np.sum(np.nan_to_num(oos_v, nan=-1.0) > 0)),
                "h1_3bp": round(float(np.mean(h1_v)), 2) if len(h1_v) >= 5 else None,
                "h2_3bp": round(float(np.mean(h2_v)), 2) if len(h2_v) >= 5 else None,
                "up_3bp": round(float(np.mean(up_v)), 2) if len(up_v) >= 5 else None,
                "dn_3bp": round(float(np.mean(dn_v)), 2) if len(dn_v) >= 5 else None,
                "p_slot_2000": round(p_slot, 4),
                "dsr_rule_18": deflated_sharpe_ratio(net, n_trials=len(rules)),
                "dsr_all_72": deflated_sharpe_ratio(net, n_trials=n_trials_total),
            }

        def_tpl = rule["default_tpl"]
        if def_tpl not in tpl_stats:
            continue

        # Deep execution anatomy on the rule's prior default template
        tpl_obj = TPL_MAP[def_tpl]
        raw_m_def = taker_mats[(def_tpl, side)][0]
        exec_breakdown: dict[str, dict[str, Any]] = {}
        for cfg_name, pb_atr, m_wait, chase in EXEC_CONFIGS:
            nets = []
            statuses = []
            taker_on_maker = []
            taker_on_unfilled = []
            for r_i, t_i in zip(d_hit.tolist(), m_hit.tolist()):
                tk_raw = raw_m_def[r_i, t_i]
                if not np.isfinite(tk_raw):
                    continue
                tk_net = float(tk_raw - COST_HSIM_TAKER)
                op, hi, lo, cl, atr, eod_rel = day_ohlc[r_i]
                n_bp, _, st = simulate_limit_or_chase_1m(
                    op, hi, lo, cl, t_i, eod_rel, side, atr, tpl_obj,
                    pullback_atr=pb_atr, max_wait=m_wait, chase=chase,
                )
                if np.isfinite(n_bp):
                    nets.append(n_bp)
                    statuses.append(st)
                if st == 1:
                    taker_on_maker.append(tk_net)
                else:
                    taker_on_unfilled.append(tk_net)

            n_tot = len(taker_on_maker) + len(taker_on_unfilled)
            fill_rate = len(taker_on_maker) / n_tot if n_tot > 0 else 0.0
            adv_sel = (
                round(float(np.mean(taker_on_maker) - np.mean(taker_on_unfilled)), 2)
                if (len(taker_on_maker) >= 5 and len(taker_on_unfilled) >= 5)
                else None
            )
            exec_breakdown[cfg_name] = {
                "n_exec": len(nets),
                "maker_fill_rate": round(fill_rate, 3),
                "mean_net_bp": round(float(np.mean(nets)), 2) if len(nets) >= 8 else None,
                "taker_on_filled_bp": round(float(np.mean(taker_on_maker)), 2) if len(taker_on_maker) >= 5 else None,
                "taker_on_unfilled_bp": round(float(np.mean(taker_on_unfilled)), 2) if len(taker_on_unfilled) >= 5 else None,
                "adverse_selection_gap_bp": adv_sel,
                "dsr_18": deflated_sharpe_ratio(np.array(nets), n_trials=len(rules)) if len(nets) >= 10 else 0.0,
            }

        rule_reports.append({
            "name": name,
            "axis": rule["axis"],
            "side": "LONG" if side == 1 else "SHORT",
            "default_tpl": def_tpl,
            "default_taker": tpl_stats[def_tpl],
            "all_templates": tpl_stats,
            "execution_anatomy": exec_breakdown,
        })

    pbo = (
        compute_pbo_from_matrix(np.column_stack(is_cols), np.column_stack(oos_cols))
        if len(is_cols) >= 2
        else {"pbo": 1.0, "med_oos_rank": 0.5, "mean_oos_top1": 0.0}
    )

    # Aggregate adverse selection summary across all 18 rules per execution config
    agg_exec: dict[str, dict[str, Any]] = {}
    for cfg_name, pb_atr, m_wait, chase in EXEC_CONFIGS:
        fills = [r["execution_anatomy"][cfg_name]["maker_fill_rate"] for r in rule_reports]
        nets = [r["execution_anatomy"][cfg_name]["mean_net_bp"] for r in rule_reports if r["execution_anatomy"][cfg_name]["mean_net_bp"] is not None]
        tk_def = [r["default_taker"]["taker_3bp"] for r in rule_reports]
        gaps = [r["execution_anatomy"][cfg_name]["adverse_selection_gap_bp"] for r in rule_reports if r["execution_anatomy"][cfg_name]["adverse_selection_gap_bp"] is not None]
        agg_exec[cfg_name] = {
            "pullback_atr": pb_atr,
            "max_wait": m_wait,
            "chase": chase,
            "avg_maker_fill_rate": round(float(np.mean(fills)), 3) if fills else 0.0,
            "avg_net_bp": round(float(np.mean(nets)), 2) if nets else None,
            "avg_taker_baseline_bp": round(float(np.mean(tk_def)), 2) if tk_def else None,
            "avg_adverse_selection_gap_bp": round(float(np.mean(gaps)), 2) if gaps else None,
            "n_rules_measured": len(nets),
        }

    rule_reports.sort(key=lambda r: r["default_taker"]["taker_3bp"], reverse=True)
    return {
        "instrument": inst_name,
        "n_rules": len(rule_reports),
        "n_trials_all_tpls": len(is_cols),
        "cpcv_pbo": pbo,
        "aggregate_execution_vs_taker": agg_exec,
        "rules": rule_reports,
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

    h1_mask = np.array([d <= H1_END for d in use_dates], dtype=np.bool_)
    day_up = np.zeros(d_n, dtype=np.bool_)
    for r, di in enumerate(use_idx):
        s, e = int(ds[di]), int(de[di])
        day_up[r] = bool(panel["hsi_close"][e - 1] > panel["hsi_open"][s])

    rules = build_18_prior_rules(panel, use_idx, max_m)
    splits = make_cpcv_splits(d_n, n_blocks=6, k_test=2, embargo=3)

    jobs = [
        ("HSImain", "hsim", "hsi", str(NPZ_PATH), use_idx, h1_mask, day_up, splits, rules),
        ("HTImain", "htim", "hstech", str(NPZ_PATH), use_idx, h1_mask, day_up, splits, rules),
    ]
    results = {}
    with ProcessPoolExecutor(max_workers=min(2, os.cpu_count() or 2)) as pool:
        for res in pool.map(_eval_instrument_worker, jobs):
            results[res["instrument"]] = res

    for inst_name in ("HSImain", "HTImain"):
        r = results[inst_name]
        print(f"\n=== {inst_name} | CPCV PBO={r['cpcv_pbo']['pbo']:.3f} med_rank={r['cpcv_pbo']['med_oos_rank']:.3f} top1={r['cpcv_pbo']['mean_oos_top1']:+.2f}bp ===")
        for cname, cv in r["aggregate_execution_vs_taker"].items():
            print(f"  {cname:20s} fill={cv['avg_maker_fill_rate']:.0%} net={cv['avg_net_bp']} vs taker={cv['avg_taker_baseline_bp']} adv_sel_gap={cv['avg_adverse_selection_gap_bp']}")
        for rr in r["rules"][:8]:
            dt = rr["default_taker"]
            print(f"  {rr['name']:28s} {rr['side']:5s} {rr['default_tpl']:14s} n={dt['n']:3d} sp={dt['pos_splits']:2d}/15 taker={dt['taker_3bp']:+6.2f} h1/h2={dt['h1_3bp']}/{dt['h2_3bp']} p={dt['p_slot_2000']:.4f} dsr18={dt['dsr_rule_18']:.3f}")

    payload = {
        "vm": "V5_W2_EXEC_DEEP",
        "window": f"{use_dates[0]}..{use_dates[-1]}",
        "n_days": d_n,
        "elapsed_sec": round(time.time() - t0, 1),
        "instruments": results,
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nDONE V5_W2_EXEC_DEEP in {time.time() - t0:.1f}s -> {OUT_JSON}")


if __name__ == "__main__":
    main()
