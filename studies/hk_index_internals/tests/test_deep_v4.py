"""Strict causality & prefix-invariance unit tests for V4 Deep Institutional Trader Panel."""
from __future__ import annotations

import unittest
import numpy as np

from studies.hk_index_internals.deep_trader_panel import (
    _compute_cross_futures_lead,
    _compute_deep_arms_and_breadth,
    _compute_futures_microstructure,
)


def _make_synthetic_panel(seed: int = 42, n_days: int = 8) -> tuple[dict[str, np.ndarray], list[str], np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    # Build realistic HK session minutes: 09:30..11:59 (150m) + 13:00..15:59 (180m) = 330m/day
    morn = [h * 100 + m for h in (9, 10, 11) for m in range(60) if not (h == 9 and m < 30)]
    aft = [h * 100 + m for h in (13, 14, 15) for m in range(60)]
    day_hhmm = np.array(morn + aft, dtype=np.int32)
    m = len(day_hhmm)
    n = n_days * m

    dates = [f"2026-01-{10 + i:02d}" for i in range(n_days)]
    day_starts = np.arange(0, n, m, dtype=np.int64)
    day_ends = day_starts + m

    hhmm = np.tile(day_hhmm, n_days)
    base_p = 20000.0 + np.cumsum(rng.normal(0.0, 12.0, size=n))
    op = base_p + rng.normal(0.0, 3.0, size=n)
    cl = base_p + rng.normal(0.0, 5.0, size=n)
    hi = np.maximum(op, cl) + np.abs(rng.normal(4.0, 3.0, size=n))
    lo = np.minimum(op, cl) - np.abs(rng.normal(4.0, 3.0, size=n))
    vol = rng.uniform(50.0, 800.0, size=n)

    t_base = 4500.0 + np.cumsum(rng.normal(0.0, 4.0, size=n))
    t_op = t_base + rng.normal(0.0, 1.0, size=n)
    t_cl = t_base + rng.normal(0.0, 1.5, size=n)
    t_hi = np.maximum(t_op, t_cl) + np.abs(rng.normal(1.5, 1.0, size=n))
    t_lo = np.minimum(t_op, t_cl) - np.abs(rng.normal(1.5, 1.0, size=n))
    t_vol = rng.uniform(20.0, 400.0, size=n)

    arrs = {
        "hhmm": hhmm,
        "hsi_close": cl.copy(),
        "hsi_day_atr14": np.full(n, 350.0, dtype=np.float64),
        "hstech_day_atr14": np.full(n, 110.0, dtype=np.float64),
        "trin_dvol": np.exp(rng.normal(0.0, 0.4, size=n)),
        "add_ratio": np.clip(rng.normal(0.0, 0.35, size=n), -0.95, 0.95),
        "tick1": np.clip(rng.normal(0.0, 0.3, size=n), -1.0, 1.0),
        "vold": np.exp(rng.normal(0.0, 0.8, size=n)),
        "rvold30": np.exp(rng.normal(0.0, 0.8, size=n)),
        "hsim_open": op,
        "hsim_high": hi,
        "hsim_low": lo,
        "hsim_close": cl,
        "hsim_volume": vol,
        "htim_open": t_op,
        "htim_high": t_hi,
        "htim_low": t_lo,
        "htim_close": t_cl,
        "htim_volume": t_vol,
    }
    return arrs, dates, day_starts, day_ends


class DeepV4CausalityTests(unittest.TestCase):
    def test_cross_day_and_intraday_prefix_invariance(self) -> None:
        """Independently scaling future open/close/high/low/vol MUST NEVER alter past features."""
        arr_a, dates, ds, de = _make_synthetic_panel(seed=101, n_days=8)
        arr_b = {k: v.copy() for k, v in arr_a.items()}

        # Cut point: day 6, bar 90 (11:00) — mutate EVERYTHING strictly after bar 90 on day 6 & all of day 7
        cut_abs = int(ds[6]) + 90
        arr_b["hsim_open"][cut_abs:] = arr_b["hsim_open"][cut_abs:] * 1.13 + 75.0
        arr_b["hsim_close"][cut_abs:] = arr_b["hsim_close"][cut_abs:] * 0.89 - 40.0
        arr_b["hsim_high"][cut_abs:] = np.maximum(arr_b["hsim_open"][cut_abs:], arr_b["hsim_close"][cut_abs:]) * 1.04
        arr_b["hsim_low"][cut_abs:] = np.minimum(arr_b["hsim_open"][cut_abs:], arr_b["hsim_close"][cut_abs:]) * 0.96
        arr_b["hsim_volume"][cut_abs:] = arr_b["hsim_volume"][cut_abs:] * 4.3
        arr_b["htim_open"][cut_abs:] = arr_b["htim_open"][cut_abs:] * 0.91
        arr_b["htim_close"][cut_abs:] = arr_b["htim_close"][cut_abs:] * 1.17
        arr_b["hsi_close"][cut_abs:] = arr_b["hsi_close"][cut_abs:] * 0.87
        arr_b["trin_dvol"][cut_abs:] = arr_b["trin_dvol"][cut_abs:] * 2.7
        arr_b["add_ratio"][cut_abs:] = -arr_b["add_ratio"][cut_abs:]
        arr_b["tick1"][cut_abs:] = -arr_b["tick1"][cut_abs:]
        arr_b["vold"][cut_abs:] = arr_b["vold"][cut_abs:] * 5.0
        arr_b["rvold30"][cut_abs:] = arr_b["rvold30"][cut_abs:] * 0.2

        on_hi = {d: 20150.0 for d in dates}
        on_lo = {d: 19850.0 for d in dates}

        out_a: dict[str, np.ndarray] = {}
        out_b: dict[str, np.ndarray] = {}
        out_a.update(_compute_deep_arms_and_breadth(arr_a, ds, de))
        out_b.update(_compute_deep_arms_and_breadth(arr_b, ds, de))
        out_a.update(_compute_futures_microstructure(arr_a, dates, ds, de, "hsim", 25.0, on_hi, on_lo))
        out_b.update(_compute_futures_microstructure(arr_b, dates, ds, de, "hsim", 25.0, on_hi, on_lo))
        out_a.update(_compute_cross_futures_lead(arr_a, ds, de))
        out_b.update(_compute_cross_futures_lead(arr_b, ds, de))

        for k in out_a:
            np.testing.assert_allclose(
                out_a[k][:cut_abs],
                out_b[k][:cut_abs],
                equal_nan=True,
                err_msg=f"CAUSALITY VIOLATION detected in V4 feature: {k}",
            )

    def test_ib_or30_and_lunch_gap_are_zero_or_nan_before_completion(self) -> None:
        """OR30 must be inactive <10:00, IB inactive <10:30, lunch_gap NaN <13:00."""
        arr, dates, ds, de = _make_synthetic_panel(seed=7, n_days=3)
        out = _compute_futures_microstructure(arr, dates, ds, de, "hsim", 25.0, {}, {})
        hh = arr["hhmm"]
        self.assertTrue(np.all(out["hsim_or30_brk_up"][hh < 1000] == 0.0))
        self.assertTrue(np.all(out["hsim_or30_fail_up"][hh < 1000] == 0.0))
        self.assertTrue(np.all(np.isnan(out["hsim_ib_width_atr"][hh < 1030])))
        self.assertTrue(np.all(out["hsim_ib_brk_up"][hh < 1030] == 0.0))
        self.assertTrue(np.all(out["hsim_ib_fail_dn"][hh < 1030] == 0.0))
        self.assertTrue(np.all(np.isnan(out["hsim_lunch_gap_bp"][hh < 1300])))
        self.assertTrue(np.all(np.isfinite(out["hsim_lunch_gap_bp"][hh >= 1300])))


if __name__ == "__main__":
    unittest.main()
