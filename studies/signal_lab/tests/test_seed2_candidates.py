"""冻结候选的契约、方向及缺失输入测试。"""
import unittest

import numpy as np

from studies.signal_lab.seed2_candidates import all_candidates, audit_candidates, bare_seed, candidate_specs
from studies.signal_lab.signal_spec import evaluate_signal_scalar, evaluate_signal_vectorized, validate_signal_spec


class CandidateContractTests(unittest.TestCase):
    def test_frozen_schools_and_pure_sources(self):
        self.assertEqual(len(candidate_specs("W1")), 45)
        self.assertEqual(len(candidate_specs("W2")), 36)
        specs = all_candidates() + audit_candidates() + [bare_seed()]
        self.assertEqual(len({s.expr_hash() for s in specs}), len(specs))
        self.assertEqual(len({s.signal_id for s in specs}), len(specs))
        for spec in specs:
            validate_signal_spec(spec)
            self.assertLessEqual(set(spec.sources), {"daily_bars", "intraday_bars"})
            if spec.metadata.get("stage") == "predeclared":
                self.assertNotEqual(bool(spec.long_expr), bool(spec.short_expr))
                self.assertTrue(spec.params)
                if spec.metadata["family"] == "gaps":
                    self.assertIn("daily_bars", spec.sources)
        with self.assertRaises(ValueError):
            candidate_specs("validation")

    def test_each_missing_field_fails_closed(self):
        for spec in all_candidates() + audit_candidates() + [bare_seed()]:
            fields = validate_signal_spec(spec)
            features = {f: np.ones(2) for f in fields}
            for missing in fields:
                bad = dict(features, **{missing: np.full(2, np.nan)})
                np.testing.assert_array_equal(
                    evaluate_signal_vectorized(spec, bad, frozenset(spec.sources), 2), [0, 0])
                self.assertEqual(evaluate_signal_scalar(
                    spec, {k: float(v[0]) for k, v in bad.items()}, frozenset(spec.sources))[0], 0)

    def test_real_direction_and_closed_bar_gate(self):
        spec = next(s for s in candidate_specs() if s.signal_id.endswith("absorption_high_volume_wick"))
        features = {"m5_closed": 1.0, "m5_vol_ratio": 2.0, "m5_lower_wick": 0.7,
                    "m5_upper_wick": 0.1, "m5_ret": 0.003}
        self.assertEqual(evaluate_signal_scalar(spec, features, frozenset(spec.sources))[0], 1)
        features.update(m5_lower_wick=0.1, m5_upper_wick=0.7, m5_ret=-0.003)
        self.assertEqual(evaluate_signal_scalar(spec, features, frozenset(spec.sources))[0], 0)
        short_spec = next(s for s in candidate_specs() if s.signal_id.endswith("sweep_volume_reclaim"))
        short_features = {"m5_closed": 1.0, "m5_sweep_high": 1.0, "m5_vol_ratio": 2.0, "m5_ret": -0.003}
        self.assertEqual(evaluate_signal_scalar(short_spec, short_features, frozenset(short_spec.sources))[0], -1)
        features["m5_closed"] = 0.0
        self.assertEqual(evaluate_signal_scalar(spec, features, frozenset(spec.sources))[0], 0)

    def test_live_style_gap_without_optional_prevclose(self):
        from datetime import datetime, timedelta
        from studies.signal_lab.sources import compute_non_repainting_intraday_features
        times = [(datetime(2026, 3, 10, 9, 31) + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S") for i in range(10)]
        opening = np.full(10, 100.0)
        close = 100 + np.arange(10) * 0.1
        live = compute_non_repainting_intraday_features(times, opening, close + 0.2,
                                                       opening - 0.2, close, np.full(10, 100.0))
        self.assertTrue(np.isnan(live["intra_gap_pct"]).all())
        env = {k: float(v[-1]) for k, v in live.items()}
        env.update(d1_prev_close=99.0, m5_vol_ratio=2.0, m15_ret=0.003)
        continuation = next(s for s in candidate_specs() if s.signal_id.endswith("gaps_continuation"))
        self.assertEqual(evaluate_signal_scalar(continuation, env, frozenset(continuation.sources))[0], 0)
        # This mechanism is pure short and must reject an upward gap.
        env.update(d1_prev_close=102.0, m15_ret=-0.003)
        self.assertEqual(evaluate_signal_scalar(continuation, env, frozenset(continuation.sources))[0], -1)
        env["d1_prev_close"] = 99.0
        unfilled = next(s for s in candidate_specs("W2") if s.signal_id.endswith("gaps_unfilled_trend"))
        env.update(intra_vwap_slope_5m=0.001, m5_ret=0.003)
        self.assertEqual(evaluate_signal_scalar(unfilled, env, frozenset(unfilled.sources))[0], 1)
        env["intra_day_low"] = 98.5
        self.assertEqual(evaluate_signal_scalar(unfilled, env, frozenset(unfilled.sources))[0], 0)
        filled = next(s for s in candidate_specs() if s.signal_id.endswith("gaps_filled_reclaim"))
        env.update(intra_day_close=98.9, intra_vwap_cross=-1)
        self.assertEqual(evaluate_signal_scalar(filled, env, frozenset(filled.sources))[0], -1)
        env["intra_day_close"] = 99.5
        self.assertEqual(evaluate_signal_scalar(filled, env, frozenset(filled.sources))[0], 0)
        for spec in all_candidates():
            if spec.metadata["family"] == "gaps":
                self.assertFalse(any(f.startswith("intra_gap") for f in validate_signal_spec(spec)))

    def test_asymmetric_audit_requires_strict_history(self):
        long_spec, short_spec = audit_candidates()
        self.assertEqual(long_spec.metadata["side"], "long")
        self.assertEqual(short_spec.metadata["side"], "short")
        env = dict(m5_closed=1, d1_ret_3d=-0.06, d1_dist_ma20=-0.06,
                   m5_sweep_low_6=float("nan"), m5_lower_wick=0.7)
        self.assertEqual(evaluate_signal_scalar(long_spec, env, frozenset(long_spec.sources))[0], 0)
        env["m5_sweep_low_6"] = 1
        self.assertEqual(evaluate_signal_scalar(long_spec, env, frozenset(long_spec.sources))[0], 1)
        env = dict(m5_closed=1, d1_ret_1d=0.04, d1_vol_ratio_15d=2.5,
                   m5_sweep_high_6=1, m5_upper_wick=0.7)
        self.assertEqual(evaluate_signal_scalar(short_spec, env, frozenset(short_spec.sources))[0], -1)

    def test_bare_seed_is_original(self):
        from studies.signal_lab.evolve import seed_and_fork_specs
        self.assertEqual(bare_seed().expr_hash(), seed_and_fork_specs()["seed2"][0].expr_hash())


if __name__ == "__main__":
    unittest.main()
