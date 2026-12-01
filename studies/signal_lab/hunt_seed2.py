"""Colab-only Seed 2 batch runner using the unchanged shared examiner."""
from __future__ import annotations

import argparse
import ast
from functools import lru_cache
import gc
import fcntl
import copy

import numpy as np
import hashlib
import json
import multiprocessing as mp
from pathlib import Path
import pickle
import time

from .signal_spec import SignalSpec, validate_signal_spec
from .sources import DEFAULT_CACHE_DIR, DEFAULT_DATA_ROOT
from .verify import HORIZONS, VerifyUniverse, verify_signal

_UNIVERSE = None


def read_specs(path):
    payload = json.loads(Path(path).read_text())
    rows = payload if isinstance(payload, list) else payload["specs"]
    specs = [SignalSpec.from_dict(row) for row in rows]
    for spec in specs:
        validate_signal_spec(spec)
        if set(spec.sources) - {"daily_bars", "intraday_bars"}:
            raise ValueError(f"Non-Seed2 source: {spec.signal_id}")
    if len({s.expr_hash() for s in specs}) != len(specs):
        raise ValueError("Duplicate expression hashes in candidate file")
    return specs


def record_key(row):
    return row["expr_hash"] + ":" + row.get("dataset_fingerprint", "legacy")


def assert_same(a, b):
    for field in ("abs_p_raw", "exc_p_raw", "abs_grade", "exc_grade"):
        if a[field] != b[field]:
            raise ValueError(f"Conflicting ledger/result {field} for {record_key(a)}")


def result_record(result, fingerprint):
    return {"expr_hash": result["expr_hash"], "dataset_fingerprint": fingerprint,
            "signal_id": result["signal_id"], "split": "dev",
            "abs_p_raw": result["absolute"]["p_raw"], "exc_p_raw": result["excess"]["p_raw"],
            "abs_grade": result["absolute"]["grade"], "exc_grade": result["excess"]["grade"]}


def append_attempt(path, result, fingerprint, batch_id):
    from datetime import datetime, timezone
    row = result_record(result, fingerprint)
    row.update(batch_id=batch_id, ts_utc=datetime.now(timezone.utc).isoformat())
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.seek(0)
        for line in stream:
            previous = json.loads(line)
            if record_key(previous) == record_key(row) and previous.get("batch_id") == batch_id:
                assert_same(previous, row)
                return
        stream.write(json.dumps(row) + "\n")
        stream.flush()


def read_ledger(paths, required=False):
    records = {}
    for path in paths:
        if not Path(path).is_file():
            if required:
                raise FileNotFoundError(path)
            continue
        with Path(path).open() as stream:
            for line in stream:
                if line.strip():
                    row = json.loads(line)
                    if row.get("expr_hash"):
                        key = record_key(row)
                        if key in records and row.get("dataset_fingerprint"):
                            assert_same(records[key], row)
                        records[key] = row
    return records


def bh_adjust(pvalues):
    """BH monotone q values, including every historical tested hypothesis."""
    ordered = sorted(pvalues, key=pvalues.get)
    adjusted = {}
    bound = 1.0
    for rank in range(len(ordered), 0, -1):
        key = ordered[rank - 1]
        bound = min(bound, pvalues[key] * len(ordered) / rank)
        adjusted[key] = bound
    return adjusted


def verifier_hash():
    return hashlib.sha256(Path(__file__).with_name("verify.py").read_bytes()).hexdigest()


def write_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))
    temporary.replace(path)


def prepare(args):
    started = time.monotonic()
    print(json.dumps({"stage": "loading", "memory_available_kb": memory_available()}), flush=True)
    from .seed2_panels import load_universe
    universe = load_universe(args.data_root, args.cache_dir, args.workers)
    gc.collect()
    args.prepared.parent.mkdir(parents=True, exist_ok=True)
    with args.prepared.open("wb") as stream:
        pickle.dump({"verify_sha256": verifier_hash(), "dataset_fingerprint": universe.dataset_fingerprint, "universe": universe}, stream, protocol=5)
    print(json.dumps({"stage": "prepared", "seconds": time.monotonic() - started,
                      "bytes": args.prepared.stat().st_size}), flush=True)


def memory_available():
    with open("/proc/meminfo") as stream:
        return next(int(line.split()[1]) for line in stream if line.startswith("MemAvailable:"))


def precompute_directions(spec, universe, block_size=128):
    """Evaluate bounded concatenated blocks, retaining every base/neighbor trigger."""
    from .signal_spec import evaluate_signal_vectorized
    from .verify import PARAM_PERTURB_PCT
    variants = [spec]
    for name, value in sorted(spec.params.items()):
        delta = abs(value) * PARAM_PERTURB_PCT if abs(value) > 1e-9 else 0.1
        for direction in (-1.0, 1.0):
            params = dict(spec.params)
            params[name] = value + direction * delta
            variants.append(spec.with_params(params))
    fields = validate_signal_spec(spec)
    caches = {tuple(sorted(variant.params.items())): {} for variant in variants}
    retained = []
    for offset in range(0, len(universe.prepared), block_size):
        block = universe.prepared[offset:offset + block_size]
        lengths = [len(prep.panel.closes) for prep in block]
        edges = np.cumsum([0] + lengths)
        features = {}
        for field in fields:
            features[field] = np.concatenate([
                prep.panel.features[field] if field in prep.panel.features else
                np.full(length, prep.panel.scalar_features.get(field, np.nan), dtype=np.float64)
                for prep, length in zip(block, lengths)
            ])
        eligible = [set(spec.sources).issubset(prep.panel.available_sources) for prep in block]
        any_variant = np.zeros(len(block), dtype=bool)
        for variant in variants:
            values = evaluate_signal_vectorized(variant, features, frozenset(spec.sources), int(edges[-1]))
            cache = caches[tuple(sorted(variant.params.items()))]
            for index, prep in enumerate(block):
                segment = values[edges[index]:edges[index + 1]]
                if eligible[index] and np.any(segment):
                    cache[id(prep.panel.features)] = segment
                    any_variant[index] = True
        retained.extend(prep for index, prep in enumerate(block) if any_variant[index])
    filtered = copy.copy(universe)
    filtered.prepared = retained
    return filtered, caches


def worker(task):
    spec_dict, trials, permutations, seed = task
    started = time.monotonic()
    spec = SignalSpec.from_dict(spec_dict)
    # Pure caches preserve the original examiner and numerical operations.
    from . import signal_spec as contract
    from . import verify as examiner
    if not hasattr(contract._validate_ast_expr, "cache_info"):
        contract._validate_ast_expr = lru_cache(maxsize=1024)(contract._validate_ast_expr)
        ast.parse = lru_cache(maxsize=1024)(ast.parse)
    filtered, direction_caches = precompute_directions(spec, _UNIVERSE)
    print(json.dumps({"stage": "directions_ready", "signal_id": spec.signal_id,
                      "panels_retained": len(filtered.prepared), "panels_total": len(_UNIVERSE.prepared),
                      "seconds": round(time.monotonic() - started, 3)}), flush=True)
    original_evaluate = examiner.evaluate_signal_vectorized
    zero_arrays = {}
    def cached_evaluate(candidate, features, sources, n_rows, scalar_features=None):
        key = tuple(sorted(candidate.params.items()))
        values = direction_caches[key].get(id(features))
        if values is not None:
            return values
        if n_rows not in zero_arrays:
            zero_arrays[n_rows] = np.zeros(n_rows, dtype=np.int8)
        return zero_arrays[n_rows]
    examiner.evaluate_signal_vectorized = cached_evaluate
    original_extract = examiner.extract_trades
    cache = {}
    def cached_extract(candidate, universe):
        key = candidate.expr_hash()
        if key not in cache:
            cache[key] = original_extract(candidate, universe)
        return cache[key]
    examiner.extract_trades = cached_extract
    try:
        result = verify_signal(spec, filtered, n_perm=permutations, ledger_path=None,
                               trial_count_override=trials, seed=seed)
    finally:
        examiner.extract_trades = original_extract
        examiner.evaluate_signal_vectorized = original_evaluate
    result["wall_seconds"] = round(time.monotonic() - started, 3)
    return result


def summary(results, ledger, planned, trial_count=None, fingerprint=None):
    # Untested predeclared candidates count as p=1 until their exact trial finishes.
    ledger = dict(ledger)
    for result in results:
        row = result_record(result, fingerprint)
        key = record_key(row)
        if key in ledger:
            assert_same(ledger[key], row)
        ledger[key] = row
    hashes = set(ledger) | {key + ":" + fingerprint for key in planned}
    adjusted = {}
    for board, field in (("absolute", "abs_p_raw"), ("excess", "exc_p_raw")):
        pvalues = {key: float(ledger.get(key, {}).get(field, 1.0)) for key in hashes}
        for index in range(max(0, (trial_count or 0) - len(pvalues))):
            pvalues[f"unattempted_budget_{index}"] = 1.0
        adjusted[board] = bh_adjust(pvalues)
    for result in results:
        for board in adjusted:
            result[board].pop("bh_q", None)
            result[board]["q_bh"] = adjusted[board][result["expr_hash"] + ":" + fingerprint]
    boards = {}
    for board in adjusted:
        boards[board] = sorted([
            {"signal_id": result["signal_id"], "expr_hash": result["expr_hash"],
             **result[board]} for result in results
        ], key=lambda row: (row["grade"], row["rank_score"], row["mean_0m_bp"] if row["mean_0m_bp"] is not None else -1e9), reverse=True)
    return {"verify_sha256": verifier_hash(), "dataset_fingerprint": fingerprint, "n_hypotheses": max(len(hashes), trial_count or 0),
            "historical_and_current_tested": len(ledger), "horizons": list(HORIZONS),
            "results": results, "leaderboards": boards,
            "bh_by_hash": adjusted}


def run(args):
    global _UNIVERSE
    batch_id = args.batch_id or args.output.name
    specs = read_specs(args.specs)
    planned_specs = read_specs(args.planned_specs) if args.planned_specs else specs
    planned = {s.expr_hash() for s in planned_specs}
    if not {s.expr_hash() for s in specs} <= planned:
        raise ValueError("Run candidates must all occur in planned-specs")
    ledger_paths = list(args.history) + [args.ledger]
    historical = read_ledger(ledger_paths)
    trials = max(len(set(historical) | planned), len(read_ledger(args.history, required=True)) + args.trial_budget)
    if args.n_perm != 10000:
        raise ValueError("Exact hunt trials require 10000 permutations")
    print(json.dumps({"stage": "unpickle", "memory_available_kb": memory_available(),
                      "trials": trials, "candidates": len(specs)}), flush=True)
    if args.prepared:
        with args.prepared.open("rb") as stream:
            prepared = pickle.load(stream)
        if prepared["verify_sha256"] != verifier_hash():
            raise ValueError("Prepared universe belongs to a different verify.py")
        prepared_fingerprint = prepared.get("dataset_fingerprint")
        _UNIVERSE = prepared["universe"]
        del prepared
    else:
        from .seed2_panels import load_universe
        _UNIVERSE = load_universe(args.data_root, args.cache_dir, args.workers)
    if _UNIVERSE.split != "dev":
        raise ValueError("Only the development split is permitted")
    fingerprint = getattr(_UNIVERSE, "dataset_fingerprint", None)
    if not fingerprint or len(fingerprint) != 64:
        raise ValueError("Prepared universe lacks a full dataset/feature fingerprint")
    if args.prepared:
        from .seed2_panels import dataset_fingerprint
        if prepared_fingerprint != fingerprint or fingerprint != dataset_fingerprint(args.data_root):
            raise ValueError("Prepared fingerprint does not match current dataset/features")
    trials = max(len(set(historical) | {key + ":" + fingerprint for key in planned}),
                 len(read_ledger(args.history, required=True)) + args.trial_budget)
    gc.collect()
    gc.freeze()
    print(json.dumps({"stage": "verifying", "panels": len(_UNIVERSE.prepared),
                      "workers": args.workers, "horizons": len(HORIZONS)}), flush=True)
    results = []
    if args.output.exists():
        checkpoint = json.loads(args.output.read_text())
        if checkpoint.get("batch_id", batch_id) != batch_id:
            raise ValueError("Checkpoint belongs to another batch")
        if checkpoint.get("dataset_fingerprint") != fingerprint:
            raise ValueError("Checkpoint dataset/feature fingerprint mismatch")
        if checkpoint["verify_sha256"] != verifier_hash() or checkpoint["n_perm"] != args.n_perm:
            raise ValueError("Checkpoint verifier or permutation count mismatch")
        if checkpoint["n_hypotheses"] != trials:
            raise ValueError("Checkpoint trial denominator mismatch")
        allowed = {s.expr_hash() for s in specs}
        results = checkpoint["results"]
        if any(result["expr_hash"] not in allowed for result in results):
            raise ValueError("Checkpoint contains candidates outside this wave")
        for result in results:
            append_attempt(args.ledger, result, fingerprint, batch_id)
    completed = {result["expr_hash"] for result in results}
    # Stable seeds across subsets/waves; no candidate's seed depends on finish order.
    tasks = [(s.to_dict(), trials, args.n_perm, int(s.expr_hash()[:8], 16))
             for s in specs if s.expr_hash() not in completed]
    print(json.dumps({"stage": "resuming", "completed": len(completed), "remaining": len(tasks)}), flush=True)
    started = time.monotonic()
    with mp.get_context("fork").Pool(processes=args.workers) as pool:
        for result in pool.imap_unordered(worker, tasks, chunksize=1):
            append_attempt(args.ledger, result, fingerprint, batch_id)
            results.append(result)
            results.sort(key=lambda row: next(i for i, s in enumerate(specs) if s.expr_hash() == row["expr_hash"]))
            payload = summary(results, read_ledger(ledger_paths), planned, trials, fingerprint)
            payload.update(batch_id=batch_id, n_perm=args.n_perm, workers=args.workers, elapsed_seconds=time.monotonic() - started)
            write_json(args.output, payload)
            print(json.dumps({"stage": "verified", "completed": len(results), "total": len(specs),
                              "signal_id": result["signal_id"], "seconds": result["wall_seconds"],
                              "absolute": result["absolute"]["grade"], "excess": result["excess"]["grade"]}), flush=True)


def aggregate(args):
    ledger = read_ledger(list(args.history) + [args.ledger], required=True)
    current = read_ledger([args.ledger], required=True)
    fingerprint = None
    results_by_hash = {}
    for path in args.results:
        payload = json.loads(path.read_text())
        candidate_fingerprint = payload.get("dataset_fingerprint")
        if not candidate_fingerprint or len(candidate_fingerprint) != 64:
            raise ValueError("Result lacks dataset/feature fingerprint")
        if fingerprint is not None and candidate_fingerprint != fingerprint:
            raise ValueError("Cannot aggregate different datasets/features")
        fingerprint = candidate_fingerprint
        if payload["verify_sha256"] != verifier_hash():
            raise ValueError(f"Verifier mismatch: {path}")
        for result in payload["results"]:
            row = result_record(result, fingerprint)
            if record_key(row) not in current:
                raise ValueError("Result missing from current ledger")
            assert_same(current[record_key(row)], row)
            if result["expr_hash"] in results_by_hash:
                assert_same(result_record(results_by_hash[result["expr_hash"]], fingerprint), row)
            results_by_hash[result["expr_hash"]] = result
    trials = max(len(ledger), len(read_ledger(args.history, required=True)) + args.trial_budget)
    results = list(results_by_hash.values())
    for result in results:
        for board in ("absolute", "excess"):
            count = result[board].get("n_trials_correction")
            if count is not None and count != trials:
                raise ValueError("Different trial denominator; rerun exact verifier with frozen budget")
    payload = summary(results, ledger, set(results_by_hash), trials, fingerprint)
    payload.update(n_perm=10000, trial_budget=args.trial_budget)
    write_json(args.output, payload)
    print(json.dumps({"stage": "aggregated", "results": len(results), "n_hypotheses": trials}), flush=True)


def self_test():
    """Synthetic-only parity against the original examiner and neighborhood extraction."""
    from .tests.test_signal_lab import _build_synthetic_universe
    from .verify import extract_trades
    from .signal_spec import evaluate_signal_vectorized
    global _UNIVERSE
    _UNIVERSE = _build_synthetic_universe(mode="true_edge", n_days=18, n_syms=6, n_bars=100)
    spec = SignalSpec(signal_id="parity", name="Parity", description="Synthetic parity",
                      sources=("intraday_bars",), long_expr="m5_vol_ratio > threshold",
                      short_expr="", params={"threshold": 2.0})
    filtered, cache = precompute_directions(spec, _UNIVERSE, block_size=7)
    for threshold in (1.8, 2.0, 2.2):
        variant = spec.with_params({"threshold": threshold})
        for prep in _UNIVERSE.prepared:
            panel = prep.panel
            expected = evaluate_signal_vectorized(variant, panel.features, panel.available_sources,
                                                 len(panel.closes), scalar_features=panel.scalar_features)
            actual = cache[tuple(sorted(variant.params.items()))].get(id(panel.features), np.zeros(len(panel.closes), dtype=np.int8))
            np.testing.assert_array_equal(actual, expected)
        full = extract_trades(variant, _UNIVERSE)
        reduced = extract_trades(variant, filtered)
        assert full.symbols == reduced.symbols and full.total_triggers == reduced.total_triggers
        np.testing.assert_array_equal(full.abs_net_0m, reduced.abs_net_0m)
    direct = verify_signal(spec, _UNIVERSE, n_perm=10000, ledger_path=None,
                           trial_count_override=90, seed=42)
    fast = worker((spec.to_dict(), 90, 10000, 42))
    fast.pop("wall_seconds")
    assert direct == fast, "Cached batch examiner differs from direct examiner"
    assert bh_adjust({"a": 0.01, "b": 0.04, "c": 0.03}) == {"b": 0.04, "c": 0.04, "a": 0.03}
    print("PASS synthetic direction, neighbor, full-result and BH parity", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("self-test")
    combined = sub.add_parser("aggregate")
    combined.add_argument("--results", type=Path, nargs="+", required=True)
    combined.add_argument("--history", type=Path, action="append", default=[])
    combined.add_argument("--ledger", type=Path, required=True)
    combined.add_argument("--output", type=Path, required=True)
    combined.add_argument("--trial-budget", type=int, default=90)
    prep = sub.add_parser("prep")
    prep.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    prep.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    prep.add_argument("--prepared", type=Path, required=True)
    prep.add_argument("--workers", type=int, default=8)
    batch = sub.add_parser("run")
    batch.add_argument("--batch-id", help="Stable ledger attempt identifier (defaults to output filename)")
    batch.add_argument("--prepared", type=Path)
    batch.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    batch.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    batch.add_argument("--specs", type=Path, required=True)
    batch.add_argument("--planned-specs", type=Path)
    batch.add_argument("--history", type=Path, action="append", default=[])
    batch.add_argument("--ledger", type=Path, required=True)
    batch.add_argument("--output", type=Path, required=True)
    batch.add_argument("--trial-budget", type=int, default=90)
    batch.add_argument("--workers", type=int, default=8)
    batch.add_argument("--n-perm", type=int, default=10000)
    args = parser.parse_args()
    if args.command == "self-test":
        self_test()
    elif args.command == "aggregate":
        aggregate(args)
    elif args.command == "prep":
        prepare(args)
    else:
        run(args)


if __name__ == "__main__":
    main()
