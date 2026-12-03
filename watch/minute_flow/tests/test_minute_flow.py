import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from watch import market_watch
from watch.feeds import Bar, _now_in, get_profile
from watch.minute_flow.daemon import DEFAULT_CONFIG, Pusher, build_entries, format_push, load_config
from watch.minute_flow.live_feed import LiveFeedServer, bars_to_wire, probe_live_feed


def _mk_daily(days: list[str], close: float = 100.0) -> list[Bar]:
    return [Bar(f"{d} 00:00:00", close, close * 1.01, close * 0.99, close, 1_000_000.0) for d in days]


def _mk_1m(day: str, close: float = 100.0) -> list[Bar]:
    return [
        Bar(f"{day} 09:31:00", close, close * 1.005, close * 0.995, close, 50_000.0),
        Bar(f"{day} 09:32:00", close, close * 1.006, close * 0.996, close * 1.002, 60_000.0),
    ]


class TestMinuteFlow(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config(DEFAULT_CONFIG)

    def test_default_runs_approved_only(self):
        entries, push = build_entries(self.cfg)
        self.assertTrue(entries)
        self.assertTrue(all(e.gate_status == "approved" for e in entries))
        self.assertNotIn("observation", self.cfg["signals"])
        self.assertNotIn("cf_stepup", self.cfg["signals"])
        self.assertNotIn("capflow_every_sec", self.cfg["live"])
        self.assertEqual(set(push), {e.signal_id for e in entries})

    def test_pusher_dedup_and_cap(self):
        cfg = json.loads(json.dumps(self.cfg))
        cfg["push"]["max_per_day"] = 2
        with tempfile.TemporaryDirectory() as d:
            pu = Pusher(cfg, Path(d) / "s.json", dry_run=True)
            self.assertTrue(pu.send("a", "D", "s", "c"))
            self.assertFalse(pu.send("a", "D", "s", "c"))
            self.assertTrue(pu.send("b", "D", "s", "c"))
            self.assertFalse(pu.send("c", "D", "s", "c"))

    def test_format_labels(self):
        base = {"symbol": "HK.00100", "name_cn": "MINIMAX-W", "signal_id": "x", "time": "2026-12-03 14:16:00", "trigger_px": 121.1, "direction": 1}
        s, _ = format_push({**base, "gate_status": "approved", "direction": 1})
        self.assertIn("做多", s)
        s, _ = format_push({**base, "gate_status": "approved", "direction": -1})
        self.assertIn("做空", s)

    def test_live_feed_reused_without_opend(self):
        today = _now_in(get_profile("HK")).strftime("%Y-%m-%d")
        cal = ["2026-11-30", "2026-12-01", "2026-12-02", today]
        d1_wire = {
            "HK.800000": bars_to_wire(_mk_daily(cal, 20000.0)),
            "HK.800700": bars_to_wire(_mk_daily(cal, 4500.0)),
            "HK.00700": bars_to_wire(_mk_daily(cal, 400.0)),
        }
        m1_wire = {
            "HK.800000": bars_to_wire(_mk_1m(today, 20000.0)),
            "HK.800700": bars_to_wire(_mk_1m(today, 4500.0)),
            "HK.00700": bars_to_wire(_mk_1m(today, 400.0)),
        }

        def handler(req: dict) -> dict:
            op = req.get("op")
            if op == "ping":
                return {"ok": True, "pid": os.getpid(), "day": today, "ready": True, "symbols_count": 1, "cands_count": 1}
            if op == "universe_snapshot":
                return {
                    "ok": True, "day": today, "updated_utc": "2026-12-03T02:00:00+00:00",
                    "cal_dates": cal, "symbols": ["HK.00700"], "names": {"HK.00700": "腾讯控股"},
                    "d1_bars": d1_wire,
                    "index_1m": {"HK.800000": m1_wire["HK.800000"], "HK.800700": m1_wire["HK.800700"]},
                    "bars_1m": {"HK.00700": m1_wire["HK.00700"]},
                }
            if op == "bars":
                syms = req.get("symbols", [])
                return {
                    "ok": True, "day": today, "updated_utc": "2026-12-03T02:00:00+00:00",
                    "bars_1m": {s: m1_wire[s] for s in syms if s in m1_wire},
                    "d1_bars": {s: d1_wire[s] for s in syms if s in d1_wire},
                    "names": {"HK.00700": "腾讯控股"},
                    "missing": [s for s in syms if s not in m1_wire],
                    "cal_dates": cal,
                    "index_d1": {"HK.800000": d1_wire["HK.800000"], "HK.800700": d1_wire["HK.800700"]},
                    "index_1m": {"HK.800000": m1_wire["HK.800000"], "HK.800700": m1_wire["HK.800700"]},
                }
            return {"ok": False, "error": "unknown"}

        with tempfile.TemporaryDirectory() as d:
            sock = Path(d) / "live.sock"
            srv = LiveFeedServer(sock, handler)
            srv.start()
            try:
                with mock.patch.dict(os.environ, {"MINUTE_FLOW_SOCKET": str(sock)}):
                    pong = probe_live_feed()
                    self.assertIsNotNone(pong)
                    self.assertEqual(pong["day"], today)

                    with mock.patch.object(market_watch, "open_opend_context", side_effect=AssertionError("must not call OpenD")), \
                         mock.patch.object(market_watch, "load_hkex_dqe_live", return_value=({}, {})):
                        res = market_watch.run_universe_scan_live("HK", days=1)
                    self.assertEqual(res["data_source"], "minute_flow_live")
                    self.assertEqual(res["universe_loaded"], 1)
                    self.assertFalse(res["subscription_budget_truncated"])

                    # Watchlist without radar must also avoid OpenD completely for covered HK symbols
                    with mock.patch.object(market_watch, "open_opend_context", side_effect=AssertionError("must not call OpenD")), \
                         mock.patch.object(market_watch, "find_structure_entry", return_value=(None, None)), \
                         mock.patch.object(market_watch, "load_hkex_dqe_live", return_value=({}, {})):
                        wres = market_watch.run_watchlist_live(["HK.00700"], days=1)
                    self.assertEqual(wres["data_source"], "minute_flow_live")
                    self.assertEqual(len(wres["items"]), 1)
                    self.assertEqual(wres["items"][0]["name"], "腾讯控股")
            finally:
                srv.close()
            self.assertFalse(sock.exists())
            self.assertIsNone(probe_live_feed(sock))


if __name__ == "__main__":
    unittest.main()
