"""Signal Lab v3 Dev-Only Short-Term, Minute-Level & 1DTE OTM Mining Engine.

Strictly dev-isolated (`2025-12-01 .. 2026-06-15`):
- Verifies SHA-256 of the audited DEV bundle (`dev_bundle_v2_20260630.zip`) and calls
  `audit_dev_tree_zero_sealed(dev_dir, dqe_path)["zero_sealed_verified"] is True`
  BEFORE loading any panel or cached `VerifyUniverseV3`.
- Supports sharded parallel Colab execution (`--shard a|b|final`, `--wave 1|2|final`,
  `--n-perm`, `--out-json`) with fork-based multiprocessing over one shared
  `VerifyUniverseV3(..., split="dev")` (`feature_dtype="float64"`).
- Evaluates v2 protected baselines (`baseline_specs_v2.json`), runs strict signed-key
  protected-baseline-first deduplication (`deduplicate_signals_v3`), and freezes
  passing non-clone v3 candidates with deterministic `lock_sha256`.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import multiprocessing as mp
from pathlib import Path
import pickle
import subprocess
import time
from typing import Any, Mapping, Sequence
import zipfile

from .signal_spec import SignalSpec, validate_signal_spec
from .sources import (
    DEFAULT_MAX_HORIZON_DAYS,
    DEV_DATA_SUBDIR,
    DEV_DQE_FILENAME,
    DEV_END,
    DEV_START,
    SEALED_TEST_START,
    DayPanel,
    SealedTestAccessError,
    SplitLeakageError,
    audit_dev_tree_zero_sealed,
    guard_date_access,
    guard_label_horizon,
    load_dev_panels,
)
import numpy as np
from .verify_v3 import (
    DEFAULT_LEDGER_V3_PATH,
    DEFAULT_N_PERM_V3,
    VerifyUniverseV3,
    deduplicate_signals_v3,
    verify_signal_v3,
)

# ---------------------------------------------------------------------------
# Constants & Canonical Paths
# ---------------------------------------------------------------------------

FROZEN_V3_SCHEMA_VERSION = "signal_lab_frozen_v3"
DEV_WINDOW_LABEL = f"{DEV_START}..{DEV_END}"
EXPECTED_DEV_BUNDLE_SHA256 = "31bbf0f0c8090ac2a77e3851594af68a48840770a574c360617ae07cf4e76028"
GDRIVE_DEV_BUNDLE_REMOTE = "gdrive:colab-autoresearch/signal-lab-v2-dev/dev_bundle_v2_20260630.zip"
PROTECTED_V2_BASELINE_IDS: frozenset[str] = frozenset({
    "w2_f1_deep_call_pm_exhaust_sw",
    "w2_f6_oversold_pm_accel_dd_in",
})

MODULE_DIR = Path(__file__).resolve().parent
BASELINE_SPECS_V2_PATH = MODULE_DIR / "baseline_specs_v2.json"
DEFAULT_FROZEN_V3_PATH = MODULE_DIR / "frozen_candidates_v3.json"
DEFAULT_REPORTS_DIR = MODULE_DIR / "reports"


# ---------------------------------------------------------------------------
# Spec Builders & Canonical Lock Helpers
# ---------------------------------------------------------------------------

def make_spec(
    *,
    signal_id: str,
    name: str,
    description: str,
    family: str,
    horizon_band: str,
    wave: int,
    sources: Sequence[str],
    long_expr: str = "",
    short_expr: str = "",
    params: Mapping[str, float] | None = None,
    seed_group: str = "",
) -> SignalSpec:
    """Create and immediately AST-validate a white-box SignalSpec."""
    meta: dict[str, Any] = {
        "horizon_band": horizon_band,
        "family": family,
        "wave": int(wave),
    }
    if seed_group:
        meta["seed_group"] = seed_group
    spec = SignalSpec(
        signal_id=signal_id,
        name=name,
        description=description,
        sources=tuple(sources),
        long_expr=long_expr.strip(),
        short_expr=short_expr.strip(),
        params={k: float(v) for k, v in (params or {}).items()},
        metadata=meta,
    )
    validate_signal_spec(spec)
    return spec


def load_v2_baseline_specs(path: Path = BASELINE_SPECS_V2_PATH) -> list[SignalSpec]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    specs: list[SignalSpec] = []
    for item in raw.get("signals", []):
        specs.append(SignalSpec.from_dict(item["spec"]))
    return specs


def strip_large_keys(res: Mapping[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of a verify_v3 result without bulky trigger key lists."""
    return {
        k: v
        for k, v in res.items()
        if k not in ("trigger_sdd_keys", "trigger_sd_keys")
    }


def select_dev_locked_vehicles(res: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministically lock DEV stock/burst/option vehicles for blind test evaluation."""
    best_track = res.get("best_track") or "intraday_stock"
    stock = res.get("stock") or {}
    primary_stock_kind = str(stock.get("primary_kind") or "none")
    primary_stock_key = str(stock.get("primary_key") or "")

    ob = res.get("option_burst") or {}
    l3 = float(ob.get("eod_lift_3pct") or 0.0)
    p3 = float(ob.get("eod_p_3pct_adj2") if ob.get("eod_p_3pct_adj2") is not None else 1.0)
    l5 = float(ob.get("eod_lift_5pct") or 0.0)
    p5 = float(ob.get("eod_p_5pct_adj2") if ob.get("eod_p_5pct_adj2") is not None else 1.0)
    hit5 = (l5 >= 2.20 and p5 <= 0.02)
    hit3 = (l3 >= 1.80 and p3 <= 0.02)
    if hit5:
        primary_burst_threshold = "5pct"
    elif hit3:
        primary_burst_threshold = "3pct"
    elif (p5, -l5) < (p3, -l3):
        primary_burst_threshold = "5pct"
    else:
        primary_burst_threshold = "3pct"

    opt_sim = ob.get("option_sim") or {}
    sim_names = ("dte0_otm1pct_tp30_sl15", "dte0_otm1pct_hold_eod", "near_15dte_atm_tp30_sl15")
    best_sim_name = "near_15dte_atm_tp30_sl15"
    best_sim_rank = (-1e18, -1e18, -1)
    for sk in sim_names:
        sm = opt_sim.get(sk) or {}
        n_s = int(sm.get("n") or 0)
        mean_p = sm.get("est_mean_pct")
        pf_s = float(sm.get("est_pf") or 0.0)
        if n_s > 0 and mean_p is not None and math.isfinite(float(mean_p)):
            rank = (float(mean_p), pf_s, n_s)
            if rank > best_sim_rank:
                best_sim_rank = rank
                best_sim_name = sk

    return {
        "best_track": str(best_track),
        "primary_stock_kind": primary_stock_kind,
        "primary_stock_key": primary_stock_key,
        "primary_burst_threshold": primary_burst_threshold,
        "primary_option_sim_key": best_sim_name,
    }


def compute_lock_sha256_v3(candidates: Sequence[Mapping[str, Any]]) -> str:
    """Canonical SHA-256 over frozen (signal_id, spec, dev_locked_vehicles)."""
    payload = [
        {
            "signal_id": c["signal_id"],
            "spec": c["spec"],
            "dev_locked_vehicles": c["dev_locked_vehicles"],
        }
        for c in candidates
    ]
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_frozen_document_v3(
    final_results: Sequence[Mapping[str, Any]],
    *,
    protected_ids: set[str] | frozenset[str] = PROTECTED_V2_BASELINE_IDS,
    max_candidates: int = 15,
) -> dict[str, Any]:
    """Deduplicate passing v3 candidates against protected v2 baselines and build frozen JSON."""
    prot_set = set(protected_ids)
    baselines_full = [r for r in final_results if r["signal_id"] in prot_set]
    passing_new = [r for r in final_results if r["signal_id"] not in prot_set and r.get("passed")]

    kept_all, dedup_dropped = deduplicate_signals_v3(
        [*baselines_full, *passing_new],
        protected_ids=prot_set,
    )
    kept_new = [r for r in kept_all if r["signal_id"] not in prot_set]
    if max_candidates > 0 and len(kept_new) > max_candidates:
        kept_new = kept_new[:max_candidates]

    candidates: list[dict[str, Any]] = []
    for r in kept_new:
        dev_locked = select_dev_locked_vehicles(r)
        dev_sum = strip_large_keys(r)
        candidates.append({
            "signal_id": r["signal_id"],
            "name": r["name"],
            "direction": r["direction"],
            "horizon_band": r["horizon_band"],
            "family": r["family"],
            "sources": list(r["sources"]),
            "expr_hash": r["expr_hash"],
            "spec": r["spec"],
            "dev_locked_vehicles": dev_locked,
            "dev_summary": dev_sum,
        })

    doc: dict[str, Any] = {
        "schema_version": FROZEN_V3_SCHEMA_VERSION,
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "dev_window": DEV_WINDOW_LABEL,
        "dev_bundle_sha256": EXPECTED_DEV_BUNDLE_SHA256,
        "dev_v2_baselines": [strip_large_keys(b) for b in baselines_full],
        "dedup_dropped": dedup_dropped,
        "candidates": candidates,
        "lock_sha256": compute_lock_sha256_v3(candidates),
    }
    validate_frozen_document_v3(doc)
    return doc


def validate_frozen_document_v3(doc: Mapping[str, Any]) -> None:
    """Strictly validate frozen_candidates_v3.json schema, hashes, specs, and zero-sealed dates."""
    if doc.get("schema_version") != FROZEN_V3_SCHEMA_VERSION:
        raise ValueError(f"Unexpected schema_version: {doc.get('schema_version')!r}")
    if doc.get("dev_window") != DEV_WINDOW_LABEL:
        raise ValueError(f"Unexpected dev_window: {doc.get('dev_window')!r}")
    if doc.get("dev_bundle_sha256") != EXPECTED_DEV_BUNDLE_SHA256:
        raise ValueError(f"Unexpected dev_bundle_sha256: {doc.get('dev_bundle_sha256')!r}")

    cands = doc.get("candidates")
    if not isinstance(cands, list):
        raise ValueError("candidates must be a list")

    expected_lock = compute_lock_sha256_v3(cands)
    if doc.get("lock_sha256") != expected_lock:
        raise ValueError(f"lock_sha256 mismatch: {doc.get('lock_sha256')} != {expected_lock}")

    seen_ids: set[str] = set()
    seen_hashes: set[str] = set()
    required_vehicle_keys = {
        "best_track",
        "primary_stock_kind",
        "primary_stock_key",
        "primary_burst_threshold",
        "primary_option_sim_key",
    }
    for c in cands:
        sid = c["signal_id"]
        if sid in seen_ids:
            raise ValueError(f"Duplicate frozen signal_id: {sid}")
        if sid in PROTECTED_V2_BASELINE_IDS:
            raise ValueError(f"Protected v2 baseline {sid} must not appear in new v3 candidates.")
        seen_ids.add(sid)

        spec = SignalSpec.from_dict(c["spec"])
        validate_signal_spec(spec)
        eh = spec.expr_hash()
        if c.get("expr_hash") != eh or c["spec"].get("expr_hash") != eh:
            raise ValueError(f"expr_hash mismatch for {sid}: expected {eh}")
        if eh in seen_hashes:
            raise ValueError(f"Duplicate expr_hash {eh} in frozen candidates ({sid}).")
        seen_hashes.add(eh)

        dlv = c.get("dev_locked_vehicles") or {}
        if set(dlv.keys()) != required_vehicle_keys:
            raise ValueError(f"Invalid dev_locked_vehicles keys for {sid}: {set(dlv.keys())}")
        if dlv["primary_burst_threshold"] not in ("3pct", "5pct"):
            raise ValueError(f"Invalid primary_burst_threshold for {sid}: {dlv['primary_burst_threshold']!r}")
        if dlv["primary_option_sim_key"] not in (
            "dte0_otm1pct_tp30_sl15", "dte0_otm1pct_hold_eod", "near_15dte_atm_tp30_sl15"
        ):
            raise ValueError(f"Invalid primary_option_sim_key for {sid}: {dlv['primary_option_sim_key']!r}")

        ds = c.get("dev_summary") or {}
        if ds.get("split") != "dev":
            raise SealedTestAccessError(f"Frozen candidate {sid} dev_summary.split != 'dev'")
        if "trigger_sdd_keys" in ds or "trigger_sd_keys" in ds:
            raise ValueError(f"Frozen candidate {sid} dev_summary must omit bulky trigger key lists.")
        # Guard against any sealed month appearing in regime_breakdown
        rb = ((ds.get("stock") or {}).get("best_horizon") or {}).get("regime_breakdown") or {}
        for mkey in rb:
            if isinstance(mkey, str) and len(mkey) == 7 and mkey >= SEALED_TEST_START[:7]:
                raise SealedTestAccessError(f"Sealed month {mkey!r} detected in {sid} regime_breakdown!")


# ---------------------------------------------------------------------------
# Strict DEV Bundle Download, SHA-256 Verification, Audit & Cached Universe
# ---------------------------------------------------------------------------

def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_dev_bundle_audited(
    bundle_dir: Path,
    *,
    expected_sha256: str = EXPECTED_DEV_BUNDLE_SHA256,
    gdrive_remote: str = GDRIVE_DEV_BUNDLE_REMOTE,
) -> tuple[Path, Path, dict[str, Any]]:
    """Fetch (if needed), SHA-256 verify, extract, and zero-sealed audit the DEV bundle."""
    bundle_dir.mkdir(parents=True, exist_ok=True)
    dev_dir = bundle_dir / DEV_DATA_SUBDIR
    dqe_path = bundle_dir / DEV_DQE_FILENAME
    zip_path = bundle_dir / "dev_bundle_v2_20260630.zip"

    if not (dev_dir.is_dir() and dqe_path.is_file()):
        if not zip_path.is_file():
            print(f"[mine_v3] rclone copy {gdrive_remote} -> {bundle_dir}", flush=True)
            subprocess.run(["rclone", "copy", gdrive_remote, str(bundle_dir)], check=True)
        got_sha = _sha256_file(zip_path)
        if got_sha != expected_sha256:
            raise SealedTestAccessError(
                f"DEV bundle SHA-256 mismatch: {got_sha} != {expected_sha256}"
            )
        print(f"[mine_v3] DEV bundle SHA-256 OK ({got_sha[:16]}...), extracting...", flush=True)
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(bundle_dir)

    audit = audit_dev_tree_zero_sealed(dev_dir, dqe_path)
    if audit.get("zero_sealed_verified") is not True:
        raise SealedTestAccessError(f"audit_dev_tree_zero_sealed failed: {audit}")
    return dev_dir, dqe_path, audit


def validate_cached_universe_v3(universe: VerifyUniverseV3) -> None:
    if getattr(universe, "split", None) != "dev":
        raise SealedTestAccessError(f"Cached universe split != 'dev': {getattr(universe, 'split', None)!r}")
    eval_dates = list(getattr(universe, "eval_dates", ()))
    if not eval_dates or min(eval_dates) < DEV_START or max(eval_dates) > DEV_END:
        raise SealedTestAccessError(f"Cached eval_dates out of bounds: {eval_dates[:1]}..{eval_dates[-1:]}")
    if not universe.prepared:
        raise SealedTestAccessError("Cached universe has 0 prepared panels.")
    for prep in universe.prepared:
        p = prep.panel
        if p.date < DEV_START or p.date > DEV_END or p.date >= SEALED_TEST_START:
            raise SealedTestAccessError(f"Cached panel {p.symbol} {p.date} breaches dev cutoff {DEV_END}.")
        for fd in p.future_dates.values():
            if fd >= SEALED_TEST_START:
                raise SealedTestAccessError(f"Cached panel {p.symbol} {p.date} has sealed future_date {fd!r}.")


def _prepare_one_panel_worker(p: DayPanel) -> Any:
    return VerifyUniverseV3._prepare_one(p)


def build_verify_universe_v3_parallel(
    panels: Sequence[DayPanel],
    eval_dates: Sequence[str],
    *,
    split: str = "dev",
    max_horizon_days: int = DEFAULT_MAX_HORIZON_DAYS,
    workers: int = 8,
) -> VerifyUniverseV3:
    """Bit-identical parallel constructor for VerifyUniverseV3 (strictly dev-guarded)."""
    if workers <= 1 or len(panels) < 64 or "fork" not in mp.get_all_start_methods():
        return VerifyUniverseV3(panels, eval_dates, split=split, max_horizon_days=max_horizon_days)

    sorted_dates = sorted(set(eval_dates))
    for d in sorted_dates:
        guard_date_access(d, allow_sealed=False)
        if split == "dev" and (d > DEV_END or d >= SEALED_TEST_START):
            raise SealedTestAccessError(f"Dev eval_date {d!r} breaches DEV_END ({DEV_END}).")

    for p in panels:
        guard_date_access(p.date, allow_sealed=False)
        if split == "dev" and (p.date > DEV_END or p.date >= SEALED_TEST_START):
            raise SealedTestAccessError(
                f"Dev panel {p.symbol} {p.date!r} breaches DEV_END ({DEV_END})."
            )
        for hd in p.future_closes:
            fdate = p.future_dates.get(hd)
            if not isinstance(fdate, str) or len(fdate) != 10 or fdate <= p.date:
                raise SplitLeakageError(
                    f"Panel {p.symbol} {p.date} has invalid/missing future_dates[{hd}]={fdate!r}."
                )
        for _, fdate in p.future_dates.items():
            if not isinstance(fdate, str) or len(fdate) != 10:
                raise SplitLeakageError(f"Panel {p.symbol} {p.date} has invalid future_date {fdate!r}.")
            guard_label_horizon(
                p.date, fdate, max_horizon_days=max_horizon_days,
                split=split, allow_sealed=False,
            )

    ctx = mp.get_context("fork")
    with ctx.Pool(processes=workers) as pool:
        prepared = pool.map(_prepare_one_panel_worker, panels, chunksize=64)

    slot_refs_acc: dict[tuple[str, int], list[tuple[int, int]]] = {}
    pool_0m_acc: dict[tuple[str, int], list[np.ndarray]] = {}
    opt_0m_acc: dict[tuple[str, int], list[np.ndarray]] = {}
    for p_idx, prep in enumerate(prepared):
        p = prep.panel
        has_opt = "hkex_options" in p.available_sources
        for i in range(len(p.closes)):
            if not prep.fillable_0m[i]:
                continue
            slot = int(prep.minute_slots[i])
            if slot < 0:
                continue
            key = (p.date, slot)
            slot_refs_acc.setdefault(key, []).append((p_idx, i))
            pool_0m_acc.setdefault(key, []).append(prep.gross_ret_0m[i])
            if has_opt:
                opt_0m_acc.setdefault(key, []).append(prep.gross_ret_0m[i])

    def _pack_mats(acc: dict[tuple[str, int], list[np.ndarray]]) -> tuple[dict[tuple[str, int], np.ndarray], dict[tuple[str, int], np.ndarray]]:
        mats: dict[tuple[str, int], np.ndarray] = {}
        means: dict[tuple[str, int], np.ndarray] = {}
        for k, rows in acc.items():
            mat = np.vstack(rows).astype(np.float32)
            mats[k] = mat
            with np.errstate(invalid="ignore"):
                means[k] = np.nanmean(mat.astype(np.float64), axis=0).astype(np.float32)
        return mats, means

    uni = VerifyUniverseV3.__new__(VerifyUniverseV3)
    uni.split = split
    uni.eval_dates = sorted_dates
    uni.max_horizon_days = max_horizon_days
    uni.prepared = prepared
    uni.slot_refs = slot_refs_acc
    uni.pool_0m_matrix, uni.pool_0m_mean = _pack_mats(pool_0m_acc)
    uni.opt_pool_0m_matrix, uni.opt_pool_0m_mean = _pack_mats(opt_0m_acc)
    uni._source_slot_cache = {}
    uni._barrier_ref_cache = {}
    return uni


def load_or_build_dev_universe_v3(
    bundle_dir: Path,
    cache_dir: Path,
    *,
    load_workers: int = 8,
    use_cache: bool = True,
) -> tuple[VerifyUniverseV3, dict[str, Any]]:
    dev_dir, _, audit = ensure_dev_bundle_audited(bundle_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    pkl_path = cache_dir / "verify_universe_v3_dev_f64.pkl"
    if use_cache and pkl_path.is_file():
        t0 = time.time()
        with pkl_path.open("rb") as f:
            uni = pickle.load(f)
        validate_cached_universe_v3(uni)
        print(
            f"[mine_v3] Loaded cached VerifyUniverseV3 ({len(uni.prepared)} panels, "
            f"{len(uni.eval_dates)} days) in {time.time() - t0:.1f}s",
            flush=True,
        )
        return uni, audit

    t0 = time.time()
    panels, eval_dates = load_dev_panels(
        dev_dir,
        bundle_dir,
        split="dev",
        require_prebuilt_dev=True,
        feature_dtype="float64",
        workers=load_workers,
    )
    t1 = time.time()
    uni = build_verify_universe_v3_parallel(panels, eval_dates, split="dev", workers=load_workers)
    t2 = time.time()
    print(
        f"[mine_v3] Built VerifyUniverseV3 ({len(uni.prepared)} panels, {len(eval_dates)} days) "
        f"load={t1 - t0:.1f}s build={t2 - t1:.1f}s",
        flush=True,
    )
    if use_cache:
        with pkl_path.open("wb") as f:
            pickle.dump(uni, f, protocol=pickle.HIGHEST_PROTOCOL)
        print(f"[mine_v3] Cached universe -> {pkl_path}", flush=True)
    return uni, audit


# ---------------------------------------------------------------------------
# Wave 1 Pre-Registered White-Box Hypotheses
# Shard A: Seed 1 (1DTE Weekly/Monthly/Quarterly/All) + Seed 3 (Non-1DTE Option Extremes)
# Shard B: Seed 2 (High-Freq Individual Watch) + Seed 4 (Flow/IV-HV) + Seed 5 (Daily x 1m)
# ---------------------------------------------------------------------------

def wave1_shard_a_hypotheses() -> list[SignalSpec]:
    """~42 pre-registered white-box hypotheses: Seed 1 (1DTE OTM) + Seed 3 (Non-1DTE Options)."""
    specs: list[SignalSpec] = []

    # ---- SEED 1A: Weekly-Only 1DTE (opt_is_weekly_only_1dte >= 1) ----
    specs.append(make_spec(
        signal_id="w1_s1w_call_otm5_orb_long",
        name="Weekly 1DTE OTM5 Call Surge + ORB15 Breakout (Intraday Long)",
        description="Weekly-only 1DTE OTM5 call volume spike confirmed by AM ORB15 breakout & above VWAP",
        family="s1_1dte_weekly",
        seed_group="seed1_weekly",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_is_weekly_only_1dte >= 1 and opt_dte1_all_otm5_cv_ratio >= min_cvr "
            "and opt_dte1_all_otm5_call_share >= min_cs and intra_orb15_break >= 1 "
            "and intra_vwap_dev > 0 and intra_rel_hsi >= min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 1.2, "min_cs": 0.65, "min_rel": 0.005, "max_min": 210},
    ))
    specs.append(make_spec(
        signal_id="w1_s1w_call_iv10_m1_long_sc",
        name="Weekly 1DTE IV10 Call Surge + 1m Breakout (Scalp Long)",
        description="Weekly-only 1DTE IV-normalized OTM call burst + 1m 15-bar high break & vol spike",
        family="s1_1dte_weekly",
        seed_group="seed1_weekly",
        horizon_band="scalp",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_is_weekly_only_1dte >= 1 and opt_dte1_all_iv10_cv_ratio >= min_cvr "
            "and opt_dte1_all_iv10_call_share >= min_cs and m1_break_hi_15 >= 1 "
            "and m1_vol_ratio_15 >= min_vr and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 1.2, "min_cs": 0.65, "min_vr": 1.8, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w1_s1w_call_otm5_pm_long",
        name="Weekly 1DTE OTM5 Call + PM AM-High Break (Intraday Long)",
        description="Weekly-only 1DTE OTM5 call activity followed by afternoon breakout above AM high",
        family="s1_1dte_weekly",
        seed_group="seed1_weekly",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_is_weekly_only_1dte >= 1 and opt_dte1_all_otm5_cv_ratio >= min_cvr "
            "and opt_dte1_all_otm5_call_share >= min_cs and intra_am_high_break >= 1 "
            "and intra_pm_vol_accel >= min_pva and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 1.0, "min_cs": 0.60, "min_pva": 1.2, "max_min": 270},
    ))
    specs.append(make_spec(
        signal_id="w1_s1w_put_otm5_orb_short",
        name="Weekly 1DTE OTM5 Put Surge + ORB15 Breakdown (Intraday Short)",
        description="Weekly-only 1DTE OTM5 put surge confirmed by ORB15 breakdown below VWAP & weak vs HSI",
        family="s1_1dte_weekly",
        seed_group="seed1_weekly",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_is_weekly_only_1dte >= 1 and opt_dte1_all_otm5_pv_ratio >= min_pvr "
            "and opt_dte1_all_otm5_put_share >= min_ps and intra_orb15_break <= -1 "
            "and intra_vwap_dev < 0 and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 1.2, "min_ps": 0.65, "min_rel": 0.005, "max_min": 210},
    ))
    specs.append(make_spec(
        signal_id="w1_s1w_put_iv10_m1_short_sc",
        name="Weekly 1DTE IV10 Put Surge + 1m Breakdown (Scalp Short)",
        description="Weekly-only 1DTE IV-normalized OTM put surge + 1m breakdown & vol spike",
        family="s1_1dte_weekly",
        seed_group="seed1_weekly",
        horizon_band="scalp",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_is_weekly_only_1dte >= 1 and opt_dte1_all_iv10_pv_ratio >= min_pvr "
            "and opt_dte1_all_iv10_put_share >= min_ps and m1_break_lo_15 >= 1 "
            "and m1_vol_ratio_15 >= min_vr and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 1.2, "min_ps": 0.65, "min_vr": 1.8, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w1_s1w_call_mania_fade_short",
        name="Weekly 1DTE OTM5 Call Mania + Intraday Fade (Intraday Short)",
        description="Overcrowded weekly 1DTE OTM call buying fails intraday below VWAP & ORB15 low",
        family="s1_1dte_weekly",
        seed_group="seed1_weekly",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_is_weekly_only_1dte >= 1 and opt_dte1_all_otm5_cv_ratio >= min_cvr "
            "and opt_dte1_all_otm5_call_share >= min_cs and intra_vwap_dev <= -min_vdev "
            "and m1_break_lo_15 >= 1 and intra_rel_hsi < 0 and intra_min_of_day >= 30 and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 1.5, "min_cs": 0.70, "min_vdev": 0.004, "max_min": 240},
    ))

    # ---- SEED 1B: Monthly 1DTE (opt_has_1dte_monthly >= 1) ----
    specs.append(make_spec(
        signal_id="w1_s1m_call_otm5_orb_long",
        name="Monthly 1DTE OTM5 Call Surge + ORB15 Breakout (Intraday Long)",
        description="Monthly expiry-1 OTM5 call surge + ORB15 breakout above VWAP & strong vs HSI",
        family="s1_1dte_monthly",
        seed_group="seed1_monthly",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_otm5_cv_ratio >= min_cvr "
            "and opt_dte1_mon_otm5_call_share >= min_cs and intra_orb15_break >= 1 "
            "and intra_vwap_dev > 0 and intra_rel_hsi >= min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 0.8, "min_cs": 0.65, "min_rel": 0.005, "max_min": 210},
    ))
    specs.append(make_spec(
        signal_id="w1_s1m_call_iv10_m1_long",
        name="Monthly 1DTE IV10 Call Burst + 1m Vol Break (Intraday Long)",
        description="Monthly 1DTE IV10 OTM call burst + 1m high breakout with volume & strong rel HSI",
        family="s1_1dte_monthly",
        seed_group="seed1_monthly",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_iv10_cv_ratio >= min_cvr "
            "and opt_dte1_mon_iv10_call_share >= min_cs and m1_break_hi_15 >= 1 "
            "and m1_vol_ratio_15 >= min_vr and intra_vwap_dev > 0 and intra_rel_hsi >= min_rel "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 1.0, "min_cs": 0.65, "min_vr": 1.8, "min_rel": 0.005, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w1_s1m_call_iv10_sc_long",
        name="Monthly 1DTE IV10 Call Burst + 1m Momentum (Scalp Long)",
        description="Monthly 1DTE IV10 call surge + early 1m momentum surge above VWAP",
        family="s1_1dte_monthly",
        seed_group="seed1_monthly",
        horizon_band="scalp",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_iv10_cv_ratio >= min_cvr "
            "and opt_dte1_mon_iv10_call_share >= min_cs and m1_break_hi_15 >= 1 "
            "and m1_rel_hsi_5m >= min_r5 and m1_close_pos >= 0.7 and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 1.0, "min_cs": 0.65, "min_r5": 0.004, "max_min": 210},
    ))
    specs.append(make_spec(
        signal_id="w1_s1m_call_otm10_break_long",
        name="Monthly 1DTE Deep OTM10 Call + Intraday Break (Intraday Long)",
        description="Monthly 1DTE deep OTM10 call surge paired with strong intraday breakout",
        family="s1_1dte_monthly",
        seed_group="seed1_monthly",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_otm10_cv_ratio >= min_cvr "
            "and opt_dte1_mon_otm10_call_share >= min_cs and intra_vwap_dev >= min_vdev "
            "and m5_break_high_6 >= 1 and intra_rel_hsi >= min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 1.0, "min_cs": 0.65, "min_vdev": 0.003, "min_rel": 0.005, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w1_s1m_put_otm5_orb_short",
        name="Monthly 1DTE OTM5 Put Surge + ORB15 Breakdown (Intraday Short)",
        description="Monthly 1DTE OTM5 put surge confirmed by ORB15 breakdown below VWAP & weak vs HSI",
        family="s1_1dte_monthly",
        seed_group="seed1_monthly",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_otm5_pv_ratio >= min_pvr "
            "and opt_dte1_mon_otm5_put_share >= min_ps and intra_orb15_break <= -1 "
            "and intra_vwap_dev < 0 and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 0.8, "min_ps": 0.65, "min_rel": 0.005, "max_min": 210},
    ))
    specs.append(make_spec(
        signal_id="w1_s1m_put_iv10_m1_short",
        name="Monthly 1DTE IV10 Put Surge + 1m Breakdown (Intraday Short)",
        description="Monthly 1DTE IV10 OTM put burst + 1m 15-bar low breakdown & vol surge",
        family="s1_1dte_monthly",
        seed_group="seed1_monthly",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_iv10_pv_ratio >= min_pvr "
            "and opt_dte1_mon_iv10_put_share >= min_ps and m1_break_lo_15 >= 1 "
            "and m1_vol_ratio_15 >= min_vr and intra_vwap_dev < 0 and intra_rel_hsi <= -min_rel "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 1.0, "min_ps": 0.65, "min_vr": 1.8, "min_rel": 0.005, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w1_s1m_put_otm5_pm_short",
        name="Monthly 1DTE OTM5 Put + PM AM-Low Breakdown (Intraday Short)",
        description="Monthly 1DTE OTM5 put buildup followed by afternoon break below AM low",
        family="s1_1dte_monthly",
        seed_group="seed1_monthly",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_otm5_pv_ratio >= min_pvr "
            "and opt_dte1_mon_otm5_put_share >= min_ps and intra_am_high_break <= -1 "
            "and intra_pm_vol_accel >= min_pva and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 0.8, "min_ps": 0.60, "min_pva": 1.2, "max_min": 270},
    ))
    specs.append(make_spec(
        signal_id="w1_s1m_put_panic_reclaim_long",
        name="Monthly 1DTE Put Panic + VWAP Reclaim (Intraday Long)",
        description="Contrarian monthly 1DTE OTM put spike that fails to break down and reclaims VWAP",
        family="s1_1dte_monthly",
        seed_group="seed1_monthly",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_otm5_pv_ratio >= min_pvr "
            "and opt_dte1_mon_otm5_put_share >= min_ps and intra_vwap_reclaim >= 1 "
            "and m1_rel_hsi_5m > 0 and intra_min_of_day >= 20 and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 1.0, "min_ps": 0.65, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w1_s1m_call_mania_fade_short",
        name="Monthly 1DTE Call Mania + Breakdown Fade (Intraday Short)",
        description="Overcrowded monthly 1DTE OTM call surge that loses VWAP and breaks 15m low",
        family="s1_1dte_monthly",
        seed_group="seed1_monthly",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_otm5_cv_ratio >= min_cvr "
            "and opt_dte1_mon_otm5_call_share >= min_cs and intra_vwap_dev <= -min_vdev "
            "and m1_break_lo_15 >= 1 and intra_rel_hsi < 0 and intra_min_of_day >= 20 and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 1.0, "min_cs": 0.70, "min_vdev": 0.004, "max_min": 240},
    ))

    # ---- SEED 1C: Quarterly 1DTE (opt_has_1dte_quarterly >= 1) ----
    specs.append(make_spec(
        signal_id="w1_s1q_call_otm5_long",
        name="Quarterly 1DTE OTM5 Call Surge + Breakout (Intraday Long)",
        description="Quarterly expiry-1 OTM5 call surge confirmed by intraday VWAP & ORB15 breakout",
        family="s1_1dte_quarterly",
        seed_group="seed1_quarterly",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_has_1dte_quarterly >= 1 and opt_dte1_mon_otm5_cv_ratio >= min_cvr "
            "and opt_dte1_mon_otm5_call_share >= min_cs and intra_orb15_break >= 1 "
            "and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 0.6, "min_cs": 0.60, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w1_s1q_put_otm5_short",
        name="Quarterly 1DTE OTM5 Put Surge + Breakdown (Intraday Short)",
        description="Quarterly expiry-1 OTM5 put surge confirmed by intraday breakdown below VWAP",
        family="s1_1dte_quarterly",
        seed_group="seed1_quarterly",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_has_1dte_quarterly >= 1 and opt_dte1_mon_otm5_pv_ratio >= min_pvr "
            "and opt_dte1_mon_otm5_put_share >= min_ps and intra_orb15_break <= -1 "
            "and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 0.6, "min_ps": 0.60, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w1_s1q_otm5_both_dir",
        name="Quarterly 1DTE OTM5 Directional Alignment (Intraday Both)",
        description="Quarterly expiry-1 OTM5 call/put imbalance aligned with intraday ORB15 & VWAP direction",
        family="s1_1dte_quarterly",
        seed_group="seed1_quarterly",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_has_1dte_quarterly >= 1 and opt_dte1_mon_otm5_cv_ratio >= min_vr "
            "and opt_dte1_mon_otm5_call_share >= min_sh and intra_orb15_break >= 1 "
            "and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        short_expr=(
            "opt_has_1dte_quarterly >= 1 and opt_dte1_mon_otm5_pv_ratio >= min_vr "
            "and opt_dte1_mon_otm5_put_share >= min_sh and intra_orb15_break <= -1 "
            "and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_vr": 0.6, "min_sh": 0.60, "max_min": 240},
    ))

    # ---- SEED 1D: All 1DTE Combined (opt_has_1dte_all >= 1) + Post-1DTE Unpinning ----
    specs.append(make_spec(
        signal_id="w1_s1a_call_otm5_conc_long",
        name="All 1DTE Concentrated OTM5 Call + ORB15 Break (Intraday Long)",
        description="All 1DTE high OTM5 share of 1DTE vol + call dominance + ORB15 breakout & rel HSI",
        family="s1_1dte_all",
        seed_group="seed1_all",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_has_1dte_all >= 1 and opt_dte1_all_otm5_cv_ratio >= min_cvr "
            "and opt_dte1_all_otm5_call_share >= min_cs and opt_dte1_all_otm5_share_of_1dte >= min_o5sh "
            "and intra_orb15_break >= 1 and intra_vwap_dev > 0 and intra_rel_hsi >= min_rel "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 1.0, "min_cs": 0.65, "min_o5sh": 0.25, "min_rel": 0.005, "max_min": 210},
    ))
    specs.append(make_spec(
        signal_id="w1_s1a_call_iv10_m1_long",
        name="All 1DTE IV10 Call Burst + 1m Vol Breakout (Intraday Long)",
        description="All 1DTE IV10 OTM call burst + 1m 15-bar high break, 1m vol spike & rel HSI",
        family="s1_1dte_all",
        seed_group="seed1_all",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_has_1dte_all >= 1 and opt_dte1_all_iv10_cv_ratio >= min_cvr "
            "and opt_dte1_all_iv10_call_share >= min_cs and m1_break_hi_15 >= 1 "
            "and m1_vol_ratio_15 >= min_vr and intra_vwap_dev > 0 and intra_rel_hsi >= min_rel "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 1.2, "min_cs": 0.65, "min_vr": 1.8, "min_rel": 0.005, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w1_s1a_call_otm5_sc_long",
        name="All 1DTE OTM5 Call Surge + 1m Momentum (Scalp Long)",
        description="All 1DTE OTM5 call surge + strong 1m close breakout & 5m rel HSI outperformance",
        family="s1_1dte_all",
        seed_group="seed1_all",
        horizon_band="scalp",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_has_1dte_all >= 1 and opt_dte1_all_otm5_cv_ratio >= min_cvr "
            "and opt_dte1_all_otm5_call_share >= min_cs and m1_break_hi_15 >= 1 "
            "and m1_rel_hsi_5m >= min_r5 and m1_close_pos >= 0.7 and intra_vwap_dev > 0 "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 1.2, "min_cs": 0.65, "min_r5": 0.004, "max_min": 210},
    ))
    specs.append(make_spec(
        signal_id="w1_s1a_call_otm5_pm_long",
        name="All 1DTE OTM5 Call + PM Breakout (Intraday Long)",
        description="All 1DTE OTM5 call surge followed by PM AM-high break and volume acceleration",
        family="s1_1dte_all",
        seed_group="seed1_all",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_has_1dte_all >= 1 and opt_dte1_all_otm5_cv_ratio >= min_cvr "
            "and opt_dte1_all_otm5_call_share >= min_cs and intra_am_high_break >= 1 "
            "and intra_pm_vol_accel >= min_pva and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 1.0, "min_cs": 0.60, "min_pva": 1.3, "max_min": 270},
    ))
    specs.append(make_spec(
        signal_id="w1_s1a_put_otm5_conc_short",
        name="All 1DTE Concentrated OTM5 Put + ORB15 Breakdown (Intraday Short)",
        description="All 1DTE concentrated OTM5 put volume + ORB15 breakdown below VWAP & weak vs HSI",
        family="s1_1dte_all",
        seed_group="seed1_all",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_has_1dte_all >= 1 and opt_dte1_all_otm5_pv_ratio >= min_pvr "
            "and opt_dte1_all_otm5_put_share >= min_ps and opt_dte1_all_otm5_share_of_1dte >= min_o5sh "
            "and intra_orb15_break <= -1 and intra_vwap_dev < 0 and intra_rel_hsi <= -min_rel "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 1.0, "min_ps": 0.65, "min_o5sh": 0.25, "min_rel": 0.005, "max_min": 210},
    ))
    specs.append(make_spec(
        signal_id="w1_s1a_put_iv10_m1_short",
        name="All 1DTE IV10 Put Burst + 1m Vol Breakdown (Intraday Short)",
        description="All 1DTE IV10 OTM put surge + 1m breakdown & vol spike below VWAP",
        family="s1_1dte_all",
        seed_group="seed1_all",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_has_1dte_all >= 1 and opt_dte1_all_iv10_pv_ratio >= min_pvr "
            "and opt_dte1_all_iv10_put_share >= min_ps and m1_break_lo_15 >= 1 "
            "and m1_vol_ratio_15 >= min_vr and intra_vwap_dev < 0 and intra_rel_hsi <= -min_rel "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 1.2, "min_ps": 0.65, "min_vr": 1.8, "min_rel": 0.005, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w1_s1a_put_otm5_sc_short",
        name="All 1DTE OTM5 Put Surge + 1m Breakdown (Scalp Short)",
        description="All 1DTE OTM5 put surge + sharp 1m breakdown & negative 5m rel HSI",
        family="s1_1dte_all",
        seed_group="seed1_all",
        horizon_band="scalp",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_has_1dte_all >= 1 and opt_dte1_all_otm5_pv_ratio >= min_pvr "
            "and opt_dte1_all_otm5_put_share >= min_ps and m1_break_lo_15 >= 1 "
            "and m1_rel_hsi_5m <= -min_r5 and m1_close_pos <= 0.3 and intra_vwap_dev < 0 "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 1.2, "min_ps": 0.65, "min_r5": 0.004, "max_min": 210},
    ))
    specs.append(make_spec(
        signal_id="w1_s1a_post_mon_unpin_long",
        name="Post-Monthly-1DTE Unpinning + ORB15 Breakout (Intraday Long)",
        description="Day after monthly expiry-1 gamma pin release with strong AM ORB15 breakout",
        family="s1_1dte_monthly",
        seed_group="seed1_monthly",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_was_1dte_mon_prev1 >= 1 and intra_orb15_break >= 1 "
            "and intra_vwap_dev >= min_vdev and intra_rel_hsi >= min_rel "
            "and m1_vol_ratio_15 >= min_vr and intra_min_of_day <= max_min"
        ),
        params={"min_vdev": 0.004, "min_rel": 0.008, "min_vr": 1.8, "max_min": 180},
    ))
    specs.append(make_spec(
        signal_id="w1_s1a_post_mon_unpin_short",
        name="Post-Monthly-1DTE Unpinning + ORB15 Breakdown (Intraday Short)",
        description="Day after monthly expiry-1 gamma pin release breaking down below ORB15 & VWAP",
        family="s1_1dte_monthly",
        seed_group="seed1_monthly",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_was_1dte_mon_prev1 >= 1 and intra_orb15_break <= -1 "
            "and intra_vwap_dev <= -min_vdev and intra_rel_hsi <= -min_rel "
            "and m1_vol_ratio_15 >= min_vr and intra_min_of_day <= max_min"
        ),
        params={"min_vdev": 0.004, "min_rel": 0.008, "min_vr": 1.8, "max_min": 180},
    ))

    # ---- SEED 3: Non-1DTE Extreme Option Sentiment / Deep OTM / OI x Minute Bars ----
    specs.append(make_spec(
        signal_id="w1_s3_fresh_otm5_call_orb_long",
        name="Fresh OTM5 Call Open + ORB15 Breakout (Intraday Long)",
        description="Fresh OTM5 call OI build & volume surge confirmed by AM ORB15 breakout",
        family="s3_opt_oi_momentum",
        seed_group="seed3_options",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_otm5_cv_ratio >= min_cvr and opt_otm5_fresh_open_call >= min_fo "
            "and opt_otm5_call_share >= min_cs and intra_orb15_break >= 1 "
            "and intra_vwap_dev > 0 and intra_rel_hsi >= min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 2.5, "min_fo": 0.35, "min_cs": 0.70, "min_rel": 0.006, "max_min": 210},
    ))
    specs.append(make_spec(
        signal_id="w1_s3_fresh_otm5_put_orb_short",
        name="Fresh OTM5 Put Open + ORB15 Breakdown (Intraday Short)",
        description="Fresh OTM5 put OI build & volume surge confirmed by AM ORB15 breakdown",
        family="s3_opt_oi_momentum",
        seed_group="seed3_options",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_otm5_pv_ratio >= min_pvr and opt_otm5_fresh_open_put >= min_fo "
            "and opt_otm5_put_share >= min_ps and intra_orb15_break <= -1 "
            "and intra_vwap_dev < 0 and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 2.5, "min_fo": 0.35, "min_ps": 0.70, "min_rel": 0.006, "max_min": 210},
    ))
    specs.append(make_spec(
        signal_id="w1_s3_deep_iv15_call_m1_long",
        name="Deep IV15 OTM Call Surge + 1m Breakout (Intraday Long)",
        description="Extreme T-1 IV15 OTM call surge + 1m high breakout with volume & strong rel HSI",
        family="s3_opt_deep_otm",
        seed_group="seed3_options",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_iv_otm15_cv_ratio >= min_cvr and opt_iv_otm15_call_share >= min_cs "
            "and m1_break_hi_15 >= 1 and m1_vol_ratio_15 >= min_vr and intra_vwap_dev > 0 "
            "and intra_rel_hsi >= min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 3.0, "min_cs": 0.75, "min_vr": 2.0, "min_rel": 0.008, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w1_s3_deep_iv15_put_m1_short",
        name="Deep IV15 OTM Put Surge + 1m Breakdown (Intraday Short)",
        description="Extreme T-1 IV15 OTM put surge + 1m low breakdown with volume & weak vs HSI",
        family="s3_opt_deep_otm",
        seed_group="seed3_options",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_iv_otm15_pv_ratio >= min_pvr and opt_iv_otm15_put_share >= min_ps "
            "and m1_break_lo_15 >= 1 and m1_vol_ratio_15 >= min_vr and intra_vwap_dev < 0 "
            "and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 3.0, "min_ps": 0.75, "min_vr": 2.0, "min_rel": 0.008, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w1_s3_deep_otm10_call_fade_short",
        name="Deep OTM10 Call Speculation + AM Rejection (Intraday Short)",
        description="Heavy deep-OTM call mania that fails morning open and breaks below VWAP & ORB15 low",
        family="s3_opt_contrarian",
        seed_group="seed3_options",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_otm10_cv_ratio >= min_cvr and opt_otm10_call_share >= min_cs "
            "and opt_deep_otm_share >= min_dsh and intra_orb15_break <= -1 "
            "and intra_vwap_dev <= -min_vdev and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 2.5, "min_cs": 0.75, "min_dsh": 0.25, "min_vdev": 0.004, "min_rel": 0.005, "max_min": 180},
    ))
    specs.append(make_spec(
        signal_id="w1_s3_panic_put_sweep_long",
        name="Panic OTM10 Put Surge + 1m Sweep-Low Bounce (Intraday Long)",
        description="Extreme OTM10 put volume that traps bears via 1m sweep-low reclaim above VWAP",
        family="s3_opt_contrarian",
        seed_group="seed3_options",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_otm10_pv_ratio >= min_pvr and opt_otm10_put_share >= min_ps "
            "and m1_sweep_lo_15 >= 1 and m1_close_pos >= 0.65 and m1_rel_hsi_5m > 0 "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 2.5, "min_ps": 0.70, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w1_s3_panic_put_vwap_reclaim_long",
        name="Panic Put Mania + VWAP Reclaim (Intraday Long)",
        description="Heavy T-1 put share & OTM5 put volume reversing intraday via VWAP reclaim",
        family="s3_opt_contrarian",
        seed_group="seed3_options",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_otm5_pv_ratio >= min_pvr and opt_put_share >= min_ps "
            "and intra_vwap_reclaim >= 1 and intra_rel_hsi >= min_rel "
            "and m1_vol_ratio_15 >= min_vr and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 2.2, "min_ps": 0.65, "min_rel": 0.004, "min_vr": 1.5, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w1_s3_oi_call_build_vwap_long",
        name="Call OI Build + OTM5 Diff + VWAP Breakout (Intraday Long)",
        description="Positive T-1 call OI expansion & OTM5 net call OI build confirmed by VWAP & 5m break",
        family="s3_opt_oi_momentum",
        seed_group="seed3_options",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_oi_call_chg_ratio >= min_oic and opt_otm5_oi_chg_diff >= min_diff "
            "and opt_tot_vol_ratio >= min_tvr and intra_orb15_break >= 1 "
            "and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_oic": 0.06, "min_diff": 0.35, "min_tvr": 1.5, "max_min": 210},
    ))
    specs.append(make_spec(
        signal_id="w1_s3_oi_put_build_vwap_short",
        name="Put OI Build + OTM5 Diff + Breakdown (Intraday Short)",
        description="Positive T-1 put OI expansion & OTM5 net put OI build confirmed by ORB15 breakdown",
        family="s3_opt_oi_momentum",
        seed_group="seed3_options",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_oi_put_chg_ratio >= min_oip and opt_otm5_oi_chg_diff <= -min_diff "
            "and opt_tot_vol_ratio >= min_tvr and intra_orb15_break <= -1 "
            "and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_oip": 0.06, "min_diff": 0.35, "min_tvr": 1.5, "max_min": 210},
    ))
    specs.append(make_spec(
        signal_id="w1_s3_vol_oi_turn_call_sc",
        name="High Call Vol/OI Turnover + 1m Breakout (Scalp Long)",
        description="Surging T-1 call volume-to-OI ratio & call share jump + 1m breakout",
        family="s3_opt_oi_momentum",
        seed_group="seed3_options",
        horizon_band="scalp",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_cv_oi_ratio >= min_voi and opt_call_share_chg_1d >= min_chg "
            "and m1_break_hi_15 >= 1 and m1_vol_ratio_15 >= min_vr and m1_rel_hsi_5m > 0 "
            "and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_voi": 0.25, "min_chg": 0.12, "min_vr": 1.8, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w1_s3_vol_oi_turn_put_sc",
        name="High Put Vol/OI Turnover + 1m Breakdown (Scalp Short)",
        description="Surging T-1 put volume-to-OI ratio & call share drop + 1m breakdown",
        family="s3_opt_oi_momentum",
        seed_group="seed3_options",
        horizon_band="scalp",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_pv_oi_ratio >= min_voi and opt_call_share_chg_1d <= -min_chg "
            "and m1_break_lo_15 >= 1 and m1_vol_ratio_15 >= min_vr and m1_rel_hsi_5m < 0 "
            "and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_voi": 0.25, "min_chg": 0.12, "min_vr": 1.8, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w1_s3_skew_panic_bounce_long",
        name="Negative IV Skew Z-Extreme + Intraday Bounce (Intraday Long)",
        description="Extreme put-heavy IV skew z-score reversing intraday above VWAP with rel strength",
        family="s3_opt_contrarian",
        seed_group="seed3_options",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_iv_skew_z <= -min_z and opt_tot_vol_ratio >= min_tvr "
            "and intra_vwap_reclaim >= 1 and intra_rel_hsi >= min_rel "
            "and intra_min_of_day >= 20 and intra_min_of_day <= max_min"
        ),
        params={"min_z": 1.5, "min_tvr": 1.3, "min_rel": 0.005, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w1_s3_skew_euphoria_fade_short",
        name="Positive IV Skew Z-Extreme + Intraday Fade (Intraday Short)",
        description="Extreme call-skew euphoria failing intraday below VWAP & breaking 15m low",
        family="s3_opt_contrarian",
        seed_group="seed3_options",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_iv_skew_z >= min_z and opt_call_share >= min_cs "
            "and intra_vwap_dev <= -min_vdev and m1_break_lo_15 >= 1 "
            "and intra_rel_hsi < 0 and intra_min_of_day >= 30 and intra_min_of_day <= max_min"
        ),
        params={"min_z": 1.5, "min_cs": 0.65, "min_vdev": 0.004, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w1_s3_3d_iv10_call_pm_long",
        name="3-Day IV10 Call Accumulation + PM Breakout (Intraday Long)",
        description="Sustained 3-day IV10 call volume accumulation breaking AM high in PM session",
        family="s3_opt_deep_otm",
        seed_group="seed3_options",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_iv10_cv_3d_ratio >= min_r3 and opt_iv_otm10_call_share >= min_cs "
            "and intra_am_high_break >= 1 and intra_pm_vol_accel >= min_pva "
            "and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_r3": 2.0, "min_cs": 0.68, "min_pva": 1.3, "max_min": 270},
    ))
    specs.append(make_spec(
        signal_id="w1_s3_3d_iv10_put_pm_short",
        name="3-Day IV10 Put Accumulation + PM Breakdown (Intraday Short)",
        description="Sustained 3-day IV10 put volume accumulation breaking AM low in PM session",
        family="s3_opt_deep_otm",
        seed_group="seed3_options",
        horizon_band="intraday",
        wave=1,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_iv10_pv_3d_ratio >= min_r3 and opt_iv_otm10_put_share >= min_ps "
            "and intra_am_high_break <= -1 and intra_pm_vol_accel >= min_pva "
            "and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_r3": 2.0, "min_ps": 0.68, "min_pva": 1.3, "max_min": 270},
    ))

    return specs


def wave1_shard_b_hypotheses() -> list[SignalSpec]:
    """~42 pre-registered white-box hypotheses: Seed 2 (High-Freq Watch) + Seed 4 (Flow/Vol) + Seed 5 (Daily x 1m)."""
    specs: list[SignalSpec] = []

    # ---- SEED 2: High-Frequency Individual Stock Watch (watch_high_freq & intraday_stock) ----
    specs.append(make_spec(
        signal_id="w1_s2_m1_sweep_lo_vwap_long",
        name="1m Liquidity Sweep-Low Bounce Above VWAP (Watch Long)",
        description="Liquid stock 1m sweep below 15m low & strong close reclaim with volume & VWAP support",
        family="s2_watch_sweep",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=1,
        sources=("intraday_bars",),
        long_expr=(
            "m1_turnover_hkd >= min_turn and m1_sweep_lo_15 >= 1 and m1_close_pos >= min_cp "
            "and m1_vol_ratio_15 >= min_vr and intra_vwap_dev >= -0.003 and m1_rel_hsi_5m > 0 "
            "and intra_min_of_day >= 20 and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 800000, "min_cp": 0.70, "min_vr": 1.6, "max_min": 260},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_m1_sweep_hi_fade_short",
        name="1m Liquidity Sweep-High Rejection (Watch Short)",
        description="Liquid stock 1m sweep above 15m high failing back below with volume & weak close",
        family="s2_watch_sweep",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=1,
        sources=("intraday_bars",),
        short_expr=(
            "m1_turnover_hkd >= min_turn and m1_sweep_hi_15 >= 1 and m1_close_pos <= max_cp "
            "and m1_vol_ratio_15 >= min_vr and intra_vwap_dev <= 0.003 and m1_rel_hsi_5m < 0 "
            "and intra_min_of_day >= 20 and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 800000, "max_cp": 0.30, "min_vr": 1.6, "max_min": 260},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_m1_sweep_lo_sc_long",
        name="1m Liquidity Sweep-Low Bounce (Scalp Long)",
        description="Fast 1m stop-hunt sweep low with strong bullish bar & volume spike",
        family="s2_watch_sweep",
        seed_group="seed2_watch",
        horizon_band="scalp",
        wave=1,
        sources=("intraday_bars",),
        long_expr=(
            "m1_turnover_hkd >= min_turn and m1_sweep_lo_15 >= 1 and m1_body_ratio >= min_body "
            "and m1_vol_ratio_15 >= min_vr and intra_min_of_day >= 20 and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 1000000, "min_body": 0.45, "min_vr": 1.8, "max_min": 270},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_m1_sweep_hi_sc_short",
        name="1m Liquidity Sweep-High Rejection (Scalp Short)",
        description="Fast 1m stop-hunt sweep high with bearish reversal bar & volume spike",
        family="s2_watch_sweep",
        seed_group="seed2_watch",
        horizon_band="scalp",
        wave=1,
        sources=("intraday_bars",),
        short_expr=(
            "m1_turnover_hkd >= min_turn and m1_sweep_hi_15 >= 1 and m1_body_ratio <= -min_body "
            "and m1_vol_ratio_15 >= min_vr and intra_min_of_day >= 20 and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 1000000, "min_body": 0.45, "min_vr": 1.8, "max_min": 270},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_m5_sweep_lo_long",
        name="5m Sweep-Low Hammer + Vol Spike (Watch Long)",
        description="Closed 5m liquidity sweep below 6-bar low reclaiming with lower wick & volume",
        family="s2_watch_sweep",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=1,
        sources=("intraday_bars",),
        long_expr=(
            "m1_turnover_hkd >= min_turn and m5_closed >= 1 and m5_sweep_low_6 >= 1 "
            "and m5_close_pos >= min_cp and m5_vol_ratio >= min_vr and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 600000, "min_cp": 0.65, "min_vr": 1.4, "max_min": 260},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_m5_sweep_hi_short",
        name="5m Sweep-High Shooting Star + Vol Spike (Watch Short)",
        description="Closed 5m sweep above 6-bar high closing weak with volume spike",
        family="s2_watch_sweep",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=1,
        sources=("intraday_bars",),
        short_expr=(
            "m1_turnover_hkd >= min_turn and m5_closed >= 1 and m5_sweep_high_6 >= 1 "
            "and m5_close_pos <= max_cp and m5_vol_ratio >= min_vr and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 600000, "max_cp": 0.35, "min_vr": 1.4, "max_min": 260},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_vwap_reclaim_long",
        name="Liquid VWAP Reclaim + Rel HSI Surge (Watch Long)",
        description="Intraday reclaim above VWAP with 1m vol spike & relative strength vs HSI",
        family="s2_watch_vwap",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=1,
        sources=("intraday_bars",),
        long_expr=(
            "m1_turnover_hkd >= min_turn and intra_vwap_reclaim >= 1 and m1_vol_ratio_15 >= min_vr "
            "and m1_rel_hsi_5m >= min_r5 and m1_close_pos >= 0.65 and intra_min_of_day >= 20 "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 800000, "min_vr": 1.6, "min_r5": 0.003, "max_min": 250},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_vwap_reject_short",
        name="Liquid VWAP Breakdown + Rel HSI Weakness (Watch Short)",
        description="Intraday rejection below VWAP with 1m vol spike & relative weakness vs HSI",
        family="s2_watch_vwap",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=1,
        sources=("intraday_bars",),
        short_expr=(
            "m1_turnover_hkd >= min_turn and intra_vwap_reclaim <= -1 and m1_vol_ratio_15 >= min_vr "
            "and m1_rel_hsi_5m <= -min_r5 and m1_close_pos <= 0.35 and intra_min_of_day >= 20 "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 800000, "min_vr": 1.6, "min_r5": 0.003, "max_min": 250},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_orb15_break_long",
        name="Liquid ORB15 Breakout + 1m Vol & Rel HSI (Watch Long)",
        description="Opening 15m range breakout above VWAP with 1m volume surge & HSI outperformance",
        family="s2_watch_orb",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=1,
        sources=("intraday_bars",),
        long_expr=(
            "m1_turnover_hkd >= min_turn and intra_orb15_break >= 1 and intra_vwap_dev >= min_vdev "
            "and m1_vol_ratio_15 >= min_vr and intra_rel_hsi >= min_rel and m1_close_pos >= 0.65 "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 1000000, "min_vdev": 0.003, "min_vr": 1.8, "min_rel": 0.006, "max_min": 120},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_orb15_break_short",
        name="Liquid ORB15 Breakdown + 1m Vol & Rel HSI (Watch Short)",
        description="Opening 15m range breakdown below VWAP with 1m volume surge & HSI underperformance",
        family="s2_watch_orb",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=1,
        sources=("intraday_bars",),
        short_expr=(
            "m1_turnover_hkd >= min_turn and intra_orb15_break <= -1 and intra_vwap_dev <= -min_vdev "
            "and m1_vol_ratio_15 >= min_vr and intra_rel_hsi <= -min_rel and m1_close_pos <= 0.35 "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 1000000, "min_vdev": 0.003, "min_vr": 1.8, "min_rel": 0.006, "max_min": 120},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_pm_amhi_break_long",
        name="PM AM-High Breakout + PM Vol Accel (Watch Long)",
        description="Liquid stock breaks morning high in PM with surging PM volume & strong vs HSI",
        family="s2_watch_pm",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=1,
        sources=("intraday_bars",),
        long_expr=(
            "m1_turnover_hkd >= min_turn and intra_am_high_break >= 1 and intra_pm_vol_accel >= min_pva "
            "and intra_vwap_dev > 0 and intra_rel_hsi >= min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 800000, "min_pva": 1.5, "min_rel": 0.006, "max_min": 270},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_pm_amlo_break_short",
        name="PM AM-Low Breakdown + PM Vol Accel (Watch Short)",
        description="Liquid stock breaks morning low in PM with surging PM volume & weak vs HSI",
        family="s2_watch_pm",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=1,
        sources=("intraday_bars",),
        short_expr=(
            "m1_turnover_hkd >= min_turn and intra_am_high_break <= -1 and intra_pm_vol_accel >= min_pva "
            "and intra_vwap_dev < 0 and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 800000, "min_pva": 1.5, "min_rel": 0.006, "max_min": 270},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_m1_break_hi_trend_long",
        name="1m High Breakout + Vol30 Spike in 5m Uptrend (Watch Long)",
        description="1m 15-bar high breakout on 2.5x 30m median vol with aligned 5m uptrend & rel HSI",
        family="s2_watch_m1_mom",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=1,
        sources=("intraday_bars",),
        long_expr=(
            "m1_turnover_hkd >= min_turn and m1_break_hi_15 >= 1 and m1_vol_ratio_30 >= min_vr "
            "and m1_body_ratio >= min_body and m5_trend >= 1 and m1_rel_hsi_5m >= min_r5 "
            "and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 1000000, "min_vr": 2.5, "min_body": 0.50, "min_r5": 0.004, "max_min": 250},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_m1_break_lo_trend_short",
        name="1m Low Breakdown + Vol30 Spike in 5m Downtrend (Watch Short)",
        description="1m 15-bar low breakdown on 2.5x 30m median vol with aligned 5m downtrend & weak rel HSI",
        family="s2_watch_m1_mom",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=1,
        sources=("intraday_bars",),
        short_expr=(
            "m1_turnover_hkd >= min_turn and m1_break_lo_15 >= 1 and m1_vol_ratio_30 >= min_vr "
            "and m1_body_ratio <= -min_body and m5_trend <= -1 and m1_rel_hsi_5m <= -min_r5 "
            "and intra_vwap_dev < 0 and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 1000000, "min_vr": 2.5, "min_body": 0.50, "min_r5": 0.004, "max_min": 250},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_cov_5over15_long",
        name="Small-Over-Big TF Bull Reversal 5m>15m (Watch Long)",
        description="Closed 5m bar overrides bearish 15m high with VWAP support & positive rel HSI",
        family="s2_watch_tf_cov",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=1,
        sources=("intraday_bars",),
        long_expr=(
            "m1_turnover_hkd >= min_turn and m5_closed >= 1 and cov_5m_over_15m >= 1 "
            "and m5_vol_ratio >= min_vr and intra_vwap_dev > 0 and intra_rel_hsi >= min_rel "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 600000, "min_vr": 1.3, "min_rel": 0.003, "max_min": 250},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_cov_5over15_short",
        name="Small-Over-Big TF Bear Reversal 5m<15m (Watch Short)",
        description="Closed 5m bar overrides bullish 15m low below VWAP & weak vs HSI",
        family="s2_watch_tf_cov",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=1,
        sources=("intraday_bars",),
        short_expr=(
            "m1_turnover_hkd >= min_turn and m5_closed >= 1 and cov_5m_over_15m <= -1 "
            "and m5_vol_ratio >= min_vr and intra_vwap_dev < 0 and intra_rel_hsi <= -min_rel "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 600000, "min_vr": 1.3, "min_rel": 0.003, "max_min": 250},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_spike_fade_short",
        name="Overextended Intraday Spike + Sweep-High Fade (Watch Short)",
        description="Sharp intraday runup stretched above VWAP failing via 1m sweep high & weak close",
        family="s2_watch_meanrev",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=1,
        sources=("intraday_bars",),
        short_expr=(
            "m1_turnover_hkd >= min_turn and intra_ret_open >= min_ro and intra_vwap_dev >= min_vdev "
            "and m1_sweep_hi_15 >= 1 and m1_close_pos <= max_cp and m1_vol_ratio_15 >= min_vr "
            "and intra_min_of_day >= 20 and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 800000, "min_ro": 0.025, "min_vdev": 0.012, "max_cp": 0.35, "min_vr": 1.5, "max_min": 260},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_flush_bounce_long",
        name="Intraday Panic Flush + Sweep-Low Rebound (Watch Long)",
        description="Sharp intraday selloff stretched below VWAP reversing on 1m sweep low & strong bar",
        family="s2_watch_meanrev",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=1,
        sources=("intraday_bars",),
        long_expr=(
            "m1_turnover_hkd >= min_turn and intra_ret_open <= -min_ro and intra_vwap_dev <= -min_vdev "
            "and m1_sweep_lo_15 >= 1 and m1_close_pos >= min_cp and m1_vol_ratio_15 >= min_vr "
            "and intra_min_of_day >= 20 and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 800000, "min_ro": 0.025, "min_vdev": 0.012, "min_cp": 0.65, "min_vr": 1.5, "max_min": 260},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_spike_fade_sc_short",
        name="Overextended Spike Exhaustion Fade (Scalp Short)",
        description="Fast scalp short on overextended intraday rally showing 1m upper rejection & vol spike",
        family="s2_watch_meanrev",
        seed_group="seed2_watch",
        horizon_band="scalp",
        wave=1,
        sources=("intraday_bars",),
        short_expr=(
            "m1_turnover_hkd >= min_turn and intra_vwap_dev >= min_vdev and m1_ret_5 >= min_r5 "
            "and m1_body_ratio <= -min_body and m1_vol_ratio_15 >= min_vr "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 1000000, "min_vdev": 0.015, "min_r5": 0.010, "min_body": 0.45, "min_vr": 1.8, "max_min": 270},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_flush_bounce_sc_long",
        name="Intraday Panic Flush Rebound (Scalp Long)",
        description="Fast scalp long on sharp 5m flush stretched below VWAP with bullish 1m reversal",
        family="s2_watch_meanrev",
        seed_group="seed2_watch",
        horizon_band="scalp",
        wave=1,
        sources=("intraday_bars",),
        long_expr=(
            "m1_turnover_hkd >= min_turn and intra_vwap_dev <= -min_vdev and m1_ret_5 <= -min_r5 "
            "and m1_body_ratio >= min_body and m1_vol_ratio_15 >= min_vr "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 1000000, "min_vdev": 0.015, "min_r5": 0.010, "min_body": 0.45, "min_vr": 1.8, "max_min": 270},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_uptrend_dip_buy_long",
        name="15m Uptrend Pullback + 1m Reclaim (Watch Long)",
        description="Pullback inside 15m uptrend above VWAP catching 1m bullish reversal bar",
        family="s2_watch_pullback",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=1,
        sources=("intraday_bars",),
        long_expr=(
            "m1_turnover_hkd >= min_turn and m15_trend >= 1 and intra_vwap_dev > 0 "
            "and intra_vwap_dev <= max_vdev and m1_ret_3 <= -min_dip and m1_close_pos >= min_cp "
            "and m1_vol_ratio_15 >= min_vr and intra_min_of_day >= 30 and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 800000, "max_vdev": 0.010, "min_dip": 0.004, "min_cp": 0.70, "min_vr": 1.4, "max_min": 260},
    ))
    specs.append(make_spec(
        signal_id="w1_s2_downtrend_pop_short",
        name="15m Downtrend Bounce + 1m Rejection (Watch Short)",
        description="Counter-trend bounce inside 15m downtrend below VWAP failing on weak 1m close",
        family="s2_watch_pullback",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=1,
        sources=("intraday_bars",),
        short_expr=(
            "m1_turnover_hkd >= min_turn and m15_trend <= -1 and intra_vwap_dev < 0 "
            "and intra_vwap_dev >= -max_vdev and m1_ret_3 >= min_pop and m1_close_pos <= max_cp "
            "and m1_vol_ratio_15 >= min_vr and intra_min_of_day >= 30 and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 800000, "max_vdev": 0.010, "min_pop": 0.004, "max_cp": 0.30, "min_vr": 1.4, "max_min": 260},
    ))

    # ---- SEED 4: Capital Flow / IV-HV Premium x Intraday Triggers ----
    specs.append(make_spec(
        signal_id="w1_s4_flow_main_orb_long",
        name="Main Capital Inflow + ORB15 Breakout (Intraday Long)",
        description="Strong T-1 main capital inflow & z-score confirmed by AM ORB15 breakout above VWAP",
        family="s4_flow_intraday",
        seed_group="seed4_flow_vol",
        horizon_band="intraday",
        wave=1,
        sources=("opend_flow", "intraday_bars"),
        long_expr=(
            "flow_main_z15 >= min_z and flow_main_ratio >= min_mr and intra_orb15_break >= 1 "
            "and intra_vwap_dev > 0 and intra_rel_hsi >= min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_z": 1.2, "min_mr": 0.04, "min_rel": 0.005, "max_min": 180},
    ))
    specs.append(make_spec(
        signal_id="w1_s4_flow_main_orb_short",
        name="Main Capital Outflow + ORB15 Breakdown (Intraday Short)",
        description="Heavy T-1 main capital outflow & negative z-score confirmed by ORB15 breakdown",
        family="s4_flow_intraday",
        seed_group="seed4_flow_vol",
        horizon_band="intraday",
        wave=1,
        sources=("opend_flow", "intraday_bars"),
        short_expr=(
            "flow_main_z15 <= -min_z and flow_main_ratio <= -min_mr and intra_orb15_break <= -1 "
            "and intra_vwap_dev < 0 and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_z": 1.2, "min_mr": 0.04, "min_rel": 0.005, "max_min": 180},
    ))
    specs.append(make_spec(
        signal_id="w1_s4_flow_div_vwap_long",
        name="Main-vs-Retail Inflow Divergence + VWAP Reclaim (Intraday Long)",
        description="Institutions buying while retail sells (T-1) confirmed by intraday VWAP reclaim",
        family="s4_flow_intraday",
        seed_group="seed4_flow_vol",
        horizon_band="intraday",
        wave=1,
        sources=("opend_flow", "intraday_bars"),
        long_expr=(
            "flow_divergence >= min_div and flow_super_3d_ratio >= min_sr3 "
            "and intra_vwap_reclaim >= 1 and m1_vol_ratio_15 >= min_vr "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_div": 0.06, "min_sr3": 0.02, "min_vr": 1.5, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w1_s4_flow_div_fade_short",
        name="Main-Outflow Retail-Chase + Sweep-High Fade (Intraday Short)",
        description="Institutions distributing into retail buying (T-1) failing on intraday breakdown",
        family="s4_flow_intraday",
        seed_group="seed4_flow_vol",
        horizon_band="intraday",
        wave=1,
        sources=("opend_flow", "intraday_bars"),
        short_expr=(
            "flow_divergence <= -min_div and flow_main_3d_ratio <= -min_mr3 "
            "and intra_vwap_dev <= -min_vdev and m1_break_lo_15 >= 1 "
            "and intra_min_of_day >= 20 and intra_min_of_day <= max_min"
        ),
        params={"min_div": 0.06, "min_mr3": 0.02, "min_vdev": 0.004, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w1_s4_flow_exhaust_fade_short",
        name="Extreme Retail Inflow Climax + Intraday Fade (Intraday Short)",
        description="Crowded retail inflow spike (T-1) losing VWAP and breaking down intraday",
        family="s4_flow_intraday",
        seed_group="seed4_flow_vol",
        horizon_band="intraday",
        wave=1,
        sources=("opend_flow", "intraday_bars"),
        short_expr=(
            "flow_retail_ratio >= min_rr and flow_main_ratio < 0 and intra_orb15_break <= -1 "
            "and intra_vwap_dev < 0 and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_rr": 0.04, "min_rel": 0.005, "max_min": 210},
    ))
    specs.append(make_spec(
        signal_id="w1_s4_vol_cheap_iv_break_long",
        name="Cheap IV-vs-HV Discount + ORB15 Breakout (Intraday Long)",
        description="Underpriced IV relative to HV (T-1) expanding on morning ORB15 & 1m vol breakout",
        family="s4_vol_intraday",
        seed_group="seed4_flow_vol",
        horizon_band="intraday",
        wave=1,
        sources=("opend_vol", "intraday_bars"),
        long_expr=(
            "vol_iv_hv_ratio <= max_ratio and vol_iv_rank_20d <= max_rk and intra_orb15_break >= 1 "
            "and intra_vwap_dev >= min_vdev and m1_vol_ratio_15 >= min_vr and intra_rel_hsi >= min_rel "
            "and intra_min_of_day <= max_min"
        ),
        params={"max_ratio": 0.90, "max_rk": 0.35, "min_vdev": 0.004, "min_vr": 1.8, "min_rel": 0.006, "max_min": 180},
    ))
    specs.append(make_spec(
        signal_id="w1_s4_vol_cheap_iv_break_short",
        name="Cheap IV-vs-HV Discount + ORB15 Breakdown (Intraday Short)",
        description="Underpriced IV relative to HV (T-1) breaking down on morning ORB15 & 1m vol surge",
        family="s4_vol_intraday",
        seed_group="seed4_flow_vol",
        horizon_band="intraday",
        wave=1,
        sources=("opend_vol", "intraday_bars"),
        short_expr=(
            "vol_iv_hv_ratio <= max_ratio and vol_iv_rank_20d <= max_rk and intra_orb15_break <= -1 "
            "and intra_vwap_dev <= -min_vdev and m1_vol_ratio_15 >= min_vr and intra_rel_hsi <= -min_rel "
            "and intra_min_of_day <= max_min"
        ),
        params={"max_ratio": 0.90, "max_rk": 0.35, "min_vdev": 0.004, "min_vr": 1.8, "min_rel": 0.006, "max_min": 180},
    ))
    specs.append(make_spec(
        signal_id="w1_s4_vol_iv_spike_fade_short",
        name="Rich IV-vs-HV Spike + Intraday Breakdown (Intraday Short)",
        description="Elevated IV over HV & 1d IV jump (T-1) failing below VWAP & breaking 15m low",
        family="s4_vol_intraday",
        seed_group="seed4_flow_vol",
        horizon_band="intraday",
        wave=1,
        sources=("opend_vol", "intraday_bars"),
        short_expr=(
            "vol_iv_hv_ratio >= min_ratio and vol_iv_chg_1d >= min_chg and intra_vwap_dev <= -min_vdev "
            "and m1_break_lo_15 >= 1 and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_ratio": 1.20, "min_chg": 3.0, "min_vdev": 0.005, "min_rel": 0.006, "max_min": 210},
    ))
    specs.append(make_spec(
        signal_id="w1_s4_vol_iv_spike_squeeze_long",
        name="High IV-vs-HV Expansion + PM Breakout (Intraday Long)",
        description="Elevated IV jump with intraday strength breaking AM high in PM for gamma squeeze",
        family="s4_vol_intraday",
        seed_group="seed4_flow_vol",
        horizon_band="intraday",
        wave=1,
        sources=("opend_vol", "intraday_bars"),
        long_expr=(
            "vol_iv_z20 >= min_z and vol_iv_hv_diff >= min_diff and intra_am_high_break >= 1 "
            "and intra_pm_vol_accel >= min_pva and intra_vwap_dev > 0 and intra_min_of_day <= max_min"
        ),
        params={"min_z": 1.2, "min_diff": 4.0, "min_pva": 1.4, "max_min": 270},
    ))
    specs.append(make_spec(
        signal_id="w1_s4_vol_low_iv_m1_sc_long",
        name="Compressed IV Rank + 1m Vol Expansion (Scalp Long)",
        description="Low 20d IV rank breaking 15m high with sharp 1m volume surge & rel HSI pop",
        family="s4_vol_intraday",
        seed_group="seed4_flow_vol",
        horizon_band="scalp",
        wave=1,
        sources=("opend_vol", "intraday_bars"),
        long_expr=(
            "vol_iv_rank_20d <= max_rk and m1_break_hi_15 >= 1 and m1_vol_ratio_30 >= min_vr "
            "and m1_rel_hsi_5m >= min_r5 and m1_close_pos >= 0.7 and intra_vwap_dev > 0 "
            "and intra_min_of_day <= max_min"
        ),
        params={"max_rk": 0.30, "min_vr": 2.5, "min_r5": 0.004, "max_min": 240},
    ))

    # ---- SEED 5: Daily Structure x Minute K-Lines (distinct from v2 oversold PM breakout!) ----
    specs.append(make_spec(
        signal_id="w1_s5_daily_up_m1_sweep_long",
        name="Daily Uptrend + 1m Sweep-Low Pullback (Watch Long)",
        description="High-frequency daily uptrend stocks catching 1m liquidity sweep-low reversal",
        family="s5_daily_trend_pullback",
        seed_group="seed5_daily_1m",
        horizon_band="intraday",
        wave=1,
        sources=("daily_bars", "intraday_bars"),
        long_expr=(
            "d1_prev_close >= min_px and d1_dist_ma20 >= min_ma and d1_dist_ma5 > 0 "
            "and m1_sweep_lo_15 >= 1 and m1_close_pos >= min_cp and m1_vol_ratio_15 >= min_vr "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_px": 15.0, "min_ma": 0.015, "min_cp": 0.65, "min_vr": 1.4, "max_min": 260},
    ))
    specs.append(make_spec(
        signal_id="w1_s5_daily_dn_m1_sweep_short",
        name="Daily Downtrend + 1m Sweep-High Rejection (Watch Short)",
        description="High-frequency daily downtrend stocks failing on 1m sweep-high spike",
        family="s5_daily_trend_pullback",
        seed_group="seed5_daily_1m",
        horizon_band="intraday",
        wave=1,
        sources=("daily_bars", "intraday_bars"),
        short_expr=(
            "d1_prev_close >= min_px and d1_dist_ma20 <= -min_ma and d1_dist_ma5 < 0 "
            "and m1_sweep_hi_15 >= 1 and m1_close_pos <= max_cp and m1_vol_ratio_15 >= min_vr "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_px": 15.0, "min_ma": 0.015, "max_cp": 0.35, "min_vr": 1.4, "max_min": 260},
    ))
    specs.append(make_spec(
        signal_id="w1_s5_compress_orb_long",
        name="Daily ATR Compression + AM ORB15 Breakout (Intraday Long)",
        description="Tight T-1 daily range vs ATR coiling into morning ORB15 breakout & 1m vol spike",
        family="s5_daily_compress",
        seed_group="seed5_daily_1m",
        horizon_band="intraday",
        wave=1,
        sources=("daily_bars", "intraday_bars"),
        long_expr=(
            "d1_prev_close >= min_px and d1_range_atr_ratio <= max_rar and intra_orb15_break >= 1 "
            "and intra_vwap_dev >= min_vdev and m1_vol_ratio_15 >= min_vr and intra_rel_hsi >= min_rel "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_px": 15.0, "max_rar": 0.75, "min_vdev": 0.004, "min_vr": 1.8, "min_rel": 0.006, "max_min": 150},
    ))
    specs.append(make_spec(
        signal_id="w1_s5_compress_orb_short",
        name="Daily ATR Compression + AM ORB15 Breakdown (Intraday Short)",
        description="Tight T-1 daily range vs ATR breaking down below ORB15 & VWAP with 1m vol surge",
        family="s5_daily_compress",
        seed_group="seed5_daily_1m",
        horizon_band="intraday",
        wave=1,
        sources=("daily_bars", "intraday_bars"),
        short_expr=(
            "d1_prev_close >= min_px and d1_range_atr_ratio <= max_rar and intra_orb15_break <= -1 "
            "and intra_vwap_dev <= -min_vdev and m1_vol_ratio_15 >= min_vr and intra_rel_hsi <= -min_rel "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_px": 15.0, "max_rar": 0.75, "min_vdev": 0.004, "min_vr": 1.8, "min_rel": 0.006, "max_min": 150},
    ))
    specs.append(make_spec(
        signal_id="w1_s5_gap_up_fade_short",
        name="Gap-Up Failure + VWAP Loss Breakdown (Intraday Short)",
        description="Morning gap-up >=1.5% failing below VWAP & breaking 15m low",
        family="s5_daily_gap",
        seed_group="seed5_daily_1m",
        horizon_band="intraday",
        wave=1,
        sources=("daily_bars", "intraday_bars"),
        short_expr=(
            "d1_prev_close >= min_px and intra_gap_pct >= min_gap and intra_vwap_dev <= -min_vdev "
            "and m1_break_lo_15 >= 1 and intra_rel_hsi < 0 and intra_min_of_day >= 15 "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_px": 15.0, "min_gap": 0.015, "min_vdev": 0.004, "max_min": 180},
    ))
    specs.append(make_spec(
        signal_id="w1_s5_gap_dn_reclaim_long",
        name="Gap-Down Exhaustion + VWAP Reclaim (Intraday Long)",
        description="Morning gap-down <=-1.5% trapping shorts and reclaiming VWAP with 5m rel HSI strength",
        family="s5_daily_gap",
        seed_group="seed5_daily_1m",
        horizon_band="intraday",
        wave=1,
        sources=("daily_bars", "intraday_bars"),
        long_expr=(
            "d1_prev_close >= min_px and intra_gap_pct <= -min_gap and intra_vwap_reclaim >= 1 "
            "and m1_rel_hsi_5m >= min_r5 and m1_vol_ratio_15 >= min_vr and intra_min_of_day >= 15 "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_px": 15.0, "min_gap": 0.015, "min_r5": 0.003, "min_vr": 1.5, "max_min": 180},
    ))
    specs.append(make_spec(
        signal_id="w1_s5_runup_am_exhaust_short",
        name="20d Parabolic Runup + AM Exhaustion Breakdown (Intraday Short)",
        description="Extended 20d winner (+15%) + 3d surge breaking down below ORB15 & VWAP in morning",
        family="s5_daily_exhaust",
        seed_group="seed5_daily_1m",
        horizon_band="intraday",
        wave=1,
        sources=("daily_bars", "intraday_bars"),
        short_expr=(
            "d1_prev_close >= min_px and d1_runup_20d >= min_ru and d1_ret_3d >= min_r3 "
            "and intra_orb15_break <= -1 and intra_vwap_dev <= -min_vdev "
            "and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_px": 10.0, "min_ru": 0.15, "min_r3": 0.04, "min_vdev": 0.005, "min_rel": 0.006, "max_min": 180},
    ))
    specs.append(make_spec(
        signal_id="w1_s5_rel_leader_orb_long",
        name="5d Relative Strength Leader + AM ORB15 Break (Intraday Long)",
        description="Top 5d relative-strength stock closing strong (T-1) breaking AM ORB15 with 1m vol",
        family="s5_daily_rel_mom",
        seed_group="seed5_daily_1m",
        horizon_band="intraday",
        wave=1,
        sources=("daily_bars", "intraday_bars"),
        long_expr=(
            "d1_prev_close >= min_px and d1_rel_hsi_5d >= min_rel5 and d1_close_pos >= 0.70 "
            "and intra_orb15_break >= 1 and intra_vwap_dev > 0 and m1_vol_ratio_15 >= min_vr "
            "and intra_rel_hsi >= min_irel and intra_min_of_day <= max_min"
        ),
        params={"min_px": 15.0, "min_rel5": 0.04, "min_vr": 1.8, "min_irel": 0.006, "max_min": 150},
    ))
    specs.append(make_spec(
        signal_id="w1_s5_rel_laggard_orb_short",
        name="5d Relative Weakness Laggard + AM ORB15 Breakdown (Intraday Short)",
        description="Weak 5d laggard closing near low (T-1) breaking AM ORB15 down with 1m vol",
        family="s5_daily_rel_mom",
        seed_group="seed5_daily_1m",
        horizon_band="intraday",
        wave=1,
        sources=("daily_bars", "intraday_bars"),
        short_expr=(
            "d1_prev_close >= min_px and d1_rel_hsi_5d <= -min_rel5 and d1_close_pos <= 0.30 "
            "and intra_orb15_break <= -1 and intra_vwap_dev < 0 and m1_vol_ratio_15 >= min_vr "
            "and intra_rel_hsi <= -min_irel and intra_min_of_day <= max_min"
        ),
        params={"min_px": 15.0, "min_rel5": 0.04, "min_vr": 1.8, "min_irel": 0.006, "max_min": 150},
    ))
    specs.append(make_spec(
        signal_id="w1_s5_vol_thrust_d2_long",
        name="T-1 Daily Volume Thrust + Day-2 AM Continuation (Intraday Long)",
        description="High T-1 daily volume & bullish close followed by Day-2 AM ORB15 continuation",
        family="s5_daily_rel_mom",
        seed_group="seed5_daily_1m",
        horizon_band="intraday",
        wave=1,
        sources=("daily_bars", "intraday_bars"),
        long_expr=(
            "d1_prev_close >= min_px and d1_vol_ratio_15d >= min_dvr and d1_ret_1d >= min_r1 "
            "and d1_close_pos >= 0.70 and intra_orb15_break >= 1 and intra_vwap_dev > 0 "
            "and intra_rel_hsi >= min_irel and intra_min_of_day <= max_min"
        ),
        params={"min_px": 10.0, "min_dvr": 1.8, "min_r1": 0.03, "min_irel": 0.006, "max_min": 150},
    ))

    return specs


def wave2_shard_a_hypotheses() -> list[SignalSpec]:
    """Wave 2 targeted iterations for Shard A: 1DTE Long/Short/Fade + Non-1DTE OI/Deep-OTM."""
    specs: list[SignalSpec] = []

    # 1. All-1DTE OTM5 Call concentrated (relaxing min_o5sh from 0.25->0.15 to clear n>=12)
    specs.append(make_spec(
        signal_id="w2_s1a_call_otm5_conc_long",
        name="All 1DTE Concentrated OTM5 Call + ORB15 Break (Intraday Long)",
        description="All 1DTE concentrated OTM5 call surge + ORB15 breakout above VWAP & rel HSI",
        family="s1_1dte_all",
        seed_group="seed1_all",
        horizon_band="intraday",
        wave=2,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_has_1dte_all >= 1 and opt_dte1_all_otm5_cv_ratio >= min_cvr "
            "and opt_dte1_all_otm5_call_share >= min_cs and opt_dte1_all_otm5_share_of_1dte >= min_o5sh "
            "and intra_orb15_break >= 1 and intra_vwap_dev > 0 and intra_rel_hsi >= min_rel "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 0.7, "min_cs": 0.60, "min_o5sh": 0.15, "min_rel": 0.004, "max_min": 240},
    ))
    # 2. Monthly 1DTE OTM5 Call + 5m breakout (distinct intraday trigger from ORB15)
    specs.append(make_spec(
        signal_id="w2_s1m_call_otm5_m5_long",
        name="Monthly 1DTE OTM5 Call + 5m Trend Breakout (Intraday Long)",
        description="Monthly 1DTE OTM5 call surge confirmed by closed 5m 6-bar breakout & strong rel HSI",
        family="s1_1dte_monthly",
        seed_group="seed1_monthly",
        horizon_band="intraday",
        wave=2,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_otm5_cv_ratio >= min_cvr "
            "and opt_dte1_mon_otm5_call_share >= min_cs and m5_closed >= 1 and m5_break_high_6 >= 1 "
            "and intra_vwap_dev >= min_vdev and intra_rel_hsi >= min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 0.7, "min_cs": 0.60, "min_vdev": 0.003, "min_rel": 0.006, "max_min": 210},
    ))
    # 3. All 1DTE OTM5 Call Scalp with ORB15 & VWAP confirmation (to lift MFE/MAE > 1.25)
    specs.append(make_spec(
        signal_id="w2_s1a_call_otm5_orb_sc_long",
        name="All 1DTE OTM5 Call + ORB15 1m Surge (Scalp Long)",
        description="All 1DTE OTM5 call surge with ORB15 alignment & 1m 5m-rel-HSI burst",
        family="s1_1dte_all",
        seed_group="seed1_all",
        horizon_band="scalp",
        wave=2,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_has_1dte_all >= 1 and opt_dte1_all_otm5_cv_ratio >= min_cvr "
            "and opt_dte1_all_otm5_call_share >= min_cs and intra_orb15_break >= 1 "
            "and intra_vwap_dev >= min_vdev and m1_rel_hsi_5m >= min_r5 and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 0.8, "min_cs": 0.60, "min_vdev": 0.003, "min_r5": 0.003, "max_min": 210},
    ))
    # 4. Monthly 1DTE Put OTM5 Short (widened slightly from n=11 -> n>=14)
    specs.append(make_spec(
        signal_id="w2_s1m_put_otm5_orb_short",
        name="Monthly 1DTE OTM5 Put Surge + ORB15 Breakdown (Intraday Short)",
        description="Monthly 1DTE OTM5 put surge confirmed by ORB15 breakdown below VWAP & weak vs HSI",
        family="s1_1dte_monthly",
        seed_group="seed1_monthly",
        horizon_band="intraday",
        wave=2,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_otm5_pv_ratio >= min_pvr "
            "and opt_dte1_mon_otm5_put_share >= min_ps and intra_orb15_break <= -1 "
            "and intra_vwap_dev < 0 and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 0.5, "min_ps": 0.55, "min_rel": 0.003, "max_min": 240},
    ))
    # 5. All 1DTE OTM5 Put Concentrated Short (widened from n=9 -> n>=14)
    specs.append(make_spec(
        signal_id="w2_s1a_put_otm5_conc_short",
        name="All 1DTE Concentrated OTM5 Put + ORB15 Breakdown (Intraday Short)",
        description="All 1DTE concentrated OTM5 put surge + ORB15 breakdown below VWAP",
        family="s1_1dte_all",
        seed_group="seed1_all",
        horizon_band="intraday",
        wave=2,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_has_1dte_all >= 1 and opt_dte1_all_otm5_pv_ratio >= min_pvr "
            "and opt_dte1_all_otm5_put_share >= min_ps and opt_dte1_all_otm5_share_of_1dte >= min_o5sh "
            "and intra_orb15_break <= -1 and intra_vwap_dev < 0 and intra_rel_hsi <= -min_rel "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 0.6, "min_ps": 0.55, "min_o5sh": 0.12, "min_rel": 0.003, "max_min": 240},
    ))
    # 6. All 1DTE OTM5 Put + 5m Breakdown Short
    specs.append(make_spec(
        signal_id="w2_s1a_put_otm5_m5_short",
        name="All 1DTE OTM5 Put + 5m Breakdown (Intraday Short)",
        description="All 1DTE OTM5 put surge confirmed by closed 5m 6-bar low breakdown below VWAP",
        family="s1_1dte_all",
        seed_group="seed1_all",
        horizon_band="intraday",
        wave=2,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_has_1dte_all >= 1 and opt_dte1_all_otm5_pv_ratio >= min_pvr "
            "and opt_dte1_all_otm5_put_share >= min_ps and m5_closed >= 1 and m5_break_low_6 >= 1 "
            "and intra_vwap_dev <= -min_vdev and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 0.6, "min_ps": 0.55, "min_vdev": 0.003, "min_rel": 0.004, "max_min": 240},
    ))
    # 7. Monthly 1DTE IV10 Put + ORB15 Breakdown Short
    specs.append(make_spec(
        signal_id="w2_s1m_put_iv10_orb_short",
        name="Monthly 1DTE IV10 Put Surge + ORB15 Breakdown (Intraday Short)",
        description="Monthly 1DTE IV10 put surge + strong morning breakdown below ORB15 & VWAP",
        family="s1_1dte_monthly",
        seed_group="seed1_monthly",
        horizon_band="intraday",
        wave=2,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_iv10_pv_ratio >= min_pvr "
            "and opt_dte1_mon_iv10_put_share >= min_ps and intra_orb15_break <= -1 "
            "and intra_vwap_dev <= -min_vdev and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_pvr": 0.8, "min_ps": 0.60, "min_vdev": 0.004, "min_rel": 0.006, "max_min": 210},
    ))
    # 8. All 1DTE Call Mania + ORB15 Breakdown Fade Short
    specs.append(make_spec(
        signal_id="w2_s1a_call_mania_orb_fade_short",
        name="All 1DTE OTM5 Call Mania + ORB15 Failure (Intraday Short)",
        description="Crowded 1DTE OTM5 call surge failing below ORB15 low & VWAP with relative weakness",
        family="s1_1dte_fade",
        seed_group="seed1_all",
        horizon_band="intraday",
        wave=2,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_has_1dte_all >= 1 and opt_dte1_all_otm5_cv_ratio >= min_cvr "
            "and opt_dte1_all_otm5_call_share >= min_cs and intra_orb15_break <= -1 "
            "and intra_vwap_dev <= -min_vdev and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_cvr": 0.8, "min_cs": 0.65, "min_vdev": 0.004, "min_rel": 0.005, "max_min": 240},
    ))
    # 9. Monthly 1DTE OTM5 Bidirectional ORB15 Alignment
    specs.append(make_spec(
        signal_id="w2_s1m_otm5_orb_both",
        name="Monthly 1DTE OTM5 Directional Alignment + ORB15 (Intraday Both)",
        description="Monthly 1DTE OTM5 call/put imbalance aligned with intraday ORB15, VWAP & rel HSI",
        family="s1_1dte_monthly",
        seed_group="seed1_monthly",
        horizon_band="intraday",
        wave=2,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_otm5_cv_ratio >= min_vr "
            "and opt_dte1_mon_otm5_call_share >= min_sh and intra_orb15_break >= 1 "
            "and intra_vwap_dev > 0 and intra_rel_hsi >= min_rel and intra_min_of_day <= max_min"
        ),
        short_expr=(
            "opt_has_1dte_monthly >= 1 and opt_dte1_mon_otm5_pv_ratio >= min_vr "
            "and opt_dte1_mon_otm5_put_share >= min_sh and intra_orb15_break <= -1 "
            "and intra_vwap_dev < 0 and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_vr": 0.6, "min_sh": 0.60, "min_rel": 0.004, "max_min": 220},
    ))

    # 10-16. Seed 3 Non-1DTE Options: sharpened OI Build & Deep-OTM intraday directional filters
    specs.append(make_spec(
        signal_id="w2_s3_oi_put_relweak_short",
        name="Put OI Build + Strong Intraday Breakdown (Intraday Short)",
        description="Sharp T-1 put OI expansion & OTM5 net put build confirmed by ORB15 breakdown & rel weakness",
        family="s3_opt_oi_momentum",
        seed_group="seed3_options",
        horizon_band="intraday",
        wave=2,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_oi_put_chg_ratio >= min_oip and opt_otm5_oi_chg_diff <= -min_diff "
            "and opt_tot_vol_ratio >= min_tvr and intra_orb15_break <= -1 "
            "and intra_vwap_dev <= -min_vdev and intra_rel_hsi <= -min_rel "
            "and m1_vol_ratio_15 >= min_vr and intra_min_of_day <= max_min"
        ),
        params={"min_oip": 0.08, "min_diff": 0.40, "min_tvr": 1.5, "min_vdev": 0.006, "min_rel": 0.010, "min_vr": 1.5, "max_min": 210},
    ))
    specs.append(make_spec(
        signal_id="w2_s3_oi_put_pm_short",
        name="Put OI Build + PM AM-Low Breakdown (Intraday Short)",
        description="T-1 put OI expansion breaking below AM low in PM with accelerating volume",
        family="s3_opt_oi_momentum",
        seed_group="seed3_options",
        horizon_band="intraday",
        wave=2,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_oi_put_chg_ratio >= min_oip and opt_otm5_oi_chg_diff <= -min_diff "
            "and intra_am_high_break <= -1 and intra_pm_vol_accel >= min_pva "
            "and intra_vwap_dev <= -min_vdev and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_oip": 0.08, "min_diff": 0.35, "min_pva": 1.4, "min_vdev": 0.005, "min_rel": 0.008, "max_min": 260},
    ))
    specs.append(make_spec(
        signal_id="w2_s3_oi_call_relstrong_long",
        name="Call OI Build + Strong Intraday Breakout (Intraday Long)",
        description="Sharp T-1 call OI expansion & OTM5 net call build confirmed by ORB15 breakout & rel strength",
        family="s3_opt_oi_momentum",
        seed_group="seed3_options",
        horizon_band="intraday",
        wave=2,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_oi_call_chg_ratio >= min_oic and opt_otm5_oi_chg_diff >= min_diff "
            "and opt_tot_vol_ratio >= min_tvr and intra_orb15_break >= 1 "
            "and intra_vwap_dev >= min_vdev and intra_rel_hsi >= min_rel "
            "and m1_vol_ratio_15 >= min_vr and intra_min_of_day <= max_min"
        ),
        params={"min_oic": 0.08, "min_diff": 0.40, "min_tvr": 1.5, "min_vdev": 0.006, "min_rel": 0.010, "min_vr": 1.5, "max_min": 210},
    ))
    specs.append(make_spec(
        signal_id="w2_s3_oi_call_pm_long",
        name="Call OI Build + PM AM-High Breakout (Intraday Long)",
        description="T-1 call OI expansion breaking above AM high in PM with accelerating volume",
        family="s3_opt_oi_momentum",
        seed_group="seed3_options",
        horizon_band="intraday",
        wave=2,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_oi_call_chg_ratio >= min_oic and opt_otm5_oi_chg_diff >= min_diff "
            "and intra_am_high_break >= 1 and intra_pm_vol_accel >= min_pva "
            "and intra_vwap_dev >= min_vdev and intra_rel_hsi >= min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_oic": 0.08, "min_diff": 0.35, "min_pva": 1.4, "min_vdev": 0.005, "min_rel": 0.008, "max_min": 260},
    ))
    specs.append(make_spec(
        signal_id="w2_s3_deep_call_am_reject_short",
        name="Deep OTM Call Mania + Morning Rejection (Intraday Short)",
        description="T-1 deep-OTM call mania after 5d rally rejecting morning ORB15 & VWAP (strictly intraday)",
        family="s3_opt_contrarian",
        seed_group="seed3_options",
        horizon_band="intraday",
        wave=2,
        sources=("hkex_options", "daily_bars", "intraday_bars"),
        short_expr=(
            "opt_deep_otm_share >= min_dsh and opt_call_share >= min_cs and d1_ret_5d >= min_r5 "
            "and intra_orb15_break <= -1 and intra_vwap_dev <= -min_vdev "
            "and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_dsh": 0.35, "min_cs": 0.68, "min_r5": 0.05, "min_vdev": 0.006, "min_rel": 0.008, "max_min": 145},
    ))
    specs.append(make_spec(
        signal_id="w2_s3_3d_iv10_call_orb_long",
        name="3-Day IV10 Call Accumulation + ORB15 Breakout (Intraday Long)",
        description="3-day sustained IV10 call surge breaking AM ORB15 with strong relative strength",
        family="s3_opt_deep_otm",
        seed_group="seed3_options",
        horizon_band="intraday",
        wave=2,
        sources=("hkex_options", "intraday_bars"),
        long_expr=(
            "opt_iv10_cv_3d_ratio >= min_r3 and opt_iv_otm10_call_share >= min_cs "
            "and intra_orb15_break >= 1 and intra_vwap_dev >= min_vdev "
            "and intra_rel_hsi >= min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_r3": 2.2, "min_cs": 0.70, "min_vdev": 0.005, "min_rel": 0.010, "max_min": 180},
    ))
    specs.append(make_spec(
        signal_id="w2_s3_3d_iv10_put_orb_short",
        name="3-Day IV10 Put Accumulation + ORB15 Breakdown (Intraday Short)",
        description="3-day sustained IV10 put surge breaking AM ORB15 down with relative weakness",
        family="s3_opt_deep_otm",
        seed_group="seed3_options",
        horizon_band="intraday",
        wave=2,
        sources=("hkex_options", "intraday_bars"),
        short_expr=(
            "opt_iv10_pv_3d_ratio >= min_r3 and opt_iv_otm10_put_share >= min_ps "
            "and intra_orb15_break <= -1 and intra_vwap_dev <= -min_vdev "
            "and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_r3": 2.2, "min_ps": 0.70, "min_vdev": 0.005, "min_rel": 0.010, "max_min": 180},
    ))

    return specs


def wave2_shard_b_hypotheses() -> list[SignalSpec]:
    """Wave 2 targeted iterations for Shard B: intraday mean-reversion, watch_high_freq, flow/vol & daily x 1m."""
    specs: list[SignalSpec] = []

    # ---- SEED 2: Pure Intraday High-Freq Watch (watch_high_freq & intraday_stock) ----
    specs.append(make_spec(
        signal_id="w2_s2_flush_bounce_in_long",
        name="Intraday Panic Flush Rebound (Intraday Long)",
        description="Re-banded Wave 1 gem: sharp 5m flush stretched below VWAP with bullish 1m reversal held intraday",
        family="s2_watch_flush_rev",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=2,
        sources=("intraday_bars",),
        long_expr=(
            "m1_turnover_hkd >= min_turn and intra_vwap_dev <= -min_vdev and m1_ret_5 <= -min_r5 "
            "and m1_body_ratio >= min_body and m1_vol_ratio_15 >= min_vr "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 1000000, "min_vdev": 0.015, "min_r5": 0.010, "min_body": 0.45, "min_vr": 1.8, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w2_s2_flush_bounce_liq_hf_long",
        name="Liquid Watch Panic Flush Rebound (Watch HF Long)",
        description="Ultra-liquid watch stocks (>=2M HKD/1m) experiencing sharp 5m flush below VWAP & bullish 1m reclaim",
        family="s2_watch_flush_rev",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=2,
        sources=("intraday_bars",),
        long_expr=(
            "m1_turnover_hkd >= min_turn and intra_vwap_dev <= -min_vdev and m1_ret_5 <= -min_r5 "
            "and m1_body_ratio >= min_body and m1_vol_ratio_15 >= min_vr "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 2000000, "min_vdev": 0.012, "min_r5": 0.007, "min_body": 0.35, "min_vr": 1.5, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w2_s2_flush_sweep_liq_hf_long",
        name="Liquid Watch Idiosyncratic Flush Sweep-Low (Watch HF Long)",
        description="Ultra-liquid stock down >=2.5% from open & lagging HSI catching 1m sweep-low reversal",
        family="s2_watch_flush_rev",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=2,
        sources=("intraday_bars",),
        long_expr=(
            "m1_turnover_hkd >= min_turn and intra_ret_open <= -min_ro and intra_vwap_dev <= -min_vdev "
            "and intra_rel_hsi <= -min_rel and m1_sweep_lo_15 >= 1 and m1_close_pos >= min_cp "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 2000000, "min_ro": 0.022, "min_vdev": 0.010, "min_rel": 0.010, "min_cp": 0.60, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w2_s2_flush_deep_long",
        name="Deep Intraday Capitulation Flush Rebound (Intraday Long)",
        description="Extreme intraday selloff <=-2% below VWAP & <=-1.2% 5m drop reversing on strong 1m volume",
        family="s2_watch_flush_rev",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=2,
        sources=("intraday_bars",),
        long_expr=(
            "m1_turnover_hkd >= min_turn and intra_vwap_dev <= -min_vdev and m1_ret_5 <= -min_r5 "
            "and m1_close_pos >= min_cp and m1_vol_ratio_15 >= min_vr "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 1000000, "min_vdev": 0.020, "min_r5": 0.012, "min_cp": 0.65, "min_vr": 1.6, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w2_s2_rocket_dip_liq_hf_long",
        name="Liquid Intraday Rocket First 1m Dip Buy (Watch HF Long)",
        description="Strong intraday leader stretched above VWAP catching first 1m pullback dip for continuation",
        family="s2_watch_rocket_dip",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=2,
        sources=("intraday_bars",),
        long_expr=(
            "m1_turnover_hkd >= min_turn and intra_vwap_dev >= min_vdev and m1_ret_5 >= min_r5 "
            "and m1_body_ratio <= -min_body and m1_vol_ratio_15 >= min_vr "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 2000000, "min_vdev": 0.015, "min_r5": 0.008, "min_body": 0.35, "min_vr": 1.5, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w2_s2_rocket_sweep_hf_long",
        name="Liquid Intraday Rocket Continuation Sweep-High (Watch HF Long)",
        description="Strong intraday mover (>=2.5% open, outperforming HSI) continuing higher after 1m sweep-high pause",
        family="s2_watch_rocket_dip",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=2,
        sources=("intraday_bars",),
        long_expr=(
            "m1_turnover_hkd >= min_turn and intra_ret_open >= min_ro and intra_vwap_dev >= min_vdev "
            "and intra_rel_hsi >= min_rel and m1_sweep_hi_15 >= 1 and m1_vol_ratio_15 >= min_vr "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 2000000, "min_ro": 0.025, "min_vdev": 0.012, "min_rel": 0.015, "min_vr": 1.5, "max_min": 240},
    ))
    specs.append(make_spec(
        signal_id="w2_s2_am_orb_flush_rev_hf_long",
        name="Liquid AM ORB15 Washout Mean-Reversion (Watch HF Long)",
        description="Ultra-liquid stock flushing below AM ORB15 & VWAP vs HSI reversing into close",
        family="s2_watch_orb_rev",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=2,
        sources=("intraday_bars",),
        long_expr=(
            "m1_turnover_hkd >= min_turn and intra_orb15_break <= -1 and intra_vwap_dev <= -min_vdev "
            "and intra_rel_hsi <= -min_rel and m1_vol_ratio_15 >= min_vr and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 2500000, "min_vdev": 0.010, "min_rel": 0.012, "min_vr": 1.6, "max_min": 120},
    ))
    specs.append(make_spec(
        signal_id="w2_s2_pm_amlo_trap_rev_hf_long",
        name="Liquid PM AM-Low Bear-Trap Reversal (Watch HF Long)",
        description="Ultra-liquid stock flushing below AM low in PM with vol spike trapping late shorts",
        family="s2_watch_orb_rev",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=2,
        sources=("intraday_bars",),
        long_expr=(
            "m1_turnover_hkd >= min_turn and intra_am_high_break <= -1 and intra_vwap_dev <= -min_vdev "
            "and intra_rel_hsi <= -min_rel and intra_pm_vol_accel >= min_pva and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 2500000, "min_vdev": 0.010, "min_rel": 0.012, "min_pva": 1.5, "max_min": 250},
    ))
    specs.append(make_spec(
        signal_id="w2_s2_am_orb_chase_fade_short",
        name="Liquid AM ORB15 Overextension Fade (Watch Short)",
        description="Ultra-liquid stock spiking >=3% above open & ORB15 on heavy morning vol fading intraday",
        family="s2_watch_orb_fade",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=2,
        sources=("intraday_bars",),
        short_expr=(
            "m1_turnover_hkd >= min_turn and intra_orb15_break >= 1 and intra_ret_open >= min_ro "
            "and intra_vwap_dev >= min_vdev and intra_rel_hsi >= min_rel and m1_vol_ratio_15 >= min_vr "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 2000000, "min_ro": 0.030, "min_vdev": 0.015, "min_rel": 0.020, "min_vr": 2.0, "max_min": 90},
    ))
    specs.append(make_spec(
        signal_id="w2_s2_am_vol_climax_fade_short",
        name="AM Parabolic Volume Climax Fade (Watch Short)",
        description="Morning parabolic rally >=3.5% hitting 15m high on 2.5x 30m vol climax fading intraday",
        family="s2_watch_orb_fade",
        seed_group="seed2_watch",
        horizon_band="intraday",
        wave=2,
        sources=("intraday_bars",),
        short_expr=(
            "m1_turnover_hkd >= min_turn and intra_ret_open >= min_ro and m1_break_hi_15 >= 1 "
            "and m1_vol_ratio_30 >= min_vr and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 1500000, "min_ro": 0.035, "min_vr": 2.5, "max_min": 120},
    ))

    # ---- SEED 5: Daily Structure x 1m Morning Mean-Reversion (distinct from v2 PM!) ----
    specs.append(make_spec(
        signal_id="w2_s5_laggard_orb_flush_long",
        name="5d Laggard Morning ORB15 Washout Reversal (Intraday Long)",
        description="Weak 5d laggard (weak T-1 close) flushing below AM ORB15 & VWAP reversing strongly into close",
        family="s5_daily_laggard_rev",
        seed_group="seed5_daily_1m",
        horizon_band="intraday",
        wave=2,
        sources=("daily_bars", "intraday_bars"),
        long_expr=(
            "d1_prev_close >= min_px and d1_rel_hsi_5d <= -min_rel5 and d1_close_pos <= 0.30 "
            "and intra_orb15_break <= -1 and intra_vwap_dev < 0 and m1_vol_ratio_15 >= min_vr "
            "and intra_rel_hsi <= -min_irel and intra_min_of_day <= max_min"
        ),
        params={"min_px": 15.0, "min_rel5": 0.04, "min_vr": 1.8, "min_irel": 0.006, "max_min": 150},
    ))
    specs.append(make_spec(
        signal_id="w2_s5_laggard_orb_liq_hf_long",
        name="Liquid 5d Laggard AM Washout Reversal (Watch HF Long)",
        description="High-frequency liquid 5d laggard flushing below AM ORB15 & VWAP for intraday mean reversion",
        family="s5_daily_laggard_rev",
        seed_group="seed5_daily_1m",
        horizon_band="intraday",
        wave=2,
        sources=("daily_bars", "intraday_bars"),
        long_expr=(
            "m1_turnover_hkd >= min_turn and d1_rel_hsi_5d <= -min_rel5 and d1_close_pos <= 0.35 "
            "and intra_orb15_break <= -1 and intra_vwap_dev < 0 and intra_rel_hsi <= -min_irel "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 1500000, "min_rel5": 0.025, "min_irel": 0.006, "max_min": 150},
    ))
    specs.append(make_spec(
        signal_id="w2_s5_laggard_deep_flush_long",
        name="Deep 5d Laggard Morning Capitulation Reversal (Intraday Long)",
        description="Severely beaten 5d laggard (<= -6% rel HSI) capitulating below ORB15 & VWAP in AM",
        family="s5_daily_laggard_rev",
        seed_group="seed5_daily_1m",
        horizon_band="intraday",
        wave=2,
        sources=("daily_bars", "intraday_bars"),
        long_expr=(
            "d1_prev_close >= min_px and d1_rel_hsi_5d <= -min_rel5 and d1_close_pos <= 0.25 "
            "and intra_orb15_break <= -1 and intra_vwap_dev <= -min_vdev and intra_rel_hsi <= -min_irel "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_px": 15.0, "min_rel5": 0.06, "min_vdev": 0.006, "min_irel": 0.010, "max_min": 150},
    ))
    specs.append(make_spec(
        signal_id="w2_s5_leader_orb_exhaust_short",
        name="5d Leader Morning ORB15 Exhaustion Fade (Intraday Short)",
        description="Extended 5d relative-strength leader spiking above AM ORB15 on heavy 1m vol fading intraday",
        family="s5_daily_leader_fade",
        seed_group="seed5_daily_1m",
        horizon_band="intraday",
        wave=2,
        sources=("daily_bars", "intraday_bars"),
        short_expr=(
            "d1_prev_close >= min_px and d1_rel_hsi_5d >= min_rel5 and d1_close_pos >= 0.70 "
            "and intra_orb15_break >= 1 and intra_vwap_dev > 0 and m1_vol_ratio_15 >= min_vr "
            "and intra_rel_hsi >= min_irel and intra_min_of_day <= max_min"
        ),
        params={"min_px": 15.0, "min_rel5": 0.04, "min_vr": 1.8, "min_irel": 0.006, "max_min": 150},
    ))
    specs.append(make_spec(
        signal_id="w2_s5_leader_orb_deep_short",
        name="Extended 5d Leader AM Spike Fade (Intraday Short)",
        description="Strong 5d outperformer (>= +6% rel HSI) chasing AM ORB15 & VWAP fading over next 3h",
        family="s5_daily_leader_fade",
        seed_group="seed5_daily_1m",
        horizon_band="intraday",
        wave=2,
        sources=("daily_bars", "intraday_bars"),
        short_expr=(
            "d1_prev_close >= min_px and d1_rel_hsi_5d >= min_rel5 and d1_close_pos >= 0.75 "
            "and intra_orb15_break >= 1 and intra_vwap_dev >= min_vdev and intra_rel_hsi >= min_irel "
            "and intra_min_of_day <= max_min"
        ),
        params={"min_px": 15.0, "min_rel5": 0.06, "min_vdev": 0.006, "min_irel": 0.010, "max_min": 120},
    ))
    specs.append(make_spec(
        signal_id="w2_s5_vol_thrust_d2_fade_short",
        name="T-1 Daily Volume Climax + Day-2 AM Chase Fade (Intraday Short)",
        description="Day-1 high-volume bullish thrust followed by Day-2 AM ORB15 chase reversing intraday",
        family="s5_daily_leader_fade",
        seed_group="seed5_daily_1m",
        horizon_band="intraday",
        wave=2,
        sources=("daily_bars", "intraday_bars"),
        short_expr=(
            "d1_prev_close >= min_px and d1_vol_ratio_15d >= min_dvr and d1_ret_1d >= min_r1 "
            "and d1_close_pos >= 0.70 and intra_orb15_break >= 1 and intra_vwap_dev > 0 "
            "and intra_rel_hsi >= min_irel and intra_min_of_day <= max_min"
        ),
        params={"min_px": 10.0, "min_dvr": 1.8, "min_r1": 0.03, "min_irel": 0.006, "max_min": 150},
    ))
    specs.append(make_spec(
        signal_id="w2_s5_daily_dn_sweep_sqz_hf_long",
        name="Liquid Daily Pullback + 1m Sweep-Low Bounce (Watch HF Long)",
        description="Liquid stock below MA20 after 3d dip catching 1m sweep-low reversal below VWAP",
        family="s5_daily_laggard_rev",
        seed_group="seed5_daily_1m",
        horizon_band="intraday",
        wave=2,
        sources=("daily_bars", "intraday_bars"),
        long_expr=(
            "m1_turnover_hkd >= min_turn and d1_dist_ma20 <= -min_ma and d1_ret_3d <= -min_r3 "
            "and intra_vwap_dev <= -min_vdev and m1_sweep_lo_15 >= 1 and m1_close_pos >= min_cp "
            "and intra_min_of_day >= 15 and intra_min_of_day <= max_min"
        ),
        params={"min_turn": 2000000, "min_ma": 0.03, "min_r3": 0.03, "min_vdev": 0.008, "min_cp": 0.65, "max_min": 180},
    ))

    # ---- SEED 4: Capital Flow & IV-HV Capitulation Reversals ----
    specs.append(make_spec(
        signal_id="w2_s4_flow_outflow_flush_long",
        name="Main Outflow Climax + AM ORB15 Washout Reversal (Intraday Long)",
        description="Heavy T-1 main outflow + morning ORB15 washout reversing intraday on short-covering",
        family="s4_flow_rev",
        seed_group="seed4_flow_vol",
        horizon_band="intraday",
        wave=2,
        sources=("opend_flow", "intraday_bars"),
        long_expr=(
            "flow_main_z15 <= -min_z and flow_main_ratio <= -min_mr and intra_orb15_break <= -1 "
            "and intra_vwap_dev <= -min_vdev and intra_rel_hsi <= -min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_z": 1.2, "min_mr": 0.05, "min_vdev": 0.006, "min_rel": 0.008, "max_min": 150},
    ))
    specs.append(make_spec(
        signal_id="w2_s4_flow_inflow_chase_fade_short",
        name="Crowded Main Inflow + AM ORB15 Chase Fade (Intraday Short)",
        description="Extreme T-1 main inflow chasing morning ORB15 & VWAP fading intraday",
        family="s4_flow_rev",
        seed_group="seed4_flow_vol",
        horizon_band="intraday",
        wave=2,
        sources=("opend_flow", "intraday_bars"),
        short_expr=(
            "flow_main_z15 >= min_z and flow_main_ratio >= min_mr and intra_orb15_break >= 1 "
            "and intra_vwap_dev >= min_vdev and intra_rel_hsi >= min_rel and intra_min_of_day <= max_min"
        ),
        params={"min_z": 1.5, "min_mr": 0.06, "min_vdev": 0.006, "min_rel": 0.008, "max_min": 150},
    ))
    specs.append(make_spec(
        signal_id="w2_s4_vol_cheap_iv_flush_long",
        name="Cheap IV Discount + AM ORB15 Washout Reversal (Intraday Long)",
        description="Low IV/HV discount flushing below AM ORB15 & VWAP on 1m vol spike reversing intraday",
        family="s4_vol_rev",
        seed_group="seed4_flow_vol",
        horizon_band="intraday",
        wave=2,
        sources=("opend_vol", "intraday_bars"),
        long_expr=(
            "vol_iv_hv_ratio <= max_ratio and vol_iv_rank_20d <= max_rk and intra_orb15_break <= -1 "
            "and intra_vwap_dev <= -min_vdev and intra_rel_hsi <= -min_rel "
            "and m1_vol_ratio_15 >= min_vr and intra_min_of_day <= max_min"
        ),
        params={"max_ratio": 0.88, "max_rk": 0.35, "min_vdev": 0.006, "min_rel": 0.008, "min_vr": 1.8, "max_min": 150},
    ))

    return specs


def all_catalog_specs() -> dict[str, SignalSpec]:
    out: dict[str, SignalSpec] = {}
    for sp in (
        *load_v2_baseline_specs(),
        *wave1_shard_a_hypotheses(),
        *wave1_shard_b_hypotheses(),
        *wave2_shard_a_hypotheses(),
        *wave2_shard_b_hypotheses(),
    ):
        if sp.signal_id in out:
            raise ValueError(f"Duplicate signal_id in catalog: {sp.signal_id}")
        out[sp.signal_id] = sp
    return out


# ---------------------------------------------------------------------------
# Parallel Shard Runner (Fork-Shared VerifyUniverseV3)
# ---------------------------------------------------------------------------

_EVAL_CTX: dict[str, Any] | None = None


def _needs_full_perm(quick_res: Mapping[str, Any]) -> bool:
    """Exact zero-false-negative pre-screen before expensive n_perm barrier/MFE permutations.

    Under verify_v3.py:
    - watch_high_freq & intraday_stock REQUIRE `stock.primary is not None` (positive tick1 + delay + exc).
    - sparse_burst REQUIRES `option_burst.n_filled >= 12` AND `mfe_mae_p50_ratio >= 1.25`.
    When neither condition holds even generously (with 1.15 margin on mfe_mae), the spec is
    mathematically guaranteed to fail all 3 tracks regardless of permutation p-values.
    """
    stock = quick_res.get("stock") or {}
    if stock.get("primary") is not None:
        return True
    ob = quick_res.get("option_burst") or {}
    if int(ob.get("n_filled") or 0) >= 12 and float(ob.get("mfe_mae_p50_ratio") or 0.0) >= 1.15:
        return True
    return False


def _eval_one_spec_worker(args: tuple[SignalSpec, int, int, bool]) -> dict[str, Any]:
    assert _EVAL_CTX is not None
    spec, n_perm, seed, fast_screen = args
    uni: VerifyUniverseV3 = _EVAL_CTX["universe"]
    t0 = time.time()
    if fast_screen and n_perm > 0:
        quick = verify_signal_v3(spec, uni, n_perm=0, seed=seed, ledger_path=None)
        if not _needs_full_perm(quick):
            quick["elapsed_sec"] = round(time.time() - t0, 2)
            quick["fast_screened_out"] = True
            return quick
    res = verify_signal_v3(spec, uni, n_perm=n_perm, seed=seed, ledger_path=None)
    res["elapsed_sec"] = round(time.time() - t0, 2)
    res["fast_screened_out"] = False
    return res


def run_specs_batch(
    specs: Sequence[SignalSpec],
    universe: VerifyUniverseV3,
    *,
    n_perm: int = 1000,
    seed: int = 42,
    workers: int = 4,
    ledger_path: Path | None = None,
    fast_screen: bool = False,
    fixed_seed: bool = False,
) -> list[dict[str, Any]]:
    global _EVAL_CTX
    tasks = [
        (sp, n_perm, seed if fixed_seed else (seed + i * 100), fast_screen)
        for i, sp in enumerate(specs)
    ]
    results: list[dict[str, Any]] = []
    t_all = time.time()
    _EVAL_CTX = {"universe": universe}
    try:
        if workers > 1 and len(tasks) > 1 and "fork" in mp.get_all_start_methods():
            ctx = mp.get_context("fork")
            with ctx.Pool(processes=min(workers, len(tasks))) as pool:
                for res in pool.imap_unordered(_eval_one_spec_worker, tasks, chunksize=1):
                    results.append(res)
                    _print_progress(res, len(results), len(tasks))
        else:
            for tk in tasks:
                res = _eval_one_spec_worker(tk)
                results.append(res)
                _print_progress(res, len(results), len(tasks))
    finally:
        _EVAL_CTX = None

    order = {sp.signal_id: idx for idx, sp in enumerate(specs)}
    results.sort(key=lambda r: order.get(r["signal_id"], 999999))

    if ledger_path is not None:
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with ledger_path.open("a", encoding="utf-8") as f:
            for r in results:
                entry = {
                    "ts_utc": now,
                    "signal_id": r["signal_id"],
                    "expr_hash": r["expr_hash"],
                    "direction": r["direction"],
                    "horizon_band": r["horizon_band"],
                    "family": r["family"],
                    "split": r["split"],
                    "n_perm": n_perm,
                    "n_trades": r["frequency"]["n_trades"],
                    "active_days": r["frequency"]["active_days"],
                    "passed": r["passed"],
                    "passed_tracks": r["passed_tracks"],
                    "best_track": r["best_track"],
                    "grade": r["grade"],
                    "strength_score": r["strength_score"],
                }
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    n_pass = sum(1 for r in results if r["passed"])
    print(
        f"[mine_v3] Batch complete: {len(results)} specs, {n_pass} passed, "
        f"elapsed={time.time() - t_all:.1f}s (n_perm={n_perm})",
        flush=True,
    )
    return results


def _print_progress(r: Mapping[str, Any], done: int, total: int) -> None:
    freq = r["frequency"]
    prim = (r.get("stock") or {}).get("primary") or {}
    ob = r.get("option_burst") or {}
    status = f"PASS[{','.join(r['passed_tracks'])}] G{r['grade']}({r['strength_score']})" if r["passed"] else "fail"
    t1 = prim.get("mean_tick1_bp")
    pf = prim.get("pf_tick1")
    l3 = ob.get("eod_lift_3pct")
    l5 = ob.get("eod_lift_5pct")
    print(
        f"[{done:02d}/{total:02d}] {r['signal_id']:36s} {r['direction']:5s} {r['horizon_band']:8s} "
        f"n={freq['n_trades']:4d} d={freq['active_days']:3d} psm={freq['avg_per_active_stock_per_month']:4.1f} "
        f"t1={str(t1):>6s}bp pf={str(pf):>5s} L3={str(l3):>4s} L5={str(l5):>4s} -> {status} ({r.get('elapsed_sec')}s)",
        flush=True,
    )


# ---------------------------------------------------------------------------
# CLI Entry Point
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Signal Lab v3 Dev-Only Short-Term & 1DTE Mining Engine.")
    ap.add_argument("--shard", choices=("a", "b", "final"), required=True)
    ap.add_argument("--wave", choices=("1", "2", "final"), required=True)
    ap.add_argument("--n-perm", type=int, default=1000)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--bundle-dir", default="/content/sl_v3_dev")
    ap.add_argument("--cache-dir", default="/content/sl_v3_cache")
    ap.add_argument("--out-json", required=True)
    ap.add_argument("--ledger", default=None)
    ap.add_argument("--spec-ids", default="", help="Comma-separated signal_ids for --wave final")
    ap.add_argument("--no-auto-baselines", action="store_true", help="Do not auto-prepend v2 baselines when --spec-ids is explicit")
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--fast-screen", action="store_true", help="Zero-FN n_perm=0 pre-screen before full permutations (waves 1/2 only)")
    args = ap.parse_args(argv)

    specs: list[SignalSpec] = []
    if args.wave == "1":
        if args.shard == "a":
            specs = [*load_v2_baseline_specs(), *wave1_shard_a_hypotheses()]
        elif args.shard == "b":
            specs = wave1_shard_b_hypotheses()
        else:
            raise ValueError("--shard final requires --wave final")
    elif args.wave == "2":
        if args.shard == "a":
            specs = wave2_shard_a_hypotheses()
        elif args.shard == "b":
            specs = wave2_shard_b_hypotheses()
        else:
            raise ValueError("--shard final requires --wave final")
    else:  # final
        catalog = all_catalog_specs()
        if args.spec_ids.strip():
            wanted = [x.strip() for x in args.spec_ids.split(",") if x.strip()]
            if not args.no_auto_baselines:
                for bsp in load_v2_baseline_specs():
                    if bsp.signal_id not in wanted:
                        wanted.insert(0, bsp.signal_id)
            specs = [catalog[sid] for sid in wanted]
        else:
            specs = list(catalog.values())

    if not specs:
        print("[mine_v3] No specs to evaluate.", flush=True)
        return 0

    uni, audit = load_or_build_dev_universe_v3(
        Path(args.bundle_dir),
        Path(args.cache_dir),
        load_workers=args.workers,
        use_cache=not args.no_cache,
    )
    ledger_p = Path(args.ledger) if args.ledger else None
    results = run_specs_batch(
        specs,
        uni,
        n_perm=args.n_perm,
        seed=args.seed,
        workers=args.workers,
        ledger_path=ledger_p,
        fast_screen=bool(args.fast_screen and args.wave != "final"),
        fixed_seed=(args.wave == "final"),
    )

    out_path = Path(args.out_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "signal_lab_v3_shard_run",
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "shard": args.shard,
        "wave": args.wave,
        "n_perm": args.n_perm,
        "seed": args.seed,
        "dev_bundle_sha256": EXPECTED_DEV_BUNDLE_SHA256,
        "audit": audit,
        "n_evaluated": len(results),
        "n_passed": sum(1 for r in results if r["passed"]),
        "results": results,
    }
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[mine_v3] Wrote {out_path} ({out_path.stat().st_size / 1024.0:.1f} KB)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
