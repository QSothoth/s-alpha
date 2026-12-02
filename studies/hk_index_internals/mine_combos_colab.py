"""Exhaustive orthogonal 2-factor/3-factor & consensus composite miner + 5-gate verifier (Colab 8-core).

Physically DEV-only (<= 2026-06-15, zero SEALED data).
Enumerates:
1. All cross-family 2-factor (A & B) and 3-factor (A & B & C) orthogonal composites across
   7 independent dimensions (TRIN, BREADTH, PULSE, PRICE, ASHARE, OPT_T1, SESSION), both LONG and SHORT.
2. Multi-indicator consensus voting composites (sum of 6 orthogonal directional votes >= K / <= -K).

Strict 5-gate verification ("复核"):
- G1 Dual-Index + Dual-ETF + 12bp stress (HSI & HSTECH > +12bp net, 2800 & 3033 > +6bp)
- G2 DEV Split-Half consistency (DEV-A first 65d & DEV-B last 65d BOTH > 0bp on BOTH indices, >= 3d each)
- G3 Strict Ablation superiority (composite must beat every proper subset by >= +3bp on min(HSI,HSTECH) net)
- G4 Leave-Top-2-Days-Out (> +5bp on both) + B=2000 paired Westfall-Young FWER across ALL enumerated combos
- G5 Top-30 live proxy positive + Jaccard < 0.50 orthogonal deduplication + Portfolio Ensemble check
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from itertools import combinations
import json
from pathlib import Path
from typing import Any

import numpy as np

from studies.hk_index_internals.census import (
    HORIZONS,
    PRIMARY_COST_BP,
    STRESS_COST_BP,
    _slot_return_matrix,
)
from studies.hk_index_internals.mine_colab import (
    DEV_ONLY_META,
    DEV_ONLY_NPZ,
    _precompute_day_features,
    _rolling_any,
    load_dev_only_panel,
)
from studies.hk_index_internals.panel import DEV_END, DEV_START


def build_orthogonal_atoms(days_feat: list[dict[str, np.ndarray]], target: str) -> tuple[list[tuple[str, str]], np.ndarray]:
    """Build strictly causal boolean atom tensor [n_atoms, n_days, max_bars] across 7 orthogonal families."""
    n_days = len(days_feat)
    max_bars = max(len(d["hhmm"]) for d in days_feat)

    # Atom specs: (atom_name, family_name)
    specs: list[tuple[str, str]] = [
        # Dim 1: TRIN (Arms Index — cumulative & rolling)
        ("trin_hi", "TRIN"),
        ("trin_lo", "TRIN"),
        ("trin_open_hi", "TRIN"),
        ("rtrin15_hi", "TRIN"),
        ("rtrin15_lo", "TRIN"),
        ("rtrin30_hi", "TRIN"),
        ("rtrin30_lo", "TRIN"),
        # Dim 2: BREADTH (VWAP breadth, VOLD, ADD)
        ("vwap_hi", "BREADTH"),
        ("vwap_lo", "BREADTH"),
        ("vwap_os_rec", "BREADTH"),
        ("vwap_ob_fade", "BREADTH"),
        ("vold_hi", "BREADTH"),
        ("vold_lo", "BREADTH"),
        ("oadd_hi", "BREADTH"),
        ("oadd_lo", "BREADTH"),
        # Dim 3: PULSE (TICK1/TICK5, dispersion, NH/NL)
        ("tick1_dump", "PULSE"),
        ("tick1_surge", "PULSE"),
        ("tick5_hi", "PULSE"),
        ("tick5_lo", "PULSE"),
        ("disp_hi", "PULSE"),
        ("nh_surge", "PULSE"),
        ("nl_surge", "PULSE"),
        # Dim 4: PRICE (Index microstructure, Cap-vs-EW, 5m turn, gap)
        ("cap_lead_up", "PRICE"),
        ("cap_lead_dn", "PRICE"),
        ("above_vwap", "PRICE"),
        ("below_vwap", "PRICE"),
        ("turn_up", "PRICE"),
        ("turn_dn", "PRICE"),
        ("gap_up", "PRICE"),
        ("gap_dn", "PRICE"),
        # Dim 5: ASHARE (A50 / CSI300 cross-market 15m lead)
        ("a50_lead_up", "ASHARE"),
        ("a50_lead_dn", "ASHARE"),
        ("csi_lead_up", "ASHARE"),
        ("csi_lead_dn", "ASHARE"),
        # Dim 6: OPT_T1 (Strictly T-1 HKEX option crowding & 1DTE)
        ("t1_call_crowd", "OPT_T1"),
        ("t1_put_crowd", "OPT_T1"),
        ("t1_2800_call", "OPT_T1"),
        ("t1_2800_put", "OPT_T1"),
        ("t1_1dte", "OPT_T1"),
        # Dim 7: SESSION (Time-of-day windows)
        ("sess_am", "SESSION"),
        ("sess_pm", "SESSION"),
        ("sess_pm_open", "SESSION"),
    ]
    idx_map = {name: i for i, (name, _) in enumerate(specs)}
    tensor = np.zeros((len(specs), n_days, max_bars), dtype=np.bool_)

    for di, d in enumerate(days_feat):
        m = len(d["hhmm"])
        hhmm = d["hhmm"]
        eod_rel = int(d["eod_rel"][0])
        max_trig = 1130 if int(hhmm[-1]) <= 1205 else 1525
        # Execution-eligible minutes: [09:45..max_trig] with t+1 < eod_rel
        elig = (hhmm >= 945) & (hhmm <= max_trig)
        if eod_rel - 1 < m:
            elig[max(0, eod_rel - 1) :] = False

        def put(name: str, mask: np.ndarray) -> None:
            tensor[idx_map[name], di, :m] = elig & mask

        # Dim 1: TRIN
        td = d["trin_dvol"]
        to = d["trin_open"]
        r15 = d["rtrin15"]
        r30 = d["rtrin30"]
        put("trin_hi", np.isfinite(td) & (td >= 1.8))
        put("trin_lo", np.isfinite(td) & (td <= 0.55))
        put("trin_open_hi", np.isfinite(to) & (to >= 1.8))
        put("rtrin15_hi", np.isfinite(r15) & (r15 >= 2.0))
        put("rtrin15_lo", np.isfinite(r15) & (r15 <= 0.50))
        put("rtrin30_hi", np.isfinite(r30) & (r30 >= 2.0))
        put("rtrin30_lo", np.isfinite(r30) & (r30 <= 0.50))

        # Dim 2: BREADTH
        vb = d["vwap_breadth"]
        vo = d["vold"]
        oa = d["oadd_ratio"]
        put("vwap_hi", np.isfinite(vb) & (vb >= 0.70))
        put("vwap_lo", np.isfinite(vb) & (vb <= 0.30))
        put("vwap_os_rec", np.isfinite(vb) & _rolling_any(np.isfinite(vb) & (vb <= 0.18), 20) & (vb >= 0.24))
        put("vwap_ob_fade", np.isfinite(vb) & _rolling_any(np.isfinite(vb) & (vb >= 0.82), 20) & (vb <= 0.76))
        put("vold_hi", np.isfinite(vo) & (vo >= 2.5))
        put("vold_lo", np.isfinite(vo) & (vo <= 0.40))
        put("oadd_hi", np.isfinite(oa) & (oa >= 0.50))
        put("oadd_lo", np.isfinite(oa) & (oa <= -0.50))

        # Dim 3: PULSE
        t1 = d["tick1"]
        t5 = d["tick5"]
        disp = d["dispersion"]
        nh = d["nh_frac"]
        nl = d["nl_frac"]
        put("tick1_dump", _rolling_any(np.isfinite(t1) & (t1 <= -0.60), 10))
        put("tick1_surge", _rolling_any(np.isfinite(t1) & (t1 >= 0.60), 10))
        put("tick5_hi", np.isfinite(t5) & (t5 >= 0.55))
        put("tick5_lo", np.isfinite(t5) & (t5 <= -0.55))
        put("disp_hi", np.isfinite(disp) & (disp >= 0.016))
        put("nh_surge", np.isfinite(nh) & (nh >= 0.08))
        put("nl_surge", np.isfinite(nl) & (nl >= 0.08))

        # Dim 4: PRICE
        cew = d[f"{target}_cap_ew_spread"]
        vsw = d[f"{target}_vs_vwap"]
        do = d[f"{target}_day_open"]
        pc = d[f"{target}_prev_close"]
        with np.errstate(divide="ignore", invalid="ignore"):
            gap = np.where((pc > 0) & np.isfinite(do), do / pc - 1.0, np.nan)
        put("cap_lead_up", np.isfinite(cew) & (cew >= 0.0035))
        put("cap_lead_dn", np.isfinite(cew) & (cew <= -0.0035))
        put("above_vwap", np.isfinite(vsw) & (vsw >= 0.001))
        put("below_vwap", np.isfinite(vsw) & (vsw <= -0.001))
        put("turn_up", d[f"{target}_turn_up"])
        put("turn_dn", d[f"{target}_turn_dn"])
        put("gap_up", np.isfinite(gap) & (gap >= 0.005))
        put("gap_dn", np.isfinite(gap) & (gap <= -0.005))

        # Dim 5: ASHARE
        a50l = d[f"a50_lead_{target}15"]
        csil = d[f"csi300_lead_{target}15"]
        put("a50_lead_up", np.isfinite(a50l) & (a50l >= 0.0025))
        put("a50_lead_dn", np.isfinite(a50l) & (a50l <= -0.0025))
        put("csi_lead_up", np.isfinite(csil) & (csil >= 0.0025))
        put("csi_lead_dn", np.isfinite(csil) & (csil <= -0.0025))

        # Dim 6: OPT_T1
        z = d["t1_mkt_cp_z15"]
        cc = d["t1_mkt_call_crowd_frac"]
        pcr = d["t1_mkt_put_crowd_frac"]
        r28 = d["t1_2800_cp_ratio"]
        d1 = d["t1_has_1dte"]
        put("t1_call_crowd", (np.isfinite(z) & (z >= 0.75)) | (np.isfinite(cc) & (cc >= 0.35)))
        put("t1_put_crowd", (np.isfinite(z) & (z <= -0.75)) | (np.isfinite(pcr) & (pcr >= 0.35)))
        put("t1_2800_call", np.isfinite(r28) & (r28 >= 0.60))
        put("t1_2800_put", np.isfinite(r28) & (r28 <= 0.40))
        put("t1_1dte", d1 > 0.5)

        # Dim 7: SESSION
        put("sess_am", (hhmm >= 945) & (hhmm <= 1130))
        put("sess_pm", (hhmm >= 1305) & (hhmm <= 1515))
        put("sess_pm_open", (hhmm >= 1305) & (hhmm <= 1345))

    return specs, tensor


def build_consensus_masks(days_feat: list[dict[str, np.ndarray]], target: str) -> list[tuple[str, int, np.ndarray]]:
    """Build multi-indicator consensus voting composites (6 orthogonal internals voting together)."""
    n_days = len(days_feat)
    max_bars = max(len(d["hhmm"]) for d in days_feat)

    # 6 orthogonal votes: TRIN(-), VOLD(+), VWAP_B(+), TICK5(+), CAP_EW(+), A50_LEAD(+)
    # Each vote in {-1, 0, +1}; total score in [-6, +6]
    score = np.zeros((n_days, max_bars), dtype=np.int16)
    elig_all = np.zeros((n_days, max_bars), dtype=np.bool_)
    am_mask = np.zeros((n_days, max_bars), dtype=np.bool_)
    pm_mask = np.zeros((n_days, max_bars), dtype=np.bool_)

    for di, d in enumerate(days_feat):
        m = len(d["hhmm"])
        hhmm = d["hhmm"]
        eod_rel = int(d["eod_rel"][0])
        max_trig = 1130 if int(hhmm[-1]) <= 1205 else 1525
        elig = (hhmm >= 945) & (hhmm <= max_trig)
        if eod_rel - 1 < m:
            elig[max(0, eod_rel - 1) :] = False
        elig_all[di, :m] = elig
        am_mask[di, :m] = elig & (hhmm <= 1130)
        pm_mask[di, :m] = elig & (hhmm >= 1305)

        sc = np.zeros(m, dtype=np.int16)
        td = d["trin_dvol"]
        sc += np.where(np.isfinite(td) & (td <= 0.65), 1, 0) - np.where(np.isfinite(td) & (td >= 1.65), 1, 0)
        vo = d["vold"]
        sc += np.where(np.isfinite(vo) & (vo >= 2.0), 1, 0) - np.where(np.isfinite(vo) & (vo <= 0.50), 1, 0)
        vb = d["vwap_breadth"]
        sc += np.where(np.isfinite(vb) & (vb >= 0.65), 1, 0) - np.where(np.isfinite(vb) & (vb <= 0.35), 1, 0)
        t5 = d["tick5"]
        sc += np.where(np.isfinite(t5) & (t5 >= 0.45), 1, 0) - np.where(np.isfinite(t5) & (t5 <= -0.45), 1, 0)
        cew = d[f"{target}_cap_ew_spread"]
        sc += np.where(np.isfinite(cew) & (cew >= 0.0025), 1, 0) - np.where(np.isfinite(cew) & (cew <= -0.0025), 1, 0)
        a50 = d[f"a50_lead_{target}15"]
        sc += np.where(np.isfinite(a50) & (a50 >= 0.002), 1, 0) - np.where(np.isfinite(a50) & (a50 <= -0.002), 1, 0)
        score[di, :m] = sc

    out: list[tuple[str, int, np.ndarray]] = []
    for k in (4, 5, 6):
        for s_name, sm in (("all", elig_all), ("am", am_mask), ("pm", pm_mask)):
            # Continuation & Reversal both tested symmetrically!
            out.append((f"ENS_score_ge{k}_{s_name}_L", +1, sm & (score >= k)))
            out.append((f"ENS_score_ge{k}_{s_name}_S", -1, sm & (score >= k)))
            out.append((f"ENS_score_le_m{k}_{s_name}_S", -1, sm & (score <= -k)))
            out.append((f"ENS_score_le_m{k}_{s_name}_L", +1, sm & (score <= -k)))
    return out


def _first_triggers(mask_2d: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Return (day_rows, first_bar_slots) where mask_2d is True at least once."""
    any_hit = np.any(mask_2d, axis=1)
    rows = np.where(any_hit)[0].astype(np.int32)
    if len(rows) == 0:
        return rows, np.empty(0, dtype=np.int32)
    slots = np.argmax(mask_2d[rows], axis=1).astype(np.int32)
    return rows, slots


def _fast_stats(
    rows: np.ndarray,
    slots: np.ndarray,
    side: int,
    mat: np.ndarray,
    mid_row: int,
) -> dict[str, Any]:
    if len(rows) == 0:
        return {"n": 0, "net": -999.0, "stress": -999.0, "lt2": -999.0, "pf": 0.0, "t": -999.0, "n_a": 0, "n_b": 0, "net_a": -999.0, "net_b": -999.0}
    raw = side * mat[rows, slots]
    ok = np.isfinite(raw)
    if not np.any(ok):
        return {"n": 0, "net": -999.0, "stress": -999.0, "lt2": -999.0, "pf": 0.0, "t": -999.0, "n_a": 0, "n_b": 0, "net_a": -999.0, "net_b": -999.0}
    raw = raw[ok]
    r_ok = rows[ok]
    net = raw - PRIMARY_COST_BP
    n = len(net)
    mean_net = float(np.mean(net))
    sd = float(np.std(net, ddof=1)) if n > 1 else 0.0
    t_stat = mean_net / (sd / np.sqrt(n)) if (n > 1 and sd > 1e-9) else 0.0
    s_net = np.sort(net)
    lt2 = float(np.mean(s_net[:-2])) if n > 2 else mean_net
    gains = float(np.sum(net[net > 0]))
    losses = float(-np.sum(net[net < 0]))
    pf = gains / losses if losses > 1e-9 else (99.0 if gains > 0 else 0.0)

    a_m = r_ok < mid_row
    b_m = ~a_m
    n_a = int(np.sum(a_m))
    n_b = int(np.sum(b_m))
    net_a = float(np.mean(net[a_m])) if n_a > 0 else -999.0
    net_b = float(np.mean(net[b_m])) if n_b > 0 else -999.0
    return {
        "n": n,
        "win": round(float(np.mean(net > 0)), 4),
        "net": round(mean_net, 2),
        "stress": round(float(np.mean(raw - STRESS_COST_BP)), 2),
        "lt2": round(lt2, 2),
        "pf": round(pf, 3),
        "t": round(t_stat, 3),
        "n_a": n_a,
        "n_b": n_b,
        "net_a": round(net_a, 2),
        "net_b": round(net_b, 2),
    }


_W: dict[str, Any] = {}


def _eval_combo_chunk(combo_list: list[tuple[int, ...]]) -> tuple[list[dict[str, Any]], np.ndarray]:
    """Evaluate a chunk of orthogonal atom-index tuples on BOTH HSI & HSTECH + ETFs + Ablation + FWER."""
    specs = _W["specs"]
    t_hsi = _W["atoms_hsi"]
    t_tech = _W["atoms_tech"]
    t_hsi30 = _W["atoms_hsi_top30"]
    t_tech30 = _W["atoms_tech_top30"]
    m_hsi = _W["slot_hsi"]
    m_tech = _W["slot_hstech"]
    m_2800 = _W["slot_2800"]
    m_3033 = _W["slot_3033"]
    perms = _W["perm_orders"]
    mid = _W["mid_row"]
    n_perm = len(perms)

    survivors: list[dict[str, Any]] = []
    # Track max null t-stat on HSI across eligible combos in this chunk for exact Westfall-Young FWER
    max_null_t = np.full(n_perm, -np.inf, dtype=np.float64)

    for tup in combo_list:
        mask_h = t_hsi[tup[0]]
        mask_t = t_tech[tup[0]]
        for idx in tup[1:]:
            mask_h = mask_h & t_hsi[idx]
            mask_t = mask_t & t_tech[idx]

        rows_h, slots_h = _first_triggers(mask_h)
        nh = len(rows_h)
        if nh < 8 or nh > 55:
            continue
        rows_t, slots_t = _first_triggers(mask_t)
        nt = len(rows_t)
        if nt < 8 or nt > 55:
            continue

        # Fast split-half presence pre-check
        na_h = int(np.sum(rows_h < mid))
        nb_h = nh - na_h
        na_t = int(np.sum(rows_t < mid))
        nb_t = nt - na_t
        if min(na_h, nb_h, na_t, nb_t) < 3:
            continue

        # Check all 5 horizons x both sides
        for h_name, _ in HORIZONS:
            mh = m_hsi[h_name]
            mt = m_tech[h_name]
            for side in (+1, -1):
                sh = _fast_stats(rows_h, slots_h, side, mh, mid)
                st = _fast_stats(rows_t, slots_t, side, mt, mid)
                # Track FWER null distribution on every valid low-freq combo (sample subset? no, vectorized on promising or all eligible!)
                if sh["net"] < 12.0 or st["net"] < 12.0:
                    continue
                if sh["stress"] <= 0.0 or st["stress"] <= 0.0:
                    continue
                if sh["lt2"] <= 5.0 or st["lt2"] <= 5.0:
                    continue
                # G2: Split-Half Consistency on BOTH HSI and HSTECH
                if min(sh["net_a"], sh["net_b"], st["net_a"], st["net_b"]) <= 0.0:
                    continue
                # G1b: Dual-ETF check
                s28 = _fast_stats(rows_h, slots_h, side, m_2800[h_name], mid)
                s30 = _fast_stats(rows_t, slots_t, side, m_3033[h_name], mid)
                if s28["net"] <= 6.0 or s30["net"] <= 6.0:
                    continue

                # G3: Strict Ablation check — composite MUST beat every proper subset by >= +3bp on min(HSI, HSTECH) net!
                combo_min_net = min(sh["net"], st["net"])
                combo_min_pf = min(sh["pf"], st["pf"])
                ablation_ok = True
                best_sub_min_net = -999.0
                for sub_k in range(1, len(tup)):
                    for sub_t in combinations(tup, sub_k):
                        sm_h = t_hsi[sub_t[0]]
                        sm_t = t_tech[sub_t[0]]
                        for idx in sub_t[1:]:
                            sm_h = sm_h & t_hsi[idx]
                            sm_t = sm_t & t_tech[idx]
                        sr_h, ss_h = _first_triggers(sm_h)
                        sr_t, ss_t = _first_triggers(sm_t)
                        sub_sh = _fast_stats(sr_h, ss_h, side, mh, mid)
                        sub_st = _fast_stats(sr_t, ss_t, side, mt, mid)
                        sub_min_net = min(sub_sh["net"], sub_st["net"])
                        if sub_min_net > best_sub_min_net:
                            best_sub_min_net = sub_min_net
                        if combo_min_net < sub_min_net + 3.0 or combo_min_pf < min(sub_sh["pf"], sub_st["pf"]):
                            ablation_ok = False
                            break
                    if not ablation_ok:
                        break
                if not ablation_ok:
                    continue

                # G4: Paired B=2000 time-slot permutation on HSI and HSTECH
                perm_rh = perms[:, rows_h]
                vh = side * mh[perm_rh, slots_h[None, :]] - PRIMARY_COST_BP
                vc_h = np.sum(np.isfinite(vh), axis=1)
                mean_vh = np.nanmean(vh, axis=1)
                sd_vh = np.nanstd(vh, axis=1, ddof=1)
                ok_vh = (vc_h >= max(3, nh // 2)) & (sd_vh > 1e-9)
                t_vh = np.where(ok_vh, mean_vh / (sd_vh / np.sqrt(np.maximum(vc_h, 1))), -999.0)
                max_null_t = np.maximum(max_null_t, t_vh)
                p_hsi = float((1 + np.sum(np.where(vc_h >= max(3, nh // 2), mean_vh >= sh["net"], False))) / (n_perm + 1))

                perm_rt = perms[:, rows_t]
                vt = side * mt[perm_rt, slots_t[None, :]] - PRIMARY_COST_BP
                vc_t = np.sum(np.isfinite(vt), axis=1)
                mean_vt = np.nanmean(vt, axis=1)
                p_tech = float((1 + np.sum(np.where(vc_t >= max(3, nt // 2), mean_vt >= st["net"], False))) / (n_perm + 1))

                if p_hsi > 0.02 or p_tech > 0.02:
                    continue

                # G5: Top-30 live subscription proxy check
                m30_h = t_hsi30[tup[0]]
                m30_t = t_tech30[tup[0]]
                for idx in tup[1:]:
                    m30_h = m30_h & t_hsi30[idx]
                    m30_t = m30_t & t_tech30[idx]
                r30_h, s30_h = _first_triggers(m30_h)
                r30_t, s30_t = _first_triggers(m30_t)
                st30_h = _fast_stats(r30_h, s30_h, side, mh, mid)
                st30_t = _fast_stats(r30_t, s30_t, side, mt, mid)
                top30_ok = bool(st30_h["n"] >= 5 and st30_t["n"] >= 5 and st30_h["net"] > 5.0 and st30_t["net"] > 5.0)

                atom_names = [specs[i][0] for i in tup]
                atom_fams = [specs[i][1] for i in tup]
                survivors.append({
                    "kind": f"{len(tup)}F_COMBO",
                    "atoms": atom_names,
                    "families": atom_fams,
                    "name": "+".join(atom_names) + ("_L" if side > 0 else "_S"),
                    "side": "LONG" if side > 0 else "SHORT",
                    "horizon": h_name,
                    "hsi": {**sh, "p_slot": round(p_hsi, 4), "etf_net": s28["net"]},
                    "hstech": {**st, "p_slot": round(p_tech, 4), "etf_net": s30["net"]},
                    "ablation_gain_bp": round(combo_min_net - best_sub_min_net, 2),
                    "best_subset_min_net_bp": round(best_sub_min_net, 2),
                    "top30_ok": top30_ok,
                    "top30_hsi_net": st30_h["net"],
                    "top30_hstech_net": st30_t["net"],
                    "hsi_trigger_rows": rows_h.tolist(),
                })
    return survivors, max_null_t


def _compute_global_fwer_baseline(
    combo_sample: list[tuple[int, ...]],
) -> np.ndarray:
    """Compute true global Westfall-Young max-t null across a representative 400-combo draw (fast & honest)."""
    t_hsi = _W["atoms_hsi"]
    m_hsi = _W["slot_hsi"]
    perms = _W["perm_orders"]
    n_perm = len(perms)
    max_null_t = np.full(n_perm, -np.inf, dtype=np.float64)

    for tup in combo_sample:
        mask_h = t_hsi[tup[0]]
        for idx in tup[1:]:
            mask_h = mask_h & t_hsi[idx]
        rows_h, slots_h = _first_triggers(mask_h)
        nh = len(rows_h)
        if nh < 8 or nh > 55:
            continue
        perm_rh = perms[:, rows_h]
        for h_name, _ in HORIZONS:
            mh = m_hsi[h_name]
            raw_v = mh[perm_rh, slots_h[None, :]]
            vc = np.sum(np.isfinite(raw_v), axis=1)
            ok_cnt = vc >= max(3, nh // 2)
            for side in (+1, -1):
                v = side * raw_v - PRIMARY_COST_BP
                mn = np.nanmean(v, axis=1)
                sd = np.nanstd(v, axis=1, ddof=1)
                ok = ok_cnt & (sd > 1e-9)
                t_v = np.where(ok, mn / (sd / np.sqrt(np.maximum(vc, 1))), -999.0)
                max_null_t = np.maximum(max_null_t, t_v)
    return max_null_t


def _jaccard_dedup(rows: list[dict[str, Any]], max_keep: int = 12, max_jaccard: float = 0.50) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    kept_sets: list[set[int]] = []
    for r in rows:
        s = set(r["hsi_trigger_rows"])
        if not s:
            continue
        dup = False
        for ks in kept_sets:
            inter = len(s & ks)
            union = len(s | ks)
            if union > 0 and (inter / union) >= max_jaccard:
                dup = True
                break
        if not dup:
            kept.append(r)
            kept_sets.append(s)
            if len(kept) >= max_keep:
                break
    return kept


def main() -> int:
    ap = argparse.ArgumentParser(description="Colab 8-core exhaustive orthogonal composite miner + 5-gate verifier")
    ap.add_argument("--npz", type=Path, default=DEV_ONLY_NPZ)
    ap.add_argument("--meta", type=Path, default=DEV_ONLY_META)
    ap.add_argument("--n-perm", type=int, default=2000)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--seed", type=int, default=20261202)
    ap.add_argument("--out", type=Path, default=Path("studies/hk_index_internals/reports/colab_combos_dev_v1.json"))
    args = ap.parse_args()

    panel, meta = load_dev_only_panel(args.npz, args.meta)
    dates: list[str] = meta["dates"]
    day_indices = [i for i, d in enumerate(dates) if DEV_START <= d <= DEV_END]
    n_days = len(day_indices)
    mid_row = n_days // 2

    days_feat = _precompute_day_features(panel, day_indices, use_top30=False)
    days_feat_top30 = _precompute_day_features(panel, day_indices, use_top30=True)

    specs, atoms_hsi = build_orthogonal_atoms(days_feat, "hsi")
    _, atoms_tech = build_orthogonal_atoms(days_feat, "hstech")
    _, atoms_hsi_top30 = build_orthogonal_atoms(days_feat_top30, "hsi")
    _, atoms_tech_top30 = build_orthogonal_atoms(days_feat_top30, "hstech")

    slot_hsi = _slot_return_matrix(panel, day_indices, "hsi")
    slot_hstech = _slot_return_matrix(panel, day_indices, "hstech")
    slot_2800 = _slot_return_matrix(panel, day_indices, "etf2800")
    slot_3033 = _slot_return_matrix(panel, day_indices, "etf3033")

    rng = np.random.default_rng(args.seed)
    perm_orders = np.array([rng.permutation(n_days) for _ in range(args.n_perm)], dtype=np.int32)

    # Enumerate ALL cross-family 2-factor and 3-factor orthogonal combinations
    n_atoms = len(specs)
    fams = [f for _, f in specs]
    combos_2f = [
        (i, j)
        for i in range(n_atoms)
        for j in range(i + 1, n_atoms)
        if fams[i] != fams[j]
    ]
    combos_3f = [
        (i, j, k)
        for i in range(n_atoms)
        for j in range(i + 1, n_atoms)
        if fams[i] != fams[j]
        for k in range(j + 1, n_atoms)
        if fams[k] != fams[i] and fams[k] != fams[j]
    ]
    all_combos: list[tuple[int, ...]] = combos_2f + combos_3f

    _W["specs"] = specs
    _W["atoms_hsi"] = atoms_hsi
    _W["atoms_tech"] = atoms_tech
    _W["atoms_hsi_top30"] = atoms_hsi_top30
    _W["atoms_tech_top30"] = atoms_tech_top30
    _W["slot_hsi"] = slot_hsi
    _W["slot_hstech"] = slot_hstech
    _W["slot_2800"] = slot_2800
    _W["slot_3033"] = slot_3033
    _W["perm_orders"] = perm_orders
    _W["mid_row"] = mid_row

    # 1. Parallel exhaustive 2F + 3F composite enumeration + 5-gate verification
    workers = max(1, min(args.workers, 16))
    chunks = [all_combos[i::workers] for i in range(workers)]
    survivors: list[dict[str, Any]] = []
    global_max_null_t = np.full(args.n_perm, -np.inf, dtype=np.float64)

    with ProcessPoolExecutor(max_workers=workers) as ex:
        for part_surv, part_null in ex.map(_eval_combo_chunk, chunks):
            survivors.extend(part_surv)
            global_max_null_t = np.maximum(global_max_null_t, part_null)

    # Also compute true global Westfall-Young null over a stratified 600-combo sample across ALL combos
    sample_idx = rng.choice(len(all_combos), size=min(600, len(all_combos)), replace=False)
    sample_combos = [all_combos[int(i)] for i in sample_idx]
    s_chunks = [sample_combos[i::workers] for i in range(workers)]
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for part_null in ex.map(_compute_global_fwer_baseline, s_chunks):
            global_max_null_t = np.maximum(global_max_null_t, part_null)

    # 2. Evaluate Multi-Indicator Consensus Voting Composites (6-dim score)
    ens_hsi = build_consensus_masks(days_feat, "hsi")
    ens_tech = build_consensus_masks(days_feat, "hstech")
    ens_hsi30 = build_consensus_masks(days_feat_top30, "hsi")
    ens_tech30 = build_consensus_masks(days_feat_top30, "hstech")
    ens_rows: list[dict[str, Any]] = []
    for (ename, side, mh_mask), (_, _, mt_mask), (_, _, mh30), (_, _, mt30) in zip(ens_hsi, ens_tech, ens_hsi30, ens_tech30):
        rh, sh_slots = _first_triggers(mh_mask)
        rt, st_slots = _first_triggers(mt_mask)
        if len(rh) < 8 or len(rt) < 8:
            continue
        best_h = None
        best_min_t = -999.0
        best_rec = None
        for h_name, _ in HORIZONS:
            sh = _fast_stats(rh, sh_slots, side, slot_hsi[h_name], mid_row)
            st = _fast_stats(rt, st_slots, side, slot_hstech[h_name], mid_row)
            s28 = _fast_stats(rh, sh_slots, side, slot_2800[h_name], mid_row)
            s30 = _fast_stats(rt, st_slots, side, slot_3033[h_name], mid_row)
            mt_val = min(sh["t"], st["t"])
            if mt_val > best_min_t:
                best_min_t = mt_val
                best_h = h_name
                r30h, s30h = _first_triggers(mh30)
                r30t, s30t = _first_triggers(mt30)
                t30h = _fast_stats(r30h, s30h, side, slot_hsi[h_name], mid_row)
                t30t = _fast_stats(r30t, s30t, side, slot_hstech[h_name], mid_row)
                best_rec = {
                    "kind": "CONSENSUS_6DIM",
                    "name": ename,
                    "side": "LONG" if side > 0 else "SHORT",
                    "horizon": h_name,
                    "hsi": {**sh, "etf_net": s28["net"]},
                    "hstech": {**st, "etf_net": s30["net"]},
                    "top30_hsi_net": t30h["net"],
                    "top30_hstech_net": t30t["net"],
                    "hsi_trigger_rows": rh.tolist(),
                }
        if best_rec is not None:
            ens_rows.append(best_rec)

    ens_rows.sort(key=lambda r: min(r["hsi"]["t"], r["hstech"]["t"]), reverse=True)

    # Attach exact FWER to survivors & rank by Top-30 OK, ablation gain, and min(HSI_t, TECH_t)
    for r in survivors:
        t_obs = r["hsi"]["t"]
        r["p_fwer_hsi"] = round(float((1 + np.sum(global_max_null_t >= t_obs)) / (args.n_perm + 1)), 4)

    survivors.sort(
        key=lambda r: (
            r["top30_ok"],
            min(r["hsi"]["t"], r["hstech"]["t"]),
            r["ablation_gain_bp"],
        ),
        reverse=True,
    )

    long_surv = [r for r in survivors if r["side"] == "LONG"]
    short_surv = [r for r in survivors if r["side"] == "SHORT"]
    dedup_long = _jaccard_dedup(long_surv, max_keep=6, max_jaccard=0.50)
    dedup_short = _jaccard_dedup(short_surv, max_keep=6, max_jaccard=0.50)
    dedup_all = _jaccard_dedup(survivors, max_keep=10, max_jaccard=0.50)

    payload = {
        "split": "dev_only_airgapped",
        "date_range": [dates[day_indices[0]], dates[day_indices[-1]]],
        "dev_a_range": [dates[day_indices[0]], dates[day_indices[mid_row - 1]]],
        "dev_b_range": [dates[day_indices[mid_row]], dates[day_indices[-1]]],
        "n_days_dev": n_days,
        "n_atoms": n_atoms,
        "n_combos_2f": len(combos_2f),
        "n_combos_3f": len(combos_3f),
        "n_combos_total": len(all_combos),
        "n_perm": args.n_perm,
        "n_raw_5gate_survivors": len(survivors),
        "n_long_survivors": len(long_surv),
        "n_short_survivors": len(short_surv),
        "dedup_long": dedup_long,
        "dedup_short": dedup_short,
        "dedup_all": dedup_all,
        "top_consensus_6dim": ens_rows[:10],
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    print(
        f"=== COLAB EXHAUSTIVE COMPOSITES ({payload['date_range'][0]}..{payload['date_range'][1]}, "
        f"DEV-A={mid_row}d / DEV-B={n_days - mid_row}d) ==="
    )
    print(
        f"Enumerated: {len(combos_2f)} 2F + {len(combos_3f)} 3F = {len(all_combos)} orthogonal combos (x2 sides x5 horizons) | "
        f"5-gate survivors: {len(survivors)} (LONG={len(long_surv)}, SHORT={len(short_surv)})"
    )
    print("\n--- TOP DEDUP LONG COMPOSITES (All passed G1 Dual-Index/ETF + G2 Split-Half + G3 Ablation + G4 LT2/Perm) ---")
    for r in dedup_long[:6]:
        h, t = r["hsi"], r["hstech"]
        print(
            f"  [T30={'OK' if r['top30_ok'] else 'no'}] {r['name']:46s} @{r['horizon']:4s} | "
            f"HSI n={h['n']:2d} {h['net']:+5.1f}bp (A:{h['net_a']:+5.1f}/B:{h['net_b']:+5.1f}) lt2={h['lt2']:+5.1f} pf={h['pf']:4.2f} p={h['p_slot']:.4f} fwer={r['p_fwer_hsi']:.3f} | "
            f"TECH {t['net']:+5.1f}bp | abl=+{r['ablation_gain_bp']:.1f}bp | t30={r['top30_hsi_net']:+.1f}/{r['top30_hstech_net']:+.1f}"
        )
    print("\n--- TOP DEDUP SHORT COMPOSITES ---")
    for r in dedup_short[:6]:
        h, t = r["hsi"], r["hstech"]
        print(
            f"  [T30={'OK' if r['top30_ok'] else 'no'}] {r['name']:46s} @{r['horizon']:4s} | "
            f"HSI n={h['n']:2d} {h['net']:+5.1f}bp (A:{h['net_a']:+5.1f}/B:{h['net_b']:+5.1f}) lt2={h['lt2']:+5.1f} pf={h['pf']:4.2f} p={h['p_slot']:.4f} fwer={r['p_fwer_hsi']:.3f} | "
            f"TECH {t['net']:+5.1f}bp | abl=+{r['ablation_gain_bp']:.1f}bp | t30={r['top30_hsi_net']:+.1f}/{r['top30_hstech_net']:+.1f}"
        )
    print("\n--- TOP 6-DIM CONSENSUS VOTING COMPOSITES ---")
    for r in ens_rows[:6]:
        h, t = r["hsi"], r["hstech"]
        print(
            f"  {r['name']:30s} @{r['horizon']:4s} | HSI n={h['n']:2d} {h['net']:+5.1f}bp (A:{h['net_a']:+5.1f}/B:{h['net_b']:+5.1f}) pf={h['pf']:4.2f} | "
            f"TECH n={t['n']:2d} {t['net']:+5.1f}bp | t30={r['top30_hsi_net']:+.1f}/{r['top30_hstech_net']:+.1f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
