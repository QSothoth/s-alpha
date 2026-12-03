import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

from watch.minute_flow import daemon
from watch.minute_flow.storage import BARS, atomic_path, inspect_csv, write_frame
from watch.minute_flow.quotes import Quotes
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


class TestRecovery(unittest.TestCase):
    def setUp(self):
        from datetime import datetime
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = load_config(DEFAULT_CONFIG)
        self.cfg.update(out_root=self.tmp.name, gdrive_remote=self.tmp.name + "/remote")
        self.cfg["eod"].update(option_top_n=1, option_batch=1, chain_window_days=[[0, 1]])
        self.cfg["push"]["enabled"] = False
        self.clock = mock.patch.object(daemon, "hk_now", return_value=datetime(2026, 12, 3, 17))
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.addCleanup(setattr, daemon, "LOG_FILE", None)
        self.ctx = mock.Mock()
        self.pool = ["HK.00001", "HK.00002"]
        self.ctx.subscribe.return_value = self.ctx.unsubscribe.return_value = (0, None)
        self.ctx.get_option_chain.side_effect = lambda code, **kw: (0, pd.DataFrame([
            dict(code=code + "C", strike_price=101, option_type="CALL", strike_time="2026-12-30")]))
        self.ctx.get_market_snapshot.side_effect = lambda codes: (0, pd.DataFrame([
            dict(code=c, stock_owner=c[:-1], volume=2, last_price=1) for c in codes]))
        self.day = "2026-12-03"
        self.times = pd.date_range(self.day + " 09:31", periods=150, freq="min").astype(str)
        self.ctx.get_cur_kline.side_effect = self.bars
        self.ctx.get_capital_flow.side_effect = self.flow

    def bars(self, code, *args):
        return 0, pd.DataFrame(dict(code=code, time_key=self.times, open=1, high=1, low=1,
                                    close=1, volume=1, turnover=1))

    def flow(self, code, **kwargs):
        return 0, pd.DataFrame(dict(capital_flow_item_time=self.times, in_flow=1))

    def new(self):
        d = daemon.Daemon(self.cfg)
        d.ctx = self.ctx
        d.trading_day_type = mock.Mock(return_value="MORNING")
        d.load_pool = lambda: setattr(d, "syms", self.pool)
        d.warmup = mock.Mock(side_effect=AssertionError("unexpected live warmup"))
        return d

    @mock.patch("watch.minute_flow.collection.time.sleep")
    def test_interrupted_day_and_failed_backup_resume(self, sleep):
        def interrupted_flow(code, **kwargs):
            if code == self.pool[-1]:
                raise TimeoutError("interrupted flow")
            return self.flow(code)
        self.ctx.get_capital_flow.side_effect = interrupted_flow
        d = self.new()
        with self.assertRaises(TimeoutError):
            d.run()
        self.assertFalse((d.out / "done").exists())

        self.ctx.reset_mock()
        self.ctx.get_capital_flow.side_effect = self.flow
        def interrupted_bars(code, *args):
            if code == self.pool[-1] + "C":
                raise TimeoutError("interrupted options")
            return self.bars(code)
        self.ctx.get_cur_kline.side_effect = interrupted_bars
        with self.assertRaises(TimeoutError):
            self.new().run()
        self.assertEqual([c.args[0] for c in self.ctx.get_capital_flow.call_args_list], self.pool[-1:])
        self.assertEqual([c.args[0] for c in self.ctx.get_cur_kline.call_args_list], [s + "C" for s in self.pool])

        self.ctx.reset_mock()
        self.ctx.get_cur_kline.side_effect = self.bars
        error = subprocess.CalledProcessError(1, "rclone check")
        with mock.patch.object(daemon.subprocess, "run", side_effect=[None, error]) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                self.new().run()
        self.assertEqual([c.args[0][1] for c in run.call_args_list], ["copy", "check"])
        self.assertEqual([c.args[0] for c in self.ctx.get_cur_kline.call_args_list], [self.pool[-1] + "C"])
        self.ctx.get_capital_flow.assert_not_called()
        self.ctx.get_option_chain.assert_not_called()
        self.ctx.get_market_snapshot.assert_not_called()
        self.assertFalse((d.out / "done").exists())
        manifest = json.loads((d.out / "manifest.json").read_text())
        self.assertTrue(all(check["passed"] for check in manifest["integrity"].values()))
        self.assertEqual(manifest["stock_symbols_full"], 4)

        with mock.patch.object(daemon.subprocess, "run") as run:
            fresh = self.new()
            self.assertEqual(fresh.run(), 0)
            self.assertEqual(run.call_count, 2)
            fresh.trading_day_type.assert_not_called()
            self.assertTrue((fresh.out / "done").exists())
            self.assertEqual(self.new().run(), 0)
            self.assertEqual(run.call_count, 2)

    def test_stock_resume_repairs_only_damaged_or_absent_shards(self):
        def interrupt(code, *args):
            if code == self.pool[-1]:
                raise TimeoutError("stock")
            return self.bars(code)
        self.ctx.get_cur_kline.side_effect = interrupt
        d = self.new()
        with self.assertRaises(TimeoutError):
            d.run()
        damaged = d.out / ".parts" / "stock_1m" / (self.pool[0] + ".csv.gz")
        damaged.write_bytes(b"truncated")
        self.ctx.reset_mock()
        self.ctx.get_cur_kline.side_effect = self.bars
        self.ctx.get_capital_flow.side_effect = TimeoutError("flow")
        with self.assertRaises(TimeoutError):
            self.new().run()
        self.assertEqual([c.args[0] for c in self.ctx.get_cur_kline.call_args_list], self.pool)

    def test_configured_alert_once_and_done_suppresses_failure_handler(self):
        d = self.new()
        self.cfg["push"]["enabled"] = True
        with mock.patch("scripts.wxpusher_notify.send_wxpusher") as send:
            d.notify_failure("integrity error")
            d.notify_failure("retry")
            self.assertEqual(send.call_count, 1)
            (d.out / "done").touch()
            (d.out / ".failure-notified").unlink()
            d.notify_failure("late failure unit")
            self.assertEqual(send.call_count, 1)

    @mock.patch("watch.minute_flow.collection.time.sleep")
    def test_short_day_incomplete_duplicate_minutes_fail(self, sleep):
        self.times = [self.day + " 09:31:00"] * 150
        d = self.new()
        with self.assertRaisesRegex(ValueError, "coverage"):
            d.run()
        check = json.loads((d.out / "manifest.json").read_text())["integrity"]["stock_1m"]
        self.assertFalse(check["passed"])
        self.assertEqual(check["coverage"], 0)
        self.assertFalse((d.out / "done").exists())

    def test_atomic_failure_preserves_previous_and_checks_schema_crc(self):
        path = Path(self.tmp.name) / "data.gz"
        write_frame(path, self.bars(self.pool[0])[1])
        before = path.read_bytes()
        with self.assertRaises(InterruptedError):
            with atomic_path(path) as tmp:
                tmp.write_bytes(b"partial")
                raise InterruptedError
        self.assertEqual(path.read_bytes(), before)
        with self.assertRaisesRegex(ValueError, "columns"):
            inspect_csv(path, ["absent"], None, self.day)
        path.write_bytes(before[:-1])
        with self.assertRaises(EOFError):
            inspect_csv(path, BARS, None, self.day)

    def test_holiday_exits_without_collection(self):
        d = self.new()
        d.trading_day_type.return_value = None
        self.assertEqual(d.run(), 0)
        self.assertFalse(d.out.exists())

    @mock.patch("watch.minute_flow.quotes.time.sleep")
    def test_reconnect_replays_active_subscriptions_and_cooldown(self, sleep):
        first, second = mock.Mock(), mock.Mock()
        first.subscribe.return_value = second.subscribe.return_value = (0, None)
        first.get_cur_kline.return_value = -1, "Connect timeout"
        second.get_cur_kline.return_value = 0, "bars"
        second.unsubscribe.return_value = 0, None
        ctx = Quotes(mock.Mock(side_effect=[first, second]), 0)
        ctx.subscribe(self.pool, ["K_1M"], subscribe_push=False)
        self.assertEqual(ctx.get_cur_kline("HK.00001"), (0, "bars"))
        first.close.assert_called_once()
        second.subscribe.assert_called_once_with(self.pool, ["K_1M"], subscribe_push=False)
        ctx.unsubscribe(self.pool, ["K_1M"])
        self.assertGreater(sleep.call_args.args[0], 60)
        self.assertFalse(ctx.active)


class TestOptionWatch(unittest.TestCase):
    def test_futu_option_event_filter_and_format(self):
        from watch.minute_flow.option_watch import filter_futu_option_events, format_option_alert_push
        df = pd.DataFrame([
            {
                "fill_time": "2026-12-03 11:07:00", "owner_code": "HK.00100", "option_code": "HK.MNX261230P100000",
                "option_type": "PUT", "ticker_type": "SELL", "sentiment": "BULLISH",
                "volume": 1200, "turnover": 226000.0, "price": 9.42, "underlying_price": 114.6,
                "strike_price": 100.0, "strike_time": "2026-12-30", "otm": 12.74, "iv": 140.0, "vo_ratio": 5.2, "dte": 27,
            },
            {
                "fill_time": "2026-12-03 11:08:00", "owner_code": "HK.00100", "option_code": "HK.MNX261230P115000",
                "option_type": "PUT", "ticker_type": "SELL", "sentiment": "BULLISH",
                "volume": 1200, "turnover": 500000.0, "price": 15.0, "underlying_price": 114.6,
                "strike_price": 115.0, "strike_time": "2026-12-30", "otm": -0.35, "iv": 140.0, "vo_ratio": 1.0, "dte": 27,
            },
        ])
        cfg = {"enabled": True, "min_otm_pct": 10.0, "max_otm_pct": 45.0, "min_volume": 300, "min_turnover_hkd": 200000}
        ev = filter_futu_option_events(df, day="2026-12-03", pool={"HK.00100"}, cfg=cfg)
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["source"], "futu_option_event")
        s, c = format_option_alert_push(ev[0], name_cn="MINIMAX-W")
        self.assertIn("富途异动接口", s)
        self.assertIn("0 订阅 / 0 历史额度", c)
        self.assertIn("偏卖", c)

    def test_snapshot_otm_block_detector_and_paired(self):
        from watch.minute_flow.option_watch import SnapshotOtmBlockDetector, format_option_alert_push
        cfg = {
            "enabled": True, "prefilter_min_otm_pct": 8.0, "min_otm_pct": 10.0, "max_otm_pct": 45.0,
            "min_volume": 500, "min_turnover_hkd": 200000, "min_volume_only": 1000, "min_rel_jump": 0.25, "cooldown_min": 30,
        }
        det = SnapshotOtmBlockDetector(cfg)
        spots = {"HK.00100": 114.6}
        row0 = {
            "code": "HK.MNX261230P100000", "stock_owner": "HK.00100", "option_type": "PUT",
            "option_strike_price": 100.0, "strike_time": "2026-12-30", "option_contract_multiplier": 20.0,
            "volume": 100, "turnover": 18840.0, "last_price": 9.42, "bid_price": 9.40, "ask_price": 9.80, "option_implied_volatility": 140.0,
        }
        self.assertEqual(det.update(pd.DataFrame([row0]), spots, day="2026-12-03", now_str="2026-12-03 11:05:00", now_ts=1000.0), [])
        row1 = {**row0, "volume": 1300, "turnover": 18840.0 + 226080.0}
        ev1 = det.update(pd.DataFrame([row1]), spots, day="2026-12-03", now_str="2026-12-03 11:07:00", now_ts=1120.0)
        self.assertEqual(len(ev1), 1)
        self.assertEqual(ev1[0]["source"], "snapshot_otm_block")
        self.assertEqual(ev1[0]["side"], "SELL")
        self.assertEqual(ev1[0]["sentiment"], "BULLISH")
        self.assertFalse(ev1[0]["paired"])
        # Second identical-size print 4 minutes later breaks cooldown and flags paired=True
        row2 = {**row0, "volume": 2500, "turnover": 18840.0 + 226080.0 * 2}
        ev2 = det.update(pd.DataFrame([row2]), spots, day="2026-12-03", now_str="2026-12-03 11:11:00", now_ts=1360.0)
        self.assertEqual(len(ev2), 1)
        self.assertTrue(ev2[0]["paired"])
        s, c = format_option_alert_push(ev2[0], name_cn="MINIMAX-W")
        self.assertIn("深虚快照增量", s)
        self.assertIn("成对大宗", s)


if __name__ == "__main__":
    unittest.main()
