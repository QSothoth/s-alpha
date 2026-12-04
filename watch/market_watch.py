#!/usr/bin/env python3
"""Unified read-only market watch (HK / US / CN): live + offline + universe scan.

Bridges offline research (`watch/signals_registry.json`) with live watching:
- Approved blind-tested white-box signals (full-day causal 1m scan + T-1 watchlist)
- Unverified multi-timeframe structure radar (W36 `mtf_radar`, all 3 markets)
- Optional legacy 1m SMC structure marks (`--with-legacy-1m`)
Read-only: zero order placement, zero OpenD history-kline quota.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
import re
import sys
import time
from typing import Any, Mapping, Sequence

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from studies.signal_lab.signal_spec import SignalSpec, evaluate_signal_scalar, load_signals_json, validate_signal_spec
from studies.signal_lab.sources import (
    DEFAULT_CACHE_DIR, DEFAULT_DATA_ROOT, DEV_DQE_FILENAME, _index_daily_stats, _index_intraday_ret_open,
    build_daily_features_for_symbol, build_flow_and_vol_features, build_hkex_option_features_for_symbol, compute_non_repainting_intraday_features,
)
from watch import hk_index_live, hk_index_sources, mtf_radar, smc_watch
from watch.feeds import (
    Bar, OPEND_SUB_BUDGET, _now_in, _settled_cutoff, build_hk_live_bars, canonical_code, commit_locked_state,
    fetch_live_holdings, fetch_opend_inputs, fetch_tencent_inputs, frame_to_bars, get_profile, infer_market,
    load_hk_universe_symbols, load_hkex_dqe_live, open_opend_context, tencent_symbol,
)
from watch.minute_flow.live_feed import query_live_feed, wire_to_bars
from watch.registry import (
    DEFAULT_REGISTRY_PATH, FactorEntry, GATE_LABELS_CN, evaluate_t1_precheck,
    filter_active_expr_entries, find_structure_entry, format_horizon, load_registry,
    publish_from_study_json, resolve_event_horizon, study_item_to_factor_entry,
)


def available_sources(symbol: str, *, has_intraday: bool, has_daily: bool, has_hkex_options: bool, has_opend_flow: bool, has_opend_vol: bool) -> frozenset[str]:
    return frozenset(n for ok, n in ((has_intraday, "intraday_bars"), (has_daily, "daily_bars"), (has_hkex_options, "hkex_options"), (has_opend_flow, "opend_flow"), (has_opend_vol, "opend_vol")) if ok)


def evaluate_symbol_snapshot(
    symbol: str, features: Mapping[str, float], avail_sources: frozenset[str],
    catalog: Sequence[tuple[SignalSpec, Mapping[str, Any]]], *, as_of: str = "", min_grade: int = 1, include_observation: bool = False,
) -> dict[str, Any]:
    loaded, skipped, active = [], [], []
    for spec, meta in catalog:
        validate_signal_spec(spec)
        grade = int(meta.get("best_grade", meta.get("grade", 0)) or 0)
        status = str(meta.get("status") or meta.get("gate_status") or "missing_status")
        if (status == "dev_observation_only" and not include_observation) or (status != "approved" and status != "dev_observation_only"):
            skipped.append({"signal_id": spec.signal_id, "name": spec.name, "reason": status, "missing_sources": []})
            continue
        if grade < min_grade:
            skipped.append({"signal_id": spec.signal_id, "name": spec.name, "reason": f"grade<{min_grade} ({grade})", "missing_sources": []})
            continue
        missing = sorted(set(spec.sources) - set(avail_sources))
        if missing:
            skipped.append({"signal_id": spec.signal_id, "name": spec.name, "reason": "missing_sources", "missing_sources": missing})
            continue
        loaded.append(spec.signal_id)
        val, reason = evaluate_signal_scalar(spec, features, avail_sources)
        if val != 0:
            h_obj = meta.get("horizon") if isinstance(meta.get("horizon"), Mapping) else None
            active.append({
                "signal_id": spec.signal_id, "name": spec.name, "direction": val,
                "direction_label": "LONG" if val > 0 else "SHORT", "trigger_reason": reason,
                "gate_status": status, "grade": grade, "grade_label": str(meta.get("grade_label") or "final_grade"),
                "board": str(meta.get("best_board") or meta.get("board") or ""),
                "horizon": dict(h_obj) if h_obj is not None else None,
                "horizon_mins": int(h_obj["target_mins"]) if h_obj is not None and "target_mins" in h_obj else None,
                "expected_net_bp": meta.get("expected_net_bp"),
                "hist_win_rate": meta.get("hist_win_rate"),
            })
    return {"symbol": symbol, "as_of": as_of, "available_sources": sorted(avail_sources), "loaded_signals": loaded, "skipped_signals": skipped, "active_signals": active}


def scan_day_intraday_signals(
    symbol: str,
    day_bars: Sequence[Bar],
    base_features: Mapping[str, float],
    avail_sources: frozenset[str],
    entries: Sequence[FactorEntry],
    *,
    hsi_intra_day: Mapping[str, float] | None = None,
    hst_intra_day: Mapping[str, float] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Scan every completed 1m bar of one day causally (fixes close-only miss bug)."""
    triggers, skipped, prequalified = [], [], []
    specs: list[tuple[FactorEntry, SignalSpec]] = []
    avail_t1 = avail_sources - {"intraday_bars"}
    for e in entries:
        missing = sorted(set(e.sources) - set(avail_sources))
        if missing:
            skipped.append({"signal_id": e.signal_id, "name": e.name, "reason": "missing_sources", "missing_sources": missing})
            continue
        if e.spec_dict and evaluate_t1_precheck(e, base_features, avail_t1):
            prequalified.append(e.signal_id)
            specs.append((e, SignalSpec.from_dict(e.spec_dict)))
    if not day_bars or not specs:
        return triggers, skipped, prequalified

    tks = [b.time_key for b in day_bars]
    hsi_d, hst_d = hsi_intra_day or {}, hst_intra_day or {}
    imap = compute_non_repainting_intraday_features(
        tks,
        np.array([b.open for b in day_bars], dtype=np.float64),
        np.array([b.high for b in day_bars], dtype=np.float64),
        np.array([b.low for b in day_bars], dtype=np.float64),
        np.array([b.close for b in day_bars], dtype=np.float64),
        np.array([b.volume for b in day_bars], dtype=np.float64),
        np.array([hsi_d.get(tk[11:16], float("nan")) for tk in tks], dtype=np.float64),
        np.array([hst_d.get(tk[11:16], float("nan")) for tk in tks], dtype=np.float64),
        prev_close=base_features.get("d1_prev_close"),
    )
    fired_ids: set[str] = set()
    eod_px = day_bars[-1].close
    used = set().union(*(validate_signal_spec(spec) for _, spec in specs))
    intraday_columns = [(k, imap[k]) for k in used if k in imap]
    feats = dict(base_features)
    for i, tk in enumerate(tks):
        if len(fired_ids) == len(specs):
            break
        for k, arr in intraday_columns:
            feats[k] = float(arr[i])
        for entry, spec in specs:
            if entry.signal_id in fired_ids:
                continue
            val, reason = evaluate_signal_scalar(spec, feats, avail_sources)
            if val != 0:
                fired_ids.add(entry.signal_id)
                px, sgn = day_bars[i].close, (1.0 if val > 0 else -1.0)
                is_half = tk[:10] in hk_index_sources.HALF_DAYS
                resolved_h = (
                    resolve_event_horizon(entry.horizon, tk, close_hhmm="12:00" if is_half else "16:00", half_day=is_half)
                    if entry.horizon is not None else None
                )
                horizon_capped = bool(
                    entry.horizon is not None and resolved_h is not None
                    and entry.horizon.exit_mode == "fixed_mins"
                    and resolved_h.target_mins < entry.horizon.target_mins
                )
                triggers.append({
                    "schema_version": entry.schema_version,
                    "symbol": symbol, "date": tk[:10], "time": tk, "signal_id": entry.signal_id,
                    "name": entry.name, "signal_name_cn": entry.name_cn or entry.name,
                    "direction": val, "direction_label": "LONG" if val > 0 else "SHORT",
                    "gate_status": entry.gate_status, "grade": entry.grade, "board": entry.board,
                    "horizon": resolved_h.to_dict() if resolved_h is not None else None,
                    "horizon_mins": resolved_h.target_mins if resolved_h is not None else None,
                    "stats_horizon_mins": entry.horizon.target_mins if entry.horizon is not None else None,
                    "expected_net_bp": None if horizon_capped else entry.expected_net_bp,
                    "hist_win_rate": None if horizon_capped else entry.hist_win_rate,
                    "trigger_px": px, "day_end_px": eod_px,
                    "day_ret": round(sgn * (eod_px / px - 1.0), 5), "trigger_reason": reason,
                })
    return triggers, skipped, prequalified


def _bars_to_daily_rows(bars: Sequence[Bar]) -> list[dict[str, str]]:
    return [{"time_key": b.day, "open": str(b.open), "high": str(b.high), "low": str(b.low), "close": str(b.close), "volume": str(b.volume)} for b in bars]


def _index_daily_from_bars(bars: Sequence[Bar]) -> dict[str, dict[str, float]]:
    closes = [b.close for b in bars]
    return {
        b.day: {
            "close": closes[i],
            "ret_1d": (closes[i] / closes[i - 1] - 1.0) if (i >= 1 and closes[i - 1] > 0) else float("nan"),
            "ret_5d": (closes[i] / closes[i - 5] - 1.0) if (i >= 5 and closes[i - 5] > 0) else float("nan"),
        }
        for i, b in enumerate(bars)
    }


def _index_intra_from_bars(bars: Sequence[Bar]) -> dict[str, dict[str, float]]:
    by_day: dict[str, list[Bar]] = {}
    for b in bars:
        if b.time_key[11:16] >= "09:31":
            by_day.setdefault(b.day, []).append(b)
    return {
        d: {b.time_key[11:16]: (b.close / seq[0].open - 1.0) if seq[0].open > 0 else float("nan") for b in seq}
        for d, seq in by_day.items() if seq and seq[0].time_key == f"{d} 09:31:00"
    }


def _has_exact_t1_daily(sym_days: set[str], cal_dates: Sequence[str], target_day: str) -> bool:
    try:
        idx = cal_dates.index(target_day)
    except ValueError:
        return False
    return idx >= 1 and cal_dates[idx - 1] in sym_days


def _is_equity_code(code: str) -> bool:
    up = canonical_code(code)
    if re.fullmatch(r"HK\.\d{5}", up):
        return int(up[3:]) < 10000
    return bool(re.fullmatch(r"US\.[A-Z][A-Z0-9\.-]*", up) and not re.search(r"\d{6}[CP]\d+", up)) or bool(tencent_symbol(up))


def _build_hk_context_from_bars(
    hsi_d_bars: Sequence[Bar], hst_d_bars: Sequence[Bar],
    hsi_1m_bars: Sequence[Bar], hst_1m_bars: Sequence[Bar], days: int,
):
    cutoff_1m = _settled_cutoff(_now_in(get_profile("HK")), 1)
    hsi_d = _index_daily_from_bars(hsi_d_bars)
    hst_d = _index_daily_from_bars(hst_d_bars)
    hsi_i = _index_intra_from_bars([b for b in hsi_1m_bars if b.time_key <= cutoff_1m])
    hst_i = _index_intra_from_bars([b for b in hst_1m_bars if b.time_key <= cutoff_1m])
    cal_dates = sorted(hsi_d.keys())
    target_days = cal_dates[-max(1, days):]
    # Fetch >=16 prior sessions so 15-session causal rolling option baselines are always full on cold cache
    raw_dqe, fb_map = load_hkex_dqe_live(cal_dates[-(max(1, days) + 16):]) if cal_dates else ({}, {})
    return hsi_d, hst_d, hsi_i, hst_i, cal_dates, target_days, raw_dqe, fb_map, cutoff_1m


def _load_hk_live_context(ctx, ft, days: int):
    r_hd, df_hd = ctx.get_cur_kline("HK.800000", 120, ft.KLType.K_DAY, ft.AuType.QFQ)
    r_td, df_td = ctx.get_cur_kline("HK.800700", 120, ft.KLType.K_DAY, ft.AuType.QFQ)
    r_hi, df_hi = ctx.get_cur_kline("HK.800000", 1000, ft.KLType.K_1M, ft.AuType.QFQ)
    r_ti, df_ti = ctx.get_cur_kline("HK.800700", 1000, ft.KLType.K_1M, ft.AuType.QFQ)
    return _build_hk_context_from_bars(
        frame_to_bars(df_hd) if r_hd == ft.RET_OK else [],
        frame_to_bars(df_td) if r_td == ft.RET_OK else [],
        frame_to_bars(df_hi) if r_hi == ft.RET_OK else [],
        frame_to_bars(df_ti) if r_ti == ft.RET_OK else [],
        days,
    )


def _query_minute_flow_bars(symbols: Sequence[str], *, days: int = 1, include_index: bool = False) -> dict[str, Any] | None:
    resp = query_live_feed({
        "op": "bars",
        "symbols": list(dict.fromkeys(symbols)),
        "num_1m": 1000 if days > 1 else 400,
        "include_daily": True,
        "include_index": include_index,
    }, require_response=True)
    if not resp or resp.get("day") != _now_in(get_profile("HK")).strftime("%Y-%m-%d"):
        return None
    return resp


def _run_hk_universe_scan_from_minute_flow(active_expr: Sequence[FactorEntry], days: int) -> dict[str, Any] | None:
    snap = query_live_feed({"op": "universe_snapshot", "days": days}, require_response=True)
    today_hk = _now_in(get_profile("HK")).strftime("%Y-%m-%d")
    if not snap or snap.get("day") != today_hk or not snap.get("cal_dates"):
        return None
    d1_raw = snap.get("d1_bars") or {}
    idx_1m_raw = snap.get("index_1m") or {}
    hsi_d, hst_d, hsi_i, hst_i, cal_dates, target_days, raw_dqe, fb_map, cutoff_1m = _build_hk_context_from_bars(
        wire_to_bars(d1_raw.get("HK.800000", [])),
        wire_to_bars(d1_raw.get("HK.800700", [])),
        wire_to_bars(idx_1m_raw.get("HK.800000", [])),
        wire_to_bars(idx_1m_raw.get("HK.800700", [])),
        days,
    )
    if not cal_dates:
        return None
    syms = list(snap.get("symbols") or [])
    name_map = dict(snap.get("names") or {})
    cached_1m = snap.get("bars_1m") or {}
    prequal_days: dict[str, set[str]] = {}
    prequal_today: list[dict[str, Any]] = []
    sym_d1: dict[str, dict[str, Any]] = {}
    sym_d_days: dict[str, set[str]] = {}
    sym_opt: dict[str, dict[str, Any]] = {}
    loaded_count = 0
    warnings: list[str] = []
    for sym in syms:
        d_bars = wire_to_bars(d1_raw.get(sym, []))
        if d_bars:
            loaded_count += 1
        d_set = {b.day for b in d_bars}
        d1_f = build_daily_features_for_symbol(_bars_to_daily_rows(d_bars), hsi_d, hst_d, {}, target_days)[0] if d_bars else {}
        opt_f = build_hkex_option_features_for_symbol(raw_dqe.get(sym, {}), fb_map.get(sym, {}), cal_dates)
        sym_d1[sym], sym_d_days[sym], sym_opt[sym] = d1_f, d_set, opt_f
        for d in target_days:
            base, avail_t1 = {}, set()
            if d in d1_f and _has_exact_t1_daily(d_set, cal_dates, d):
                base.update(d1_f[d]); avail_t1.add("daily_bars")
            if d in opt_f:
                base.update(opt_f[d]); avail_t1.add("hkex_options")
            matched = [e.signal_id for e in active_expr if evaluate_t1_precheck(e, base, frozenset(avail_t1))]
            if matched:
                prequal_days.setdefault(sym, set()).add(d)
                if d == target_days[-1]:
                    prequal_today.append({"symbol": sym, "name": name_map.get(sym, ""), "signals": matched})

    all_cands = sorted(prequal_days.keys())
    need_pull = [s for s in all_cands if days > 1 or s not in cached_1m]
    if need_pull:
        extra = query_live_feed({"op": "bars", "symbols": need_pull, "num_1m": 1000 if days > 1 else 400, "include_daily": False}, require_response=True)
        if extra and isinstance(extra.get("bars_1m"), dict):
            cached_1m = {**cached_1m, **extra["bars_1m"]}

    triggers: list[dict[str, Any]] = []
    for sym in all_cands:
        raw_1m = cached_1m.get(sym)
        if not raw_1m:
            continue
        settled = [b for b in wire_to_bars(raw_1m) if b.time_key <= cutoff_1m]
        trigs, _, _ = _scan_hk_symbol_days(
            sym, sorted(prequal_days[sym]), settled, sym_d_days[sym], cal_dates,
            sym_d1[sym], sym_opt[sym], hsi_i, hst_i, active_expr, name_cn=name_map.get(sym, ""), warnings=warnings,
        )
        triggers.extend(trigs)
    triggers.sort(key=lambda x: (x["time"], x["symbol"]))
    return {
        "mode": "universe_scan", "market": "HK", "data_source": "minute_flow_live",
        "ts_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "dates": target_days, "universe_loaded": loaded_count, "prequalified_count": len(prequal_days),
        "stage2_budget": len(all_cands), "subscription_budget_truncated": False,
        "unevaluated_candidates": [], "triggers": triggers, "prequalified_today": prequal_today,
        "warnings": warnings,
    }


def _resolve_holding_codes(ctx, ft, host: str, port: int) -> tuple[list[str], dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    positions = fetch_live_holdings(host=host, port=port)
    if not positions:
        return [], {}, []
    owner_map: dict[str, str] = {}
    deriv_codes: set[str] = set()
    try:
        ret, df = ctx.get_market_snapshot([p["code"] for p in positions])
        if ret == ft.RET_OK and df is not None:
            for _, r in df.iterrows():
                code = canonical_code(str(r.get("code") or ""))
                if r.get("wrt_valid") is True or r.get("option_valid") is True:
                    deriv_codes.add(code)
                owner = str(r.get("stock_owner") or r.get("option_stock_owner") or r.get("wrt_stock_owner") or "")
                if owner and owner not in ("N/A", "nan", "None"):
                    owner_map[code] = canonical_code(owner)
    except Exception:
        pass
    by_und, unresolved = {}, []
    for p in positions:
        raw_c = canonical_code(p["code"])
        und = owner_map.get(raw_c) or (raw_c if (_is_equity_code(raw_c) and raw_c not in deriv_codes) else "")
        if und:
            by_und.setdefault(und, []).append(p)
        else:
            unresolved.append({"code": raw_c, "name": p.get("name", ""), "reason": "derivative_owner_unresolved"})
    return sorted(by_und.keys()), by_und, unresolved


def _scan_hk_symbol_days(
    code: str,
    target_days: Sequence[str],
    bars_1m: Sequence[Bar],
    sym_daily_days: set[str],
    cal_dates: Sequence[str],
    d1_feats: Mapping[str, Mapping[str, float]],
    opt_feats: Mapping[str, Mapping[str, float]],
    hsi_i: Mapping[str, Mapping[str, float]],
    hst_i: Mapping[str, Mapping[str, float]],
    active_expr: Sequence[FactorEntry],
    *,
    cur_px: float | None = None,
    name_cn: str = "",
    warnings: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    by_day: dict[str, list[Bar]] = {}
    for b in bars_1m:
        by_day.setdefault(b.day, []).append(b)
    px_now = cur_px if cur_px is not None else (bars_1m[-1].close if bars_1m else None)
    all_trigs, last_skipped, last_preq = [], [], []
    for d in target_days:
        base: dict[str, float] = {}
        avail: set[str] = set()
        if d in d1_feats and _has_exact_t1_daily(sym_daily_days, cal_dates, d):
            base.update(d1_feats[d]); avail.add("daily_bars")
        if d in opt_feats:
            base.update(opt_feats[d]); avail.add("hkex_options")
        db = [b for b in by_day.get(d, []) if b.time_key[11:16] >= "09:31"]
        if db and db[0].time_key == f"{d} 09:31:00":
            avail.add("intraday_bars")
        elif db and warnings is not None:
            warnings.append(f"truncated_intraday:{d}")
            db = []
        trigs, sk, preq = scan_day_intraday_signals(code, db, base, frozenset(avail), active_expr, hsi_intra_day=hsi_i.get(d), hst_intra_day=hst_i.get(d))
        for t in trigs:
            if name_cn:
                t["name_cn"] = name_cn
            t["now_px"] = px_now
            if px_now:
                t["now_ret"] = round((1.0 if t["direction"] > 0 else -1.0) * (px_now / t["trigger_px"] - 1.0), 5)
            all_trigs.append(t)
        if d == target_days[-1]:
            last_skipped, last_preq = sk, preq
    return all_trigs, last_skipped, last_preq


def run_watchlist_live(
    codes: Sequence[str], *, registry_path: Path = DEFAULT_REGISTRY_PATH, days: int = 1,
    with_legacy_1m: bool = False, from_holdings: bool = False, host: str = "127.0.0.1", port: int = 11111, min_grade: int = 1,
) -> dict[str, Any]:
    entries = load_registry(registry_path)
    holding_map: dict[str, list[dict[str, Any]]] = {}
    unresolved_holdings: list[dict[str, Any]] = []
    norm_codes = [canonical_code(c) for c in codes]
    hk_radar_enabled = find_structure_entry(entries, "builtin_mtf_radar", "HK")[0] is not None
    hk_init = [c for c in norm_codes if infer_market(c) == "HK"]
    mf_bars_1m: dict[str, list[Bar]] = {}
    mf_d1_bars: dict[str, list[Bar]] = {}
    mf_hk_ctx = None
    name_map: dict[str, str] = {}
    mf_active = False

    def _merge_mf(syms: Sequence[str], *, need_index: bool) -> None:
        nonlocal mf_hk_ctx, mf_active
        resp = _query_minute_flow_bars(syms, days=days, include_index=need_index)
        if not resp:
            return
        mf_active = True
        name_map.update(resp.get("names") or {})
        for s, raw in (resp.get("bars_1m") or {}).items():
            mf_bars_1m[s] = wire_to_bars(raw)
        for s, raw in (resp.get("d1_bars") or {}).items():
            mf_d1_bars[s] = wire_to_bars(raw)
        if need_index and resp.get("index_d1") and resp.get("index_1m"):
            mf_hk_ctx = _build_hk_context_from_bars(
                wire_to_bars(resp["index_d1"].get("HK.800000", [])),
                wire_to_bars(resp["index_d1"].get("HK.800700", [])),
                wire_to_bars(resp["index_1m"].get("HK.800000", [])),
                wire_to_bars(resp["index_1m"].get("HK.800700", [])),
                days,
            )

    if hk_init or from_holdings:
        _merge_mf(hk_init, need_index=True)

    mf_covered = set(mf_bars_1m.keys())
    us_or_uncovered_hk = [c for c in norm_codes if infer_market(c) == "US" or (infer_market(c) == "HK" and c not in mf_covered)]
    hk_only_5m = [c for c in norm_codes if c in mf_covered and hk_radar_enabled]
    need_opend = from_holdings or bool(us_or_uncovered_hk) or bool(hk_only_5m)
    ctx = ft = None
    try:
        if need_opend:
            init_full = list(us_or_uncovered_hk)
            if (any(infer_market(c) == "HK" for c in init_full) or from_holdings) and mf_hk_ctx is None:
                init_full = list(dict.fromkeys(init_full + ["HK.800000", "HK.800700"]))
            if init_full:
                ctx, ft = open_opend_context(init_full, host, port, sub_types=("K_5M", "K_1M", "K_DAY"))
            else:
                ctx, ft = open_opend_context(hk_only_5m, host, port, sub_types=("K_5M",))
            if hk_only_5m and init_full:
                for i in range(0, len(hk_only_5m), 100):
                    ctx.subscribe(hk_only_5m[i:i + 100], [ft.SubType.K_5M], subscribe_push=False)
            if from_holdings:
                h_codes, holding_map, unresolved_holdings = _resolve_holding_codes(ctx, ft, host, port)
                norm_codes = list(dict.fromkeys(norm_codes + h_codes))
                new_hk = [c for c in h_codes if infer_market(c) == "HK" and c not in mf_covered]
                if mf_active and new_hk:
                    _merge_mf(new_hk, need_index=mf_hk_ctx is None)
                    mf_covered = set(mf_bars_1m.keys())
                extra_5m_only = [c for c in h_codes if c in mf_covered and hk_radar_enabled and c not in hk_only_5m]
                for i in range(0, len(extra_5m_only), 100):
                    ctx.subscribe(extra_5m_only[i:i + 100], [ft.SubType.K_5M], subscribe_push=False)
                extra = [c for c in norm_codes if infer_market(c) in ("HK", "US") and c not in init_full and c not in mf_covered]
                for i in range(0, len(extra), 100):
                    ctx.subscribe(extra[i:i + 100], [ft.SubType.K_5M, ft.SubType.K_DAY], subscribe_push=False)
                    hk_ex = [c for c in extra[i:i + 100] if infer_market(c) == "HK"]
                    if hk_ex:
                        ctx.subscribe(hk_ex, [ft.SubType.K_1M], subscribe_push=False)
            for mkt_enum in (ft.Market.HK, ft.Market.US):
                r_i, df_i = ctx.get_stock_basicinfo(mkt_enum, ft.SecurityType.STOCK)
                if r_i == ft.RET_OK and df_i is not None:
                    name_map.update(dict(zip(df_i["code"], df_i["name"])))

        hk_ctx = mf_hk_ctx
        if hk_ctx is None and ctx is not None and any(infer_market(c) == "HK" for c in norm_codes):
            hk_ctx = _load_hk_live_context(ctx, ft, days)
        items: list[dict[str, Any]] = []
        for code in norm_codes:
            mkt = infer_market(code)
            prof, warns = get_profile(mkt), []
            active_expr, skipped_expr = filter_active_expr_entries(entries, mkt, min_grade=min_grade)
            radar_entry, radar_skip = find_structure_entry(entries, "builtin_mtf_radar", mkt)
            legacy_entry, legacy_skip = find_structure_entry(entries, "builtin_legacy_1m", mkt)
            sk_init = list(skipped_expr)
            if radar_skip:
                sk_init.append(radar_skip)
            if with_legacy_1m and legacy_skip:
                sk_init.append(legacy_skip)
            rec: dict[str, Any] = {
                "symbol": code, "name": name_map.get(code, ""), "market": mkt,
                "holdings": holding_map.get(code, []), "approved_pool_count": len(active_expr),
                "radar": None, "approved_triggers": [], "prequalified_today": [],
                "legacy_1m": None, "skipped_signals": sk_init, "warnings": warns,
            }
            if mkt != "HK" and active_expr:
                for e in active_expr:
                    rec["skipped_signals"].append({"signal_id": e.signal_id, "name": e.name, "reason": "live_eval_unsupported_for_market", "missing_sources": []})
            try:
                snap = None
                if mkt == "CN":
                    d1, m60, m15 = fetch_tencent_inputs(code, warnings=warns)
                    if radar_entry is not None:
                        snap = mtf_radar.evaluate_snapshot(low_bars=m15, mid_bars=m60, daily_bars=d1, profile=prof, code=code)
                    if with_legacy_1m and legacy_entry is not None:
                        _, _, m1 = fetch_tencent_inputs(code, need_m1=True)
                        if m1:
                            ld = m1[-1].day
                            ms, _ = smc_watch.marks([(b.time_key, b.open, b.high, b.low, b.close, b.volume) for b in m1 if b.day == ld], tick=smc_watch.a_tick)
                            rec["legacy_1m"] = {"gate_status": legacy_entry.gate_status, "marks": ms[-5:]}
                else:
                    if mkt == "HK" and code in mf_covered:
                        c1 = _settled_cutoff(_now_in(prof), 1)
                        d1 = mf_d1_bars.get(code, [])
                        k1m = [b for b in mf_bars_1m.get(code, []) if b.time_key <= c1]
                        k5m: list[Bar] = []
                        if radar_entry is not None and ctx is not None:
                            c5 = _settled_cutoff(_now_in(prof), 5)
                            r5, df5 = ctx.get_cur_kline(code, 1000, ft.KLType.K_5M, ft.AuType.QFQ)
                            if r5 == ft.RET_OK and df5 is not None:
                                k5m = [b for b in frame_to_bars(df5) if b.time_key <= c5]
                    else:
                        d1, k5m, k1m = fetch_opend_inputs(ctx, ft, code, prof, warnings=warns, need_k1m=with_legacy_1m and legacy_entry is not None)
                    if radar_entry is not None:
                        if mkt == "HK":
                            mid, low = build_hk_live_bars(k5m, k1m, prof)
                            snap = mtf_radar.evaluate_snapshot(low_bars=low, mid_bars=mid, daily_bars=d1, profile=prof, code=code)
                        else:
                            snap = mtf_radar.evaluate_snapshot(raw_bars=k5m, daily_bars=d1, profile=prof, code=code, source_tf=5)
                    if mkt == "HK" and active_expr and hk_ctx is not None:
                        hsi_d, hst_d, hsi_i, hst_i, cal_dates, target_hk_days, raw_dqe, fb_map, _ = hk_ctx
                        d1_f = build_daily_features_for_symbol(_bars_to_daily_rows(d1), hsi_d, hst_d, {}, target_hk_days)[0] if d1 else {}
                        opt_f = build_hkex_option_features_for_symbol(raw_dqe.get(code, {}), fb_map.get(code, {}), cal_dates)
                        trigs, sk, preq = _scan_hk_symbol_days(
                            code, target_hk_days, k1m, {b.day for b in d1}, cal_dates, d1_f, opt_f, hsi_i, hst_i, active_expr,
                            cur_px=(k1m[-1].close if k1m else (d1[-1].close if d1 else None)), warnings=warns,
                        )
                        rec["approved_triggers"], rec["prequalified_today"] = trigs, preq
                        rec["skipped_signals"].extend(sk)
                    if with_legacy_1m and legacy_entry is not None and k1m:
                        ld = k1m[-1].day
                        if mkt == "HK":
                            ts = [(b.time_key, b.open, b.high, b.low, b.close, b.volume) for b in k1m if b.day == ld and ("09:31" <= b.time_key[11:16] <= "12:00" or "13:01" <= b.time_key[11:16] <= "15:59")]
                            tick_fn = smc_watch.hk_tick
                        else:
                            ts = [(b.time_key, b.open, b.high, b.low, b.close, b.volume) for b in k1m if b.day == ld and "09:31" <= b.time_key[11:16] <= "16:00"]
                            tick_fn = smc_watch.us_tick
                        ms, _ = smc_watch.marks(ts, tick=tick_fn)
                        rec["legacy_1m"] = {"gate_status": legacy_entry.gate_status, "marks": ms[-5:]}
                if snap and radar_entry is not None:
                    snap["gate_status"], snap["gate_label_cn"] = radar_entry.gate_status, GATE_LABELS_CN[radar_entry.gate_status]
                rec["radar"] = snap
            except Exception as exc:
                rec["error"] = str(exc)
            items.append(rec)
        return {
            "mode": "watchlist", "data_source": "minute_flow_live" if mf_active else "opend",
            "ts_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "days": days, "items": items, "unresolved_holdings": unresolved_holdings,
        }
    finally:
        if ctx is not None:
            ctx.close()


def run_universe_scan_live(
    market: str = "HK", *, registry_path: Path = DEFAULT_REGISTRY_PATH, days: int = 1,
    host: str = "127.0.0.1", port: int = 11111, min_grade: int = 1,
) -> dict[str, Any]:
    mkt = market.upper()
    if mkt != "HK":
        raise ValueError(f"Universe live scan currently supports HK (got {mkt!r}); US/CN use watchlist radar mode.")
    active_expr, _ = filter_active_expr_entries(load_registry(registry_path), mkt, min_grade=min_grade)
    mf_res = _run_hk_universe_scan_from_minute_flow(active_expr, days)
    if mf_res is not None:
        return mf_res
    syms = load_hk_universe_symbols()
    if len(syms) + 4 > OPEND_SUB_BUDGET:
        raise RuntimeError(f"Universe size {len(syms)} leaves no headroom under OpenD budget {OPEND_SUB_BUDGET}")
    ctx, ft = open_opend_context(syms + ["HK.800000", "HK.800700"], host, port, sub_types=("K_DAY",))
    try:
        ctx.subscribe(["HK.800000", "HK.800700"], [ft.SubType.K_1M], subscribe_push=False)
        r_i, df_i = ctx.get_stock_basicinfo(ft.Market.HK, ft.SecurityType.STOCK)
        name_map = dict(zip(df_i["code"], df_i["name"])) if (r_i == ft.RET_OK and df_i is not None) else {}
        hsi_d, hst_d, hsi_i, hst_i, cal_dates, target_days, raw_dqe, fb_map, cutoff_1m = _load_hk_live_context(ctx, ft, days)

        prequal_days: dict[str, set[str]] = {}
        prequal_today: list[dict[str, Any]] = []
        sym_d1: dict[str, dict[str, Any]] = {}
        sym_d_days: dict[str, set[str]] = {}
        sym_opt: dict[str, dict[str, Any]] = {}
        loaded_count = 0
        warnings: list[str] = []
        for sym in syms:
            try:
                r, df = ctx.get_cur_kline(sym, 120, ft.KLType.K_DAY, ft.AuType.QFQ)
            except Exception as exc:
                warnings.append(f"d1_err:{sym}:{type(exc).__name__}")
                r, df = -1, None
            d_bars = frame_to_bars(df) if (r == ft.RET_OK and df is not None) else []
            if d_bars:
                loaded_count += 1
            d_set = {b.day for b in d_bars}
            d1_f = build_daily_features_for_symbol(_bars_to_daily_rows(d_bars), hsi_d, hst_d, {}, target_days)[0] if d_bars else {}
            opt_f = build_hkex_option_features_for_symbol(raw_dqe.get(sym, {}), fb_map.get(sym, {}), cal_dates)
            sym_d1[sym], sym_d_days[sym], sym_opt[sym] = d1_f, d_set, opt_f
            for d in target_days:
                base, avail_t1 = {}, set()
                if d in d1_f and _has_exact_t1_daily(d_set, cal_dates, d):
                    base.update(d1_f[d]); avail_t1.add("daily_bars")
                if d in opt_f:
                    base.update(opt_f[d]); avail_t1.add("hkex_options")
                matched = [e.signal_id for e in active_expr if evaluate_t1_precheck(e, base, frozenset(avail_t1))]
                if matched:
                    prequal_days.setdefault(sym, set()).add(d)
                    if d == target_days[-1]:
                        prequal_today.append({"symbol": sym, "name": name_map.get(sym, ""), "signals": matched})

        budget_left = max(0, OPEND_SUB_BUDGET - (len(syms) + 4))
        try:
            rq, qd = ctx.query_subscription(is_all_conn=True)
            if rq == ft.RET_OK and isinstance(qd, dict) and "remain" in qd:
                budget_left = min(budget_left, max(0, int(qd["remain"])))
        except Exception:
            pass
        all_cands = sorted(prequal_days.keys())
        cands, overflow = all_cands[:budget_left], all_cands[budget_left:]
        for i in range(0, len(cands), 100):
            r_sub, err = ctx.subscribe(cands[i:i + 100], [ft.SubType.K_1M], subscribe_push=False)
            if r_sub != ft.RET_OK:
                raise RuntimeError(f"Stage-2 K_1M subscribe failed: {err}")

        triggers: list[dict[str, Any]] = []
        for sym in cands:
            try:
                r, df = ctx.get_cur_kline(sym, 1000, ft.KLType.K_1M, ft.AuType.QFQ)
            except Exception as exc:
                warnings.append(f"k1m_err:{sym}:{type(exc).__name__}")
                continue
            if r != ft.RET_OK or df is None or len(df) == 0:
                continue
            settled = [b for b in frame_to_bars(df) if b.time_key <= cutoff_1m]
            trigs, _, _ = _scan_hk_symbol_days(
                sym, sorted(prequal_days[sym]), settled, sym_d_days[sym], cal_dates,
                sym_d1[sym], sym_opt[sym], hsi_i, hst_i, active_expr, name_cn=name_map.get(sym, ""), warnings=warnings,
            )
            triggers.extend(trigs)
        triggers.sort(key=lambda x: (x["time"], x["symbol"]))
        return {
            "mode": "universe_scan", "market": mkt, "ts_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "dates": target_days, "universe_loaded": loaded_count, "prequalified_count": len(prequal_days),
            "stage2_budget": budget_left, "subscription_budget_truncated": bool(overflow),
            "unevaluated_candidates": overflow, "triggers": triggers, "prequalified_today": prequal_today,
            "warnings": warnings,
        }
    finally:
        ctx.close()


def _read_csv_gz(path: Path) -> list[dict[str, str]]:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        hdr = f.readline().strip().split(",")
        return [dict(zip(hdr, ln.strip().split(","))) for ln in f if ln.strip() and len(ln.strip().split(",")) == len(hdr)]


def _load_symbol_snapshot(
    symbol: str, data_root: Path, as_of_date: str, cal_dates_pair: Sequence[str],
    raw_dqe_map: Mapping[str, Any], fallback_opt_map: Mapping[str, Any],
    hsi_daily: Mapping[str, Any], hstech_daily: Mapping[str, Any],
    hsi_intra: Mapping[str, Any], hstech_intra: Mapping[str, Any],
    breadth_by_date: Mapping[str, float], *, extra_1m_dir: Path | None = None, return_day_bars: bool = False,
) -> tuple[Any, ...]:
    daily_path = data_root / "daily" / f"{symbol}.csv.gz"
    b1m_path = data_root / "bars_1m" / f"{symbol}.csv.gz"
    if not b1m_path.is_file() and extra_1m_dir is not None:
        for cand in (extra_1m_dir / f"{symbol}.csv.gz", extra_1m_dir / f"{symbol}.csv"):
            if cand.is_file():
                b1m_path = cand
                break
    feat_path = data_root / "features" / f"{symbol}_daily.json"
    features: dict[str, float] = {}
    has_daily = has_intraday = has_hkex = has_flow = has_vol = False
    as_of_ts = as_of_date
    d_rows: list[dict[str, str]] = []
    if daily_path.is_file():
        d_rows = [r for r in _read_csv_gz(daily_path) if r["time_key"][:10] <= as_of_date]
    elif (data_root.parent / "trader-data-v1" / "hk" / "bars_qfq.csv.gz").is_file():
        with gzip.open(data_root.parent / "trader-data-v1" / "hk" / "bars_qfq.csv.gz", "rt", encoding="utf-8") as f:
            hdr = f.readline().strip().split(",")
            idx_s = hdr.index("symbol") if "symbol" in hdr else 0
            for ln in f:
                if ln.startswith(symbol + ",") or f",{symbol}," in ln:
                    parts = ln.strip().split(",")
                    if len(parts) == len(hdr) and parts[idx_s] == symbol:
                        row = dict(zip(hdr, parts))
                        tk = row.get("date", row.get("time_key", ""))[:10]
                        if tk and tk <= as_of_date:
                            d_rows.append({"time_key": tk, "open": row["open"], "high": row["high"], "low": row["low"], "close": row["close"], "volume": row["volume"]})
    if d_rows:
        d1_f, _ = build_daily_features_for_symbol(d_rows, hsi_daily, hstech_daily, breadth_by_date, [as_of_date])
        if as_of_date in d1_f:
            features.update(d1_f[as_of_date]); has_daily = True
    day_bars: list[Bar] = []
    if b1m_path.is_file():
        opener = gzip.open if b1m_path.suffix == ".gz" else open
        with opener(b1m_path, "rt", encoding="utf-8") as f:
            hdr = f.readline().strip().split(",")
            has_code = hdr[0] == "code"
            for ln in f:
                p = ln.strip().split(",")
                if has_code and len(p) >= 7 and p[1][:10] == as_of_date:
                    day_bars.append(Bar(p[1], float(p[2]), float(p[3]), float(p[4]), float(p[5]), float(p[6])))
                elif not has_code and len(p) >= 6 and p[0][:10] == as_of_date:
                    day_bars.append(Bar(p[0], float(p[1]), float(p[2]), float(p[3]), float(p[4]), float(p[5])))
        if day_bars:
            tks = [b.time_key for b in day_bars]
            hsi_d, hst_d = hsi_intra.get(as_of_date, {}), hstech_intra.get(as_of_date, {})
            imap = compute_non_repainting_intraday_features(
                tks, np.array([b.open for b in day_bars]), np.array([b.high for b in day_bars]),
                np.array([b.low for b in day_bars]), np.array([b.close for b in day_bars]),
                np.array([b.volume for b in day_bars]),
                np.array([hsi_d.get(tk[11:16], float("nan")) for tk in tks]),
                np.array([hst_d.get(tk[11:16], float("nan")) for tk in tks]),
                prev_close=features.get("d1_prev_close") if has_daily else None,
            )
            for k, arr in imap.items():
                features[k] = float(arr[-1])
            has_intraday, as_of_ts = True, tks[-1]
    if raw_dqe_map.get(symbol) or fallback_opt_map.get(symbol):
        opt_f = build_hkex_option_features_for_symbol(raw_dqe_map.get(symbol, {}), fallback_opt_map.get(symbol, {}), cal_dates_pair)
        if as_of_date in opt_f:
            features.update(opt_f[as_of_date]); has_hkex = True
    if feat_path.is_file() and d_rows:
        raw_feat = {d: v for d, v in json.loads(feat_path.read_text(encoding="utf-8")).items() if d <= as_of_date}
        fl, vl = build_flow_and_vol_features(raw_feat, d_rows, cal_dates_pair)
        if as_of_date in fl:
            features.update(fl[as_of_date]); has_flow = True
        if as_of_date in vl:
            features.update(vl[as_of_date]); has_vol = True
    avail = available_sources(symbol, has_intraday=has_intraday, has_daily=has_daily, has_hkex_options=has_hkex, has_opend_flow=has_flow, has_opend_vol=has_vol)
    return (features, avail, as_of_ts, day_bars) if return_day_bars else (features, avail, as_of_ts)


def run_once(
    symbols: Sequence[str], catalog_path: Path, *, data_root: Path = DEFAULT_DATA_ROOT,
    cache_dir: Path = DEFAULT_CACHE_DIR, as_of_date: str = "latest", extra_1m_dir: Path | None = None,
    min_grade: int = 1, include_observation: bool = False, full_day: bool = False,
) -> dict[str, Any]:
    hsi_daily = _index_daily_stats(data_root / "index" / "HK.800000_daily.csv.gz") if (data_root / "index" / "HK.800000_daily.csv.gz").is_file() else {}
    resolved = max(hsi_daily.keys()) if (as_of_date == "latest" and hsi_daily) else as_of_date
    hst_daily = _index_daily_stats(data_root / "index" / "HK.800700_daily.csv.gz") if (data_root / "index" / "HK.800700_daily.csv.gz").is_file() else {}
    hsi_intra = _index_intraday_ret_open(data_root / "index" / "HK.800000_1m.csv.gz", resolved) if (data_root / "index" / "HK.800000_1m.csv.gz").is_file() else {}
    hst_intra = _index_intraday_ret_open(data_root / "index" / "HK.800700_1m.csv.gz", resolved) if (data_root / "index" / "HK.800700_1m.csv.gz").is_file() else {}
    prev_td = sorted(d for d in hsi_daily if d < resolved)
    cal_pair = [prev_td[-1], resolved] if prev_td else [resolved]
    breadth: dict[str, float] = {}
    if (data_root / "daily").is_dir():
        up_d: dict[str, int] = {}
        tot_d: dict[str, int] = {}
        for p in sorted((data_root / "daily").glob("*.csv.gz")):
            rows = [r for r in _read_csv_gz(p) if r["time_key"][:10] < resolved]
            if len(rows) >= 2 and float(rows[-2]["close"]) > 0:
                d1 = rows[-1]["time_key"][:10]
                tot_d[d1] = tot_d.get(d1, 0) + 1
                up_d[d1] = up_d.get(d1, 0) + int(float(rows[-1]["close"]) > float(rows[-2]["close"]))
        breadth = {d: up_d.get(d, 0) / max(1, c) for d, c in tot_d.items()}
    raw_dqe: dict[str, Any] = {}
    for cand in (cache_dir / "hkex_dqe_raw_full.json.gz", cache_dir / DEV_DQE_FILENAME):
        if cand.is_file():
            with gzip.open(cand, "rt", encoding="utf-8") as f:
                raw_dqe = {s: {d: v for d, v in dm.items() if d <= resolved} for s, dm in json.load(f).items()}
            break
    fb_map: dict[str, Any] = {}
    if (data_root / "hkex_otm_daily_all.json.gz").is_file():
        with gzip.open(data_root / "hkex_otm_daily_all.json.gz", "rt", encoding="utf-8") as f:
            fb_map = {s: {d: v for d, v in dm.items() if d <= resolved} for s, dm in json.load(f).items()}
    raw_cat = json.loads(catalog_path.read_text(encoding="utf-8")) if catalog_path.is_file() else []
    if isinstance(raw_cat, dict) and "entries" in raw_cat:
        entries = load_registry(catalog_path)
        catalog = [
            (
                SignalSpec.from_dict(e.spec_dict),
                {
                    "status": e.gate_status, "best_grade": e.grade, "best_board": e.board,
                    "horizon": e.horizon.to_dict() if e.horizon is not None else None,
                    "expected_net_bp": e.expected_net_bp, "hist_win_rate": e.hist_win_rate,
                },
            )
            for e in entries if e.kind == "expr" and e.spec_dict
        ]
    else:
        catalog = load_signals_json(catalog_path) if catalog_path.is_file() else []
        entries = (
            [study_item_to_factor_entry(it, markets=("HK",), allow_default_horizon=True) for it in raw_cat if isinstance(it, Mapping) and isinstance(it.get("spec"), dict)]
            if full_day and isinstance(raw_cat, list)
            else []
        )
    active_entries = filter_active_expr_entries(entries, "HK", min_grade=min_grade, include_observation=include_observation)[0] if full_day else []
    results = []
    for sym in symbols:
        feats, avail, as_of_ts, db = _load_symbol_snapshot(
            sym, data_root, resolved, cal_pair, raw_dqe, fb_map, hsi_daily, hst_daily, hsi_intra, hst_intra, breadth,
            extra_1m_dir=extra_1m_dir, return_day_bars=True,
        )
        res = evaluate_symbol_snapshot(sym, feats, avail, catalog, as_of=as_of_ts, min_grade=min_grade, include_observation=include_observation)
        if full_day and db:
            t1_base = {k: v for k, v in feats.items() if not k.startswith(("intra_", "m5_"))}
            trigs, _, preq = scan_day_intraday_signals(sym, db, t1_base, avail, active_entries, hsi_intra_day=hsi_intra.get(resolved), hst_intra_day=hst_intra.get(resolved))
            res["day_triggers"], res["prequalified"] = trigs, preq
        results.append(res)
    return {
        "mode": "offline", "ts_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "catalog_path": str(catalog_path), "catalog_count": len(catalog), "as_of_date": resolved, "symbols": results,
    }


def _dedup_state(
    payload: dict[str, Any],
    state_file: str,
    *,
    notify_index: bool = False,
    registry_path: Path = DEFAULT_REGISTRY_PATH,
) -> list[dict[str, Any]]:
    def _upd(state: dict[str, Any]) -> list[dict[str, Any]]:
        raw_seen = state.get("seen_triggers")
        seen: dict[str, str] = dict(raw_seen) if isinstance(raw_seen, dict) else {k: k.split("|")[1] for k in (raw_seen or []) if "|" in k}
        radar_map = dict(state.get("radar") or {})
        new_events: list[dict[str, Any]] = []
        trigs_iter = payload.get("triggers", []) if payload.get("mode") == "universe_scan" else [
            t for it in payload.get("items", []) for t in it.get("approved_triggers", [])
        ]
        for t in trigs_iter:
            key = f"{t['symbol']}|{t['date']}|{t['signal_id']}"
            if key not in seen:
                seen[key] = t["date"]
                new_events.append({"kind": "APPROVED_SIGNAL", **t})
        for item in payload.get("items", []):
            rad = item.get("radar")
            if rad and not rad.get("error"):
                upd_rad, radar_map = mtf_radar.apply_state_file(rad, radar_map)
                item["radar"] = upd_rad
                if upd_rad.get("alert"):
                    new_events.append({
                        "kind": "RADAR_ALERT", "symbol": item["symbol"], "state": upd_rad["state"],
                        "gate_status": upd_rad.get("gate_status", "unverified_radar"),
                        "summary_cn": upd_rad["summary_cn"],
                    })
        if payload.get("mode") == "hk_index":
            # Discard retired position cards and their pending notifications on upgrade.
            state.pop("hk_index", None)
            observed = {k: e for k, e in state.get("seen_events", {}).items() if e["event_type"] == "SIGNAL"}
            notified = state.setdefault("notified_events", {})
            for event in payload["events"]:
                key = f"{event['inst']}|{event['date']}|{event['event_type']}|{event['signal_id']}"
                if key not in observed:
                    new_events.append(event)
                observed[key] = event
            dates = set(sorted({e["date"] for e in observed.values()})[-14:])
            observed = {k: e for k, e in observed.items() if e["date"] in dates}
            notified = {k: d for k, d in notified.items() if k in observed}
            if notify_index:
                active_ids = (
                    set(payload["active_signal_ids"])
                    if "active_signal_ids" in payload
                    else set(hk_index_live.load_hk_index_entries(registry_path, active_only=True))
                )
                pending = {
                    k: e for k, e in observed.items()
                    if k not in notified
                    and e["grade"] >= payload["min_grade"]
                    and e.get("signal_id") in active_ids
                }
                if pending:
                    from scripts.wxpusher_notify import send_wxpusher
                    try:
                        send_wxpusher(f"{hk_index_live.GATE['gate_label_cn']}（{len(pending)} 条）",
                                      "\n".join(hk_index_live.format_event(e, registry_path=registry_path) for e in pending.values()))
                    except Exception as exc:
                        payload["notify_error"] = str(exc)
                    else:
                        notified.update({k: e["date"] for k, e in pending.items()})
            state.update(seen_events=observed, notified_events=notified)
        # Prune strictly by date (newest 14 trading dates), never lexicographically by symbol
        keep_dates = set(sorted(set(seen.values()))[-14:])
        state["seen_triggers"] = {k: d for k, d in seen.items() if d in keep_dates}
        state["radar"] = radar_map
        return new_events

    return commit_locked_state(state_file, _upd)


def _format_trigger_meta(t: Mapping[str, Any]) -> str:
    parts = [f"预期周期 {format_horizon(t.get('horizon'))}"]
    if t.get("expected_net_bp") is not None:
        wr = f" ({t['hist_win_rate']:.0%})" if t.get("hist_win_rate") is not None else ""
        parts.append(f"历史预期 {t['expected_net_bp']:+.1f}bp{wr}")
    h = t.get("horizon")
    if isinstance(h, Mapping) and h.get("note"):
        parts.append(str(h["note"]))
    return " | ".join(parts)


def _format_human(payload: Mapping[str, Any]) -> str:
    mode = payload.get("mode")
    if mode == "hk_index":
        return hk_index_live.format_snapshot(payload)
    if mode == "offline" or ("symbols" in payload and "items" not in payload):
        lines = [f"[Market Watch · 离线快照] date={payload.get('as_of_date')} | catalog={payload.get('catalog_count', 0)}"]
        for s in payload.get("symbols", []):
            trigs = s.get("day_triggers") or s.get("active_signals") or []
            lines.append(f"  {s['symbol']} ({s.get('as_of','')}) | sources={s.get('available_sources')} | triggers={len(trigs)}")
            for t in trigs:
                lines.append(f"    ★ [盲测通过 G{t.get('grade',0)}] {t.get('time','')} {t.get('direction_label','')} {t['signal_id']} | {_format_trigger_meta(t)}")
        return "\n".join(lines)
    if mode == "universe_scan":
        lines = [f"[Market Watch · 全市场扫描 {payload['market']}] 日期={payload['dates']} | 载入={payload['universe_loaded']} | T-1入围={payload['prequalified_count']}"]
        if payload.get("subscription_budget_truncated"):
            lines.append(f"  [WARN] 订阅预算截断，未评估标的({len(payload['unevaluated_candidates'])}): {', '.join(payload['unevaluated_candidates'][:15])}")
        for t in payload["triggers"]:
            sig_label = t.get("signal_name_cn") or t["signal_id"]
            lines.append(
                f"  [盲测通过 G{t['grade']}] {t['time']} {t['direction_label']:5s} {t['symbol']} {t.get('name_cn','')} "
                f"| {sig_label} | {_format_trigger_meta(t)} | 触发={t['trigger_px']:.2f} 现价={t['now_px']:.2f} ({t['now_ret']:+.1%})"
            )
        if not payload["triggers"]:
            lines.append("  (本期无已触发信号)")
        if payload.get("prequalified_today"):
            lines.append(f"  今日T-1已达标待触发({len(payload['prequalified_today'])}): " + ", ".join(f"{p['symbol']}({p['name']})" for p in payload["prequalified_today"][:15]))
        return "\n".join(lines)
    lines = [f"[Market Watch · 自选/持仓] days={payload.get('days', 1)}"]
    if payload.get("unresolved_holdings"):
        lines.append("  [WARN] 未解析正股的衍生品持仓: " + ", ".join(u["code"] for u in payload["unresolved_holdings"]))
    for it in payload.get("items", []):
        rad = it.get("radar")
        r_txt = f"[{rad.get('gate_label_cn', GATE_LABELS_CN['unverified_radar'])}] {rad['summary_cn']}" if rad else f"(错误: {it.get('error', '无雷达数据')})"
        ap_note = f"盲测库={it['approved_pool_count']}" if it["approved_pool_count"] else "盲测库=0"
        lines.append(f"  {it['symbol']} {it.get('name','')} [{it['market']} · {ap_note}] | {r_txt}")
        for t in it.get("approved_triggers", []):
            sig_label = t.get("signal_name_cn") or t["signal_id"]
            lines.append(f"    ★ [盲测通过 G{t['grade']}] {t['time']} {t['direction_label']} {sig_label} | {_format_trigger_meta(t)} @ {t['trigger_px']:.2f}")
        if it.get("prequalified_today"):
            lines.append(f"    … 今日已过T-1待触发: {', '.join(it['prequalified_today'])}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Unified read-only Market Watch (HK/US/CN).")
    ap.add_argument("codes", nargs="*")
    for flag, kw in (
        ("--holdings", {"action": "store_true"}), ("--scan", {"default": ""}), ("--days", {"type": int, "default": 1}),
        ("--min-grade", {"type": int, "choices": range(1, 6), "default": 1}),
        ("--with-legacy-1m", {"action": "store_true"}), ("--registry", {"default": str(DEFAULT_REGISTRY_PATH)}),
        ("--offline", {"action": "store_true"}), ("--data-dir", {"default": str(DEFAULT_DATA_ROOT)}),
        ("--as-of-date", {"default": "latest"}), ("--once", {"action": "store_true"}), ("--live", {"action": "store_true"}),
        ("--interval", {"type": int, "default": 60}), ("--state-file", {"default": ""}), ("--notify", {"action": "store_true"}),
        ("--publish", {"default": ""}), ("--markets", {"default": "HK"}), ("--report-ref", {"default": ""}),
        ("--allow-offline-only", {"action": "store_true"}), ("--json", {"action": "store_true", "dest": "as_json"}),
        ("--host", {"default": "127.0.0.1"}), ("--port", {"type": int, "default": 11111}),
    ):
        ap.add_argument(flag, **kw)
    args = ap.parse_args(argv)

    if args.publish:
        res = publish_from_study_json(
            Path(args.publish), Path(args.registry),
            markets=[m.strip().upper() for m in args.markets.split(",") if m.strip()],
            eval_report_ref=args.report_ref, allow_offline_only=args.allow_offline_only,
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0

    index_scan = args.scan.lower().replace("_", "-") == "hk-index"
    if index_scan and not args.state_file and (args.live or args.notify):
        args.state_file = str(hk_index_live.DEFAULT_STATE)

    def _run_pass() -> dict[str, Any]:
        if index_scan:
            if args.offline:
                ap.error("--scan hk-index requires live data")
            return hk_index_live.scan(args.host, args.port, min_grade=args.min_grade, registry_path=Path(args.registry))
        if args.offline:
            return run_once([canonical_code(c) for c in (args.codes or ["HK.00700"])], Path(args.registry),
                            data_root=Path(args.data_dir), as_of_date=args.as_of_date,
                            full_day=True, min_grade=args.min_grade)
        if args.scan:
            return run_universe_scan_live(args.scan, registry_path=Path(args.registry), days=args.days,
                                          host=args.host, port=args.port, min_grade=args.min_grade)
        if not args.codes and not args.holdings:
            raise SystemExit("Specify symbols, --holdings, --scan hk, or --offline.")
        return run_watchlist_live(args.codes, registry_path=Path(args.registry), days=args.days,
                                  with_legacy_1m=args.with_legacy_1m, from_holdings=args.holdings,
                                  host=args.host, port=args.port, min_grade=args.min_grade)

    as_json = args.as_json or not sys.stdout.isatty()
    while True:
        try:
            payload = _run_pass()
            new_events = []
            if args.state_file or args.notify:
                try:
                    new_events = _dedup_state(payload, args.state_file, notify_index=index_scan and args.notify, registry_path=Path(args.registry))
                except Exception as exc:
                    if not (index_scan and args.notify):
                        raise
                    payload["notify_error"] = str(exc)
            if new_events:
                payload["new_events"] = new_events
                if args.notify and not index_scan:
                    try:
                        from scripts.wxpusher_notify import send_wxpusher
                        body = "\n".join(
                            f"- [{e['kind']}] {e.get('symbol')} {e.get('signal_name_cn') or e.get('signal_id', e.get('state'))}"
                            + (f" | {_format_trigger_meta(e)}" if e.get("horizon") else "")
                            for e in new_events
                        )
                        send_wxpusher(f"Market Watch ({len(new_events)} 条新事件)", body)
                    except Exception as exc:
                        payload["notify_error"] = str(exc)
            print(json.dumps(payload, ensure_ascii=False) if as_json else _format_human(payload), flush=True)
        except Exception as exc:
            once = not args.live or args.once
            if once and not index_scan:
                raise
            error = {"mode": "error", "ts_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                     "error": str(exc)}
            if index_scan:
                error.update(hk_index_live.GATE)
            print(json.dumps(error, ensure_ascii=False), flush=True)
            if once:
                return 1
        if not args.live or args.once:
            return 0
        time.sleep(max(10, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
