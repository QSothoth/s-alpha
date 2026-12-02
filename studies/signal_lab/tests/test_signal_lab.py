"""Anti-cheat, isolation, feature parity & live-watch unit tests for Signal Lab."""
from __future__ import annotations

from datetime import date
import gzip
import json
import math
import os
from pathlib import Path
import tempfile
import unittest

import numpy as np

from studies.signal_lab.signal_spec import (
    SignalComplexityError,
    SignalSpec,
    SourceContractError,
    evaluate_signal_scalar,
    evaluate_signal_vectorized,
    validate_signal_spec,
)
from studies.signal_lab.sources import (
    DEV_DQE_FILENAME,
    DEV_END,
    DEV_START,
    DEV_TRUNCATED_MARKER,
    SEALED_TEST_START,
    DayPanel,
    SealedTestAccessError,
    SplitLeakageError,
    audit_dev_tree_zero_sealed,
    build_daily_features_for_symbol,
    build_hkex_option_features_for_symbol,
    compute_non_repainting_intraday_features,
    guard_date_access,
    guard_label_horizon,
    load_dev_panels,
    parse_hkex_dqe_html,
    prepare_dev_truncated_dataset,
    safe_one_sided_share,
    safe_vol_ratio,
)
from studies.signal_lab.splits import SEALED_UNLOCK_ENV
from studies.signal_lab.verify_v3 import VerifyUniverseV3, _draw_distinct_indices, extract_trades_v3, verify_signal_v3
from watch.signal_watch import _load_symbol_snapshot, available_sources, evaluate_symbol_snapshot


def _make_hk_day_time_keys(day_str: str, n_bars: int = 120) -> list[str]:
    out = []
    # Exact OpenD HK end-stamped continuous bars: AM 09:31..12:00 (150 bars), PM 13:01..16:00 (180 bars)
    for i in range(n_bars):
        total_min = (9 * 60 + 31 + i) if i < 150 else (13 * 60 + 1 + (i - 150))
        out.append(f"{day_str} {total_min // 60:02d}:{total_min % 60:02d}:00")
    return out


def _write_gz(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


class TestSignalLabAntiCheat(unittest.TestCase):
    def test_sealed_holdout_physical_lock(self) -> None:
        guard_date_access(DEV_END)  # OK
        with self.assertRaises(SealedTestAccessError):
            guard_date_access(SEALED_TEST_START)
        with self.assertRaises(SealedTestAccessError):
            guard_date_access("2026-09-10")

    def test_dynamic_embargo_leakage_blocked(self) -> None:
        cal = [
            f"2026-06-{d:02d}" for d in range(1, 31) if date(2026, 6, d).weekday() < 5
        ] + [
            f"2026-07-{d:02d}" for d in range(1, 16) if date(2026, 7, d).weekday() < 5
        ]
        # Entry on DEV_END (2026-06-15) with 10d horizon stays <= 2026-06-30 < 2026-07-01 (passes)
        guard_label_horizon("2026-06-15", "2026-06-30", max_horizon_days=10, trading_days=cal, split="dev")
        # Exit crossing 2026-07-01 must fail
        with self.assertRaises(SplitLeakageError):
            guard_label_horizon("2026-06-15", "2026-07-02", max_horizon_days=10, trading_days=cal, split="dev")
        # Dynamic embargo: larger horizon (15d) from 2026-06-15 lands on >= 2026-07-01 -> must fail!
        with self.assertRaises(SplitLeakageError):
            guard_label_horizon("2026-06-15", None, max_horizon_days=15, trading_days=cal, split="dev")
        # Entry outside dev range (inside embargo gap 2026-06-16..30) must fail
        with self.assertRaises(SplitLeakageError):
            guard_label_horizon("2026-06-18", "2026-06-19", max_horizon_days=1, trading_days=cal, split="dev")

    def test_future_tampering_zero_diff_non_repainting(self) -> None:
        rng = np.random.default_rng(7)
        n = 180
        tks = _make_hk_day_time_keys("2026-03-10", n)
        closes = 100.0 * np.cumprod(1.0 + rng.normal(0.0, 0.002, size=n))
        opens = np.concatenate(([100.0], closes[:-1]))
        highs = np.maximum(opens, closes) * 1.002
        lows = np.minimum(opens, closes) * 0.998
        vols = rng.uniform(1000.0, 50000.0, size=n)

        base = compute_non_repainting_intraday_features(tks, opens, highs, lows, closes, vols)

        # Wildly tamper all bars AFTER cutoff t = 73 (mid-5m, mid-15m, mid-30m, mid-60m bucket!)
        cutoff = 73
        o2, h2, l2, c2, v2 = opens.copy(), highs.copy(), lows.copy(), closes.copy(), vols.copy()
        c2[cutoff + 1:] *= 3.5
        o2[cutoff + 1:] *= 3.5
        h2[cutoff + 1:] *= 4.0
        l2[cutoff + 1:] *= 0.2
        v2[cutoff + 1:] *= 99.0

        tampered = compute_non_repainting_intraday_features(tks, o2, h2, l2, c2, v2)
        for fname, arr1 in base.items():
            arr2 = tampered[fname]
            np.testing.assert_array_equal(arr1[:cutoff + 1], arr2[:cutoff + 1],
                                          err_msg=f"Future tampering leaked into {fname}")

    def test_ast_source_contract_and_complexity_locks(self) -> None:
        # 1. Undeclared source field rejected
        bad_src = SignalSpec(
            signal_id="bad_src",
            name="Bad",
            description="Uses hkex_options without declaring it",
            sources=("intraday_bars",),
            long_expr="opt_otm5_cv_ratio > 2.0 and m5_ret > 0",
        )
        with self.assertRaises(SourceContractError):
            validate_signal_spec(bad_src)

        # 2. Hardcoded ticker / date string constant rejected
        bad_str = SignalSpec(
            signal_id="bad_str",
            name="Bad",
            description="Hardcoded string",
            sources=("intraday_bars",),
            long_expr="m5_ret > 0 and 'HK.00700' != ''",
        )
        with self.assertRaises(SourceContractError):
            validate_signal_spec(bad_str)

        # 3. Forbidden I/O call rejected
        bad_io = SignalSpec(
            signal_id="bad_io",
            name="Bad",
            description="Forbidden call",
            sources=("intraday_bars",),
            long_expr="open('/etc/passwd') == 0",
        )
        with self.assertRaises(SourceContractError):
            validate_signal_spec(bad_io)

        # 4. Complexity cap enforced
        too_complex = SignalSpec(
            signal_id="too_big",
            name="Complex",
            description="Too many clauses",
            sources=("intraday_bars",),
            long_expr=" and ".join([f"m5_ret > {i * 0.001}" for i in range(15)]),
        )
        with self.assertRaises(SignalComplexityError):
            validate_signal_spec(too_complex)

    def test_zero_safe_option_math_zero_sample_loss(self) -> None:
        # Prior median = 0, current vol = 50 -> 50.0 (never div-by-zero / NaN)
        self.assertEqual(safe_vol_ratio(50.0, 0.0), 50.0)
        # Put = 0, Call = 120 -> 1.0 (one-sided surge preserved!)
        self.assertEqual(safe_one_sided_share(120.0, 0.0), 1.0)
        # Call = 0, Put = 120 -> 0.0
        self.assertEqual(safe_one_sided_share(0.0, 120.0), 0.0)
        # Both 0 -> 0.5 neutral
        self.assertEqual(safe_one_sided_share(0.0, 0.0), 0.5)

        # Multi-day sequence with all-zero prior days + sudden one-sided deep-OTM call surge
        raw_days = {}
        dates = [f"2026-01-{d:02d}" for d in range(5, 25)]
        for i, d in enumerate(dates[:-1]):
            raw_days[d] = {
                "tot_vol": 0 if i < 15 else 500,
                "tot_cv": 0 if i < 15 else 500,
                "tot_pv": 0,
                "tot_oi_c": 100, "tot_oi_p": 0,
                "otm5_cv": 0 if i < 15 else 300,
                "otm5_pv": 0,
                "otm5_cd": 0, "otm5_pd": 0,
                "otm10_cv": 0 if i < 15 else 250,
                "otm10_pv": 0,
                "otm10_cd": 0, "otm10_pd": 0,
                "otm15_cv": 0, "otm15_pv": 0,
                "iv_otm10_cv": 0, "iv_otm10_pv": 0,
                "iv_otm15_cv": 0, "iv_otm15_pv": 0,
                "has_1dte_all": 1 if i == 16 else 0,
                "has_1dte_monthly": 0,
                "dte1_all_cv": 200 if i == 16 else 0,
                "dte1_all_pv": 0,
                "dte1_all_otm5_cv": 200 if i == 16 else 0,
                "dte1_all_otm5_pv": 0,
                "dte1_all_otm10_cv": 0, "dte1_all_otm10_pv": 0,
                "dte1_all_iv10_cv": 0, "dte1_all_iv10_pv": 0,
                "dte1_mon_cv": 0, "dte1_mon_pv": 0,
                "dte1_mon_otm5_cv": 0, "dte1_mon_otm5_pv": 0,
                "dte1_mon_otm10_cv": 0, "dte1_mon_otm10_pv": 0,
                "dte1_mon_iv10_cv": 0, "dte1_mon_iv10_pv": 0,
                "iv_c5": 30.0, "iv_p5": 30.0,
            }
        feats = build_hkex_option_features_for_symbol(raw_days, None, dates[1:])
        # Zero sample loss: every trading date after day 0 gets finite features!
        self.assertEqual(len(feats), len(dates) - 1)
        surge_day = feats[dates[16]]  # aligned to T-1 (index 15 where otm10_cv jumped 0 -> 250)
        self.assertEqual(surge_day["opt_otm10_cv_ratio"], 250.0)
        self.assertEqual(surge_day["opt_otm10_call_share"], 1.0)
        for v in surge_day.values():
            self.assertTrue(np.isfinite(v))

    def test_hkex_dqe_parser_zero_summary_mismatch(self) -> None:
        sample_html = """<html><body><pre>
<A NAME="SUMMARY">
STOCK OPTIONS DAILY MARKET REPORT AS AT 23 JUL 2026
HKATS   UNDERLYING                          SUMMARY TRADING VOLUME             SUMMARY OPEN INTEREST      IV%
CODE    STOCK                            TOTAL      CALLS       PUTS       TOTAL       CALLS        PUTS    *
TCH TENCENT                 (00700)        360        260        100       1,250         850         400   30
CKH CKH HOLDINGS            (00001)         50         50          0         200         200           0   20
<A NAME="TCH">
CLASS TCH - TENCENT HOLDINGS LTD                  CLOSING PRICE HK$ 400.000
24JUL26   425.00 C      1.00      1.50      0.90      1.20      +0.10   30        150         500        +100
30JUL26   445.00 C      0.50      0.60      0.40      0.55      +0.05   32        100         300         +50
30JUL26 1,000.00 C      0.01      0.01      0.01      0.01       0.00   40         10          50          +5
24JUL26   375.00 P      1.00      1.20      0.80      1.00      -0.05   31        100         400         -20
<A NAME="CKH">
CLASS CKH - CKH HOLDINGS                          CLOSING PRICE HK$  70.000
30JUL26    75.00 C      0.50      0.60      0.40      0.50      +0.05   20         50         200         +10
</pre></body></html>"""
        per_sym, audit = parse_hkex_dqe_html(sample_html, "2026-07-23", "2026-07-24")
        self.assertEqual(audit["summary_mismatches"], 0)
        self.assertEqual(audit["date_header_mismatch"], 0)
        tch = per_sym["HK.00700"]
        # 24JUL26 is weekly 1DTE (since modal monthly expiry for JUL26 is 30JUL26 present in both TCH & CKH)
        self.assertEqual(tch["has_1dte_all"], 1)
        self.assertEqual(tch["has_1dte_monthly"], 0)
        self.assertEqual(tch["dte1_all_otm5_cv"], 150)  # 425/400 - 1 = 6.25% >= 5%
        self.assertEqual(tch["dte1_all_otm5_pv"], 100)  # (400-375)/400 = 6.25% >= 5%
        self.assertEqual(tch["otm10_cv"], 110)          # 445 (+11.25%) + 1,000 (+150%) comma strike!
        self.assertEqual(tch["otm15_cv"], 10)           # 1,000.00 comma strike >= 15% OTM

        # Also test HKEX fixed-width overflow where IV>=1,000 touches Change-in-Setl ("0.001,244")
        overflow_html = """<html><body><pre>
<A NAME="SUMMARY">
STOCK OPTIONS DAILY MARKET REPORT AS AT 23 DEC 2025
HKATS   UNDERLYING                          SUMMARY TRADING VOLUME             SUMMARY OPEN INTEREST      IV%
CODE    STOCK                            TOTAL      CALLS       PUTS       TOTAL       CALLS        PUTS    *
COG COUNTRY GARDEN          (02007)          5          0          5          23           0          23  999
<A NAME="COG">
CLASS COG - COUNTRY GARDEN                        CLOSING PRICE HK$  0.400
30DEC25     0.05 C      0.00      0.00      0.00      0.39       0.001,244          0           0            0
30DEC25     0.05 P      0.00      0.00      0.00      0.01       0.001,239          5          23            0
</pre></body></html>"""
        _, ov_audit = parse_hkex_dqe_html(overflow_html, "2025-12-23")
        self.assertEqual(ov_audit["summary_mismatches"], 0)

    def test_m1_regressions_pool_tie_clock_gap_and_stale_flow(self) -> None:
        from studies.signal_lab.sources import build_flow_and_vol_features

        # 1. Identical-to-pool signal MUST get p_raw == 1.0 (no float-tie false significance!)
        dates = [f"2026-01-{d:02d}" for d in range(5, 21) if date(2026, 1, d).weekday() < 5]
        tks = tuple(_make_hk_day_time_keys("2026-01-05", 100))
        panels = []
        for d in dates:
            tks_d = tuple(_make_hk_day_time_keys(d, 100))
            closes = np.linspace(100.0, 103.0, 100, dtype=np.float32)
            opens = np.concatenate(([np.float32(100.0)], closes[:-1]))
            vols = np.full(100, 10000.0, dtype=np.float32)
            for sym in ("HK.00001", "HK.00002"):
                feats = {
                    "m5_closed": np.ones(100, dtype=np.float32),
                    "m5_vol_ratio": np.full(100, 3.0, dtype=np.float32),
                }
                panels.append(DayPanel(
                    symbol=sym, date=d, time_keys=tks_d,
                    opens=opens, highs=closes, lows=opens, closes=closes, volumes=vols,
                    atr_pct=0.03, features=feats, available_sources=frozenset({"intraday_bars"}),
                    future_closes={}, future_dates={},
                ))
        u_tie = VerifyUniverseV3(panels, dates, split="dev")
        tie_spec = SignalSpec(
            signal_id="tie_test", name="Tie", description="Identical to pool",
            sources=("intraday_bars",), long_expr="m5_closed >= 1 and m5_vol_ratio >= 2.0",
        )
        with tempfile.TemporaryDirectory() as td:
            r_tie = verify_signal_v3(tie_spec, u_tie, n_perm=200, ledger_path=Path(td) / "tie.jsonl")
            self.assertEqual(r_tie["stock"]["p_stock_qual"], 1.0)
            self.assertEqual(r_tie["grade"], 0)

        # 3. Real clock check: missing minute gap (14:00 -> 15:54) must NOT fill; post-close intraday horizons must be NaN
        gap_panel = DayPanel(
            symbol="HK.00700", date="2026-02-02",
            time_keys=("2026-02-02 14:00:00", "2026-02-02 15:54:00", "2026-02-02 15:55:00", "2026-02-02 15:56:00"),
            opens=np.array([100.0, 101.0, 101.5, 102.0], dtype=np.float64),
            highs=np.array([100.5, 101.5, 102.0, 102.5], dtype=np.float64),
            lows=np.array([99.5, 100.5, 101.0, 101.5], dtype=np.float64),
            closes=np.array([100.0, 101.2, 101.8, 102.2], dtype=np.float64),
            volumes=np.array([5000.0, 5000.0, 5000.0, 5000.0], dtype=np.float32),
            atr_pct=0.03, features={}, available_sources=frozenset({"intraday_bars"}),
            future_closes={}, future_dates={},
        )
        prep = VerifyUniverseV3._prepare_one(gap_panel)
        self.assertFalse(bool(prep.fillable_0m[0]))  # 14:00 -> 15:54 is NOT next minute!
        self.assertTrue(bool(prep.fillable_0m[1]))   # 15:54 -> 15:55 IS next minute
        # At 15:55 entry, 10m..180m (indices 2..9 in HORIZONS_V3) are past 15:59 close -> MUST all be NaN!
        self.assertTrue(np.all(np.isnan(prep.gross_ret_0m[1, 2:10])))

        # 4. Stale January flow does NOT leak into July 31, and HV-only does NOT produce opend_vol
        raw_feat = {
            "2026-01-10": {"in_flow": 0.0, "main_in_flow": 0.0, "hv": 30.0, "iv": 0.0},
            "2026-01-12": {"in_flow": 1e6, "main_in_flow": 5e5, "hv": 30.0, "iv": 32.0},
        }
        d_rows = [{"time_key": "2026-01-12", "open": "10", "high": "11", "low": "9", "close": "10", "volume": "1000000"}]
        fl, vl = build_flow_and_vol_features(raw_feat, d_rows, ["2026-01-13", "2026-07-31"])
        self.assertIn("2026-01-13", fl)
        self.assertIn("2026-01-13", vl)
        self.assertNotIn("2026-07-31", fl)  # Stale (>10d old) rejected!
        self.assertNotIn("2026-07-31", vl)  # Stale (>10d old) rejected!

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
            _write_gz(root / "daily" / "HK.09999.csv.gz", [
                "time_key,open,high,low,close,volume",
                "2026-07-02 00:00:00,50,51,49,50,10000",
            ])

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

            _write_gz(dev_root / "daily" / "HK.00700.csv.gz", daily_700)
            with self.assertRaises(SealedTestAccessError):
                audit_dev_tree_zero_sealed(dev_root, cache / DEV_DQE_FILENAME)

    def test_sealed_split_and_loader_and_watch_fail_closed(self) -> None:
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

        # Without-replacement draws must never duplicate an index
        rng = np.random.default_rng(7)
        draws = _draw_distinct_indices(rng, k=10, c=4, n_perm=300)
        self.assertEqual(draws.shape, (300, 4))
        for row in draws:
            self.assertEqual(len(set(row.tolist())), 4)

        # Missing benchmark & partial DQE emit NaN (never fill-zero!)
        rows = [
            {"time_key": f"2026-01-{d:02d}", "open": "100", "high": "102", "low": "99", "close": str(100 + d), "volume": "1000"}
            for d in range(1, 10)
        ]
        daily, _ = build_daily_features_for_symbol(rows, {}, {}, {}, ["2026-01-09"])
        self.assertTrue(math.isnan(daily["2026-01-09"]["d1_rel_hsi_5d"]))
        opt_partial = build_hkex_option_features_for_symbol(
            {"2026-03-09": {"has_1dte_monthly": 1, "dte1_mon_cv": 100}}, None, ["2026-03-09", "2026-03-10"]
        )
        self.assertTrue(math.isnan(opt_partial["2026-03-10"]["opt_dte1_mon_call_share"]))

        # Live watch passes prev_close cleanly for intra_gap_pct and blocks blind_failed/missing status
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
            self.assertAlmostEqual(feats["intra_gap_pct"], 0.01, places=5)

        spec_w = SignalSpec(
            signal_id="s_watch", name="W", description="W",
            sources=("intraday_bars",), long_expr="m5_closed >= 1",
        )
        for bad_meta, expected_reason in [
            ({"status": "blind_failed", "best_grade": 0}, "blind_failed"),
            ({"best_grade": 5}, "missing_status"),
        ]:
            res = evaluate_symbol_snapshot(
                "HK.00700", {"m5_closed": 1.0}, frozenset({"intraday_bars"}), [(spec_w, bad_meta)],
                min_grade=0, include_observation=True,
            )
            self.assertEqual(res["loaded_signals"], [])
            self.assertEqual(res["skipped_signals"][0]["reason"], expected_reason)

    def test_live_watch_source_gating_no_fill_zero_false_trigger(self) -> None:
        opt_sig = SignalSpec(
            signal_id="opt_sig",
            name="Option Signal",
            description="Requires hkex_options",
            sources=("hkex_options", "intraday_bars"),
            long_expr="opt_otm5_cv_ratio >= 0.0 and m5_ret >= 0.0",  # would falsely trigger if fill-zeroed!
        )
        kline_sig = SignalSpec(
            signal_id="kline_sig",
            name="Pure K-line Signal",
            description="Only intraday_bars",
            sources=("intraday_bars",),
            long_expr="m5_ret > 0.005",
        )
        catalog = [
            (opt_sig, {"status": "approved", "best_grade": 3, "best_board": "excess", "grade_label": "dev_grade", "plateau_window": "30m..close"}),
            (kline_sig, {"status": "approved", "best_grade": 2, "best_board": "absolute", "grade_label": "dev_grade", "plateau_window": "15m..60m"}),
        ]

        # Non-option stock: hkex_options absent -> opt_sig MUST be skipped, kline_sig fires cleanly
        avail_no_opt = available_sources(
            "HK.00008", has_intraday=True, has_daily=True,
            has_hkex_options=False, has_opend_flow=False, has_opend_vol=False,
        )
        res_no_opt = evaluate_symbol_snapshot("HK.00008", {"m5_ret": 0.01}, avail_no_opt, catalog)
        self.assertEqual(res_no_opt["loaded_signals"], ["kline_sig"])
        self.assertEqual(len(res_no_opt["skipped_signals"]), 1)
        self.assertEqual(res_no_opt["skipped_signals"][0]["signal_id"], "opt_sig")
        self.assertEqual(res_no_opt["skipped_signals"][0]["missing_sources"], ["hkex_options"])
        self.assertEqual([a["signal_id"] for a in res_no_opt["active_signals"]], ["kline_sig"])

        # Optionable stock: hkex_options present -> both loaded and evaluated
        avail_with_opt = available_sources(
            "HK.00700", has_intraday=True, has_daily=True,
            has_hkex_options=True, has_opend_flow=True, has_opend_vol=True,
        )
        res_with_opt = evaluate_symbol_snapshot(
            "HK.00700", {"m5_ret": 0.01, "opt_otm5_cv_ratio": 3.0}, avail_with_opt, catalog
        )
        self.assertEqual(res_with_opt["loaded_signals"], ["opt_sig", "kline_sig"])
        self.assertEqual(res_with_opt["skipped_signals"], [])
        self.assertEqual(len(res_with_opt["active_signals"]), 2)

        # Observation-only / grade-0 signals MUST be skipped by default (min_grade=1, include_observation=False)
        obs_catalog = [
            (kline_sig, {"status": "dev_observation_only", "best_grade": 0, "best_board": "absolute"}),
        ]
        res_default = evaluate_symbol_snapshot("HK.00008", {"m5_ret": 0.01}, avail_no_opt, obs_catalog)
        self.assertEqual(res_default["loaded_signals"], [])
        self.assertEqual(res_default["active_signals"], [])
        self.assertEqual(res_default["skipped_signals"][0]["reason"], "dev_observation_only")

        # Real end-to-end run_once test on a non-option stock with real 1m OHLC CSV in extra_1m_dir
        from watch.signal_watch import run_once
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            cat_p = td_p / "cat.json"
            cat_p.write_text(
                '[{"status":"approved","best_grade":3,"best_board":"absolute","spec":'
                '{"signal_id":"opt_s","name":"Opt","description":"Opt","sources":["hkex_options","intraday_bars"],"long_expr":"opt_otm5_cv_ratio >= 0 and m5_ret > -1"}},'
                '{"status":"approved","best_grade":2,"best_board":"absolute","spec":'
                '{"signal_id":"kl_s","name":"KL","description":"KL","sources":["intraday_bars"],"long_expr":"m5_ret > 0"}}]',
                encoding="utf-8",
            )
            extra_dir = td_p / "extra_1m"
            extra_dir.mkdir()
            # Write rising 1m OHLC bars for non-option stock HK.00008 on 2026-07-30
            lines = ["time_key,open,high,low,close,volume"]
            px = 4.00
            for i in range(40):
                mm = 31 + i
                hh = 9 + mm // 60
                mi = mm % 60
                px_next = round(px + 0.01, 4)
                lines.append(f"2026-07-30 {hh:02d}:{mi:02d}:00,{px},{px_next},{px},{px_next},10000")
                px = px_next
            (extra_dir / "HK.00008.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

            out = run_once(
                ["HK.00008"], cat_p,
                as_of_date="2026-07-30", extra_1m_dir=extra_dir,
            )
            s0 = out["symbols"][0]
            self.assertNotIn("hkex_options", s0["available_sources"])
            self.assertIn("intraday_bars", s0["available_sources"])
            self.assertEqual(s0["loaded_signals"], ["kl_s"])
            self.assertEqual(s0["skipped_signals"][0]["signal_id"], "opt_s")
            self.assertEqual(s0["skipped_signals"][0]["missing_sources"], ["hkex_options"])
            self.assertEqual([a["signal_id"] for a in s0["active_signals"]], ["kl_s"])

    def test_mfe_post_entry_and_array_scalar_precedence(self) -> None:
        # 1. VerifyUniverseV3 MFE strictly excludes pre-entry highs (spike at bar 5 must NOT leak into bar 25!)
        tks = tuple(_make_hk_day_time_keys("2026-03-10", 60))
        opens = np.full(60, 100.0, dtype=np.float64)
        highs = np.full(60, 100.5, dtype=np.float64)
        lows = np.full(60, 99.5, dtype=np.float64)
        closes = np.full(60, 100.0, dtype=np.float64)
        vols = np.full(60, 10000.0, dtype=np.float32)
        highs[5] = 150.0   # Pre-entry +50% spike MUST be ignored!
        highs[40] = 104.0  # Post-entry +4% MFE
        sig_v = np.zeros(60, dtype=np.float64)
        sig_v[25] = 3.0
        panel = DayPanel(
            symbol="HK.00700", date="2026-03-10", time_keys=tks,
            opens=opens, highs=highs, lows=lows, closes=closes, volumes=vols,
            atr_pct=0.03,
            features={"m5_closed": np.ones(60, dtype=np.float64), "m5_vol_ratio": sig_v},
            available_sources=frozenset({"intraday_bars"}),
            future_closes={}, future_dates={},
        )
        u = VerifyUniverseV3([panel], ["2026-03-10"], split="dev")
        spec = SignalSpec(
            signal_id="mfe_t", name="MFE", description="MFE test",
            sources=("intraday_bars",), long_expr="m5_closed >= 1 and m5_vol_ratio >= 2.0",
        )
        tr = extract_trades_v3(spec, u)
        self.assertEqual(tr.filled_count, 1)
        self.assertAlmostEqual(float(tr.mfe_eod[0]) * 10000.0, 400.0, places=1)  # +4%, NOT +50%!

        # 2. Overlapping field in features & scalar_features MUST preserve array-first precedence & NaN masking
        overlap_spec = SignalSpec(
            signal_id="ov", name="Overlap", description="Array precedence over scalar",
            sources=("intraday_bars",), long_expr="m5_ret != 0",
        )
        arr_with_nan = np.array([1.0, np.nan, 0.0], dtype=np.float32)
        out_ov = evaluate_signal_vectorized(
            overlap_spec,
            {"m5_ret": arr_with_nan},
            frozenset({"intraday_bars"}),
            3,
            scalar_features={"m5_ret": 1.0},  # finite scalar MUST NOT bypass array NaN mask!
        )
        self.assertEqual(out_ov.tolist(), [1, 0, 0])
        out_ov2 = evaluate_signal_vectorized(
            overlap_spec,
            {"m5_ret": np.array([1.0, 1.0, 0.0], dtype=np.float32)},
            frozenset({"intraday_bars"}),
            3,
            scalar_features={"m5_ret": float("nan")},  # stale scalar NaN MUST NOT suppress valid array!
        )
        self.assertEqual(out_ov2.tolist(), [1, 1, 0])


if __name__ == "__main__":
    unittest.main()
