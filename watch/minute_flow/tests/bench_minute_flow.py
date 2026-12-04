"""Offline single-run comparison. Pass the directory containing the three captured CSVs."""
import gzip
import hashlib
import json
import resource
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd

from watch.feeds import load_hkex_dqe_live
from watch.minute_flow import daemon
from watch.minute_flow.live_feed import LiveFeedServer, query_live_feed, wire_to_bars
from watch.minute_flow.option_watch import SnapshotOtmBlockDetector
from watch.minute_flow.storage import BARS, inspect_csv, merge_frames, write_frame


def measure(label, fn, *args, **kwargs):
    start = time.perf_counter()
    cpu = time.process_time()
    result = fn(*args, **kwargs)
    ms = 1000 * (time.perf_counter() - start)
    cpu_ms = 1000 * (time.process_time() - cpu)
    print(label, round(ms, 2), round(cpu_ms, 2), resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, flush=True)
    return result


def signature(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def bench(root, out):
    # This fixture is one session. Reject oversized inputs on a small host.
    stock = pd.read_csv(root / "stock_1m.csv.gz", nrows=120001)
    if len(stock) > 120000:
        raise ValueError("expected at most one session of minute bars")
    day = stock.time_key.iat[0][:10]
    spots = stock.groupby("code").close.last().to_dict()
    columns = ["code", "stock_owner", "option_type", "strike_price", "turnover", "volume"]
    options = pd.read_csv(root / "option_snapshot_eod_fullpool.csv.gz", usecols=columns, nrows=40000).dropna()
    chains = pd.concat([options] * (40000 // len(options) + 1), ignore_index=True).iloc[:40000]
    detector = SnapshotOtmBlockDetector({})
    candidates = measure("select", detector.select_candidates, chains, spots)
    snap = chains.iloc[:20000]
    kw = dict(day=day, now_str=day, now_ts=1)
    measure("baseline", detector.update, snap, spots, **kw)
    alerts = measure("update", detector.update, snap, spots, **kw)
    assert not alerts and len(detector.prev) == snap.code.nunique()
    print("options", len(candidates), signature(candidates), signature(detector.prev))

    part, merged = out / "part.gz", out / "merged.gz"
    measure("write", write_frame, part, stock)
    measure("merge", merge_frames, merged, [part])
    rows, counts = measure("inspect", inspect_csv, merged, BARS, None, day)
    assert rows == len(stock)
    with gzip.open(merged) as stream:
        print("stock", rows, merged.stat().st_size, signature(counts), hashlib.file_digest(stream, "sha256").hexdigest())

    cfg = daemon.load_config(daemon.DEFAULT_CONFIG)
    cfg["out_root"] = str(out)
    daily_frame = pd.read_csv(root / "daily_120.csv.gz", nrows=36001)
    if len(daily_frame) > 36000:
        raise ValueError("daily fixture exceeds 300 symbols x 120 bars")
    daily = dict(list(daily_frame.groupby("code")))
    full = dict(list(stock.groupby("code")))
    minutes = {s: frame.iloc[:-1] for s, frame in full.items()}
    clock = datetime.fromisoformat(day + " 16:01")
    with patch.object(daemon, "hk_now", return_value=clock):
        app = daemon.Daemon(cfg, dry_run=True)
        app.syms = [s for s in daily if s not in daemon.INDEXES]
        app.sym_set = set(app.syms)
        app.ctx = Mock()
        app.ctx.subscribe.return_value = (0, None)
        app.ctx.get_stock_basicinfo.return_value = (0, pd.DataFrame(columns=["code", "name"]))

        def get_bars(symbol, num, tf, adjustment):
            data = daily if tf == app.ft.KLType.K_DAY else minutes
            return 0, data[symbol].tail(num).copy() if symbol in data else None

        app.ctx.get_cur_kline.side_effect = get_bars
        with patch.object(daemon, "load_hkex_dqe_live", side_effect=lambda dates: load_hkex_dqe_live(
                dates, allow_network=False)), patch.object(app, "start_live_server"):
            measure("warmup_cpu", app.warmup)
        app.cands = list(dict.fromkeys([*app.cands, *(s for s in app.syms if s in full)]))[:31]
        triggers = []
        app.handle_trigger = triggers.append
        measure("scan", app.scan_once)
        print("first_signals", len(triggers), signature(triggers))
        triggers.clear()
        minutes = full
        measure("scan_next", app.scan_once)
        print("next_signals", len(triggers), signature(triggers))
        measure("scan_repeat", app.scan_once)
        req = {"op": "universe_snapshot"}
        resp = measure("universe", app.handle_live_query, req)
        n = measure("wire", lambda: sum(len(wire_to_bars(rows)) for rows in
                                        json.loads(json.dumps(resp))["bars_1m"].values()))
        sock = out / "live.sock"
        server = LiveFeedServer(sock, app.handle_live_query)
        server.start()
        try:
            payload = measure("uds", query_live_feed, req, sock)
            assert payload["bars_1m"] == resp["bars_1m"]
        finally:
            server.close()
        print("feed", len(app.syms), len(app.cands), n, signature(resp["bars_1m"]))


def bench_traded_options(root):
    snapshot = pd.read_csv(root / "option_snapshot_eod_fullpool.csv.gz", nrows=20000)
    snapshot = snapshot.dropna(subset=["code", "volume", "turnover"]).drop_duplicates("code")
    bars = pd.read_csv(root / "option_1m.csv.gz", usecols=["code", "time_key", "turnover", "volume"], nrows=50000)
    day = bars.time_key.iat[-1][:10]
    morning = bars[bars.time_key.str.startswith(day + " 09:")].groupby("code")[["volume", "turnover"]].sum()
    spots = pd.read_csv(root / "stock_1m.csv.gz", usecols=["code", "close"], nrows=120000).groupby("code").close.last()
    previous = snapshot.copy()
    for column in ("volume", "turnover"):
        previous[column] = previous.code.map(morning[column]).fillna(previous[column])
    detector = SnapshotOtmBlockDetector({})
    kw = dict(day=day, now_str=day + " 16:00:00", now_ts=100)
    detector.update(previous, spots.to_dict(), **kw)
    events = measure("active_update", detector.update, snapshot, spots.to_dict(), **kw)
    print("alerts", len(snapshot), len(events), signature(events))


if __name__ == "__main__":
    source = Path(sys.argv[1])
    if sys.argv[2:] == ["--traded"]:
        bench_traded_options(source)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            bench(source, Path(tmp))
