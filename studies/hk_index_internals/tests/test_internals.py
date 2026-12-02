"""Causality, anti-leakage, and math unit tests for hk_index_internals."""
from __future__ import annotations

import unittest
import numpy as np

from studies.hk_index_internals.census import _split_day_indices, _trade_metrics
from studies.hk_index_internals.deriv_panel import _compute_day_cbbc_intraday, _compute_day_hsio_intraday
from studies.hk_index_internals.mine_colab import build_candidate_catalog, eval_rule_on_day
from studies.hk_index_internals.mine_combos_colab import build_orthogonal_atoms
from studies.hk_index_internals.panel import (
    DEV_END,
    DEV_START,
    SEALED_START,
    _accumulate_stock_into_buckets,
    _empty_internals_bucket,
    derive_internals_ratios,
)
from studies.hk_index_internals.strategies import ALL_STRATEGIES


def _synthetic_day(seed: int = 42, m: int = 331) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(seed)
    hhmm = np.empty(m, dtype=np.int32)
    idx = 0
    for h in range(9, 12):
        for mn in range(60):
            if h == 9 and mn < 30:
                continue
            hhmm[idx] = h * 100 + mn
            idx += 1
    hhmm[idx] = 1200
    idx += 1
    for h in range(13, 16):
        for mn in range(60):
            if h == 13 and mn == 0:
                continue
            if idx < m:
                hhmm[idx] = h * 100 + mn
                idx += 1
    if idx < m:
        hhmm[idx] = 1600

    base = 20000.0 * np.exp(np.cumsum(rng.normal(0.0, 0.0008, size=m)))
    op = base * (1.0 + rng.normal(0.0, 0.0003, size=m))
    cl = base * (1.0 + rng.normal(0.0, 0.0003, size=m))
    hi = np.maximum(op, cl) * (1.0 + np.abs(rng.normal(0.0, 0.0004, size=m)))
    lo = np.minimum(op, cl) * (1.0 - np.abs(rng.normal(0.0, 0.0004, size=m)))
    vwap = np.cumsum((hi + lo + cl) / 3.0) / np.arange(1, m + 1)

    a50 = 15.0 * np.exp(np.cumsum(rng.normal(0.0, 0.001, size=m)))
    d = {
        "hhmm": hhmm,
        "hsi_open": op,
        "hsi_high": hi,
        "hsi_low": lo,
        "hsi_close": cl,
        "hsi_day_open": np.full(m, op[0]),
        "hsi_vwap": vwap,
        "a50_close": a50,
        "trin_dvol": np.exp(rng.normal(0.0, 0.7, size=m)),
        "trin_vol": np.exp(rng.normal(0.0, 0.7, size=m)),
        "rtrin15": np.exp(rng.normal(0.0, 0.7, size=m)),
        "rtrin30": np.exp(rng.normal(0.0, 0.7, size=m)),
        "r15_breadth": rng.uniform(0.1, 0.9, size=m),
        "add_ratio": rng.uniform(-0.8, 0.8, size=m),
        "oadd_ratio": rng.uniform(-0.8, 0.8, size=m),
        "vold": np.exp(rng.normal(0.0, 1.0, size=m)),
        "rvold30": np.exp(rng.normal(0.0, 1.0, size=m)),
        "tick1": rng.uniform(-0.85, 0.85, size=m),
        "tick5": rng.uniform(-0.85, 0.85, size=m),
        "vwap_breadth": rng.uniform(0.05, 0.95, size=m),
        "nh_frac": rng.uniform(0.0, 0.18, size=m),
        "nl_frac": rng.uniform(0.0, 0.18, size=m),
        "ew_open_ret": rng.normal(0.0, 0.008, size=m),
        "t1_mkt_cp_z15": np.full(m, 1.2),
        "t1_mkt_call_crowd_frac": np.full(m, 0.40),
        "t1_mkt_put_crowd_frac": np.full(m, 0.40),
        "t1_has_1dte": np.ones(m),
    }
    return d


class InternalsCausalityTests(unittest.TestCase):
    def test_all_40_strategies_prefix_invariance_and_future_open_close_perturbation(self) -> None:
        """Signals at bar t must be invariant to prefix truncation AND independent future open/close perturbation."""
        full_day = _synthetic_day(seed=101)
        cut = 180

        # Independent scaling of open vs close strictly AFTER cut (catches C > O leakage per G2)
        perturbed = {k: v.copy() for k, v in full_day.items()}
        perturbed["hsi_open"][cut + 1 :] *= 1.37
        perturbed["hsi_close"][cut + 1 :] *= 0.71
        perturbed["hsi_high"][cut + 1 :] = np.maximum(
            perturbed["hsi_open"][cut + 1 :], perturbed["hsi_close"][cut + 1 :]
        ) * 1.05
        perturbed["hsi_low"][cut + 1 :] = np.minimum(
            perturbed["hsi_open"][cut + 1 :], perturbed["hsi_close"][cut + 1 :]
        ) * 0.95
        for k in ("trin_dvol", "rtrin15", "rtrin30", "add_ratio", "vold", "tick1", "vwap_breadth", "ew_open_ret"):
            perturbed[k][cut + 1 :] = 999.0

        prefix = {k: v[: cut + 1].copy() for k, v in full_day.items()}

        self.assertEqual(len(ALL_STRATEGIES), 40)
        for sp in ALL_STRATEGIES:
            s_full = sp.fn(full_day, "hsi")
            s_pref = sp.fn(prefix, "hsi")
            s_pert = sp.fn(perturbed, "hsi")
            np.testing.assert_array_equal(
                s_full[: cut + 1],
                s_pref,
                err_msg=f"Prefix leakage in {sp.name}",
            )
            np.testing.assert_array_equal(
                s_full[: cut + 1],
                s_pert[: cut + 1],
                err_msg=f"Future perturbation leakage in {sp.name}",
            )

    def test_trin_exact_formula(self) -> None:
        """Verify Arms Index TRIN = (adv_cnt/dec_cnt) / (adv_dvol/dec_dvol)."""
        n = 20
        b = _empty_internals_bucket(n)
        dates = ["2025-12-01"]
        ds = np.array([0], dtype=np.int32)
        de = np.array([n], dtype=np.int32)

        # 6 advancing stocks (close=11, prev=10, vol=100 each => dvol=1100 each => 6600 total)
        # 6 declining stocks (close=9, prev=10, vol=200 each => dvol=1800 each => 10800 total)
        # Expected TRIN = (6/6) / (6600/10800) = 10800 / 6600 = 1.636363...
        for _ in range(6):
            arr = np.full(n, 11.0)
            _accumulate_stock_into_buckets(
                arr, arr, arr, arr, np.full(n, 100.0), np.ones(n, dtype=np.bool_),
                dates, ds, de, {"2025-12-01": 10.0}, [b]
            )
        for _ in range(6):
            arr = np.full(n, 9.0)
            _accumulate_stock_into_buckets(
                arr, arr, arr, arr, np.full(n, 200.0), np.ones(n, dtype=np.bool_),
                dates, ds, de, {"2025-12-01": 10.0}, [b]
            )
        r = derive_internals_ratios(b)
        self.assertAlmostEqual(float(r["trin_dvol"][0]), 10800.0 / 6600.0, places=5)
        self.assertAlmostEqual(float(r["trin_vol"][0]), 2.0, places=5)

    def test_sealed_split_requires_explicit_unlock(self) -> None:
        dates = ["2025-11-28", DEV_START, DEV_END, "2026-06-20", SEALED_START, "2026-11-27"]
        dev_idx = _split_day_indices(dates, "dev")
        self.assertEqual([dates[i] for i in dev_idx], [DEV_START, DEV_END])
        with self.assertRaises(RuntimeError):
            _split_day_indices(dates, "sealed", confirm_unseal=False)
        sealed_idx = _split_day_indices(dates, "sealed", confirm_unseal=True)
        self.assertEqual([dates[i] for i in sealed_idx], [SEALED_START, "2026-11-27"])

    def test_t_plus_1_open_entry_and_same_day_eod_clip(self) -> None:
        hhmm = np.array([930, 931, 932, 933, 1559, 1600], dtype=np.int32)
        panel = {
            "hhmm": hhmm,
            "hsi_open": np.array([100.0, 100.0, 102.0, 103.0, 105.0, 120.0]),
            "hsi_high": np.array([100.5, 101.0, 104.0, 106.0, 106.0, 125.0]),
            "hsi_low": np.array([99.5, 99.5, 101.5, 102.5, 104.0, 118.0]),
            "hsi_close": np.array([100.0, 101.0, 103.0, 105.0, 105.0, 120.0]),
        }
        # Signal at bar 1 (close=101) -> MUST enter at bar 2 OPEN (102.0), exit EOD at bar 4 CLOSE (105.0, NOT 16:00 bar 5!)
        m = _trade_metrics(panel, 0, 6, trig_rel=1, side=+1, exec_series="hsi")
        raw_bp, mfe_bp, mae_bp = m["eod"]
        self.assertAlmostEqual(raw_bp, (105.0 / 102.0 - 1.0) * 10000.0, places=4)
        self.assertAlmostEqual(mfe_bp, (106.0 / 102.0 - 1.0) * 10000.0, places=4)
        self.assertAlmostEqual(mae_bp, (101.5 / 102.0 - 1.0) * 10000.0, places=4)

    def test_colab_catalog_causality_prefix_invariance(self) -> None:
        full_day = _synthetic_day(seed=202)
        m = len(full_day["hhmm"])
        # Add derived fields expected by mine_colab catalog
        full_day["hsi_open_ret"] = full_day["hsi_close"] / full_day["hsi_day_open"] - 1.0
        full_day["hsi_cap_ew_spread"] = full_day["hsi_open_ret"] - full_day["ew_open_ret"]
        full_day["hsi_turn_up"] = np.ones(m, dtype=np.bool_)
        full_day["hsi_turn_dn"] = np.ones(m, dtype=np.bool_)
        full_day["a50_lead_hsi15"] = np.zeros(m, dtype=np.float64)
        full_day["csi300_lead_hsi15"] = np.zeros(m, dtype=np.float64)
        full_day["trin_open"] = full_day["trin_dvol"].copy()
        full_day["ovold"] = full_day["vold"].copy()
        full_day["dispersion"] = np.full(m, 0.02)
        full_day["t1_2800_cp_ratio"] = np.full(m, 0.65)
        cut = 160
        prefix = {k: v[: cut + 1].copy() for k, v in full_day.items()}
        catalog = build_candidate_catalog()
        self.assertGreaterEqual(len(catalog), 150)
        for rule in catalog:
            s_full = eval_rule_on_day(full_day, rule, "hsi")
            s_pref = eval_rule_on_day(prefix, rule, "hsi")
            np.testing.assert_array_equal(s_full[: cut + 1], s_pref, err_msg=f"Leak in {rule['name']}")

    def test_orthogonal_atoms_causality(self) -> None:
        full_day = _synthetic_day(seed=303)
        m = len(full_day["hhmm"])
        full_day["hsi_prev_close"] = np.full(m, full_day["hsi_open"][0] * 0.99)
        full_day["hsi_open_ret"] = full_day["hsi_close"] / full_day["hsi_day_open"] - 1.0
        full_day["hsi_vs_vwap"] = full_day["hsi_close"] / full_day["hsi_vwap"] - 1.0
        full_day["hsi_cap_ew_spread"] = full_day["hsi_open_ret"] - full_day["ew_open_ret"]
        full_day["hsi_turn_up"] = np.ones(m, dtype=np.bool_)
        full_day["hsi_turn_dn"] = np.ones(m, dtype=np.bool_)
        full_day["a50_lead_hsi15"] = np.zeros(m, dtype=np.float64)
        full_day["csi300_lead_hsi15"] = np.zeros(m, dtype=np.float64)
        full_day["trin_open"] = full_day["trin_dvol"].copy()
        full_day["dispersion"] = np.full(m, 0.02)
        full_day["t1_2800_cp_ratio"] = np.full(m, 0.65)
        full_day["eod_rel"] = np.array([m - 2], dtype=np.int32)

        cut = 170
        perturbed = {k: v.copy() for k, v in full_day.items()}
        perturbed["hsi_open"][cut + 1 :] *= 1.4
        perturbed["hsi_close"][cut + 1 :] *= 0.6
        for k in ("trin_dvol", "rtrin15", "vwap_breadth", "vold", "tick1", "tick5"):
            perturbed[k][cut + 1 :] = 99.0

        specs, t_full = build_orthogonal_atoms([full_day], "hsi")
        _, t_pert = build_orthogonal_atoms([perturbed], "hsi")
        self.assertGreaterEqual(len(specs), 40)
        np.testing.assert_array_equal(t_full[:, 0, : cut + 1], t_pert[:, 0, : cut + 1])

    def test_cbbc_and_hsio_intraday_causality(self) -> None:
        """CBBC killed contracts & HSIO walls at bar t must never leak future bars > t."""
        cl = np.array([25000.0, 24950.0, 24890.0, 24920.0, 24500.0, 25400.0])
        hi = cl + 20.0
        lo = cl - 20.0
        t1_cbbc = {
            "bull_bins": {"24900": 600.0, "24600": 1200.0, "25200": 999.0},  # 25200 already dead vs t1_low=24950
            "bear_bins": {"25300": 800.0, "24900": 999.0},  # 24900 already dead vs t1_high=25150
        }
        full = _compute_day_cbbc_intraday(cl, hi, lo, t1_day_low=24950.0, t1_day_high=25150.0, t1_cbbc=t1_cbbc)
        pref = _compute_day_cbbc_intraday(cl[:4], hi[:4], lo[:4], t1_day_low=24950.0, t1_day_high=25150.0, t1_cbbc=t1_cbbc)
        for k in full:
            np.testing.assert_allclose(full[k][:4], pref[k], equal_nan=True)
        # At bar 2 (low=24870 <= 24900), 24900 Bull bin (600 eq) is killed; 24600 NOT killed until bar 4!
        self.assertAlmostEqual(float(full["cbbc_bull_killed_cum"][1]), 0.0)
        self.assertAlmostEqual(float(full["cbbc_bull_killed_cum"][2]), 600.0)
        self.assertAlmostEqual(float(full["cbbc_bull_killed_cum"][4]), 1800.0)

        t1_opt = {"call_oi_by_k": {"25500": 5000.0}, "put_oi_by_k": {"24500": 4000.0}}
        ofull = _compute_day_hsio_intraday(cl, 25000.0, t1_opt, "hsio")
        opref = _compute_day_hsio_intraday(cl[:4], 25000.0, t1_opt, "hsio")
        for k in ofull:
            np.testing.assert_allclose(ofull[k][:4], opref[k], equal_nan=True)


if __name__ == "__main__":
    unittest.main()
