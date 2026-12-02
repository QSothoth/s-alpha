"""Unit tests for evaluator-only write-once blind_eval_v3.py (Signal Lab v3)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest

import numpy as np

from studies.signal_lab.blind_eval_v3 import (
    EXPECTED_LOCK_SHA256_V3,
    build_arg_parser,
    compute_candidates_lock_sha256_v3,
    evaluate_locked_vehicles_v3,
    extract_best_track_within_p,
    run_final_blind_test_v3,
    verify_and_load_frozen_candidates_v3,
)
from studies.signal_lab.signal_spec import SignalSpec
from studies.signal_lab.sources import DayPanel
from studies.signal_lab.splits import SEALED_UNLOCK_ENV, SEALED_UNLOCK_TOKEN, SealedTestAccessError
from studies.signal_lab.verify_v3 import VerifyUniverseV3, extract_trades_v3


def _make_panel(symbol: str, day: str, prices: list[float]) -> DayPanel:
    n = len(prices)
    p_arr = np.array(prices, dtype=np.float64)
    tks = tuple(f"{day} {9 + (31 + i) // 60:02d}:{(31 + i) % 60:02d}:00" for i in range(n))
    return DayPanel(
        symbol=symbol,
        date=day,
        time_keys=tks,
        opens=p_arr.copy(),
        highs=p_arr * 1.002,
        lows=p_arr * 0.998,
        closes=p_arr.copy(),
        volumes=np.full(n, 10000.0, dtype=np.float32),
        atr_pct=0.05,
        features={
            "m1_break_hi_15": np.array([1.0 if i == 5 else 0.0 for i in range(n)], dtype=np.float64),
            "intra_min_of_day": np.arange(n, dtype=np.float64),
        },
        available_sources=frozenset({"intraday_bars"}),
        future_closes={},
        future_dates={},
        scalar_features={"vol_iv": 0.35},
    )


class TestBlindEvalV3(unittest.TestCase):
    def test_unseal_flag_exact_no_abbrev_and_lock_marker_refused(self) -> None:
        # Must reject abbreviated --conf (allow_abbrev=False)
        ap = build_arg_parser()
        with self.assertRaises(SystemExit):
            ap.parse_args(["--conf"])
        with self.assertRaises(SystemExit):
            ap.parse_args(["--force-overwrite"])

        with self.assertRaises(SealedTestAccessError):
            run_final_blind_test_v3(confirm_unseal=False)

        with self.assertRaises(ValueError):
            run_final_blind_test_v3(confirm_unseal=True, strict_official=True, expected_dqe_sha256=None)

        with tempfile.TemporaryDirectory() as td:
            out_p = Path(td) / "existing_v3.json"
            out_p.write_text("{}\n", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                run_final_blind_test_v3(confirm_unseal=True, output_path=out_p)

            # Canonical lock marker blocks EVEN a different --out filename!
            out_p2 = Path(td) / "different_name_v3.json"
            canon_lock = Path(td) / f".blind_v3_run_{EXPECTED_LOCK_SHA256_V3[:16]}_2026-07-01_2026-11-27.lock"
            canon_lock.write_text("{}\n", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                run_final_blind_test_v3(confirm_unseal=True, output_path=out_p2)

    def test_extract_best_track_within_p_reads_real_verify_v3_keys(self) -> None:
        # Regression test for Codex Pre-Blind Finding #1: read p_qual / eod_p_*_adj2, never stale p_val!
        mb_stock = {
            "signal_id": "s_stock",
            "passed": True,
            "best_track": "intraday_stock",
            "tracks": {
                "intraday_stock": {"passed": True, "p_qual": 0.0004},
                "sparse_burst": {"passed": False, "vehicle": "burst:eod_3pct"},
            },
            "option_burst": {"eod_p_3pct_adj2": 0.04, "eod_p_5pct_adj2": 0.2},
        }
        p, src = extract_best_track_within_p(mb_stock)
        self.assertAlmostEqual(p, 0.0004)
        self.assertEqual(src, "intraday_stock:p_qual")

        mb_burst = {
            "signal_id": "s_burst",
            "passed": True,
            "best_track": "sparse_burst",
            "tracks": {
                "intraday_stock": {"passed": False, "p_qual": 0.5},
                "sparse_burst": {"passed": True, "vehicle": "burst:eod_5pct"},
            },
            "option_burst": {"eod_p_3pct_adj2": 0.01, "eod_p_5pct_adj2": 0.0008},
        }
        pb, srcb = extract_best_track_within_p(mb_burst)
        self.assertAlmostEqual(pb, 0.0008)
        self.assertEqual(srcb, "sparse_burst:eod_p_5pct_adj2")

        # Missing field on a passing track MUST raise KeyError
        bad_mb = {
            "signal_id": "s_bad",
            "passed": True,
            "best_track": "watch_high_freq",
            "tracks": {"watch_high_freq": {"passed": True}},
            "option_burst": {},
        }
        with self.assertRaises(KeyError):
            extract_best_track_within_p(bad_mb)

    def test_frozen_v3_lock_tamper_pinned_digest_and_vehicle_validation(self) -> None:
        # Also verify the real checked-in frozen manifest matches the pinned digest!
        real_manifest = Path(__file__).resolve().parents[1] / "frozen_candidates_v3.json"
        if real_manifest.is_file():
            raw_real, parsed_real, _ = verify_and_load_frozen_candidates_v3(
                real_manifest, expected_lock_sha256=EXPECTED_LOCK_SHA256_V3
            )
            self.assertEqual(len(parsed_real), 6)
            self.assertEqual(raw_real["lock_sha256"], EXPECTED_LOCK_SHA256_V3)

        spec = SignalSpec(
            signal_id="v3_s1",
            name="Test v3 Sig",
            description="Test",
            sources=("intraday_bars",),
            long_expr="m1_break_hi_15 >= min_flag",
            params={"min_flag": 1.0},
            metadata={"horizon_band": "scalp", "family": "seed2_watch"},
        )
        cand = {
            "signal_id": "v3_s1",
            "direction": "long",
            "spec": spec.to_dict(),
            "dev_locked_vehicles": {
                "best_track": "watch_high_freq",
                "primary_stock_kind": "horizon",
                "primary_stock_key": "15m",
                "primary_burst_threshold": "3pct",
                "primary_option_sim_preset": "dte0_otm1pct_tp30_sl15",
            },
        }
        manifest = {
            "schema_version": "signal_lab_frozen_v3",
            "lock_sha256": compute_candidates_lock_sha256_v3([cand]),
            "candidates": [cand],
        }
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "frozen_v3.json"
            fp.write_text(json.dumps(manifest), encoding="utf-8")
            raw, parsed, _ = verify_and_load_frozen_candidates_v3(fp)
            self.assertEqual(len(parsed), 1)
            self.assertEqual(parsed[0][1].signal_id, "v3_s1")

            # Mismatched pinned digest -> must raise ValueError even if manifest self-consistent
            with self.assertRaises(ValueError):
                verify_and_load_frozen_candidates_v3(fp, expected_lock_sha256="0" * 64)

            # Tamper locked vehicle -> must fail lock_sha256
            bad = json.loads(json.dumps(raw))
            bad["candidates"][0]["dev_locked_vehicles"]["primary_stock_key"] = "30m"
            fp_bad = Path(td) / "bad_v3.json"
            fp_bad.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(ValueError):
                verify_and_load_frozen_candidates_v3(fp_bad)

    def test_evaluate_locked_vehicles_v3_fwer_gate_horizon_and_barrier(self) -> None:
        dates = ["2026-07-02", "2026-07-03"]
        panels: list[DayPanel] = []
        for d in dates:
            w_prices = [100.0] * 7 + [100.0 + 0.25 * (i - 6) for i in range(7, 45)]
            panels.append(_make_panel("HK.00700", d, w_prices))
            for idx in range(5):
                p = _make_panel(f"HK.0000{idx + 1}", d, [100.0] * 45)
                p.features["m1_break_hi_15"][:] = 0.0
                panels.append(p)

        with self.assertRaises(SealedTestAccessError):
            VerifyUniverseV3(panels, dates, split="blind", allow_sealed=True)

        prev = os.environ.get(SEALED_UNLOCK_ENV)
        os.environ[SEALED_UNLOCK_ENV] = SEALED_UNLOCK_TOKEN
        try:
            uni = VerifyUniverseV3(panels, dates, split="blind", allow_sealed=True)
        finally:
            if prev is None:
                os.environ.pop(SEALED_UNLOCK_ENV, None)
            else:
                os.environ[SEALED_UNLOCK_ENV] = prev

        spec = SignalSpec(
            signal_id="v3_synth",
            name="Synth",
            description="Synth",
            sources=("intraday_bars",),
            long_expr="m1_break_hi_15 >= 1",
            params={},
            metadata={"horizon_band": "scalp"},
        )
        trades = extract_trades_v3(spec, uni, delay_mins=1)
        res_h = evaluate_locked_vehicles_v3(
            spec,
            {
                "best_track": "intraday_stock",
                "primary_stock_kind": "horizon",
                "primary_stock_key": "30m",
                "primary_burst_threshold": "3pct",
                "primary_option_sim_preset": "dte0_otm1pct_tp30_sl15",
            },
            trades,
            uni,
            n_perm=200,
            n_cand=6,
            seed=7,
        )
        self.assertEqual(res_h["stock"]["n_valid"], 2)
        self.assertEqual(res_h["primary_endpoint"], "stock:horizon:30m")
        self.assertGreater(res_h["stock"]["mean_tick1_bp"], 500.0)
        # Verify Bonferroni FWER gate uses n_cand=6: p_bonf == min(1, 6 * p_raw)
        self.assertAlmostEqual(
            res_h["primary_p_bonf_n_cand"],
            round(min(1.0, 6.0 * res_h["primary_p_raw"]), 5),
            places=3,
        )

        res_b = evaluate_locked_vehicles_v3(
            spec,
            {
                "best_track": "intraday_stock",
                "primary_stock_kind": "barrier",
                "primary_stock_key": "scalp_tp10_sl08_30m",
                "primary_burst_threshold": "3pct",
                "primary_option_sim_preset": "near_15dte_atm_tp30_sl15",
            },
            trades,
            uni,
            n_perm=200,
            n_cand=6,
            seed=9,
        )
        self.assertEqual(res_b["stock"]["n_valid"], 2)
        self.assertEqual(res_b["primary_endpoint"], "stock:barrier:scalp_tp10_sl08_30m")
        self.assertGreater(res_b["stock"]["mean_tick1_bp"], 50.0)

        # Regression test for Codex Pre-Blind R2 #2: 119 perms & 0 exceedances -> 6 * (1/120) = 0.05 MUST fail FWER!
        res_sparse_edge = evaluate_locked_vehicles_v3(
            spec,
            {
                "best_track": "sparse_burst",
                "primary_stock_kind": "horizon",
                "primary_stock_key": "30m",
                "primary_burst_threshold": "3pct",
                "primary_option_sim_preset": "dte0_otm1pct_tp30_sl15",
            },
            trades,
            uni,
            n_perm=119,
            n_cand=6,
            seed=11,
        )
        self.assertFalse(res_sparse_edge["locked_track_fwer_confirmed"])


if __name__ == "__main__":
    unittest.main()
