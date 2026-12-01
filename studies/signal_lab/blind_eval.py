#!/usr/bin/env python3
"""One-shot Sealed Blind Test Evaluator (Signal Lab v2 · 2026-07-01 .. 2026-11-27).

Strict anti-leakage & immutability protocol:
- Requires explicit `--confirm-unseal-2026-07-01` switch; default SealedTestAccessError
  locks remain completely intact.
- Loads ONLY pre-frozen candidates from the specified manifest and verifies BOTH `lock_sha256`
  and every individual `expr_hash` before touching sealed data.
- Refuses to overwrite an existing blind output file (atomic O_EXCL write) unless `--force-overwrite`.
- Historical rows <= 2026-06-30 are used strictly as causal rolling warmup. Evaluation panels and
  triggers are strictly restricted to 2026-07-01 .. 2026-11-27, and exits > 2026-11-27 stay NaN.
- Reports Method A (pre-locked dev window, zero window-selection bias), Method B (hardened
  Verify v2 within each candidate's pre-registered horizon_band), monthly bull/chop/bear
  regime breakdown, and post-entry intraday MFE/MAE + TP/SL barrier stats.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from studies.signal_lab.diagnostics import build_intraday_mfe_tables, compute_candidate_mfe_stats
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
from studies.signal_lab.verify import (
    COST_BP,
    VerifyUniverse,
    evaluate_locked_window_board,
    extract_trades,
    verify_signal,
)

DEFAULT_FROZEN_PATH = Path(__file__).resolve().parent / "frozen_candidates_v2.json"
DEFAULT_OUTPUT_PATH = Path(__file__).resolve().parent / "reports" / "final_blind_test_v2.json"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def compute_candidates_lock_sha256(candidates: Sequence[dict[str, Any]]) -> str:
    canonical = [
        {
            "signal_id": c["signal_id"],
            "spec": c["spec"],
            "dev_locked_windows": c["dev_locked_windows"],
        }
        for c in candidates
    ]
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def verify_and_load_frozen_candidates(
    path: Path,
) -> tuple[dict[str, Any], list[tuple[dict[str, Any], SignalSpec]], str]:
    """Load frozen candidate manifest and assert lock_sha256 + per-signal expr_hash."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    cands = raw.get("candidates", [])
    if not (1 <= len(cands) <= 10):
        raise ValueError(f"Expected 1..10 frozen candidates, got {len(cands)}")

    recomputed_lock = compute_candidates_lock_sha256(cands)
    expected_lock = raw.get("lock_sha256")
    if recomputed_lock != expected_lock:
        raise ValueError(
            f"Frozen candidate lock_sha256 mismatch! expected={expected_lock}, actual={recomputed_lock}"
        )

    parsed: list[tuple[dict[str, Any], SignalSpec]] = []
    for c in cands:
        spec = SignalSpec.from_dict(c["spec"])
        validate_signal_spec(spec)
        if spec.expr_hash() != c["spec"].get("expr_hash"):
            raise ValueError(
                f"expr_hash mismatch for {spec.signal_id}: "
                f"recomputed={spec.expr_hash()} != locked={c['spec'].get('expr_hash')}"
            )
        parsed.append((c, spec))

    return raw, parsed, _sha256_file(path)


def run_final_blind_test(
    *,
    confirm_unseal: bool,
    frozen_path: Path = DEFAULT_FROZEN_PATH,
    data_root: Path = DEFAULT_DATA_ROOT,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    output_path: Path = DEFAULT_OUTPUT_PATH,
    n_perm: int = 10000,
    workers: int = 8,
    seed: int = 20260701,
    force_overwrite: bool = False,
) -> dict[str, Any]:
    if not confirm_unseal:
        raise SealedTestAccessError(
            f"Final blind test ({SEALED_TEST_START}..{SEALED_TEST_END}) is SEALED. "
            "Pass --confirm-unseal-2026-07-01 ONLY after freezing candidates."
        )
    if output_path.is_file() and not force_overwrite:
        raise FileExistsError(
            f"Refusing to overwrite existing one-shot blind output {output_path}. "
            "Pass --force-overwrite only for explicit audit reproduction."
        )

    t0 = time.perf_counter()
    frozen_raw, parsed_candidates, frozen_file_sha256 = verify_and_load_frozen_candidates(frozen_path)
    n_eff = len(parsed_candidates)

    raw_dqe_full = cache_dir / "hkex_dqe_raw_full.json.gz"
    if not raw_dqe_full.is_file():
        raise FileNotFoundError(
            f"Required full HKEX dqe dataset not found at {raw_dqe_full}. "
            "Refusing to fall back silently to dev-truncated options cache."
        )
    dqe_full_sha256 = _sha256_file(raw_dqe_full)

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
        )

        if not eval_dates:
            raise RuntimeError(f"No evaluation dates found in {SEALED_TEST_START}..{SEALED_TEST_END}")
        if min(eval_dates) < SEALED_TEST_START or max(eval_dates) > SEALED_TEST_END:
            raise RuntimeError(f"eval_dates out of bounds: {min(eval_dates)}..{max(eval_dates)}")
        hkex_panel_count = 0
        for p in panels:
            if p.date < SEALED_TEST_START or p.date > SEALED_TEST_END:
                raise RuntimeError(f"Panel date out of blind bounds: {p.symbol} {p.date}")
            for hd, fd in p.future_dates.items():
                if fd <= p.date or fd > SEALED_TEST_END:
                    raise RuntimeError(
                        f"Future exit date leak: {p.symbol} {p.date} +{hd}d -> {fd} > {SEALED_TEST_END}"
                    )
            if "hkex_options" in p.available_sources:
                hkex_panel_count += 1
        if hkex_panel_count == 0:
            raise RuntimeError("Zero blind panels have hkex_options source!")

        load_sec = time.perf_counter() - t0
        t_prep = time.perf_counter()
        universe = VerifyUniverse(panels, eval_dates, split="blind", allow_sealed=True)
        mfe_tables = build_intraday_mfe_tables(universe)
        prep_sec = time.perf_counter() - t_prep
    finally:
        if prev_unlock is None:
            os.environ.pop(SEALED_UNLOCK_ENV, None)
        else:
            os.environ[SEALED_UNLOCK_ENV] = prev_unlock

    print(
        f"[blind-v2] loaded {len(panels)} panels ({hkex_panel_count} with hkex_options) across "
        f"{len(eval_dates)} trading days ({eval_dates[0]}..{eval_dates[-1]}) "
        f"in {load_sec:.1f}s (prep {prep_sec:.1f}s)",
        flush=True,
    )

    results: list[dict[str, Any]] = []
    for idx, (cand_meta, spec) in enumerate(parsed_candidates):
        tc0 = time.perf_counter()
        trades = extract_trades(spec, universe)
        for td in trades.dates:
            if td < SEALED_TEST_START or td > SEALED_TEST_END:
                raise RuntimeError(f"Trade date leak for {spec.signal_id}: {td}")

        abs_lock = cand_meta["dev_locked_windows"].get("absolute")
        exc_lock = cand_meta["dev_locked_windows"].get("excess")
        method_a_abs = (
            evaluate_locked_window_board(
                "absolute", trades, tuple(int(x) for x in abs_lock["plateau_span_idx"]), universe,
                n_perm=n_perm, n_eff=n_eff, seed=seed + idx * 100 + 1,
            )
            if abs_lock and abs_lock.get("plateau_span_idx")
            else None
        )
        method_a_exc = (
            evaluate_locked_window_board(
                "excess", trades, tuple(int(x) for x in exc_lock["plateau_span_idx"]), universe,
                n_perm=n_perm, n_eff=n_eff, seed=seed + idx * 100 + 2,
            )
            if exc_lock and exc_lock.get("plateau_span_idx")
            else None
        )

        method_b = verify_signal(
            spec,
            universe,
            n_perm=n_perm,
            ledger_path=None,
            trial_count_override=n_eff,
            seed=seed + idx * 100 + 10,
        )
        method_b["grade_label"] = "final_grade"
        method_b["absolute"]["grade_label"] = "final_grade"
        method_b["excess"]["grade_label"] = "final_grade"

        mfe_stats = compute_candidate_mfe_stats(spec, universe, mfe_tables)
        rec = {
            "signal_id": spec.signal_id,
            "name": spec.name,
            "direction": cand_meta["direction"],
            "horizon_band": method_b["horizon_band"],
            "sources": list(spec.sources),
            "expr_hash": spec.expr_hash(),
            "spec": cand_meta["spec"],
            "dev_summary": cand_meta.get("dev_summary", {}),
            "method_a_locked_window": {
                "absolute": method_a_abs,
                "excess": method_a_exc,
            },
            "method_b_full_verify": method_b,
            "intraday_mfe": mfe_stats,
            "final_grade": int(method_b["best_grade"]),
            "final_board": method_b["best_board"],
            "passed_final_blind": bool(int(method_b["best_grade"]) >= 1),
            "elapsed_sec": round(time.perf_counter() - tc0, 2),
        }
        results.append(rec)
        print(
            f"  [{idx + 1}/{n_eff}] {spec.signal_id} ({rec['horizon_band']}): "
            f"n={trades.filled_count} d={len(set(trades.dates))} | "
            f"A_abs={method_a_abs['mean_0m_bp'] if method_a_abs else None}bp "
            f"(p={method_a_abs['p_adj'] if method_a_abs else None}) "
            f"A_exc={method_a_exc['mean_0m_bp'] if method_a_exc else None}bp "
            f"(p={method_a_exc['p_adj'] if method_a_exc else None}) | "
            f"B final_grade={method_b['best_grade']} "
            f"(abs={method_b['absolute']['grade']}, exc={method_b['excess']['grade']})",
            flush=True,
        )

    src_dir = Path(__file__).resolve().parent
    payload = {
        "schema_version": "signal_lab_final_blind_v2",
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
        },
        "protocol": {
            "n_candidates": n_eff,
            "n_eff": n_eff,
            "n_perm": n_perm,
            "cost_bp": COST_BP,
            "grade_label": "final_grade",
            "sealed_test_start_const": SEALED_TEST_START,
        },
        "fingerprints": {
            "frozen_candidates_lock_sha256": frozen_raw["lock_sha256"],
            "frozen_candidates_file_sha256": frozen_file_sha256,
            "hkex_dqe_raw_full_sha256": dqe_full_sha256,
            "verify_py_sha256": _sha256_file(src_dir / "verify.py"),
            "sources_py_sha256": _sha256_file(src_dir / "sources.py"),
            "hkex_dqe_py_sha256": _sha256_file(src_dir / "hkex_dqe.py"),
            "intraday_features_py_sha256": _sha256_file(src_dir / "intraday_features.py"),
            "diagnostics_py_sha256": _sha256_file(src_dir / "diagnostics.py"),
            "splits_py_sha256": _sha256_file(src_dir / "splits.py"),
            "signal_spec_py_sha256": _sha256_file(src_dir / "signal_spec.py"),
        },
        "summary": {
            "passed_count": sum(1 for r in results if r["passed_final_blind"]),
            "failed_count": sum(1 for r in results if not r["passed_final_blind"]),
            "passed_signal_ids": [r["signal_id"] for r in results if r["passed_final_blind"]],
            "failed_signal_ids": [r["signal_id"] for r in results if not r["passed_final_blind"]],
        },
        "results": results,
        "total_elapsed_sec": round(time.perf_counter() - t0, 2),
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    if force_overwrite:
        output_path.write_text(serialized, encoding="utf-8")
    else:
        with output_path.open("x", encoding="utf-8") as f:
            f.write(serialized)
    print(f"[blind-v2] wrote {output_path} in {payload['total_elapsed_sec']}s", flush=True)
    return payload


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="One-shot Final Blind Test v2 (2026-07-01 .. 2026-11-27).")
    ap.add_argument("--confirm-unseal-2026-07-01", action="store_true", dest="confirm_unseal")
    ap.add_argument("--frozen", default=str(DEFAULT_FROZEN_PATH))
    ap.add_argument("--data-dir", default=str(DEFAULT_DATA_ROOT))
    ap.add_argument("--cache-dir", default=str(DEFAULT_CACHE_DIR))
    ap.add_argument("--out", default=str(DEFAULT_OUTPUT_PATH))
    ap.add_argument("--n-perm", type=int, default=10000)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--seed", type=int, default=20260701)
    ap.add_argument("--force-overwrite", action="store_true")
    args = ap.parse_args(argv)

    run_final_blind_test(
        confirm_unseal=args.confirm_unseal,
        frozen_path=Path(args.frozen),
        data_root=Path(args.data_dir),
        cache_dir=Path(args.cache_dir),
        output_path=Path(args.out),
        n_perm=args.n_perm,
        workers=args.workers,
        seed=args.seed,
        force_overwrite=args.force_overwrite,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
