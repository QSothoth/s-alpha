"""Causality and conservative 1m exit-simulation unit tests for HK-IDX-ENS-V3."""
from __future__ import annotations

import unittest
import numpy as np

from studies.hk_index_internals.ensemble_features import (
    EXIT_TEMPLATES,
    build_causal_continuous_zscores,
    simulate_exit_1m,
)


class EnsembleV3Tests(unittest.TestCase):
    def test_conservative_same_bar_stop_before_tp(self) -> None:
        """If a single 1m bar breaches BOTH stop-loss and take-profit, STOP-LOSS must trigger."""
        op = np.array([100.0, 100.0, 100.0, 100.0])
        hi = np.array([100.0, 105.0, 105.0, 100.0])
        lo = np.array([100.0, 95.0, 95.0, 100.0])
        cl = np.array([100.0, 102.0, 102.0, 100.0])
        tpl = EXIT_TEMPLATES[0]  # E1_fast_scalp: sl=0.35 ATR, tp=0.70 ATR
        # Entry at bar 1 open = 100.0, atr = 2.0 -> SL = 99.3, TP = 101.4
        # Bar 1 has hi=105 >= 101.4 AND lo=95 <= 99.3 -> MUST exit at SL (99.3 => -70bp)!
        raw_bp, mfe, mae, hb = simulate_exit_1m(op, hi, lo, cl, trig_rel=0, eod_rel=3, side=+1, atr=2.0, template=tpl)
        self.assertAlmostEqual(raw_bp, -70.0, places=3)
        self.assertEqual(hb, 1)

    def test_trailing_stop_activates_strictly_for_next_bar(self) -> None:
        """Trailing stop updated on bar k must only protect bar k+1 onward (zero same-bar lookahead)."""
        # E2_swing_trail: sl=0.50 ATR, trail_act=0.40 ATR, trail_dist=0.35 ATR
        # Entry bar 1 open = 100.0, atr = 2.0 -> init SL = 99.0, act at 100.8, trail_dist = 0.7
        op = np.array([100.0, 100.0, 101.5, 101.0, 100.5])
        hi = np.array([100.0, 102.0, 102.0, 101.2, 100.8])
        lo = np.array([100.0, 99.5, 101.4, 100.9, 100.0])
        cl = np.array([100.0, 101.6, 101.5, 101.0, 100.2])
        tpl = EXIT_TEMPLATES[1]
        # Bar 1: lo=99.5 > 99.0 (survives), hi=102.0 activates trail -> new stop = 102.0 - 0.7 = 101.3 for bar 2+
        # Bar 2: lo=101.4 > 101.3 (survives), hi=102.0 -> stop stays 101.3
        # Bar 3: op=101.0 < 101.3 -> gaps through stop -> exits conservatively at min(open=101.0, stop=101.3) = 101.0 (+100bp)!
        raw_bp, _mfe, _mae, hb = simulate_exit_1m(op, hi, lo, cl, trig_rel=0, eod_rel=4, side=+1, atr=2.0, template=tpl)
        self.assertAlmostEqual(raw_bp, 100.0, places=3)
        self.assertEqual(hb, 3)

    def test_causal_expanding_zscore_zero_future_leak(self) -> None:
        """Perturbing day d+1 must NEVER alter expanding z-scores on day d."""
        rng = np.random.default_rng(77)

        def make_day(shift_val: float = 0.0) -> dict[str, np.ndarray]:
            m = 60
            d = {"hhmm": np.arange(930, 930 + m, dtype=np.int32)}
            for k in (
                "trin_dvol", "rtrin15", "rtrin30", "vwap_breadth", "vold", "tick1", "tick5", "dispersion",
                "hsim_basis_chg15", "hsim_basis_vs_open", "hsim_ah_ret_bp", "hsim_open_vs_ah_bp", "t1_hsif_oi_dir",
                "hsio_near_gex", "t1_hsio_atm_iv", "t1_hsio_vol_pcr", "t1_hsio_skew",
                "cbbc_near_imb", "t1_cbbc_retail_z10", "t1_dw_retail_net_diff",
                "t1_sb_net_z10", "x60_nq_f_ret3h_bp", "x60_usdcny_ret3h_bp", "kweb_misprice_bp",
                "hsi_vs_vwap_bp", "hsi_comp30_atr", "tech_vs_hsi_bp", "a50_lead_hsi15_bp",
            ):
                d[k] = rng.normal(shift_val, 1.0, size=m)
            return d

        warm = [make_day(0.0) for _ in range(5)]
        days_a = [make_day(0.0) for _ in range(4)]
        days_b = [{k: v.copy() for k, v in d.items()} for d in days_a]
        # Huge shock on day index 2 and 3 in days_b
        for k in days_b[2]:
            if k != "hhmm":
                days_b[2][k] = days_b[2][k] + 500.0
                days_b[3][k] = days_b[3][k] - 500.0

        _, za = build_causal_continuous_zscores(days_a, warm, "hsi")
        _, zb = build_causal_continuous_zscores(days_b, warm, "hsi")
        # Days 0 and 1 MUST be bit-for-bit identical despite massive shock on days 2 and 3!
        np.testing.assert_allclose(za[:, :2, :], zb[:, :2, :], equal_nan=True)


if __name__ == "__main__":
    unittest.main()
