#!/usr/bin/env python3
"""One-shot Sealed Blind Test Evaluator (Signal Lab v3 · 2026-07-01 .. 2026-11-27).

Strict anti-leakage, FWER multiple-testing, and immutability protocol:
- Requires exact `--confirm-unseal-2026-07-01` (`allow_abbrev=False`, no overwrite flag in CLI).
- Pins the audited `EXPECTED_LOCK_SHA256_V3`, `EXPECTED_DQE_FULL_SHA256`, and both protected
  v2 baseline IDs outside the manifest (strictly enforced in official runs).
- Acquires a durable atomic `O_EXCL` lock marker BEFORE reading a single byte of sealed data
  and publishes the final JSON atomically via temp + `os.replace`.
- Validates sealed dataset completeness (trading-day calendar, non-empty raw T-1 DQE SHA-256,
  monthly 1DTE panel coverage, closing-bar coverage, strict `2026-07-01..2026-11-27` panel /
  trade / forward-exit date bounds, `feature_dtype="float64"`).
- Evaluates:
  - Method A: ONE pre-locked DEV primary endpoint per candidate (exact locked stock horizon/barrier
    for stock tracks; exact locked burst threshold + directional stock check for `sparse_burst`),
    gated at family-wise 5% Bonferroni across all `n_cand` frozen candidates (`p_primary_bonf_n_cand < 0.05`).
  - Method B: Full hardened Verify v3 across all 3 tracks (`watch_high_freq`, `intraday_stock`,
    `sparse_burst`) reading exact within-track adjusted p-values (`p_qual` / `eod_p_*_adj2`),
    with dual Stock (+1/+2 HKEX dated tick, +1m/+2m delay) and Option/0DTE payoff reporting.
  - Apples-to-apples Verify v3 re-evaluation of both protected v2 baselines + post-unseal
    signed-key clone deduplication (`deduplicate_signals_v3`).
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import time
from typing import Any, Mapping, Sequence

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from studies.signal_lab.signal_spec import SignalSpec, validate_signal_spec
from studies.signal_lab.sources import load_dev_panels
from studies.signal_lab.splits import (
    DEFAULT_CACHE_DIR,
    DEFAULT_DATA_ROOT,
    SEALED_TEST_END,
    SEALED_TEST_START,
    SEALED_UNLOCK_ENV,
    SEALED_UNLOCK_TOKEN,
    SealedTestAccessError,
)
from studies.signal_lab.verify import COST_BP, COST_RATE, FLOAT_TIE_EPS, _profit_factor
from studies.signal_lab.verify_v3 import (
    BARRIER_PRESETS_V3,
    HORIZONS_V3,
    ExtractedTradesV3,
    VerifyUniverseV3,
    _both_halves_check,
    _perm_pvalue_barrier_v3,
    _perm_pvalue_horizon_v3,
    _perm_pvalue_mfe_burst_v3,
    _positive_day_share,
    deduplicate_signals_v3,
    extract_trades_v3,
    resolve_band_v3,
    verify_signal_v3,
)

DEFAULT_FROZEN_V3_PATH = Path(__file__).resolve().parent / "frozen_candidates_v3.json"
DEFAULT_BASELINES_V2_PATH = Path(__file__).resolve().parent / "baseline_approved_v2.json"
DEFAULT_OUTPUT_V3_PATH = Path(__file__).resolve().parent / "reports" / "final_blind_test_v3.json"

# Independently pinned digests verified BEFORE unsealing (cannot be spoofed by replacing JSON)
EXPECTED_LOCK_SHA256_V3 = "a636b73ce9b019896dc8f8170773a084fa11b0f10d828336d4329156cde7d599"
EXPECTED_DQE_FULL_SHA256 = "ce1eabedd8cee9e5d9d3a161bbf012ea5e4cb34ce7f62636296398246a362ac5"
EXPECTED_PROTECTED_BASELINES = frozenset({
    "w2_f1_deep_call_pm_exhaust_sw",
    "w2_f6_oversold_pm_accel_dd_in",
})
EXPECTED_MIN_BLIND_DAYS = 100
EXPECTED_MIN_MONTHLY_1DTE_PANELS = 50
EXPECTED_MIN_MONTHLY_1DTE_DATES = 4
FWER_ALPHA = 0.05
_BURST_ROUND5_UPPER_EPS = 5e-6  # exact conservative upper bound for 5-decimal rounded burst p-values

_BURST_THRESHOLD_MAP: dict[str, float] = {
    "2pct": 0.02,
    "3pct": 0.03,
    "5pct": 0.05,
}
_VALID_TRACKS = frozenset({"watch_high_freq", "intraday_stock", "sparse_burst"})
_VALID_OPT_SIM_KEYS = frozenset({
    "near_15dte_atm_tp30_sl15",
    "dte0_otm1pct_tp30_sl15",
    "dte0_otm1pct_hold_eod",
    "",
})
_BARRIER_LOOKUP: dict[str, tuple[float, float, int | None]] = {
    name: (tp, sl, max_hold) for name, tp, sl, max_hold in BARRIER_PRESETS_V3
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _sidak_raw(p: float, n_eff: int) -> float:
    p_c = min(1.0, max(0.0, float(p)))
    return 1.0 - (1.0 - p_c) ** max(1, int(n_eff))


def _bonf_raw(p: float, n_eff: int) -> float:
    return min(1.0, max(0.0, float(p)) * max(1, int(n_eff)))


def compute_candidates_lock_sha256_v3(candidates: Sequence[Mapping[str, Any]]) -> str:
    canonical = [
        {
            "signal_id": c["signal_id"],
            "spec": c["spec"],
            "dev_locked_vehicles": c["dev_locked_vehicles"],
        }
        for c in candidates
    ]
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def verify_and_load_frozen_candidates_v3(
    path: Path,
    *,
    expected_lock_sha256: str | None = None,
) -> tuple[dict[str, Any], list[tuple[dict[str, Any], SignalSpec]], str]:
    """Load frozen v3 manifest and assert lock_sha256, optional pinned digest, vehicles, and expr_hash."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if raw.get("schema_version") != "signal_lab_frozen_v3":
        raise ValueError(f"Expected schema_version='signal_lab_frozen_v3', got {raw.get('schema_version')!r}")
    cands = raw.get("candidates", [])
    if not (1 <= len(cands) <= 20):
        raise ValueError(f"Expected 1..20 frozen v3 candidates, got {len(cands)}")

    recomputed_lock = compute_candidates_lock_sha256_v3(cands)
    manifest_lock = raw.get("lock_sha256")
    if recomputed_lock != manifest_lock:
        raise ValueError(
            f"Frozen v3 candidate lock_sha256 mismatch! manifest={manifest_lock}, actual={recomputed_lock}"
        )
    if expected_lock_sha256 is not None and recomputed_lock != expected_lock_sha256:
        raise ValueError(
            f"Frozen v3 manifest lock_sha256 does not match pinned digest! "
            f"pinned={expected_lock_sha256}, actual={recomputed_lock}"
        )

    seen_ids: set[str] = set()
    parsed: list[tuple[dict[str, Any], SignalSpec]] = []
    for c in cands:
        spec = SignalSpec.from_dict(c["spec"])
        validate_signal_spec(spec)
        if spec.signal_id != c.get("signal_id"):
            raise ValueError(f"signal_id mismatch: manifest={c.get('signal_id')!r} != spec={spec.signal_id!r}")
        if spec.signal_id in seen_ids:
            raise ValueError(f"Duplicate signal_id in frozen manifest: {spec.signal_id!r}")
        seen_ids.add(spec.signal_id)
        if spec.expr_hash() != c["spec"].get("expr_hash"):
            raise ValueError(
                f"expr_hash mismatch for {spec.signal_id}: "
                f"recomputed={spec.expr_hash()} != locked={c['spec'].get('expr_hash')}"
            )
        lv = c.get("dev_locked_vehicles")
        if not isinstance(lv, dict):
            raise ValueError(f"Missing dev_locked_vehicles dict for {spec.signal_id}")
        if lv.get("best_track") not in _VALID_TRACKS:
            raise ValueError(f"Invalid locked best_track for {spec.signal_id}: {lv.get('best_track')!r}")
        sk = str(lv.get("primary_stock_kind", "none"))
        skey = str(lv.get("primary_stock_key", ""))
        if sk == "horizon" and skey not in HORIZONS_V3:
            raise ValueError(f"Invalid locked horizon {skey!r} for {spec.signal_id}")
        if sk == "barrier" and skey not in _BARRIER_LOOKUP:
            raise ValueError(f"Invalid locked barrier {skey!r} for {spec.signal_id}")
        if sk not in ("horizon", "barrier", "none"):
            raise ValueError(f"Invalid locked primary_stock_kind {sk!r} for {spec.signal_id}")
        bthr = str(lv.get("primary_burst_threshold", "3pct"))
        if bthr not in _BURST_THRESHOLD_MAP:
            raise ValueError(f"Invalid locked primary_burst_threshold {bthr!r} for {spec.signal_id}")
        osim = str(lv.get("primary_option_sim_preset", lv.get("primary_option_sim_key", "")))
        if osim not in _VALID_OPT_SIM_KEYS:
            raise ValueError(f"Invalid locked primary_option_sim_preset {osim!r} for {spec.signal_id}")
        parsed.append((c, spec))

    return raw, parsed, _sha256_file(path)


def _summarize_opt_sim_array(arr: np.ndarray) -> dict[str, Any]:
    fa = arr[np.isfinite(arr)]
    if len(fa) == 0:
        return {
            "n": 0,
            "est_mean_pct": None,
            "est_median_pct": None,
            "est_p90_pct": None,
            "est_pf": 0.0,
            "est_win_rate": 0.0,
            "est_ge_50pct": 0.0,
            "est_ge_100pct": 0.0,
        }
    return {
        "n": int(len(fa)),
        "est_mean_pct": round(float(np.mean(fa)) * 100.0, 2),
        "est_median_pct": round(float(np.median(fa)) * 100.0, 2),
        "est_p90_pct": round(float(np.percentile(fa, 90)) * 100.0, 2),
        "est_pf": round(_profit_factor(fa), 3),
        "est_win_rate": round(float(np.mean(fa > 0.0)), 4),
        "est_ge_50pct": round(float(np.mean(fa >= 0.50)), 4),
        "est_ge_100pct": round(float(np.mean(fa >= 1.00)), 4),
    }


def evaluate_locked_vehicles_v3(
    spec: SignalSpec,
    locked_vehicles: Mapping[str, Any],
    trades: ExtractedTradesV3,
    universe: VerifyUniverseV3,
    *,
    n_perm: int,
    n_cand: int,
    seed: int,
) -> dict[str, Any]:
    """Method A: Evaluate ONLY the DEV-locked Stock & Option/0DTE vehicles with FWER gate."""
    best_track = str(locked_vehicles["best_track"])
    stock_kind = str(locked_vehicles.get("primary_stock_kind", "none"))
    stock_key = str(locked_vehicles.get("primary_stock_key", ""))
    burst_thr_label = str(locked_vehicles.get("primary_burst_threshold", "3pct"))
    burst_thr_val = _BURST_THRESHOLD_MAP[burst_thr_label]
    opt_sim_key = str(locked_vehicles.get("primary_option_sim_preset", locked_vehicles.get("primary_option_sim_key", "")))

    p_stock_unrounded = 1.0
    stock_pos_edge = False
    stock_out: dict[str, Any] = {
        "kind": stock_kind,
        "key": stock_key,
        "n_valid": 0,
        "active_days": 0,
        "unique_symbols": 0,
        "mean_tick1_bp": None,
        "mean_tick2_bp": None,
        "mean_delay_bp": None,
        "exc_tick1_bp": None,
        "pf_tick1": 0.0,
        "win_rate_tick1": 0.0,
        "both_halves_ok": False,
        "h1_bp": None,
        "h2_bp": None,
        "positive_day_share": 0.0,
        "p_raw": 1.0,
        "p_sidak_n_cand": 1.0,
        "p_bonf_n_cand": 1.0,
        "nominal_confirmed": False,
        "fwer_confirmed": False,
    }

    if trades.filled_count > 0 and stock_kind == "horizon" and stock_key in HORIZONS_V3:
        hi_i = HORIZONS_V3.index(stock_key)
        ct1 = trades.abs_net_tick1[:, hi_i]
        ct2 = trades.abs_net_tick2[:, hi_i]
        cdel = trades.abs_net_delay_tick1[:, hi_i]
        cexc = trades.exc_net_tick1[:, hi_i]
        m = np.isfinite(ct1)
        idxs = np.flatnonzero(m)
        if len(idxs) > 0:
            vt1 = ct1[m]
            vt2 = ct2[m]
            vdel = np.where(np.isfinite(cdel[m]), cdel[m], -COST_RATE)
            vexc = cexc[m & np.isfinite(cexc)]
            mt1 = float(np.mean(vt1))
            mt2 = float(np.mean(vt2))
            mdel = float(np.mean(vdel))
            mexc = float(np.mean(vexc)) if len(vexc) > 0 else math.nan
            bh_ok, h1_bp, h2_bp = _both_halves_check(ct1, trades.dates, universe.eval_dates)
            pds = _positive_day_share(ct1, trades.dates)
            p_fixed, _ = _perm_pvalue_horizon_v3(
                mt1, hi_i, hi_i, hi_i, m, trades, universe,
                excess=False, n_perm=n_perm, seed=seed + 1,
            )
            p_exc_fixed = 1.0
            if math.isfinite(mexc):
                p_exc_fixed, _ = _perm_pvalue_horizon_v3(
                    mexc, hi_i, hi_i, hi_i, m & np.isfinite(cexc), trades, universe,
                    excess=True, n_perm=n_perm, seed=seed + 2,
                )
            p_stock_unrounded = float(p_fixed)
            stock_pos_edge = bool(mt1 > 0.0)
            p_bonf = _bonf_raw(p_stock_unrounded, n_cand)
            p_sidak = _sidak_raw(p_stock_unrounded, n_cand)
            stock_out.update({
                "n_valid": int(len(idxs)),
                "active_days": len({trades.dates[i] for i in idxs}),
                "unique_symbols": len({trades.symbols[i] for i in idxs}),
                "mean_tick1_bp": round(mt1 * 10000.0, 2),
                "mean_tick2_bp": round(mt2 * 10000.0, 2),
                "mean_delay_bp": round(mdel * 10000.0, 2),
                "exc_tick1_bp": round(mexc * 10000.0, 2) if math.isfinite(mexc) else None,
                "pf_tick1": round(_profit_factor(vt1), 3),
                "win_rate_tick1": round(float(np.mean(vt1 > 0.0)), 4),
                "both_halves_ok": bh_ok,
                "h1_bp": h1_bp,
                "h2_bp": h2_bp,
                "positive_day_share": pds,
                "p_raw": round(p_stock_unrounded, 5),
                "p_exc_raw": round(p_exc_fixed, 5),
                "p_sidak_n_cand": round(p_sidak, 5),
                "p_bonf_n_cand": round(p_bonf, 5),
                "nominal_confirmed": bool(stock_pos_edge and p_stock_unrounded < FWER_ALPHA),
                "fwer_confirmed": bool(stock_pos_edge and p_bonf < FWER_ALPHA),
            })

    elif trades.filled_count > 0 and stock_kind == "barrier" and stock_key in _BARRIER_LOOKUP:
        tp, sl, max_hold = _BARRIER_LOOKUP[stock_key]
        bm = trades.barriers[stock_key]
        bt1 = bm["tick1"]
        bt2 = bm["tick2"]
        bdel = bm["delay_tick1"]
        m = np.isfinite(bt1)
        idxs = np.flatnonzero(m)
        if len(idxs) > 0:
            vt1 = bt1[m]
            vt2 = bt2[m]
            vdel = np.where(np.isfinite(bdel[m]), bdel[m], -COST_RATE)
            mt1 = float(np.mean(vt1))
            mt2 = float(np.mean(vt2))
            mdel = float(np.mean(vdel))
            bh_ok, h1_bp, h2_bp = _both_halves_check(bt1, trades.dates, universe.eval_dates)
            pds = _positive_day_share(bt1, trades.dates)
            p_raw, pool_bp = _perm_pvalue_barrier_v3(
                mt1, stock_key, tp, sl, max_hold, m, trades, universe,
                n_perm=n_perm, seed=seed + 3,
            )
            p_stock_unrounded = float(p_raw)
            stock_pos_edge = bool(mt1 > 0.0)
            p_bonf = _bonf_raw(p_stock_unrounded, n_cand)
            p_sidak = _sidak_raw(p_stock_unrounded, n_cand)
            stock_out.update({
                "n_valid": int(len(idxs)),
                "active_days": len({trades.dates[i] for i in idxs}),
                "unique_symbols": len({trades.symbols[i] for i in idxs}),
                "mean_tick1_bp": round(mt1 * 10000.0, 2),
                "mean_tick2_bp": round(mt2 * 10000.0, 2),
                "mean_delay_bp": round(mdel * 10000.0, 2),
                "exc_tick1_bp": round(mt1 * 10000.0 - pool_bp, 2),
                "pool_tick1_bp": pool_bp,
                "pf_tick1": round(_profit_factor(vt1), 3),
                "win_rate_tick1": round(float(np.mean(vt1 > 0.0)), 4),
                "both_halves_ok": bh_ok,
                "h1_bp": h1_bp,
                "h2_bp": h2_bp,
                "positive_day_share": pds,
                "p_raw": round(p_stock_unrounded, 5),
                "p_sidak_n_cand": round(p_sidak, 5),
                "p_bonf_n_cand": round(p_bonf, 5),
                "nominal_confirmed": bool(stock_pos_edge and p_stock_unrounded < FWER_ALPHA),
                "fwer_confirmed": bool(stock_pos_edge and p_bonf < FWER_ALPHA),
            })

    # 2. Locked Option / 0DTE Burst Vehicle
    fin_mfe = np.isfinite(trades.mfe_eod) if trades.filled_count > 0 else np.zeros(0, dtype=bool)
    p_burst_unrounded = 1.0
    burst_pos_edge = False
    burst_out: dict[str, Any] = {
        "threshold": burst_thr_label,
        "n_valid": int(np.sum(fin_mfe)),
        "rate": 0.0,
        "pool_rate": 0.0,
        "lift": 0.0,
        "p_raw": 1.0,
        "p_sidak_n_cand": 1.0,
        "p_bonf_n_cand": 1.0,
        "nominal_confirmed": False,
        "fwer_confirmed": False,
        "option_sim_preset": opt_sim_key,
        "option_sim_disclaimer": "model_estimate_from_stock_1m_and_t1_iv_not_option_tape",
        "option_sim": None,
    }
    if trades.filled_count > 0 and np.any(fin_mfe):
        mfe_e = trades.mfe_eod[fin_mfe]
        obs_rate = float(np.mean(mfe_e >= burst_thr_val - FLOAT_TIE_EPS))
        p_map, pool_map = _perm_pvalue_mfe_burst_v3(
            {burst_thr_val: obs_rate}, fin_mfe, trades, universe,
            window="eod", n_perm=n_perm, seed=seed + 4,
        )
        p_burst_rounded = float(p_map[burst_thr_val])
        # verify_v3._perm_pvalue_mfe_burst_v3 rounds to 5 decimals; add +5e-6 upper bound for strict FWER
        p_burst_unrounded = min(1.0, p_burst_rounded + _BURST_ROUND5_UPPER_EPS)
        pool_r = pool_map[burst_thr_val]
        lift = round(obs_rate / max(1e-4, pool_r), 2)
        burst_pos_edge = bool(lift >= 1.50)
        p_b_bonf = _bonf_raw(p_burst_unrounded, n_cand)
        p_b_sidak = _sidak_raw(p_burst_unrounded, n_cand)
        sim_map = {
            "near_15dte_atm_tp30_sl15": trades.opt_near_ret,
            "dte0_otm1pct_tp30_sl15": trades.opt_dte0_barrier_ret,
            "dte0_otm1pct_hold_eod": trades.opt_dte0_eod_ret,
        }
        sim_summary = _summarize_opt_sim_array(sim_map[opt_sim_key]) if opt_sim_key in sim_map else None
        burst_out.update({
            "rate": round(obs_rate, 4),
            "pool_rate": pool_r,
            "lift": lift,
            "p_raw": round(p_burst_rounded, 5),
            "p_upper_bound": round(p_burst_unrounded, 6),
            "p_sidak_n_cand": round(p_b_sidak, 5),
            "p_bonf_n_cand": round(p_b_bonf, 5),
            "nominal_confirmed": bool(burst_pos_edge and p_burst_unrounded < FWER_ALPHA),
            "fwer_confirmed": bool(burst_pos_edge and p_b_bonf < FWER_ALPHA),
            "option_sim": sim_summary,
        })

    # ONE DEV-locked primary endpoint per candidate for across-candidate FWER 5% control
    if best_track == "sparse_burst":
        primary_endpoint = f"option_burst:{burst_thr_label}"
        primary_p_raw = p_burst_unrounded
        primary_edge_ok = bool(burst_pos_edge and stock_pos_edge)
    else:
        primary_endpoint = f"stock:{stock_kind}:{stock_key}"
        primary_p_raw = p_stock_unrounded
        primary_edge_ok = stock_pos_edge

    primary_p_bonf = _bonf_raw(primary_p_raw, n_cand)
    primary_p_sidak = _sidak_raw(primary_p_raw, n_cand)
    nominal_ok = bool(primary_edge_ok and primary_p_raw < FWER_ALPHA)
    fwer_ok = bool(primary_edge_ok and primary_p_bonf < FWER_ALPHA)

    return {
        "locked_best_track": best_track,
        "primary_endpoint": primary_endpoint,
        "primary_p_raw": round(primary_p_raw, 5),
        "primary_p_bonf_n_cand": round(primary_p_bonf, 5),
        "primary_p_sidak_n_cand": round(primary_p_sidak, 5),
        "stock": stock_out,
        "option_burst": burst_out,
        "locked_track_nominal_confirmed": nominal_ok,
        "locked_track_fwer_confirmed": fwer_ok,
    }


def _strip_trigger_keys(obj: dict[str, Any]) -> dict[str, Any]:
    out = dict(obj)
    out.pop("trigger_sdd_keys", None)
    out.pop("trigger_sd_keys", None)
    return out


def extract_best_track_within_p(method_b: Mapping[str, Any]) -> tuple[float, str]:
    """Extract Verify v3's real within-track adjusted p-value; raise if missing on a passing track."""
    bt = method_b.get("best_track")
    tracks = method_b.get("tracks", {})
    ob = method_b.get("option_burst", {})

    def _track_p(track_name: str) -> tuple[float, str]:
        td = tracks[track_name]
        if track_name in ("watch_high_freq", "intraday_stock"):
            if "p_qual" not in td or td["p_qual"] is None:
                raise KeyError(f"Missing p_qual on track {track_name!r} for {method_b.get('signal_id')!r}")
            return float(td["p_qual"]), f"{track_name}:p_qual"
        if track_name == "sparse_burst":
            veh = str(td.get("vehicle", ""))
            if veh == "burst:eod_5pct":
                if "eod_p_5pct_adj2" not in ob or ob["eod_p_5pct_adj2"] is None:
                    raise KeyError(f"Missing eod_p_5pct_adj2 for {method_b.get('signal_id')!r}")
                return float(ob["eod_p_5pct_adj2"]), "sparse_burst:eod_p_5pct_adj2"
            if veh == "burst:eod_3pct":
                if "eod_p_3pct_adj2" not in ob or ob["eod_p_3pct_adj2"] is None:
                    raise KeyError(f"Missing eod_p_3pct_adj2 for {method_b.get('signal_id')!r}")
                return float(ob["eod_p_3pct_adj2"]), "sparse_burst:eod_p_3pct_adj2"
            raise KeyError(f"Unrecognized sparse_burst vehicle {veh!r} for {method_b.get('signal_id')!r}")
        raise KeyError(f"Unknown track {track_name!r}")

    if method_b.get("passed"):
        if not bt or bt not in tracks:
            raise KeyError(f"Passing signal {method_b.get('signal_id')!r} missing valid best_track={bt!r}")
        return _track_p(str(bt))

    cands: list[tuple[float, str]] = []
    for tname in ("watch_high_freq", "intraday_stock", "sparse_burst"):
        if tname in tracks:
            try:
                cands.append(_track_p(tname))
            except KeyError:
                continue
    return min(cands, key=lambda kv: kv[0]) if cands else (1.0, "none")


def _acquire_run_lock(lock_path: Path, metadata: Mapping[str, Any]) -> None:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("x", encoding="utf-8") as f:
        f.write(json.dumps(dict(metadata), indent=2, ensure_ascii=False) + "\n")


def run_final_blind_test_v3(
    *,
    confirm_unseal: bool,
    frozen_path: Path = DEFAULT_FROZEN_V3_PATH,
    baselines_path: Path | None = DEFAULT_BASELINES_V2_PATH,
    data_root: Path = DEFAULT_DATA_ROOT,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    output_path: Path = DEFAULT_OUTPUT_V3_PATH,
    n_perm: int = 10000,
    workers: int = 4,
    seed: int = 20260701,
    strict_official: bool = True,
    expected_lock_sha256: str | None = EXPECTED_LOCK_SHA256_V3,
    expected_dqe_sha256: str | None = EXPECTED_DQE_FULL_SHA256,
) -> dict[str, Any]:
    if not confirm_unseal:
        raise SealedTestAccessError(
            f"Final blind test v3 ({SEALED_TEST_START}..{SEALED_TEST_END}) is SEALED. "
            "Pass exact --confirm-unseal-2026-07-01 ONLY after freezing & auditing v3 candidates."
        )
    if strict_official and (expected_lock_sha256 is None or expected_dqe_sha256 is None):
        raise ValueError("strict_official=True requires non-None expected_lock_sha256 and expected_dqe_sha256.")

    t0 = time.perf_counter()
    pinned_lock = expected_lock_sha256 if strict_official else None
    frozen_raw, parsed_candidates, frozen_file_sha256 = verify_and_load_frozen_candidates_v3(
        frozen_path, expected_lock_sha256=pinned_lock
    )
    n_cand = len(parsed_candidates)

    # Canonical one-shot lock keyed to (freeze_lock_sha256, blind_window), independent of --out name,
    # acquired BEFORE touching or hashing ANY sealed file!
    canonical_lock = (
        output_path.parent
        / f".blind_v3_run_{frozen_raw['lock_sha256'][:16]}_{SEALED_TEST_START}_{SEALED_TEST_END}.lock"
    )
    if output_path.is_file() or canonical_lock.is_file():
        raise FileExistsError(
            f"Refusing repeat unseal: output ({output_path}) or canonical run lock ({canonical_lock}) already exists."
        )

    baseline_specs: list[tuple[dict[str, Any], SignalSpec]] = []
    if baselines_path is not None and baselines_path.is_file():
        b_raw = json.loads(baselines_path.read_text(encoding="utf-8"))
        for b_entry in b_raw.get("signals", []):
            bspec = SignalSpec.from_dict(b_entry["spec"])
            validate_signal_spec(bspec)
            baseline_specs.append((b_entry, bspec))
    found_baseline_ids = {s.signal_id for _, s in baseline_specs}
    if strict_official and found_baseline_ids != EXPECTED_PROTECTED_BASELINES:
        raise ValueError(
            f"Official run requires exact protected v2 baselines {sorted(EXPECTED_PROTECTED_BASELINES)}, "
            f"got {sorted(found_baseline_ids)}"
        )

    raw_dqe_full = cache_dir / "hkex_dqe_raw_full.json.gz"
    if not raw_dqe_full.is_file():
        raise FileNotFoundError(
            f"Required full HKEX dqe dataset not found at {raw_dqe_full}. "
            "Refusing to fall back silently to dev-truncated options cache."
        )

    # Acquire durable O_EXCL run lock BEFORE reading or hashing a single byte of sealed data!
    _acquire_run_lock(
        canonical_lock,
        {
            "run_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "window": f"{SEALED_TEST_START}..{SEALED_TEST_END}",
            "frozen_lock_sha256": frozen_raw["lock_sha256"],
            "output_path": str(output_path),
            "strict_official": strict_official,
        },
    )

    dqe_full_sha256 = _sha256_file(raw_dqe_full)
    if strict_official and dqe_full_sha256 != expected_dqe_sha256:
        raise ValueError(
            f"hkex_dqe_raw_full.json.gz SHA-256 mismatch! "
            f"expected={expected_dqe_sha256}, actual={dqe_full_sha256}"
        )

    prev_unlock = os.environ.get(SEALED_UNLOCK_ENV)
    os.environ[SEALED_UNLOCK_ENV] = SEALED_UNLOCK_TOKEN
    try:
        panels, eval_dates = load_dev_panels(
            data_root=data_root,
            cache_dir=cache_dir,
            start_date=SEALED_TEST_START,
            end_date=SEALED_TEST_END,
            split="blind",
            allow_sealed=True,
            workers=workers,
            feature_dtype="float64",
        )

        if not eval_dates:
            raise RuntimeError(f"No evaluation dates found in {SEALED_TEST_START}..{SEALED_TEST_END}")
        if strict_official and len(eval_dates) < EXPECTED_MIN_BLIND_DAYS:
            raise RuntimeError(
                f"Incomplete sealed calendar: got {len(eval_dates)} days < {EXPECTED_MIN_BLIND_DAYS}"
            )
        if min(eval_dates) < SEALED_TEST_START or max(eval_dates) > SEALED_TEST_END:
            raise RuntimeError(f"eval_dates out of bounds: {min(eval_dates)}..{max(eval_dates)}")

        hkex_panel_count = 0
        monthly_1dte_panel_count = 0
        panel_dates: set[str] = set()
        monthly_1dte_dates: set[str] = set()
        for p in panels:
            if p.date < SEALED_TEST_START or p.date > SEALED_TEST_END:
                raise RuntimeError(f"Panel date out of blind bounds: {p.symbol} {p.date}")
            panel_dates.add(p.date)
            for hd, fd in p.future_dates.items():
                if not isinstance(fd, str) or len(fd) != 10 or fd <= p.date or fd > SEALED_TEST_END:
                    raise RuntimeError(
                        f"Future exit date leak: {p.symbol} {p.date} +{hd}d -> {fd!r} > {SEALED_TEST_END}"
                    )
            if "hkex_options" in p.available_sources:
                hkex_panel_count += 1
            if float(p.scalar_features.get("opt_has_1dte_monthly", 0.0) or 0.0) >= 1.0:
                monthly_1dte_panel_count += 1
                monthly_1dte_dates.add(p.date)

        if hkex_panel_count == 0:
            raise RuntimeError("Zero blind panels have hkex_options source!")
        if strict_official and len(panel_dates) < EXPECTED_MIN_BLIND_DAYS:
            raise RuntimeError(
                f"Incomplete usable panel calendar: got {len(panel_dates)} distinct panel dates "
                f"< {EXPECTED_MIN_BLIND_DAYS}"
            )
        if strict_official and (
            monthly_1dte_panel_count < EXPECTED_MIN_MONTHLY_1DTE_PANELS
            or len(monthly_1dte_dates) < EXPECTED_MIN_MONTHLY_1DTE_DATES
        ):
            raise RuntimeError(
                f"Incomplete raw T-1 DQE monthly 1DTE coverage: got {monthly_1dte_panel_count} panels "
                f"across {len(monthly_1dte_dates)} dates (need >= {EXPECTED_MIN_MONTHLY_1DTE_PANELS} panels "
                f"and >= {EXPECTED_MIN_MONTHLY_1DTE_DATES} distinct dates)"
            )

        load_sec = time.perf_counter() - t0
        t_prep = time.perf_counter()
        universe = VerifyUniverseV3(panels, eval_dates, split="blind", allow_sealed=True)
        prep_sec = time.perf_counter() - t_prep
        full_close_panels = sum(1 for pr in universe.prepared if pr.session_end_slot >= 325)
        full_close_rate = round(full_close_panels / max(1, len(universe.prepared)), 4)
    finally:
        if prev_unlock is None:
            os.environ.pop(SEALED_UNLOCK_ENV, None)
        else:
            os.environ[SEALED_UNLOCK_ENV] = prev_unlock

    print(
        f"[blind-v3] loaded {len(panels)} float64 panels ({hkex_panel_count} hkex_options, "
        f"{monthly_1dte_panel_count} monthly_1dte, close_cov={full_close_rate:.1%}) across "
        f"{len(eval_dates)} trading days ({eval_dates[0]}..{eval_dates[-1]}) "
        f"in {load_sec:.1f}s (prep {prep_sec:.1f}s)",
        flush=True,
    )

    # 1. Re-evaluate protected v2 baselines under Verify v3 for apples-to-apples table & dedup
    baseline_full_for_dedup: list[dict[str, Any]] = []
    baseline_results: list[dict[str, Any]] = []
    protected_ids: set[str] = set()
    for b_idx, (b_entry, bspec) in enumerate(baseline_specs):
        protected_ids.add(bspec.signal_id)
        tb0 = time.perf_counter()
        mb = verify_signal_v3(bspec, universe, n_perm=n_perm, seed=seed + 50000 + b_idx * 100, ledger_path=None)
        baseline_full_for_dedup.append(mb)
        baseline_results.append({
            "signal_id": bspec.signal_id,
            "name": bspec.name,
            "protected_baseline_v2": True,
            "v2_final_grade": b_entry.get("best_grade"),
            "v2_best_board": b_entry.get("best_board"),
            "verify_v3": _strip_trigger_keys(mb),
            "elapsed_sec": round(time.perf_counter() - tb0, 2),
        })
        print(
            f"  [baseline-v2 {b_idx + 1}/{len(baseline_specs)}] {bspec.signal_id}: "
            f"n={mb['frequency']['n_trades']} tracks={mb['passed_tracks']} grade={mb['grade']} "
            f"stock={mb['stock']['primary_key']}({mb['stock']['primary']['mean_tick1_bp'] if mb['stock']['primary'] else None}bp)",
            flush=True,
        )

    # 2. Evaluate all frozen v3 candidates
    results: list[dict[str, Any]] = []
    passing_v3_for_dedup: list[dict[str, Any]] = []

    for idx, (cand_meta, spec) in enumerate(parsed_candidates):
        tc0 = time.perf_counter()
        band = resolve_band_v3(spec)
        delay_mins = 1 if band == "scalp" else 2
        trades = extract_trades_v3(spec, universe, delay_mins=delay_mins)
        for td in trades.dates:
            if td < SEALED_TEST_START or td > SEALED_TEST_END:
                raise RuntimeError(f"Trade date leak for {spec.signal_id}: {td}")

        method_a = evaluate_locked_vehicles_v3(
            spec,
            cand_meta["dev_locked_vehicles"],
            trades,
            universe,
            n_perm=n_perm,
            n_cand=n_cand,
            seed=seed + idx * 100 + 1,
        )
        method_b = verify_signal_v3(
            spec,
            universe,
            n_perm=n_perm,
            seed=seed + idx * 100 + 20,
            ledger_path=None,
        )
        p_within, p_within_src = extract_best_track_within_p(method_b)
        p_within_sidak = round(_sidak_raw(p_within, n_cand), 5)
        p_within_bonf = round(_bonf_raw(p_within, n_cand), 5)
        passed_b = bool(method_b["passed"])
        fwer_ok = bool(method_a["locked_track_fwer_confirmed"])
        nominal_ok = bool(method_a["locked_track_nominal_confirmed"])
        pre_dedup_pass = bool(passed_b and fwer_ok)
        if pre_dedup_pass:
            passing_v3_for_dedup.append(method_b)

        rec = {
            "signal_id": spec.signal_id,
            "name": spec.name,
            "direction": method_b["direction"],
            "horizon_band": band,
            "family": method_b["family"],
            "sources": list(spec.sources),
            "expr_hash": spec.expr_hash(),
            "spec": cand_meta["spec"],
            "dev_locked_vehicles": cand_meta["dev_locked_vehicles"],
            "dev_summary": cand_meta.get("dev_summary", {}),
            "method_a_locked": method_a,
            "method_b_verify_v3": _strip_trigger_keys(method_b),
            "multiple_testing": {
                "n_frozen_candidates": n_cand,
                "fwer_alpha": FWER_ALPHA,
                "method_a_primary_endpoint": method_a["primary_endpoint"],
                "method_a_p_raw": method_a["primary_p_raw"],
                "method_a_p_bonf_n_cand": method_a["primary_p_bonf_n_cand"],
                "method_a_p_sidak_n_cand": method_a["primary_p_sidak_n_cand"],
                "method_b_p_source": p_within_src,
                "method_b_p_within_track_adj": round(p_within, 5),
                "method_b_p_sidak_n_cand": p_within_sidak,
                "method_b_p_bonf_n_cand": p_within_bonf,
            },
            "passed_method_b": passed_b,
            "method_a_nominal_confirmed": nominal_ok,
            "method_a_fwer_confirmed": fwer_ok,
            "passed_final_blind": pre_dedup_pass,
            "final_grade": int(method_b["grade"]) if pre_dedup_pass else 0,
            "final_best_track": method_b["best_track"] if pre_dedup_pass else None,
            "elapsed_sec": round(time.perf_counter() - tc0, 2),
        }
        results.append(rec)
        ps = method_b["stock"]["primary"]
        ob = method_b["option_burst"]
        print(
            f"  [{idx + 1}/{n_cand}] {spec.signal_id} ({band}): "
            f"n={method_b['frequency']['n_trades']} d={method_b['frequency']['active_days']} | "
            f"A_fwer={fwer_ok} (p_raw={method_a['primary_p_raw']}, p_bonf={method_a['primary_p_bonf_n_cand']}) | "
            f"B_tracks={method_b['passed_tracks']} g={method_b['grade']} p_in={round(p_within, 5)} "
            f"stk={method_b['stock']['primary_key']}({ps['mean_tick1_bp'] if ps else None}bp) "
            f"lift3={ob.get('eod_lift_3pct')}x | FINAL={'PASS' if rec['passed_final_blind'] else 'FAIL'}",
            flush=True,
        )

    # 3. Post-unseal signed-key clone deduplication across passing v3 + protected v2 baselines
    dedup_pool = list(baseline_full_for_dedup) + list(passing_v3_for_dedup)
    kept_dedup, dropped_dedup = deduplicate_signals_v3(dedup_pool, protected_ids=protected_ids)
    kept_v3_ids = [c["signal_id"] for c in kept_dedup if c["signal_id"] not in protected_ids]
    dropped_v3_ids = {d["signal_id"] for d in dropped_dedup}
    for r in results:
        if r["signal_id"] in dropped_v3_ids:
            r["dedup_dropped_post_blind"] = True
            r["passed_final_blind"] = False
            r["final_grade"] = 0
            r["final_best_track"] = None
        else:
            r["dedup_dropped_post_blind"] = False

    src_dir = Path(__file__).resolve().parent
    payload = {
        "schema_version": "signal_lab_final_blind_v3",
        "run_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "blind_window": {
            "start_date": SEALED_TEST_START,
            "end_date": SEALED_TEST_END,
            "actual_first_day": eval_dates[0],
            "actual_last_day": eval_dates[-1],
            "trading_days": len(eval_dates),
            "symbols_count": len({p.symbol for p in panels}),
            "panels_count": len(panels),
            "hkex_options_panels_count": hkex_panel_count,
            "monthly_1dte_panels_count": monthly_1dte_panel_count,
            "full_close_panel_rate": full_close_rate,
            "feature_dtype": "float64",
        },
        "protocol": {
            "n_candidates": n_cand,
            "n_perm": n_perm,
            "fwer_alpha": FWER_ALPHA,
            "cost_bp": COST_BP,
            "primary_slippage": "+1 HKEX dated tick",
            "stress_slippage": "+2 HKEX dated ticks",
            "sealed_test_start_const": SEALED_TEST_START,
            "pass_rule": (
                "Method B Verify v3 passed AND Method A single DEV-locked primary endpoint "
                "FWER-confirmed (unrounded Bonferroni p * n_cand < 0.05) AND post-blind clone dedup kept"
            ),
        },
        "fingerprints": {
            "frozen_candidates_lock_sha256": frozen_raw["lock_sha256"],
            "frozen_candidates_file_sha256": frozen_file_sha256,
            "hkex_dqe_raw_full_sha256": dqe_full_sha256,
            "verify_v3_py_sha256": _sha256_file(src_dir / "verify_v3.py"),
            "verify_py_sha256": _sha256_file(src_dir / "verify.py"),
            "sources_py_sha256": _sha256_file(src_dir / "sources.py"),
            "hkex_dqe_py_sha256": _sha256_file(src_dir / "hkex_dqe.py"),
            "intraday_features_py_sha256": _sha256_file(src_dir / "intraday_features.py"),
            "splits_py_sha256": _sha256_file(src_dir / "splits.py"),
            "signal_spec_py_sha256": _sha256_file(src_dir / "signal_spec.py"),
        },
        "protected_v2_baselines": baseline_results,
        "post_blind_dedup": {
            "protected_ids": sorted(protected_ids),
            "kept_v3_ids": kept_v3_ids,
            "dropped": dropped_dedup,
        },
        "summary": {
            "passed_count": sum(1 for r in results if r["passed_final_blind"]),
            "failed_count": sum(1 for r in results if not r["passed_final_blind"]),
            "passed_signal_ids": [r["signal_id"] for r in results if r["passed_final_blind"]],
            "failed_signal_ids": [r["signal_id"] for r in results if not r["passed_final_blind"]],
            "passed_by_track": {
                trk: [r["signal_id"] for r in results if r["passed_final_blind"] and r["final_best_track"] == trk]
                for trk in ("watch_high_freq", "intraday_stock", "sparse_burst")
            },
        },
        "results": results,
        "total_elapsed_sec": round(time.perf_counter() - t0, 2),
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    tmp_path = output_path.with_suffix(output_path.suffix + ".tmp")
    tmp_path.write_text(serialized, encoding="utf-8")
    os.replace(tmp_path, output_path)
    print(f"[blind-v3] wrote {output_path} in {payload['total_elapsed_sec']}s", flush=True)
    return payload


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="One-shot Final Blind Test v3 (2026-07-01 .. 2026-11-27).",
        allow_abbrev=False,
    )
    ap.add_argument("--confirm-unseal-2026-07-01", action="store_true", dest="confirm_unseal")
    ap.add_argument("--frozen", default=str(DEFAULT_FROZEN_V3_PATH))
    ap.add_argument("--baselines", default=str(DEFAULT_BASELINES_V2_PATH))
    ap.add_argument("--data-dir", default=str(DEFAULT_DATA_ROOT))
    ap.add_argument("--cache-dir", default=str(DEFAULT_CACHE_DIR))
    ap.add_argument("--out", default=str(DEFAULT_OUTPUT_V3_PATH))
    ap.add_argument("--n-perm", type=int, default=10000)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--seed", type=int, default=20260701)
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    run_final_blind_test_v3(
        confirm_unseal=args.confirm_unseal,
        frozen_path=Path(args.frozen),
        baselines_path=Path(args.baselines) if args.baselines else None,
        data_root=Path(args.data_dir),
        cache_dir=Path(args.cache_dir),
        output_path=Path(args.out),
        n_perm=args.n_perm,
        workers=args.workers,
        seed=args.seed,
        strict_official=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
