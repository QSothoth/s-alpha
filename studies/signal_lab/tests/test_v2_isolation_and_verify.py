"""Mechanical guard & unit tests for Signal Lab v2 physical isolation and hardened Verify v2."""
from __future__ import annotations

import gzip
import json
import math
import os
from pathlib import Path
import tempfile
import unittest

import numpy as np

from studies.signal_lab.diagnostics import (
    build_intraday_mfe_tables,
    compute_candidate_mfe_stats,
)
from studies.signal_lab.mine_v2 import (
    build_frozen_candidate_entry,
    validate_cached_dev_universe,
)
from studies.signal_lab.signal_spec import SignalSpec, validate_signal_spec
from studies.signal_lab.sources import (
    DEV_DQE_FILENAME,
    DEV_END,
    DEV_TRUNCATED_MARKER,
    SEALED_TEST_START,
    SEALED_UNLOCK_ENV,
    SEALED_UNLOCK_TOKEN,
    DayPanel,
    SealedTestAccessError,
    audit_dev_tree_zero_sealed,
    build_daily_features_for_symbol,
    build_hkex_option_features_for_symbol,
    compute_non_repainting_intraday_features,
    load_dev_panels,
    prepare_dev_truncated_dataset,
)
from studies.signal_lab.verify import (
    CSCV_BLOCKS,
    HORIZONS,
    VerifyUniverse,
    _compute_cscv_positive_share_leak_free,
    _draw_distinct_indices,
    count_ledger_hypotheses,
    extract_trades,
    resolve_horizon_band,
    verify_signal,
)
from watch.signal_watch import _load_symbol_snapshot, evaluate_symbol_snapshot


def _write_gz(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for ln in lines:
            f.write(ln + "\n")


class TestSignalLabV2IsolationAndVerify(unittest.TestCase):
    def test_physical_dev_truncation_zero_sealed_and_excludes_future_ipo(self) -> None:
        dates = [
            "2026-06-12", "2026-06-15",
            "2026-06-16", "2026-06-30",
            "2026-07-02", "2026-07-06",
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "full_data"
            cache = Path(td) / "cache"
            root.mkdir(parents=True, exist_ok=True)
            cache.mkdir(parents=True, exist_ok=True)
            (root / "manifest.json").write_text(
                json.dumps({"universe_symbols": ["HK.00700", "HK.09999"]}), encoding="utf-8"
            )

            daily_700 = ["time_key,open,high,low,close,volume"]
            for i, d in enumerate(dates):
                px = 100.0 + i
                daily_700.append(f"{d} 00:00:00,{px},{px+1},{px-1},{px},100000")
            _write_gz(root / "daily" / "HK.00700.csv.gz", daily_700)
            _write_gz(root / "index" / "HK.800000_daily.csv.gz", daily_700)
            _write_gz(root / "index" / "HK.800700_daily.csv.gz", daily_700)

            # Future IPO HK.09999 only exists in sealed July dates!
            daily_ipo = ["time_key,open,high,low,close,volume", "2026-07-02 00:00:00,50,51,49,50,10000"]
            _write_gz(root / "daily" / "HK.09999.csv.gz", daily_ipo)

            m1_700 = ["code,time_key,open,high,low,close,volume"]
            m1_ipo = ["code,time_key,open,high,low,close,volume"]
            idx_m1 = ["time_key,open,high,low,close,volume"]
            for d in dates:
                for m in range(35):
                    hh = 9 + (31 + m) // 60
                    mm = (31 + m) % 60
                    tk = f"{d} {hh:02d}:{mm:02d}:00"
                    m1_700.append(f"HK.00700,{tk},100,101,99,100.5,1000")
                    idx_m1.append(f"{tk},20000,20010,19990,20005,1000")
                    if d >= "2026-07-02":
                        m1_ipo.append(f"HK.09999,{tk},50,51,49,50.2,1000")
            _write_gz(root / "bars_1m" / "HK.00700.csv.gz", m1_700)
            _write_gz(root / "bars_1m" / "HK.09999.csv.gz", m1_ipo)
            _write_gz(root / "index" / "HK.800000_1m.csv.gz", idx_m1)
            _write_gz(root / "index" / "HK.800700_1m.csv.gz", idx_m1)

            dqe_full = {
                "HK.00700": {d: {"tot_vol": 500, "has_1dte_all": 0.0, "has_1dte_monthly": 0.0} for d in dates},
                "HK.09999": {"2026-07-02": {"tot_vol": 100, "has_1dte_all": 0.0, "has_1dte_monthly": 0.0}},
            }
            with gzip.open(cache / "hkex_dqe_raw_full.json.gz", "wt", encoding="utf-8") as f:
                json.dump(dqe_full, f)

            dev_root = prepare_dev_truncated_dataset(root, cache, force_rebuild=True)
            dev_manifest = json.loads((dev_root / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(dev_manifest["universe_symbols"], ["HK.00700"])
            self.assertFalse((dev_root / "daily" / "HK.09999.csv.gz").exists())

            audit = audit_dev_tree_zero_sealed(dev_root, cache / DEV_DQE_FILENAME)
            self.assertTrue(audit["zero_sealed_verified"])
            self.assertLess(audit["max_daily_date"], SEALED_TEST_START)
            self.assertLessEqual(audit["max_1m_date"], DEV_END)
            self.assertLessEqual(audit["max_option_date"], DEV_END)

            # Injecting a single sealed date MUST fail audit loudly
            _write_gz(dev_root / "daily" / "HK.00700.csv.gz", daily_700)
            with self.assertRaises(SealedTestAccessError):
                audit_dev_tree_zero_sealed(dev_root, cache / DEV_DQE_FILENAME)

    def test_sealed_split_blocks_without_unlock_env(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "data"
            cache = Path(td) / "cache"
            root.mkdir()
            cache.mkdir()
            prev = os.environ.pop(SEALED_UNLOCK_ENV, None)
            try:
                with self.assertRaises(SealedTestAccessError):
                    load_dev_panels(root, cache, start_date="2026-07-01", end_date="2026-11-27", split="blind", allow_sealed=True)
                with self.assertRaises(SealedTestAccessError):
                    load_dev_panels(root, cache, start_date="2025-12-01", end_date="2026-07-02", split="dev")
            finally:
                if prev is not None:
                    os.environ[SEALED_UNLOCK_ENV] = prev

    def test_full_interval_purged_cscv_blocks_cross_block_bridge(self) -> None:
        # 20 eval dates -> 2 dates per block across 10 blocks; a 10d trade from day 0 exits on day 10 (block 5!)
        eval_dates = [f"2026-01-{d + 1:02d}" for d in range(20)]
        date_to_block = {d: min(CSCV_BLOCKS - 1, (i * CSCV_BLOCKS) // 20) for i, d in enumerate(eval_dates)}
        # Construct ONLY 10d horizon positive in block 0 (spanning blocks 0..5!) and negative everywhere else
        n_h = len(HORIZONS)
        net0 = np.full((2, n_h), -0.01, dtype=np.float64)
        # Trade 0 at day 0 (block 0): 10d exit lands on day 10 (block 5), crossing blocks 1,2,3,4!
        net0[0, 13] = 0.20  # 7d -> day 7 (block 3)
        net0[0, 14] = 0.20  # 10d -> day 10 (block 5)
        # Trade 1 at day 10 (block 5): 7d..10d negative
        net0[1, 13] = -0.05
        net0[1, 14] = -0.05
        # With full-interval purging, trade 0 requires ALL blocks 0..5 inside IS (6 blocks > 5 IS blocks),
        # so it can NEVER enter ANY 5-block IS fold -> CSCV must be 0.0!
        share = _compute_cscv_positive_share_leak_free(
            net0, net0, [eval_dates[0], eval_dates[10]], date_to_block, eval_dates=eval_dates
        )
        self.assertEqual(share, 0.0)

    def test_without_replacement_same_slot_draws_distinct_indices(self) -> None:
        rng = np.random.default_rng(7)
        draws = _draw_distinct_indices(rng, k=10, c=4, n_perm=500)
        self.assertEqual(draws.shape, (500, 4))
        for row in draws:
            self.assertEqual(len(set(row.tolist())), 4)

    def test_point_in_time_option_pool_excludes_non_option_stocks(self) -> None:
        tks = tuple(f"2026-03-10 09:{31 + i:02d}:00" for i in range(40))
        opens = np.full(40, 100.0, dtype=np.float32)
        closes_opt = np.linspace(100.0, 102.0, 40, dtype=np.float32)
        closes_no_opt = np.linspace(100.0, 120.0, 40, dtype=np.float32)  # Huge return on non-option stock
        vols = np.full(40, 5000.0, dtype=np.float32)
        p_opt = DayPanel(
            symbol="HK.00700", date="2026-03-10", time_keys=tks,
            opens=opens, highs=closes_opt, lows=opens, closes=closes_opt, volumes=vols,
            atr_pct=0.05, features={"m5_closed": np.ones(40, dtype=np.float32)},
            available_sources=frozenset({"intraday_bars", "hkex_options"}),
            future_closes={}, future_dates={}, scalar_features={"opt_has_data": 1.0},
        )
        p_no_opt = DayPanel(
            symbol="HK.00522", date="2026-03-10", time_keys=tks,
            opens=opens, highs=closes_no_opt, lows=opens, closes=closes_no_opt, volumes=vols,
            atr_pct=0.05, features={"m5_closed": np.ones(40, dtype=np.float32)},
            available_sources=frozenset({"intraday_bars"}),
            future_closes={}, future_dates={}, scalar_features={},
        )
        u = VerifyUniverse([p_opt, p_no_opt], ["2026-03-10"], split="dev")
        # Option pool on (2026-03-10, slot=5) MUST have only 1 stock (HK.00700), NOT 2!
        self.assertEqual(len(u.pool_0m_matrix[("2026-03-10", 5)]), 2)
        self.assertEqual(len(u.opt_pool_0m_matrix[("2026-03-10", 5)]), 1)
        spec_opt = SignalSpec(
            signal_id="opt_only", name="Opt", description="Opt",
            sources=("hkex_options", "intraday_bars"),
            long_expr="opt_has_data >= 1 and m5_closed >= 1",
        )
        tr = extract_trades(spec_opt, u)
        self.assertTrue(tr.uses_options_pool)
        # Since HK.00700 is the sole option stock, its excess return vs option pool is 0 - COST_RATE (-12bp), not dragged by HK.00522's +20%!
        close_idx = HORIZONS.index("close")
        self.assertAlmostEqual(float(tr.exc_net_0m[0, close_idx]), -0.0012, places=4)

    def test_horizon_band_scopes_plateau_to_intraday_only(self) -> None:
        # Intraday is negative (-0.5%), multi-day is huge (+10%): intraday band MUST find NO plateau!
        tks = tuple(f"2026-03-{d:02d} 09:{31 + i:02d}:00" for d in [2] for i in range(40))
        panels = []
        dates = [f"2026-03-{d:02d}" for d in range(2, 16) if d not in (7, 8, 14, 15)]
        for d in dates:
            tks_d = tuple(f"{d} 09:{31 + i:02d}:00" for i in range(40))
            opens = np.full(40, 100.0, dtype=np.float32)
            closes = np.linspace(100.0, 99.0, 40, dtype=np.float32)
            vols = np.full(40, 5000.0, dtype=np.float32)
            panels.append(DayPanel(
                symbol="HK.00700", date=d, time_keys=tks_d,
                opens=opens, highs=opens, lows=closes, closes=closes, volumes=vols,
                atr_pct=0.03, features={"m5_closed": np.ones(40, dtype=np.float32)},
                available_sources=frozenset({"intraday_bars"}),
                future_closes={hd: 112.0 for hd in range(1, 11)}, future_dates={},
            ))
        u = VerifyUniverse(panels, dates, split="dev")
        spec_intra = SignalSpec(
            signal_id="intra_scoped", name="Intra", description="Intraday only",
            sources=("intraday_bars",), long_expr="m5_closed >= 1",
            metadata={"horizon_band": "intraday"},
        )
        res = verify_signal(spec_intra, u, n_perm=100, ledger_path=None)
        self.assertIsNone(res["absolute"]["plateau_window"])
        self.assertEqual(res["absolute"]["grade"], 0)

    def test_partial_option_record_and_signal_watch_fail_closed(self) -> None:
        raw_partial = {"2026-03-09": {"tot_vol": 400, "otm10_cv": 90}}
        feats = build_hkex_option_features_for_symbol(raw_partial, None, ["2026-03-09", "2026-03-10"])
        f = feats["2026-03-10"]
        self.assertTrue(math.isnan(f["opt_has_1dte_monthly"]))
        self.assertTrue(math.isnan(f["opt_otm10_call_share"]))
        self.assertTrue(math.isnan(f["opt_deep_otm_share"]))

        # Signal watch blocks blind_failed and missing status even with min_grade=0 and include_observation=True
        spec = SignalSpec(
            signal_id="s_watch", name="W", description="W",
            sources=("intraday_bars",), long_expr="m5_closed >= 1",
        )
        validate_signal_spec(spec)
        for bad_meta, expected_reason in [
            ({"status": "blind_failed", "best_grade": 0}, "blind_failed"),
            ({"best_grade": 5}, "missing_status"),
        ]:
            res = evaluate_symbol_snapshot(
                "HK.00700", {"m5_closed": 1.0}, frozenset({"intraday_bars"}), [(spec, bad_meta)],
                min_grade=0, include_observation=True,
            )
            self.assertEqual(res["loaded_signals"], [])
            self.assertEqual(res["skipped_signals"][0]["reason"], expected_reason)

    def test_live_signal_watch_passes_prev_close_for_intra_gap_pct(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_gz(
                root / "daily" / "HK.00700.csv.gz",
                [
                    "time_key,open,high,low,close,volume",
                    "2026-03-09 00:00:00,100.0,101.0,99.0,100.0,100000",
                    "2026-03-10 00:00:00,101.0,102.0,99.5,100.2,100000",
                ],
            )
            m1_lines = ["code,time_key,open,high,low,close,volume"]
            for m in range(20):
                px = 101.0 - 0.05 * m
                m1_lines.append(f"HK.00700,2026-03-10 09:{31 + m:02d}:00,{px},{px+0.1},{px-0.1},{px},5000")
            _write_gz(root / "bars_1m" / "HK.00700.csv.gz", m1_lines)

            feats, avail, _ = _load_symbol_snapshot(
                "HK.00700", root, "2026-03-10", ["2026-03-09", "2026-03-10"],
                {}, {}, {}, {}, {}, {}, {},
            )
            self.assertIn("daily_bars", avail)
            self.assertIn("intraday_bars", avail)
            self.assertTrue(math.isfinite(feats["intra_gap_pct"]))
            self.assertAlmostEqual(feats["intra_gap_pct"], 0.01, places=5)

    def test_flat_open_float32_rounding_produces_zero_gap_in_research_loader(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "dev_data_v2"
            cache = Path(td) / "cache"
            cache.mkdir(parents=True)
            (root / "manifest.json").parent.mkdir(parents=True)
            (root / "manifest.json").write_text(json.dumps({"universe_symbols": ["HK.00004"]}), encoding="utf-8")
            (root / DEV_TRUNCATED_MARKER).write_text("{}", encoding="utf-8")

            daily = [
                "time_key,open,high,low,close,volume",
                "2026-05-12 00:00:00,27.50,27.80,27.40,27.68,100000",
                "2026-05-13 00:00:00,27.68,27.80,27.40,27.50,100000",
            ]
            _write_gz(root / "daily" / "HK.00004.csv.gz", daily)
            _write_gz(root / "index" / "HK.800000_daily.csv.gz", daily)
            _write_gz(root / "index" / "HK.800700_daily.csv.gz", daily)

            m1 = ["code,time_key,open,high,low,close,volume"]
            idx_m1 = ["time_key,open,high,low,close,volume"]
            for m in range(35):
                hh = 9 + (31 + m) // 60
                mm = (31 + m) % 60
                tk = f"2026-05-13 {hh:02d}:{mm:02d}:00"
                m1.append(f"HK.00004,{tk},27.68,27.70,27.60,27.62,5000")
                idx_m1.append(f"{tk},20000,20010,19990,20005,1000")
            _write_gz(root / "bars_1m" / "HK.00004.csv.gz", m1)
            _write_gz(root / "index" / "HK.800000_1m.csv.gz", idx_m1)
            _write_gz(root / "index" / "HK.800700_1m.csv.gz", idx_m1)

            panels, _ = load_dev_panels(
                root, cache, start_date="2026-05-13", end_date="2026-05-13",
                split="dev", require_prebuilt_dev=True,
            )
            self.assertEqual(len(panels), 1)
            gap = float(panels[0].features["intra_gap_pct"][0])
            self.assertEqual(gap, 0.0)
            self.assertFalse(gap > 0.0)

    def test_missing_benchmark_and_partial_monthly_dqe_emit_nan(self) -> None:
        rows = [
            {"time_key": f"2026-01-{d:02d}", "open": "100", "high": "102", "low": "99", "close": str(100 + d), "volume": "1000"}
            for d in range(1, 10)
        ]
        daily, _ = build_daily_features_for_symbol(rows, {}, {}, {}, ["2026-01-09"])
        d_feat = daily["2026-01-09"]
        self.assertTrue(math.isnan(d_feat["d1_hsi_ret_1d"]))
        self.assertTrue(math.isnan(d_feat["d1_hsi_ret_5d"]))
        self.assertTrue(math.isnan(d_feat["d1_rel_hsi_5d"]))
        self.assertTrue(math.isnan(d_feat["d1_market_breadth"]))

        raw_partial = {"2026-03-09": {"has_1dte_monthly": 1, "dte1_mon_cv": 100}}
        opt_feats = build_hkex_option_features_for_symbol(raw_partial, None, ["2026-03-09", "2026-03-10"])
        self.assertTrue(math.isnan(opt_feats["2026-03-10"]["opt_dte1_mon_call_share"]))
        self.assertTrue(math.isnan(opt_feats["2026-03-10"]["opt_call_share"]))

    def test_dev_audit_and_cached_universe_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            empty_dir = Path(td) / "index"
            empty_dir.mkdir()
            with self.assertRaises(SealedTestAccessError):
                audit_dev_tree_zero_sealed(empty_dir)
            with self.assertRaises(SealedTestAccessError):
                load_dev_panels(empty_dir, Path(td), split="dev", require_prebuilt_dev=True)

        tks = tuple(f"2026-07-02 09:{31 + i:02d}:00" for i in range(35))
        arr = np.full(35, 100.0, dtype=np.float32)
        sealed_panel = DayPanel(
            symbol="HK.00700", date="2026-07-02", time_keys=tks,
            opens=arr, highs=arr, lows=arr, closes=arr, volumes=arr,
            atr_pct=0.02, features={}, available_sources=frozenset({"intraday_bars"}),
            future_closes={}, future_dates={}, scalar_features={},
        )
        fake_uni = type("FakeUni", (), {
            "split": "dev",
            "eval_dates": ["2026-06-15"],
            "prepared": [type("P", (), {"panel": sealed_panel})()],
        })()
        with self.assertRaises(SealedTestAccessError):
            validate_cached_dev_universe(fake_uni)  # type: ignore[arg-type]

    def test_verifier_boundaries_fail_closed_and_cscv_tail_clamping(self) -> None:
        # 1. Unknown horizon_band must raise ValueError
        bad_band = SignalSpec(
            signal_id="bad_band", name="Bad", description="Bad",
            sources=("intraday_bars",), long_expr="m5_closed >= 1",
            metadata={"horizon_band": "intrady"},
        )
        with self.assertRaises(ValueError):
            resolve_horizon_band(bad_band)

        # 2. Strict without-replacement draw raises when c > k
        rng = np.random.default_rng(1)
        with self.assertRaises(ValueError):
            _draw_distinct_indices(rng, k=2, c=3, n_perm=10)

        # 3. Empty option pool NEVER falls back to non-option stock pool
        tks = tuple(f"2026-03-10 09:{31 + i:02d}:00" for i in range(40))
        arr = np.full(40, 100.0, dtype=np.float32)
        p_no_opt = DayPanel(
            symbol="HK.00522", date="2026-03-10", time_keys=tks,
            opens=arr, highs=arr, lows=arr, closes=arr, volumes=arr,
            atr_pct=0.02, features={"m5_closed": np.ones(40, dtype=np.float32)},
            available_sources=frozenset({"intraday_bars"}),
            future_closes={}, future_dates={}, scalar_features={},
        )
        u_no_opt = VerifyUniverse([p_no_opt], ["2026-03-10"], split="dev")
        opt_mat, opt_m0, opt_m2 = u_no_opt.get_pool_views(True)
        self.assertEqual(opt_mat, {})
        self.assertEqual(opt_m0, {})
        self.assertEqual(opt_m2, {})

        # 4. CSCV tail exit clamping: entries at indices 12 and 17 on 20 dates with 7d/10d positive
        # both span through block 9 -> NO split can separate them into IS vs OOS -> 0.0!
        eval_dates = [f"2026-01-{d + 1:02d}" for d in range(20)]
        date_to_block = {d: min(CSCV_BLOCKS - 1, (i * CSCV_BLOCKS) // 20) for i, d in enumerate(eval_dates)}
        net0 = np.full((2, len(HORIZONS)), -0.01, dtype=np.float64)
        net0[0, 13] = 0.05
        net0[0, 14] = 0.05
        net0[1, 13] = 0.05
        net0[1, 14] = 0.05
        share = _compute_cscv_positive_share_leak_free(
            net0, net0, [eval_dates[12], eval_dates[17]], date_to_block, eval_dates=eval_dates
        )
        self.assertEqual(share, 0.0)

    def test_ledger_band_key_and_final_grade_sync(self) -> None:
        ledger_path = Path(__file__).resolve().parents[1] / "trial_ledger_v2.jsonl"
        if ledger_path.is_file():
            self.assertEqual(count_ledger_hypotheses(ledger_path), 122)

        spec = SignalSpec(
            signal_id="s_grade", name="G", description="G",
            sources=("intraday_bars",), long_expr="m5_closed >= 1",
            metadata={"horizon_band": "swing", "family": "f1_call_mania_short"},
        )
        board_wave_g1 = {
            "grade": 1, "rank_score": 74.42, "n_triggers": 95, "n_trades": 93, "active_days": 56,
            "unfillable_rate": 0.02, "delay_fill_rate": 0.98,
            "plateau_window": "7d..10d", "plateau_span_idx": [13, 14],
            "mean_0m_bp": 183.38, "mean_2m_bp": 189.85, "delay_retention": 1.035,
            "profit_factor": 1.843, "win_rate": 0.62, "cscv_pos_share": 0.988,
            "param_survival": 1.0, "p_raw": 0.0009, "p_adj": 0.06949,
            "excl_top_sym_ok": True, "excl_top_day_ok": True, "fail_reasons": [],
        }
        entry = build_frozen_candidate_entry(
            {
                "signal_id": "s_grade", "direction": "long", "horizon_band": "swing",
                "family": "f1_call_mania_short", "spec": spec.to_dict(),
                "expr_hash": spec.expr_hash(), "best_board": "excess",
                "best_grade": 1, "best_rank_score": 74.42, "uses_options_pool": False,
                "absolute": dict(board_wave_g1, p_raw=0.0008, p_adj=0.06204),
                "excess": board_wave_g1,
            },
            final_total_trials=122,
        )
        self.assertEqual(entry["dev_summary"]["absolute"]["grade"], 1)
        self.assertEqual(entry["dev_summary"]["excess"]["grade"], 0)
        self.assertEqual(entry["dev_summary"]["best_board"], "absolute")

    def test_diagnostics_float64_mfe_exact_and_gap_through_stop_pricing(self) -> None:
        tks = tuple(f"2026-03-25 09:{31 + i:02d}:00" for i in range(40))
        # Case A: entry 100.0 -> high 102.0 exact 2% MFE must satisfy mfe_ge_2pct == 1.0
        opens_a = np.full(40, 100.0, dtype=np.float32)
        highs_a = np.full(40, 100.0, dtype=np.float32)
        highs_a[15] = 102.0
        lows_a = np.full(40, 100.0, dtype=np.float32)
        closes_a = np.full(40, 100.5, dtype=np.float32)
        trig = np.zeros(40, dtype=np.float32)
        trig[10] = 1.0
        p_a = DayPanel(
            symbol="HK.00700", date="2026-03-25", time_keys=tks,
            opens=opens_a, highs=highs_a, lows=lows_a, closes=closes_a,
            volumes=np.full(40, 5000.0, dtype=np.float32), atr_pct=0.05,
            features={"m5_closed": trig}, available_sources=frozenset({"intraday_bars"}),
            future_closes={}, future_dates={}, scalar_features={},
        )
        u_a = VerifyUniverse([p_a], ["2026-03-25"], split="dev")
        spec = SignalSpec(
            signal_id="s_diag", name="D", description="D",
            sources=("intraday_bars",), long_expr="m5_closed >= 1",
        )
        st_a = compute_candidate_mfe_stats(spec, u_a, build_intraday_mfe_tables(u_a))
        self.assertEqual(st_a["mfe_ge_2pct"], 1.0)
        self.assertEqual(st_a["mfe_p50_bp"], 200.0)

        # Case B: entry 1.12779, bar 12 gaps down to 1.10779 flat -> must book -189.34bp, NOT -162bp
        opens_b = np.full(40, 1.12779, dtype=np.float32)
        highs_b = np.full(40, 1.12779, dtype=np.float32)
        lows_b = np.full(40, 1.12779, dtype=np.float32)
        closes_b = np.full(40, 1.12779, dtype=np.float32)
        opens_b[12:] = 1.10779
        highs_b[12:] = 1.10779
        lows_b[12:] = 1.10779
        closes_b[12:] = 1.10779
        p_b = DayPanel(
            symbol="HK.01359", date="2026-03-25", time_keys=tks,
            opens=opens_b, highs=highs_b, lows=lows_b, closes=closes_b,
            volumes=np.full(40, 5000.0, dtype=np.float32), atr_pct=0.05,
            features={"m5_closed": trig}, available_sources=frozenset({"intraday_bars"}),
            future_closes={}, future_dates={}, scalar_features={},
        )
        u_b = VerifyUniverse([p_b], ["2026-03-25"], split="dev")
        st_b = compute_candidate_mfe_stats(spec, u_b, build_intraday_mfe_tables(u_b))
        self.assertAlmostEqual(st_b["barrier_tp2_sl15_bp"], -189.34, places=1)


if __name__ == "__main__":
    unittest.main()
