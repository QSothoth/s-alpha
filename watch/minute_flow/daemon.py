#!/usr/bin/env python3
"""HK minute-flow daemon (read-only): live signal push + EOD minute data collection + Google Drive sync.

One process per HK trading day (started ~09:25 HKT by systemd):
  1. Warm-up after the first settled bar: T-1 daily + HKEX option features for the 166-name option pool
     (K_DAY read in batches, then released), subscribe K_1M for the pool + HSI / HSTECH, and expose
     a local read-only Unix-domain socket so `market_watch --live` can reuse the live data without
     opening duplicate OpenD subscriptions.
  2. Every minute: pull settled 1m bars for prequalified symbols, run the causal full-day scan (same
     kernel as `market_watch`) for blind-tested `approved` registry entries; push new triggers via
     WxPusher (dedup per symbol/day/signal, daily cap).
  3. Background thread: option-chain prefetch in the afternoon.
  4. After the close: dump stock/index 1m, capital-flow 1m, option snapshot and top-N option 1m per
     underlying to <out_root>/<day>/, write a manifest, `rclone copy` to Google Drive.

Never places orders, never touches custody, never uses OpenD history-kline quota.

    python3 -m watch.minute_flow.daemon run [--dry-run] [--config watch/minute_flow/config.json]
    python3 -m watch.minute_flow.daemon replay --day 2026-12-03 --bars-pkl <stock1m.pkl> [--symbols HK.02513]
    python3 -m watch.minute_flow.daemon notify-failure
"""
from __future__ import annotations

import argparse
from collections import deque
import shutil
import fcntl
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Mapping, Sequence

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from studies.signal_lab.sources import build_daily_features_for_symbol, build_hkex_option_features_for_symbol  # noqa: E402
from watch.feeds import (  # noqa: E402
    _now_in, _settled_cutoff, frame_to_bars, get_profile, load_hk_universe_symbols, load_hkex_dqe_live,
)
from watch.market_watch import _bars_to_daily_rows, _has_exact_t1_daily, _index_daily_from_bars, _index_intra_from_bars, _scan_hk_symbol_days  # noqa: E402
from watch.minute_flow.collection import Collection, batches
from watch.minute_flow.option_watch import (
    SnapshotOtmBlockDetector, filter_futu_option_events, format_option_alert_push,
)
from watch.minute_flow.qq_post import QQPoster, option_card, stock_card
from watch.minute_flow.quotes import BudgetedContext, Quotes
from watch.minute_flow.storage import prune_synced_days, append_event_once, append_line, atomic_path, digest, trim_partial_line, write_json
from watch.minute_flow.live_feed import LiveFeedServer, bars_to_wire, default_socket_path  # noqa: E402
from watch.registry import DEFAULT_REGISTRY_PATH, FactorEntry, evaluate_t1_precheck, filter_active_expr_entries, load_registry  # noqa: E402

DEFAULT_CONFIG = Path(__file__).with_name("config.json")
INDEXES = ("HK.800000", "HK.800700")
HK = get_profile("HK")


LOG_FILE: Path | None = None
LOG_LOCK = threading.Lock()


def log(msg: str) -> None:
    line = f"[minute-flow {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    with LOG_LOCK:
        if LOG_FILE is not None and (not LOG_FILE.exists() or LOG_FILE.stat().st_size < 8 * 1024 * 1024):
            append_line(LOG_FILE, line[:4096])


def hk_now() -> datetime:
    return _now_in(HK)


def load_config(path: Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- signals

def build_entries(cfg: Mapping[str, Any], registry_path: Path = DEFAULT_REGISTRY_PATH) -> tuple[list[FactorEntry], dict[str, bool]]:
    sig = cfg["signals"]
    entries: list[FactorEntry] = []
    push: dict[str, bool] = {}
    ar = sig.get("approved_registry", {})
    if ar.get("enabled", True):
        approved, _ = filter_active_expr_entries(load_registry(registry_path), "HK", min_grade=int(ar.get("min_grade", 1)))
        for e in approved:
            entries.append(e)
            push[e.signal_id] = bool(ar.get("push", True))
    return entries, push


def format_push(t: Mapping[str, Any]) -> tuple[str, str]:
    long_ = int(t.get("direction", 0)) > 0
    name = t.get("name_cn") or ""
    px = t.get("trigger_px")
    head = f"🔴📈【港股做多信号】{t['symbol']} {name}" if long_ else f"🟢🚨【港股做空信号】{t['symbol']} {name}"
    summary = f"{head} {px}"
    h = t.get("horizon") or {}
    lines = [
        f"### {head}",
        "",
        f"- **信号**：{t.get('signal_name_cn') or t.get('name') or t['signal_id']}",
        f"- **触发**：{t.get('time', '')[11:16]} @ {px}",
    ]
    if t.get("expected_net_bp") is not None and t.get("hist_win_rate") is not None:
        lines.append(f"- **历史**：每笔约 {float(t['expected_net_bp']) / 100:+.2f}%，胜率 {float(t['hist_win_rate']):.0%}")
    if h.get("note"):
        lines.append(f"- **持有**：{h['note']}")
    return summary[:95], "\n".join(lines)


def commit_locked_state(path, updater):
    path = Path(path)
    with path.with_name(path.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(path.read_text()) if path.exists() else {}
        result = updater(state)
        if result:
            write_json(path, state)
        return result


class Pusher:
    def __init__(self, cfg: Mapping[str, Any], state_path: Path, dry_run: bool):
        self.enabled = bool(cfg["push"].get("enabled", True)) and not dry_run
        self.cap = int(cfg["push"].get("max_per_day", 25))
        self.state_path = state_path
        self.dry_run = dry_run

    def send(self, key: str, day: str, summary: str, content: str, qq=None) -> bool:
        def _upd(st: dict[str, Any]) -> bool:
            sent = st.setdefault("sent", {})
            if key in sent:
                return False
            if sum(1 for v in sent.values() if v == day) >= self.cap:
                return False
            sent[key] = day
            return True
        if not commit_locked_state(self.state_path, _upd):
            return False
        if not self.enabled:
            log(f"[dry-run push] {summary}")
            return True
        if qq is not None:
            qq()  # Queued for the QQ worker, independent of WxPusher delivery.
        try:
            from scripts.wxpusher_notify import send_wxpusher
            send_wxpusher(summary, content)
            return True
        except Exception as exc:  # never crash the scan on a push error
            log(f"push failed: {type(exc).__name__}: {exc}")
            return False


# --------------------------------------------------------------------------- daemon

class Daemon:
    def __init__(self, cfg: Mapping[str, Any], *, dry_run: bool = False, host: str = "127.0.0.1", port: int = 11111):
        import futu as ft
        self.ft = ft
        self.cfg = cfg
        self.dry_run = dry_run
        self.host, self.port = host, port
        self.day = hk_now().strftime("%Y-%m-%d")
        self.out = Path(cfg["out_root"]) / self.day
        self.pusher = Pusher(cfg, self.out / "push_state.json", dry_run)
        opt_cap = int(cfg.get("option_alerts", {}).get("max_push_per_day", 20))
        self.opt_pusher = Pusher({"push": {"enabled": cfg["push"].get("enabled", True), "max_per_day": opt_cap}},
                                 self.out / "opt_push_state.json", dry_run)
        qq_cfg = cfg.get("qq", {})
        self.qq = QQPoster(qq_cfg, self.out / "qq_cards", log) if qq_cfg.get("enabled", False) else None
        self.lock = threading.Lock()
        self.bars: dict[str, Any] = {}          # sym -> futu 1m frame (latest pull)
        self.last_scan = None
        self.bar_revision = 0
        self.latest_bar_time = ""
        self.spots = {}
        self.parsed = {}  # Immutable Bar lists, replaced with each successful scan pull.
        self.d1_bars: dict[str, list[list[Any]]] = {}
        self.syms: list[str] = []
        self.sym_set: set[str] = set()
        self.cands: list[str] = []
        self.names: dict[str, str] = {}
        self.cal_dates: list[str] = []
        self.hsi_d: dict[str, Any] = {}
        self.hst_d: dict[str, Any] = {}
        self.stop = threading.Event()
        self.chains_ready = threading.Event()
        self.eod_started = False
        self.live_ready = False
        self.updated_utc = ""
        self.live_server: LiveFeedServer | None = None
        self.warnings = deque(maxlen=200)
        self.stats: dict[str, Any] = {"triggers": 0, "pushed": 0, "opt_alerts": 0, "opt_pushed": 0}
        self.ctx = self._ctx()

    # ---- helpers
    def _ctx(self, *methods):
        def connect():
            ctx = self.ft.OpenQuoteContext(host=self.host, port=self.port, is_async_connect=True)
            ctx.set_sync_query_connect_timeout(15)
            return BudgetedContext(ctx)
        return Quotes(connect, self.ft.RET_OK, methods or None)

    def trading_day_type(self) -> str | None:
        ctx = self._ctx("request_trading_days")
        try:
            r, days = ctx.request_trading_days(market=self.ft.TradeDateMarket.HK, start=self.day, end=self.day)
        finally:
            ctx.close()
        if r != self.ft.RET_OK:
            raise RuntimeError(f"HK trading calendar unavailable: {days}")
        if not days:
            return None
        return str(days[0].get("trade_date_type", "WHOLE"))

    # ---- warm-up
    def load_pool(self):
        self.syms = load_hk_universe_symbols(Path(self.cfg.get("universe_data_root") or ROOT / "data" / "hk-options-universe-v1"))
        self.sym_set = set(self.syms)
        if len(self.syms) + 2 * len(INDEXES) > 300:
            raise ValueError("stock universe exceeds OpenD subscription budget")
        if len(self.syms) < 50:
            raise RuntimeError(f"universe too small ({len(self.syms)}); check universe_data_root")

    def warmup(self) -> None:
        ft = self.ft
        ctx = self.ctx
        self.entries, self.push_flags = build_entries(self.cfg)
        ctx.subscribe(list(INDEXES), [ft.SubType.K_DAY, ft.SubType.K_1M], subscribe_push=False)
        r_hd, df_hd = ctx.get_cur_kline("HK.800000", 120, ft.KLType.K_DAY, ft.AuType.QFQ)
        r_td, df_td = ctx.get_cur_kline("HK.800700", 120, ft.KLType.K_DAY, ft.AuType.QFQ)
        hd_bars = frame_to_bars(df_hd) if r_hd == ft.RET_OK else []
        td_bars = frame_to_bars(df_td) if r_td == ft.RET_OK else []
        self.d1_bars["HK.800000"] = bars_to_wire(hd_bars)
        self.d1_bars["HK.800700"] = bars_to_wire(td_bars)
        self.hsi_d = _index_daily_from_bars(hd_bars)
        self.hst_d = _index_daily_from_bars(td_bars)
        self.cal_dates = sorted(self.hsi_d.keys())
        if not self.cal_dates or self.cal_dates[-1] != self.day:
            raise RuntimeError(f"index daily calendar does not end on {self.day} (got {self.cal_dates[-1:]})")
        t_sub = list(batches(self.syms, 100))
        for batch in t_sub:
            ctx.subscribe(batch, [ft.SubType.K_DAY], subscribe_push=False)
        raw_dqe, fb_map = load_hkex_dqe_live(self.cal_dates[-17:])
        r_b, df_b = ctx.get_stock_basicinfo(ft.Market.HK, ft.SecurityType.STOCK)
        self.names = dict(zip(df_b["code"], df_b["name"])) if r_b == ft.RET_OK else {}
        self.d1, self.dset, self.opt = {}, {}, {}
        for batch in t_sub:
            for s in batch:
                r, df = ctx.get_cur_kline(s, 120, ft.KLType.K_DAY, ft.AuType.QFQ)
                bars = frame_to_bars(df) if r == ft.RET_OK and df is not None else []
                if not bars:
                    self.warnings.append(f"no_daily:{s}")
                    continue
                self.d1_bars[s] = bars_to_wire(bars)
                self.dset[s] = {b.day for b in bars}
                self.d1[s] = build_daily_features_for_symbol(_bars_to_daily_rows(bars), self.hsi_d, self.hst_d, {}, [self.day])[0]
                opt = build_hkex_option_features_for_symbol(raw_dqe.get(s, {}), fb_map.get(s, {}), self.cal_dates)
                self.opt[s] = {self.day: opt[self.day]} if self.day in opt else {}
        self.cands = []
        for s in self.syms:
            if s not in self.d1:
                continue
            base, avail = {}, set()
            if self.day in self.d1[s] and _has_exact_t1_daily(self.dset[s], self.cal_dates, self.day):
                base.update(self.d1[s][self.day]); avail.add("daily_bars")
            if self.day in self.opt[s]:
                base.update(self.opt[s][self.day]); avail.add("hkex_options")
            if any(evaluate_t1_precheck(e, base, frozenset(avail)) for e in self.entries):
                self.cands.append(s)
        log(f"prequalified today: {len(self.cands)} symbols")
        for batch in t_sub:  # Quotes enforces the OpenD cooldown, including after reconnect.
            ctx.unsubscribe(batch, [ft.SubType.K_DAY])
        for i in range(0, len(self.syms), 100):
            r, err = ctx.subscribe(self.syms[i:i + 100], [ft.SubType.K_1M], subscribe_push=False)
            if r != ft.RET_OK:
                raise RuntimeError(f"K_1M subscribe failed: {err}")
        self.live_ready = True
        self.updated_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.start_live_server()
        log(f"warm-up done: {len(self.syms)} symbols, {len(self.entries)} signal entries, day={self.day}")

    # ---- local read-only live feed (shared with market_watch)
    def start_live_server(self) -> None:
        if self.live_server is not None:
            return
        sock_path = default_socket_path(self.cfg)
        srv = LiveFeedServer(sock_path, self.handle_live_query)
        srv.start()
        self.live_server = srv
        log(f"live feed socket listening: {sock_path}")

    def _pull_1m_live(self, sym: str, num: int = 400) -> list[list[Any]]:
        if not self.stop.is_set() and not self.eod_started and self.ctx is not None:
            r, df = self.ctx.get_cur_kline(sym, num, self.ft.KLType.K_1M, self.ft.AuType.QFQ)
            if r == self.ft.RET_OK and df is not None and len(df):
                if num <= 400:
                    with self.lock:
                        self.spots[sym] = float(df.close.iloc[-1])
                return bars_to_wire(frame_to_bars(df))
        with self.lock:
            cached = self.parsed.get(sym, [])
        return bars_to_wire(cached[-num:])

    def handle_live_query(self, req: dict[str, Any]) -> dict[str, Any]:
        op = str(req.get("op") or "")
        if op == "ping":
            return {
                "ok": True,
                "pid": os.getpid(),
                "day": self.day,
                "ready": self.live_ready,
                "symbols_count": len(self.syms),
                "cands_count": len(self.cands),
                "updated_utc": self.updated_utc,
            }
        if not self.live_ready:
            return {"ok": False, "error": "not_ready"}
        if op == "universe_snapshot":
            days = max(1, int(req.get("days", 1)))
            idx_num = 1000 if days > 1 else 400
            idx_1m = {s: self._pull_1m_live(s, idx_num) for s in INDEXES}
            with self.lock:
                cached = dict(self.parsed)
                updated = self.updated_utc
                d1_copy = dict(self.d1_bars)
            return {
                "ok": True,
                "day": self.day,
                "updated_utc": updated,
                "cal_dates": list(self.cal_dates),
                "symbols": list(self.syms),
                "names": dict(self.names),
                "d1_bars": d1_copy,
                "index_1m": idx_1m,
                "bars_1m": {s: bars_to_wire(cached[s]) for s in self.cands if s in cached},
            }
        if op == "bars":
            symbols = req.get("symbols", [])
            if not isinstance(symbols, list) or len(symbols) > 300:
                return {"ok": False, "error": "invalid_symbols"}
            req_syms = list(dict.fromkeys(str(s) for s in symbols))
            num_1m = max(1, min(1000, int(req.get("num_1m", 400))))
            include_daily = bool(req.get("include_daily", True))
            include_index = bool(req.get("include_index", False))
            bars_1m: dict[str, list[list[Any]]] = {}
            d1_out: dict[str, list[list[Any]]] = {}
            names_out: dict[str, str] = {}
            missing: list[str] = []
            for s in req_syms:
                if s not in self.sym_set and s not in INDEXES:
                    missing.append(s)
                    continue
                bars_1m[s] = self._pull_1m_live(s, num_1m)
                if include_daily and s in self.d1_bars:
                    d1_out[s] = self.d1_bars[s]
                if s in self.names:
                    names_out[s] = self.names[s]
            resp: dict[str, Any] = {
                "ok": True,
                "day": self.day,
                "updated_utc": self.updated_utc,
                "bars_1m": bars_1m,
                "d1_bars": d1_out,
                "names": names_out,
                "missing": missing,
            }
            if include_index:
                resp["cal_dates"] = list(self.cal_dates)
                resp["index_d1"] = {s: self.d1_bars.get(s, []) for s in INDEXES}
                resp["index_1m"] = {s: self._pull_1m_live(s, num_1m) for s in INDEXES}
            return resp
        return {"ok": False, "error": f"unknown_op:{op}"}

    # ---- minute scan
    def parse_pull(self, sym, frame):
        previous = self.bars.get(sym)
        cached = self.parsed.get(sym, [])
        # The last bar may still be forming. Verify every reused row, including corrections.
        if previous is not None and len(cached) == len(previous) and len(previous) > 2:
            for offset in (0, 1):
                count = min(len(frame), len(previous) - offset) - 1
                if count <= 0 or previous.time_key.iat[offset] != frame.time_key.iat[0]:
                    continue
                prefix = previous.iloc[offset:offset + count].reset_index(drop=True)
                if prefix.equals(frame.iloc[:count].reset_index(drop=True)):
                    return cached[offset:offset + count] + frame_to_bars(frame.iloc[count:])
        return frame_to_bars(frame)

    def pull_bars(self, syms: Sequence[str] | None = None) -> None:
        ft = self.ft
        changes = {}
        for s in (*INDEXES, *(self.syms if syms is None else syms)):
            r, df = self.ctx.get_cur_kline(s, 400, ft.KLType.K_1M, ft.AuType.QFQ)
            if r == ft.RET_OK and df is not None and len(df):
                previous = self.bars.get(s)
                if previous is not None and previous.equals(df):
                    continue
                parsed = self.parse_pull(s, df)
                changes[s] = df, parsed
        with self.lock:
            for s, (df, parsed) in changes.items():
                self.bars[s] = df
                self.parsed[s] = parsed
                self.spots[s] = float(df.close.iloc[-1])
                self.latest_bar_time = max(self.latest_bar_time, max((b.time_key for b in parsed), default=""))
            if changes:
                self.bar_revision += 1
            self.updated_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")

    def scan_once(self) -> None:
        cutoff = _settled_cutoff(hk_now(), 1)
        self.pull_bars(self.cands)
        # A new bar, a historical correction or a newly settled minute invalidates this scan.
        signature = (min(cutoff, self.latest_bar_time), self.bar_revision)
        if self.last_scan == signature:
            return
        idx = {s: [b for b in self.parsed[s] if b.time_key <= cutoff] for s in INDEXES if s in self.bars}
        hsi_i = _index_intra_from_bars(idx.get("HK.800000", []))
        hst_i = _index_intra_from_bars(idx.get("HK.800700", []))
        for s in self.cands:
            if s not in self.bars:
                continue
            bars = [b for b in self.parsed[s] if b.time_key <= cutoff]
            trigs, _, _ = _scan_hk_symbol_days(s, [self.day], bars, self.dset[s], self.cal_dates, self.d1[s], self.opt[s],
                                               hsi_i, hst_i, self.entries, name_cn=self.names.get(s, ""), warnings=self.warnings)
            for t in trigs:
                self.handle_trigger(t)
        self.last_scan = signature

    def _qq_job(self, key, title, page):
        return None if self.qq is None else (lambda: self.qq.submit(key, title, page))

    def handle_trigger(self, t: dict[str, Any]) -> None:
        key = f"{t['symbol']}|{t['date']}|{t['signal_id']}"
        if t["date"] != self.day:
            return
        meta = next((e for e in self.entries if e.signal_id == t["signal_id"]), None)
        if meta is not None:
            t.setdefault("gate_status", meta.gate_status)
            t.setdefault("signal_name_cn", getattr(meta, "name_cn", "") or meta.name)
        if not append_event_once(self.out / "signals.jsonl", t, ("symbol", "date", "signal_id")):
            return
        self.stats["triggers"] += 1
        log(f"TRIGGER {t['symbol']} {t.get('name_cn','')} {t['signal_id']} {t.get('time','')[11:16]} @ {t.get('trigger_px')} gate={t.get('gate_status')}")
        if self.push_flags.get(t["signal_id"], False):
            summary, content = format_push(t)
            if self.pusher.send(key, self.day, summary, content, qq=self._qq_job(key, *stock_card(t))):
                self.stats["pushed"] += 1
                log(f"PUSHED {summary}")

    # ---- background: chain prefetch & intraday read-only option monitors (0 sub, 0 history quota)
    def _spot_by_owner(self) -> dict[str, float]:
        with self.lock:
            spots = dict(self.spots)
        for s, rows in self.d1_bars.items():
            if s not in spots and rows:
                spots[s] = float(rows[-1][4])
        return spots

    def handle_option_alert(self, ev: dict[str, Any], *, push_enabled: bool) -> None:
        key = f"{ev['source']}|{self.day}|{ev['option_code']}|{ev['time']}"
        if not append_event_once(self.out / "option_blocks.jsonl", ev, ("source", "day", "option_code", "time")):
            return
        with self.lock:
            self.stats["opt_alerts"] += 1
        name_cn = self.names.get(ev["symbol"], "")
        log(f"OPT_ALERT [{ev['source']}] {ev['symbol']} {name_cn} {ev['option_code']} vol={ev['volume']} turn={ev.get('turnover_hkd')} otm={ev.get('otm_pct')}% side={ev.get('side')} paired={ev.get('paired')}")
        if push_enabled:
            summary, content = format_option_alert_push(ev, name_cn=name_cn)
            if self.opt_pusher.send(key, self.day, summary, content, qq=self._qq_job(key, *option_card(ev, name_cn))):
                with self.lock:
                    self.stats["opt_pushed"] += 1
                log(f"OPT_PUSHED {summary}")

    def option_event_loop(self) -> None:
        cfg = self.cfg.get("option_alerts", {}).get("futu_option_event", {})
        if not cfg.get("enabled", False):
            return
        every = max(30, int(cfg.get("poll_every_sec", 60)))
        push_on = bool(cfg.get("push", True))
        ctx = self._ctx("get_option_event")
        try:
            while not self.stop.is_set():
                t0 = time.monotonic()
                try:
                    r, data = ctx.get_option_event(option_market=self.ft.OptionMarket.HK_SECURITY, count=100)
                    if r == self.ft.RET_OK and isinstance(data, dict):
                        for ev in filter_futu_option_events(data.get("event_list"), day=self.day, pool=self.sym_set, cfg=cfg):
                            self.handle_option_alert(ev, push_enabled=push_on)
                except Exception as exc:
                    log(f"option_event poll error: {exc}")
                self.stop.wait(max(5.0, every - (time.monotonic() - t0)))
        finally:
            ctx.close()

    def snapshot_frames(self, ctx, cands, detector):
        # Delay delta evaluation until all batches share one spot snapshot and timestamp.
        fields = ("code", "volume", "turnover", "stock_owner", "option_type",
                  "option_strike_price", "strike_price", "strike_time",
                  "option_contract_multiplier", "last_price", "bid_price",
                  "ask_price", "option_implied_volatility")
        frames = []
        missing = 0
        error = ""
        for group in batches(cands, 400):
            if self.stop.is_set():
                break
            received = set()
            try:
                ret, df = ctx.get_market_snapshot(group)
                if ret == self.ft.RET_OK and df is not None and {"code", "volume", "turnover"}.issubset(df):
                    frame = df.loc[df.code.isin(group), [k for k in fields if k in df]]
                    received.update(frame.code)
                    frames.append(frame)
            except Exception as exc:
                error = str(exc)[:256]
            for code in set(group) - received:
                detector.prev.pop(code, None)
                missing += 1
            self.stop.wait(0.6)
        if missing:
            log(f"snapshot poll missing {missing} contracts, rebaseline on recovery: {error}")
        return frames

    def snapshot_block_loop(self) -> None:
        cfg = self.cfg.get("option_alerts", {}).get("snapshot_otm_block", {})
        if not cfg.get("enabled", False):
            return
        while not self.stop.is_set() and not self.chains_ready.wait(timeout=1):
            pass
        detector = SnapshotOtmBlockDetector(cfg)
        cols = ["code", "stock_owner", "strike_price", "option_type"]
        parts = []
        for sym in self.syms:
            if self.stop.is_set():
                return
            path = self.collection.parts / self.collection.chain_stage / (sym + ".csv.gz")
            parts.append(pd.read_csv(path, usecols=cols))
        chains = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=cols)
        every = max(60, int(cfg.get("poll_every_sec", 120)))
        push_on = bool(cfg.get("push", True))
        ctx = self._ctx("get_market_snapshot")
        logged = False
        try:
            while not self.stop.is_set():
                t0 = time.monotonic()
                try:
                    # Most owners are not in the 1m scan set, so refresh every spot here; OTM bands move intraday.
                    spots = self.owner_spots(ctx)
                    cands = detector.select_candidates(chains, spots)
                    if not logged:
                        log(f"snapshot_block_loop started: {len(cands)} OTM candidates (0 subscriptions, 0 history quota)")
                        logged = True
                    keep = set(cands)
                    for code in [c for c in detector.prev if c not in keep]:
                        detector.prev.pop(code)  # Re-entering the band must rebaseline, not alert on accumulated volume.
                    frames = self.snapshot_frames(ctx, cands, detector)
                    now = hk_now().strftime("%Y-%m-%d %H:%M:%S")
                    ts = time.monotonic()
                    for frame in frames:
                        if self.stop.is_set():
                            break
                        for ev in detector.update(frame, spots, day=self.day, now_str=now, now_ts=ts):
                            self.handle_option_alert(ev, push_enabled=push_on)
                except Exception as exc:
                    log(f"snapshot_block poll error: {exc}")
                self.stop.wait(max(5.0, every - (time.monotonic() - t0)))
        finally:
            ctx.close()

    def owner_spots(self, ctx) -> dict[str, float]:
        spots = self._spot_by_owner()
        for group in batches(self.syms, 400):
            ret, df = ctx.get_market_snapshot(group)
            if ret != self.ft.RET_OK or df is None or not {"code", "last_price"}.issubset(df):
                continue
            for code, px in zip(df.code, pd.to_numeric(df.last_price, errors="coerce")):
                if px > 0:
                    spots[str(code)] = float(px)
        return spots

    def chain_thread(self):
        ctx = self._ctx("get_option_chain")
        try:
            for _ in self.collection.chain_parts(ctx):
                if self.stop.is_set():
                    break
            if not self.stop.is_set():
                self.chains_ready.set()
        finally:
            ctx.close()

    def eod(self):
        self.eod_started = True
        if self.live_server is not None:
            self.live_server.close()
            self.live_server = None
        for name in ("option_blocks.jsonl", "signals.jsonl"):
            path = self.out / name
            if path.exists():
                with path.open("r+b") as stream:
                    trim_partial_line(stream)
        started = time.monotonic()
        checks = self.collection.integrity
        manifest = {"day": self.day, "integrity": checks, "stats": self.stats}
        try:
            self.collection.collect()
        except Exception as exc:
            for check in checks.values():
                if not check["passed"]:
                    check["error"] = str(exc)
            manifest.update(passed=False, error=str(exc))
            write_json(self.out / "manifest.json", manifest)
            raise
        manifest.update(passed=True, eod_secs=round(time.monotonic() - started),
                        stock_rows=checks["stock_1m"]["rows"],
                        stock_symbols_full=checks["stock_1m"]["expected"] - len(checks["stock_1m"]["below_minimum"]),
                        capflow_rows=checks["capital_flow_1m"]["rows"],
                        capflow_symbols=checks["capital_flow_1m"]["symbols"],
                        option_traded_contracts=checks["option_snapshot"]["rows"],
                        option_1m_contracts=checks["option_1m"]["symbols"],
                        option_1m_rows=checks["option_1m"]["rows"],
                        option_1m_missing=len(checks["option_1m"]["below_minimum"]),
                        warnings=list(self.warnings))
        write_json(self.out / "manifest.json", manifest)
        log("EOD integrity passed")
        global LOG_FILE
        LOG_FILE = None
        with atomic_path(self.out / "sha256sums.txt") as tmp:
            tmp.write_text(self.checksums())

    def backup_files(self):
        names = ["stock_1m", "capital_flow_1m", "option_chains", "option_snapshot", "option_1m"]
        files = [name + ".csv.gz" for name in names] + ["checkpoint.json", "manifest.json"]
        return files + [name for name in ("daemon.log", "signals.jsonl", "option_blocks.jsonl") if (self.out / name).exists()]

    def checksums(self):
        return "".join(f"{digest(self.out / name)}  {name}\n" for name in self.backup_files())

    def sealed(self):
        sums = self.out / "sha256sums.txt"
        try:
            return sums.is_file() and sums.read_text() == self.checksums()
        except FileNotFoundError:
            return False

    def sync(self, verified=False):
        if not verified and not self.sealed():
            raise ValueError("local backup checksum mismatch")
        if self.dry_run:
            return
        dst = f"{self.cfg['gdrive_remote']}/{self.day}"
        files = self.backup_files() + ["sha256sums.txt"]
        for cmd in ("copy", "check"):
            args = ["rclone", cmd, str(self.out), dst, "--files-from", "-", "--retries", "3",
                    "--transfers", "2", "--checkers", "2"]
            args += ["--checksum"] if cmd == "copy" else ["--one-way"]
            subprocess.run(args, input="\n".join(files) + "\n", text=True, check=True, timeout=1800)
        write_json(self.out / "done", {"day": self.day, "sha256sums": digest(self.out / "sha256sums.txt")})
        parts = self.out / ".parts"
        if parts.exists():
            shutil.rmtree(parts)
        keep = int(self.cfg["eod"].get("local_keep_days", 7))
        try:
            removed = prune_synced_days(self.out.parent, self.day, keep)
            if removed:
                log(f"pruned local days already on Drive: {', '.join(removed)}")
        except OSError as exc:
            log(f"local prune failed: {exc}")

    # ---- main
    def run(self) -> int:
        if hk_now().weekday() >= 5 or hk_now().strftime("%H:%M") < "09:25":
            return 0
        self.out.parent.mkdir(parents=True, exist_ok=True)
        with (self.out.parent / ".minute-flow.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
            done = self.out / "done"
            if done.is_file():
                parts = self.out / ".parts"
                record = json.loads(done.read_text())
                if (record.get("day") != self.day or not self.sealed()
                        or record.get("sha256sums") != digest(self.out / "sha256sums.txt")):
                    raise ValueError("invalid backup receipt or damaged sealed files")
                if parts.exists():
                    shutil.rmtree(parts)
                return 0
            return self.run_locked()

    def run_locked(self):
        try:
            return self._run()
        except Exception as exc:
            log(f"FATAL {type(exc).__name__}: {exc}")
            try:
                self.notify_failure(str(exc))
            except Exception as alert_error:
                log(f"failure notification unavailable: {alert_error}")
            raise
        finally:
            global LOG_FILE
            LOG_FILE = None
            self.stop.set()
            if self.live_server is not None:
                try:
                    self.live_server.close()
                except Exception as exc:
                    log(f"live feed close failed: {exc}")
            if self.ctx is not None:
                try:
                    self.ctx.close()
                except Exception as exc:
                    log(f"quote session close failed: {exc}")

    def _run(self) -> int:
        if self.sealed():
            self.sync(verified=True)
            return 0
        checkpoint = self.out / "checkpoint.json"
        state = json.loads(checkpoint.read_text()) if checkpoint.exists() else {}
        kind = state.get("day_type") or self.trading_day_type()
        if kind is None:
            return 0
        state["day_type"] = kind
        write_json(checkpoint, state)
        global LOG_FILE
        LOG_FILE = self.out / "daemon.log"
        half = kind.upper().startswith("MORNING")
        end = "12:00" if half else "16:00"
        self.load_pool()
        self.collection = Collection(self, INDEXES, half)
        if hk_now().strftime("%H:%M") < end:
            self.live_loop(end)
        self.eod()
        self.sync()
        return 0

    def notify_failure(self, reason):
        push = self.cfg["push"]
        if self.dry_run or not push.get("enabled", True) or not push.get("notify_failures", True):
            return
        if (self.out / "done").exists():
            return
        # An unavailable calendar is retried by systemd. Only alert for a confirmed session.
        if not (self.out / "checkpoint.json").exists() and self.trading_day_type() is None:
            return
        self.out.mkdir(parents=True, exist_ok=True)
        marker = self.out / ".failure-notified"
        with (self.out / ".failure.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not marker.exists() and not (self.out / "done").exists():
                from scripts.wxpusher_notify import send_wxpusher
                send_wxpusher(f"🟡⚡【分钟数据采集告警】{self.day}", reason)
                write_json(marker, {"day": self.day})

    def _worker(self, target):
        while not self.stop.is_set():
            try:
                target()
                return
            except Exception as exc:
                log(f"{target.__name__} interrupted: {type(exc).__name__}: {exc}")
                self.stop.wait(30)

    def live_loop(self, end):
        while hk_now().strftime("%H:%M") < self.cfg["live"]["warmup_after"]:
            time.sleep(10)
        self.warmup()
        every = int(self.cfg["live"]["scan_every_sec"])
        chain_th: threading.Thread | None = None
        opt_threads: list[threading.Thread] = []
        try:
            if self.cfg.get("option_alerts", {}).get("enabled", False):
                for fn in (self.option_event_loop, self.snapshot_block_loop):
                    th = threading.Thread(target=self._worker, args=(fn,), daemon=True)
                    th.start()
                    opt_threads.append(th)
            while hk_now().strftime("%H:%M") <= end:
                if chain_th is None and hk_now().strftime("%H:%M") >= self.cfg["eod"]["chain_prefetch_after"]:
                    worker = threading.Thread(target=self._worker, args=(self.chain_thread,), daemon=True)
                    worker.start()
                    chain_th = worker
                if hk_now().minute % 30 == 0:
                    import resource
                    log(f"heartbeat stats={self.stats} rss_peak_mb={resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024} warnings={len(self.warnings)}")
                try:
                    self.scan_once()
                except Exception as exc:
                    self.warnings.append(f"scan_err:{type(exc).__name__}:{exc}")
                    log(f"scan error: {exc}")
                nxt = (hk_now() + timedelta(seconds=every)).replace(second=5, microsecond=0)
                time.sleep(max(1.0, (nxt - hk_now()).total_seconds()))
        finally:
            self.stop.set()
            if chain_th is not None:
                chain_th.join()
            for th in opt_threads:
                th.join()


# --------------------------------------------------------------------------- replay (offline check)

def replay(day: str, bars_pkl: Path, symbols: Sequence[str], cfg: Mapping[str, Any], host: str, port: int) -> list[dict[str, Any]]:
    """Re-run the live scan kernel on saved 1m bars (T-1 features from OpenD K_DAY + HKEX cache). No push."""
    import futu as ft
    entries, _ = build_entries(cfg)
    saved = pd.read_pickle(bars_pkl)
    if not symbols:
        symbols = sorted(saved)
    ctx = BudgetedContext(ft.OpenQuoteContext(host=host, port=port))
    try:
        subs = list(dict.fromkeys([*INDEXES, *symbols]))
        for group in batches(subs, 100):
            ctx.subscribe(group, [ft.SubType.K_DAY], subscribe_push=False)
        _, df_hd = ctx.get_cur_kline("HK.800000", 120, ft.KLType.K_DAY, ft.AuType.QFQ)
        _, df_td = ctx.get_cur_kline("HK.800700", 120, ft.KLType.K_DAY, ft.AuType.QFQ)
        hsi_d, hst_d = _index_daily_from_bars(frame_to_bars(df_hd)), _index_daily_from_bars(frame_to_bars(df_td))
        cal = sorted(hsi_d.keys())
        raw_dqe, fb_map = load_hkex_dqe_live(cal[-17:])
        out = []
        for s in symbols:
            _, df = ctx.get_cur_kline(s, 120, ft.KLType.K_DAY, ft.AuType.QFQ)
            bars_d = frame_to_bars(df)
            d1 = build_daily_features_for_symbol(_bars_to_daily_rows(bars_d), hsi_d, hst_d, {}, [day])[0]
            opt = build_hkex_option_features_for_symbol(raw_dqe.get(s, {}), fb_map.get(s, {}), cal)
            b1 = frame_to_bars(saved[s])
            trigs, _, preq = _scan_hk_symbol_days(s, [day], b1, {b.day for b in bars_d}, cal, d1, opt, {}, {}, entries)
            out.append({"symbol": s, "prequalified": preq, "triggers": [{k: t.get(k) for k in ("signal_id", "time", "trigger_px", "gate_status")} for t in trigs]})
        return out
    finally:
        ctx.close()


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_run = sub.add_parser("run")
    p_run.add_argument("--dry-run", action="store_true", help="no WxPusher, no rclone")
    p_rep = sub.add_parser("replay")
    p_rep.add_argument("--day", required=True)
    p_rep.add_argument("--bars-pkl", required=True)
    p_rep.add_argument("--symbols", default="")
    sub.add_parser("notify-failure")
    for p in (p_run, p_rep):
        p.add_argument("--config", default=str(DEFAULT_CONFIG))
        p.add_argument("--host", default="127.0.0.1")
        p.add_argument("--port", type=int, default=11111)
    a = ap.parse_args(argv)
    if a.cmd == "notify-failure":
        d = Daemon(load_config(DEFAULT_CONFIG))
        if hk_now().weekday() < 5 and not (d.out / "done").exists():
            d.notify_failure("minute-flow.service 异常退出，请查看 journalctl -u minute-flow.service")
        return 0
    cfg = load_config(Path(a.config))
    if a.cmd == "replay":
        syms = [s for s in a.symbols.split(",") if s]
        print(json.dumps(replay(a.day, Path(a.bars_pkl), syms, cfg, a.host, a.port), ensure_ascii=False, indent=1))
        return 0
    return Daemon(cfg, dry_run=a.dry_run, host=a.host, port=a.port).run()


if __name__ == "__main__":
    import os
    import traceback
    try:
        code = main()
    except SystemExit as exc:
        code = int(exc.code or 0)
    except BaseException:
        traceback.print_exc()
        code = 1
    sys.stdout.flush(); sys.stderr.flush()
    os._exit(code)  # futu contexts keep non-daemon threads alive; never hang systemd
