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

from studies.signal_lab.signal_spec import SignalSpec, validate_signal_spec
from studies.signal_lab.sources import (
    DEV_DQE_FILENAME,
    DEV_END,
    SEALED_TEST_START,
    SEALED_UNLOCK_ENV,
    SEALED_UNLOCK_TOKEN,
    DayPanel,
    SealedTestAccessError,
    audit_dev_tree_zero_sealed,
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
    extract_trades,
    verify_signal,
)
from watch.signal_watch import evaluate_symbol_snapshot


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


if __name__ == "__main__":
    unittest.main()
