"""Frozen V5 paper observation on settled HK index futures minutes."""
from __future__ import annotations

import math
import statistics
import sys
from collections import deque
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
from itertools import pairwise

from watch import hk_index_sources as hkex
from watch.feeds import (
    HKT,
    _settled_cutoff,
    commit_locked_state,
    frame_to_bars,
    open_opend_context,
)

HSI, HTI, ETF, TECH = SYMBOLS = ("HK.HSImain", "HK.HTImain", "HK.03033", "HK.800700")
CASH = "HK.800000"
GATE = {"gate_status": "dev_observation_only", "gate_label_cn": "观察期 · 恒指 V5"}
TECH_NOTE = "恒科点差过宽，勿买恒科牛熊证，仅作科指期货观察"
PORTFOLIOS = {HSI: "P4_ULTRA_ORTHO_3S_3L", HTI: "P3_DERIV_PURE_LS"}
DEFAULT_STATE = hkex.CACHE / "state.json"
SCALPS = {"S_AX1_vol_pcr", "S_AX5_3033_disc"}


def fetch_quotes(host, port, warnings):
    minutes, daily = {}, {}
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


def overnight(bars, prev, futures, daily_close):
    end = prev + hkex.DAY
    if prev.isoformat() in hkex.HALF_DAYS:
        return None, None
    night = sorted((b for b in bars if str(prev) + " 17:00" <= b.time_key <= str(end) + " 03:00:00"),
                   key=lambda b: b.time_key)
    endpoints = (night[0].time_key[11:16], night[-1].time_key[11:16]) if night else None
    if endpoints in (("17:00", "02:59"), ("17:00", "03:00"), ("17:01", "03:00")):
        return (night[-1].close / night[0].open - 1) * 10000, "opend_overnight"
    # A final T-1 report normally labels AH as T-2. Reject that stale night.
    if futures.get("ah_session") == str(prev) and (futures.get("ah_close") or 0) > 0 and daily_close:
        return (futures["ah_close"] / daily_close - 1) * 10000, "hsif_t1_ah_over_day_close"
    return None, None


def charm_inputs(chains, day, prev, prev_spot, warnings):
    month, dte = hkex.live_month(day)
    chain = chains.get(month, [])

    def unavailable():
        warnings.add("rollover_day_charm_skipped" if month != hkex.live_month(prev)[0] else "missing_charm_chain")
        return [], None

    if not chain:
        return unavailable()
    legs = []
    near = []
    for cp in ("C", "P"):
        quotes = [(abs(k - prev_spot), iv) for k, side, iv, volume, oi in chain
                  if prev_spot and k and side == cp and iv and iv > 0 and (oi or volume)]
        if quotes and min(quotes)[0] <= .03 * prev_spot:
            near.append(min(quotes)[1])
    fallback = statistics.mean(near) if near else None
    for k, cp, iv, _, oi in chain:
        if oi is None:
            return unavailable()
        if oi < 50:
            continue
        vol = iv or fallback
        if not k or not vol or vol <= 0:
            return unavailable()
        legs.append((k, oi if cp == "C" else -oi, max(.08, min(1.5, vol / 100))))
    if not any(w > 0 for _, w, _ in legs) or not any(w < 0 for _, w, _ in legs):
        return unavailable()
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


def triggers(symbol, f):
    def ge(key, limit):
        return f.get(key) is not None and f[key] >= limit

    def le(key, limit):
        return f.get(key) is not None and f[key] <= limit

    low_vr = le("ax8_var_ratio_5m", .90)
    hits = {
        "S_AX1_vol_pcr": ge("t1_hsio_vol_pcr", 1.40),
        "S_AX3_ah_gap": symbol == HSI and ge("hsim_ah_ret_bp", 55.),
        "S_AX5_3033_disc": le("ax5_etf3033_prem_bp", -16.),
        "S_AX4_vrp20": symbol == HTI and le("ax4_vrp_20d", .002),
        "S_AX2_dw_div": symbol == HTI and ge("ax2_dw_vs_cbbc_div", .45),
        "L_AX5_roll_lowvr": low_vr and ge("ax5_hsif_roll_chg3d", 5.),
        "L_AX2_cbbc_near": ge("ax2_cbbc_bull_mag_atr", 0.) and le("ax2_cbbc_bull_mag_atr", .80),
        "L_AX1_charm_lowvr": low_vr and ge("ax1_charm_flow", -.60),
    }
    return [leg for leg, hit in hits.items() if hit]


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
    prev_fut = trailing_daily(daily.get(HSI, []), history, 1)
    cash_atr = atr14(cash_daily, history)
    opt = reports.get("options", {})
    ah, source = overnight(series.get(HSI, {}).values(), prev, reports.get("futures", {}),
                           prev_fut[0].close if prev_fut else None)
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
    series_open = {}
    for s in (ETF, TECH):
        bars = series.get(s, {})
        opening = bars.get(grid[0]) or bars.get(str(day) + " 09:31:00")
        if opening:
            series_open[s] = opening
    cash = series.get(CASH, {})
    # Require the entire prior cash session to eliminate already-knocked-out bins.
    prev_grid = day_grid(prev, str(prev) in hkex.HALF_DAYS)[1:]
    prev_grid.append(str(prev) + (" 12:00:00" if str(prev) in hkex.HALF_DAYS else " 16:00:00"))
    if str(prev) + " 09:30:00" in cash:
        prev_grid.append(str(prev) + " 09:30:00")
    cash_low = min(cash[k].low for k in prev_grid) if all(k in cash for k in prev_grid) else None
    if cash_low is None:
        warnings.add("missing T-1 cash HSI intraday lows: L_AX2_cbbc_near")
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
        if etf and tech and len(series_open) == 2 and all(b.time_key <= stamp for b in series_open.values()):
            prem = (etf.close / series_open[ETF].open - tech.close / series_open[TECH].open) * 10000
            f["ax5_etf3033_prem_bp"] = max(-200., min(200., prem))
        spot = series.get(CASH, {}).get(stamp)
        if i % 5 == 0:
            sample = charm_flow(spot.close, legs, dte) if spot else None
        if spot:
            f["ax1_charm_flow"] = sample
            if cash_low is not None and cash_atr:
                cash_low = min(cash_low, spot.low)
                magnet = next((k for k, weight in bins if weight > 0 and k < cash_low), None)
                if magnet is not None:
                    f["ax2_cbbc_bull_mag_atr"] = (spot.close - magnet) / cash_atr
        elif stamp[11:16] not in ("09:30",):
            cash_low = None  # A missing low could hide a knockout.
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


def levels(card, entry):
    side, atr = card["side"], card["atr14"]
    scalp = card["scalp"]
    card.update(entry_px=entry, hard_stop_px=entry - side * atr * (.35 if scalp else .50),
                fixed_tp_px=entry + side * atr * (.70 if scalp else .80),
                breakeven_trigger_px=None if scalp else entry + side * .40 * atr)
    if card["cbbc_eligible"]:
        dist = max(1000., math.ceil(2.5 * atr / 100) * 100.)
        card.update(min_safe_ko_dist_pts=dist, safe_ko_boundary_px=entry - side * dist)


def entry_card(symbol, stamp, hits, net, price, atr, half):
    side = 1 if net > 0 else -1
    aligned = [leg for leg in hits if leg.startswith("L_") == (side > 0)]
    # Mixed agreeing templates use the tighter scalp risk budget.
    scalp = any(leg in SCALPS for leg in aligned)
    limit = price - side * atr * (.04 if symbol == HSI else .08)
    card = {**instrument(symbol), "date": stamp[:10], "signal_time": stamp,
            "signal_id": "+".join(aligned), "factors": hits, "side": side, "scalp": scalp,
            "atr14": atr, "limit_px": limit, "chase_after_min": 3 if symbol == HSI else 5,
            "status": "pending", "minutes_waited": 0, "locked": False,
            "max_hold_min": 90 if scalp else None, "trail_distance": None if scalp else .35 * atr,
            "eod_flatten_hhmm": "11:55" if half else "15:55", "hard_close_hhmm": "11:59" if half else "15:59"}
    levels(card, limit)
    return card


def step_position(card, bar, events):
    def emit(kind, **extra):
        events.append({**card, "event_type": kind, "time": bar.time_key, **extra})

    side = card["side"]
    best, worst = (bar.high, bar.low) if side > 0 else (bar.low, bar.high)
    passive_fill = False
    if card["status"] == "pending":
        card["minutes_waited"] += 1
        chase = card["minutes_waited"] > card["chase_after_min"]
        limit = card["limit_px"]
        if not chase and side * (worst - limit) >= 0:
            return card
        passive_fill = not chase
        entry = bar.open if chase or side * (bar.open - limit) < 0 else limit
        levels(card, entry)
        card.update(status="open", fill_time=bar.time_key, active_stop_px=card["hard_stop_px"])
        emit("ENTRY_FILL", fill_method="limit" if passive_fill else "timeout_open")

    stamp = bar.time_key[11:16]
    stop = card["active_stop_px"]
    tp = card["fixed_tp_px"]
    if side * (worst - stop) <= 0:
        kind = "HIT_TRAIL_EXIT" if card["locked"] else "HIT_HARD_STOP"
        emit(kind, status="closed", exit_px=bar.open if side * (bar.open - stop) < 0 else stop)
        return None
    if not passive_fill and side * (best - tp) >= 0:
        emit("HIT_FIXED_TP", status="closed", exit_px=bar.open if side * (bar.open - tp) > 0 else tp)
        return None
    if not passive_fill and not card["scalp"] and side * (best - card["breakeven_trigger_px"]) >= 0:
        first_lock = not card["locked"]
        card["locked"] = True
        card["active_stop_px"] = side * max(side * stop, side * card["entry_px"],
                                            side * best - card["trail_distance"])
        if first_lock:
            emit("HIT_BREAKEVEN_LOCK")
    if card["scalp"] and datetime.fromisoformat(bar.time_key) - datetime.fromisoformat(card["fill_time"]) >= timedelta(minutes=90):
        emit("TIME_EXIT_90M", status="closed", exit_px=bar.close)
        return None
    if stamp >= card["eod_flatten_hhmm"] and not card.get("reminded"):
        card["reminded"] = True
        emit("EOD_FLATTEN_REMINDER")
    if stamp >= card["hard_close_hhmm"]:
        emit("EOD_FLAT", status="closed", exit_px=bar.close)
        return None
    return card


def advance(symbol, bars, panel, atr, half, state):
    events = state.setdefault("events", [])
    seen = set(state.get("used", []))
    card = state.get("position")
    for stamp, bar in sorted(bars.items()):
        if stamp <= state.get("through", "") or stamp not in panel:
            continue
        state["through"] = stamp
        if card:
            card = step_position(card, bar, events)
        if not "09:45" <= stamp[11:16] <= ("11:30" if half else "15:35") or atr is None:
            continue
        hits = [s for s in triggers(symbol, panel[stamp]) if s not in seen]
        seen.update(hits)  # Only the first hit per leg/day counts, including suppressed hits.
        if not hits:
            continue
        net = sum(1 if s.startswith("L_") else -1 for s in hits)
        if not net:
            events.append({**instrument(symbol), "date": stamp[:10], "time": stamp,
                           "signal_id": "+".join(hits), "event_type": "CONFLICT", "conflict_cancelled": True})
        elif card is None:
            card = entry_card(symbol, stamp, hits, net, bar.close, atr, half)
            events.append({**card, "event_type": "ENTRY_SIGNAL", "time": stamp,
                           "features": panel[stamp]})
    state.update(position=card, used=sorted(seen))


def scan(host, port, state_file="", now=None):
    now = (now or datetime.now(HKT)).astimezone(HKT)
    day = now.date()
    half = str(day) in hkex.HALF_DAYS
    payload = {**GATE, "mode": "hk_index", "date": str(day), "as_of": now.isoformat(timespec="seconds"),
               "half_day": half, "events": [], "instruments": [], "warnings": []}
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

    def update(state):
        book = state.setdefault("hk_index", {})
        if book.get("date", "") > str(day):
            issues.add("newer state already committed")
            return
        if book.get("date") != str(day):
            book.clear()
            book["date"] = str(day)
        for symbol in PORTFOLIOS:
            current = book.setdefault(symbol, {})
            atr = atr14(daily.get(symbol, []), history)
            if atr is None:
                issues.add(f"{symbol}: missing T-1 ATR14")
            bars = series.get(symbol, {})
            if expected and expected in bars:
                # Stop at a data gap; a later poll can recover the missing bar.
                replay = {}
                for ts in grid:
                    if ts < str(day) + " 09:45" or ts <= current.get("through", ""):
                        continue
                    if ts not in bars:
                        issues.add(f"{symbol}: incomplete position history at {ts}")
                        break
                    replay[ts] = bars[ts]
                advance(symbol, replay, panel, atr, half, current)
            card = current.get("position")
            if card and expected and expected[11:16] >= card["eod_flatten_hhmm"]:
                # The clock deadline survives an outage. Never invent an execution price.
                if not card.get("reminded"):
                    card["reminded"] = True
                    current["events"].append({**card, "event_type": "EOD_FLATTEN_REMINDER",
                                              "time": f"{day} {card['eod_flatten_hhmm']}:00"})
                if expected[11:16] >= card["hard_close_hhmm"]:
                    current["events"].append({**card, "event_type": "EOD_FLAT", "status": "closed",
                                              "time": f"{day} {card['hard_close_hhmm']}:00",
                                              "exit_px": None, "reason": "missing_settled_exit_bar"})
                    current.update(position=None, through=expected)
                    issues.add(f"{symbol}: EOD deadline reached, exit price unknown")
            payload["instruments"].append({**instrument(symbol), "event_type": "PREOPEN_ARMED",
                                           "armed_factors": triggers(symbol, fixed),
                                           "atr14": atr, "through": current.get("through"),
                                           "position": current.get("position")})
            payload["events"].extend(current.get("events", []))

    commit_locked_state(state_file, update)
    payload.update(t1_date=str(history[-1]), preopen_features=fixed,
                   features=panel.get(expected, {}), warnings=sorted(issues))
    payload["events"].sort(key=lambda e: e["time"])
    return payload


EVENT_CN = {"ENTRY_SIGNAL": "挂单观察", "ENTRY_FILL": "模拟成交", "CONFLICT": "多空抵消",
            "HIT_HARD_STOP": "触及硬止损", "HIT_FIXED_TP": "触及固定止盈", "HIT_BREAKEVEN_LOCK": "锁保本",
            "HIT_TRAIL_EXIT": "移动止盈离场", "TIME_EXIT_90M": "90分钟到期", "EOD_FLATTEN_REMINDER": "收市平仓提醒",
            "EOD_FLAT": "收市平仓"}


def format_event(e):
    label = EVENT_CN[e["event_type"]]
    line = f"{e['gate_label_cn']} · {e['time'][11:16]} {e['inst']} {label}"
    if e.get("side"):
        direction = "多" if e["side"] > 0 else "空"
        line += (f" {direction}｜入场 {e['entry_px']:.2f}　止损 {e['hard_stop_px']:.2f}"
                 f"　固定止盈 {e['fixed_tp_px']:.2f}")
        if e["event_type"] == "ENTRY_SIGNAL":
            line += f"　回撤限价 {e['limit_px']:.2f} 等{e['chase_after_min']}分钟，超时按下一根开盘模拟"
            line += "　最长90分钟" if e["scalp"] else f"　{e['eod_flatten_hhmm']} 提醒平仓"
        if e.get("breakeven_trigger_px") is not None:
            line += f"　保本触发 {e['breakeven_trigger_px']:.2f}　跟踪 {e['trail_distance']:.2f}点"
        if e.get("active_stop_px") is not None:
            line += f"　当前止损 {e['active_stop_px']:.2f}"
        if e.get("reason") == "missing_settled_exit_bar":
            line += "　收市行情缺失，离场价未知"
        if e.get("exit_px") is not None:
            line += f"　离场 {e['exit_px']:.2f}"
        if e["cbbc_eligible"]:
            bound = "牛证收回价须≤" if direction == "多" else "熊证收回价须≥"
            line += f"　{bound}{e['safe_ko_boundary_px']:.2f}"
        else:
            line += "　" + TECH_NOTE
    return line


def format_snapshot(payload):
    lines = [f"[观察期 · 恒指 V5] {payload['as_of']}"]
    for it in payload["instruments"]:
        status = (it.get("position") or {}).get("status")
        label = {"pending": "等待模拟成交", "open": "模拟持仓"}.get(status, "空仓观察")
        armed = "、".join(it["armed_factors"]) or "无"
        lines.append(f"{it['inst']} {label}　盘前达标 {armed}　{it['cbbc_note']}")
    lines.extend(format_event(e) for e in payload["events"])
    lines.extend("数据提示　" + w for w in payload["warnings"])
    return "\n".join(lines)
