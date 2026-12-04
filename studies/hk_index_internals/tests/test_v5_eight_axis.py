"""Strict causality & prefix-invariance unit tests for V5 8-Axis Feature Panel."""
from __future__ import annotations

import unittest
import numpy as np

from studies.hk_index_internals.tests.test_deep_v4 import _make_synthetic_panel
from studies.hk_index_internals.v5_eight_axis_panel import (
    _compute_ax3_ax4m_ax5m_ax7_ax8,
    _rolling_levy_area,
)


class V5EightAxisCausalityTests(unittest.TestCase):
    def test_ax3_ax4m_ax5m_ax7_ax8_independent_future_open_close_perturbation(self) -> None:
        """Independently scaling future open/close/high/low/vol MUST NEVER alter past V5 features."""
        arr_a, _dates, ds, de = _make_synthetic_panel(seed=2026, n_days=10)
        n = len(arr_a["hhmm"])
        rng = np.random.default_rng(99)
        # Add required extra fields present in V4 full panel
        arr_a["hsi_open"] = arr_a["hsim_open"] * 0.999
        arr_a["hsi_prev_close"] = np.full(n, 20000.0)
        arr_a["hstech_open"] = arr_a["htim_open"] * 0.999
        arr_a["hstech_close"] = arr_a["htim_close"] * 0.999
        arr_a["hstech_prev_close"] = np.full(n, 4500.0)
        arr_a["hsim_basis_bp"] = rng.normal(0.0, 15.0, size=n)
        arr_a["etf2800_open"] = arr_a["hsi_open"] / 1000.0
        arr_a["etf2800_close"] = arr_a["hsi_close"] / 1000.0 + rng.normal(0.0, 0.01, size=n)
        arr_a["etf3033_open"] = arr_a["hstech_open"] / 1000.0
        arr_a["etf3033_close"] = arr_a["hstech_close"] / 1000.0 + rng.normal(0.0, 0.01, size=n)
        arr_a["a50_close"] = 13.0 + np.cumsum(rng.normal(0.0, 0.01, size=n))
        arr_a["csi300_close"] = 40.0 + np.cumsum(rng.normal(0.0, 0.02, size=n))
        arr_a["ax6_ew160_bp"] = rng.normal(0.0, 50.0, size=n)
        arr_a["sec_tech_bp"] = rng.normal(0.0, 60.0, size=n)
        arr_a["sec_fin_bp"] = rng.normal(0.0, 40.0, size=n)
        arr_a["hsim_rvol_slot"] = rng.uniform(0.5, 3.0, size=n)
        arr_a["cbbc_bull_killed_15m"] = (rng.random(n) > 0.98).astype(np.float64)
        arr_a["cbbc_bear_killed_15m"] = (rng.random(n) > 0.98).astype(np.float64)

        arr_b = {k: v.copy() for k, v in arr_a.items()}
        # Cut mid-day on day 8 (bar 120, 11:30): violently perturb everything strictly after cut_abs!
        cut_abs = int(ds[8]) + 120
        arr_b["hsim_open"][cut_abs:] = arr_b["hsim_open"][cut_abs:] * 1.14 + 90.0
        arr_b["hsim_close"][cut_abs:] = arr_b["hsim_close"][cut_abs:] * 0.87 - 55.0
        arr_b["hsim_high"][cut_abs:] = np.maximum(arr_b["hsim_open"][cut_abs:], arr_b["hsim_close"][cut_abs:]) * 1.05
        arr_b["hsim_low"][cut_abs:] = np.minimum(arr_b["hsim_open"][cut_abs:], arr_b["hsim_close"][cut_abs:]) * 0.95
        arr_b["hsim_volume"][cut_abs:] = arr_b["hsim_volume"][cut_abs:] * 5.2
        arr_b["hsi_close"][cut_abs:] = arr_b["hsi_close"][cut_abs:] * 0.86
        arr_b["hsi_open"][cut_abs:] = arr_b["hsi_open"][cut_abs:] * 1.12
        arr_b["hstech_close"][cut_abs:] = arr_b["hstech_close"][cut_abs:] * 1.19
        arr_b["hsim_basis_bp"][cut_abs:] = arr_b["hsim_basis_bp"][cut_abs:] + 250.0
        arr_b["etf2800_close"][cut_abs:] = arr_b["etf2800_close"][cut_abs:] * 1.15
        arr_b["ax6_ew160_bp"][cut_abs:] = -arr_b["ax6_ew160_bp"][cut_abs:] + 300.0
        arr_b["hsim_rvol_slot"][cut_abs:] = 9.9

        out_a = _compute_ax3_ax4m_ax5m_ax7_ax8(arr_a, ds, de)
        out_b = _compute_ax3_ax4m_ax5m_ax7_ax8(arr_b, ds, de)

        for k in out_a:
            np.testing.assert_allclose(
                out_a[k][:cut_abs],
                out_b[k][:cut_abs],
                equal_nan=True,
                err_msg=f"CAUSALITY LEAK in V5 feature {k}!",
            )

    def test_levy_area_lead_lag_sign(self) -> None:
        """If series X leads series Y by 1 bar on a sine/step wave, Lévy Area A^{X,Y} must be positive."""
        t = np.linspace(0.0, 2.0 * np.pi, 60)
        x = np.sin(t)
        y = np.concatenate(([0.0], x[:-1]))  # Y lags X by 1 bar
        la = _rolling_levy_area(x, y, win=30)
        self.assertTrue(np.nanmean(la[30:]) > 0.05)

    def test_cpcv_embargo_and_dsr_pbo_invariants(self) -> None:
        """CPCV splits must have zero train/test overlap plus >=3-day bilateral embargo; DSR/PBO must behave monotonically."""
        from studies.hk_index_internals.v5_cpcv_core import (
            compute_pbo_from_matrix,
            deflated_sharpe_ratio,
            make_cpcv_splits,
        )

        splits = make_cpcv_splits(214, n_blocks=6, k_test=2, embargo=3)
        self.assertEqual(len(splits), 15)
        for tr_m, te_m in splits:
            self.assertFalse(np.any(tr_m & te_m))
            te_idx = np.where(te_m)[0]
            tr_idx = np.where(tr_m)[0]
            min_dist = int(np.min(np.abs(te_idx[:, None] - tr_idx[None, :])))
            self.assertGreaterEqual(min_dist, 4)  # embargo=3 excludes +/-1,2,3

        rng = np.random.default_rng(777)
        moderate = rng.normal(12.0, 30.0, size=180)
        dsr_1 = deflated_sharpe_ratio(moderate, n_trials=1)
        dsr_100 = deflated_sharpe_ratio(moderate, n_trials=100)
        self.assertGreater(dsr_1, 0.90)
        self.assertGreater(dsr_1, dsr_100)

        # Perfect rank preservation -> PBO = 0.0; inverted -> PBO = 1.0
        is_m = np.tile(np.array([1.0, 2.0, 5.0, 10.0]), (15, 1))
        oos_good = np.tile(np.array([0.5, 1.0, 3.0, 9.0]), (15, 1))
        oos_bad = np.tile(np.array([9.0, 3.0, 1.0, -5.0]), (15, 1))
        self.assertEqual(compute_pbo_from_matrix(is_m, oos_good)["pbo"], 0.0)
        self.assertEqual(compute_pbo_from_matrix(is_m, oos_bad)["pbo"], 1.0)

    def test_limit_or_chase_conservative_fill_and_cost(self) -> None:
        """Limit pullback requires strict trade-through; timeout chase pays 3bp vs maker 1bp; SL checked before TP."""
        from studies.hk_index_internals.v5_w2_exec_deep import simulate_limit_or_chase_1m

        tpl = {"name": "E1_fast_scalp", "sl_atr": 0.35, "tp_atr": 0.70, "trail_act": None, "trail_dist": None, "max_bars": 10}
        # Bar 0 trigger at close=100.0, atr=10.0, pullback=0.10 -> lim_px=99.0 for LONG
        op = np.array([100.0, 99.5, 100.0, 100.5, 101.0, 102.0, 102.0])
        hi = np.array([100.2, 100.0, 100.5, 101.0, 101.5, 102.5, 102.5])
        lo = np.array([99.8, 99.0, 99.5, 100.0, 100.5, 101.5, 101.5])  # Bar 1 lo == 99.0 (touch only, NOT strictly < 99.0!)
        cl = np.array([100.0, 99.8, 100.2, 100.8, 101.2, 102.0, 102.0])

        # Pure cancel: touch-only must NOT fill
        net_c, _, st_c = simulate_limit_or_chase_1m(op, hi, lo, cl, 0, 6, +1, 10.0, tpl, pullback_atr=0.10, max_wait=3, chase=False)
        self.assertTrue(np.isnan(net_c))
        self.assertEqual(st_c, 0)

        # Timeout chase: waits bars 1..3 unfilled -> chases bar 4 open (101.0), exits eod bar 6 close (102.0), pays 3bp
        net_h, raw_h, st_h = simulate_limit_or_chase_1m(op, hi, lo, cl, 0, 6, +1, 10.0, tpl, pullback_atr=0.10, max_wait=3, chase=True)
        self.assertEqual(st_h, 2)
        self.assertAlmostEqual(raw_h, (102.0 / 101.0 - 1.0) * 10000.0, places=4)
        self.assertAlmostEqual(net_h, raw_h - 3.0, places=4)

        # Strict trade-through (lo[1]=98.5 < 99.0) -> fills at lim_px=99.0, pays 1bp maker
        lo2 = lo.copy()
        lo2[1] = 98.5
        net_m, raw_m, st_m = simulate_limit_or_chase_1m(op, hi, lo2, cl, 0, 6, +1, 10.0, tpl, pullback_atr=0.10, max_wait=3, chase=False)
        self.assertEqual(st_m, 1)
        self.assertAlmostEqual(raw_m, (102.0 / 99.0 - 1.0) * 10000.0, places=4)
        self.assertAlmostEqual(net_m, raw_m - 1.0, places=4)

    def test_fill_bar_cannot_take_profit_from_pre_fill_extreme(self) -> None:
        """Regression for Codex R1 [MANDATORY #3]: fill bar OHLC=100/107/98/99 with lim=99, TP=106 MUST NOT TP on fill bar."""
        from studies.hk_index_internals.v5_cpcv_core import simulate_passive_pullback_1m
        from studies.hk_index_internals.v5_w2_exec_deep import simulate_limit_or_chase_1m

        tpl = {"name": "E1_fast_scalp", "sl_atr": 0.35, "tp_atr": 0.70, "trail_act": None, "trail_dist": None, "max_bars": 5}
        # Bar 0 close=100, atr=10, pullback=0.10 -> lim=99, SL=95.5, TP=106.0
        # Bar 1 OHLC = 100 / 107 / 98 / 99 (could go 100->107->98->99, never reaching 106 AFTER fill at 99!)
        # Bars 2..4 flat at 99 -> must exit at 99.0 (raw_bp == 0.0), NEVER +707bp!
        op = np.array([100.0, 100.0, 99.0, 99.0, 99.0])
        hi = np.array([100.0, 107.0, 99.0, 99.0, 99.0])
        lo = np.array([100.0, 98.0, 99.0, 99.0, 99.0])
        cl = np.array([100.0, 99.0, 99.0, 99.0, 99.0])

        raw_core = simulate_passive_pullback_1m(op, hi, lo, cl, 0, 4, +1, 10.0, tpl, pullback_atr=0.10, max_wait=3)
        self.assertAlmostEqual(raw_core, 0.0, places=4)
        net_w2, raw_w2, st_w2 = simulate_limit_or_chase_1m(op, hi, lo, cl, 0, 4, +1, 10.0, tpl, pullback_atr=0.10, max_wait=3, chase=False)
        self.assertEqual(st_w2, 1)
        self.assertAlmostEqual(raw_w2, 0.0, places=4)
        self.assertAlmostEqual(net_w2, -1.0, places=4)

    def test_settlement_dte_invariant_to_appending_future_dates(self) -> None:
        """Regression for Codex R1 [MANDATORY #1]: appending 2026-11-30 MUST NOT change DTE of 2026-11-26/27."""
        from studies.hk_index_internals.v5_eight_axis_panel import _compute_settlement_dte_map

        d_trunc = ["2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27"]
        d_full = d_trunc + ["2026-11-30", "2026-12-01"]
        m_trunc = _compute_settlement_dte_map(d_trunc)
        m_full = _compute_settlement_dte_map(d_full)
        for d in d_trunc:
            self.assertEqual(m_trunc[d], m_full[d], f"DTE changed for {d} when future dates were appended!")
        # 2026-11-27 is the 2nd-to-last HK trading day of Nov 2026 (Nov 30 is last), so DTE(11-26)=1, DTE(11-27)=0
        self.assertEqual(m_trunc["2026-11-26"], 1)
        self.assertEqual(m_trunc["2026-11-27"], 0)

    def test_pbo_never_peeks_at_oos_availability_and_dsr_uses_empirical_var(self) -> None:
        """Regression for Codex R1 [MANDATORY #4 & #5]: PBO picks IS champion strictly on IS; DSR responds to sr_var."""
        from studies.hk_index_internals.v5_cpcv_core import compute_pbo_from_matrix, deflated_sharpe_ratio

        # Candidate 0 is IS champion (100.0) but has NaN OOS (0 test trades -> treated as 0.0);
        # Candidates 1, 2 have lower IS (5.0, 1.0) and positive OOS (10.0, 20.0).
        # Old buggy code skipped Candidate 0 and picked Candidate 1; fixed code MUST pick Candidate 0 (worst OOS -> PBO=1.0).
        is_m = np.tile(np.array([100.0, 5.0, 1.0]), (10, 1))
        oos_m = np.tile(np.array([np.nan, 10.0, 20.0]), (10, 1))
        res = compute_pbo_from_matrix(is_m, oos_m)
        self.assertEqual(res["pbo"], 1.0)
        self.assertEqual(res["mean_oos_top1"], 0.0)

        rng = np.random.default_rng(777)
        arr = rng.normal(12.0, 30.0, size=180)
        dsr_small_var = deflated_sharpe_ratio(arr, n_trials=20, sr_var=0.002)
        dsr_large_var = deflated_sharpe_ratio(arr, n_trials=20, sr_var=0.020)
        self.assertGreater(dsr_small_var, dsr_large_var)


if __name__ == "__main__":
    unittest.main()
