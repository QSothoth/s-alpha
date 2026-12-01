"""Protocol & live-compatibility guard tests for Signal Lab Final Blind Test."""
from __future__ import annotations

import gzip
import json
import os
from pathlib import Path
import tempfile
import unittest

import numpy as np

from studies.signal_lab.run_final_blind_test import (
    DEFAULT_FROZEN_PATH,
    run_final_blind_test,
    verify_and_load_frozen_candidates,
)
from studies.signal_lab.signal_spec import SignalSpec, validate_signal_spec
from studies.signal_lab.sources import (
    SEALED_UNLOCK_ENV,
    SEALED_UNLOCK_TOKEN,
    SealedTestAccessError,
    build_hkex_option_features_for_symbol,
    compute_non_repainting_intraday_features,
    load_dev_panels,
)
from watch.signal_watch import evaluate_symbol_snapshot


def _write_gz(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for ln in lines:
            f.write(ln + "\n")


class TestFinalBlindProtocol(unittest.TestCase):
    def test_frozen_candidates_lock_and_tamper_detection(self) -> None:
        raw, parsed, _ = verify_and_load_frozen_candidates(DEFAULT_FROZEN_PATH)
        self.assertEqual(len(parsed), 4)
        self.assertEqual(
            [s.signal_id for _, s in parsed],
            [
                "f7_all_1dte_orb15_burst",
                "f3_deep_otm_gap_up_fade_short",
                "seed2_w1_hk_session_early_cover",
                "seed2_w1_gaps_filled_reclaim",
            ],
        )

        # Tampering a parameter must fail lock_sha256 check
        with tempfile.TemporaryDirectory() as td:
            tampered = json.loads(json.dumps(raw))
            tampered["candidates"][0]["spec"]["params"]["vr_min"] = 1.5
            tp = Path(td) / "tampered.json"
            tp.write_text(json.dumps(tampered), encoding="utf-8")
            with self.assertRaises(ValueError):
                verify_and_load_frozen_candidates(tp)

    def test_unseal_switch_required(self) -> None:
        with self.assertRaises(SealedTestAccessError):
            run_final_blind_test(confirm_unseal=False)

    def test_blind_panel_loader_warmup_only_and_post_end_nan(self) -> None:
        # Synthetic calendar spanning warmup (<= 2026-08-14), blind (08-17..11-27), and post-blind (11-30)
        dates = [
            "2026-08-13", "2026-08-14",
            "2026-08-17", "2026-08-18",
            "2026-11-26", "2026-11-27",
            "2026-11-30",
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "data"
            cache = Path(td) / "cache"
            root.mkdir(parents=True, exist_ok=True)
            cache.mkdir(parents=True, exist_ok=True)
            (root / "manifest.json").write_text(
                json.dumps({"universe_symbols": ["HK.00700"]}), encoding="utf-8"
            )

            daily_lines = ["time_key,open,high,low,close,volume"]
            for idx, d in enumerate(dates):
                px = 100.0 + idx * 2.0
                daily_lines.append(f"{d} 00:00:00,{px},{px+1},{px-1},{px},100000")
            _write_gz(root / "daily" / "HK.00700.csv.gz", daily_lines)
            _write_gz(root / "index" / "HK.800000_daily.csv.gz", daily_lines)
            _write_gz(root / "index" / "HK.800700_daily.csv.gz", daily_lines)

            m1_lines = ["code,time_key,open,high,low,close,volume"]
            idx_m1_lines = ["time_key,open,high,low,close,volume"]
            for d in dates:
                for m in range(35):
                    hh = 9 + (31 + m) // 60
                    mm = (31 + m) % 60
                    tk = f"{d} {hh:02d}:{mm:02d}:00"
                    m1_lines.append(f"HK.00700,{tk},100.0,100.5,99.5,100.2,1000")
                    idx_m1_lines.append(f"{tk},20000,20010,19990,20005,1000")
            _write_gz(root / "bars_1m" / "HK.00700.csv.gz", m1_lines)
            _write_gz(root / "index" / "HK.800000_1m.csv.gz", idx_m1_lines)
            _write_gz(root / "index" / "HK.800700_1m.csv.gz", idx_m1_lines)

            # Full raw dqe covers 2026-08-14 .. 2026-11-30
            dqe_full = {
                "HK.00700": {
                    d: {
                        "tot_cv": 500, "tot_pv": 200, "tot_oi_c": 5000, "tot_oi_p": 4000,
                        "otm5_cv": 200, "otm5_pv": 50, "otm10_cv": 100, "otm10_pv": 20,
                        "otm15_cv": 50, "otm15_pv": 10, "iv_otm10_cv": 80, "iv_otm10_pv": 20,
                        "iv_otm15_cv": 40, "iv_otm15_pv": 10, "has_1dte_all": 1.0,
                        "has_1dte_monthly": 0.0, "dte1_all_cv": 80, "dte1_all_pv": 20,
                        "dte1_all_iv10_cv": 60, "dte1_all_iv10_pv": 10,
                    }
                    for d in dates
                }
            }
            with gzip.open(cache / "hkex_dqe_raw_full.json.gz", "wt", encoding="utf-8") as f:
                json.dump(dqe_full, f)

            # Without unlock env, blind split must STILL fail closed
            with self.assertRaises(SealedTestAccessError):
                load_dev_panels(
                    root, cache, start_date="2026-08-15", end_date="2026-11-27",
                    split="blind", allow_sealed=True,
                )

            prev = os.environ.get(SEALED_UNLOCK_ENV)
            os.environ[SEALED_UNLOCK_ENV] = SEALED_UNLOCK_TOKEN
            try:
                panels, eval_dates = load_dev_panels(
                    root, cache, start_date="2026-08-15", end_date="2026-11-27",
                    split="blind", allow_sealed=True,
                )
            finally:
                if prev is None:
                    os.environ.pop(SEALED_UNLOCK_ENV, None)
                else:
                    os.environ[SEALED_UNLOCK_ENV] = prev

            self.assertEqual(eval_dates, ["2026-08-17", "2026-08-18", "2026-11-26", "2026-11-27"])
            self.assertEqual([p.date for p in panels], eval_dates)
            # First blind day must have causal T-1 warmup from 2026-08-14 (close = 102.0) and hkex_options!
            p0 = panels[0]
            self.assertIn("hkex_options", p0.available_sources)
            self.assertAlmostEqual(p0.scalar_features["d1_prev_close"], 102.0)
            # Last blind day (2026-11-27) must have ZERO future_closes (2026-11-30 strictly excluded!)
            p_last = panels[-1]
            self.assertEqual(p_last.date, "2026-11-27")
            self.assertEqual(p_last.future_closes, {})
            for p in panels:
                for fd in p.future_dates.values():
                    self.assertLessEqual(fd, "2026-11-27")

    def test_signal_watch_blocks_blind_failed_even_with_min_grade_zero(self) -> None:
        _, parsed, _ = verify_and_load_frozen_candidates(DEFAULT_FROZEN_PATH)
        spec = parsed[2][1]  # seed2_w1_hk_session_early_cover (intraday_bars only)
        validate_signal_spec(spec)
        feats = {
            "m5_closed": 1.0,
            "intra_min_of_day": 45.0,
            "cov_5m_over_30m": 1.0,
            "m5_body_ratio": 0.8,
        }
        catalog = [(spec, {"status": "blind_failed", "best_grade": 0, "grade_label": "final_grade"})]
        res = evaluate_symbol_snapshot(
            "HK.00700", feats, frozenset({"intraday_bars"}), catalog,
            min_grade=0, include_observation=True,
        )
        self.assertEqual(res["loaded_signals"], [])
        self.assertEqual(res["active_signals"], [])
        self.assertEqual(res["skipped_signals"][0]["reason"], "blind_failed")

        # Same signal with status="approved" and grade=1 must fire cleanly
        catalog_ok = [(spec, {"status": "approved", "best_grade": 1, "grade_label": "final_grade"})]
        res_ok = evaluate_symbol_snapshot(
            "HK.00700", feats, frozenset({"intraday_bars"}), catalog_ok,
            min_grade=1, include_observation=False,
        )
        self.assertEqual(res_ok["loaded_signals"], [spec.signal_id])
        self.assertEqual(len(res_ok["active_signals"]), 1)
        self.assertEqual(res_ok["active_signals"][0]["direction"], 1)

        # Omitted status must fail closed (never default to approved!)
        catalog_missing = [(spec, {"best_grade": 5, "grade_label": "final_grade"})]
        res_missing = evaluate_symbol_snapshot(
            "HK.00700", feats, frozenset({"intraday_bars"}), catalog_missing,
            min_grade=0, include_observation=True,
        )
        self.assertEqual(res_missing["loaded_signals"], [])
        self.assertEqual(res_missing["skipped_signals"][0]["reason"], "missing_status")

    def test_partial_option_record_and_missing_benchmark_fail_closed(self) -> None:
        # Partial raw option records omitting has_1dte_monthly / otm10_pv / tot_vol must emit NaN (never false F3 short!)
        raw_no_flag = {
            "2026-08-14": {
                "tot_vol": 400.0, "tot_cv": 300.0, "tot_pv": 100.0,
                "otm10_cv": 80.0, "otm10_pv": 20.0,
            }
        }
        opt_feats = build_hkex_option_features_for_symbol(raw_no_flag, None, ["2026-08-14", "2026-08-17"])
        self.assertTrue(np.isnan(opt_feats["2026-08-17"]["opt_has_1dte_monthly"]))
        self.assertTrue(np.isnan(opt_feats["2026-08-17"]["opt_has_1dte_all"]))

        raw_no_pv = {
            "2026-08-14": {
                "tot_vol": 400.0, "tot_cv": 300.0, "tot_pv": 100.0,
                "otm10_cv": 90.0, "has_1dte_all": 0.0, "has_1dte_monthly": 0.0,
            }
        }
        opt_no_pv = build_hkex_option_features_for_symbol(raw_no_pv, None, ["2026-08-14", "2026-08-17"])
        self.assertTrue(np.isnan(opt_no_pv["2026-08-17"]["opt_otm10_call_share"]))
        self.assertTrue(np.isnan(opt_no_pv["2026-08-17"]["opt_deep_otm_share"]))

        raw_no_tot = {
            "2026-08-14": {
                "tot_cv": 300.0, "tot_pv": 100.0,
                "otm10_cv": 90.0, "otm10_pv": 10.0, "has_1dte_all": 0.0, "has_1dte_monthly": 0.0,
            }
        }
        opt_no_tot = build_hkex_option_features_for_symbol(raw_no_tot, None, ["2026-08-14", "2026-08-17"])
        self.assertTrue(np.isnan(opt_no_tot["2026-08-17"]["opt_deep_otm_share"]))

        # Missing benchmark arrays must emit NaN for intra_hsi_ret / intra_hstech_ret
        tks = [f"2026-08-17 09:{31 + i:02d}:00" for i in range(10)]
        px = np.full(10, 100.0)
        intra = compute_non_repainting_intraday_features(tks, px, px + 0.2, px - 0.2, px, np.full(10, 100.0))
        self.assertTrue(np.isnan(intra["intra_hsi_ret"]).all())
        self.assertTrue(np.isnan(intra["intra_hstech_ret"]).all())

    def test_one_shot_runner_refuses_overwrite_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            existing = Path(td) / "final_blind_test.json"
            existing.write_text("{}", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                run_final_blind_test(confirm_unseal=True, output_path=existing)

    def test_non_dev_split_without_unlock_does_not_open_full_dqe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "data"
            cache = Path(td) / "cache"
            root.mkdir(parents=True, exist_ok=True)
            cache.mkdir(parents=True, exist_ok=True)
            (root / "manifest.json").write_text(json.dumps({"universe_symbols": ["HK.00700"]}), encoding="utf-8")
            daily_lines = [
                "time_key,open,high,low,close,volume",
                "2026-03-09 00:00:00,100,101,99,100,100000",
                "2026-03-10 00:00:00,101,102,100,101,100000",
            ]
            _write_gz(root / "daily" / "HK.00700.csv.gz", daily_lines)
            _write_gz(root / "index" / "HK.800000_daily.csv.gz", daily_lines)
            _write_gz(root / "index" / "HK.800700_daily.csv.gz", daily_lines)
            m1_lines = ["code,time_key,open,high,low,close,volume"] + [
                f"HK.00700,2026-03-10 09:{31 + m:02d}:00,100,101,99,100.5,1000" for m in range(29)
            ] + ["HK.00700,2026-03-10 10:00:00,100,101,99,100.5,1000"]
            idx_lines = ["time_key,open,high,low,close,volume"] + [
                f"2026-03-10 09:{31 + m:02d}:00,20000,20010,19990,20005,1000" for m in range(29)
            ] + ["2026-03-10 10:00:00,20000,20010,19990,20005,1000"]
            _write_gz(root / "bars_1m" / "HK.00700.csv.gz", m1_lines)
            _write_gz(root / "index" / "HK.800000_1m.csv.gz", idx_lines)
            _write_gz(root / "index" / "HK.800700_1m.csv.gz", idx_lines)
            # Corrupt full dqe file: if loader erroneously opens it without unlock, gzip/json will crash!
            (cache / "hkex_dqe_raw_full.json.gz").write_bytes(b"NOT_A_VALID_GZIP")
            panels, _ = load_dev_panels(
                root, cache, start_date="2026-03-10", end_date="2026-03-10",
                split="custom", allow_sealed=False,
            )
            self.assertEqual(len(panels), 1)


if __name__ == "__main__":
    unittest.main()
