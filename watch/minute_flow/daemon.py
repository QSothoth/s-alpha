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
    _now_in, _settled_cutoff, commit_locked_state, frame_to_bars, get_profile, load_hk_universe_symbols, load_hkex_dqe_live,
)
from watch.market_watch import _bars_to_daily_rows, _has_exact_t1_daily, _index_daily_from_bars, _index_intra_from_bars, _scan_hk_symbol_days  # noqa: E402
from watch.minute_flow.live_feed import LiveFeedServer, bars_to_wire, default_socket_path  # noqa: E402
from watch.registry import DEFAULT_REGISTRY_PATH, GATE_LABELS_CN, FactorEntry, evaluate_t1_precheck, filter_active_expr_entries, load_registry  # noqa: E402

DEFAULT_CONFIG = Path(__file__).with_name("config.json")
INDEXES = ("HK.800000", "HK.800700")
HK = get_profile("HK")


LOG_FILE: Path | None = None


def log(msg: str) -> None:
    line = f"[minute-flow {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    if LOG_FILE is not None:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")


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
        if not commit_locked_state(str(self.state_path), _upd):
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
        self.out.mkdir(parents=True, exist_ok=True)
        global LOG_FILE
        LOG_FILE = self.out / "daemon.log"
        self.pusher = Pusher(cfg, self.out / "push_state.json", dry_run)
        self.entries, self.push_flags = build_entries(cfg)
        self.lock = threading.Lock()
        self.ctx_lock = threading.Lock()
        self.bars: dict[str, Any] = {}          # sym -> futu 1m frame (latest pull)
        self.d1_bars: dict[str, list[list[Any]]] = {}
        self.capflow: dict[str, pd.DataFrame] = {}
        self.chains: dict[str, pd.DataFrame] = {}
        self.syms: list[str] = []
        self.sym_set: set[str] = set()
        self.cands: list[str] = []
        self.names: dict[str, str] = {}
        self.cal_dates: list[str] = []
        self.hsi_d: dict[str, Any] = {}
        self.hst_d: dict[str, Any] = {}
        self.stop = threading.Event()
        self.eod_started = False
        self.live_ready = False
        self.updated_utc = ""
        self.live_server: LiveFeedServer | None = None
        self.warnings: list[str] = []
        self.stats: dict[str, Any] = {"triggers": 0, "pushed": 0}
        self.ctx = None

    # ---- helpers
    def _ctx(self):
        return self.ft.OpenQuoteContext(host=self.host, port=self.port)

    def _append_jsonl(self, name: str, rec: Mapping[str, Any]) -> None:
        with self.lock, (self.out / name).open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")

    def trading_day_type(self) -> str | None:
        ctx = self._ctx()
        try:
            r, days = ctx.request_trading_days(market=self.ft.TradeDateMarket.HK, start=self.day, end=self.day)
        finally:
            ctx.close()
        if r != self.ft.RET_OK or not days:
            return None
        return str(days[0].get("trade_date_type", "WHOLE"))

    # ---- warm-up
    def warmup(self) -> None:
        ft = self.ft
        self.ctx = self._ctx()
        self.syms = load_hk_universe_symbols(Path(self.cfg.get("universe_data_root") or ROOT / "data" / "hk-options-universe-v1"))
        self.sym_set = set(self.syms)
        if len(self.syms) < 50:
            raise RuntimeError(f"universe too small ({len(self.syms)}); check universe_data_root")
        ctx = self.ctx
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
            t_sub.append((time.time(), batch))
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
        for t0, batch in t_sub:  # release K_DAY slots (OpenD requires >= 60 s before unsubscribe)
            time.sleep(max(0.0, 61 - (time.time() - t0)))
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

    # ---- background: chain prefetch & EOD capital flow
    def sweep_capflow(self, ctx) -> None:
        ft = self.ft
        for s in self.syms:
            if self.stop.is_set() and self.capflow:
                return
            for attempt in range(3):
                r, df = ctx.get_capital_flow(s, period_type=ft.PeriodType.INTRADAY)
                if r == ft.RET_OK:
                    break
                time.sleep(5)
            if r == ft.RET_OK and df is not None and len(df):
                df = df.copy()
                df.index = pd.to_datetime(df["capital_flow_item_time"])
                with self.lock:
                    self.capflow[s] = df
            time.sleep(1.05)

    def chain_thread(self) -> None:
        ctx = self._ctx()
        try:
            self.prefetch_chains(ctx)
        finally:
            ctx.close()

    def prefetch_chains(self, ctx) -> None:
        ft = self.ft
        today = datetime.strptime(self.day, "%Y-%m-%d")
        for s in self.syms:
            parts = []
            for a, b in self.cfg["eod"]["chain_window_days"]:
                st, en = (today + timedelta(days=a)).strftime("%Y-%m-%d"), (today + timedelta(days=b)).strftime("%Y-%m-%d")
                for attempt in range(3):
                    r, ch = ctx.get_option_chain(s, start=st, end=en)
                    time.sleep(3.2)
                    if r == ft.RET_OK:
                        break
                    time.sleep(10)
                if r == ft.RET_OK and ch is not None and len(ch):
                    parts.append(ch[["code", "option_type", "strike_price", "strike_time"]])
            if parts:
                self.chains[s] = pd.concat(parts)
        log(f"option chains prefetched: {len(self.chains)} underlyings, {sum(len(v) for v in self.chains.values())} contracts")

    # ---- EOD collection
    def eod(self) -> None:
        self.eod_started = True
        t0 = time.time()
        self.pull_bars()
        frames = []
        for s, df in self.bars.items():
            d = df[df["time_key"].str.startswith(self.day)][["code", "time_key", "open", "high", "low", "close", "volume", "turnover"]]
            frames.append(d)
        stock = pd.concat(frames) if frames else pd.DataFrame()
        stock.to_csv(self.out / "stock_1m.csv.gz", index=False)
        n_full = int((stock.groupby("code").size() >= 300).sum()) if len(stock) else 0
        if n_full < 0.9 * len(self.bars):
            self.warnings.append(f"stock_1m_incomplete:{n_full}/{len(self.bars)}")
        ctx2 = self._ctx()
        try:
            self.sweep_capflow(ctx2)
            if not self.chains:
                self.prefetch_chains(ctx2)
        finally:
            ctx2.close()
        cf = pd.concat([d.assign(code=s) for s, d in self.capflow.items()]) if self.capflow else pd.DataFrame()
        cf.to_csv(self.out / "capital_flow_1m.csv.gz", index=False)
        self.collect_options()
        manifest = {"day": self.day, "stock_rows": int(len(stock)), "stock_symbols_full": n_full, "capflow_symbols": len(self.capflow),
                    "capflow_rows": int(len(cf)), "stats": self.stats, "warnings": self.warnings[-200:], "eod_secs": round(time.time() - t0)}
        manifest.update(getattr(self, "opt_stats", {}))
        (self.out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1))
        log(f"EOD done: {manifest}")

    def collect_options(self) -> None:
        ft = self.ft
        codes = [c for ch in self.chains.values() for c in ch["code"].tolist()]
        snaps = []
        for i in range(0, len(codes), 400):
            r, s = self.ctx.get_market_snapshot(codes[i:i + 400])
            if r == ft.RET_OK:
                snaps.append(s)
            time.sleep(0.6)
        if not snaps:
            self.warnings.append("option_snapshot_empty")
            return
        snap = pd.concat(snaps)
        keep = [c for c in ("code", "name", "stock_owner", "option_type", "option_strike_price", "strike_time", "option_contract_multiplier",
                            "last_price", "bid_price", "ask_price", "volume", "turnover", "option_open_interest", "option_net_open_interest",
                            "option_implied_volatility", "option_delta", "option_gamma", "option_vega", "option_theta") if c in snap.columns]
        traded = snap[snap["volume"] > 0][keep]
        traded.to_csv(self.out / "option_snapshot.csv.gz", index=False)
        top_n = int(self.cfg["eod"]["option_top_n"])
        owner_col = "stock_owner" if "stock_owner" in traded.columns else None
        pick = (traded.sort_values("volume", ascending=False).groupby(owner_col).head(top_n) if owner_col else traded.nlargest(top_n * 50, "volume"))
        picks = pick["code"].tolist()
        batch_n = int(self.cfg["eod"]["option_batch"])
        rows, missing = [], 0
        for i in range(0, len(picks), batch_n):
            b = picks[i:i + batch_n]
            t_sub = time.time()
            r, err = self.ctx.subscribe(b, [ft.SubType.K_1M], subscribe_push=False)
            if r != ft.RET_OK:
                self.warnings.append(f"opt_sub_err:{err}")
                break
            for c in b:
                r, k = self.ctx.get_cur_kline(c, 400, ft.KLType.K_1M, ft.AuType.NONE)
                if r == ft.RET_OK and k is not None and len(k):
                    rows.append(k[k["time_key"].str.startswith(self.day)][["code", "time_key", "open", "high", "low", "close", "volume", "turnover"]])
                else:
                    missing += 1
            time.sleep(max(0.0, 61 - (time.time() - t_sub)))
            self.ctx.unsubscribe(b, [ft.SubType.K_1M])
        opt = pd.concat(rows) if rows else pd.DataFrame()
        opt.to_csv(self.out / "option_1m.csv.gz", index=False)
        self.opt_stats = {"option_traded_contracts": int(len(traded)), "option_1m_contracts": int(opt["code"].nunique()) if len(opt) else 0,
                          "option_1m_rows": int(len(opt)), "option_1m_missing": missing}

    def sync(self) -> bool:
        if self.dry_run:
            log("[dry-run] skip rclone")
            return True
        dst = f"{self.cfg['gdrive_remote']}/{self.day}"
        r = subprocess.run(["rclone", "copy", str(self.out), dst, "--exclude", "push_state.json*"], capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            self.warnings.append(f"rclone_failed:{r.stderr[-300:]}")
            return False
        log(f"synced -> {dst}")
        return True

    # ---- main
    def run(self) -> int:
        try:
            return self._run()
        except Exception as exc:
            log(f"FATAL {type(exc).__name__}: {exc}")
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
        kind = self.trading_day_type()
        if kind is None:
            log(f"{self.day} is not an HK trading day; exit")
            return 0
        end = "12:00" if kind.upper().startswith("MORNING") else "16:00"
        warm = self.cfg["live"]["warmup_after"]
        while hk_now().strftime("%H:%M") < warm:
            time.sleep(10)
        self.warmup()
        every = int(self.cfg["live"]["scan_every_sec"])
        chain_th: threading.Thread | None = None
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
            chain_th.join(timeout=1800)
        ok = True
        try:
            self.eod()
        except Exception as exc:
            self.warnings.append(f"eod_err:{type(exc).__name__}:{exc}")
            ok = False
        ok = self.sync() and ok
        severe = [w for w in self.warnings if w.split(":")[0] in ("stock_1m_incomplete", "option_snapshot_empty", "opt_sub_err", "rclone_failed", "eod_err")]
        if severe and self.cfg["push"].get("notify_failures", True):
            self.pusher.send(f"eod|{self.day}", self.day, f"🟡⚡【分钟数据采集告警】{self.day}", "\n".join(f"- {w}" for w in severe[:20]))
        return 0 if ok else 1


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
        from scripts.wxpusher_notify import send_wxpusher
        day = hk_now().strftime("%Y-%m-%d")
        send_wxpusher(f"🟡⚡【分钟数据采集进程失败】{day}", f"- `minute-flow.service` 异常退出，请查看 `journalctl -u minute-flow.service`")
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
