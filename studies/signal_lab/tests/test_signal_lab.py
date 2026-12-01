"""Anti-cheat negative self-verification & unit test suite for Signal Lab v1."""
from __future__ import annotations

from datetime import date, timedelta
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
    DEV_END,
    DEV_START,
    SEALED_TEST_START,
    DayPanel,
    SealedTestAccessError,
    SplitLeakageError,
    build_hkex_option_features_for_symbol,
    compute_non_repainting_intraday_features,
    guard_date_access,
    guard_label_horizon,
    parse_hkex_dqe_html,
    safe_one_sided_share,
    safe_vol_ratio,
)
from studies.signal_lab.verify import VerifyUniverse, verify_signal
from watch.signal_watch import available_sources, evaluate_symbol_snapshot


def _make_hk_day_time_keys(day_str: str, n_bars: int = 120) -> list[str]:
    out = []
    # Exact OpenD HK end-stamped continuous bars: AM 09:31..12:00 (150 bars), PM 13:01..16:00 (180 bars)
    for i in range(n_bars):
        total_min = (9 * 60 + 31 + i) if i < 150 else (13 * 60 + 1 + (i - 150))
        out.append(f"{day_str} {total_min // 60:02d}:{total_min % 60:02d}:00")
    return out


def _build_synthetic_universe(
    *,
    mode: str,
    n_days: int = 40,
    n_syms: int = 12,
    n_bars: int = 100,
    seed: int = 123,
) -> VerifyUniverse:
    """Build deterministic synthetic dev universe to calibrate Verify v1 examiner."""
    rng = np.random.default_rng(seed)
    start = date(2026, 1, 5)
    dates: list[str] = []
    cur = start
    while len(dates) < n_days:
        if cur.weekday() < 5:
            dates.append(cur.isoformat())
        cur += timedelta(days=1)

    panels: list[DayPanel] = []
    syms = [f"HK.{10000 + i:05d}" for i in range(n_syms)]

    for di, d in enumerate(dates):
        tks = tuple(_make_hk_day_time_keys(d, n_bars))
        for si, sym in enumerate(syms):
            # Random walk baseline around 100
            step = rng.normal(0.0, 0.0012, size=n_bars)
            closes = 100.0 * np.cumprod(1.0 + step)
            opens = np.concatenate(([100.0], closes[:-1]))
            highs = np.maximum(opens, closes) * 1.001
            lows = np.minimum(opens, closes) * 0.999
            vols = rng.uniform(5000.0, 20000.0, size=n_bars)

            # Synthetic trigger feature `m5_vol_ratio` fires at bar 25 on selected (d, s)
            sig_feat = np.full(n_bars, 0.5, dtype=np.float64)
            is_event = ((di + si) % 7 == 0)
            if mode == "sparse_true_edge":
                # Exactly ~18 events spread across >= 10 distinct days
                is_event = (si == 0 and di % 2 == 0 and di < 36) or (si == 1 and di % 4 == 1 and di < 36)
            elif mode == "single_stock_fluke":
                is_event = (si in (0, 1, 2) and di % 2 == 0)

            fut_closes = {hd: float(closes[-1]) * (1.0 + rng.normal(0.0, 0.004)) for hd in range(1, 11)}

            if is_event:
                sig_feat[25] = 3.0  # comfortably survives ±10% around 2.0
                if mode in ("true_edge", "sparse_true_edge"):
                    # Persistent positive drift starting after t+1 open and continuing across 15m..close..3d
                    for k in range(26, n_bars):
                        closes[k] = closes[25] * (1.0 + 0.0005 * (k - 25))
                    opens[26:] = closes[25:-1]
                    opens[26] = closes[25] * 1.0002
                    opens[28] = closes[25] * 1.0010  # slight +2m drift, still >85% profit retained
                    highs = np.maximum(opens, closes) * 1.001
                    lows = np.minimum(opens, closes) * 0.999
                    for hd in range(1, 11):
                        fut_closes[hd] = float(closes[-1]) * (1.0 + 0.002 * min(hd, 5))
                elif mode == "single_horizon_spike":
                    # Only positive at bar 26+60 (60m horizon); negative everywhere else!
                    base = closes[25]
                    opens[26:] = base
                    closes[26:] = base * 0.992  # -80bp everywhere
                    if 26 + 60 < n_bars:
                        closes[26 + 60] = base * 1.045  # +450bp ONLY at 60m!
                    if 28 + 60 < n_bars:
                        closes[28 + 60] = base * 1.045
                    for hd in range(1, 11):
                        fut_closes[hd] = base * 0.990
                elif mode == "delay_kills_edge":
                    # Profitable at t+1 open, but jumps +2.5% by t+3 open so +2m delay loses money!
                    base = closes[25]
                    opens[26] = base
                    closes[26] = base * 1.025
                    opens[27] = base * 1.025
                    closes[27] = base * 1.028
                    opens[28] = base * 1.030  # +2m entry buys the top
                    closes[28:] = base * 1.015  # 0m makes +1.5% - 12bp > 0, +2m loses -1.5%!
                    for hd in range(1, 11):
                        fut_closes[hd] = base * 1.015
                elif mode == "single_stock_fluke":
                    base = closes[25]
                    opens[26:] = base
                    if si == 0:
                        # Massive gain ONLY on HK.10000
                        closes[26:] = base * 1.15
                        for hd in range(1, 11):
                            fut_closes[hd] = base * 1.15
                    else:
                        # Slight loss on all other stocks
                        closes[26:] = base * 0.995
                        for hd in range(1, 11):
                            fut_closes[hd] = base * 0.995

            feats = {
                "m5_closed": np.ones(n_bars, dtype=np.float64),
                "m5_vol_ratio": sig_feat,
                "intra_min_of_day": np.arange(n_bars, dtype=np.float64),
            }
            panels.append(DayPanel(
                symbol=sym,
                date=d,
                time_keys=tks,
                opens=opens,
                highs=highs,
                lows=lows,
                closes=closes,
                volumes=vols,
                atr_pct=0.03,
                features=feats,
                available_sources=frozenset({"intraday_bars"}),
                future_closes=fut_closes,
                future_dates={},
            ))

    return VerifyUniverse(panels, dates, split="dev")


class TestSignalLabAntiCheat(unittest.TestCase):
    def test_sealed_holdout_physical_lock(self) -> None:
        guard_date_access(DEV_END)  # OK
        with self.assertRaises(SealedTestAccessError):
            guard_date_access(SEALED_TEST_START)
        with self.assertRaises(SealedTestAccessError):
            guard_date_access("2026-09-10")

    def test_dynamic_embargo_leakage_blocked(self) -> None:
        cal = [f"2026-07-{d:02d}" for d in range(20, 32)] + [f"2026-08-{d:02d}" for d in range(3, 21)]
        # Entry on 2026-07-31 with 10d horizon stays < 2026-08-15 (passes)
        guard_label_horizon("2026-07-31", "2026-08-14", max_horizon_days=10, trading_days=cal, split="dev")
        # Exit crossing 2026-08-15 must fail
        with self.assertRaises(SplitLeakageError):
            guard_label_horizon("2026-07-31", "2026-08-15", max_horizon_days=10, trading_days=cal, split="dev")
        # Dynamic embargo: larger horizon (15d) from 2026-07-31 lands on >= 2026-08-15 -> must fail!
        with self.assertRaises(SplitLeakageError):
            guard_label_horizon("2026-07-31", None, max_horizon_days=15, trading_days=cal, split="dev")
        # Entry outside dev range must fail
        with self.assertRaises(SplitLeakageError):
            guard_label_horizon("2026-08-03", "2026-08-04", max_horizon_days=1, trading_days=cal, split="dev")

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
                "otm10_cv": 0 if i < 15 else 250,
                "otm10_pv": 0,
                "has_1dte_all": 1 if i == 16 else 0,
                "has_1dte_monthly": 0,
                "dte1_all_otm5_cv": 200 if i == 16 else 0,
                "dte1_all_otm5_pv": 0,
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

    def test_m1_regressions_pool_tie_evolve_specs_clock_gap_and_stale_flow(self) -> None:
        from studies.signal_lab.evolve import generate_evolved_candidates, seed_and_fork_specs
        from studies.signal_lab.sources import build_flow_and_vol_features

        # 1. All seed/fork/evolved specs must pass AST & complexity validation
        groups = seed_and_fork_specs()
        for sp in groups["seed1"] + groups["seed2"] + generate_evolved_candidates():
            validate_signal_spec(sp)

        # 2. Identical-to-pool signal MUST get p_raw == 1.0 (no float-tie false significance!)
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
                    future_closes={hd: 103.5 for hd in range(1, 11)}, future_dates={},
                ))
        u_tie = VerifyUniverse(panels, dates, split="dev")
        tie_spec = SignalSpec(
            signal_id="tie_test", name="Tie", description="Identical to pool",
            sources=("intraday_bars",), long_expr="m5_closed >= 1 and m5_vol_ratio >= 2.0",
        )
        with tempfile.TemporaryDirectory() as td:
            r_tie = verify_signal(tie_spec, u_tie, n_perm=200, ledger_path=Path(td) / "tie.jsonl")
            self.assertEqual(r_tie["absolute"]["p_raw"], 1.0)
            self.assertEqual(r_tie["absolute"]["grade"], 0)

        # 3. Real clock check: missing minute gap (14:00 -> 15:54) must NOT fill; post-close intraday horizons must be NaN
        gap_panel = DayPanel(
            symbol="HK.00700", date="2026-02-02",
            time_keys=("2026-02-02 14:00:00", "2026-02-02 15:54:00", "2026-02-02 15:55:00", "2026-02-02 15:56:00"),
            opens=np.array([100.0, 101.0, 101.5, 102.0], dtype=np.float32),
            highs=np.array([100.5, 101.5, 102.0, 102.5], dtype=np.float32),
            lows=np.array([99.5, 100.5, 101.0, 101.5], dtype=np.float32),
            closes=np.array([100.0, 101.2, 101.8, 102.2], dtype=np.float32),
            volumes=np.array([5000.0, 5000.0, 5000.0, 5000.0], dtype=np.float32),
            atr_pct=0.03, features={}, available_sources=frozenset({"intraday_bars"}),
            future_closes={}, future_dates={},
        )
        prep = VerifyUniverse._prepare_one(gap_panel)
        self.assertFalse(bool(prep.fillable_0m[0]))  # 14:00 -> 15:54 is NOT next minute!
        self.assertTrue(bool(prep.fillable_0m[1]))   # 15:54 -> 15:55 IS next minute
        # At 15:55 entry, 15m..180m (indices 0..6) are past 15:59 close -> MUST all be NaN!
        self.assertTrue(np.all(np.isnan(prep.gross_ret_0m[1, :7])))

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

    def test_verify_rejects_noise_spike_delay_and_fluke_and_grades_real_edge(self) -> None:
        spec = SignalSpec(
            signal_id="calib_sig",
            name="Calibration Signal",
            description="Test signal for verify calibration",
            sources=("intraday_bars",),
            long_expr="m5_closed >= 1 and m5_vol_ratio >= thr and intra_min_of_day >= 20",
            params={"thr": 2.0},
        )
        with tempfile.TemporaryDirectory() as td:
            # 1. Pure noise -> Grade 0
            u_noise = _build_synthetic_universe(mode="noise")
            r_noise = verify_signal(spec, u_noise, n_perm=500, ledger_path=Path(td) / "l1.jsonl")
            self.assertEqual(r_noise["absolute"]["grade"], 0)
            self.assertEqual(r_noise["excess"]["grade"], 0)

            # 2. Single-horizon spike -> Grade 0
            u_spike = _build_synthetic_universe(mode="single_horizon_spike")
            r_spike = verify_signal(spec, u_spike, n_perm=500, ledger_path=Path(td) / "l2.jsonl")
            self.assertEqual(r_spike["absolute"]["grade"], 0)
            self.assertIn("no_contiguous_positive_plateau_len>=2", r_spike["absolute"]["fail_reasons"])

            # 3. +2m delay turns losing -> Grade 0
            u_delay = _build_synthetic_universe(mode="delay_kills_edge")
            r_delay = verify_signal(spec, u_delay, n_perm=500, ledger_path=Path(td) / "l3.jsonl")
            self.assertEqual(r_delay["absolute"]["grade"], 0)

            # 4. Single-stock fluke -> Grade 0
            u_fluke = _build_synthetic_universe(mode="single_stock_fluke")
            r_fluke = verify_signal(spec, u_fluke, n_perm=500, ledger_path=Path(td) / "l4.jsonl")
            self.assertEqual(r_fluke["absolute"]["grade"], 0)

            # 5. Real multi-horizon positive edge -> High grade (>= 4) & labeled dev_grade
            u_true = _build_synthetic_universe(mode="true_edge")
            r_true = verify_signal(spec, u_true, n_perm=1000, ledger_path=Path(td) / "l5.jsonl")
            self.assertEqual(r_true["grade_label"], "dev_grade")
            self.assertGreaterEqual(r_true["absolute"]["grade"], 4)
            self.assertGreaterEqual(r_true["excess"]["grade"], 4)

            # 6. Sparse genuine signal (~24 trades over >=15 days) NOT falsely killed
            u_sparse = _build_synthetic_universe(mode="sparse_true_edge")
            r_sparse = verify_signal(spec, u_sparse, n_perm=1000, ledger_path=Path(td) / "l6.jsonl")
            self.assertGreaterEqual(r_sparse["absolute"]["grade"], 3)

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

    def test_seed1_hunt_mfe_post_entry_and_bh_reconcile(self) -> None:
        from studies.signal_lab.hunt_seed1 import (
            build_intraday_mfe_tables,
            build_wave1_specs,
            compute_bh_qvalues,
            compute_candidate_mfe_stats,
            reconcile_multiple_testing,
        )

        # 1. All Wave 1 specs pass AST & complexity validation
        w1 = build_wave1_specs()
        self.assertGreaterEqual(len(w1), 40)
        for sp in w1:
            validate_signal_spec(sp)

        # 2. MFE strictly excludes pre-entry highs (huge spike at bar 5 must NOT leak into trigger at bar 25!)
        tks = tuple(_make_hk_day_time_keys("2026-03-10", 60))
        opens = np.full(60, 100.0, dtype=np.float32)
        highs = np.full(60, 100.5, dtype=np.float32)
        lows = np.full(60, 99.5, dtype=np.float32)
        closes = np.full(60, 100.0, dtype=np.float32)
        vols = np.full(60, 10000.0, dtype=np.float32)
        highs[5] = 150.0   # Pre-entry +50% spike MUST be ignored!
        highs[40] = 104.0  # Post-entry +4% MFE
        sig_v = np.zeros(60, dtype=np.float32)
        sig_v[25] = 3.0
        panel = DayPanel(
            symbol="HK.00700", date="2026-03-10", time_keys=tks,
            opens=opens, highs=highs, lows=lows, closes=closes, volumes=vols,
            atr_pct=0.03,
            features={"m5_closed": np.ones(60, dtype=np.float32), "m5_vol_ratio": sig_v},
            available_sources=frozenset({"intraday_bars"}),
            future_closes={}, future_dates={},
        )
        u = VerifyUniverse([panel], ["2026-03-10"], split="dev")
        mfe_tbl = build_intraday_mfe_tables(u)
        spec = SignalSpec(
            signal_id="mfe_t", name="MFE", description="MFE test",
            sources=("intraday_bars",), long_expr="m5_closed >= 1 and m5_vol_ratio >= 2.0",
        )
        st = compute_candidate_mfe_stats(spec, u, mfe_tbl)
        self.assertEqual(st["n_filled"], 1)
        self.assertAlmostEqual(st["mfe_p90_bp"], 400.0, places=1)  # +4%, NOT +50%!
        self.assertEqual(st["mfe_ge_3pct"], 1.0)
        self.assertEqual(st["mfe_ge_5pct"], 0.0)

        # 3. BH q-values & Sidak reconciliation never promote grade via q_bh
        q = compute_bh_qvalues([0.001, 0.02, 0.50], total_m=10)
        self.assertAlmostEqual(q[0], 0.01, places=5)
        self.assertAlmostEqual(q[1], 0.10, places=5)
        self.assertEqual(q[2], 1.0)
        mock_res = [{
            "signal_id": "s1",
            "absolute": {
                "plateau_window": "4d..7d", "p_raw": 0.01, "p_adj": 0.01,
                "profit_factor": 2.0, "cscv_pos_share": 0.90, "param_survival": 0.90,
                "delay_retention": 0.90, "fail_reasons": [], "grade": 4, "rank_score": 80.0,
            },
            "excess": {
                "plateau_window": None, "p_raw": 1.0, "p_adj": 1.0,
                "profit_factor": 0.0, "cscv_pos_share": 0.0, "param_survival": 0.0,
                "delay_retention": 0.0, "fail_reasons": ["no_contiguous_positive_plateau_len>=2"],
                "grade": 0, "rank_score": 0.0,
            },
        }]
        reconcile_multiple_testing(mock_res, total_hypotheses=100)
        # p_raw=0.01 across 100 trials -> Sidak p_adj ~ 0.634 > 0.10 -> MUST drop to Grade 0!
        self.assertGreater(mock_res[0]["absolute"]["p_adj"], 0.60)
        self.assertEqual(mock_res[0]["absolute"]["grade"], 0)
        self.assertEqual(mock_res[0]["best_grade"], 0)

        # 4. Overlapping field in features & scalar_features MUST preserve array-first precedence & NaN masking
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

        # 5. Sealed-holdout cache guard rejects non-dev split
        from studies.signal_lab.hunt_seed1 import _validate_dev_universe_cache
        u_bad = VerifyUniverse([], [], split="sealed", allow_sealed=False)
        with self.assertRaises(SealedTestAccessError):
            _validate_dev_universe_cache(u_bad)


if __name__ == "__main__":
    unittest.main()
