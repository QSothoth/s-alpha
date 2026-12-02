"""Unit tests for evaluator-only write-once blind_eval_v3.py (Signal Lab v3)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest

import numpy as np

from studies.signal_lab.blind_eval_v3 import (
    compute_candidates_lock_sha256_v3,
    evaluate_locked_vehicles_v3,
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
    def test_unseal_flag_required_and_overwrite_refused(self) -> None:
        with self.assertRaises(SealedTestAccessError):
            run_final_blind_test_v3(confirm_unseal=False)

        with tempfile.TemporaryDirectory() as td:
            out_p = Path(td) / "existing_v3.json"
            out_p.write_text("{}\n", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                run_final_blind_test_v3(confirm_unseal=True, output_path=out_p, force_overwrite=False)

    def test_frozen_v3_lock_tamper_and_vehicle_validation(self) -> None:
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

            # Tamper locked vehicle -> must fail lock_sha256
            bad = json.loads(json.dumps(raw))
            bad["candidates"][0]["dev_locked_vehicles"]["primary_stock_key"] = "30m"
            fp_bad = Path(td) / "bad_v3.json"
            fp_bad.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(ValueError):
                verify_and_load_frozen_candidates_v3(fp_bad)

            # Invalid barrier key even with recomputed hash -> must fail schema validation
            bad2 = json.loads(json.dumps(raw))
            bad2["candidates"][0]["dev_locked_vehicles"]["primary_stock_kind"] = "barrier"
            bad2["candidates"][0]["dev_locked_vehicles"]["primary_stock_key"] = "nonexistent_bar"
            bad2["lock_sha256"] = compute_candidates_lock_sha256_v3(bad2["candidates"])
            fp_bad2 = Path(td) / "bad2_v3.json"
            fp_bad2.write_text(json.dumps(bad2), encoding="utf-8")
            with self.assertRaises(ValueError):
                verify_and_load_frozen_candidates_v3(fp_bad2)

    def test_evaluate_locked_vehicles_v3_horizon_and_barrier(self) -> None:
        # Synthetic rising target vs flat control on two dates
        dates = ["2026-07-02", "2026-07-03"]
        panels: list[DayPanel] = []
        for d in dates:
            # Winner stock rises +4% after bar 6
            w_prices = [100.0] * 7 + [100.0 + 0.25 * (i - 6) for i in range(7, 45)]
            panels.append(_make_panel("HK.00700", d, w_prices))
            # Control stocks stay flat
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
            n_cand=4,
            seed=7,
        )
        self.assertEqual(res_h["stock"]["n_valid"], 2)
        self.assertGreater(res_h["stock"]["mean_tick1_bp"], 500.0)
        self.assertGreater(res_h["option_burst"]["rate"], 0.9)
        self.assertIsNotNone(res_h["option_burst"]["option_sim"])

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
            n_cand=4,
            seed=9,
        )
        self.assertEqual(res_b["stock"]["n_valid"], 2)
        self.assertGreater(res_b["stock"]["mean_tick1_bp"], 50.0)


if __name__ == "__main__":
    unittest.main()
