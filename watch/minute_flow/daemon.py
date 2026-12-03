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
from watch.minute_flow.quotes import Quotes
from watch.minute_flow.storage import append_line, atomic_path, digest, write_json
from watch.minute_flow.live_feed import LiveFeedServer, bars_to_wire, default_socket_path  # noqa: E402
from watch.registry import DEFAULT_REGISTRY_PATH, GATE_LABELS_CN, FactorEntry, evaluate_t1_precheck, filter_active_expr_entries, load_registry  # noqa: E402

DEFAULT_CONFIG = Path(__file__).with_name("config.json")
INDEXES = ("HK.800000", "HK.800700")
HK = get_profile("HK")


LOG_FILE: Path | None = None
LOG_LOCK = threading.Lock()


def log(msg: str) -> None:
    line = f"[minute-flow {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    with LOG_LOCK:
        if LOG_FILE is not None:
            append_line(LOG_FILE, line)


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
        f"- **信号**：{t.get('signal_name_cn') or t.get('name') or t['signal_id']}（`{t['signal_id']}`）",
        f"- **门禁**：{GATE_LABELS_CN.get(t.get('gate_status', ''), t.get('gate_status', ''))}，{t.get('grade', '')} 级",
        f"- **触发**：{t.get('time', '')[11:16]} @ {px}（方向 {'多' if long_ else '空'}）",
        f"- **历史**：每笔约 {t.get('expected_net_bp')}bp，胜率 {t.get('hist_win_rate')}",
        f"- **持有**：{h.get('note', '')}",
        "- **风控**：只是提醒，不是下单许可；先过 trading-rules 五条铁律。",
    ]
    return summary[:95], "\n".join(lines)


def commit_locked_state(path, updater):
    path = Path(path)
    with path.with_name(path.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(path.read_text()) if path.exists() else {}
        result = updater(state)
        write_json(path, state)
        return result


class Pusher:
    def __init__(self, cfg: Mapping[str, Any], state_path: Path, dry_run: bool):
        self.enabled = bool(cfg["push"].get("enabled", True)) and not dry_run
        self.cap = int(cfg["push"].get("max_per_day", 25))
        self.state_path = state_path
        self.dry_run = dry_run

    def send(self, key: str, day: str, summary: str, content: str) -> bool:
        def _upd(st: dict[str, Any]) -> bool:
            sent = st.setdefault("sent", {})
            if key in sent:
                return False
            if sum(1 for v in sent.values() if v == day) >= self.cap:
                st.setdefault("capped", []).append(key)
                return False
            sent[key] = day
            return True
        if not commit_locked_state(self.state_path, _upd):
            return False
        if not self.enabled:
            log(f"[dry-run push] {summary}")
            return True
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
        self.lock = threading.Lock()
        self.ctx_lock = threading.Lock()
        self.bars: dict[str, Any] = {}          # sym -> futu 1m frame (latest pull)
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
        self.warnings: list[str] = []
        self.stats: dict[str, Any] = {"triggers": 0, "pushed": 0, "opt_alerts": 0, "opt_pushed": 0}
        self.ctx = self._ctx()

    # ---- helpers
    def _ctx(self):
        def connect():
            ctx = self.ft.OpenQuoteContext(host=self.host, port=self.port, is_async_connect=True)
            ctx.set_sync_query_connect_timeout(15)
            return ctx
        return Quotes(connect, self.ft.RET_OK)

    def _append_jsonl(self, name: str, rec: Mapping[str, Any]) -> None:
        with self.lock:
            append_line(self.out / name, json.dumps(rec, ensure_ascii=False, default=str))

    def trading_day_type(self) -> str | None:
        ctx = self._ctx()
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
        raw_dqe, fb_map = load_hkex_dqe_live(self.cal_dates[-17:])
        r_b, df_b = ctx.get_stock_basicinfo(ft.Market.HK, ft.SecurityType.STOCK)
        self.names = dict(zip(df_b["code"], df_b["name"])) if r_b == ft.RET_OK else {}
        self.d1, self.dset, self.opt = {}, {}, {}
        t_sub = []
        for i in range(0, len(self.syms), 100):
            batch = self.syms[i:i + 100]
            ctx.subscribe(batch, [ft.SubType.K_DAY], subscribe_push=False)
            t_sub.append(batch)
            for s in batch:
                r, df = ctx.get_cur_kline(s, 120, ft.KLType.K_DAY, ft.AuType.QFQ)
                bars = frame_to_bars(df) if r == ft.RET_OK and df is not None else []
                if not bars:
                    self.warnings.append(f"no_daily:{s}")
                    continue
                self.d1_bars[s] = bars_to_wire(bars)
                self.dset[s] = {b.day for b in bars}
                self.d1[s] = build_daily_features_for_symbol(_bars_to_daily_rows(bars), self.hsi_d, self.hst_d, {}, [self.day])[0]
                self.opt[s] = build_hkex_option_features_for_symbol(raw_dqe.get(s, {}), fb_map.get(s, {}), self.cal_dates)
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
        if not self.eod_started and self.ctx is not None:
            with self.ctx_lock:
                r, df = self.ctx.get_cur_kline(sym, num, self.ft.KLType.K_1M, self.ft.AuType.QFQ)
            if r == self.ft.RET_OK and df is not None and len(df):
                if num <= 400:
                    with self.lock:
                        self.bars[sym] = df
                return bars_to_wire(frame_to_bars(df))
        with self.lock:
            cached = self.bars.get(sym)
        return bars_to_wire(frame_to_bars(cached)) if cached is not None else []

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
                bars_1m = {s: bars_to_wire(frame_to_bars(self.bars[s])) for s in self.cands if s in self.bars}
                d1_copy = dict(self.d1_bars)
            return {
                "ok": True,
                "day": self.day,
                "updated_utc": self.updated_utc,
                "cal_dates": list(self.cal_dates),
                "symbols": list(self.syms),
                "names": dict(self.names),
                "d1_bars": d1_copy,
                "index_1m": idx_1m,
                "bars_1m": bars_1m,
            }
        if op == "bars":
            req_syms = [str(s) for s in req.get("symbols", [])]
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
    def pull_bars(self, syms: Sequence[str] | None = None) -> None:
        ft = self.ft
        for s in (*INDEXES, *(self.syms if syms is None else syms)):
            with self.ctx_lock:
                r, df = self.ctx.get_cur_kline(s, 400, ft.KLType.K_1M, ft.AuType.QFQ)
            if r == ft.RET_OK and df is not None and len(df):
                with self.lock:
                    self.bars[s] = df
        self.updated_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")

    def scan_once(self) -> None:
        cutoff = _settled_cutoff(hk_now(), 1)
        self.pull_bars(self.cands)
        idx = {s: [b for b in frame_to_bars(self.bars[s]) if b.time_key <= cutoff] for s in INDEXES if s in self.bars}
        hsi_i = _index_intra_from_bars(idx.get("HK.800000", []))
        hst_i = _index_intra_from_bars(idx.get("HK.800700", []))
        for s in self.cands:
            if s not in self.bars:
                continue
            bars = [b for b in frame_to_bars(self.bars[s]) if b.time_key <= cutoff]
            trigs, _, _ = _scan_hk_symbol_days(s, [self.day], bars, self.dset[s], self.cal_dates, self.d1[s], self.opt[s],
                                               hsi_i, hst_i, self.entries, name_cn=self.names.get(s, ""), warnings=self.warnings)
            for t in trigs:
                self.handle_trigger(t)

    def handle_trigger(self, t: dict[str, Any]) -> None:
        key = f"{t['symbol']}|{t['date']}|{t['signal_id']}"
        if t["date"] != self.day:
            return
        meta = next((e for e in self.entries if e.signal_id == t["signal_id"]), None)
        if meta is not None:
            t.setdefault("gate_status", meta.gate_status)
            t.setdefault("signal_name_cn", getattr(meta, "name_cn", "") or meta.name)
        def _mark(st: dict[str, Any]) -> bool:
            seen = st.setdefault("seen", {})
            if key in seen:
                return False
            seen[key] = self.day
            return True
        if not commit_locked_state(str(self.pusher.state_path), _mark):
            return
        self.stats["triggers"] += 1
        self._append_jsonl("signals.jsonl", t)
        log(f"TRIGGER {t['symbol']} {t.get('name_cn','')} {t['signal_id']} {t.get('time','')[11:16]} @ {t.get('trigger_px')} gate={t.get('gate_status')}")
        if self.push_flags.get(t["signal_id"], False):
            summary, content = format_push(t)
            if self.pusher.send(key, self.day, summary, content):
                self.stats["pushed"] += 1
                log(f"PUSHED {summary}")

    # ---- background: chain prefetch & intraday read-only option monitors (0 sub, 0 history quota)
    def _spot_by_owner(self) -> dict[str, float]:
        spots: dict[str, float] = {}
        with self.lock:
            for s, df in self.bars.items():
                if df is not None and len(df):
                    spots[s] = float(df["close"].iloc[-1])
        for s, rows in self.d1_bars.items():
            if s not in spots and rows:
                spots[s] = float(rows[-1][4])
        return spots

    def handle_option_alert(self, ev: dict[str, Any], *, push_enabled: bool) -> None:
        key = f"{ev['source']}|{self.day}|{ev['option_code']}|{ev['time']}"
        def _mark(st: dict[str, Any]) -> bool:
            seen = st.setdefault("seen", {})
            if key in seen:
                return False
            seen[key] = self.day
            return True
        if not commit_locked_state(self.opt_pusher.state_path, _mark):
            return
        self.stats["opt_alerts"] += 1
        self._append_jsonl("option_blocks.jsonl", ev)
        name_cn = self.names.get(ev["symbol"], "")
        log(f"OPT_ALERT [{ev['source']}] {ev['symbol']} {name_cn} {ev['option_code']} vol={ev['volume']} turn={ev.get('turnover_hkd')} otm={ev.get('otm_pct')}% side={ev.get('side')} paired={ev.get('paired')}")
        if push_enabled:
            summary, content = format_option_alert_push(ev, name_cn=name_cn)
            if self.opt_pusher.send(key, self.day, summary, content):
                self.stats["opt_pushed"] += 1
                log(f"OPT_PUSHED {summary}")

    def option_event_loop(self) -> None:
        cfg = self.cfg.get("option_alerts", {}).get("futu_option_event", {})
        if not cfg.get("enabled", False):
            return
        every = max(30, int(cfg.get("poll_every_sec", 60)))
        push_on = bool(cfg.get("push", True))
        ctx = self._ctx()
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

    def _load_prefetched_chains(self) -> pd.DataFrame:
        parts_dir = self.out / ".parts" / "option_chains"
        if not parts_dir.is_dir():
            return pd.DataFrame()
        frames = []
        for p in sorted(parts_dir.glob("*.csv.gz")):
            try:
                frames.append(pd.read_csv(p))
            except Exception:
                continue
        return pd.concat(frames, ignore_index=True).drop_duplicates("code") if frames else pd.DataFrame()

    def snapshot_block_loop(self) -> None:
        cfg = self.cfg.get("option_alerts", {}).get("snapshot_otm_block", {})
        if not cfg.get("enabled", False):
            return
        while not self.stop.is_set() and not self.chains_ready.wait(timeout=5.0):
            pass
        if self.stop.is_set():
            return
        chains_df = self._load_prefetched_chains()
        if chains_df.empty:
            log("snapshot_block_loop: no option chains available, skipping")
            return
        detector = SnapshotOtmBlockDetector(cfg)
        cands = detector.select_candidates(chains_df, self._spot_by_owner())
        log(f"snapshot_block_loop started: {len(cands)} OTM candidates (0 subscriptions, 0 history quota)")
        if not cands:
            return
        every = max(60, int(cfg.get("poll_every_sec", 120)))
        push_on = bool(cfg.get("push", True))
        ctx = self._ctx()
        try:
            while not self.stop.is_set():
                t0 = time.monotonic()
                frames = []
                try:
                    for grp in batches(cands, 400):
                        if self.stop.is_set():
                            break
                        r, df = ctx.get_market_snapshot(grp)
                        if r == self.ft.RET_OK and df is not None and len(df):
                            frames.append(df)
                        self.stop.wait(0.6)
                    if frames and not self.stop.is_set():
                        snap_df = pd.concat(frames, ignore_index=True)
                        now = hk_now()
                        for ev in detector.update(snap_df, self._spot_by_owner(), day=self.day,
                                                  now_str=now.strftime("%Y-%m-%d %H:%M:%S"), now_ts=time.time()):
                            self.handle_option_alert(ev, push_enabled=push_on)
                except Exception as exc:
                    log(f"snapshot_block poll error: {exc}")
                self.stop.wait(max(5.0, every - (time.monotonic() - t0)))
        finally:
            ctx.close()

    def chain_thread(self):
        ctx = self._ctx()
        try:
            for _ in self.collection.chain_parts(ctx):
                if self.stop.is_set():
                    break
            if not self.stop.is_set():
                self.chains_ready.set()
        except Exception as exc:
            log(f"chain prefetch interrupted: {exc}")
        finally:
            ctx.close()

    def eod(self):
        self.eod_started = True
        if self.live_server is not None:
            self.live_server.close()
            self.live_server = None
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
                        warnings=self.warnings[-200:])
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

    def sync(self):
        if not self.sealed():
            raise ValueError("local backup checksum mismatch")
        if self.dry_run:
            return
        dst = f"{self.cfg['gdrive_remote']}/{self.day}"
        files = self.backup_files() + ["sha256sums.txt"]
        for cmd in ("copy", "check"):
            args = ["rclone", cmd, str(self.out), dst, "--files-from", "-", "--retries", "3"]
            args += ["--checksum"] if cmd == "copy" else ["--one-way"]
            subprocess.run(args, input="\n".join(files) + "\n", text=True, check=True, timeout=1800)
        write_json(self.out / "done", {"day": self.day, "sha256sums": digest(self.out / "sha256sums.txt")})

    # ---- main
    def run(self) -> int:
        if (self.out / "done").is_file() or hk_now().weekday() >= 5 or hk_now().strftime("%H:%M") < "09:25":
            return 0
        self.out.parent.mkdir(parents=True, exist_ok=True)
        with (self.out.parent / ".minute-flow.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
            if (self.out / "done").is_file():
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
            self.stop.set()
            if self.live_server is not None:
                try:
                    self.live_server.close()
                except Exception:
                    pass
            if self.ctx is not None:
                try:
                    self.ctx.close()
                except Exception:
                    pass

    def _run(self) -> int:
        if self.sealed():
            self.sync()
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
        if not marker.exists():
            from scripts.wxpusher_notify import send_wxpusher
            send_wxpusher(f"🟡⚡【分钟数据采集告警】{self.day}", reason)
            write_json(marker, {"day": self.day})

    def live_loop(self, end):
        while hk_now().strftime("%H:%M") < self.cfg["live"]["warmup_after"]:
            time.sleep(10)
        self.warmup()
        every = int(self.cfg["live"]["scan_every_sec"])
        chain_th: threading.Thread | None = None
        opt_threads: list[threading.Thread] = []
        if self.cfg.get("option_alerts", {}).get("enabled", False):
            for fn in (self.option_event_loop, self.snapshot_block_loop):
                th = threading.Thread(target=fn, daemon=True)
                th.start()
                opt_threads.append(th)
        while hk_now().strftime("%H:%M") <= end:
            if chain_th is None and hk_now().strftime("%H:%M") >= self.cfg["eod"]["chain_prefetch_after"]:
                chain_th = threading.Thread(target=self.chain_thread, daemon=True)
                chain_th.start()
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
        self.stop.set()
        if chain_th is not None:
            chain_th.join()
        for th in opt_threads:
            th.join(timeout=30)


# --------------------------------------------------------------------------- replay (offline check)

def replay(day: str, bars_pkl: Path, symbols: Sequence[str], cfg: Mapping[str, Any], host: str, port: int) -> list[dict[str, Any]]:
    """Re-run the live scan kernel on saved 1m bars (T-1 features from OpenD K_DAY + HKEX cache). No push."""
    import futu as ft
    entries, _ = build_entries(cfg)
    saved = pd.read_pickle(bars_pkl)
    ctx = ft.OpenQuoteContext(host=host, port=port)
    try:
        subs = list(INDEXES) + list(symbols)
        ctx.subscribe(subs, [ft.SubType.K_DAY], subscribe_push=False)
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
        syms = [s for s in a.symbols.split(",") if s] or sorted(pd.read_pickle(a.bars_pkl).keys())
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
