"""Resumable HK close collection. Each shard is committed before the next request."""
import hashlib
import json
import time
import zlib
from datetime import date, timedelta

import pandas as pd

from .option_watch import load_alerted_option_codes
from .storage import BARS, CHAIN, FLOW, SNAP, digest, inspect_csv, merge_frames, write_frame, write_json


def batches(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def batch_key(codes):
    return hashlib.sha256("\n".join(codes).encode()).hexdigest()


def drop_stale_trades(traded, day, max_stale_share=0.2):
    """Drop rows whose last trade is from another day; fail only if the whole snapshot looks stale."""
    if "update_time" not in traded or traded.empty:
        return traded
    fresh = traded.update_time.astype(str).str.startswith(day)
    stale = int((~fresh).sum())
    if stale > max(1, max_stale_share * len(traded)):
        raise ValueError(f"option snapshot contains trades from another day ({stale}/{len(traded)})")
    if stale:
        from .daemon import log
        log(f"option snapshot: dropped {stale} stale rows: {', '.join(traded.code[~fresh].astype(str)[:5])}")
    return traded.loc[fresh]


class Collection:
    def __init__(self, daemon, indexes, half):
        self.d = daemon
        self.ctx = daemon.ctx
        self.ft = daemon.ft
        self.day = daemon.day
        self.out = daemon.out
        self.cfg = daemon.cfg["eod"]
        self.half = half
        self.pool = list(daemon.syms)
        self.stocks = list(indexes) + self.pool
        self.state_path = self.out / "checkpoint.json"
        self.state = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}
        self.integrity = {}
        self.parts = self.out / ".parts"
        self.chain_stage = "option_chains"
        if self.cfg["chain_window_days"] != [[0, 29], [30, 59]]:
            self.chain_stage += "/" + batch_key([str(self.cfg["chain_window_days"])])
        self.minimum = 135 if half else 300

    def part(self, stage, key, required, expected, fetch, minimum=0):
        path = self.parts / stage / (key + ".csv.gz")
        if path.exists():
            try:
                rows, counts = inspect_csv(path, required, expected, self.day, self.half)
                retry_empty = not rows and self.state.get(stage.split("/")[0], {}).get("retry_empty")
                if not retry_empty and (not minimum or all(counts.get(c, 0) >= minimum for c in expected)):
                    return path
            except (OSError, EOFError, ValueError, zlib.error):
                pass
        frame = fetch()
        if not set(required).issubset(frame.columns):
            raise ValueError(f"{stage}/{key}: missing required columns")
        write_frame(path, frame)
        return path

    def stage(self, name, required, expected, build, min_minutes=1, source="", optional=frozenset()):
        path = self.out / (name + ".csv.gz")
        saved = self.state.get(name, {})
        self.integrity[name] = {"passed": False, "required_columns": required}
        inputs = [source, *sorted(expected or [])]
        if optional:
            inputs.extend(["|optional|", *sorted(optional)])
        fingerprint = batch_key(inputs)
        verified_hash = None
        if path.is_file() and saved.get("inputs") == fingerprint:
            actual = digest(path)
            if saved.get("sha256") == actual:
                verified_hash = actual
        allowed = expected | optional if expected is not None else None

        def validate(candidate):
            rows, counts = inspect_csv(candidate, required, allowed, self.day, self.half)
            self.check_coverage(name, required, expected, optional, min_minutes, rows, counts)

        if verified_hash:
            validate(path)
        else:
            legacy = not saved and path.is_file() and name in ("stock_1m", "capital_flow_1m")
            if legacy:
                try:
                    rows, counts = inspect_csv(path, required, expected, self.day, self.half)
                    legacy = all(counts.get(c, 0) >= min_minutes for c in expected)
                except (OSError, EOFError, ValueError, zlib.error):
                    legacy = False
            if legacy:
                self.check_coverage(name, required, expected, optional, min_minutes, rows, counts)
            else:
                merge_frames(path, build(), validate)
            verified_hash = digest(path)
        self.state[name] = {"sha256": verified_hash, "inputs": fingerprint}
        write_json(self.state_path, self.state)
        return path

    def check_coverage(self, name, required, expected, optional, min_minutes, rows, counts):
        missing = sorted(c for c in (expected or ()) if counts.get(c, 0) < min_minutes)
        total = len(expected) if expected is not None else len(counts)
        ratio = (total - len(missing)) / total if total else 0
        check = dict(rows=rows, symbols=len(counts), expected=total, min_minutes=min_minutes,
                     below_minimum=missing, coverage=ratio, minimum_coverage=0.9,
                     required_columns=required, gzip_ok=True, passed=rows > 0 and ratio >= 0.9)
        if optional:
            check["optional_expected"] = len(optional)
            check["optional_missing"] = sorted(c for c in optional if not counts.get(c))
        if min_minutes > 1:
            session_minutes = 150 if self.half else 330
            check["session_minutes"] = session_minutes
            check["minute_coverage"] = sum(min(n, session_minutes) for n in counts.values()) / (total * session_minutes)
        self.integrity[name] = check
        if not check["passed"]:
            self.state[name] = {"retry_empty": not rows}
            write_json(self.state_path, self.state)
            raise ValueError(f"{name}: coverage {ratio:.1%}, rows {rows}")

    def bars(self, code, adjustment):
        _, frame = self.ctx.get_cur_kline(code, 400, self.ft.KLType.K_1M, adjustment)
        if frame is None or frame.empty:
            return pd.DataFrame(columns=BARS)
        return frame.loc[frame.time_key.str.startswith(self.day), BARS]

    def stocks_parts(self):
        subscribed = self.d.live_ready
        def fetch(code):
            nonlocal subscribed
            if not subscribed:
                for group in batches(self.stocks, 100):
                    self.ctx.subscribe(group, [self.ft.SubType.K_1M], subscribe_push=False)
                subscribed = True
            return self.bars(code, self.ft.AuType.QFQ)
        for code in self.stocks:
            yield self.part("stock_1m", code, BARS, {code}, lambda: fetch(code), self.minimum)

    def flow_parts(self):
        for code in self.pool:
            def fetch():
                _, frame = self.ctx.get_capital_flow(code, period_type=self.ft.PeriodType.INTRADAY)
                time.sleep(1.05)
                return frame.loc[frame.capital_flow_item_time.astype(str).str.startswith(self.day)].assign(code=code)
            yield self.part("capital_flow_1m", code, FLOW, {code}, fetch, self.minimum)

    def chain_parts(self, ctx):
        today = date.fromisoformat(self.day)
        for code in self.pool:
            def fetch():
                pieces = []
                for a, b in self.cfg["chain_window_days"]:
                    _, frame = ctx.get_option_chain(code, start=str(today + timedelta(days=a)),
                                                    end=str(today + timedelta(days=b)))
                    time.sleep(3.2)
                    pieces.append(frame.assign(stock_owner=code).reindex(columns=CHAIN))
                return pd.concat(pieces, ignore_index=True).drop_duplicates("code")
            yield self.part(self.chain_stage, code, CHAIN, None, fetch)

    def snapshot_parts(self, chains):
        keep = SNAP + ["name", "option_type", "option_strike_price", "strike_time",
                       "option_contract_multiplier", "bid_price", "ask_price", "turnover",
                       "option_open_interest", "option_net_open_interest", "option_implied_volatility",
                       "option_delta", "option_gamma", "option_vega", "option_theta"]
        seen = set()
        for chunk in pd.read_csv(chains, usecols=["code"], chunksize=400):
            codes = [code for code in chunk.code.unique() if code not in seen]
            if not codes:
                continue
            seen.update(codes)
            def fetch():
                _, frame = self.ctx.get_market_snapshot(codes)
                time.sleep(0.6)
                if frame is None or len(frame) != len(codes) or set(frame.code) != set(codes):
                    raise ValueError("partial option snapshot response")
                traded = drop_stale_trades(frame.loc[frame.volume > 0], self.day)
                return traded[[k for k in keep if k in traded]]
            yield self.part("option_snapshot", batch_key(codes), SNAP, set(codes), fetch)

    def option_parts(self, picks):
        pending = self.parts / "option_subscription.json"
        if pending.exists():
            # The previous owner may have reconnected immediately before it died.
            time.sleep(61)
            pending.unlink()
        slots = 300 - len(self.stocks) - (2 if self.d.live_ready else 0)
        size = min(slots, int(self.cfg["option_batch"]))
        if size < 1:
            raise ValueError("no subscription budget for EOD option batches")
        for group in batches(picks, size):
            subscribed = False
            def fetch():
                nonlocal subscribed
                write_json(pending, group)
                self.ctx.subscribe(group, [self.ft.SubType.K_1M], subscribe_push=False)
                subscribed = True
                return pd.concat([self.bars(c, self.ft.AuType.NONE) for c in group])
            try:
                path = self.part("option_1m", batch_key(group), BARS, set(group), fetch, 1)
            finally:
                if subscribed:
                    self.ctx.unsubscribe(group, [self.ft.SubType.K_1M])
                    pending.unlink()
            yield path

    def collect(self):
        self.stage("stock_1m", BARS, set(self.stocks), self.stocks_parts, self.minimum)
        self.stage("capital_flow_1m", FLOW, set(self.pool), self.flow_parts, self.minimum)
        chains = self.stage("option_chains", CHAIN, None, lambda: self.chain_parts(self.ctx),
                            source=batch_key([*self.pool, str(self.cfg["chain_window_days"])]))
        snap = self.stage("option_snapshot", SNAP, None, lambda: self.snapshot_parts(chains),
                          source=self.state["option_chains"]["sha256"])
        # Retain the top N traded contracts per underlying (option_top_n <= 0: every traded contract,
        # so the archive carries no same-day volume ranking), plus any intraday alerted block contracts.
        alerted = load_alerted_option_codes(self.out / "option_blocks.jsonl")
        alert_set = set(alerted)
        traded_alerts = set()
        top_n = int(self.cfg["option_top_n"])
        top = pd.DataFrame()
        for chunk in pd.read_csv(snap, usecols=["stock_owner", "code", "volume"], chunksize=2000):
            traded_alerts.update(alert_set.intersection(chunk.code))
            top = pd.concat([top, chunk]).sort_values(["volume", "code"], ascending=[False, True])
            if top_n > 0:
                top = top.groupby("stock_owner").head(top_n)
        required = set(top.code) | traded_alerts
        picks = list(dict.fromkeys([*top.code, *alerted]))
        self.stage("option_1m", BARS, required, lambda: self.option_parts(picks),
                   optional=alert_set - required)
