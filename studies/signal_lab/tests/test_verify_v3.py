"""Poison-pill anti-cheat & positive calibration tests for Signal Lab Verify v3."""
from __future__ import annotations

from datetime import date, timedelta
import math
import unittest

import numpy as np

from studies.signal_lab.hkex_dqe import (
    build_hkex_option_features_for_symbol,
    parse_hkex_dqe_html,
)
from studies.signal_lab.intraday_features import compute_non_repainting_intraday_features
from studies.signal_lab.signal_spec import SignalSpec, validate_signal_spec
from studies.signal_lab.sources import DayPanel, SealedTestAccessError, SplitLeakageError
from studies.signal_lab.verify_v3 import (
    HORIZONS_V3,
    VerifyUniverseV3,
    _build_perturbed_specs,
    _price_one_barrier,
    _resolve_t1_iv,
    _simulate_bs_option_trade,
    band_indices_v3,
    bs_option_price,
    classify_frequency_tier,
    deduplicate_signals_v3,
    hk_tick,
    hk_tick_cost_rate,
    resolve_band_v3,
    verify_signal_v3,
)


def _make_day_tks(d: str, n_bars: int = 80) -> tuple[str, ...]:
    out = []
    for m in range(n_bars):
        tot = (9 * 60 + 31 + m) if m < 150 else (13 * 60 + 1 + (m - 150))
        out.append(f"{d} {tot // 60:02d}:{tot % 60:02d}:00")
    return tuple(out)


def _build_v3_synthetic_universe(
    *,
    mode: str,
    n_days: int = 40,
    n_syms: int = 12,
    n_bars: int = 80,
    base_price: float = 100.0,
    seed: int = 2026,
) -> VerifyUniverseV3:
    """Build deterministic synthetic dev universe for Verify v3 poison-pill & positive calibration."""
    rng = np.random.default_rng(seed)
    dates: list[str] = []
    cur = date(2026, 1, 5)
    while len(dates) < n_days:
        if cur.weekday() < 5:
            dates.append(cur.isoformat())
        cur += timedelta(days=1)

    panels: list[DayPanel] = []
    syms = [f"HK.{10000 + i:05d}" for i in range(n_syms)]

    for di, d in enumerate(dates):
        tks = _make_day_tks(d, n_bars)
        for si, sym in enumerate(syms):
            step = rng.normal(0.0, 0.0010, size=n_bars)
            closes = base_price * np.cumprod(1.0 + step)
            opens = np.concatenate(([base_price], closes[:-1]))
            highs = np.maximum(opens, closes) * 1.0008
            lows = np.minimum(opens, closes) * 0.9992
            vols = rng.uniform(5000.0, 20000.0, size=n_bars)

            sig = np.full(n_bars, 0.5, dtype=np.float32)
            is_event = False
            if mode == "noise":
                is_event = ((di * 7 + si * 3) % 11 == 0)
            elif mode == "wide_tick_fake_scalp":
                # Low-priced $1.00 stock bouncing +30bp gross (+18bp after 12bp, -82bp after 1 tick!)
                is_event = ((di + si) % 3 == 0)
            elif mode == "single_day_fluke_watch":
                # Frequent triggers across many days; ONLY day 10 jumps +40%, all other days slight loss
                is_event = ((di + si) % 2 == 0)
            elif mode == "vol_trap_sparse":
                # Only 5 days, 18 trades: huge MFE +5.5% AND huge MAE -7%, closes -2.5%!
                is_event = (di in (4, 11, 18, 25, 32) and si < 4)
            elif mode == "param_spike_overfit":
                # Trigger feature sits right at 2.02 (passes >=2.0, fails +10% neighbor >=2.2!)
                is_event = ((di + si) % 5 == 0)
            elif mode == "true_watch_high_freq":
                # Frequent broad signal: ~240 trades across 40 days, steady +35bp intraday drift
                is_event = ((di + si) % 2 == 0)
            elif mode == "true_intraday_stock":
                # ~36 trades across 18 days, strong +110bp intraday drift
                is_event = (di % 2 == 0 and si in (0, 1))
            elif mode == "true_sparse_1dte_burst":
                # ONLY 5 expiry days (< v2's 8-day floor!), 20 trades across 4 symbols:
                # big asymmetric fat-tail burst (+4% to +6% MFE, small MAE -0.5%, positive EOD!)
                is_event = (di in (4, 11, 18, 25, 32) and si < 4)

            if is_event:
                sig[15] = 2.02 if mode == "param_spike_overfit" else 3.0
                base = float(closes[15])
                if mode == "wide_tick_fake_scalp":
                    opens[16:] = base
                    closes[16:] = base * 1.0030  # +30bp gross (< 100bp tick cost at $1.00!)
                    highs[16:] = base * 1.0035
                    lows[16:] = base * 0.9998
                elif mode == "single_day_fluke_watch":
                    opens[16:] = base
                    if di == 10:
                        closes[16:] = base * 1.40
                        highs[16:] = base * 1.42
                        lows[16:] = base * 0.999
                    else:
                        closes[16:] = base * 0.9985
                        highs[16:] = base * 1.0002
                        lows[16:] = base * 0.9980
                elif mode == "vol_trap_sparse":
                    # Whips down -7% FIRST (hits SL immediately), then spikes +5.5%, closes -2.5%
                    opens[16] = base
                    lows[16] = base * 0.93
                    highs[16] = base * 1.002
                    closes[16] = base * 0.95
                    opens[17:35] = base * 0.96
                    highs[17:35] = base * 1.055
                    lows[17:35] = base * 0.95
                    closes[17:35] = base * 0.975
                    opens[35:] = base * 0.975
                    closes[35:] = base * 0.975
                    highs[35:] = base * 0.98
                    lows[35:] = base * 0.97
                elif mode in ("param_spike_overfit", "true_intraday_stock"):
                    for k in range(16, n_bars):
                        closes[k] = base * (1.0 + 0.0003 * min(k - 15, 45))
                    opens[16:] = closes[15:-1]
                    opens[16] = base * 1.0001
                    opens[18] = base * 1.0005
                    highs = np.maximum(opens, closes) * 1.001
                    lows = np.minimum(opens, closes) * 0.9995
                elif mode == "true_watch_high_freq":
                    for k in range(16, n_bars):
                        closes[k] = base * (1.0 + 0.00022 * min(k - 15, 25))
                    opens[16:] = closes[15:-1]
                    opens[16] = base * 1.0001
                    opens[17] = base * 1.0003
                    opens[18] = base * 1.0005
                    highs = np.maximum(opens, closes) * 1.0005
                    lows = np.minimum(opens, closes) * 0.9996
                elif mode == "true_sparse_1dte_burst":
                    # Asymmetric convexity: half surge +5.5%, rest drift +1.2%, tiny MAE -0.3%
                    burst = 1.055 if (si % 2 == 0) else 1.014
                    opens[16] = base
                    opens[17] = base * 1.002
                    opens[18] = base * 1.003
                    for k in range(16, n_bars):
                        frac = min(1.0, (k - 15) / 30.0)
                        closes[k] = base * (1.0 + (burst - 1.0) * frac)
                    opens[19:] = closes[18:-1]
                    highs = np.maximum(opens, closes) * 1.002
                    lows = np.minimum(opens, closes) * 0.997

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
                    atr_pct=0.05,
                    features={"m1_vol_ratio_15": sig},
                    available_sources=frozenset({"intraday_bars", "daily_bars", "hkex_options"}),
                    future_closes={},
                    future_dates={},
                    scalar_features={"d1_atr_pct": 0.025, "vol_iv30": 35.0, "opt_has_data": 1.0},
                )
            )
    return VerifyUniverseV3(panels, dates, split="dev")


class TestVerifyV3(unittest.TestCase):
    def test_hkex_dated_tick_table_and_float64_barrier_precision(self) -> None:
        self.assertEqual(hk_tick(1.00, "2026-01-10"), 0.01)
        self.assertEqual(hk_tick(1.00, "2026-08-03"), 0.005)
        self.assertEqual(hk_tick(15.0, "2025-07-01"), 0.02)
        self.assertEqual(hk_tick(15.0, "2025-08-04"), 0.01)
        self.assertEqual(hk_tick(30.0, "2025-08-04"), 0.02)
        self.assertEqual(hk_tick(400.0, "2026-01-10"), 0.20)
        self.assertAlmostEqual(hk_tick_cost_rate(1.00, "2026-01-10", 1.0), 0.01, places=8)
        self.assertAlmostEqual(hk_tick_cost_rate(400.0, "2026-01-10", 1.0), 0.0005, places=8)

        # Exact decimal 1.00 -> 1.02 MUST hit TP +2% cleanly (Codex #2 regression!)
        slots = np.arange(10, dtype=np.int16)
        opens = np.full(10, 1.00, dtype=np.float64)
        highs = np.full(10, 1.00, dtype=np.float64)
        highs[4] = 1.02
        lows = np.full(10, 1.00, dtype=np.float64)
        closes = np.full(10, 1.00, dtype=np.float64)
        gross, exit_px, elapsed, out = _price_one_barrier(opens, highs, lows, closes, slots, 1, 1, 0.02, 0.015, None)
        self.assertEqual(out, 1)
        self.assertAlmostEqual(gross, 0.02, places=8)
        self.assertAlmostEqual(exit_px, 1.02, places=8)
        self.assertEqual(elapsed, 4)

        # Gap-through stop pricing: entry 1.12779, bar 3 gaps flat at 1.10779 -> actual open return!
        op_g = np.full(10, 1.12779, dtype=np.float64)
        hi_g = np.full(10, 1.12779, dtype=np.float64)
        lo_g = np.full(10, 1.12779, dtype=np.float64)
        cl_g = np.full(10, 1.12779, dtype=np.float64)
        op_g[3:] = hi_g[3:] = lo_g[3:] = cl_g[3:] = 1.10779
        gross_g, _, _, out_g = _price_one_barrier(op_g, hi_g, lo_g, cl_g, slots, 1, 1, 0.02, 0.015, None)
        self.assertEqual(out_g, -1)
        self.assertAlmostEqual((gross_g - 0.0012) * 10000.0, -189.34, places=1)

        # BS option monotonicity sanity check
        c_up = bs_option_price(105.0, 100.0, 10 / 252.0, 0.35, True)
        c_atm = bs_option_price(100.0, 100.0, 10 / 252.0, 0.35, True)
        self.assertGreater(c_up, c_atm)

    def test_new_1m_features_causal_and_quarterly_1dte_tagging(self) -> None:
        tks = list(_make_day_tks("2026-03-10", 40))
        rng = np.random.default_rng(7)
        cl = 100.0 * np.cumprod(1.0 + rng.normal(0.0, 0.002, 40))
        op = np.concatenate(([100.0], cl[:-1]))
        hi = np.maximum(op, cl) * 1.001
        lo = np.minimum(op, cl) * 0.999
        vo = rng.uniform(1000.0, 5000.0, 40)
        hsi = np.linspace(0.0, 0.01, 40)
        base = compute_non_repainting_intraday_features(tks, op, hi, lo, cl, vo, hsi)

        # Tamper bars [25..39] dramatically -> bars [0..24] MUST be bit-identical for ALL m1_* fields!
        cl2, op2, hi2, lo2, vo2 = cl.copy(), op.copy(), hi.copy(), lo.copy(), vo.copy()
        cl2[25:] *= 2.0
        hi2[25:] *= 2.5
        lo2[25:] *= 0.5
        vo2[25:] *= 50.0
        tampered = compute_non_repainting_intraday_features(tks, op2, hi2, lo2, cl2, vo2, hsi)
        for k in ("m1_ret", "m1_ret_3", "m1_ret_5", "m1_vol_ratio_15", "m1_vol_ratio_30",
                  "m1_body_ratio", "m1_close_pos", "m1_break_hi_15", "m1_break_lo_15",
                  "m1_sweep_lo_15", "m1_sweep_hi_15", "m1_rel_hsi_5m", "m1_turnover_hkd"):
            np.testing.assert_array_equal(base[k][:25], tampered[k][:25])
            self.assertTrue(np.isfinite(base[k][24]), f"{k} should be finite after warmup")

        # Quarterly 1DTE tagging: Mar & Dec = 1.0, Jan = 0.0, missing = NaN
        raw = {
            "2026-01-28": {"has_1dte_all": 1, "has_1dte_monthly": 1, "dte1_all_otm5_cv": 100, "dte1_all_otm5_pv": 20},
            "2026-03-27": {"has_1dte_all": 1, "has_1dte_monthly": 1, "dte1_all_otm5_cv": 10, "dte1_all_otm5_pv": 90},
            "2026-04-02": {"tot_vol": 100},
        }
        feats = build_hkex_option_features_for_symbol(
            raw, None, ["2026-01-28", "2026-01-29", "2026-03-27", "2026-03-30", "2026-04-02", "2026-04-03"]
        )
        self.assertEqual(feats["2026-01-29"]["opt_has_1dte_quarterly"], 0.0)
        self.assertEqual(feats["2026-03-30"]["opt_has_1dte_quarterly"], 1.0)
        self.assertAlmostEqual(feats["2026-03-30"]["opt_dte1_all_otm5_put_share"], 0.9, places=6)
        self.assertTrue(math.isnan(feats["2026-04-03"]["opt_has_1dte_quarterly"]))

    def test_guard_boundaries_unknown_band_and_empty_opt_pool(self) -> None:
        bad_spec = SignalSpec(
            signal_id="bad", name="Bad", description="Bad",
            sources=("intraday_bars",), long_expr="m1_vol_ratio_15 >= 2",
            metadata={"horizon_band": "typo"},
        )
        with self.assertRaises(ValueError):
            resolve_band_v3(bad_spec)
        with self.assertRaises(ValueError):
            band_indices_v3("typo")

        tks = _make_day_tks("2026-03-10", 30)
        arr = np.full(30, 100.0, dtype=np.float64)
        p = DayPanel(
            symbol="HK.00522", date="2026-03-10", time_keys=tks,
            opens=arr, highs=arr, lows=arr, closes=arr, volumes=np.full(30, 5000.0, dtype=np.float32),
            atr_pct=0.02, features={}, available_sources=frozenset({"intraday_bars"}),
            future_closes={}, future_dates={}, scalar_features={},
        )
        u = VerifyUniverseV3([p], ["2026-03-10"], split="dev")
        self.assertEqual(u.get_pool_views(True)["mat"], {})

    def test_poison_pills_all_rejected(self) -> None:
        spec = SignalSpec(
            signal_id="poison_probe", name="Probe", description="Probe",
            sources=("intraday_bars",), long_expr="m1_vol_ratio_15 >= vr",
            params={"vr": 2.0}, metadata={"horizon_band": "any", "family": "test"},
        )
        validate_signal_spec(spec)

        # 1. Pure random minute noise -> FAIL all 3 tracks
        u_noise = _build_v3_synthetic_universe(mode="noise", n_days=40, n_syms=12)
        r_noise = verify_signal_v3(spec, u_noise, n_perm=300, min_watch_trades=30, min_watch_days=15)
        self.assertFalse(r_noise["passed"], f"Noise must fail: {r_noise['tracks']}")

        # 2. Low-priced $1.00 wide-tick fake scalp (+30bp gross, -82bp after 1 tick!) -> KILLED
        u_tick = _build_v3_synthetic_universe(mode="wide_tick_fake_scalp", n_days=30, n_syms=10, base_price=1.00)
        r_tick = verify_signal_v3(spec, u_tick, n_perm=300, min_watch_trades=50, min_watch_days=15)
        self.assertFalse(r_tick["passed"], f"Wide-tick fake scalp must be killed: {r_tick['tracks']}")
        self.assertGreater(r_tick["stock"]["horizon_curve"][0]["mean_0m_bp"], 0.0)
        self.assertLess(r_tick["stock"]["horizon_curve"][0]["mean_tick1_bp"], 0.0)

        # 3. Single-day outlier fluke masquerading as watch_high_freq -> watch_high_freq KILLED
        u_fluke = _build_v3_synthetic_universe(mode="single_day_fluke_watch", n_days=40, n_syms=12)
        r_fluke = verify_signal_v3(spec, u_fluke, n_perm=300, min_watch_trades=100, min_watch_days=20)
        self.assertFalse(r_fluke["tracks"]["watch_high_freq"]["passed"])

        # 4. Directionless high-vol trap masquerading as sparse_burst -> sparse_burst KILLED
        u_trap = _build_v3_synthetic_universe(mode="vol_trap_sparse", n_days=40, n_syms=12)
        r_trap = verify_signal_v3(spec, u_trap, n_perm=300)
        self.assertFalse(r_trap["tracks"]["sparse_burst"]["passed"])

        # 5. Parameter-spike overfit (fails +10% neighbor!) -> KILLED
        u_spike = _build_v3_synthetic_universe(mode="param_spike_overfit", n_days=40, n_syms=12)
        r_spike = verify_signal_v3(spec, u_spike, n_perm=300, min_watch_trades=50, min_watch_days=15)
        self.assertFalse(r_spike["passed"], f"Param spike overfit must fail: {r_spike['tracks']}")

    def test_positive_calibration_all_three_tracks_and_clone_dedup(self) -> None:
        spec = SignalSpec(
            signal_id="pos_probe", name="Pos", description="Pos",
            sources=("intraday_bars", "hkex_options"), long_expr="m1_vol_ratio_15 >= vr and opt_has_data >= 1",
            params={"vr": 2.0}, metadata={"horizon_band": "intraday", "family": "f_pos"},
        )
        # 1. True frequent watch signal -> passes watch_high_freq
        u_w = _build_v3_synthetic_universe(mode="true_watch_high_freq", n_days=40, n_syms=12)
        r_w = verify_signal_v3(
            spec, u_w, n_perm=400, min_watch_trades=180, min_watch_days=30,
            min_watch_syms=8, min_watch_per_stock_month=1.0,
        )
        self.assertTrue(r_w["tracks"]["watch_high_freq"]["passed"], r_w["tracks"]["watch_high_freq"])

        # 2. True intraday stock signal -> passes intraday_stock
        u_i = _build_v3_synthetic_universe(mode="true_intraday_stock", n_days=40, n_syms=12)
        r_i = verify_signal_v3(spec, u_i, n_perm=400)
        self.assertTrue(r_i["tracks"]["intraday_stock"]["passed"], r_i["tracks"]["intraday_stock"])

        # 3. True sparse 1DTE fat-tail burst (ONLY 5 active days < v2's 8-day floor!) -> passes sparse_burst!
        u_s = _build_v3_synthetic_universe(mode="true_sparse_1dte_burst", n_days=40, n_syms=12)
        r_s = verify_signal_v3(spec, u_s, n_perm=400)
        self.assertEqual(r_s["frequency"]["active_days"], 5)
        self.assertTrue(r_s["tracks"]["sparse_burst"]["passed"], r_s["tracks"]["sparse_burst"])
        self.assertGreater(r_s["option_burst"]["option_sim"]["dte0_otm1pct_hold_eod"]["est_mean_pct"], 0.0)

        # 4. Clone deduplication: keep ONLY stronger among near-clones, keep distinct & protected
        c_strong = {
            "signal_id": "sig_a", "direction": "long", "family": "f2", "passed": True,
            "best_track": "sparse_burst", "grade": 4, "strength_score": 80.0,
            "tracks": {"sparse_burst": {"vehicle": "burst:eod_5pct"}},
            "trigger_sdd_keys": [["HK.00700", f"2026-01-{d:02d}", 1] for d in range(1, 21)],
        }
        c_clone = {
            "signal_id": "sig_b_clone", "direction": "long", "family": "f2", "passed": True,
            "best_track": "sparse_burst", "grade": 3, "strength_score": 68.0,
            "tracks": {"sparse_burst": {"vehicle": "burst:eod_5pct"}},
            "trigger_sdd_keys": [["HK.00700", f"2026-01-{d:02d}", 1] for d in range(1, 18)],
        }
        c_distinct = {
            "signal_id": "sig_c_distinct", "direction": "long", "family": "f6", "passed": True,
            "best_track": "watch_high_freq", "grade": 3, "strength_score": 62.0,
            "tracks": {"watch_high_freq": {"vehicle": "horizon:30m"}},
            "trigger_sdd_keys": [["HK.09988", f"2026-02-{d:02d}", 1] for d in range(1, 21)],
        }
        kept, dropped = deduplicate_signals_v3([c_clone, c_strong, c_distinct])
        self.assertEqual([k["signal_id"] for k in kept], ["sig_a", "sig_c_distinct"])
        self.assertEqual([d["signal_id"] for d in dropped], ["sig_b_clone"])
        self.assertEqual(dropped[0]["clone_of"], "sig_a")

    def test_codex_v3_regressions_lock_barrier_ast_iv_expiry_and_dedup(self) -> None:
        # #1 Unconditional sealed lock & undated future_closes guard
        tks = _make_day_tks("2026-07-01", 30)
        arr = np.full(30, 100.0, dtype=np.float64)
        p_sealed = DayPanel(
            symbol="HK.00700", date="2026-07-01", time_keys=tks,
            opens=arr, highs=arr, lows=arr, closes=arr, volumes=np.full(30, 5000.0, dtype=np.float32),
            atr_pct=0.02, features={}, available_sources=frozenset({"intraday_bars"}),
            future_closes={}, future_dates={}, scalar_features={},
        )
        with self.assertRaises(SealedTestAccessError):
            VerifyUniverseV3([p_sealed], ["2026-07-01"], split="test", allow_sealed=False)

        p_undated = DayPanel(
            symbol="HK.00700", date="2026-06-15", time_keys=_make_day_tks("2026-06-15", 30),
            opens=arr, highs=arr, lows=arr, closes=arr, volumes=np.full(30, 5000.0, dtype=np.float32),
            atr_pct=0.02, features={}, available_sources=frozenset({"intraday_bars"}),
            future_closes={1: 105.0}, future_dates={}, scalar_features={},
        )
        with self.assertRaises(SplitLeakageError):
            VerifyUniverseV3([p_undated], ["2026-06-15"], split="dev")

        # #2 Open-first TP cannot be reversed by same-bar low; exact short 3.00 -> 2.97 hits 1% TP;
        # sparse slots [0, 35] with 30m timeout returns NaN instead of booking slot 0's close
        slots = np.arange(5, dtype=np.int16)
        op = np.array([100.0, 100.0, 102.0, 99.0, 99.0], dtype=np.float64)
        hi = np.array([100.0, 100.2, 102.5, 99.5, 99.5], dtype=np.float64)
        lo = np.array([100.0, 99.8, 98.0, 98.5, 98.5], dtype=np.float64)
        cl = np.array([100.0, 100.0, 98.2, 99.0, 99.0], dtype=np.float64)
        g_open_tp, _, _, out_open_tp = _price_one_barrier(op, hi, lo, cl, slots, 1, 1, 0.01, 0.015, None)
        self.assertEqual(out_open_tp, 1)
        self.assertAlmostEqual(g_open_tp, 0.01, places=8)

        op_s = np.full(5, 3.00, dtype=np.float64)
        hi_s = np.full(5, 3.00, dtype=np.float64)
        lo_s = np.array([3.00, 3.00, 2.97, 3.00, 3.00], dtype=np.float64)
        cl_s = np.full(5, 3.00, dtype=np.float64)
        g_sh, _, _, out_sh = _price_one_barrier(op_s, hi_s, lo_s, cl_s, slots, 1, -1, 0.01, 0.015, None)
        self.assertEqual(out_sh, 1)
        self.assertAlmostEqual(g_sh, 0.01, places=8)

        sp_slots = np.array([0, 35], dtype=np.int16)
        sp_px = np.array([100.0, 100.0], dtype=np.float64)
        g_miss, _, _, _ = _price_one_barrier(sp_px, sp_px, sp_px, sp_px, sp_slots, 0, 1, 0.02, 0.015, 30)
        self.assertTrue(math.isnan(g_miss))

        # #2b Missing timeout bar [0, 1, 35] with 30m hold -> NaN (never book slot 1's close!)
        sp3_slots = np.array([0, 1, 35], dtype=np.int16)
        sp3_px = np.array([100.0, 100.5, 100.0], dtype=np.float64)
        g_miss3, _, _, _ = _price_one_barrier(sp3_px, sp3_px, sp3_px, sp3_px, sp3_slots, 0, 1, 0.02, 0.015, 30)
        self.assertTrue(math.isnan(g_miss3))

        # #3b Empty string future_date rejected
        p_empty_fd = DayPanel(
            symbol="HK.00700", date="2026-06-15", time_keys=_make_day_tks("2026-06-15", 30),
            opens=arr, highs=arr, lows=arr, closes=arr, volumes=np.full(30, 5000.0, dtype=np.float32),
            atr_pct=0.02, features={}, available_sources=frozenset({"intraday_bars"}),
            future_closes={1: 105.0}, future_dates={1: ""}, scalar_features={},
        )
        with self.assertRaises(SplitLeakageError):
            VerifyUniverseV3([p_empty_fd], ["2026-06-15"], split="dev")

        # #6 AST inline numeric literal perturbation prevents bypassing parameter stability (including reversed!)
        inline_spec = SignalSpec(
            signal_id="inline_spike", name="Inline", description="Inline",
            sources=("intraday_bars",), long_expr="2.0 <= m1_vol_ratio_15",
            params={}, metadata={"horizon_band": "any", "family": "test"},
        )
        self.assertEqual(len(_build_perturbed_specs(inline_spec)), 2)
        u_spike = _build_v3_synthetic_universe(mode="param_spike_overfit", n_days=40, n_syms=12)
        r_inline = verify_signal_v3(inline_spec, u_spike, n_perm=300, min_watch_trades=50, min_watch_days=15)
        self.assertFalse(r_inline["passed"], f"Inline param literal must NOT bypass stability: {r_inline['tracks']}")

        # #7 Partial weekly 06MAR26 contract NOT classified as monthly/quarterly
        html_weekly = """<html><body><pre>
<A NAME="SUMMARY">
STOCK OPTIONS DAILY MARKET REPORT AS AT 05 MAR 2026
HKATS   UNDERLYING                          SUMMARY TRADING VOLUME             SUMMARY OPEN INTEREST      IV%
CODE    STOCK                            TOTAL      CALLS       PUTS       TOTAL       CALLS        PUTS    *
TCH TENCENT                 (00700)         10         10          0          10          10           0   30
<A NAME="TCH">
CLASS TCH - TENCENT HOLDINGS LTD                  CLOSING PRICE HK$ 400.000
06MAR26   420.00 C      1.00      1.50      0.90      1.20      +0.10   30         10          10         +10
</pre></body></html>"""
        parsed_w, _ = parse_hkex_dqe_html(html_weekly, "2026-03-05", "2026-03-06")
        self.assertEqual(parsed_w["HK.00700"]["has_1dte_all"], 1)
        self.assertEqual(parsed_w["HK.00700"]["has_1dte_monthly"], 0)

        # #9 Production `vol_iv` resolved & unchanged 1%-OTM 0DTE held to expiry settles at -100%
        iv_val, iv_src = _resolve_t1_iv({"vol_iv": 42.0, "d1_atr_pct": 0.02})
        self.assertAlmostEqual(iv_val, 0.42, places=6)
        self.assertEqual(iv_src, "opend_vol_iv")
        ret_exp_1h = _simulate_bs_option_trade(
            s0=100.0, s1=100.0, elapsed_mins=60, entry_slot=270, session_end_slot=329,
            is_call=True, sigma=0.40, dte_days=0.0, otm_pct=0.01, spread_rt=0.06, settle_at_expiry=True,
        )
        self.assertAlmostEqual(ret_exp_1h, -1.0, places=6)
        # In the final minute (slot 329), 1%-OTM 0DTE has negligible BS value -> NaN (never fake -6.78%!)
        ret_exp_last = _simulate_bs_option_trade(
            s0=100.0, s1=100.0, elapsed_mins=1, entry_slot=329, session_end_slot=329,
            is_call=True, sigma=0.40, dte_days=0.0, otm_pct=0.01, spread_rt=0.06, settle_at_expiry=True,
        )
        self.assertTrue(math.isnan(ret_exp_last))

        # #10 Signed keys keep opposite realized directions separate & protected baseline blocks passing clone
        b_long = {
            "signal_id": "both_1", "direction": "both", "family": "f1", "passed": True,
            "best_track": "intraday_stock", "grade": 3, "strength_score": 65.0,
            "tracks": {"intraday_stock": {"vehicle": "horizon:60m"}},
            "trigger_sdd_keys": [["HK.00700", "2026-01-10", 1], ["HK.00700", "2026-01-11", 1]],
        }
        b_short = {
            "signal_id": "both_2", "direction": "both", "family": "f1", "passed": True,
            "best_track": "intraday_stock", "grade": 3, "strength_score": 60.0,
            "tracks": {"intraday_stock": {"vehicle": "horizon:60m"}},
            "trigger_sdd_keys": [["HK.00700", "2026-01-10", -1], ["HK.00700", "2026-01-11", -1]],
        }
        kept_b, dropped_b = deduplicate_signals_v3([b_long, b_short])
        self.assertEqual(len(kept_b), 2)
        self.assertEqual(len(dropped_b), 0)

        prot_base = {
            "signal_id": "base_v2", "direction": "short", "family": "f1", "passed": False,
            "best_track": None, "grade": 0, "strength_score": 0.0, "tracks": {},
            "trigger_sdd_keys": [["HK.00700", f"2026-01-{d:02d}", -1] for d in range(1, 15)],
        }
        clone_of_base = {
            "signal_id": "new_clone", "direction": "short", "family": "f1", "passed": True,
            "best_track": "intraday_stock", "grade": 4, "strength_score": 78.0,
            "tracks": {"intraday_stock": {"vehicle": "horizon:60m"}},
            "trigger_sdd_keys": [["HK.00700", f"2026-01-{d:02d}", -1] for d in range(1, 14)],
        }
        kept_p, dropped_p = deduplicate_signals_v3([clone_of_base, prot_base], protected_ids={"base_v2"})
        self.assertEqual([k["signal_id"] for k in kept_p], ["base_v2"])
        self.assertEqual(dropped_p[0]["signal_id"], "new_clone")
        self.assertEqual(dropped_p[0]["clone_of"], "base_v2")

    def test_low_frequency_monthly_event_not_blocked_by_frequency_gate(self) -> None:
        """Regression test: frequency is a reference/grade dimension ONLY, NEVER a pass/fail gate!"""
        # Simulate a 4-expiry-day, 8-trade high-quality monthly event (2 triggers/expiry across 4 dates)
        rng = np.random.default_rng(77)
        dates: list[str] = []
        cur = date(2026, 1, 5)
        while len(dates) < 25:
            if cur.weekday() < 5:
                dates.append(cur.isoformat())
            cur += timedelta(days=1)

        event_days = {3, 9, 15, 21}  # Only 4 active days (< old 10-day wall!)
        panels: list[DayPanel] = []
        n_bars = 80
        for di, d in enumerate(dates):
            tks = _make_day_tks(d, n_bars)
            for si in range(12):
                sym = f"HK.{20000 + si:05d}"
                base = 100.0
                noise = rng.normal(0.0, 0.0004, size=n_bars)
                closes = base * np.exp(np.cumsum(noise))
                opens = np.concatenate([[base], closes[:-1]])
                highs = np.maximum(opens, closes) * 1.0005
                lows = np.minimum(opens, closes) * 0.9995
                vols = np.full(n_bars, 50000.0, dtype=np.float32)
                sig = np.zeros(n_bars, dtype=np.float64)
                if di in event_days and si in ((di % 6), (di % 6) + 1):
                    sig[15] = 3.0  # survives ±10% around vr=2.0
                    opens[16] = base
                    opens[17] = base * 1.001
                    opens[18] = base * 1.002
                    for k in range(16, n_bars):
                        closes[k] = base * (1.0 + 0.032 * min(1.0, (k - 15) / 25.0))
                    opens[19:] = closes[18:-1]
                    highs = np.maximum(opens, closes) * 1.002
                    lows = np.minimum(opens, closes) * 0.998
                panels.append(
                    DayPanel(
                        symbol=sym, date=d, time_keys=tks,
                        opens=opens, highs=highs, lows=lows, closes=closes, volumes=vols,
                        atr_pct=0.03, features={"m1_vol_ratio_15": sig},
                        available_sources=frozenset({"intraday_bars", "hkex_options"}),
                        future_closes={}, future_dates={},
                        scalar_features={"vol_iv": 32.0, "opt_has_data": 1.0},
                    )
                )

        uni = VerifyUniverseV3(panels, dates, split="dev")
        spec = SignalSpec(
            signal_id="monthly_low_freq_event", name="Monthly Event", description="Low-freq precision event",
            sources=("intraday_bars", "hkex_options"),
            long_expr="m1_vol_ratio_15 >= vr and opt_has_data >= 1",
            params={"vr": 2.0}, metadata={"horizon_band": "intraday", "family": "f_monthly"},
        )
        res = verify_signal_v3(spec, uni, n_perm=400)
        self.assertEqual(res["frequency"]["n_trades"], 8)
        self.assertEqual(res["frequency"]["active_days"], 4)
        self.assertEqual(res["frequency"]["frequency_tier"], "low_freq_event")
        self.assertEqual(res["grade_reference"]["frequency_policy"], "reference_dimension_only_never_a_gate")
        self.assertTrue(res["tracks"]["intraday_stock"]["passed"], res["tracks"]["intraday_stock"])
        self.assertGreaterEqual(res["grade"], 4)
        self.assertEqual(classify_frequency_tier(250, 60, 20, 1.5), "high_freq_watch")
        self.assertEqual(classify_frequency_tier(80, 30, 20, 0.5), "regular")
        self.assertEqual(classify_frequency_tier(11, 4, 10, 0.22), "low_freq_event")


if __name__ == "__main__":
    unittest.main()
