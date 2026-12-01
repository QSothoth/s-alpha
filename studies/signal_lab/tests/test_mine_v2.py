"""Unit and guard tests for Signal Lab v2 dev-only mining engine (mine_v2.py)."""
from __future__ import annotations

from datetime import date, timedelta
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np

from studies.signal_lab.diagnostics import build_intraday_mfe_tables
from studies.signal_lab.mine_v2 import (
    DEFAULT_FROZEN_PATH,
    FROZEN_SCHEMA_VERSION,
    build_frozen_document,
    compute_lock_sha256,
    ensure_dev_data_audited,
    make_spec,
    run_wave,
    trigger_jaccard,
    validate_frozen_document,
    wave1_hypotheses,
    wave2_hypotheses,
    wave3_hypotheses,
)
from studies.signal_lab.signal_spec import validate_signal_spec
from studies.signal_lab.sources import DayPanel, SealedTestAccessError
from studies.signal_lab.verify import VerifyUniverse, count_ledger_hypotheses


def _synthetic_universe(n_days: int = 24, n_syms: int = 6, n_bars: int = 60) -> VerifyUniverse:
    rng = np.random.default_rng(2026)
    dates: list[str] = []
    cur = date(2026, 1, 5)
    while len(dates) < n_days:
        if cur.weekday() < 5:
            dates.append(cur.isoformat())
        cur += timedelta(days=1)

    panels: list[DayPanel] = []
    syms = [f"HK.{10000 + i:05d}" for i in range(n_syms)]
    for di, d in enumerate(dates):
        tks = tuple(
            f"{d} {(9 * 60 + 31 + m) // 60:02d}:{(9 * 60 + 31 + m) % 60:02d}:00"
            for m in range(n_bars)
        )
        for si, sym in enumerate(syms):
            closes = 100.0 * np.cumprod(1.0 + rng.normal(0.0, 0.001, size=n_bars))
            opens = np.concatenate(([100.0], closes[:-1]))
            highs = np.maximum(opens, closes) * 1.001
            lows = np.minimum(opens, closes) * 0.999
            vols = rng.uniform(2000.0, 10000.0, size=n_bars)

            is_hit = (si == 0 and di % 2 == 0) or (si == 1 and di % 3 == 0)
            orb = np.zeros(n_bars, dtype=np.float32)
            vdev = np.full(n_bars, -0.002, dtype=np.float32)
            mod = np.arange(n_bars, dtype=np.float32)
            fut = {hd: float(closes[-1]) * (1.0 + rng.normal(0.0, 0.002)) for hd in range(1, 11)}
            if is_hit:
                orb[20] = 1.0
                vdev[20] = 0.005
                base = closes[20]
                for k in range(21, n_bars):
                    closes[k] = base * (1.0 + 0.0006 * (k - 20))
                opens[21:] = closes[20:-1]
                opens[21] = base * 1.0001
                opens[23] = base * 1.0006
                highs = np.maximum(opens, closes) * 1.001
                lows = np.minimum(opens, closes) * 0.999
                for hd in range(1, 11):
                    fut[hd] = float(closes[-1]) * (1.0 + 0.004 * min(hd, 5))

            panels.append(
                DayPanel(
                    symbol=sym,
                    date=d,
                    time_keys=tks,
                    opens=opens.astype(np.float32),
                    highs=highs.astype(np.float32),
                    lows=lows.astype(np.float32),
                    closes=closes.astype(np.float32),
                    volumes=vols.astype(np.float32),
                    atr_pct=0.03,
                    features={
                        "intra_orb15_break": orb,
                        "intra_vwap_dev": vdev,
                        "intra_min_of_day": mod,
                    },
                    available_sources=frozenset({"daily_bars", "intraday_bars"}),
                    future_closes=fut,
                    future_dates={},
                    scalar_features={"d1_dist_ma20": 0.04 if is_hit else -0.02},
                )
            )
    return VerifyUniverse(panels, dates, split="dev")


class TestMineV2(unittest.TestCase):
    def test_wave_catalog_validity_and_coverage(self) -> None:
        w1 = wave1_hypotheses()
        self.assertGreaterEqual(len(w1), 65)
        self.assertLessEqual(len(w1), 85)

        all_specs = w1 + wave2_hypotheses() + wave3_hypotheses()
        ids = set()
        hashes = set()
        families = set()
        bands = set()
        dirs = set()
        has_opt = False
        has_no_opt = False

        for sp in all_specs:
            validate_signal_spec(sp)
            self.assertNotIn(sp.signal_id, ids, f"Duplicate signal_id: {sp.signal_id}")
            ids.add(sp.signal_id)
            trial_key = (sp.expr_hash(), sp.metadata.get("horizon_band"))
            self.assertNotIn(trial_key, hashes, f"Duplicate (expr_hash, horizon_band) for {sp.signal_id}")
            hashes.add(trial_key)
            families.add(sp.metadata.get("family"))
            bands.add(sp.metadata.get("horizon_band"))
            if sp.long_expr:
                dirs.add("long")
            if sp.short_expr:
                dirs.add("short")
            if "hkex_options" in sp.sources:
                has_opt = True
            else:
                has_no_opt = True

        self.assertEqual(
            families,
            {
                "f1_call_mania_short",
                "f2_monthly_1dte_pulse",
                "f3_panic_put_reversal",
                "f4_oi_delta_turnover",
                "f5_unpin_flow_vol",
                "f6_daily_intraday_no_opt",
            },
        )
        self.assertEqual(bands, {"intraday", "short", "swing"})
        self.assertEqual(dirs, {"long", "short"})
        self.assertTrue(has_opt)
        self.assertTrue(has_no_opt)

    def test_ensure_dev_data_audited_rejects_sealed_date(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "dev_data_v2"
            (root / "daily").mkdir(parents=True)
            with gzip.open(root / "daily" / "HK.00700.csv.gz", "wt", encoding="utf-8") as f:
                f.write("time_key,open,high,low,close,volume\n")
                f.write("2026-07-02 00:00:00,100,101,99,100,1000\n")
            with self.assertRaises(SealedTestAccessError):
                ensure_dev_data_audited(root, Path(td))

    def test_run_wave_ledger_and_freeze_contract(self) -> None:
        uni = _synthetic_universe()
        mfe_tables = build_intraday_mfe_tables(uni)

        s1 = make_spec(
            signal_id="syn_long_1",
            name="Synthetic Long 1",
            description="Test long",
            family="f6_daily_intraday_no_opt",
            horizon_band="intraday",
            wave=1,
            sources=("daily_bars", "intraday_bars"),
            long_expr="d1_dist_ma20 >= min_ma and intra_orb15_break >= 1 and intra_vwap_dev > 0 and intra_min_of_day <= max_m",
            params={"min_ma": 0.02, "max_m": 45},
        )
        s2 = make_spec(
            signal_id="syn_long_dup_overlap",
            name="Synthetic Long Overlap",
            description="Nearly identical triggers",
            family="f6_daily_intraday_no_opt",
            horizon_band="short",
            wave=1,
            sources=("daily_bars", "intraday_bars"),
            long_expr="d1_dist_ma20 >= min_ma and intra_orb15_break >= 1 and intra_vwap_dev > 0 and intra_min_of_day <= max_m",
            params={"min_ma": 0.015, "max_m": 50},
        )

        with tempfile.TemporaryDirectory() as td:
            ledger = Path(td) / "trial_ledger_v2.jsonl"
            out = run_wave([s1, s2], uni, mfe_tables, n_perm=200, ledger_path=ledger, workers=1)
            self.assertEqual(out["n_evaluated"], 2)
            self.assertEqual(out["n_unique_cumulative"], 2)
            self.assertEqual(count_ledger_hypotheses(ledger), 2)

            r1, r2 = out["results"]
            self.assertIn("bh_q", r1["absolute"])
            self.assertIn("mfe_stats", r1)
            self.assertGreater(len(r1["trigger_keys"]), 10)
            self.assertAlmostEqual(trigger_jaccard(r1["trigger_keys"], r2["trigger_keys"]), 1.0)

            # Freezing overlapping pair MUST raise ValueError
            with self.assertRaises(ValueError):
                build_frozen_document([r1, r2], final_total_trials=2, max_jaccard=0.50)

            # Freezing single clean candidate passes schema & exact lock_sha256 check
            doc = build_frozen_document([r1], final_total_trials=2, max_jaccard=0.50)
            self.assertEqual(doc["schema_version"], FROZEN_SCHEMA_VERSION)
            validate_frozen_document(doc)

            # Recompute canonical SHA-256 independently
            lock_payload = [
                {
                    "signal_id": c["signal_id"],
                    "spec": c["spec"],
                    "dev_locked_windows": c["dev_locked_windows"],
                }
                for c in doc["candidates"]
            ]
            expected = hashlib.sha256(
                json.dumps(lock_payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            self.assertEqual(doc["lock_sha256"], expected)
            self.assertEqual(compute_lock_sha256(doc["candidates"]), expected)

            # Tampered lock_sha256 MUST fail validation
            bad_doc = dict(doc)
            bad_doc["lock_sha256"] = "0" * 64
            with self.assertRaises(ValueError):
                validate_frozen_document(bad_doc)

    def test_frozen_candidates_file_if_present(self) -> None:
        if DEFAULT_FROZEN_PATH.is_file():
            doc = json.loads(DEFAULT_FROZEN_PATH.read_text(encoding="utf-8"))
            validate_frozen_document(doc, max_jaccard=0.50)
            self.assertGreaterEqual(len(doc["candidates"]), 5)
            self.assertLessEqual(len(doc["candidates"]), 8)


if __name__ == "__main__":
    unittest.main()
