import json
import os
import shutil
import socket
import subprocess
import threading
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
        self.assertTrue((d.out / ".parts").is_dir())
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

    @mock.patch("watch.minute_flow.collection.time.sleep")
    @unittest.skipUnless(shutil.which("rclone"), "rclone not installed")
    def test_alert_outside_traded_snapshot_real_backup(self, sleep):
        d = self.new()
        d.out.mkdir(parents=True)
        (d.out / "option_blocks.jsonl").write_text('{"option_code":"HK.EXTRA"}\n')
        self.ctx.get_cur_kline.side_effect = lambda c, *args: (
            (0, pd.DataFrame()) if c == "HK.EXTRA" else self.bars(c))
        d.run()
        check = json.loads((d.out / "manifest.json").read_text())["integrity"]["option_1m"]
        self.assertEqual((check["expected"], check["coverage"]), (2, 1))
        self.assertEqual(check["optional_missing"], ["HK.EXTRA"])
        self.assertIn("HK.EXTRA", [c.args[0] for c in self.ctx.get_cur_kline.call_args_list])
        self.assertFalse((d.out / ".parts").exists())
        remote = Path(self.cfg["gdrive_remote"]) / self.day
        for name in d.backup_files() + ["sha256sums.txt"]:
            self.assertEqual((remote / name).read_bytes(), (d.out / name).read_bytes())
        # A crash between the durable receipt and shard cleanup is recoverable.
        (d.out / ".parts").mkdir()
        self.new().run()
        self.assertFalse((d.out / ".parts").exists())

    @mock.patch("watch.minute_flow.collection.time.sleep")
    @unittest.skipUnless(shutil.which("rclone"), "rclone not installed")
    def test_top_n_zero_pulls_every_traded_contract(self, sleep):
        self.cfg["eod"]["option_top_n"] = 0
        self.ctx.get_option_chain.side_effect = lambda code, **kw: (0, pd.DataFrame([
            dict(code=code + s, strike_price=101, option_type="CALL", strike_time="2026-12-30")
            for s in ("C", "D", "E")]))
        d = self.new()
        d.run()
        pulled = {c.args[0] for c in self.ctx.get_cur_kline.call_args_list}
        expected = {s + x for s in self.pool for x in ("C", "D", "E")}
        self.assertTrue(expected <= pulled)
        check = json.loads((d.out / "manifest.json").read_text())["integrity"]["option_1m"]
        self.assertEqual(check["expected"], 6)

    def test_frame_revision_and_uds_short_request(self):
        d = self.new()
        sym = self.pool[0]
        original = self.bars(sym)[1]
        d.bars[sym] = original
        d.parsed[sym] = daemon.frame_to_bars(original)
        for frame in (original.iloc[1:], original.assign(close=2), original.iloc[:-1],
                      pd.concat([original, original.iloc[-1:]])):
            self.assertEqual(d.parse_pull(sym, frame), daemon.frame_to_bars(frame))
        self.ctx.get_cur_kline.side_effect = lambda *args: (0, original.tail(1))
        self.assertEqual(len(d._pull_1m_live(sym, 1)), 1)
        self.assertEqual(len(d.parsed[sym]), len(original))

    def test_quota_includes_other_connections_and_repeated_pairs(self):
        from watch.minute_flow.quotes import BudgetedContext, SubscriptionLimit
        api = BudgetedContext(self.ctx)
        self.ctx.query_subscription.return_value = (0, {"total_used": 299, "remain": 10,
                                                         "sub_list": {"K_1M": self.pool[:1]}})
        api.subscribe(self.pool, ["K_1M"])
        with self.assertRaises(SubscriptionLimit):
            api.subscribe(self.pool, ["K_DAY"])
        self.assertEqual(self.ctx.subscribe.call_count, 1)
        self.ctx.query_subscription.return_value = (-1, "disconnected")
        with self.assertRaises(RuntimeError):
            api.subscribe(self.pool, ["K_1M"])
        quotes = Quotes(mock.Mock(), 0)
        quotes.close()
        with self.assertRaisesRegex(RuntimeError, "closed"):
            quotes.get_cur_kline(self.pool[0])
        quotes.factory.assert_not_called()

    def test_torn_log_record_and_wire_bounds(self):
        from watch.minute_flow.storage import append_line
        from watch.minute_flow.live_feed import _recv_json_line
        path = Path(self.tmp.name) / "log"
        path.write_bytes(b"complete\n" + b"x" * 8193)
        append_line(path, "next")
        self.assertEqual(path.read_bytes(), b"complete\nnext\n")
        a, b = socket.socketpair()
        with a, b:
            a.sendall(b"12345\n")
            with self.assertRaisesRegex(ValueError, "too large"):
                _recv_json_line(b, max_bytes=4)

    def test_socket_shutdown_drains_and_limits_requests(self):
        from watch.minute_flow.live_feed import query_live_feed
        barrier = threading.Barrier(3, timeout=5)
        release = threading.Event()
        def handler(req):
            barrier.wait()
            release.wait(5)
            return {"ok": True}
        path = Path(self.tmp.name) / "live.sock"
        server = LiveFeedServer(path, handler)
        server.start()
        clients = [threading.Thread(target=query_live_feed, args=({}, path)) for _ in range(2)]
        for thread in clients:
            thread.start()
        try:
            barrier.wait()
            with self.assertRaises(RuntimeError):
                query_live_feed({}, path, timeout=0.15, require_response=True)
            closer = threading.Thread(target=server.close)
            closer.start()
            closer.join(0.05)
            self.assertTrue(closer.is_alive())
        finally:
            release.set()
            for thread in clients:
                thread.join(5)
            if not server._stop.is_set():
                server.close()
        closer.join(5)
        self.assertFalse(closer.is_alive())
        self.assertFalse(path.exists())

    def test_quota_cooldown_releases_lock_and_close_wakes_waiter(self):
        ctx = Quotes(lambda: self.ctx, 0)
        ctx.subscribe(self.pool, ["K_1M"])
        waiting = threading.Event()
        wait = ctx.condition.wait
        def observe_wait(timeout):
            waiting.set()
            return wait(timeout)
        ctx.condition.wait = observe_wait
        errors = []
        def unsubscribe():
            try:
                ctx.unsubscribe(self.pool, ["K_1M"])
            except RuntimeError as exc:
                errors.append(str(exc))
        worker = threading.Thread(target=unsubscribe)
        worker.start()
        self.assertTrue(waiting.wait(2))
        ctx.get_cur_kline(self.pool[0])
        ctx.close()
        worker.join(2)
        self.assertEqual(errors, ["quote session closed"])
        self.ctx.unsubscribe.assert_not_called()

    def test_monitor_capabilities_and_recovery(self):
        d = self.new()
        for method in ("get_option_event", "get_market_snapshot"):
            quote = d._ctx(method)
            self.assertTrue(callable(getattr(quote, method)))
            self.assertFalse(hasattr(quote, "subscribe"))
            self.assertFalse(hasattr(quote, "request_history_kline"))
        retry = mock.Mock(__name__="snapshot", side_effect=[TimeoutError(), None])
        with mock.patch.object(d.stop, "wait"):
            d._worker(retry)
        self.assertEqual(retry.call_count, 2)

    def test_snapshot_batch_failure_does_not_starve_later_contracts(self):
        from watch.minute_flow.option_watch import SnapshotOtmBlockDetector
        d = self.new()
        codes = [f"OPT{i}" for i in range(401)]
        detector = SnapshotOtmBlockDetector({})
        detector.prev = dict.fromkeys(codes, (100, 200))
        df = pd.DataFrame([dict(code=codes[-1], volume=101, turnover=201)])
        self.ctx.get_market_snapshot.side_effect = [TimeoutError("disconnected"), (0, df)]
        with mock.patch.object(d.stop, "wait"):
            frames = d.snapshot_frames(self.ctx, codes, detector)
        self.assertEqual(list(detector.prev), codes[-1:])
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0].code.tolist(), codes[-1:])

    def test_live_workers_finish_before_eod(self):
        from datetime import datetime
        d = self.new()
        d.warmup = mock.Mock()
        closed = datetime(2026, 12, 3, 16, 1)
        jobs = ("option_event_loop", "snapshot_block_loop", "chain_thread")
        started = threading.Barrier(len(jobs) + 1, timeout=3)
        finished = []
        def work(name):
            started.wait()
            d.stop.wait(3)
            finished.append(name)
        for name in jobs:
            setattr(d, name, lambda name=name: work(name))
        def scan():
            started.wait()
            daemon.hk_now.return_value = closed
        d.scan_once = scan
        with mock.patch.object(daemon, "hk_now", return_value=closed.replace(hour=15)), \
             mock.patch.object(daemon.time, "sleep"):
            d.live_loop("16:00")
        self.assertCountEqual(finished, jobs)

    def test_journal_crash_before_index_commit_and_concurrent_duplicates(self):
        from concurrent.futures import ThreadPoolExecutor
        from watch.minute_flow.storage import append_event_once
        path = Path(self.tmp.name) / "events.jsonl"
        path.write_bytes(b'{"id":1}\n{"id":')
        self.assertFalse(append_event_once(path, {"id": 1}, ["id"]))
        with ThreadPoolExecutor(2) as executor:
            results = list(executor.map(lambda _: append_event_once(path, {"id": 2}, ["id"]), range(4)))
        self.assertEqual(results.count(True), 1)
        self.assertEqual([json.loads(line)["id"] for line in path.read_text().splitlines()], [1, 2])

    def test_optional_rows_cannot_mask_required_gap_or_replace_good_file(self):
        from watch.minute_flow.collection import Collection
        d = self.new()
        d.out.mkdir(parents=True)
        d.syms = self.pool
        col = Collection(d, (), True)
        part = d.out / "extra.gz"
        write_frame(part, self.bars("extra")[1])
        path = d.out / "option_1m.csv.gz"
        write_frame(path, self.bars("required")[1])
        before = path.read_bytes()
        with self.assertRaisesRegex(ValueError, "coverage"):
            col.stage("option_1m", BARS, {"required"}, lambda: [part], optional={"extra"})
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(col.integrity["option_1m"]["below_minimum"], ["required"])

    def test_disk_reserve_preserves_artifact(self):
        path = Path(self.tmp.name) / "saved.gz"
        path.write_bytes(b"old")
        with mock.patch("watch.minute_flow.storage.shutil.disk_usage", return_value=mock.Mock(free=1024)):
            with self.assertRaises(OSError):
                write_frame(path, self.bars("x")[1])
        self.assertEqual(path.read_bytes(), b"old")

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

    @mock.patch("watch.minute_flow.quotes.time.monotonic")
    def test_reconnect_replays_active_subscriptions_and_cooldown(self, clock):
        first, second = mock.Mock(), mock.Mock()
        first.subscribe.return_value = second.subscribe.return_value = (0, None)
        first.get_cur_kline.return_value = -1, "Connect timeout"
        second.get_cur_kline.return_value = 0, "bars"
        second.unsubscribe.return_value = 0, None
        ctx = Quotes(mock.Mock(side_effect=[first, second]), 0)
        clock.return_value = 1000
        def advance(seconds):
            clock.return_value += seconds
        ctx.condition.wait = mock.Mock(side_effect=advance)
        ctx.subscribe(self.pool, ["K_1M"], subscribe_push=False)
        self.assertEqual(ctx.get_cur_kline("HK.00001"), (0, "bars"))
        first.close.assert_called_once()
        second.subscribe.assert_called_once_with(self.pool, ["K_1M"], subscribe_push=False)
        ctx.unsubscribe(self.pool, ["K_1M"])
        self.assertGreater(ctx.condition.wait.call_args.args[0], 60)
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
        df["order_type_list"] = [["BLOCK", "SWEEP"], []]
        df["concept_plate_list"] = [["A", "B"], []]
        df["industry_plate_list"] = [pd.array([1, 2]).to_numpy(), None]
        df.loc[0, "vo_ratio"] = float("nan")
        cfg = {"enabled": True, "min_otm_pct": 10.0, "max_otm_pct": 45.0, "min_volume": 300, "min_turnover_hkd": 200000}
        ev = filter_futu_option_events(df, day="2026-12-03", pool={"HK.00100"}, cfg=cfg)
        self.assertEqual(len(ev), 1)
        self.assertIsNone(ev[0]["vo_ratio"])
        self.assertEqual(ev[0]["source"], "futu_option_event")
        s, c = format_option_alert_push(ev[0], name_cn="MINIMAX-W")
        self.assertIn("富途异动接口", c)
        self.assertNotIn("下单许可", c)
        self.assertIn("偏卖", c)

    def test_missing_snapshot_baseline_and_bad_event_rows(self):
        from watch.minute_flow.option_watch import SnapshotOtmBlockDetector, filter_futu_option_events
        det = SnapshotOtmBlockDetector({})
        spot = {"S": 100}
        base = dict(stock_owner="S", option_type="PUT", strike_price=85, volume=2000, turnover=300000)
        frame = pd.DataFrame([dict(base, code="A", strike_price=99), dict(base, code="A"),
                              dict(base, code="B"), dict(base, code=None)])
        self.assertEqual(det.select_candidates(frame, spot), ["A", "B"])
        kw = dict(day="D", now_ts=1, now_str="D")
        self.assertEqual(det.update(frame.iloc[:1], spot, **kw), [])
        self.assertEqual(det.update(frame.iloc[2:], spot, **kw), [])
        self.assertEqual(det.update(frame.assign(volume=float("nan")), spot, **kw), [])
        self.assertEqual(det.prev["A"], (2000, 300000))
        ev = dict(option_code="A", fill_time="D", owner_code="S", volume=500,
                  turnover=300000, otm=15, dte=None)
        out = filter_futu_option_events(pd.DataFrame([dict(ev, volume="bad"), ev]),
                                        day="D", pool={"S"}, cfg={})
        self.assertEqual([row["option_code"] for row in out], ["A"])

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
        self.assertIn("深虚快照增量", c)
        self.assertIn("成对大宗", s)

    def test_qq_cards_and_publish_payload(self):
        from watch.minute_flow import qq_post
        t = {"symbol": "HK.00100", "name_cn": "MINIMAX-W", "signal_id": "x", "signal_name_cn": "冲高衰竭",
             "time": "2026-12-04 09:55:00", "trigger_px": 190.7, "direction": -1,
             "expected_net_bp": 106.29, "hist_win_rate": 0.6555, "horizon": {"note": "至收盘"}}
        title, page = qq_post.stock_card(t)
        self.assertIn("做空", title)
        self.assertIn("+1.06%", page)
        self.assertIn("66%", page)
        ev = {"source": "futu_option_event", "source_label_cn": "富途异动接口", "symbol": "HK.00100",
              "time": "2026-12-04 09:36:00", "option_type": "CALL", "strike_price": 200.0, "strike_time": "2026-12-30",
              "otm_pct": 14.81, "volume": 1000, "turnover_hkd": 340000.0, "price": 17.0, "iv": 116.77,
              "spot_px": 174.2, "side": "BUY", "sentiment": "BULLISH", "vo_ratio": None, "paired": False}
        title, page = qq_post.option_card(ev, "MINIMAX-W")
        self.assertIn("看多", title)
        self.assertIn("34 万港元", page)
        self.assertIn("12-30 到期", page)
        calls = []

        def run(cmd, **kw):
            calls.append(json.loads(kw["input"]))
            return mock.Mock(returncode=0, stdout=b'{"success": true, "data": {"feed_id": "B_1"}}')
        self.assertEqual(qq_post.publish(title, Path("/tmp/x.png"), (1000, 762), {}, run=run), "B_1")
        self.assertEqual(calls[0]["markdown_content"], "[(0,0)](@img)")
        self.assertEqual(calls[0]["file_paths"][0]["height"], 762)

    def test_pusher_queues_qq_once_per_key(self):
        cfg = {"push": {"enabled": True, "max_per_day": 5}}
        queued = []
        with tempfile.TemporaryDirectory() as d, mock.patch("scripts.wxpusher_notify.send_wxpusher") as wx:
            pu = Pusher(cfg, Path(d) / "s.json", dry_run=False)
            self.assertTrue(pu.send("a", "D", "s", "c", qq=lambda: queued.append("a")))
            self.assertFalse(pu.send("a", "D", "s", "c", qq=lambda: queued.append("a")))
            wx.side_effect = RuntimeError("down")
            self.assertFalse(pu.send("b", "D", "s", "c", qq=lambda: queued.append("b")))
        self.assertEqual(queued, ["a", "b"])

    def test_prune_only_old_verified_days(self):
        from watch.minute_flow.storage import prune_synced_days
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for day, receipt in (("2026-11-20", "2026-11-20"), ("2026-11-21", None), ("2026-11-22", "2026-11-21"),
                                 ("2026-11-30", "2026-11-30")):
                (root / day).mkdir()
                if receipt:
                    (root / day / "done").write_text(json.dumps({"day": receipt}))
            (root / "notes").mkdir()
            self.assertEqual(prune_synced_days(root, "2026-12-04", 7), ["2026-11-20"])
            self.assertEqual(sorted(x.name for x in root.iterdir()), ["2026-11-21", "2026-11-22", "2026-11-30", "notes"])

    def test_snapshot_volume_without_turnover_is_skipped(self):
        from watch.minute_flow.option_watch import SnapshotOtmBlockDetector
        det = SnapshotOtmBlockDetector({"enabled": True, "min_volume_only": 1000, "cooldown_min": 30})
        spots = {"HK.03308": 571.5}
        row0 = {
            "code": "HK.ZJI261211P500000", "stock_owner": "HK.03308", "option_type": "PUT",
            "option_strike_price": 500.0, "option_contract_multiplier": 50.0,
            "volume": 4, "turnover": 1500.0, "last_price": 5.15, "bid_price": 7.09, "ask_price": 7.98,
        }
        det.update(pd.DataFrame([row0]), spots, day="2026-12-04", now_str="2026-12-04 10:41:41", now_ts=0.0)
        row1 = {**row0, "volume": 1051}
        self.assertEqual(det.update(pd.DataFrame([row1]), spots, day="2026-12-04", now_str="2026-12-04 10:43:41", now_ts=120.0), [])


class DropStaleTradesTest(unittest.TestCase):
    def test_drops_isolated_stale_row_and_fails_when_mostly_stale(self):
        from watch.minute_flow.collection import drop_stale_trades
        day = "2026-12-04"
        rows = [dict(code=f"HK.X{i}", update_time=f"{day} 10:00:00", volume=5) for i in range(9)]
        rows.append(dict(code="HK.GAH261204C14000", update_time="2026-12-02 09:30:00", volume=1))
        kept = drop_stale_trades(pd.DataFrame(rows), day)
        self.assertEqual(len(kept), 9)
        self.assertNotIn("HK.GAH261204C14000", set(kept.code))
        stale = pd.DataFrame([dict(code=f"HK.Y{i}", update_time="2026-12-03 15:59:00", volume=5) for i in range(5)])
        with self.assertRaises(ValueError):
            drop_stale_trades(stale, day)


if __name__ == "__main__":
    unittest.main()

