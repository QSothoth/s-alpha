import json
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from watch.minute_flow.daemon import DEFAULT_CONFIG, Pusher, build_entries, cf_stepup_events, format_push, load_config


class TestMinuteFlow(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config(DEFAULT_CONFIG)

    def test_default_runs_approved_only(self):
        entries, push = build_entries(self.cfg)
        self.assertTrue(entries)
        self.assertTrue(all(e.gate_status == "approved" for e in entries))
        self.assertFalse(self.cfg["signals"]["cf_stepup"]["enabled"])
        self.assertEqual(set(push), {e.signal_id for e in entries})

    def test_observation_entry_loadable_when_enabled(self):
        cfg = json.loads(json.dumps(self.cfg))
        for ob in cfg["signals"]["observation"]:
            ob["enabled"] = True
        gates = {e.signal_id: e.gate_status for e in build_entries(cfg)[0]}
        self.assertEqual(gates["w3_hod_break_thrust_dd_long"], "dev_observation_only")

    def test_cf_stepup_flat_price_only(self):
        idx = pd.date_range("2026-12-03 09:31", periods=120, freq="min")
        rng = np.random.default_rng(0)
        steps = rng.normal(0, 1e5, len(idx))
        steps[80] = 5e7  # one large step-up
        cf = pd.DataFrame({"super_in_flow": np.cumsum(steps), "big_in_flow": 0.0}, index=idx)
        flat = pd.Series(100.0, index=idx)
        p = {"z_min": 4, "adv_frac_min": 0.003, "max_abs_ret5": 0.01, "cooldown_min": 30, "z_warmup_min": 30}
        ev = cf_stepup_events(cf, flat, 1e9, p)
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["time"][11:16], idx[80].strftime("%H:%M"))
        jump = flat.copy(); jump.iloc[74:] = 100.0 * 1.01 ** np.arange(1, len(idx) - 73)  # price rallying with the flow -> not a seed
        self.assertEqual(cf_stepup_events(cf, jump, 1e9, p), [])
        self.assertEqual(cf_stepup_events(cf, flat, 1e9, p, after=ev[0]["time"]), [])

    def test_pusher_dedup_and_cap(self):
        cfg = json.loads(json.dumps(self.cfg)); cfg["push"]["max_per_day"] = 2
        with tempfile.TemporaryDirectory() as d:
            pu = Pusher(cfg, Path(d) / "s.json", dry_run=True)
            self.assertTrue(pu.send("a", "D", "s", "c"))
            self.assertFalse(pu.send("a", "D", "s", "c"))
            self.assertTrue(pu.send("b", "D", "s", "c"))
            self.assertFalse(pu.send("c", "D", "s", "c"))

    def test_format_labels(self):
        base = {"symbol": "HK.00100", "name_cn": "MINIMAX-W", "signal_id": "x", "time": "2026-12-03 14:16:00", "trigger_px": 121.1, "direction": 1}
        s, c = format_push({**base, "gate_status": "dev_observation_only"})
        self.assertIn("观察·未验证", s); self.assertIn("封存集", c)
        s, _ = format_push({**base, "gate_status": "approved", "direction": -1})
        self.assertIn("做空", s)


if __name__ == "__main__":
    unittest.main()
