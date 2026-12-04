"""Unified market data feeds, bar resampling, HKEX live cache, and locked state I/O."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import fcntl
import gzip
import json
import logging
import math
import os
from pathlib import Path
import re
import threading
import urllib.request
from typing import Any, Callable, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
LIVE_CACHE_DIR = ROOT / ".cache" / "market_watch"
LIVE_DQE_CACHE = LIVE_CACHE_DIR / "hkex_dqe_live.json.gz"
DEFAULT_HK_DATA_ROOT = ROOT / "data" / "hk-options-universe-v1"

HKT = timezone(timedelta(hours=8))
CST = ZoneInfo("Asia/Shanghai")
ET = ZoneInfo("America/New_York")

TENCENT_KLINE_URL = "https://ifzq.gtimg.cn/appstock/app/kline/mkline?param=%s,%s,,%d"
TENCENT_DAY_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s,day,,,%d"
HK_DEFAULT_LOW_TF = 15
OPEND_SUB_BUDGET = 290  # safety margin below OpenD's 300-slot hard subscription limit


@dataclass(frozen=True)
class Bar:
    time_key: str
    open: float
    high: float
    low: float
    close: float
    volume: float

    @property
    def day(self) -> str:
        return self.time_key[:10]


@dataclass(frozen=True)
class MarketProfile:
    market: str
    sessions: tuple[tuple[int, int], ...]
    mid_tf: int
    low_tf: int
    sma_5d_len: int
    index_code: str
    cost_bp: float
    tz_name: str
    close_hhmm: str
    aux_mid_tf: int | None = None
    sessions_coarse: tuple[tuple[int, int], ...] | None = None

    def sessions_for(self, source_tf: int = 1) -> tuple[tuple[int, int], ...]:
        return self.sessions_coarse if (source_tf > 1 and self.sessions_coarse) else self.sessions

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.tz_name)


def get_profile(market: str, hk_low_tf: int | None = None) -> MarketProfile:
    mkt = market.strip().upper()
    if mkt in ("A", "CN"):
        return MarketProfile("CN", ((571, 690), (781, 900)), 60, 15, 20, "SH.000300", 15.0, "Asia/Shanghai", "15:10", aux_mid_tf=120)
    if mkt == "US":
        return MarketProfile("US", ((571, 960),), 65, 15, 30, "US.SPY", 5.0, "America/New_York", "16:10")
    if mkt == "HK":
        ltf = HK_DEFAULT_LOW_TF if hk_low_tf is None else int(hk_low_tf)
        if ltf not in (5, 15):
            raise ValueError(f"HK low_tf must be 5 or 15, got {ltf!r}")
        return MarketProfile("HK", ((571, 720), (781, 959)), 30, ltf, 55, "HK.800000", 10.0, "Asia/Hong_Kong", "16:10", sessions_coarse=((571, 720), (781, 955)))
    raise ValueError(f"Unsupported market: {market!r}")


def tencent_symbol(code: str) -> str | None:
    raw = code.strip().upper().replace(" ", "")
    if not raw or raw.startswith(("HK.", "US.")):
        return None
    pfx = {"SH": "sh", "SZ": "sz", "BJ": "bj"}
    if "." in raw:
        a, b = raw.split(".", 1)
        if a in pfx and b.isdigit() and len(b) == 6:
            return pfx[a] + b
        return pfx[b] + a if (b in pfx and a.isdigit() and len(a) == 6) else None
    low = code.strip().lower()
    if len(low) == 8 and low[:2] in ("sh", "sz", "bj") and low[2:].isdigit():
        return low
    if len(raw) == 6 and raw.isdigit():
        head = {"6": "sh", "0": "sz", "3": "sz", "4": "bj", "8": "bj"}.get(raw[0])
        return head + raw if head else None
    return None


def infer_market(code: str) -> str:
    if tencent_symbol(code):
        return "CN"
    up = code.strip().upper()
    if up.startswith("US."):
        return "US"
    if up.startswith("HK."):
        return "HK"
    raise ValueError(f"Cannot infer market from code {code!r}; use US.*, HK.*, SH.*, or SZ.*")


def canonical_code(code: str) -> str:
    clean = code.encode("ascii", "ignore").decode().strip()
    tsym = tencent_symbol(clean)
    return f"{tsym[:2].upper()}.{tsym[2:]}" if tsym else clean.upper()


def normalize_time_key(raw: str) -> str:
    s = str(raw).strip()
    if len(s) == 12 and s.isdigit():
        return f"{s[0:4]}-{s[4:6]}-{s[6:8]} {s[8:10]}:{s[10:12]}:00"
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return s
    if len(s) == 16 and s[4] == "-" and s[7] == "-" and s[10] in (" ", "T") and s[13] == ":":
        return f"{s[:10]} {s[11:16]}:00"
    if len(s) >= 19 and s[4] == "-" and s[7] == "-" and s[10] in (" ", "T") and s[13] == ":" and s[16] == ":":
        rest = s[19:]
        if not rest or re.fullmatch(r"(?:Z|[+-]\d{2}:?\d{2})", rest):
            return f"{s[:10]} {s[11:19]}"
    return s


def _has_fractional_seconds(time_key: str) -> bool:
    return "." in time_key


def _parse_intraday_minute(time_key: str) -> int | None:
    if len(time_key) != 19 or time_key[10] != " " or time_key[13] != ":" or time_key[16] != ":" or time_key[17:19] != "00":
        return None
    try:
        hh, mm = int(time_key[11:13]), int(time_key[14:16])
    except ValueError:
        return None
    return hh * 60 + mm if (0 <= hh <= 23 and 0 <= mm <= 59) else None


def coerce_bars(rows: Iterable[Any] | None) -> list[Bar]:
    out: list[Bar] = []
    if not rows:
        return out
    for r in rows:
        if isinstance(r, Bar):
            tk = normalize_time_key(r.time_key)
            vals = (r.open, r.high, r.low, r.close, r.volume)
            if not _has_fractional_seconds(tk) and all(math.isfinite(x) for x in vals) and min(vals[:4]) > 0 and r.volume >= 0:
                out.append(r if tk == r.time_key else Bar(tk, *vals))
            continue
        try:
            if isinstance(r, Mapping):
                tk = normalize_time_key(r.get("time_key", r.get("date", r.get("time", ""))))
                raw_v = r.get("volume")
                if raw_v is None or raw_v == "":
                    continue
                o, h, l, c, v = float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]), float(raw_v)
            else:
                tk = normalize_time_key(r[0])
                if r[5] is None or r[5] == "":
                    continue
                o, h, l, c, v = float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])
        except (IndexError, KeyError, TypeError, ValueError):
            continue
        if not _has_fractional_seconds(tk) and all(math.isfinite(x) for x in (o, h, l, c, v)) and min(o, h, l, c) > 0 and v >= 0:
            out.append(Bar(tk, o, h, l, c, v))
    return out


def validate_timeframe_pair(source_tf: int, target_tf: int) -> None:
    if source_tf <= 0 or target_tf <= 0 or target_tf < source_tf or (target_tf % source_tf) != 0:
        raise ValueError(f"Incompatible timeframe pair: {source_tf}m -> {target_tf}m")


def resample_bars(bars, market: str, target_tf: int, *, source_tf: int = 1, as_of: str | None = None, include_incomplete: bool = False) -> list[Bar]:
    validate_timeframe_pair(source_tf, target_tf)
    sessions, parsed = get_profile(market).sessions_for(source_tf), coerce_bars(bars)
    if not parsed:
        return []
    cutoff = normalize_time_key(as_of) if as_of is not None else max(b.time_key for b in parsed)
    dedup = {b.time_key: b for b in parsed if b.time_key <= cutoff}
    buckets: dict[str, list[Any]] = {}
    for tk in sorted(dedup):
        b = dedup[tk]
        m = _parse_intraday_minute(b.time_key)
        if m is None:
            continue
        matched_close, exp_cnt = None, 0
        for s_start, s_end in sessions:
            if s_start <= m <= s_end:
                anchor = s_start - 1
                if (m - anchor) % source_tf != 0:
                    break
                slot = (m - s_start) // target_tf
                b_end = min(s_end, anchor + (slot + 1) * target_tf)
                first_m = anchor + slot * target_tf + source_tf
                last_m = anchor + ((b_end - anchor) // source_tf) * source_tf
                if last_m < first_m or m > last_m:
                    break
                exp_cnt = ((last_m - first_m) // source_tf) + 1
                matched_close = f"{b.day} {last_m // 60:02d}:{last_m % 60:02d}:00"
                break
        if matched_close is None or exp_cnt <= 0:
            continue
        acc = buckets.get(matched_close)
        if acc is None:
            buckets[matched_close] = [b.open, b.high, b.low, b.close, b.volume, exp_cnt, 1]
        else:
            acc[1], acc[2], acc[3], acc[4], acc[6] = max(acc[1], b.high), min(acc[2], b.low), b.close, acc[4] + b.volume, acc[6] + 1
    return [Bar(ck, o, h, l, c, v) for ck in sorted(buckets) for o, h, l, c, v, exp_cnt, seen_cnt in (buckets[ck],) if include_incomplete or (ck <= cutoff and seen_cnt >= exp_cnt)]


def aggregate_daily_from_intraday(bars, market: str, *, source_tf: int = 1, require_complete: bool = True) -> list[Bar]:
    if source_tf <= 0:
        raise ValueError(f"source_tf must be positive, got {source_tf}")
    prof = get_profile(market)
    sessions = prof.sessions_for(source_tf)

    def _exp(sess: tuple[tuple[int, int], ...]) -> list[int]:
        return [m for s, e in sess for m in range((s - 1) + source_tf, e + 1, source_tf)]

    reg_exp = _exp(sessions)
    half_exp = _exp(((571, 780),)) if prof.market == "US" else (_exp(((571, 720),)) if prof.market == "HK" else [])
    dedup = {b.time_key: b for b in coerce_bars(bars)}
    by_day: dict[str, list[float]] = {}
    day_mins: dict[str, list[int]] = {}
    for tk in sorted(dedup):
        b = dedup[tk]
        m = _parse_intraday_minute(b.time_key)
        if m is None or not any(s <= m <= e and (m - (s - 1)) % source_tf == 0 for s, e in sessions):
            continue
        day_mins.setdefault(b.day, []).append(m)
        acc = by_day.get(b.day)
        if acc is None:
            by_day[b.day] = [b.open, b.high, b.low, b.close, b.volume]
        else:
            acc[1], acc[2], acc[3], acc[4] = max(acc[1], b.high), min(acc[2], b.low), b.close, acc[4] + b.volume
    return [
        Bar(d, *by_day[d])
        for d in sorted(by_day)
        if not require_complete or day_mins[d] == reg_exp or (half_exp and day_mins[d] == half_exp)
    ]


def align_daily_price_basis(
    daily_bars: list[Bar],
    intraday_bars: list[Bar],
    *,
    current_day: str | None = None,
    required_close_hhmmss: str = "15:00:00",
    min_session_bars: int = 4,
    required_session_minutes: set[int] | None = None,
    fail_closed: bool = False,
) -> list[Bar]:
    if not daily_bars or not intraday_bars:
        return [] if fail_closed else list(daily_bars)
    exp_mins = required_session_minutes
    if exp_mins is None and required_close_hhmmss == "15:00:00":
        if min_session_bars == 4:
            exp_mins = {630, 690, 840, 900}
        elif min_session_bars == 16:
            exp_mins = set(range(585, 691, 15)) | set(range(795, 901, 15))
    intra_by_day: dict[str, dict[int, Bar]] = {}
    for b in intraday_bars:
        if current_day is not None and b.day >= current_day:
            continue
        m = _parse_intraday_minute(b.time_key)
        if m is not None and (exp_mins is None or m in exp_mins):
            intra_by_day.setdefault(b.day, {})[m] = b
    suffix = f" {required_close_hhmmss}"
    complete = {
        d: bm[max(bm)]
        for d, bm in intra_by_day.items()
        if ((exp_mins is not None and exp_mins.issubset(bm)) or (exp_mins is None and len(bm) >= min_session_bars))
        and bm[max(bm)].time_key.endswith(suffix)
    }
    day_by_date = {b.day: b for b in daily_bars if current_day is None or b.day < current_day}
    overlap = sorted(set(complete) & set(day_by_date))
    if not overlap:
        return [] if fail_closed else list(daily_bars)
    ref = overlap[-1]
    d_close, i_close = day_by_date[ref].close, complete[ref].close
    if d_close <= 0 or i_close <= 0:
        return [] if fail_closed else list(daily_bars)
    ratio = i_close / d_close
    if abs(ratio - 1.0) <= 1e-4:
        return list(daily_bars)
    return [Bar(b.time_key, b.open * ratio, b.high * ratio, b.low * ratio, b.close * ratio, b.volume) for b in daily_bars]


def _now_in(profile: MarketProfile) -> datetime:
    return datetime.now(profile.tz)


def _settled_cutoff(now_local: datetime, step_min: int) -> str:
    step = max(1, int(step_min))
    floored = now_local.replace(second=0, microsecond=0)
    floored = floored.replace(minute=(floored.minute // step) * step)
    return (floored - timedelta(minutes=step)).strftime("%Y-%m-%d %H:%M:00")


def _call_with_timeout(fn: Callable[[], Any], timeout_sec: float) -> Any:
    box: dict[str, Any] = {}
    def _run() -> None:
        try: box["val"] = fn()
        except Exception as exc: box["exc"] = exc
    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout=max(0.01, float(timeout_sec)))
    if t.is_alive(): raise TimeoutError(f"optional fetch exceeded {timeout_sec:.2f}s timeout")
    if "exc" in box: raise box["exc"]
    return box.get("val")


def _parse_tencent_rows(rows: Sequence[Any], *, is_daily: bool = False) -> list[Bar]:
    out: list[Bar] = []
    for row in rows:
        if not row or len(row) < 6 or row[5] is None or row[5] == "":
            continue
        try:
            o, c, h, l, v = float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5])
        except (TypeError, ValueError):
            continue
        if all(math.isfinite(x) for x in (o, h, l, c, v)) and min(o, h, l, c) > 0 and v >= 0:
            out.append(Bar(str(row[0])[:10] if is_daily else normalize_time_key(str(row[0])), o, h, l, c, v))
    return out


def parse_tencent_kline(payload: dict, symbol: str, freq: str) -> list[Bar]:
    return _parse_tencent_rows(((payload.get("data") or {}).get(symbol) or {}).get(freq) or [])


def parse_tencent_day(payload: dict, symbol: str) -> list[Bar]:
    node = (payload.get("data") or {}).get(symbol) or {}
    return _parse_tencent_rows(node.get("day") or node.get("qfqday") or [], is_daily=True)


def _http_json(url: str, timeout: float = 12.0) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read(2_000_000).decode("utf-8"))


def fetch_tencent_inputs(
    code: str,
    now_local: datetime | None = None,
    *,
    warnings: list[str] | None = None,
    d1_timeout: float = 2.0,
    need_m1: bool = False,
) -> tuple[list[Bar], list[Bar], list[Bar]]:
    sym = tencent_symbol(code)
    if not sym:
        raise ValueError(f"Not an A-share code: {code!r}")
    m60 = parse_tencent_kline(_http_json(TENCENT_KLINE_URL % (sym, "m60", 320)), sym, "m60")
    m15 = parse_tencent_kline(_http_json(TENCENT_KLINE_URL % (sym, "m15", 320)), sym, "m15")
    day_bars, used_unadj = [], False
    try:
        payload = _call_with_timeout(lambda: _http_json(TENCENT_DAY_URL % (sym, 120), timeout=d1_timeout), d1_timeout)
        used_unadj = bool(((payload.get("data") or {}).get(sym) or {}).get("day"))
        day_bars = parse_tencent_day(payload, sym)
    except Exception as exc:
        if warnings is not None:
            warnings.append(f"d1_fetch_failed:{type(exc).__name__}")
    now_dt = now_local or _now_in(get_profile("CN"))
    m15 = [b for b in m15 if b.time_key <= _settled_cutoff(now_dt, 15)]
    m60 = [b for b in m60 if b.time_key <= _settled_cutoff(now_dt, 1)]
    if day_bars and not used_unadj:
        cur_day = m15[-1].day if m15 else now_dt.strftime("%Y-%m-%d")
        aligned = align_daily_price_basis(day_bars, m60, current_day=cur_day, min_session_bars=4, fail_closed=True)
        if not aligned and m15:
            aligned = align_daily_price_basis(day_bars, m15, current_day=cur_day, min_session_bars=16, fail_closed=True)
        if not aligned:
            day_bars = []
            if warnings is not None:
                warnings.append("d1_qfq_unaligned_session_incomplete")
        else:
            day_bars = aligned
    if need_m1:
        m1 = parse_tencent_kline(_http_json(TENCENT_KLINE_URL % (sym, "m1", 320)), sym, "m1")
        return day_bars, m60, [b for b in m1 if b.time_key <= _settled_cutoff(now_dt, 1)]
    return day_bars, m60, m15


def frame_to_bars(frame) -> list[Bar]:
    if frame is None or len(frame) == 0:
        return []
    times = frame["time_key"] if "time_key" in frame.columns else frame["time"]
    return coerce_bars(zip(times, frame["open"], frame["high"], frame["low"], frame["close"], frame["volume"]))


def open_opend_context(codes: Sequence[str], host: str = "127.0.0.1", port: int = 11111, *, sub_types: Sequence[str] = ("K_5M", "K_1M")):
    logging.getLogger("futu").setLevel(logging.ERROR)
    import futu as ft
    logging.getLogger("FTConsoleLog").setLevel(logging.ERROR)
    from watch.minute_flow.quotes import BudgetedContext
    ctx = BudgetedContext(ft.OpenQuoteContext(host=host, port=port))
    try:
        uniq = list(dict.fromkeys(codes))
        for st_name in sub_types:
            sub_codes = [c for c in uniq if infer_market(c) == "HK"] if st_name == "K_1M" else uniq
            st_enum = getattr(ft.SubType, st_name)
            for i in range(0, len(sub_codes), 100):
                ret, err = ctx.subscribe(sub_codes[i:i + 100], [st_enum], subscribe_push=False)
                if ret != ft.RET_OK and st_name != "K_1M":
                    raise RuntimeError(f"OpenD {st_name} subscribe failed: {err}")
    except Exception:
        ctx.close()
        raise
    return ctx, ft


def build_hk_live_bars(
    k5m_bars: list[Bar], k1m_bars: list[Bar], profile: MarketProfile,
    *, cutoff_1m: str | None = None, cutoff_5m: str | None = None,
) -> tuple[list[Bar], list[Bar]]:
    k1m_clean, k5m_clean = sorted(coerce_bars(k1m_bars), key=lambda b: b.time_key), sorted(coerce_bars(k5m_bars), key=lambda b: b.time_key)
    hk_1m_sess = profile.sessions_for(1)
    by_day: dict[str, list[Bar]] = {}
    for b in k1m_clean:
        if cutoff_1m is None or b.time_key <= cutoff_1m:
            m = _parse_intraday_minute(b.time_key)
            if m is not None and any(s <= m <= e for s, e in hk_1m_sess):
                by_day.setdefault(b.day, []).append(b)
    cand_days = {d for d, seq in by_day.items() if seq and seq[0].time_key == f"{d} 09:31:00"}
    mid_5m = resample_bars(k5m_clean, "HK", profile.mid_tf, source_tf=5, as_of=cutoff_5m) if k5m_clean else []
    low_5m = resample_bars(k5m_clean, "HK", profile.low_tf, source_tf=5, as_of=cutoff_5m) if k5m_clean else []
    cand_bars = [b for d in sorted(cand_days) for b in by_day[d]]
    mid_1m = resample_bars(cand_bars, "HK", profile.mid_tf, source_tf=1, as_of=cutoff_1m) if cand_bars else []
    low_1m = resample_bars(cand_bars, "HK", profile.low_tf, source_tf=1, as_of=cutoff_1m) if cand_bars else []
    full_1m = {d for d in cand_days if sum(1 for b in low_1m if b.day == d) >= sum(1 for b in low_5m if b.day == d)}
    mid = sorted([b for b in mid_5m if b.day not in full_1m] + [b for b in mid_1m if b.day in full_1m], key=lambda b: b.time_key)
    low = sorted([b for b in low_5m if b.day not in full_1m] + [b for b in low_1m if b.day in full_1m], key=lambda b: b.time_key)
    return mid, low


def fetch_opend_inputs(
    ctx, ft_mod, code: str, profile: MarketProfile, now_local: datetime | None = None,
    *, warnings: list[str] | None = None, d1_timeout: float = 2.0, need_k1m: bool = False,
) -> tuple[list[Bar], list[Bar], list[Bar]]:
    now_dt = now_local or _now_in(profile)
    c5, c1 = _settled_cutoff(now_dt, 5), _settled_cutoff(now_dt, 1)
    r5, df5 = ctx.get_cur_kline(code, 1000, ft_mod.KLType.K_5M, ft_mod.AuType.QFQ)
    if r5 != ft_mod.RET_OK:
        raise RuntimeError(f"OpenD K_5M failed for {code}: {df5}")
    k5m = [b for b in frame_to_bars(df5) if b.time_key <= c5]
    k1m: list[Bar] = []
    if profile.market == "HK" or need_k1m:
        try:
            if need_k1m and profile.market != "HK":
                ctx.subscribe([code], [ft_mod.SubType.K_1M], subscribe_push=False)
            r1, df1 = ctx.get_cur_kline(code, 1000, ft_mod.KLType.K_1M, ft_mod.AuType.QFQ)
            if r1 == ft_mod.RET_OK:
                k1m = [b for b in frame_to_bars(df1) if b.time_key <= c1]
        except Exception:
            pass
    daily: list[Bar] = []
    try:
        def _get_d1() -> list[Bar]:
            rs, err = ctx.subscribe([code], [ft_mod.SubType.K_DAY], subscribe_push=False)
            if rs != ft_mod.RET_OK:
                raise RuntimeError(f"K_DAY subscribe failed: {err}")
            rd, dfd = ctx.get_cur_kline(code, 120, ft_mod.KLType.K_DAY, ft_mod.AuType.QFQ)
            if rd != ft_mod.RET_OK:
                raise RuntimeError(f"K_DAY failed: {dfd}")
            return frame_to_bars(dfd)

        daily = _call_with_timeout(_get_d1, d1_timeout) or []
    except Exception as exc:
        if warnings is not None:
            warnings.append(f"d1_fetch_failed:{type(exc).__name__}")
    return daily, k5m, k1m


def fetch_live_holdings(host: str = "127.0.0.1", port: int = 11111) -> list[dict[str, Any]]:
    from types import SimpleNamespace
    from custody.broker import inspect_hk_accounts, inspect_us_accounts
    market, seen = SimpleNamespace(host=host, port=port), {}
    for fn in (inspect_hk_accounts, inspect_us_accounts):
        try:
            for acc in fn(market):
                for p in acc.get("positions", []):
                    qty, code = float(p.get("qty") or 0), str(p.get("code") or "")
                    if qty != 0 and code and code not in seen:
                        seen[code] = {"code": code, "name": str(p.get("stock_name") or ""), "qty": qty, "side": str(p.get("position_side") or ""), "cost": p.get("cost_price"), "nominal": p.get("nominal_price"), "pl_ratio": p.get("pl_ratio")}
        except Exception:
            continue
    return list(seen.values())


def load_hk_universe_symbols(data_root: Path = DEFAULT_HK_DATA_ROOT) -> list[str]:
    mf = data_root / "manifest.json"
    if mf.is_file():
        syms = json.loads(mf.read_text(encoding="utf-8")).get("universe_symbols")
        if syms:
            return sorted(str(s) for s in syms)
    return sorted(p.name.replace(".csv.gz", "") for p in (data_root / "daily").glob("HK.*.csv.gz"))


def load_hkex_dqe_live(
    needed_dates: Sequence[str],
    *,
    cache_path: Path = LIVE_DQE_CACHE,
    allow_network: bool = True,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Load isolated incremental live HKEX DQE cache (never reads sealed research files)."""
    raw_dqe: dict[str, dict[str, Any]] = {}
    meta_next_td: dict[str, str | None] = {}
    if cache_path.is_file():
        try:
            with gzip.open(cache_path, "rt", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict) and "data" in loaded:
                raw_dqe = loaded.get("data") or {}
                meta_next_td = loaded.get("next_td_by_date") or {}
            elif isinstance(loaded, dict):
                raw_dqe = loaded
        except Exception:
            raw_dqe, meta_next_td = {}, {}
    sorted_need = sorted(set(d for d in needed_dates if d))
    have_dates = {d for dm in raw_dqe.values() for d in dm.keys()}
    if allow_network and sorted_need:
        from studies.signal_lab.hkex_dqe import _fetch_one_dqe
        changed = False
        stale_failed: set[str] = set()
        for idx, td in enumerate(sorted_need):
            expected_ntd = sorted_need[idx + 1] if idx + 1 < len(sorted_need) else None
            cached_ntd = meta_next_td.get(td)
            if td in have_dates and (cached_ntd == expected_ntd or (expected_ntd is None and cached_ntd is not None)):
                continue
            _, st, payload = _fetch_one_dqe(td, expected_ntd)
            if st == "ok" and payload:
                for sym, rec in payload[0].items():
                    raw_dqe.setdefault(sym, {})[td] = rec
                meta_next_td[td] = expected_ntd
                changed = True
            elif td in have_dates and cached_ntd != expected_ntd:
                stale_failed.add(td)
        if changed:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.with_suffix(".tmp.gz")
            with gzip.open(tmp, "wt", encoding="utf-8") as f:
                json.dump({"data": raw_dqe, "next_td_by_date": meta_next_td}, f, ensure_ascii=False)
            os.replace(tmp, cache_path)
        if stale_failed:
            raw_dqe = {s: {d: v for d, v in dm.items() if d not in stale_failed} for s, dm in raw_dqe.items()}
    return raw_dqe, {}


def load_state_file(path: Path | str | None) -> dict[str, Any]:
    p = Path(path) if path else None
    if not p or not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state_file(path: Path | str | None, state: dict[str, Any]) -> None:
    if not path:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)


def commit_locked_state(path: Path | str | None, updater: Callable[[dict[str, Any]], Any]) -> Any:
    if not path:
        return updater({})
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p.with_name(p.name + ".lock"), "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            state = load_state_file(p)
            res = updater(state)
            save_state_file(p, state)
            return res
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
