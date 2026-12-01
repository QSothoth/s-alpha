#!/usr/bin/env python3
"""One-shot Final Blind Test Runner (2026-08-15 .. 2026-11-27 · Signal Lab v1).

Strict anti-leakage & immutability protocol:
- Requires explicit `--confirm-unseal-2026-08-15` switch; default SealedTestAccessError
  locks in sources.py remain completely intact.
- Loads ONLY the 4 pre-frozen candidates from `frozen_blind_candidates.json` and verifies
  both `lock_sha256` and every individual `expr_hash` before touching sealed data.
- Historical rows <= 2026-08-14 are used strictly for causal rolling warmup (MAs, 15d
  medians, T-1 prev_close). Evaluation panels and triggers are strictly restricted to
  2026-08-15 .. 2026-11-27, and any exit beyond 2026-11-27 remains strictly NaN.
- Evaluates two honest views with 10,000 same-(date, minute) pool permutations, 12 bp
  round-trip HK cost, and n_eff = 4:
    * Method A: Zero window-selection bias — evaluates each candidate strictly on its
      pre-locked dev plateau window (single-window permutation p_raw & 4-way Sidak p_adj_4).
    * Method B: Full unmodified verify.py 15-horizon dual-board grading (IS-only purged
      CSCV, +-10% neighborhood survival, 10,000-draw Westfall-Young max-plateau test,
      n_eff = 4, grade_label = "final_grade").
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

from studies.signal_lab.hunt_seed1 import (
    build_intraday_mfe_tables,
    compute_candidate_mfe_stats,
)
from studies.signal_lab.signal_spec import SignalSpec, validate_signal_spec
from studies.signal_lab.sources import (
    DEFAULT_CACHE_DIR,
    DEFAULT_DATA_ROOT,
    SEALED_TEST_START,
    SEALED_UNLOCK_ENV,
    SEALED_UNLOCK_TOKEN,
    SealedTestAccessError,
    load_dev_panels,
)
from studies.signal_lab.verify import (
    COST_BP,
    COST_RATE,
    FLOAT_TIE_EPS,
    HORIZONS,
    ExtractedTrades,
    VerifyUniverse,
    _leave_one_out_checks,
    _profit_factor,
    extract_trades,
    verify_signal,
)

BLIND_START = "2026-08-15"
BLIND_END = "2026-11-27"
DEFAULT_FROZEN_PATH = Path(__file__).resolve().parent / "frozen_blind_candidates.json"
DEFAULT_OUTPUT_PATH = Path(__file__).resolve().parent / "reports" / "final_blind_test.json"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_and_load_frozen_candidates(path: Path) -> tuple[dict[str, Any], list[tuple[dict[str, Any], SignalSpec]], str]:
    """Load frozen_blind_candidates.json and assert SHA-256 lock + per-signal expr_hash."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    cands = raw.get("candidates", [])
    if len(cands) != 4:
        raise ValueError(f"Expected exactly 4 frozen candidates, got {len(cands)}")

    canonical_lock = [
        {
            "signal_id": c["signal_id"],
            "spec": c["spec"],
            "dev_locked_windows": c["dev_locked_windows"],
        }
        for c in cands
    ]
    recomputed_lock = hashlib.sha256(
        json.dumps(canonical_lock, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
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


def _locked_window_permutation_pvalue(
    obs_mean: float,
    dates: Sequence[str],
    minute_slots: Sequence[int],
    directions: np.ndarray,
    span: tuple[int, int],
    universe: VerifyUniverse,
    board: str,
    *,
    n_perm: int,
    seed: int,
) -> float:
    """Zero-window-selection-bias same-(date, minute) permutation p-value on ONE pre-locked span."""
    a, b = span
    m = len(dates)
    if m == 0 or n_perm <= 0 or not math.isfinite(obs_mean):
        return 1.0

    rng = np.random.default_rng(seed)
    perm_sum = np.zeros(n_perm, dtype=np.float64)
    perm_cnt = np.zeros(n_perm, dtype=np.int32)

    for i in range(m):
        key = (dates[i], minute_slots[i])
        mat = universe.pool_0m_matrix.get(key)
        if mat is None or len(mat) == 0:
            continue
        k = len(mat)
        d_val = float(directions[i])
        sub = mat[:, a:b + 1].astype(np.float64)
        if board == "excess":
            pm = universe.pool_0m_mean[key][a:b + 1].astype(np.float64)
            signed = d_val * (sub - pm[None, :]) - COST_RATE
        else:
            signed = d_val * sub - COST_RATE
        with np.errstate(invalid="ignore"):
            stock_span_mean = np.nanmean(signed, axis=1)  # (k,)

        idx = rng.integers(0, k, size=n_perm) if k > 1 else np.zeros(n_perm, dtype=np.int64)
        drawn = stock_span_mean[idx]
        fin = np.isfinite(drawn)
        perm_cnt += fin
        perm_sum += np.where(fin, drawn, 0.0)

    with np.errstate(divide="ignore", invalid="ignore"):
        perm_means = np.where(perm_cnt > 0, perm_sum / perm_cnt, -1e18)

    ge_count = int(np.sum(perm_means >= obs_mean - FLOAT_TIE_EPS))
    return float((1 + ge_count) / (1 + n_perm))


def evaluate_locked_window_board(
    board: str,
    trades: ExtractedTrades,
    span: tuple[int, int],
    universe: VerifyUniverse,
    *,
    n_perm: int,
    n_eff: int,
    seed: int,
) -> dict[str, Any]:
    """Method A: evaluate trades strictly on the pre-locked dev plateau span [a, b]."""
    a, b = span
    window_label = f"{HORIZONS[a]}..{HORIZONS[b]}"
    net_0m = trades.abs_net_0m if board == "absolute" else trades.exc_net_0m
    net_2m = trades.abs_net_2m if board == "absolute" else trades.exc_net_2m
    active_days = len(set(trades.dates))

    per_horizon: list[dict[str, Any]] = []
    for hi in range(a, b + 1):
        col0 = net_0m[:, hi] if len(net_0m) > 0 else np.array([])
        col2 = net_2m[:, hi] if len(net_2m) > 0 else np.array([])
        m0_mask = np.isfinite(col0)
        v0_h = col0[m0_mask]
        if len(v0_h) > 0:
            c2_cons = np.where(np.isfinite(col2[m0_mask]), col2[m0_mask], -COST_RATE)
            per_horizon.append({
                "horizon": HORIZONS[hi],
                "n_0m": int(len(v0_h)),
                "mean_0m_bp": round(float(np.mean(v0_h)) * 10000.0, 2),
                "mean_2m_bp": round(float(np.mean(c2_cons)) * 10000.0, 2),
                "win_rate": round(float(np.mean(v0_h > 0.0)), 4),
            })
        else:
            per_horizon.append({
                "horizon": HORIZONS[hi],
                "n_0m": 0,
                "mean_0m_bp": None,
                "mean_2m_bp": None,
                "win_rate": None,
            })

    if trades.filled_count == 0:
        return {
            "board": board,
            "locked_window": window_label,
            "locked_span_idx": [a, b],
            "n_triggers": trades.total_triggers,
            "n_trades": 0,
            "n_trades_with_label": 0,
            "active_days": 0,
            "unfillable_rate": round(trades.unfillable_rate, 4),
            "delay_fill_rate": 0.0,
            "mean_0m_bp": None,
            "mean_2m_bp": None,
            "delay_retention": 0.0,
            "profit_factor": 0.0,
            "win_rate": 0.0,
            "excl_top_sym_ok": False,
            "excl_top_sym_bp": None,
            "excl_top_day_ok": False,
            "excl_top_day_bp": None,
            "p_raw": 1.0,
            "p_adj_4": 1.0,
            "per_horizon": per_horizon,
        }

    sub0 = net_0m[:, a:b + 1]
    sub2 = net_2m[:, a:b + 1]
    fin0 = np.isfinite(sub0)
    sub2_cons = np.where(np.isfinite(sub2), sub2, -COST_RATE)
    sub2_cons = np.where(fin0, sub2_cons, np.nan)
    with np.errstate(invalid="ignore"):
        tr_0m = np.nanmean(sub0, axis=1)
        tr_2m_cons = np.nanmean(sub2_cons, axis=1)

    mask0 = np.isfinite(tr_0m)
    v0 = tr_0m[mask0]
    v2_cons = tr_2m_cons[mask0]
    n_cells_0 = int(np.sum(fin0))
    n_cells_2 = int(np.sum(fin0 & np.isfinite(sub2)))
    delay_fill_rate = float(n_cells_2 / max(1, n_cells_0))

    if len(v0) == 0:
        return {
            "board": board,
            "locked_window": window_label,
            "locked_span_idx": [a, b],
            "n_triggers": trades.total_triggers,
            "n_trades": trades.filled_count,
            "n_trades_with_label": 0,
            "active_days": active_days,
            "unfillable_rate": round(trades.unfillable_rate, 4),
            "delay_fill_rate": round(delay_fill_rate, 4),
            "mean_0m_bp": None,
            "mean_2m_bp": None,
            "delay_retention": 0.0,
            "profit_factor": 0.0,
            "win_rate": 0.0,
            "excl_top_sym_ok": False,
            "excl_top_sym_bp": None,
            "excl_top_day_ok": False,
            "excl_top_day_bp": None,
            "p_raw": 1.0,
            "p_adj_4": 1.0,
            "per_horizon": per_horizon,
        }

    mean0 = float(np.mean(v0))
    mean2 = float(np.mean(v2_cons))
    delay_ret = (mean2 / mean0) if mean0 > 1e-12 else 0.0
    pf = _profit_factor(v0)
    win_rate = float(np.mean(v0 > 0.0))
    ex_sym_ok, mean_ex_sym, ex_day_ok, mean_ex_day = _leave_one_out_checks(
        tr_0m, trades.symbols, trades.dates
    )

    p_raw = _locked_window_permutation_pvalue(
        mean0,
        trades.dates,
        trades.minute_slots,
        trades.directions,
        span,
        universe,
        board,
        n_perm=n_perm,
        seed=seed,
    )
    p_adj_4 = min(1.0, 1.0 - (1.0 - p_raw) ** max(1, n_eff))

    return {
        "board": board,
        "locked_window": window_label,
        "locked_span_idx": [a, b],
        "n_triggers": trades.total_triggers,
        "n_trades": trades.filled_count,
        "n_trades_with_label": int(len(v0)),
        "active_days": active_days,
        "unfillable_rate": round(trades.unfillable_rate, 4),
        "delay_fill_rate": round(delay_fill_rate, 4),
        "mean_0m_bp": round(mean0 * 10000.0, 2),
        "mean_2m_bp": round(mean2 * 10000.0, 2),
        "delay_retention": round(delay_ret, 4),
        "profit_factor": round(pf, 3),
        "win_rate": round(win_rate, 4),
        "excl_top_sym_ok": ex_sym_ok,
        "excl_top_sym_bp": round(mean_ex_sym * 10000.0, 2),
        "excl_top_day_ok": ex_day_ok,
        "excl_top_day_bp": round(mean_ex_day * 10000.0, 2),
        "p_raw": round(p_raw, 5),
        "p_adj_4": round(p_adj_4, 5),
        "per_horizon": per_horizon,
    }


def _evaluate_intraday_focus(
    trades: ExtractedTrades,
    universe: VerifyUniverse,
    *,
    n_perm: int,
    seed: int,
) -> dict[str, Any]:
    """Detailed intraday (60m, 90m, 120m, 180m, close) stats + single-horizon p_raw for 120m/close."""
    focus_horizons = ("60m", "90m", "120m", "180m", "close")
    out: dict[str, Any] = {"absolute": {}, "excess": {}}
    for b_idx, board in enumerate(("absolute", "excess")):
        net_0m = trades.abs_net_0m if board == "absolute" else trades.exc_net_0m
        net_2m = trades.abs_net_2m if board == "absolute" else trades.exc_net_2m
        for h_idx, h_name in enumerate(focus_horizons):
            hi = HORIZONS.index(h_name)
            col0 = net_0m[:, hi] if len(net_0m) > 0 else np.array([])
            col2 = net_2m[:, hi] if len(net_2m) > 0 else np.array([])
            mask0 = np.isfinite(col0)
            v0 = col0[mask0]
            if len(v0) == 0:
                out[board][h_name] = {
                    "n_0m": 0, "mean_0m_bp": None, "mean_2m_bp": None, "win_rate": None, "p_raw": 1.0,
                }
                continue
            c2_cons = np.where(np.isfinite(col2[mask0]), col2[mask0], -COST_RATE)
            m0 = float(np.mean(v0))
            m2 = float(np.mean(c2_cons))
            entry: dict[str, Any] = {
                "n_0m": int(len(v0)),
                "mean_0m_bp": round(m0 * 10000.0, 2),
                "mean_2m_bp": round(m2 * 10000.0, 2),
                "win_rate": round(float(np.mean(v0 > 0.0)), 4),
            }
            if h_name in ("120m", "close"):
                entry["p_raw"] = round(
                    _locked_window_permutation_pvalue(
                        m0, trades.dates, trades.minute_slots, trades.directions,
                        (hi, hi), universe, board, n_perm=n_perm, seed=seed + b_idx * 50 + h_idx,
                    ),
                    5,
                )
            out[board][h_name] = entry
    return out


def run_final_blind_test(
    *,
    confirm_unseal: bool,
    frozen_path: Path = DEFAULT_FROZEN_PATH,
    data_root: Path = DEFAULT_DATA_ROOT,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    output_path: Path = DEFAULT_OUTPUT_PATH,
    n_perm: int = 10000,
    workers: int = 8,
    seed: int = 20260815,
    force_overwrite: bool = False,
) -> dict[str, Any]:
    if not confirm_unseal:
        raise SealedTestAccessError(
            "Final blind test is SEALED. Pass --confirm-unseal-2026-08-15 ONLY after explicit user authorization."
        )
    if output_path.is_file() and not force_overwrite:
        raise FileExistsError(
            f"Final blind output already exists at {output_path}. "
            "One-shot blind test refuses to overwrite existing results without --force-overwrite."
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
            start_date=BLIND_START,
            end_date=BLIND_END,
            split="blind",
            allow_sealed=True,
            workers=workers,
        )

        # Hard runtime causality assertions (fail loud on ANY leakage)
        if not eval_dates:
            raise RuntimeError(f"No evaluation dates found in blind window {BLIND_START}..{BLIND_END}")
        if min(eval_dates) < BLIND_START or max(eval_dates) > BLIND_END:
            raise RuntimeError(f"eval_dates out of bounds: {min(eval_dates)}..{max(eval_dates)}")
        hkex_panel_count = 0
        for p in panels:
            if p.date < BLIND_START or p.date > BLIND_END:
                raise RuntimeError(f"Panel date out of blind bounds: {p.symbol} {p.date}")
            for hd, fd in p.future_dates.items():
                if fd <= p.date or fd > BLIND_END:
                    raise RuntimeError(
                        f"Future exit date leak: {p.symbol} {p.date} +{hd}d -> {fd} > {BLIND_END}"
                    )
            if "hkex_options" in p.available_sources:
                hkex_panel_count += 1
        if hkex_panel_count == 0:
            raise RuntimeError("Zero blind panels have hkex_options source! Check hkex_dqe_raw_full.json.gz.")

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
        f"[blind] loaded {len(panels)} panels ({hkex_panel_count} with hkex_options) across "
        f"{len(eval_dates)} trading days ({eval_dates[0]}..{eval_dates[-1]}) "
        f"in {load_sec:.1f}s (prep {prep_sec:.1f}s)",
        flush=True,
    )

    results: list[dict[str, Any]] = []
    for idx, (cand_meta, spec) in enumerate(parsed_candidates):
        tc0 = time.perf_counter()
        trades = extract_trades(spec, universe)
        # Double-check every extracted trade date is strictly inside BLIND_START..BLIND_END
        for td in trades.dates:
            if td < BLIND_START or td > BLIND_END:
                raise RuntimeError(f"Trade date leak for {spec.signal_id}: {td}")

        abs_span = tuple(int(x) for x in cand_meta["dev_locked_windows"]["absolute"]["plateau_span_idx"])
        exc_span = tuple(int(x) for x in cand_meta["dev_locked_windows"]["excess"]["plateau_span_idx"])

        method_a_abs = evaluate_locked_window_board(
            "absolute", trades, abs_span, universe,
            n_perm=n_perm, n_eff=n_eff, seed=seed + idx * 100 + 1,
        )
        method_a_exc = evaluate_locked_window_board(
            "excess", trades, exc_span, universe,
            n_perm=n_perm, n_eff=n_eff, seed=seed + idx * 100 + 2,
        )

        # Method B: unmodified full verify.py 15-horizon dual-board grading (n_eff=4, grade_label="final_grade")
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
        intraday_focus = _evaluate_intraday_focus(
            trades, universe, n_perm=n_perm, seed=seed + idx * 100 + 30
        )

        rec = {
            "signal_id": spec.signal_id,
            "name": spec.name,
            "direction": cand_meta["direction"],
            "sources": list(spec.sources),
            "expr_hash": spec.expr_hash(),
            "spec": cand_meta["spec"],
            "dev_summary": cand_meta["dev_summary"],
            "method_a_locked_window": {
                "absolute": method_a_abs,
                "excess": method_a_exc,
            },
            "method_b_full_verify": method_b,
            "intraday_focus": intraday_focus,
            "intraday_mfe": mfe_stats,
            "final_grade": int(method_b["best_grade"]),
            "final_board": method_b["best_board"],
            "passed_final_blind": bool(int(method_b["best_grade"]) >= 1),
            "elapsed_sec": round(time.perf_counter() - tc0, 2),
        }
        results.append(rec)
        print(
            f"  [{idx + 1}/4] {spec.signal_id}: trades={trades.filled_count} days={len(set(trades.dates))} | "
            f"MethodA abs={method_a_abs['mean_0m_bp']}bp (p_raw={method_a_abs['p_raw']}, p4={method_a_abs['p_adj_4']}) "
            f"exc={method_a_exc['mean_0m_bp']}bp (p_raw={method_a_exc['p_raw']}, p4={method_a_exc['p_adj_4']}) | "
            f"MethodB final_grade={method_b['best_grade']} ({method_b['best_board']}, "
            f"abs_g={method_b['absolute']['grade']}, exc_g={method_b['excess']['grade']})",
            flush=True,
        )

    src_dir = Path(__file__).resolve().parent
    payload = {
        "schema_version": "signal_lab_final_blind_v1",
        "run_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "one_shot_unsealed": True,
        "blind_window": {
            "start_date": BLIND_START,
            "end_date": BLIND_END,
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
    print(f"[blind] wrote {output_path} in {payload['total_elapsed_sec']}s", flush=True)
    return payload


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="One-shot Final Blind Test (2026-08-15 .. 2026-11-27).")
    ap.add_argument(
        "--confirm-unseal-2026-08-15",
        action="store_true",
        dest="confirm_unseal",
        help="Explicit authorization flag required to unseal 2026-08-15..2026-11-27 blind holdout.",
    )
    ap.add_argument("--frozen", default=str(DEFAULT_FROZEN_PATH))
    ap.add_argument("--data-dir", default=str(DEFAULT_DATA_ROOT))
    ap.add_argument("--cache-dir", default=str(DEFAULT_CACHE_DIR))
    ap.add_argument("--out", default=str(DEFAULT_OUTPUT_PATH))
    ap.add_argument("--n-perm", type=int, default=10000)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--seed", type=int, default=20260815)
    ap.add_argument("--force-overwrite", action="store_true", help="Allow overwriting an existing blind output file.")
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
