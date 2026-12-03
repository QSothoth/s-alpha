"""Independent graded V5 signals on settled HK index futures minutes."""
from __future__ import annotations

import json
import math
import socket
import statistics
import sys
import tempfile
from collections import Counter, defaultdict, deque
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
from itertools import pairwise
from pathlib import Path

from watch import hk_index_sources as hkex
from watch.feeds import (
    HKT,
    _settled_cutoff,
    frame_to_bars,
    open_opend_context,
)
from watch.registry import (
    DEFAULT_REGISTRY_PATH,
    GATE_LABELS_CN,
    TRADING_GATES,
    format_horizon,
    load_hk_index_entries,
    resolve_event_horizon,
)

HSI, HTI, CASH, TECH, ETF = SYMBOLS = ("HK.HSImain", "HK.HTImain", "HK.800000", "HK.800700", "HK.03033")
GATE = {"gate_status": "dev_observation_only", "gate_label_cn": "观察期 · 港股指数 V5"}
TECH_NOTE = "恒科点差过宽，勿买恒科牛熊证，仅作科指期货观察"
PORTFOLIOS = {HSI: "P4_ULTRA_ORTHO_3S_3L", HTI: "P3_DERIV_PURE_LS"}
DEFAULT_STATE = hkex.CACHE / "state.json"
INDEX_NAMES = {HSI: "恒指", HTI: "恒科"}


def fetch_quotes(host, port, warnings):
    minutes, daily = {}, {}
    try:
        with socket.create_connection((host, int(port)), timeout=3.0):
            pass
    except OSError as exc:
        warnings.append(f"OpenD unreachable ({host}:{port}): {exc}")
        return minutes, daily
    # The SDK can write connection diagnostics to stdout even on a failed connection.
    with redirect_stdout(sys.stderr):
        try:
            ctx, ft = open_opend_context([], host, port, sub_types=())
        except Exception as exc:  # noqa: BLE001 - OpenD raises plain Exception on connection errors.
            warnings.append(f"OpenD: {exc}")
            return minutes, daily
        try:
            for symbol in SYMBOLS:
                for name, limit, dest in (("K_1M", 1000, minutes), ("K_DAY", 40, daily)):
                    try:
                        subtype = getattr(ft.SubType, name)
                        ret, msg = ctx.subscribe([symbol], [subtype], subscribe_push=False)
                        if ret != ft.RET_OK:
                            raise ValueError(msg)
                        ret, frame = ctx.get_cur_kline(symbol, limit, getattr(ft.KLType, name), ft.AuType.NONE)
                        if ret != ft.RET_OK:
                            raise ValueError(frame)
                        dest[symbol] = frame_to_bars(frame)
                    except Exception as exc:  # noqa: BLE001 - isolate SDK errors per subscription.
                        warnings.append(f"{symbol} {name}: {exc}")
        finally:
            ctx.close()
    return minutes, daily


def trailing_daily(bars, history, count):
    by_day = {b.day: b for b in bars}
    dates = [d.isoformat() for d in history[-count:]]
    return [by_day[d] for d in dates] if len(dates) == count and all(d in by_day for d in dates) else []


def atr14(bars, history):
    rows = trailing_daily(bars, history, 15)
    if rows:
        value = statistics.mean(max(b.high - b.low, abs(b.high - p.close), abs(b.low - p.close))
                                for p, b in pairwise(rows))
        if value > 0:
            return value
    return None


def vrp20(iv, bars, history):
    rows = trailing_daily(bars, history, 21)
    if rows and iv is not None:
        return iv ** 2 - 252 * statistics.pvariance(math.log(b.close / p.close) for p, b in pairwise(rows))
    return None


def _ah_cache_path():
    return hkex.CACHE / "ah_overnight_cache.json"


def _read_ah_cache(prev_key):
    path = _ah_cache_path()
    if not path.exists():
        return None
    try:
        with hkex.cache_lock(path):
            data = json.loads(path.read_text(encoding="utf-8"))
        val = data.get(prev_key)
        return float(val) if isinstance(val, (int, float)) and math.isfinite(val) else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _write_ah_cache(prev_key, ret_bp):
    path = _ah_cache_path()
    try:
        with hkex.cache_lock(path):
            data = {}
            if path.exists():
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        data = raw
                except (OSError, ValueError):
                    data = {}
            data[prev_key] = round(float(ret_bp), 6)
            keep = sorted(data)[-30:]
            trimmed = {k: data[k] for k in keep}
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as staged:
                tmp = Path(staged.name)
                json.dump(trimmed, staged, separators=(",", ":"))
            try:
                tmp.replace(path)
            finally:
                tmp.unlink(missing_ok=True)
    except OSError:
        pass


def overnight(bars, prev, futures, *, use_cache=False):
    end = prev + hkex.DAY
    prev_key = prev.isoformat()
    if prev_key in hkex.HALF_DAYS:
        return None, None
    night = sorted((b for b in bars if prev_key + " 17:00" <= b.time_key <= str(end) + " 03:00:00"),
                   key=lambda b: b.time_key)
    endpoints = (night[0].time_key[11:16], night[-1].time_key[11:16]) if night else None
    if endpoints in (("17:00", "02:59"), ("17:00", "03:00"), ("17:01", "03:00"), ("17:16", "03:00")):
        ret_bp = (night[-1].close / night[0].open - 1) * 10000
        if use_cache:
            _write_ah_cache(prev_key, ret_bp)
        return ret_bp, "opend_overnight"
    # A final T-1 report normally labels AH as T-2. Reject that stale night.
    if futures.get("ah_session") == prev_key and (futures.get("ah_close") or 0) > 0 and (futures.get("ah_open") or 0) > 0:
        return (futures["ah_close"] / futures["ah_open"] - 1) * 10000, "hsif_overnight"
    if use_cache:
        cached = _read_ah_cache(prev_key)
        if cached is not None:
            return cached, "cached_opend_overnight"
    return None, None


def charm_inputs(chains, day, prev, prev_spot, warnings):
    month, dte = hkex.live_month(day)
    chain = chains.get(month, [])

    def unavailable():
        warnings.add("rollover_day_charm_skipped" if month != hkex.live_month(prev)[0] else "missing_charm_chain")
        return [], None

    interest = {"C": defaultdict(float), "P": defaultdict(float)}
    quoted = {"C": {}, "P": {}}
    for k, side, iv, volume, oi in chain:
        if not k or k <= 0 or not (oi or volume):
            continue
        if oi and oi > 0:
            interest[side][k] += oi
        if iv and iv > 0:
            quoted[side][k] = iv

    weights = {side: {k: oi for k, oi in rows.items() if oi >= 50} for side, rows in interest.items()}
    if not all(weights.values()):
        return unavailable()
    nearby = []
    if prev_spot:
        for surface in quoted.values():
            if surface:
                distance, iv = min((abs(k - prev_spot), iv) for k, iv in surface.items())
                if distance <= .03 * prev_spot:
                    nearby.append(iv)
    fallback = statistics.mean(nearby) if nearby else .22
    if fallback <= .05:
        fallback = .22
    strikes = sorted(weights["C"].keys() | weights["P"].keys())
    legs = []
    for side, sign in (("C", 1), ("P", -1)):
        # V5 fills the union of OI strikes first, then detects percent units per side.
        surface = {k: quoted[side].get(k, fallback) for k in strikes}
        scale = 100 if statistics.median(surface.values()) > 3 else 1
        for k, oi in weights[side].items():
            legs.append((k, sign * oi, max(.08, min(1.5, surface[k] / scale))))
    return legs, dte


def charm_flow(spot, legs, dte):
    if not legs or dte is None:
        return None
    t = max(1, dte) / 252
    total = 0.
    for strike, weight, iv in legs:
        vol_t = iv * math.sqrt(t)
        d1 = math.log(spot / strike) / vol_t + .5 * vol_t
        total += weight * math.exp(-.5 * d1 * d1) * (d1 - vol_t)
    return total / (math.sqrt(2 * math.pi) * 2 * t * sum(abs(w) for _, w, _ in legs))


def variance_ratio(closes):
    if len(closes) != 61:
        return None
    x = list(closes)
    r1 = [10000 * math.log(b / a) for a, b in pairwise(x)]
    r5 = [10000 * math.log(x[i] / x[i - 5]) for i in range(5, 61, 5)]
    one, five = statistics.pvariance(r1), statistics.pvariance(r5)
    return min(3., max(.1, five / (5 * one))) if min(one, five) > 1e-12 else None


# Each leg needs every listed input within its inclusive frozen bounds.
RULES = {
    "S_AX1_vol_pcr": (("t1_hsio_vol_pcr", 1.40, math.inf),),
    "S_AX3_ah_gap": (("hsim_ah_ret_bp", 55., math.inf),),
    "S_AX5_3033_disc": (("ax5_etf3033_prem_bp", -math.inf, -16.),),
    "S_AX4_vrp20": (("ax4_vrp_20d", -math.inf, .002),),
    "S_AX2_dw_div": (("ax2_dw_vs_cbbc_div", .45, math.inf),),
    "L_AX5_roll_lowvr": (("ax5_hsif_roll_chg3d", 5., math.inf), ("ax8_var_ratio_5m", -math.inf, .90)),
    "L_AX2_cbbc_near": (("ax2_cbbc_bull_mag_atr", 0., .80),),
    "L_AX1_charm_lowvr": (("ax1_charm_flow", -.60, math.inf), ("ax8_var_ratio_5m", -math.inf, .90)),
}
def _active_rules(entries):
    return {
        leg: bounds for leg, bounds in RULES.items()
        if leg in entries and entries[leg].gate_status in TRADING_GATES
    }


def signal_metadata(
    symbol,
    leg,
    *,
    entries=None,
    registry_path: Path = DEFAULT_REGISTRY_PATH,
    trigger_time: str | None = None,
    half_day: bool = False,
):
    reg_map = entries if entries is not None else load_hk_index_entries(registry_path, active_only=True)
    entry = reg_map[leg]
    prof = entry.profile_for(symbol)
    long = entry.direction == "long"
    h = entry.horizon
    assert h is not None
    if trigger_time:
        h = resolve_event_horizon(h, trigger_time, close_hhmm="11:59" if half_day else "15:59", half_day=half_day)
    gate_label = GATE["gate_label_cn"] if entry.gate_status == "dev_observation_only" else GATE_LABELS_CN[entry.gate_status]
    return {
        "schema_version": entry.schema_version,
        "gate_status": entry.gate_status,
        "gate_label_cn": gate_label,
        "signal_id": entry.signal_id,
        "name": entry.name,
        "name_cn": entry.name_cn or entry.name,
        "in_portfolio": prof.in_portfolio,
        "portfolio": prof.portfolio or PORTFOLIOS[symbol],
        "direction": "B" if long else "S",
        "direction_label": "LONG" if long else "SHORT",
        "side": 1 if long else -1,
        "grade": prof.grade,
        "horizon": h.to_dict(),
        "horizon_mins": h.target_mins,
        "expected_net_bp": prof.expected_net_bp,
        "hist_win_rate": prof.hist_win_rate,
        "freq_days": entry.freq_days,
        "freq_total_days": entry.freq_total_days,
    }


def matches(bounds, values):
    return all(values.get(key) is not None and lo <= values[key] <= hi for key, lo, hi in bounds)


def preopen_armed(symbol, fixed, min_grade, *, entries=None, registry_path: Path = DEFAULT_REGISTRY_PATH):
    reg_map = entries if entries is not None else load_hk_index_entries(registry_path, active_only=True)
    armed = []
    for leg, bounds in _active_rules(reg_map).items():
        overnight_bounds = [bound for bound in bounds if bound[0] in fixed]
        if not overnight_bounds or not matches(overnight_bounds, fixed):
            continue
        meta = signal_metadata(symbol, leg, entries=reg_map)
        if meta["grade"] >= min_grade:
            waiting = len(overnight_bounds) < len(bounds)
            armed.append({**meta, "status": "waiting_intraday_gate" if waiting else "armed_0945",
                          "status_note": "10:30 起，5m/1m 方差比 ≤ 0.90" if waiting else "09:45 起观察",
                          "feature_values": {key: fixed[key] for key, _, _ in overnight_bounds}})
    return armed


def day_grid(day, half):
    # OpenD HK bars are minute-end stamped. Include lunch close in the rolling history.
    mins = list(range(570, 720 if half else 721))
    if not half:
        mins.extend(range(781, 960))
    return [f"{day} {m // 60:02}:{m % 60:02}:00" for m in mins]


def features(grid, series, daily, history, reports, warnings):
    day = date.fromisoformat(grid[0][:10])
    prev = history[-1]
    cash_daily = daily.get(CASH, [])
    prev_cash = trailing_daily(cash_daily, history, 1)
    cash_atr = atr14(cash_daily, history)
    opt = reports.get("options", {})
    ah, source = overnight(series.get(HSI, {}).values(), prev, reports.get("futures", {}), use_cache=True)
    chains = opt.get("chains", {})
    legs, dte = charm_inputs(chains, day, prev, prev_cash[0].close if prev_cash else None, warnings)
    fixed = {"t1_hsio_vol_pcr": opt.get("pcr"), "hsim_ah_ret_bp": ah, "ah_source": source,
             "ax4_vrp_20d": vrp20(hkex.atm_iv(chains), cash_daily, history),
             "ax5_hsif_roll_chg3d": reports.get("roll_change"), "ax2_dw_vs_cbbc_div": reports.get("divergence")}
    for k, v in fixed.items():
        if v is None and k != "ah_source":
            warnings.add("unavailable: " + k)
    if not prev_cash or not series.get(CASH):
        warnings.add("missing cash HSI HK.800000: Charm / CBBC / RV20 require their cash inputs")
    if reports.get("bull_bins") is None:
        warnings.add("unavailable: T-1 CBBC inventory")
    bins = sorted(((float(k), w) for k, w in (reports.get("bull_bins") or {}).items()),
                  key=lambda pair: -pair[1])
    etfs, techs = series.get(ETF, {}), series.get(TECH, {})
    opening = next((ts for ts in grid[:2] if ts in etfs and ts in techs), None)
    cash_low = math.inf
    sample = None
    closes = deque(maxlen=61)
    panel = {}
    for i, stamp in enumerate(grid):
        f = dict(fixed)
        future = series.get(HSI, {}).get(stamp)
        if future:
            closes.append(future.close)
        else:
            closes.clear()
        f["ax8_var_ratio_5m"] = variance_ratio(closes)
        etf, tech = (series.get(s, {}).get(stamp) for s in (ETF, TECH))
        if etf and tech and opening and opening <= stamp:
            prem = (etf.close / etfs[opening].open - tech.close / techs[opening].open) * 10000
            f["ax5_etf3033_prem_bp"] = max(-200., min(200., prem))
        spot = series.get(CASH, {}).get(stamp)
        if i % 5 == 0:
            sample = charm_flow(spot.close, legs, dte) if spot else None
        if spot:
            f["cash_hsi_px"] = spot.close
            f["ax1_charm_flow"] = sample
            if cash_low is not None and cash_atr:
                cash_low = min(cash_low, spot.low)
                magnet = next((k for k, weight in bins if weight > 0 and k < cash_low), None)
                if magnet is not None:
                    f["ax2_cbbc_bull_mag_atr"] = (spot.close - magnet) / cash_atr
        else:
            cash_low = None  # A missing low (including 09:30 open) could hide a knockout.
        panel[stamp] = f
    if grid[-1][11:16] >= "09:45":
        latest = panel[grid[-1]]
        for key in ("ax5_etf3033_prem_bp", "ax2_cbbc_bull_mag_atr", "ax1_charm_flow"):
            if latest.get(key) is None:
                warnings.add("unavailable: " + key)
        if grid[-1][11:16] >= "10:30" and latest.get("ax8_var_ratio_5m") is None:
            warnings.add("unavailable: ax8_var_ratio_5m")
    return panel, fixed


def instrument(symbol):
    return {**GATE, "inst": symbol, "portfolio": PORTFOLIOS[symbol], "cbbc_eligible": symbol == HSI,
            "cbbc_note": "恒指牛熊证须核对收回价距离" if symbol == HSI else TECH_NOTE}


def reference_atr(symbol, daily, history, series, grid, issues):
    cash = CASH if symbol == HSI else TECH
    raw = atr14(daily.get(cash, []), history)
    if raw is None:
        issues.add(f"{symbol}: missing {cash} T-1 ATR14")
        return None, "unavailable"
    for ts in grid[:2]:
        future = series.get(symbol, {}).get(ts)
        spot = series.get(cash, {}).get(ts)
        if future and spot:
            return raw * future.open / spot.open, "cash_t1_scaled_to_futures"
    return raw, "cash_t1_unscaled"


def daily_signals(symbol, grid, bars, panel, half, atr, atr_source, issues, *, entries=None, registry_path: Path = DEFAULT_REGISTRY_PATH):
    reg_map = entries if entries is not None else load_hk_index_entries(registry_path, active_only=True)
    active_rules = _active_rules(reg_map)
    events = []
    fired = set()
    latest = bars[max(bars)] if bars else None
    last = "11:30" if half else "15:35"
    gaps = []
    for stamp in grid:
        if not "09:45" <= stamp[11:16] <= last:
            continue
        bar = bars.get(stamp)
        if bar is None:
            gaps.append(stamp)
            continue
        values = panel[stamp]
        for leg, bounds in active_rules.items():
            if leg in fired or not matches(bounds, values):
                continue
            fired.add(leg)
            meta = signal_metadata(symbol, leg, entries=reg_map, trigger_time=stamp, half_day=half)
            events.append({**instrument(symbol), **meta, "event_type": "SIGNAL", "date": stamp[:10],
                           "time": stamp, "trigger_px": bar.close, "now_px": latest.close,
                           "now_time": latest.time_key, "now_ret_bp": meta["side"] * (latest.close / bar.close - 1) * 10000,
                           "cash_anchor_px": values.get("cash_hsi_px") if symbol == HSI else None,
                           "atr14_ref": atr, "atr14_ref_source": atr_source,
                           "feature_values": {key: values[key] for key, _, _ in bounds}})
    if gaps:
        issues.add(f"{symbol}: missing {len(gaps)} eligible futures minutes (first {gaps[0]})")
    return events


def summary(events):
    buys = [e["grade"] for e in events if e["direction"] == "B"]
    sells = [e["grade"] for e in events if e["direction"] == "S"]
    return {"b_count": len(buys), "s_count": len(sells),
            "by_grade": dict(sorted(Counter(str(e["grade"]) for e in events).items())),
            "max_b_grade": max(buys, default=None), "max_s_grade": max(sells, default=None),
            "has_conflict": bool(buys and sells)}


def scan(host, port, *, now=None, min_grade=1, registry_path: Path = DEFAULT_REGISTRY_PATH):
    now = (now or datetime.now(HKT)).astimezone(HKT)
    day = now.date()
    half = str(day) in hkex.HALF_DAYS
    reg_map = load_hk_index_entries(registry_path, active_only=True)
    active_rules = _active_rules(reg_map)
    payload = {**GATE, "mode": "hk_index", "date": str(day), "as_of": now.isoformat(timespec="seconds"),
               "half_day": half, "min_grade": min_grade, "t1_date": None, "active_signal_ids": sorted(active_rules),
               "events": [], "instruments": [], "warnings": []}
    if day.year not in (2026, 2027) or not list(hkex.sessions(day, day)):
        payload["warnings"].append("HKEX calendar unavailable" if day.year not in (2026, 2027) else "HKEX closed")
        return payload
    warnings = payload["warnings"]
    history = list(hkex.sessions(min(date(2026, 1, 1), day - timedelta(days=45)), day - hkex.DAY))
    minutes, daily = fetch_quotes(host, port, warnings)
    reports = hkex.load_reports(history, warnings)
    cutoff = _settled_cutoff(now, 1)
    series = {s: {b.time_key: b for b in rows if b.time_key <= cutoff} for s, rows in minutes.items()}
    grid = [stamp for stamp in day_grid(day, half) if stamp <= cutoff]
    issues = set(warnings)
    expected = grid[-1] if grid else None
    for s in SYMBOLS:
        if not trailing_daily(daily.get(s, []), history, 1):
            issues.add(f"{s}: missing T-1 daily")
        if expected and expected not in series.get(s, {}):
            issues.add(f"{s}: missing settled minute {expected}")
    # Even before the first cash minute, publish known T-1 observations.
    panel, fixed = features(grid or day_grid(day, half)[:1], series, daily, history, reports, issues)

    current = panel.get(expected, fixed)
    evaluated = [leg for leg, bounds in active_rules.items() if all(current.get(k) is not None for k, _, _ in bounds)]
    missing = sorted({k for bounds in active_rules.values() for k, _, _ in bounds if current.get(k) is None})
    for symbol in PORTFOLIOS:
        atr, source = reference_atr(symbol, daily, history, series, grid, issues)
        events = daily_signals(symbol, grid, series.get(symbol, {}), panel, half, atr, source, issues, entries=reg_map)
        payload["instruments"].append({**instrument(symbol), "preopen_armed": preopen_armed(symbol, fixed, min_grade, entries=reg_map),
                                       "evaluated_factors": evaluated, "missing_inputs": missing,
                                       "atr14_ref": atr, "atr14_ref_source": source, "summary": summary(events)})
        payload["events"].extend(e for e in events if e["grade"] >= min_grade)
    payload.update(t1_date=str(history[-1]), preopen_features=fixed,
                   features=panel.get(expected, {}), warnings=sorted(issues))
    payload["events"].sort(key=lambda e: e["time"])
    return payload


def format_atr(value, source):
    if value is None:
        return "缺数据"
    unit = "现货点" if source == "cash_t1_unscaled" else "期货点"
    return f"{value:.2f} {unit}"


def direction_cn(event):
    return "B(多)" if event["side"] > 0 else "S(空)"


def format_event(e, *, registry_path: Path = DEFAULT_REGISTRY_PATH):
    atr = format_atr(e["atr14_ref"], e["atr14_ref_source"])
    h_obj = e.get("horizon")
    if h_obj is None and e.get("signal_id"):
        entry = load_hk_index_entries(registry_path, active_only=False).get(e["signal_id"])
        if entry is not None and entry.horizon is not None:
            half = str(e.get("date") or "") in hkex.HALF_DAYS
            h_obj = resolve_event_horizon(
                entry.horizon, str(e.get("time") or "09:45"), close_hhmm="11:59" if half else "15:59", half_day=half
            ).to_dict()
    h_txt = format_horizon(h_obj) if h_obj is not None else str(e.get("valid_window") or "-")
    line = (f"[观察期 G{e['grade']}] {direction_cn(e)} {INDEX_NAMES[e['inst']]} {e['time'][:16]} {e['name_cn']} "
            f"| 预期周期 {h_txt} | 历史预期 {e['expected_net_bp']:+.1f}bp ({e['hist_win_rate']:.0%}) "
            f"| 触发价 {e['trigger_px']:.2f} / 参考ATR {atr}")
    return line if e["cbbc_eligible"] else f"{line} | {TECH_NOTE}"


def format_snapshot(payload):
    lines = [f"[{payload['gate_label_cn']}] {payload['date']}　截至 {payload['as_of'][11:19]} 香港时间　"
             f"T-1 {payload['t1_date'] or '—'}　最低 G{payload['min_grade']}"]
    total_active = len(payload["active_signal_ids"]) if "active_signal_ids" in payload else len(RULES)
    for it in payload["instruments"]:
        symbol = it["inst"]
        counts = it["summary"]
        atr = format_atr(it["atr14_ref"], it["atr14_ref_source"])
        lines.append(f"\n{INDEX_NAMES[symbol]} {symbol}　全日 B {counts['b_count']} / S {counts['s_count']}　"
                     f"已评估 {len(it['evaluated_factors'])}/{total_active}　参考ATR {atr}")
        if not it["cbbc_eligible"]:
            lines.append(it["cbbc_note"])
        for status, label in (("armed_0945", "09:45 就绪"), ("waiting_intraday_gate", "等待盘中条件")):
            names = []
            for a in it["preopen_armed"]:
                if a["status"] == status:
                    note = f"（{a['status_note']}）" if status == "waiting_intraday_gate" else ""
                    names.append(f"G{a['grade']} {a['name_cn']}({a['horizon_mins']}m){note}")
            lines.append(f"  盘前 · {label}　" + ("、".join(names) or "无"))
        events = [e for e in payload["events"] if e["inst"] == symbol]
        if events:
            lines.append("  方向  评级  时间   因子 | 预期周期(交易分钟) | 历史净收益(胜率) | 触发价 → 现价 | 参考ATR")
            for e in events:
                lines.append(f"  {direction_cn(e)} G{e['grade']} {e['time'][11:16]} {e['name_cn']} | {format_horizon(e.get('horizon'))} | "
                             f"{e['expected_net_bp']:+.1f}bp ({e['hist_win_rate']:.0%}) | "
                             f"{e['trigger_px']:.2f} → {e['now_px']:.2f} | {atr}")
        else:
            lines.append("  当前等级范围内无触发")
    if payload.get("notify_error"):
        lines.append("微信推送失败 (notify_error)　" + payload["notify_error"])
    lines.extend("数据提示　" + w for w in payload["warnings"])
    return "\n".join(lines)
