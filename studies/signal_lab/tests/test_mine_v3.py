"""Unit and guard tests for Signal Lab v3 dev-only mining engine (mine_v3.py)."""
from __future__ import annotations

from datetime import date, timedelta
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np

from studies.signal_lab.mine_v3 import (
    DEFAULT_FROZEN_V3_PATH,
    DEFAULT_REPORTS_DIR,
    EXPECTED_DEV_BUNDLE_SHA256,
    FROZEN_V3_SCHEMA_VERSION,
    PROTECTED_V2_BASELINE_IDS,
    all_catalog_specs,
    build_frozen_document_v3,
    build_verify_universe_v3_parallel,
    compute_lock_sha256_v3,
    load_v2_baseline_specs,
    make_spec,
    select_dev_locked_vehicles,
    validate_frozen_document_v3,
    wave1_shard_a_hypotheses,
    wave1_shard_b_hypotheses,
    wave2_shard_a_hypotheses,
    wave2_shard_b_hypotheses,
)
from studies.signal_lab.signal_spec import SignalSpec, validate_signal_spec
from studies.signal_lab.sources import DayPanel, SealedTestAccessError, audit_dev_tree_zero_sealed
from studies.signal_lab.verify_v3 import VerifyUniverseV3, verify_signal_v3


def _synthetic_panels(n_days: int = 10, n_syms: int = 4, n_bars: int = 45) -> tuple[list[DayPanel], list[str]]:
    rng = np.random.default_rng(77)
    dates: list[str] = []
    cur = date(2026, 1, 5)
    while len(dates) < n_days + 2:
        if cur.weekday() < 5:
            dates.append(cur.isoformat())
        cur += timedelta(days=1)
    eval_dates = dates[:n_days]
    panels: list[DayPanel] = []
    syms = [f"HK.{10000 + i:05d}" for i in range(n_syms)]
    for di, d in enumerate(eval_dates):
        tks = tuple(
            f"{d} {(9 * 60 + 31 + m) // 60:02d}:{(9 * 60 + 31 + m) % 60:02d}:00"
            for m in range(n_bars)
        )
        for si, sym in enumerate(syms):
            closes = 50.0 * np.cumprod(1.0 + rng.normal(0.0, 0.001, size=n_bars))
            opens = np.concatenate(([50.0], closes[:-1]))
            highs = np.maximum(opens, closes) * 1.001
            lows = np.minimum(opens, closes) * 0.999
            vols = rng.uniform(5000.0, 20000.0, size=n_bars)
            orb = np.zeros(n_bars, dtype=np.float64)
            vdev = np.full(n_bars, -0.002, dtype=np.float64)
            mod = np.arange(n_bars, dtype=np.float64)
            if si == 0 and di % 2 == 0:
                orb[16] = 1.0
                vdev[16] = 0.005
                base = closes[16]
                for k in range(17, n_bars):
                    closes[k] = base * (1.0 + 0.0008 * (k - 16))
                opens[17:] = closes[16:-1]
                highs = np.maximum(opens, closes) * 1.001
                lows = np.minimum(opens, closes) * 0.999
            panels.append(
                DayPanel(
                    symbol=sym,
                    date=d,
                    time_keys=tks,
                    opens=opens,
                    highs=highs,
                    lows=lows,
                    closes=closes,
                    volumes=vols.astype(np.float32),
                    atr_pct=0.025,
                    features={
                        "intra_orb15_break": orb,
                        "intra_vwap_dev": vdev,
                        "intra_min_of_day": mod,
                    },
                    available_sources=frozenset({"daily_bars", "intraday_bars"}),
                    future_closes={1: float(closes[-1]) * 1.002},
                    future_dates={1: dates[di + 1]},
                    scalar_features={"d1_prev_close": 50.0, "d1_atr_pct": 0.025},
                )
            )
    return panels, eval_dates


class TestMineV3(unittest.TestCase):
    def test_catalog_specs_valid_and_short_term_only(self) -> None:
        baselines = load_v2_baseline_specs()
        self.assertEqual({b.signal_id for b in baselines}, set(PROTECTED_V2_BASELINE_IDS))

        new_specs = [
            *wave1_shard_a_hypotheses(),
            *wave1_shard_b_hypotheses(),
            *wave2_shard_a_hypotheses(),
            *wave2_shard_b_hypotheses(),
        ]
        self.assertGreaterEqual(len(new_specs), 80)

        ids: set[str] = set()
        trial_keys: set[tuple[str, str]] = set()
        dirs: set[str] = set()
        seed_groups: set[str] = set()
        for sp in new_specs:
            validate_signal_spec(sp)
            self.assertNotIn(sp.signal_id, ids, f"Duplicate signal_id: {sp.signal_id}")
            self.assertNotIn(sp.signal_id, PROTECTED_V2_BASELINE_IDS)
            ids.add(sp.signal_id)
            band = str(sp.metadata.get("horizon_band"))
            self.assertIn(band, ("scalp", "intraday"), f"v3 spec {sp.signal_id} must be scalp/intraday, got {band}")
            tk = (sp.expr_hash(), band)
            self.assertNotIn(tk, trial_keys, f"Duplicate (expr_hash, band) for {sp.signal_id}")
            trial_keys.add(tk)
            if sp.long_expr:
                dirs.add("long")
            if sp.short_expr:
                dirs.add("short")
            if sp.metadata.get("seed_group"):
                seed_groups.add(str(sp.metadata["seed_group"]))

        self.assertEqual(dirs, {"long", "short"})
        self.assertTrue(
            {"seed1_weekly", "seed1_monthly", "seed1_quarterly", "seed1_all", "seed2_watch", "seed3_options", "seed4_flow_vol", "seed5_daily_1m"}
            <= seed_groups
        )
        cat = all_catalog_specs()
        self.assertEqual(len(cat), len(new_specs) + len(baselines))

    def test_parallel_universe_matches_serial(self) -> None:
        panels, eval_dates = _synthetic_panels()
        u_serial = VerifyUniverseV3(panels, eval_dates, split="dev")
        u_par = build_verify_universe_v3_parallel(panels, eval_dates, split="dev", workers=2)
        self.assertEqual(u_serial.eval_dates, u_par.eval_dates)
        self.assertEqual(len(u_serial.prepared), len(u_par.prepared))
        self.assertEqual(set(u_serial.slot_refs.keys()), set(u_par.slot_refs.keys()))
        sp = make_spec(
            signal_id="syn_v3_check",
            name="Syn Check",
            description="Synthetic parity check",
            family="syn",
            horizon_band="intraday",
            wave=1,
            sources=("daily_bars", "intraday_bars"),
            long_expr="d1_prev_close >= 20 and intra_orb15_break >= 1 and intra_vwap_dev > 0 and intra_min_of_day <= 30",
        )
        r_ser = verify_signal_v3(sp, u_serial, n_perm=50, seed=42)
        r_par = verify_signal_v3(sp, u_par, n_perm=50, seed=42)
        self.assertEqual(r_ser["frequency"], r_par["frequency"])
        self.assertEqual(r_ser["trigger_sdd_keys"], r_par["trigger_sdd_keys"])
        self.assertEqual(r_ser["stock"]["primary"], r_par["stock"]["primary"])

    def test_zero_sealed_audit_rejects_sealed_date(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "dev_data_v2"
            (root / "daily").mkdir(parents=True)
            with gzip.open(root / "daily" / "HK.00700.csv.gz", "wt", encoding="utf-8") as f:
                f.write("time_key,open,high,low,close,volume\n")
                f.write("2026-07-02 00:00:00,100,101,99,100,1000\n")
            with self.assertRaises(SealedTestAccessError):
                audit_dev_tree_zero_sealed(root)

    def test_build_and_validate_frozen_document_v3(self) -> None:
        sp1 = make_spec(
            signal_id="syn_new_a",
            name="Syn A",
            description="New signal A",
            family="s2_watch",
            horizon_band="intraday",
            wave=1,
            sources=("intraday_bars",),
            long_expr="intra_orb15_break >= 1 and intra_vwap_dev >= min_v",
            params={"min_v": 0.005},
        )
        sp2 = make_spec(
            signal_id="syn_new_clone",
            name="Syn Clone",
            description="Clone of A",
            family="s2_watch",
            horizon_band="intraday",
            wave=1,
            sources=("intraday_bars",),
            long_expr="intra_orb15_break >= 1 and intra_vwap_dev >= min_v",
            params={"min_v": 0.004},
        )
        base_spec = load_v2_baseline_specs()[0]

        def _fake_res(sp: SignalSpec, score: float, sdd: list[list[object]]) -> dict[str, object]:
            return {
                "signal_id": sp.signal_id,
                "name": sp.name,
                "direction": "long" if sp.long_expr else "short",
                "horizon_band": sp.metadata["horizon_band"],
                "family": sp.metadata["family"],
                "sources": list(sp.sources),
                "expr_hash": sp.expr_hash(),
                "spec": sp.to_dict(),
                "split": "dev",
                "passed": True,
                "passed_tracks": ["intraday_stock"],
                "best_track": "intraday_stock",
                "grade": 4,
                "strength_score": score,
                "tracks": {"intraday_stock": {"passed": True, "strength_score": score, "vehicle": "horizon:close"}},
                "stock": {"primary_kind": "horizon", "primary_key": "close", "primary": {"mean_tick1_bp": 45.0}},
                "option_burst": {
                    "eod_lift_3pct": 2.5,
                    "eod_p_3pct_adj2": 0.004,
                    "eod_lift_5pct": 3.1,
                    "eod_p_5pct_adj2": 0.006,
                    "option_sim": {
                        "dte0_otm1pct_tp30_sl15": {"n": 20, "est_mean_pct": 18.0, "est_pf": 1.8},
                        "dte0_otm1pct_hold_eod": {"n": 20, "est_mean_pct": 25.0, "est_pf": 1.9},
                        "near_15dte_atm_tp30_sl15": {"n": 20, "est_mean_pct": 10.0, "est_pf": 1.4},
                    },
                },
                "trigger_sdd_keys": sdd,
                "trigger_sd_keys": [[x[0], x[1]] for x in sdd],
            }

        r_base = _fake_res(base_spec, 90.0, [["HK.00700", "2026-01-06", -1]])
        r_a = _fake_res(sp1, 75.0, [["HK.00700", "2026-02-03", 1], ["HK.09988", "2026-02-04", 1]])
        r_clone = _fake_res(sp2, 60.0, [["HK.00700", "2026-02-03", 1], ["HK.09988", "2026-02-04", 1]])

        dlv = select_dev_locked_vehicles(r_a)
        self.assertEqual(dlv["primary_burst_threshold"], "5pct")
        self.assertEqual(dlv["primary_option_sim_key"], "dte0_otm1pct_hold_eod")

        doc = build_frozen_document_v3([r_base, r_a, r_clone])
        self.assertEqual(doc["schema_version"], FROZEN_V3_SCHEMA_VERSION)
        self.assertEqual(len(doc["candidates"]), 1)
        self.assertEqual(doc["candidates"][0]["signal_id"], "syn_new_a")
        self.assertEqual(len(doc["dedup_dropped"]), 1)
        self.assertEqual(doc["dedup_dropped"][0]["clone_of"], "syn_new_a")
        validate_frozen_document_v3(doc)

        # Independent canonical SHA-256 verification
        payload = [
            {
                "signal_id": c["signal_id"],
                "spec": c["spec"],
                "dev_locked_vehicles": c["dev_locked_vehicles"],
            }
            for c in doc["candidates"]
        ]
        expected = hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        self.assertEqual(doc["lock_sha256"], expected)
        self.assertEqual(compute_lock_sha256_v3(doc["candidates"]), expected)

        # Tampered lock_sha256 must fail
        bad = dict(doc)
        bad["lock_sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            validate_frozen_document_v3(bad)

    def test_frozen_candidates_v3_file_integrity(self) -> None:
        if not DEFAULT_FROZEN_V3_PATH.is_file():
            self.skipTest("frozen_candidates_v3.json not yet generated")
        raw_text = DEFAULT_FROZEN_V3_PATH.read_text(encoding="utf-8")
        doc = json.loads(raw_text)
        validate_frozen_document_v3(doc)
        self.assertEqual(doc["dev_bundle_sha256"], EXPECTED_DEV_BUNDLE_SHA256)
        self.assertGreaterEqual(len(doc["candidates"]), 3)
        self.assertLessEqual(len(doc["candidates"]), 15)
        self.assertEqual(len(doc["dev_v2_baselines"]), 2)
        # Zero sealed holdout months anywhere in frozen file
        for sealed_mo in ("2026-07", "2026-08", "2026-09", "2026-10", "2026-11"):
            self.assertNotIn(sealed_mo, raw_text, f"Sealed month {sealed_mo} leaked into frozen_candidates_v3.json")

        report_json = DEFAULT_REPORTS_DIR / "dev_mining_v3.json"
        if report_json.is_file():
            self.assertLess(report_json.stat().st_size, 400_000, "dev_mining_v3.json must be < 400 KB")

    def test_locked_vehicle_enum_names_are_public_presets_not_secrets(self) -> None:
        # Guard test explaining the narrow .gitleaks.toml allowlist for Signal Lab v3 JSON fields:
        # primary_option_sim_key and primary_stock_key carry fixed public Verify v3 preset names.
        allowed_opt = {"dte0_otm1pct_tp30_sl15", "dte0_otm1pct_hold_eod", "near_15dte_atm_tp30_sl15"}
        if DEFAULT_FROZEN_V3_PATH.is_file():
            doc = json.loads(DEFAULT_FROZEN_V3_PATH.read_text(encoding="utf-8"))
            for c in doc["candidates"]:
                self.assertIn(c["dev_locked_vehicles"]["primary_option_sim_key"], allowed_opt)


if __name__ == "__main__":
    unittest.main()
