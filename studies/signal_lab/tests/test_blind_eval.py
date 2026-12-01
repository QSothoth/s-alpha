"""Unit tests for evaluator-only write-once blind_eval.py (Signal Lab v2)."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from studies.signal_lab.blind_eval import (
    compute_candidates_lock_sha256,
    run_final_blind_test,
    verify_and_load_frozen_candidates,
)
from studies.signal_lab.signal_spec import SignalSpec
from studies.signal_lab.splits import SealedTestAccessError


class TestBlindEvalV2(unittest.TestCase):
    def test_unseal_flag_required_and_overwrite_refused(self) -> None:
        with self.assertRaises(SealedTestAccessError):
            run_final_blind_test(confirm_unseal=False)

        with tempfile.TemporaryDirectory() as td:
            out_p = Path(td) / "existing.json"
            out_p.write_text("{}\n", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                run_final_blind_test(confirm_unseal=True, output_path=out_p, force_overwrite=False)

    def test_frozen_candidates_lock_and_tamper_detection(self) -> None:
        spec = SignalSpec(
            signal_id="s1",
            name="Test Sig",
            description="Test",
            sources=("intraday_bars",),
            long_expr="m5_closed >= 1 and m5_ret > thr",
            params={"thr": 0.005},
            metadata={"horizon_band": "intraday"},
        )
        cand = {
            "signal_id": "s1",
            "direction": "long",
            "spec": spec.to_dict(),
            "dev_locked_windows": {
                "absolute": {"plateau_window": "60m..close", "plateau_span_idx": [3, 7]},
                "excess": {"plateau_window": "60m..close", "plateau_span_idx": [3, 7]},
            },
        }
        manifest = {
            "schema_version": "signal_lab_frozen_v2",
            "lock_sha256": compute_candidates_lock_sha256([cand]),
            "candidates": [cand],
        }
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "frozen.json"
            fp.write_text(json.dumps(manifest), encoding="utf-8")
            raw, parsed, _ = verify_and_load_frozen_candidates(fp)
            self.assertEqual(len(parsed), 1)
            self.assertEqual(parsed[0][1].signal_id, "s1")

            # Tamper param -> must raise ValueError
            bad = json.loads(json.dumps(raw))
            bad["candidates"][0]["spec"]["params"]["thr"] = 0.001
            fp_bad = Path(td) / "bad.json"
            fp_bad.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(ValueError):
                verify_and_load_frozen_candidates(fp_bad)


if __name__ == "__main__":
    unittest.main()
