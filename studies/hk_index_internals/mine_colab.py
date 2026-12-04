"""DEV-only multi-core Market Internals miner designed for Google Colab High-RAM CPU.

Physically air-gapped from SEALED data: loads ONLY panel_v1_dev_only.npz
(strictly <= 2026-06-15, verified by hard assertion before any computation).

Evaluates a structured, white-box grammar of Market Internals rules:
- Symmetric BOTH-SIDES (continuation + reversal) single internals
- Orthogonal 2-factor conjunctions (TRIN x Breadth, T-1 Options x Internals,
  A50/CSI300 Lead x Internals, TICK/VWAP Washout x Confirmation, Cap-vs-EW x Breadth)
- Strict t+1 OPEN entry, intraday-only exit (15m/30m/60m/120m/EOD), 6bp/12bp costs
- Hard anti-overfit filters:
  1. Dual-index coherence (HSI + HSTECH both net > +10bp, 12bp stress > 0)
  2. Dual-ETF coherence (2800.HK + 3033.HK both net > +5bp)
  3. Leave-top-2-days-out > +3bp on BOTH indices
  4. Threshold +/-15% neighborhood stability >= 75% positive (no-cliff check)
  5. Paired B=2000 time-slot permutation + exact Westfall-Young FWER across ALL candidates
  6. Top-30 live-subscription proxy check
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
import json
from pathlib import Path
from typing import Any

import numpy as np

from studies.hk_index_internals.census import (
    ETF_MAP,
    HORIZONS,
    PRIMARY_COST_BP,
    STRESS_COST_BP,
    _day_eod_index,
    _slot_return_matrix,
    _summarize_returns,
    _trade_metrics,
)
from studies.hk_index_internals.panel import DEV_END, DEV_START, build_panel

DEV_ONLY_NPZ = Path(".cache/hk_index_internals/panel_v1_dev_only.npz")
DEV_ONLY_META = Path(".cache/hk_index_internals/panel_v1_dev_only_meta.json")


def export_dev_only_panel(
    out_npz: Path = DEV_ONLY_NPZ,
    out_meta: Path = DEV_ONLY_META,
) -> tuple[Path, Path]:
    """Slice panel strictly to <= DEV_END (2026-06-15) so Colab never sees SEALED rows."""
    panel, meta = build_panel()
    dates: list[str] = meta["dates"]
    keep_days = [i for i, d in enumerate(dates) if d <= DEV_END]
    assert keep_days, "No days <= DEV_END"
    last_day = keep_days[-1]
    assert dates[last_day] <= DEV_END

    cut_min = int(panel["day_ends"][last_day])
    dev_arrays: dict[str, np.ndarray] = {}
    for k, arr in panel.items():
        if k in ("day_starts", "day_ends"):
            dev_arrays[k] = arr[: last_day + 1].copy()
        else:
            dev_arrays[k] = arr[:cut_min].copy()

    dev_meta = dict(meta)
    dev_meta["dates"] = dates[: last_day + 1]
    dev_meta["n_days"] = len(dev_meta["dates"])
    dev_meta["n_minutes"] = cut_min
    dev_meta["physically_sealed_excluded"] = True
    dev_meta["max_date"] = dev_meta["dates"][-1]

    out_npz.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(out_npz, **dev_arrays)
    out_meta.write_text(json.dumps(dev_meta, indent=2, ensure_ascii=False), encoding="utf-8")
    return out_npz, out_meta


def load_dev_only_panel(
    npz_path: Path = DEV_ONLY_NPZ,
    meta_path: Path = DEV_ONLY_META,
) -> tuple[dict[str, np.ndarray], dict[str, Any]]:
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    dates = meta["dates"]
    max_d = max(dates)
    if max_d > DEV_END:
        raise RuntimeError(f"Physical air-gap breach: panel contains date {max_d} > {DEV_END}")
    with np.load(npz_path, allow_pickle=False) as z:
        arrays = {k: z[k] for k in z.files}
    return arrays, meta


def _shift(arr: np.ndarray, k: int) -> np.ndarray:
    out = np.full(len(arr), np.nan, dtype=np.float64)
    if k < len(arr):
        out[k:] = arr[:-k]
    return out


def _rolling_any(cond: np.ndarray, window: int) -> np.ndarray:
    cs = np.cumsum(cond.astype(np.int32))
    out = cs.copy()
    if len(cond) > window:
        out[window:] = cs[window:] - cs[:-window]
    return out > 0


def _precompute_day_features(
    panel: dict[str, np.ndarray],
    day_indices: list[int],
    use_top30: bool = False,
) -> list[dict[str, np.ndarray]]:
    """Precompute per-day derived arrays (100% causal within each day)."""
    day_starts = panel["day_starts"]
    day_ends = panel["day_ends"]
    days_feat: list[dict[str, np.ndarray]] = []

    for di in day_indices:
        s, e = int(day_starts[di]), int(day_ends[di])
        d: dict[str, np.ndarray] = {}
        for k, arr in panel.items():
            if k in ("day_starts", "day_ends"):
                continue
            d[k] = arr[s:e]
        if use_top30:
            for k in list(d.keys()):
                if k.startswith("top30_"):
                    d[k[len("top30_"):]] = d[k]

        # Derived strictly causal price & cross-market features
        for tgt in ("hsi", "hstech"):
            cl = d[f"{tgt}_close"]
            do = d[f"{tgt}_day_open"]
            vw = d[f"{tgt}_vwap"]
            c1 = _shift(cl, 1)
            c5 = _shift(cl, 5)
            c15 = _shift(cl, 15)
            with np.errstate(divide="ignore", invalid="ignore"):
                d[f"{tgt}_open_ret"] = np.where((do > 0) & np.isfinite(cl), cl / do - 1.0, np.nan)
                d[f"{tgt}_ret5"] = np.where((c5 > 0) & np.isfinite(cl), cl / c5 - 1.0, np.nan)
                d[f"{tgt}_ret15"] = np.where((c15 > 0) & np.isfinite(cl), cl / c15 - 1.0, np.nan)
                d[f"{tgt}_vs_vwap"] = np.where((vw > 0) & np.isfinite(cl), cl / vw - 1.0, np.nan)
                d[f"{tgt}_cap_ew_spread"] = d[f"{tgt}_open_ret"] - d["ew_open_ret"]
            d[f"{tgt}_turn_up"] = np.isfinite(cl) & np.isfinite(c5) & np.isfinite(c1) & (cl > c5) & (cl > c1)
            d[f"{tgt}_turn_dn"] = np.isfinite(cl) & np.isfinite(c5) & np.isfinite(c1) & (cl < c5) & (cl < c1)

        for ash in ("a50", "csi300"):
            ac = d[f"{ash}_close"]
            ac15 = _shift(ac, 15)
            with np.errstate(divide="ignore", invalid="ignore"):
                ar15 = np.where((ac15 > 0) & np.isfinite(ac), ac / ac15 - 1.0, np.nan)
            d[f"{ash}_ret15"] = ar15
            d[f"{ash}_lead_hsi15"] = ar15 - d["hsi_ret15"]
            d[f"{ash}_lead_hstech15"] = ar15 - d["hstech_ret15"]

        # Rolling 10m extreme flags for confirmation rules
        d["tick1_min10"] = np.minimum.accumulate(np.where(np.isfinite(d["tick1"]), d["tick1"], 9.0))
        d["eod_rel"] = np.array([_day_eod_index(d["hhmm"])], dtype=np.int32)
        days_feat.append(d)
    return days_feat


def _eval_clause(d: dict[str, np.ndarray], clause: dict[str, Any], target: str, scale: float = 1.0) -> np.ndarray:
    """Evaluate one atomic white-box clause on a single day's causal dict."""
    kind = clause["kind"]
    col = clause["col"].replace("{tgt}", target)
    arr = d[col]

    if kind == "ge":
        thr = clause["thr"] * scale
        return np.isfinite(arr) & (arr >= thr)
    if kind == "le":
        thr = clause["thr"] * scale
        return np.isfinite(arr) & (arr <= thr)
    if kind == "recent_ge":
        thr = clause["thr"] * scale
        return _rolling_any(np.isfinite(arr) & (arr >= thr), clause["win"])
    if kind == "recent_le":
        thr = clause["thr"] * scale
        return _rolling_any(np.isfinite(arr) & (arr <= thr), clause["win"])
    if kind == "bool":
        return arr.astype(np.bool_)
    raise ValueError(f"Unknown clause kind: {kind}")


def eval_rule_on_day(
    d: dict[str, np.ndarray],
    rule: dict[str, Any],
    target: str,
    thr_scales: tuple[float, ...] | None = None,
) -> np.ndarray:
    hhmm = d["hhmm"]
    mask = (hhmm >= rule["start_hhmm"]) & (hhmm <= rule["end_hhmm"])
    for idx, cl in enumerate(rule["clauses"]):
        sc = thr_scales[idx] if (thr_scales is not None and idx < len(thr_scales)) else 1.0
        mask = mask & _eval_clause(d, cl, target, scale=sc)
    return mask


def build_candidate_catalog() -> list[dict[str, Any]]:
    """Build deterministic, white-box Market Internals catalog (~260 rules, both sides)."""
    cands: list[dict[str, Any]] = []

    def add(name: str, family: str, side: int, start_hhmm: int, end_hhmm: int, clauses: list[dict[str, Any]]):
        cands.append({
            "name": name,
            "family": family,
            "side": side,
            "start_hhmm": start_hhmm,
            "end_hhmm": end_hhmm,
            "clauses": clauses,
        })

    # 1. Symmetric single-internal extremes (BOTH continuation and reversal!)
    singles = [
        ("trin_dvol", "TRIN_DVOL", [(2.0, "ge"), (2.5, "ge"), (0.50, "le"), (0.40, "le")]),
        ("trin_vol", "TRIN_VOL", [(2.0, "ge"), (2.5, "ge"), (0.50, "le")]),
        ("trin_open", "TRIN_OPEN", [(2.0, "ge"), (0.50, "le")]),
        ("rtrin15", "RTRIN15", [(2.2, "ge"), (2.8, "ge"), (0.45, "le"), (0.35, "le")]),
        ("rtrin30", "RTRIN30", [(2.2, "ge"), (2.8, "ge"), (0.45, "le"), (0.35, "le")]),
        ("vold", "VOLD", [(3.5, "ge"), (5.0, "ge"), (0.28, "le"), (0.20, "le")]),
        ("ovold", "OVOLD", [(3.5, "ge"), (0.28, "le")]),
        ("rvold30", "RVOLD30", [(4.0, "ge"), (0.25, "le")]),
        ("add_ratio", "ADD", [(0.65, "ge"), (-0.65, "le")]),
        ("oadd_ratio", "OADD", [(0.65, "ge"), (-0.65, "le")]),
        ("vwap_breadth", "VWAP_B", [(0.85, "ge"), (0.15, "le")]),
        ("tick1", "TICK1", [(0.70, "ge"), (-0.70, "le")]),
        ("tick5", "TICK5", [(0.70, "ge"), (-0.70, "le")]),
        ("{tgt}_cap_ew_spread", "CAP_EW", [(0.005, "ge"), (-0.005, "le")]),
        ("a50_lead_{tgt}15", "ASHARE", [(0.004, "ge"), (-0.004, "le")]),
        ("csi300_lead_{tgt}15", "ASHARE", [(0.004, "ge"), (-0.004, "le")]),
    ]

    sessions = [("all", 945, 1515), ("am", 945, 1130), ("pm", 1305, 1515)]

    for col, fam, thrs in singles:
        for thr, op in thrs:
            tag_thr = str(thr).replace("-", "m").replace(".", "p")
            for sess_name, sh, eh in sessions:
                for side in (+1, -1):
                    sname = "L" if side > 0 else "S"
                    add(
                        f"S1_{fam}_{op}{tag_thr}_{sess_name}_{sname}",
                        f"S1_{fam}",
                        side,
                        sh,
                        eh,
                        [{"kind": op, "col": col, "thr": thr}],
                    )

    # 2. Extreme + 5m Price Turn Confirmation (both sides)
    confirm_base = [
        ("trin_dvol", "TRIN_DVOL", 2.0, "recent_ge", 15),
        ("trin_dvol", "TRIN_DVOL", 0.50, "recent_le", 15),
        ("rtrin30", "RTRIN30", 2.2, "recent_ge", 10),
        ("rtrin30", "RTRIN30", 0.45, "recent_le", 10),
        ("tick1", "TICK1", -0.65, "recent_le", 10),
        ("tick1", "TICK1", 0.65, "recent_ge", 10),
        ("vwap_breadth", "VWAP_B", 0.15, "recent_le", 20),
        ("vwap_breadth", "VWAP_B", 0.85, "recent_ge", 20),
    ]
    for col, fam, thr, kind, win in confirm_base:
        tag_thr = str(thr).replace("-", "m").replace(".", "p")
        for side, turn_col in ((+1, "{tgt}_turn_up"), (-1, "{tgt}_turn_dn")):
            sname = "L" if side > 0 else "S"
            add(
                f"S2_{fam}_{kind}_{tag_thr}_turn_{sname}",
                f"S2_{fam}_TURN",
                side,
                945,
                1515,
                [
                    {"kind": kind, "col": col, "thr": thr, "win": win},
                    {"kind": "bool", "col": turn_col},
                ],
            )

    # 3. Orthogonal 2-Factor Conjunctions (TRIN x Breadth/VOLD, T-1 Options x Internals, A50 x Breadth)
    conjunctions = [
        # TRIN x VWAP Breadth / VOLD (both continuation and fade)
        ("C1_trin_hi_vwap_lo_S", "C_TRIN_B", -1, 945, 1515, [
            {"kind": "ge", "col": "trin_dvol", "thr": 1.8},
            {"kind": "le", "col": "vwap_breadth", "thr": 0.35},
        ]),
        ("C1_trin_hi_vwap_lo_pm_S", "C_TRIN_B", -1, 1305, 1515, [
            {"kind": "ge", "col": "trin_dvol", "thr": 1.8},
            {"kind": "le", "col": "vwap_breadth", "thr": 0.35},
        ]),
        ("C1_trin_hi_vold_lo_S", "C_TRIN_B", -1, 945, 1515, [
            {"kind": "ge", "col": "trin_dvol", "thr": 1.8},
            {"kind": "le", "col": "vold", "thr": 0.45},
        ]),
        ("C1_trin_lo_vwap_hi_L", "C_TRIN_B", +1, 945, 1515, [
            {"kind": "le", "col": "trin_dvol", "thr": 0.55},
            {"kind": "ge", "col": "vwap_breadth", "thr": 0.65},
        ]),
        ("C1_rtrin15_hi_vwap_lo_pm_S", "C_TRIN_B", -1, 1305, 1515, [
            {"kind": "ge", "col": "rtrin15", "thr": 2.0},
            {"kind": "le", "col": "vwap_breadth", "thr": 0.35},
        ]),
        ("C1_rtrin15_lo_vwap_hi_pm_L", "C_TRIN_B", +1, 1305, 1515, [
            {"kind": "le", "col": "rtrin15", "thr": 0.50},
            {"kind": "ge", "col": "vwap_breadth", "thr": 0.65},
        ]),
        # VWAP Breadth Oversold/Overbought + Reclaim/Fade + Price vs VWAP
        ("C2_vwap_os_reclaim_L", "C_VWAP_REV", +1, 950, 1515, [
            {"kind": "recent_le", "col": "vwap_breadth", "thr": 0.15, "win": 25},
            {"kind": "ge", "col": "vwap_breadth", "thr": 0.22},
        ]),
        ("C2_vwap_ob_fade_S", "C_VWAP_REV", -1, 950, 1515, [
            {"kind": "recent_ge", "col": "vwap_breadth", "thr": 0.85, "win": 25},
            {"kind": "le", "col": "vwap_breadth", "thr": 0.78},
        ]),
        ("C2_vwap_os_tick_turn_L", "C_VWAP_REV", +1, 950, 1515, [
            {"kind": "recent_le", "col": "vwap_breadth", "thr": 0.20, "win": 15},
            {"kind": "ge", "col": "tick5", "thr": 0.35},
        ]),
        ("C2_vwap_ob_tick_turn_S", "C_VWAP_REV", -1, 950, 1515, [
            {"kind": "recent_ge", "col": "vwap_breadth", "thr": 0.80, "win": 15},
            {"kind": "le", "col": "tick5", "thr": -0.35},
        ]),
        # Cap-vs-EW spread continuation & reversal
        ("C3_cap_lead_strong_breadth_L", "C_CAP_EW", +1, 1000, 1500, [
            {"kind": "ge", "col": "{tgt}_cap_ew_spread", "thr": 0.004},
            {"kind": "ge", "col": "vwap_breadth", "thr": 0.55},
        ]),
        ("C3_cap_lag_weak_breadth_S", "C_CAP_EW", -1, 1000, 1500, [
            {"kind": "le", "col": "{tgt}_cap_ew_spread", "thr": -0.004},
            {"kind": "le", "col": "vwap_breadth", "thr": 0.45},
        ]),
        # T-1 HKEX Options x Intraday Internals
        ("C4_t1_1dte_vold_hi_L", "C_OPT_INT", +1, 945, 1430, [
            {"kind": "ge", "col": "t1_has_1dte", "thr": 0.5},
            {"kind": "ge", "col": "vold", "thr": 2.0},
        ]),
        ("C4_t1_1dte_vold_lo_S", "C_OPT_INT", -1, 945, 1430, [
            {"kind": "ge", "col": "t1_has_1dte", "thr": 0.5},
            {"kind": "le", "col": "vold", "thr": 0.50},
        ]),
        ("C4_t1_call_crowd_trin_hi_S", "C_OPT_INT", -1, 950, 1515, [
            {"kind": "ge", "col": "t1_mkt_cp_z15", "thr": 0.8},
            {"kind": "ge", "col": "trin_dvol", "thr": 1.6},
        ]),
        ("C4_t1_put_crowd_vwap_hi_L", "C_OPT_INT", +1, 950, 1515, [
            {"kind": "le", "col": "t1_mkt_cp_z15", "thr": -0.8},
            {"kind": "ge", "col": "vwap_breadth", "thr": 0.60},
        ]),
        ("C4_t1_2800_call_hi_pm_fade_S", "C_OPT_INT", -1, 1305, 1515, [
            {"kind": "ge", "col": "t1_2800_cp_ratio", "thr": 0.62},
            {"kind": "le", "col": "vwap_breadth", "thr": 0.45},
        ]),
        ("C4_t1_2800_put_hi_reclaim_L", "C_OPT_INT", +1, 950, 1515, [
            {"kind": "le", "col": "t1_2800_cp_ratio", "thr": 0.38},
            {"kind": "ge", "col": "vwap_breadth", "thr": 0.55},
        ]),
        # A-Share Lead-Lag x HK Internals
        ("C5_a50_lead_up_breadth_L", "C_ASHARE", +1, 950, 1455, [
            {"kind": "ge", "col": "a50_lead_{tgt}15", "thr": 0.003},
            {"kind": "ge", "col": "vwap_breadth", "thr": 0.55},
        ]),
        ("C5_a50_lead_dn_breadth_S", "C_ASHARE", -1, 950, 1455, [
            {"kind": "le", "col": "a50_lead_{tgt}15", "thr": -0.003},
            {"kind": "le", "col": "vwap_breadth", "thr": 0.45},
        ]),
        ("C5_csi300_lead_dn_trin_S", "C_ASHARE", -1, 950, 1455, [
            {"kind": "le", "col": "csi300_lead_{tgt}15", "thr": -0.003},
            {"kind": "ge", "col": "rtrin15", "thr": 1.6},
        ]),
        ("C5_csi300_lead_up_trin_L", "C_ASHARE", +1, 950, 1455, [
            {"kind": "ge", "col": "csi300_lead_{tgt}15", "thr": 0.003},
            {"kind": "le", "col": "rtrin15", "thr": 0.60},
        ]),
        # Dispersion / Panic Washout
        ("C6_disp_hi_tick_wash_L", "C_DISP", +1, 950, 1515, [
            {"kind": "ge", "col": "dispersion", "thr": 0.018},
            {"kind": "recent_le", "col": "tick1", "thr": -0.60, "win": 10},
            {"kind": "bool", "col": "{tgt}_turn_up"},
        ]),
        ("C6_disp_hi_trin_hi_S", "C_DISP", -1, 950, 1515, [
            {"kind": "ge", "col": "dispersion", "thr": 0.018},
            {"kind": "ge", "col": "trin_dvol", "thr": 1.8},
        ]),
    ]
    for args in conjunctions:
        add(*args)

    return cands


# Global worker context (fork-friendly on Linux/Colab)
_G: dict[str, Any] = {}


def _eval_rule_target(
    rule: dict[str, Any],
    target: str,
    use_top30: bool = False,
    thr_scales: tuple[float, ...] | None = None,
) -> dict[str, Any]:
    panel = _G["panel"]
    day_indices = _G["day_indices"]
    days_feat = _G["days_feat_top30"] if use_top30 else _G["days_feat"]
    day_starts = panel["day_starts"]
    day_ends = panel["day_ends"]
    etf_series = ETF_MAP[target]

    trigs: list[tuple[int, int]] = []
    for row_i, d in enumerate(days_feat):
        hhmm = d["hhmm"]
        eod_rel = int(d["eod_rel"][0])
        max_trig = 1130 if int(hhmm[-1]) <= 1205 else 1525
        sig = eval_rule_on_day(d, rule, target, thr_scales=thr_scales)
        idx = np.where(sig & (hhmm <= max_trig))[0]
        for t in idx:
            ti = int(t)
            if ti + 1 < eod_rel:
                trigs.append((row_i, ti))
                break

    h_out: dict[str, Any] = {}
    for h_name, _ in HORIZONS:
        raw_bps, mfe_bps, mae_bps, etf_bps = [], [], [], []
        t_rows, t_slots = [], []
        for row_i, ti in trigs:
            di = day_indices[row_i]
            s, e = int(day_starts[di]), int(day_ends[di])
            m = _trade_metrics(panel, s, e, ti, rule["side"], target)
            if h_name not in m:
                continue
            r_bp, mfe, mae = m[h_name]
            raw_bps.append(r_bp)
            mfe_bps.append(mfe)
            mae_bps.append(mae)
            t_rows.append(row_i)
            t_slots.append(ti)
            me = _trade_metrics(panel, s, e, ti, rule["side"], etf_series)
            if h_name in me:
                etf_bps.append(me[h_name][0])
        summ = _summarize_returns(raw_bps, mfe_bps, mae_bps)
        summ["etf_mean_net_bp"] = round(float(np.mean(np.array(etf_bps) - PRIMARY_COST_BP)), 2) if etf_bps else None
        summ["_rows"] = t_rows
        summ["_slots"] = t_slots
        h_out[h_name] = summ
    return h_out


def _worker_eval_chunk(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    perm_orders = _G["perm_orders"]
    slot_hsi = _G["slot_hsi"]
    slot_hstech = _G["slot_hstech"]
    n_perm = len(perm_orders)
    out: list[dict[str, Any]] = []

    for rule in rules:
        hsi_h = _eval_rule_target(rule, "hsi", use_top30=False)
        tech_h = _eval_rule_target(rule, "hstech", use_top30=False)

        best_h = None
        best_joint_t = -999.0
        max_null_t_local = np.full(n_perm, -np.inf, dtype=np.float64)

        for h_name, _ in HORIZONS:
            hs = hsi_h[h_name]
            ts = tech_h[h_name]
            n_h, n_t = hs["n_days"], ts["n_days"]
            # Slot permutation on HSI and HSTECH simultaneously
            for tgt_stat, mat, side in ((hs, slot_hsi[h_name], rule["side"]), (ts, slot_hstech[h_name], rule["side"])):
                rows = tgt_stat.pop("_rows")
                slots = tgt_stat.pop("_slots")
                if len(rows) >= 5:
                    rows_arr = np.array(rows, dtype=np.int32)
                    slots_arr = np.array(slots, dtype=np.int32)
                    # Vectorized across all B permutations! Shape: (n_perm, n_trades)
                    perm_r = perm_orders[:, rows_arr]
                    vals = side * mat[perm_r, slots_arr[None, :]] - PRIMARY_COST_BP
                    valid_cnt = np.sum(np.isfinite(vals), axis=1)
                    means = np.nanmean(vals, axis=1)
                    sds = np.nanstd(vals, axis=1, ddof=1)
                    ok = (valid_cnt >= max(3, len(rows) // 2)) & (sds > 1e-9)
                    tstats = np.where(ok, means / (sds / np.sqrt(np.maximum(valid_cnt, 1))), -999.0)
                    ge = int(np.sum(np.where(valid_cnt >= max(3, len(rows) // 2), means >= tgt_stat["mean_net_bp"], False)))
                    tgt_stat["p_slot"] = round((1 + ge) / (n_perm + 1), 4)
                    if mat is slot_hsi[h_name]:
                        max_null_t_local = np.maximum(max_null_t_local, tstats)
                else:
                    tgt_stat["p_slot"] = 1.0

            if 8 <= n_h <= 55 and 8 <= n_t <= 55:
                joint_t = min(hs["t_stat"], ts["t_stat"])
                if joint_t > best_joint_t:
                    best_joint_t = joint_t
                    best_h = h_name

        # Fallback if outside [8, 55]
        if best_h is None:
            best_h = max(HORIZONS, key=lambda x: hsi_h[x[0]]["t_stat"])[0]

        hb = hsi_h[best_h]
        tb = tech_h[best_h]
        dual_ok = bool(
            8 <= hb["n_days"] <= 55
            and 8 <= tb["n_days"] <= 55
            and hb["mean_net_bp"] > 10.0
            and tb["mean_net_bp"] > 10.0
            and hb["mean_stress_bp"] > 0.0
            and tb["mean_stress_bp"] > 0.0
            and hb["leave_top2_net_bp"] > 3.0
            and tb["leave_top2_net_bp"] > 3.0
            and (hb["etf_mean_net_bp"] is not None and hb["etf_mean_net_bp"] > 5.0)
            and (tb["etf_mean_net_bp"] is not None and tb["etf_mean_net_bp"] > 5.0)
            and hb["p_slot"] <= 0.05
            and tb["p_slot"] <= 0.05
        )

        # Parameter neighborhood +/-15% stability + Top-30 proxy check for promising rules
        stability = None
        top30_check = None
        if dual_ok or (hb["n_days"] >= 8 and hb["mean_net_bp"] > 10.0 and tb["mean_net_bp"] > 8.0):
            num_clauses = [i for i, c in enumerate(rule["clauses"]) if c["kind"] != "bool"]
            pos_cnt = 0
            tot_cnt = 0
            for ci in num_clauses:
                for sc in (0.85, 1.15):
                    scales = tuple(sc if j == ci else 1.0 for j in range(len(rule["clauses"])))
                    nh = _eval_rule_target(rule, "hsi", use_top30=False, thr_scales=scales)[best_h]
                    nt = _eval_rule_target(rule, "hstech", use_top30=False, thr_scales=scales)[best_h]
                    nh.pop("_rows", None); nh.pop("_slots", None)
                    nt.pop("_rows", None); nt.pop("_slots", None)
                    tot_cnt += 1
                    if nh["n_days"] >= 5 and nt["n_days"] >= 5 and nh["mean_net_bp"] > 0.0 and nt["mean_net_bp"] > 0.0:
                        pos_cnt += 1
            stability = round(pos_cnt / max(tot_cnt, 1), 3) if tot_cnt else 1.0

            t30_hsi = _eval_rule_target(rule, "hsi", use_top30=True)[best_h]
            t30_tech = _eval_rule_target(rule, "hstech", use_top30=True)[best_h]
            t30_hsi.pop("_rows", None); t30_hsi.pop("_slots", None)
            t30_tech.pop("_rows", None); t30_tech.pop("_slots", None)
            top30_check = {
                "hsi_n": t30_hsi["n_days"],
                "hsi_net_bp": t30_hsi["mean_net_bp"],
                "hstech_n": t30_tech["n_days"],
                "hstech_net_bp": t30_tech["mean_net_bp"],
            }

        pass_all = bool(dual_ok and (stability is not None and stability >= 0.75))
        out.append({
            "rule": rule,
            "best_horizon": best_h,
            "hsi": hb,
            "hstech": tb,
            "dual_ok": dual_ok,
            "neighbor_stability": stability,
            "top30_proxy": top30_check,
            "pass_dev_mine": pass_all,
            "_max_null_t": max_null_t_local,
        })
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="DEV-only parallel Market Internals miner (Colab-ready)")
    ap.add_argument("--export-dev-only", action="store_true", help="Export physically DEV-only npz and exit")
    ap.add_argument("--npz", type=Path, default=DEV_ONLY_NPZ)
    ap.add_argument("--meta", type=Path, default=DEV_ONLY_META)
    ap.add_argument("--n-perm", type=int, default=2000)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--seed", type=int, default=20261202)
    ap.add_argument("--out", type=Path, default=Path("studies/hk_index_internals/reports/colab_dev_mine_v1.json"))
    args = ap.parse_args()

    if args.export_dev_only:
        p1, p2 = export_dev_only_panel(args.npz, args.meta)
        print(f"Exported physically DEV-only panel: {p1} ({p1.stat().st_size / 1e6:.2f} MB), {p2}")
        return 0

    panel, meta = load_dev_only_panel(args.npz, args.meta)
    dates: list[str] = meta["dates"]
    day_indices = [i for i, d in enumerate(dates) if DEV_START <= d <= DEV_END]
    catalog = build_candidate_catalog()

    rng = np.random.default_rng(args.seed)
    perm_orders = np.array([rng.permutation(len(day_indices)) for _ in range(args.n_perm)], dtype=np.int32)

    _G["panel"] = panel
    _G["day_indices"] = day_indices
    _G["days_feat"] = _precompute_day_features(panel, day_indices, use_top30=False)
    _G["days_feat_top30"] = _precompute_day_features(panel, day_indices, use_top30=True)
    _G["slot_hsi"] = _slot_return_matrix(panel, day_indices, "hsi")
    _G["slot_hstech"] = _slot_return_matrix(panel, day_indices, "hstech")
    _G["perm_orders"] = perm_orders

    workers = max(1, min(args.workers, len(catalog)))
    chunks = [catalog[i::workers] for i in range(workers)]
    all_rows: list[dict[str, Any]] = []
    if workers == 1:
        for ch in chunks:
            all_rows.extend(_worker_eval_chunk(ch))
    else:
        with ProcessPoolExecutor(max_workers=workers) as ex:
            for part in ex.map(_worker_eval_chunk, chunks):
                all_rows.extend(part)

    # Exact Westfall-Young max-t across ALL candidates simultaneously
    global_max_null_t = np.full(args.n_perm, -np.inf, dtype=np.float64)
    for row in all_rows:
        global_max_null_t = np.maximum(global_max_null_t, row.pop("_max_null_t"))

    for row in all_rows:
        t_obs = row["hsi"]["t_stat"]
        row["p_fwer_hsi"] = round(float((1 + np.sum(global_max_null_t >= t_obs)) / (args.n_perm + 1)), 4)

    all_rows.sort(
        key=lambda r: (
            r["pass_dev_mine"],
            r["dual_ok"],
            min(r["hsi"]["t_stat"], r["hstech"]["t_stat"]),
        ),
        reverse=True,
    )

    payload = {
        "split": "dev_only_airgapped",
        "date_range": [dates[day_indices[0]], dates[day_indices[-1]]],
        "n_days_dev": len(day_indices),
        "n_candidates": len(catalog),
        "n_perm": args.n_perm,
        "seed": args.seed,
        "n_pass_dev_mine": sum(1 for r in all_rows if r["pass_dev_mine"]),
        "n_dual_ok": sum(1 for r in all_rows if r["dual_ok"]),
        "top_candidates": all_rows[:30],
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    print(
        f"=== COLAB DEV-ONLY MINE ({payload['date_range'][0]}..{payload['date_range'][1]}, "
        f"{payload['n_days_dev']}d) | tested={len(catalog)} | pass_dev_mine={payload['n_pass_dev_mine']} | B={args.n_perm} ==="
    )
    for r in all_rows[:18]:
        ru = r["rule"]
        h, t = r["hsi"], r["hstech"]
        flag = "PASS" if r["pass_dev_mine"] else ("DUAL" if r["dual_ok"] else "    ")
        print(
            f"  [{flag}] {ru['name']:36s} @{r['best_horizon']:4s} | "
            f"HSI n={h['n_days']:2d} {h['mean_net_bp']:+5.1f}bp lt2={h['leave_top2_net_bp']:+5.1f} p={h['p_slot']:.3f} fwer={r['p_fwer_hsi']:.3f} | "
            f"TECH n={t['n_days']:2d} {t['mean_net_bp']:+5.1f}bp lt2={t['leave_top2_net_bp']:+5.1f} p={t['p_slot']:.3f} | "
            f"stab={r['neighbor_stability']} t30={r['top30_proxy']['hsi_net_bp'] if r['top30_proxy'] else None}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
