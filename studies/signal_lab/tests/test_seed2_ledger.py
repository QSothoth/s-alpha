import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from studies.signal_lab.hunt_seed2 import append_attempt


class LedgerRecoveryTests(unittest.TestCase):
    def test_retry_after_append_preserves_one_row_per_batch(self):
        board = {"p_raw": 0.01, "grade": 0}
        result = {"expr_hash": "rule", "signal_id": "signal", "absolute": board, "excess": board}
        with TemporaryDirectory() as folder:
            path = Path(folder) / "ledger.jsonl"
            for batch in ("wave1", "wave1", "audit"):
                append_attempt(path, result, "fingerprint", batch)
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(["wave1", "audit"], [row["batch_id"] for row in rows])
            with self.assertRaises(ValueError):
                append_attempt(path, dict(result, excess={"p_raw": 0.02, "grade": 0}), "fingerprint", "wave1")
