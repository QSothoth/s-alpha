"""Build aligned 2026 HSI/HSTECH minute panel enriched with official HKEX CBBC, HSIO, and HSIF features.

Strict causality:
- All CBBC street-inventory maps, HSIO option walls/GEX/IV, and HSIF futures basis/OI
  for trading day d are sourced STRICTLY from the latest HKEX report date < d (T-1).
- Intraday dynamic features (distance to heavy CBBC zones, cumulative & 15m knocked-out
  CBBC contracts, distance to Call/Put OI walls, near-spot GEX) use ONLY intraday bars <= t.
- Exact aligned 2026 splits:
  * WARMUP:  2026-01-02 .. 2026-01-15
  * DEV:     2026-01-16 .. 2026-06-15 (aligned with Signal Lab v3 DEV end)
  * EMBARGO: 2026-06-16 .. 2026-06-30
  * SEALED:  2026-07-02 .. 2026-11-27 (aligned with Signal Lab v3 SEALED)
"""
from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any

import numpy as np

from studies.hk_index_internals.fetch_hkex_derivatives import OUT_PATH as DERIV_JSON_PATH
from studies.hk_index_internals.panel import (
    DEV_END,
    EMBARGO_END,
    EMBARGO_START,
    SEALED_START,
    build_panel,
)

ALIGNED_START = "2026-01-02"
DEV_DERIV_START = "2026-01-16"
DERIV_PANEL_NPZ = Path(".cache/hk_index_internals/deriv_panel_2026.npz")
DERIV_PANEL_META = Path(".cache/hk_index_internals/deriv_panel_2026_meta.json")
DERIV_DEV_NPZ = Path(".cache/hk_index_internals/deriv_panel_2026_dev_only.npz")
DERIV_DEV_META = Path(".cache/hk_index_internals/deriv_panel_2026_dev_only_meta.json")


def _extract_atm_iv_and_skew(iv_c: dict[str, float], iv_p: dict[str, float], spot: float) -> tuple[float, float]:
    if spot <= 0:
        return np.nan, np.nan
    atm_vals = []
    for dct in (iv_c, iv_p):
        near = [(abs(float(k) - spot), float(v)) for k, v in dct.items() if float(v) > 0]
        if near:
            near.sort()
            if near[0][0] / spot <= 0.03:
                atm_vals.append(near[0][1])
    atm_iv = float(np.mean(atm_vals)) if atm_vals else np.nan

    otm_p = [float(v) for k, v in iv_p.items() if 0.92 <= float(k) / spot <= 0.97 and float(v) > 0]
    otm_c = [float(v) for k, v in iv_c.items() if 1.03 <= float(k) / spot <= 1.08 and float(v) > 0]
    skew = (float(np.mean(otm_p)) - float(np.mean(otm_c))) if (otm_p and otm_c) else np.nan
    return atm_iv, skew


def _compute_day_cbbc_intraday(
    hsi_cl: np.ndarray,
    hsi_hi: np.ndarray,
    hsi_lo: np.ndarray,
    t1_day_low: float,
    t1_day_high: float,
    t1_cbbc: dict[str, Any],
) -> dict[str, np.ndarray]:
    """Compute strictly causal minute-by-minute CBBC magnet & knockout features."""
    m = len(hsi_cl)
    out = {
        "cbbc_bull_near150": np.zeros(m, dtype=np.float64),
        "cbbc_bear_near150": np.zeros(m, dtype=np.float64),
        "cbbc_bull_near080": np.zeros(m, dtype=np.float64),
        "cbbc_bear_near080": np.zeros(m, dtype=np.float64),
        "cbbc_near_imb": np.zeros(m, dtype=np.float64),
        "cbbc_bull_top_dist": np.full(m, np.nan, dtype=np.float64),
        "cbbc_bear_top_dist": np.full(m, np.nan, dtype=np.float64),
        "cbbc_bull_killed_cum": np.zeros(m, dtype=np.float64),
        "cbbc_bear_killed_cum": np.zeros(m, dtype=np.float64),
        "cbbc_bull_killed_15m": np.zeros(m, dtype=np.float64),
        "cbbc_bear_killed_15m": np.zeros(m, dtype=np.float64),
    }

    bull_items = [(float(k), float(v)) for k, v in t1_cbbc.get("bull_bins", {}).items() if float(v) > 0]
    bear_items = [(float(k), float(v)) for k, v in t1_cbbc.get("bear_bins", {}).items() if float(v) > 0]
    if not bull_items and not bear_items:
        return out

    b_lvl = np.array([x[0] for x in bull_items], dtype=np.float64) if bull_items else np.empty(0)
    b_eq = np.array([x[1] for x in bull_items], dtype=np.float64) if bull_items else np.empty(0)
    r_lvl = np.array([x[0] for x in bear_items], dtype=np.float64) if bear_items else np.empty(0)
    r_eq = np.array([x[1] for x in bear_items], dtype=np.float64) if bear_items else np.empty(0)

    # Strictly causal alive-at-T-1-close filter using ONLY T-1 HSI intraday Low/High:
    # Bull CBBCs whose Call Level >= T-1 intraday Low were already knocked out on T-1.
    # Bear CBBCs whose Call Level <= T-1 intraday High were already knocked out on T-1.
    if np.isfinite(t1_day_low) and t1_day_low > 0 and len(b_lvl):
        keep_b = b_lvl < t1_day_low
        b_lvl, b_eq = b_lvl[keep_b], b_eq[keep_b]
    if np.isfinite(t1_day_high) and t1_day_high > 0 and len(r_lvl):
        keep_r = r_lvl > t1_day_high
        r_lvl, r_eq = r_lvl[keep_r], r_eq[keep_r]

    valid = np.isfinite(hsi_cl) & (hsi_cl > 0)
    run_hi = np.maximum.accumulate(np.where(valid, hsi_hi, -np.inf))
    run_lo = np.minimum.accumulate(np.where(valid, hsi_lo, np.inf))

    for t in range(m):
        s = float(hsi_cl[t])
        if not np.isfinite(s) or s <= 0:
            continue
        rlo = float(run_lo[t])
        rhi = float(run_hi[t])

        if len(b_lvl):
            # Knocked out so far today: Call Level >= running intraday low
            b_dead = b_lvl >= rlo
            out["cbbc_bull_killed_cum"][t] = float(np.sum(b_eq[b_dead]))
            b_alive = ~b_dead
            if np.any(b_alive):
                al_lvl = b_lvl[b_alive]
                al_eq = b_eq[b_alive]
                dist_dn = (s - al_lvl) / s
                out["cbbc_bull_near150"][t] = float(np.sum(al_eq[(dist_dn >= 0.0) & (dist_dn <= 0.015)]))
                out["cbbc_bull_near080"][t] = float(np.sum(al_eq[(dist_dn >= 0.0) & (dist_dn <= 0.008)]))
                # Heaviest live bull zone within 4% below spot
                in4 = (dist_dn >= 0.0) & (dist_dn <= 0.04)
                if np.any(in4):
                    sub_lvl = al_lvl[in4]
                    sub_eq = al_eq[in4]
                    top_i = int(np.argmax(sub_eq))
                    out["cbbc_bull_top_dist"][t] = (s - float(sub_lvl[top_i])) / s

        if len(r_lvl):
            r_dead = r_lvl <= rhi
            out["cbbc_bear_killed_cum"][t] = float(np.sum(r_eq[r_dead]))
            r_alive = ~r_dead
            if np.any(r_alive):
                al_lvl = r_lvl[r_alive]
                al_eq = r_eq[r_alive]
                dist_up = (al_lvl - s) / s
                out["cbbc_bear_near150"][t] = float(np.sum(al_eq[(dist_up >= 0.0) & (dist_up <= 0.015)]))
                out["cbbc_bear_near080"][t] = float(np.sum(al_eq[(dist_up >= 0.0) & (dist_up <= 0.008)]))
                in4 = (dist_up >= 0.0) & (dist_up <= 0.04)
                if np.any(in4):
                    sub_lvl = al_lvl[in4]
                    sub_eq = al_eq[in4]
                    top_i = int(np.argmax(sub_eq))
                    out["cbbc_bear_top_dist"][t] = (float(sub_lvl[top_i]) - s) / s

        out["cbbc_near_imb"][t] = float(np.log((out["cbbc_bear_near150"][t] + 50.0) / (out["cbbc_bull_near150"][t] + 50.0)))

    if m > 15:
        out["cbbc_bull_killed_15m"][15:] = out["cbbc_bull_killed_cum"][15:] - out["cbbc_bull_killed_cum"][:-15]
        out["cbbc_bear_killed_15m"][15:] = out["cbbc_bear_killed_cum"][15:] - out["cbbc_bear_killed_cum"][:-15]
    return out


def _compute_day_hsio_intraday(
    spot_cl: np.ndarray,
    prev_close: float,
    t1_opt: dict[str, Any],
    prefix: str,
) -> dict[str, np.ndarray]:
    """Compute strictly causal intraday distance to Call/Put OI walls and near-spot GEX proxy."""
    m = len(spot_cl)
    out = {
        f"{prefix}_call_wall_dist": np.full(m, np.nan, dtype=np.float64),
        f"{prefix}_put_wall_dist": np.full(m, np.nan, dtype=np.float64),
        f"{prefix}_near_gex": np.full(m, np.nan, dtype=np.float64),
    }
    c_oi = {float(k): float(v) for k, v in t1_opt.get("call_oi_by_k", {}).items() if float(v) > 0}
    p_oi = {float(k): float(v) for k, v in t1_opt.get("put_oi_by_k", {}).items() if float(v) > 0}
    if not c_oi and not p_oi:
        return out

    # Walls anchored using T-1 prev_close (strictly causal)
    c_above = [(k, v) for k, v in c_oi.items() if k >= prev_close * 0.99]
    p_below = [(k, v) for k, v in p_oi.items() if k <= prev_close * 1.01]
    call_wall = max(c_above, key=lambda x: x[1])[0] if c_above else np.nan
    put_wall = max(p_below, key=lambda x: x[1])[0] if p_below else np.nan

    all_k = sorted(set(c_oi.keys()) | set(p_oi.keys()))
    k_arr = np.array(all_k, dtype=np.float64)
    net_oi = np.array([c_oi.get(k, 0.0) - p_oi.get(k, 0.0) for k in all_k], dtype=np.float64)
    tot_oi = max(sum(c_oi.values()) + sum(p_oi.values()), 1.0)

    for t in range(m):
        s = float(spot_cl[t])
        if not np.isfinite(s) or s <= 0:
            continue
        if np.isfinite(call_wall):
            out[f"{prefix}_call_wall_dist"][t] = (call_wall - s) / s
        if np.isfinite(put_wall):
            out[f"{prefix}_put_wall_dist"][t] = (s - put_wall) / s
        # Normalized Gaussian gamma kernel around live spot S(t) (sigma = 1.5% of spot)
        z = (k_arr - s) / (0.015 * s)
        w = np.exp(-0.5 * z * z)
        out[f"{prefix}_near_gex"][t] = float(np.sum(net_oi * w) / tot_oi)
    return out


def build_deriv_panel(force_rebuild: bool = False) -> tuple[dict[str, np.ndarray], dict[str, Any]]:
    if not force_rebuild and DERIV_PANEL_NPZ.exists() and DERIV_PANEL_META.exists():
        meta = json.loads(DERIV_PANEL_META.read_text(encoding="utf-8"))
        with np.load(DERIV_PANEL_NPZ, allow_pickle=False) as z:
            return {k: z[k] for k in z.files}, meta

    base_panel, base_meta = build_panel()
    with gzip.open(DERIV_JSON_PATH, "rt", encoding="utf-8") as f:
        deriv = json.load(f)

    base_dates: list[str] = base_meta["dates"]
    keep_di = [i for i, d in enumerate(base_dates) if d >= ALIGNED_START]
    first_di = keep_di[0]
    offset = int(base_panel["day_starts"][first_di])

    dates = [base_dates[i] for i in keep_di]
    day_starts = (base_panel["day_starts"][first_di:] - offset).astype(np.int32)
    day_ends = (base_panel["day_ends"][first_di:] - offset).astype(np.int32)
    n = int(day_ends[-1])

    arrays: dict[str, np.ndarray] = {
        "day_starts": day_starts,
        "day_ends": day_ends,
    }
    for k, arr in base_panel.items():
        if k in ("day_starts", "day_ends"):
            continue
        arrays[k] = arr[offset : offset + n].copy()

    # Allocate new CBBC + HSIO + HSIF + HTIO + HTIF arrays
    new_keys = (
        "cbbc_bull_near150", "cbbc_bear_near150", "cbbc_bull_near080", "cbbc_bear_near080",
        "cbbc_near_imb", "cbbc_bull_top_dist", "cbbc_bear_top_dist",
        "cbbc_bull_killed_cum", "cbbc_bear_killed_cum", "cbbc_bull_killed_15m", "cbbc_bear_killed_15m",
        "t1_cbbc_retail_net_diff", "t1_cbbc_retail_z10", "t1_cbbc_total_bb_logratio", "t1_cbbc_mce_diff",
        "hsio_call_wall_dist", "hsio_put_wall_dist", "hsio_near_gex",
        "t1_hsio_vol_pcr", "t1_hsio_oi_pcr", "t1_hsio_oi_chg_diff", "t1_hsio_atm_iv", "t1_hsio_skew",
        "t1_hsif_basis_bp", "t1_hsif_oi_chg_pct", "t1_hsif_oi_dir", "t1_hsif_ah_ret_bp",
        "htio_call_wall_dist", "htio_put_wall_dist", "htio_near_gex",
        "t1_htif_basis_bp", "t1_htif_oi_chg_pct", "t1_htif_oi_dir",
    )
    for k in new_keys:
        arrays[k] = np.full(n, np.nan, dtype=np.float64)

    cbbc_map = deriv["cbbc_hsi"]
    hsio_map = deriv["hsio"]
    hsif_map = deriv["hsif"]
    htio_map = deriv["htio"]
    htif_map = deriv["htif"]

    cbbc_dates = sorted(cbbc_map.keys())
    hsio_dates = sorted(hsio_map.keys())
    hsif_dates = sorted(hsif_map.keys())
    htio_dates = sorted(htio_map.keys())
    htif_dates = sorted(htif_map.keys())

    # Precompute daily T-1 retail net flow series for trailing 10-day z-score
    retail_diff_by_dt = {
        dt: float(cbbc_map[dt]["bull_retail_net_eq"] - cbbc_map[dt]["bear_retail_net_eq"])
        for dt in cbbc_dates
    }

    cbbc_hits = hsio_hits = hsif_hits = 0
    for di, (s, e) in enumerate(zip(day_starts, day_ends)):
        d = dates[di]
        hsi_pc = float(arrays["hsi_prev_close"][s])
        tech_pc = float(arrays["hstech_prev_close"][s])

        # Strictly T-1 (< d) CBBC (using T-1 HSI intraday Low/High for causal alive filter)
        prior_c = [x for x in cbbc_dates if x < d]
        if prior_c:
            t1 = prior_c[-1]
            cbbc_hits += 1
            rec = cbbc_map[t1]
            if di > 0:
                ps, pe = int(day_starts[di - 1]), int(day_ends[di - 1])
                t1_lo = float(np.nanmin(arrays["hsi_low"][ps:pe]))
                t1_hi = float(np.nanmax(arrays["hsi_high"][ps:pe]))
            else:
                t1_lo = hsi_pc
                t1_hi = hsi_pc
            intra_c = _compute_day_cbbc_intraday(
                arrays["hsi_close"][s:e], arrays["hsi_high"][s:e], arrays["hsi_low"][s:e], t1_lo, t1_hi, rec
            )
            for k, v in intra_c.items():
                arrays[k][s:e] = v
            rd = retail_diff_by_dt[t1]
            arrays["t1_cbbc_retail_net_diff"][s:e] = rd
            arrays["t1_cbbc_total_bb_logratio"][s:e] = float(
                np.log((rec["bull_total_eq"] + 10.0) / (rec["bear_total_eq"] + 10.0))
            )
            arrays["t1_cbbc_mce_diff"][s:e] = 0.0
            if len(prior_c) >= 11:
                hist = np.array([retail_diff_by_dt[x] for x in prior_c[-11:-1]], dtype=np.float64)
                sd = float(np.std(hist))
                if sd > 1e-9:
                    arrays["t1_cbbc_retail_z10"][s:e] = (rd - float(np.mean(hist))) / sd

        # Strictly T-1 (< d) HSIO
        prior_o = [x for x in hsio_dates if x < d]
        if prior_o and np.isfinite(hsi_pc) and hsi_pc > 0:
            t1 = prior_o[-1]
            hsio_hits += 1
            rec = hsio_map[t1]
            intra_o = _compute_day_hsio_intraday(arrays["hsi_close"][s:e], hsi_pc, rec, "hsio")
            for k, v in intra_o.items():
                arrays[k][s:e] = v
            arrays["t1_hsio_vol_pcr"][s:e] = rec["tot_put_vol"] / max(rec["tot_call_vol"], 1.0)
            arrays["t1_hsio_oi_pcr"][s:e] = rec["front_put_oi"] / max(rec["front_call_oi"], 1.0)
            arrays["t1_hsio_oi_chg_diff"][s:e] = (rec["front_call_oi_chg"] - rec["front_put_oi_chg"]) / max(
                rec["front_call_oi"] + rec["front_put_oi"], 1.0
            )
            atm_iv, skew = _extract_atm_iv_and_skew(rec["iv_c"], rec["iv_p"], hsi_pc)
            arrays["t1_hsio_atm_iv"][s:e] = atm_iv
            arrays["t1_hsio_skew"][s:e] = skew

        # Strictly T-1 (< d) HSIF
        prior_f = [x for x in hsif_dates if x < d]
        if prior_f and np.isfinite(hsi_pc) and hsi_pc > 0:
            t1 = prior_f[-1]
            hsif_hits += 1
            rec = hsif_map[t1]
            if rec["settle"] > 0:
                arrays["t1_hsif_basis_bp"][s:e] = (rec["settle"] / hsi_pc - 1.0) * 10000.0
            oi_pct = rec["tot_oi_chg"] / max(rec["tot_oi"], 1.0)
            arrays["t1_hsif_oi_chg_pct"][s:e] = oi_pct
            sgn = 1.0 if rec["settle_chg"] > 0 else (-1.0 if rec["settle_chg"] < 0 else 0.0)
            arrays["t1_hsif_oi_dir"][s:e] = sgn * oi_pct
            if rec["ah_open"] > 0 and rec["ah_close"] > 0:
                arrays["t1_hsif_ah_ret_bp"][s:e] = (rec["ah_close"] / rec["ah_open"] - 1.0) * 10000.0

        # Strictly T-1 (< d) HTIO / HTIF
        prior_to = [x for x in htio_dates if x < d]
        if prior_to and np.isfinite(tech_pc) and tech_pc > 0:
            rec = htio_map[prior_to[-1]]
            intra_to = _compute_day_hsio_intraday(arrays["hstech_close"][s:e], tech_pc, rec, "htio")
            for k, v in intra_to.items():
                arrays[k][s:e] = v

        prior_tf = [x for x in htif_dates if x < d]
        if prior_tf and np.isfinite(tech_pc) and tech_pc > 0:
            rec = htif_map[prior_tf[-1]]
            if rec["settle"] > 0:
                arrays["t1_htif_basis_bp"][s:e] = (rec["settle"] / tech_pc - 1.0) * 10000.0
            oi_pct = rec["tot_oi_chg"] / max(rec["tot_oi"], 1.0)
            arrays["t1_htif_oi_chg_pct"][s:e] = oi_pct
            sgn = 1.0 if rec["settle_chg"] > 0 else (-1.0 if rec["settle_chg"] < 0 else 0.0)
            arrays["t1_htif_oi_dir"][s:e] = sgn * oi_pct

    meta = {
        "n_days": len(dates),
        "n_minutes": n,
        "dates": dates,
        "coverage": {"cbbc_days": cbbc_hits, "hsio_days": hsio_hits, "hsif_days": hsif_hits},
        "splits": {
            "aligned_start": ALIGNED_START,
            "dev_start": DEV_DERIV_START,
            "dev_end": DEV_END,
            "embargo_start": EMBARGO_START,
            "embargo_end": EMBARGO_END,
            "sealed_start": SEALED_START,
        },
    }
    DERIV_PANEL_NPZ.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(DERIV_PANEL_NPZ, **arrays)
    DERIV_PANEL_META.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")

    # Also export physically DEV-only slice (<= 2026-06-15) for Colab!
    keep_dev = [i for i, d in enumerate(dates) if d <= DEV_END]
    last_dev = keep_dev[-1]
    cut_min = int(day_ends[last_dev])
    dev_arrs = {
        k: (v[: last_dev + 1].copy() if k in ("day_starts", "day_ends") else v[:cut_min].copy())
        for k, v in arrays.items()
    }
    dev_meta = dict(meta)
    dev_meta["dates"] = dates[: last_dev + 1]
    dev_meta["n_days"] = len(dev_meta["dates"])
    dev_meta["n_minutes"] = cut_min
    dev_meta["physically_sealed_excluded"] = True
    np.savez_compressed(DERIV_DEV_NPZ, **dev_arrs)
    DERIV_DEV_META.write_text(json.dumps(dev_meta, indent=2, ensure_ascii=False), encoding="utf-8")
    return arrays, meta


if __name__ == "__main__":
    arrs, meta = build_deriv_panel(force_rebuild=True)
    print(
        f"Built aligned 2026 deriv panel: {meta['n_days']} days ({meta['dates'][0]}..{meta['dates'][-1]}), "
        f"coverage={meta['coverage']}, dev_npz={DERIV_DEV_NPZ.stat().st_size / 1e6:.2f} MB"
    )
