#!/usr/bin/env python3
"""W36 MTF Radar streaming evaluator (dev & holdout compatible, 4GB VPS safe).

Evaluates watch/mtf_radar.py against:
  - Old 1m watch/smc_watch.py marks() (all B/S and tpb>=2 subset) in 1m mode
  - Deterministic same-symbol same-day random low-TF bar placebo in all modes

Computes all pre-registered metrics from studies/watch_signal/notes/W36_MTF_RADAR_PREREG.md:
  - Cohort A: Intraday (+2h and to-close) hit rate, net mean bp, day-clustered paired t, MFE/MAE
  - Cohort B: Multi-day (+1d, +3d, +5d) close returns & 2R/1R simulated R expectancy
  - Cohort C: Warning separation (EXTENDED_WARN / BREAKDOWN_RISK vs bullish actions)
  - Per-symbol breakdown dictionary

Memory-safe: processes one symbol at a time and releases raw intraday bars immediately.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import csv
import gzip
import hashlib
import itertools
import json
import math
from pathlib import Path
import random
import sys
import time
import types

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'watch'))

import mtf_radar as radar  # noqa: E402
from mtf_radar import Bar  # noqa: E402


def _load_smc_watch():
    """Import watch/smc_watch.py lazily (stubbing futu only if unavailable)."""
    if 'futu' not in sys.modules:
        try:
            import futu  # noqa: F401
        except ImportError:
            stub = types.ModuleType('futu')
            stub.AuType = stub.KLType = stub.SubType = type(
                'X', (), {'K_1M': None, 'K_DAY': None, 'NONE': None, 'QFQ': None}
            )
            stub.OpenQuoteContext = object
            stub.RET_OK = 0
            sys.modules['futu'] = stub
    import smc_watch  # noqa: E402
    return smc_watch


def _open_text(path: Path):
    if path.suffix == '.gz':
        return gzip.open(path, 'rt', encoding='utf-8-sig', newline='')
    return path.open('r', encoding='utf-8-sig', newline='')


def _parse_csv_row(row: dict) -> Bar | None:
    tk_raw = row.get('time_key') or row.get('date') or row.get('time') or ''
    if not tk_raw:
        return None
    tk = radar.normalize_time_key(tk_raw)
    try:
        o = float(row['open'])
        h = float(row['high'])
        l = float(row['low'])
        c = float(row['close'])
        v = float(row.get('volume', 0.0) or 0.0)
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(x) for x in (o, h, l, c, v)) or min(o, h, l, c) <= 0 or v < 0:
        return None
    return Bar(tk, o, h, l, c, v)


def _canonical_for_market(raw_sym: str, market: str) -> str:
    s = raw_sym.strip().upper()
    mkt = market.upper()
    if '.' in s:
        return radar.canonical_code(s)
    if mkt == 'US':
        return f'US.{s}'
    if mkt == 'HK':
        return f'HK.{s.zfill(5)}'
    return radar.canonical_code(s)


def _load_daily_from_file(path: Path, market: str) -> dict[str, list[Bar]]:
    out: dict[str, list[Bar]] = defaultdict(list)
    with _open_text(path) as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            code_raw = row.get('code') or row.get('symbol') or ''
            if not code_raw:
                continue
            code = _canonical_for_market(code_raw, market)
            b = _parse_csv_row(row)
            if b is not None:
                out[code].append(Bar(b.day, b.open, b.high, b.low, b.close, b.volume))
    for code in out:
        out[code].sort(key=lambda x: x.time_key)
    return out


def _load_single_csv(path: Path, *, daily: bool = False) -> list[Bar]:
    bars: list[Bar] = []
    with _open_text(path) as fh:
        for row in csv.DictReader(fh):
            b = _parse_csv_row(row)
            if b is None:
                continue
            if daily:
                bars.append(Bar(b.day, b.open, b.high, b.low, b.close, b.volume))
            else:
                bars.append(b)
    bars.sort(key=lambda x: x.time_key)
    return bars


def _strip_csv_suffix(name: str) -> str:
    if name.endswith('.csv.gz'):
        return name[:-7]
    if name.endswith('.csv'):
        return name[:-4]
    return name


def _iter_multi_symbol_file(path: Path, market: str, index_code: str, sym_filter: set[str] | None):
    """Stream one symbol at a time from a contiguous multi-symbol CSV/CSV.gz."""
    seen: set[str] = set()
    with _open_text(path) as fh:
        reader = csv.DictReader(fh)
        for raw_code, rows in itertools.groupby(reader, lambda r: r.get('code') or r.get('symbol') or ''):
            if not raw_code:
                continue
            code = _canonical_for_market(raw_code, market)
            if code in seen:
                raise ValueError(f'Non-contiguous symbol {code} in {path}; sort by code first')
            seen.add(code)
            if code == index_code:
                continue
            if sym_filter is not None and code not in sym_filter:
                continue
            bars = []
            for row in rows:
                b = _parse_csv_row(row)
                if b is not None:
                    bars.append(b)
            bars.sort(key=lambda x: x.time_key)
            if bars:
                yield code, bars


def _iter_dir_symbols(bars_dir: Path, market: str, index_code: str, sym_filter: set[str] | None):
    """Stream one symbol at a time from per-symbol CSV/CSV.gz files (US 1m/5m)."""
    files = sorted(list(bars_dir.glob('*.csv.gz')) + list(bars_dir.glob('*.csv')))
    for p in files:
        stem = _strip_csv_suffix(p.name)
        code = _canonical_for_market(stem, market)
        if code == index_code:
            continue
        if sym_filter is not None and code not in sym_filter:
            continue
        bars = _load_single_csv(p, daily=False)
        if bars:
            yield code, bars


def _iter_cn_dir_symbols(
    bars_dir: Path,
    daily_dir: Path | None,
    index_code: str,
    sym_filter: set[str] | None,
):
    """Stream CN symbols with paired *_m15, *_m60, and *_day files."""
    d_dir = daily_dir or bars_dir
    m15_files = sorted(list(bars_dir.glob('*_m15.csv.gz')) + list(bars_dir.glob('*_m15.csv')))
    for p15 in m15_files:
        stem = _strip_csv_suffix(p15.name)
        base = stem[:-4]  # strip _m15
        code = _canonical_for_market(base, 'CN')
        if code == index_code:
            continue
        if sym_filter is not None and code not in sym_filter:
            continue
        p60 = next((bars_dir / f'{base}_m60{ext}' for ext in ('.csv.gz', '.csv')
                    if (bars_dir / f'{base}_m60{ext}').is_file()), None)
        pday = next((d_dir / f'{base}_day{ext}' for ext in ('.csv.gz', '.csv')
                     if (d_dir / f'{base}_day{ext}').is_file()), None)
        if p60 is None:
            continue
        m15 = _load_single_csv(p15, daily=False)
        m60 = _load_single_csv(p60, daily=False)
        day = _load_single_csv(pday, daily=True) if pday is not None else []
        if m15 and m60:
            yield code, m15, m60, day


def _find_daily_for_code(
    code: str,
    daily_map: dict[str, list[Bar]] | None,
    daily_dir: Path | None,
) -> list[Bar]:
    if daily_map is not None and code in daily_map:
        return daily_map[code]
    if daily_dir is not None:
        bare = code.split('.', 1)[1] if '.' in code else code
        for name in (code, bare, f'{code}_day', f'{bare}_day'):
            for ext in ('.csv.gz', '.csv'):
                cand = daily_dir / f'{name}{ext}'
                if cand.is_file():
                    return _load_single_csv(cand, daily=True)
    return []


# ---------------------------------------------------------------------------
# Event return & 2R/1R simulation helpers
# ---------------------------------------------------------------------------

def _simulate_2r_1r(
    bars_seq: list[Bar],
    entry_idx: int,
    entry_price: float,
    stop_price: float | None,
    cost_dec: float,
    day_to_idx: dict[str, int],
    max_hold_days: int = 5,
) -> float | None:
    """Long 2R target / 1R stop simulation walking forward on completed bars."""
    if stop_price is None or not math.isfinite(stop_price) or stop_price >= entry_price:
        return None
    risk = entry_price - stop_price
    # Exclude degenerate micro-stops narrower than 1x round-trip cost (prevents cost/risk blowup).
    if risk <= 0 or risk < entry_price * max(cost_dec, 1e-4):
        return None
    target = entry_price + 2.0 * risk
    cost_r = (cost_dec * entry_price) / risk
    entry_day_idx = day_to_idx[bars_seq[entry_idx].day]
    end_day_idx = entry_day_idx + max_hold_days

    last_close = entry_price
    for j in range(entry_idx + 1, len(bars_seq)):
        b = bars_seq[j]
        d_idx = day_to_idx[b.day]
        if d_idx > end_day_idx:
            break
        # Conservative tie-break: if same bar touches both stop and target, assume stop first.
        if b.low <= stop_price:
            return -1.0 - cost_r
        if b.high >= target:
            return 2.0 - cost_r
        last_close = b.close
    return ((last_close - entry_price) / risk) - cost_r


def _measure_event(
    *,
    bars_seq: list[Bar],
    sig_idx: int,
    side: str,  # 'BUY' or 'SELL' (for Cohort C warnings, record raw long returns via direction=+1)
    direction: int,  # +1 for long, -1 for short
    tf_minutes: int,
    cost_dec: float,
    day_end_idx: dict[str, int],
    sorted_days: list[str],
    day_to_idx: dict[str, int],
    day_close_map: dict[str, float],
    stop_price: float | None = None,
    meta: dict | None = None,
) -> dict | None:
    """Measure Cohort A (+2h, to_close, MFE/MAE) and Cohort B (+1d, +3d, +5d, 2R/1R) from next bar close."""
    day = bars_seq[sig_idx].day
    e_idx = sig_idx + 1
    day_last = day_end_idx[day]
    if e_idx > day_last:
        return None
    entry_px = bars_seq[e_idx].close
    if entry_px <= 0:
        return None

    # Intraday +2h (120 continuous trading minutes = 120 // tf_minutes bars ahead within same day)
    bars_2h = max(1, 120 // tf_minutes)
    idx_2h = e_idx + bars_2h
    ret_2h = None
    if idx_2h <= day_last:
        ret_2h = direction * (bars_seq[idx_2h].close / entry_px - 1.0)

    # Intraday to-close & MFE/MAE (from e_idx+1 through day_last)
    ret_close = direction * (bars_seq[day_last].close / entry_px - 1.0)
    if e_idx < day_last:
        fut = bars_seq[e_idx + 1:day_last + 1]
        max_h = max(b.high for b in fut)
        min_l = min(b.low for b in fut)
        if direction > 0:
            mfe = max(0.0, max_h / entry_px - 1.0)
            mae = max(0.0, 1.0 - min_l / entry_px)
        else:
            mfe = max(0.0, 1.0 - min_l / entry_px)
            mae = max(0.0, max_h / entry_px - 1.0)
    else:
        mfe = 0.0
        mae = 0.0

    # Multi-day +1d, +3d, +5d close returns
    d_idx = day_to_idx[day]
    ret_1d = ret_3d = ret_5d = None
    if d_idx + 1 < len(sorted_days):
        ret_1d = direction * (day_close_map[sorted_days[d_idx + 1]] / entry_px - 1.0)
    if d_idx + 3 < len(sorted_days):
        ret_3d = direction * (day_close_map[sorted_days[d_idx + 3]] / entry_px - 1.0)
    if d_idx + 5 < len(sorted_days):
        ret_5d = direction * (day_close_map[sorted_days[d_idx + 5]] / entry_px - 1.0)

    sim_r = (
        _simulate_2r_1r(bars_seq, e_idx, entry_px, stop_price, cost_dec, day_to_idx)
        if direction > 0
        else None
    )

    rec = {
        'day': day,
        'time_key': bars_seq[sig_idx].time_key,
        'entry_time': bars_seq[e_idx].time_key,
        'entry_price': entry_px,
        'side': side,
        'ret_2h': ret_2h,
        'ret_close': ret_close,
        'ret_1d': ret_1d,
        'ret_3d': ret_3d,
        'ret_5d': ret_5d,
        'mfe': mfe,
        'mae': mae,
        'sim_r': sim_r,
    }
    if meta:
        rec.update(meta)
    return rec


# ---------------------------------------------------------------------------
# Statistical aggregation helpers
# ---------------------------------------------------------------------------

def _day_cluster_stats(events: list[dict], key: str, cost_dec: float) -> dict:
    valid = [e for e in events if e.get(key) is not None]
    n = len(valid)
    if n == 0:
        return {
            'n': 0,
            'days': 0,
            'hit_rate': None,
            'gross_mean_bp': None,
            'net_mean_bp': None,
            'day_t': None,
        }
    gross = [e[key] for e in valid]
    nets = [g - cost_dec for g in gross]
    hit = sum(1 for g in gross if g > 0) / n

    by_day: dict[str, list[float]] = defaultdict(list)
    for e in valid:
        by_day[e['day']].append(e[key] - cost_dec)
    day_means = [sum(v) / len(v) for v in by_day.values()]
    k = len(day_means)
    t_stat = None
    if k >= 2:
        mu = sum(day_means) / k
        var = sum((x - mu) ** 2 for x in day_means) / (k - 1)
        sd = math.sqrt(var) if var > 0 else 0.0
        if sd > 0:
            t_stat = mu / (sd / math.sqrt(k))

    return {
        'n': n,
        'days': k,
        'hit_rate': round(hit, 4),
        'gross_mean_bp': round(sum(gross) / n * 1e4, 2),
        'net_mean_bp': round(sum(nets) / n * 1e4, 2),
        'day_t': round(t_stat, 3) if t_stat is not None else None,
    }


def _paired_day_diff(a_events: list[dict], b_events: list[dict], key: str, cost_a: float, cost_b: float) -> dict:
    """Day-clustered paired difference: mean(A_day) - mean(B_day) over shared days."""
    a_day: dict[str, list[float]] = defaultdict(list)
    b_day: dict[str, list[float]] = defaultdict(list)
    for e in a_events:
        if e.get(key) is not None:
            a_day[e['day']].append(e[key] - cost_a)
    for e in b_events:
        if e.get(key) is not None:
            b_day[e['day']].append(e[key] - cost_b)

    shared = sorted(set(a_day) & set(b_day))
    k = len(shared)
    if k < 2:
        return {'shared_days': k, 'diff_bp': None, 'paired_t': None}
    diffs = [sum(a_day[d]) / len(a_day[d]) - sum(b_day[d]) / len(b_day[d]) for d in shared]
    mu = sum(diffs) / k
    var = sum((x - mu) ** 2 for x in diffs) / (k - 1)
    sd = math.sqrt(var) if var > 0 else 0.0
    t_val = (mu / (sd / math.sqrt(k))) if sd > 0 else None
    return {
        'shared_days': k,
        'diff_bp': round(mu * 1e4, 2),
        'paired_t': round(t_val, 3) if t_val is not None else None,
    }


def _paired_day_diff_r(a_events: list[dict], b_events: list[dict]) -> dict:
    a_day: dict[str, list[float]] = defaultdict(list)
    b_day: dict[str, list[float]] = defaultdict(list)
    for e in a_events:
        if e.get('sim_r') is not None:
            a_day[e['day']].append(e['sim_r'])
    for e in b_events:
        if e.get('sim_r') is not None:
            b_day[e['day']].append(e['sim_r'])
    shared = sorted(set(a_day) & set(b_day))
    k = len(shared)
    if k < 2:
        return {'shared_days': k, 'diff_r': None, 'paired_t': None}
    diffs = [sum(a_day[d]) / len(a_day[d]) - sum(b_day[d]) / len(b_day[d]) for d in shared]
    mu = sum(diffs) / k
    var = sum((x - mu) ** 2 for x in diffs) / (k - 1)
    sd = math.sqrt(var) if var > 0 else 0.0
    t_val = (mu / (sd / math.sqrt(k))) if sd > 0 else None
    return {
        'shared_days': k,
        'diff_r': round(mu, 4),
        'paired_t': round(t_val, 3) if t_val is not None else None,
    }


def _sim_r_summary(events: list[dict]) -> dict:
    vals = [e['sim_r'] for e in events if e.get('sim_r') is not None]
    n = len(vals)
    if n == 0:
        return {'n': 0, 'win_rate': None, 'payoff_ratio': None, 'net_expectancy_r': None}
    wins = [v for v in vals if v > 0]
    losses = [v for v in vals if v <= 0]
    win_rate = len(wins) / n
    payoff = None
    if wins and losses:
        avg_loss = abs(sum(losses) / len(losses))
        if avg_loss > 0:
            payoff = (sum(wins) / len(wins)) / avg_loss
    return {
        'n': n,
        'win_rate': round(win_rate, 4),
        'payoff_ratio': round(payoff, 3) if payoff is not None else None,
        'net_expectancy_r': round(sum(vals) / n, 4),
    }


def _mfe_mae_summary(events: list[dict]) -> dict:
    valid = [e for e in events if e.get('mfe') is not None and e.get('mae') is not None]
    if not valid:
        return {'mfe_mean_bp': None, 'mae_mean_bp': None, 'mfe_mae_ratio': None}
    mfe = sum(e['mfe'] for e in valid) / len(valid)
    mae = sum(e['mae'] for e in valid) / len(valid)
    return {
        'mfe_mean_bp': round(mfe * 1e4, 2),
        'mae_mean_bp': round(mae * 1e4, 2),
        'mfe_mae_ratio': round(mfe / mae, 3) if mae > 0 else None,
    }


def _summarize_cohort(
    *,
    mtf_bull: list[dict],
    mtf_warn: list[dict],
    placebo_bull: list[dict],
    old_buy_all: list[dict],
    old_buy_tpb2: list[dict],
    old_sell_all: list[dict],
    old_sell_tpb2: list[dict],
    stock_days: int,
    cost_dec: float,
    has_old_1m: bool,
) -> dict:
    def _group_block(evts: list[dict]) -> dict:
        return {
            'count': len(evts),
            'events_per_stock_day': round(len(evts) / stock_days, 4) if stock_days > 0 else None,
            'intraday_2h': _day_cluster_stats(evts, 'ret_2h', cost_dec),
            'intraday_close': _day_cluster_stats(evts, 'ret_close', cost_dec),
            'mfe_mae': _mfe_mae_summary(evts),
            'day_1': _day_cluster_stats(evts, 'ret_1d', cost_dec),
            'day_3': _day_cluster_stats(evts, 'ret_3d', cost_dec),
            'day_5': _day_cluster_stats(evts, 'ret_5d', cost_dec),
            'sim_2r_1r': _sim_r_summary(evts),
        }

    # Cohort C: Warning forward long returns vs bullish forward long returns (gross & net)
    warn_ext = [e for e in mtf_warn if e.get('state') == 'EXTENDED_WARN']
    warn_brk = [e for e in mtf_warn if e.get('state') == 'BREAKDOWN_RISK']

    cohort_c = {
        'warn_count': len(mtf_warn),
        'warn_events_per_stock_day': round(len(mtf_warn) / stock_days, 4) if stock_days > 0 else None,
        'extended_warn_count': len(warn_ext),
        'breakdown_risk_count': len(warn_brk),
    }
    for horizon_name, key in (('to_close', 'ret_close'), ('day_1', 'ret_1d'), ('day_3', 'ret_3d')):
        w_vals = [e[key] for e in mtf_warn if e.get(key) is not None]
        b_vals = [e[key] for e in mtf_bull if e.get(key) is not None]
        ext_vals = [e[key] for e in warn_ext if e.get(key) is not None]
        brk_vals = [e[key] for e in warn_brk if e.get(key) is not None]
        w_mean = (sum(w_vals) / len(w_vals) * 1e4) if w_vals else None
        b_mean = (sum(b_vals) / len(b_vals) * 1e4) if b_vals else None
        paired = _paired_day_diff(mtf_warn, mtf_bull, key, 0.0, 0.0)
        cohort_c[horizon_name] = {
            'warn_mean_bp': round(w_mean, 2) if w_mean is not None else None,
            'bull_mean_bp': round(b_mean, 2) if b_mean is not None else None,
            'warn_minus_bull_bp': round(w_mean - b_mean, 2) if (w_mean is not None and b_mean is not None) else None,
            'extended_warn_mean_bp': round(sum(ext_vals) / len(ext_vals) * 1e4, 2) if ext_vals else None,
            'breakdown_risk_mean_bp': round(sum(brk_vals) / len(brk_vals) * 1e4, 2) if brk_vals else None,
            'paired_warn_minus_bull': paired,
        }

    # Paired comparisons
    vs_placebo = {
        'intraday_2h': _paired_day_diff(mtf_bull, placebo_bull, 'ret_2h', cost_dec, cost_dec),
        'intraday_close': _paired_day_diff(mtf_bull, placebo_bull, 'ret_close', cost_dec, cost_dec),
        'day_1': _paired_day_diff(mtf_bull, placebo_bull, 'ret_1d', cost_dec, cost_dec),
        'day_3': _paired_day_diff(mtf_bull, placebo_bull, 'ret_3d', cost_dec, cost_dec),
        'day_5': _paired_day_diff(mtf_bull, placebo_bull, 'ret_5d', cost_dec, cost_dec),
        'sim_2r_1r': _paired_day_diff_r(mtf_bull, placebo_bull),
    }

    state_breakdown = {}
    for st in ('PULLBACK_TURN', 'BASE_BREAKOUT'):
        sub = [e for e in mtf_bull if e.get('state') == st]
        state_breakdown[st] = _group_block(sub)

    out = {
        'stock_days': stock_days,
        'mtf_bull': _group_block(mtf_bull),
        'mtf_bull_by_state': state_breakdown,
        'placebo_bull': _group_block(placebo_bull),
        'mtf_bull_vs_placebo': vs_placebo,
        'cohort_c_warning_separation': cohort_c,
    }

    if has_old_1m:
        noise_ratio = (
            round(len(mtf_bull) / len(old_buy_all), 4)
            if len(old_buy_all) > 0
            else None
        )
        out['noise_ratio_bull_vs_old_1m_buy'] = noise_ratio
        out['old_1m_buy_all'] = _group_block(old_buy_all)
        out['old_1m_buy_tpb2'] = _group_block(old_buy_tpb2)
        out['old_1m_sell_all'] = _group_block(old_sell_all)
        out['old_1m_sell_tpb2'] = _group_block(old_sell_tpb2)
        out['mtf_bull_vs_old_1m_buy_all'] = {
            'intraday_2h': _paired_day_diff(mtf_bull, old_buy_all, 'ret_2h', cost_dec, cost_dec),
            'intraday_close': _paired_day_diff(mtf_bull, old_buy_all, 'ret_close', cost_dec, cost_dec),
            'day_1': _paired_day_diff(mtf_bull, old_buy_all, 'ret_1d', cost_dec, cost_dec),
            'day_3': _paired_day_diff(mtf_bull, old_buy_all, 'ret_3d', cost_dec, cost_dec),
            'day_5': _paired_day_diff(mtf_bull, old_buy_all, 'ret_5d', cost_dec, cost_dec),
            'sim_2r_1r': _paired_day_diff_r(mtf_bull, old_buy_all),
        }
        out['mtf_bull_vs_old_1m_buy_tpb2'] = {
            'intraday_2h': _paired_day_diff(mtf_bull, old_buy_tpb2, 'ret_2h', cost_dec, cost_dec),
            'intraday_close': _paired_day_diff(mtf_bull, old_buy_tpb2, 'ret_close', cost_dec, cost_dec),
            'day_1': _paired_day_diff(mtf_bull, old_buy_tpb2, 'ret_1d', cost_dec, cost_dec),
            'day_3': _paired_day_diff(mtf_bull, old_buy_tpb2, 'ret_3d', cost_dec, cost_dec),
            'day_5': _paired_day_diff(mtf_bull, old_buy_tpb2, 'ret_5d', cost_dec, cost_dec),
            'sim_2r_1r': _paired_day_diff_r(mtf_bull, old_buy_tpb2),
        }
    return out


# ---------------------------------------------------------------------------
# Per-symbol evaluation
# ---------------------------------------------------------------------------

def _build_day_indices(bars_seq: list[Bar], daily_bars: list[Bar]):
    day_end_idx: dict[str, int] = {}
    day_indices: dict[str, list[int]] = defaultdict(list)
    day_close_map: dict[str, float] = {}

    for idx, b in enumerate(bars_seq):
        day_end_idx[b.day] = idx
        day_indices[b.day].append(idx)
        day_close_map[b.day] = b.close

    # Fill any subsequent trading days from daily_bars so tail events still get +1d/+3d/+5d if daily continues
    for db in daily_bars:
        if db.day not in day_close_map:
            day_close_map[db.day] = db.close

    sorted_days = sorted(day_close_map)
    day_to_idx = {d: i for i, d in enumerate(sorted_days)}
    return day_end_idx, day_indices, sorted_days, day_to_idx, day_close_map


def _in_window(day: str, start_date: str | None, end_date: str | None) -> bool:
    if start_date and day < start_date:
        return False
    if end_date and day > end_date:
        return False
    return True


def _deterministic_seed(base_seed: int, code: str, day: str, k: int) -> int:
    digest = hashlib.sha256(f'{base_seed}|{code}|{day}|{k}'.encode('utf-8')).digest()
    return int.from_bytes(digest[:8], 'big')


def evaluate_symbol(
    *,
    code: str,
    profile: radar.MarketProfile,
    input_tf: str,
    daily_bars: list[Bar],
    raw_bars: list[Bar] | None = None,
    low_bars: list[Bar] | None = None,
    mid_bars: list[Bar] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    seed: int = 20261122,
    smc_mod=None,
) -> dict:
    """Evaluate one symbol and return its event lists + stock_days."""
    cost_dec = profile.cost_bp / 1e4
    source_tf_int = 1 if input_tf == '1m' else (5 if input_tf == '5m' else 15)

    if raw_bars is not None:
        if not daily_bars:
            daily_bars = radar.aggregate_daily_from_intraday(raw_bars, profile.market, source_tf=source_tf_int)
        mid_list = radar.resample_bars(raw_bars, profile.market, profile.mid_tf, source_tf=source_tf_int)
        low_list = radar.resample_bars(raw_bars, profile.market, profile.low_tf, source_tf=source_tf_int)
        aux_list = (
            radar.resample_bars(raw_bars, profile.market, profile.aux_mid_tf, source_tf=source_tf_int)
            if profile.aux_mid_tf
            else []
        )
    else:
        assert low_bars is not None and mid_bars is not None
        low_list = low_bars
        mid_list = mid_bars
        aux_list = (
            radar.resample_bars(mid_list, profile.market, profile.aux_mid_tf, source_tf=profile.mid_tf)
            if profile.aux_mid_tf
            else []
        )

    snaps = radar.replay_series(
        low_bars=low_list,
        mid_bars=mid_list,
        daily_bars=daily_bars,
        aux_mid_bars=aux_list,
        profile=profile,
        code=code,
    )

    day_end_idx, day_indices, sorted_days, day_to_idx, day_close_map = _build_day_indices(low_list, daily_bars)
    eval_days = sorted({b.day for b in low_list if _in_window(b.day, start_date, end_date)})

    mtf_bull: list[dict] = []
    mtf_warn: list[dict] = []
    placebo_bull: list[dict] = []
    bull_day_counts: dict[str, int] = defaultdict(int)

    for i, snap in enumerate(snaps):
        day = snap['day']
        if not _in_window(day, start_date, end_date):
            continue
        if not snap['alert']:
            continue
        st = snap['state']
        if st in radar.BULL_ACTION_STATES:
            ev = _measure_event(
                bars_seq=low_list,
                sig_idx=i,
                side='BUY',
                direction=1,
                tf_minutes=profile.low_tf,
                cost_dec=cost_dec,
                day_end_idx=day_end_idx,
                sorted_days=sorted_days,
                day_to_idx=day_to_idx,
                day_close_map=day_close_map,
                stop_price=snap['ref_stop'],
                meta={'code': code, 'state': st, 'trigger': snap['trigger']},
            )
            if ev is not None:
                mtf_bull.append(ev)
                bull_day_counts[day] += 1
        elif st in radar.WARN_ACTION_STATES:
            # Record raw forward LONG return (direction=+1) for Cohort C separation.
            ev = _measure_event(
                bars_seq=low_list,
                sig_idx=i,
                side='WARN',
                direction=1,
                tf_minutes=profile.low_tf,
                cost_dec=cost_dec,
                day_end_idx=day_end_idx,
                sorted_days=sorted_days,
                day_to_idx=day_to_idx,
                day_close_map=day_close_map,
                stop_price=None,
                meta={'code': code, 'state': st, 'trigger': snap['trigger']},
            )
            if ev is not None:
                mtf_warn.append(ev)

    # Same-symbol same-day deterministic placebo random low-TF entries matched to bull event count.
    for day, cnt in sorted(bull_day_counts.items()):
        idxs = day_indices.get(day, [])
        # Eligible bars must have a next bar on the same day (idx < day_end_idx[day])
        elig = [idx for idx in idxs if idx < day_end_idx[day]]
        if not elig:
            continue
        for k in range(cnt):
            rng = random.Random(_deterministic_seed(seed, code, day, k))
            pick = rng.choice(elig)
            # Placebo reference stop: latest confirmed LTF low at pick (if any) for fair 2R/1R comparison
            p_stop = snaps[pick]['ref_stop']
            ev = _measure_event(
                bars_seq=low_list,
                sig_idx=pick,
                side='PLACEBO',
                direction=1,
                tf_minutes=profile.low_tf,
                cost_dec=cost_dec,
                day_end_idx=day_end_idx,
                sorted_days=sorted_days,
                day_to_idx=day_to_idx,
                day_close_map=day_close_map,
                stop_price=p_stop,
                meta={'code': code, 'state': 'PLACEBO'},
            )
            if ev is not None:
                placebo_bull.append(ev)

    # Old 1m smc_watch.py baseline (only in 1m mode)
    old_buy_all: list[dict] = []
    old_buy_tpb2: list[dict] = []
    old_sell_all: list[dict] = []
    old_sell_tpb2: list[dict] = []

    if input_tf == '1m' and raw_bars is not None and smc_mod is not None:
        # Match smc_watch.closed_session cutoffs: HK < 16:00, US <= 16:00
        tick_fn = smc_mod.us_tick if profile.market == 'US' else (
            smc_mod.a_tick if profile.market == 'CN' else smc_mod.hk_tick
        )
        m1_filtered = [
            b for b in raw_bars
            if (profile.market != 'HK' or b.time_key[11:16] < '16:00')
            and (profile.market != 'US' or '09:31' <= b.time_key[11:16] <= '16:00')
        ]
        m1_day_end, m1_day_indices, m1_days, m1_day_to_idx, m1_day_close = _build_day_indices(
            m1_filtered, daily_bars
        )
        for day in eval_days:
            idxs = m1_day_indices.get(day)
            if not idxs:
                continue
            day_start = idxs[0]
            day_bars_tuples = [
                (b.time_key, b.open, b.high, b.low, b.close, b.volume)
                for b in m1_filtered[day_start:idxs[-1] + 1]
            ]
            ms, _d = smc_mod.marks(day_bars_tuples, tick=tick_fn)
            for m in ms:
                abs_idx = day_start + m['i']
                side = m['side']
                direction = 1 if side == 'BUY' else -1
                ev = _measure_event(
                    bars_seq=m1_filtered,
                    sig_idx=abs_idx,
                    side=side,
                    direction=direction,
                    tf_minutes=1,
                    cost_dec=cost_dec,
                    day_end_idx=m1_day_end,
                    sorted_days=m1_days,
                    day_to_idx=m1_day_to_idx,
                    day_close_map=m1_day_close,
                    stop_price=m.get('stop') if direction > 0 else None,
                    meta={'code': code, 'tpb': m['tpb'], 'coarse': m['coarse'], 'trigger': m['trigger']},
                )
                if ev is None:
                    continue
                if side == 'BUY':
                    old_buy_all.append(ev)
                    if not m['coarse']:
                        old_buy_tpb2.append(ev)
                else:
                    old_sell_all.append(ev)
                    if not m['coarse']:
                        old_sell_tpb2.append(ev)

    return {
        'code': code,
        'stock_days': len(eval_days),
        'mtf_bull': mtf_bull,
        'mtf_warn': mtf_warn,
        'placebo_bull': placebo_bull,
        'old_buy_all': old_buy_all,
        'old_buy_tpb2': old_buy_tpb2,
        'old_sell_all': old_sell_all,
        'old_sell_tpb2': old_sell_tpb2,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description='W36 MTF Radar streaming evaluator.')
    p.add_argument('--market', required=True, choices=('hk', 'us', 'cn'))
    p.add_argument('--bars-file', type=Path, help='Multi-symbol CSV/CSV.gz (e.g. hk/bars_1m.csv.gz)')
    p.add_argument('--bars-dir', type=Path, help='Per-symbol CSV/CSV.gz directory (US k1m/k5m or CN)')
    p.add_argument('--daily-file', type=Path, help='Multi-symbol daily CSV/CSV.gz')
    p.add_argument('--daily-dir', type=Path, help='Per-symbol daily CSV/CSV.gz directory')
    p.add_argument('--index-file', type=Path, help='Optional index file (excluded from stock pool)')
    p.add_argument('--hk-low-tf', type=int, choices=(5, 15), default=None, help='HK low-TF (5 or 15)')
    p.add_argument('--input-tf', choices=('1m', '5m', '15m'), default=None, help='Input bar granularity')
    p.add_argument('--symbols', help='Comma-separated symbol filter')
    p.add_argument('--max-symbols', type=int, default=None, help='Maximum number of symbols to process')
    p.add_argument('--start-date', default=None, help='Inclusive start date YYYY-MM-DD for scoring')
    p.add_argument('--end-date', default=None, help='Inclusive end date YYYY-MM-DD for scoring')
    p.add_argument('--seed', type=int, default=20261122, help='Deterministic RNG seed for placebo')
    p.add_argument('--out', type=Path, required=True, help='Output JSON report path')
    return p


def main(argv: list[str] | None = None) -> int:
    t0 = time.time()
    args = build_arg_parser().parse_args(argv)
    mkt = args.market.upper()
    prof = radar.get_profile(mkt, hk_low_tf=args.hk_low_tf)

    if args.input_tf is not None:
        input_tf = args.input_tf
    elif mkt == 'CN':
        input_tf = '15m'
    else:
        input_tf = '1m'

    sym_filter = None
    if args.symbols:
        sym_filter = {_canonical_for_market(s, mkt) for s in args.symbols.split(',') if s.strip()}

    daily_map = _load_daily_from_file(args.daily_file, mkt) if args.daily_file else None
    smc_mod = _load_smc_watch() if input_tf == '1m' else None

    pooled = {
        'mtf_bull': [],
        'mtf_warn': [],
        'placebo_bull': [],
        'old_buy_all': [],
        'old_buy_tpb2': [],
        'old_sell_all': [],
        'old_sell_tpb2': [],
    }
    total_stock_days = 0
    per_symbol_summary: dict[str, dict] = {}
    symbols_done: list[str] = []

    def _consume(res: dict) -> None:
        nonlocal total_stock_days
        code = res['code']
        symbols_done.append(code)
        total_stock_days += res['stock_days']
        for k in pooled:
            pooled[k].extend(res[k])
        per_symbol_summary[code] = _summarize_cohort(
            mtf_bull=res['mtf_bull'],
            mtf_warn=res['mtf_warn'],
            placebo_bull=res['placebo_bull'],
            old_buy_all=res['old_buy_all'],
            old_buy_tpb2=res['old_buy_tpb2'],
            old_sell_all=res['old_sell_all'],
            old_sell_tpb2=res['old_sell_tpb2'],
            stock_days=res['stock_days'],
            cost_dec=prof.cost_bp / 1e4,
            has_old_1m=(input_tf == '1m'),
        )

    if mkt == 'CN' and input_tf == '15m':
        if not args.bars_dir:
            raise SystemExit('--bars-dir is required for CN 15m+60m mode')
        for code, m15, m60, day_bars in _iter_cn_dir_symbols(
            args.bars_dir, args.daily_dir, prof.index_code, sym_filter
        ):
            if args.max_symbols is not None and len(symbols_done) >= args.max_symbols:
                break
            if not day_bars:
                day_bars = _find_daily_for_code(code, daily_map, args.daily_dir)
            res = evaluate_symbol(
                code=code,
                profile=prof,
                input_tf='15m',
                daily_bars=day_bars,
                low_bars=m15,
                mid_bars=m60,
                start_date=args.start_date,
                end_date=args.end_date,
                seed=args.seed,
            )
            _consume(res)
            del m15, m60, day_bars, res
    else:
        if args.bars_file:
            stream = _iter_multi_symbol_file(args.bars_file, mkt, prof.index_code, sym_filter)
        elif args.bars_dir:
            stream = _iter_dir_symbols(args.bars_dir, mkt, prof.index_code, sym_filter)
        else:
            raise SystemExit('Provide either --bars-file or --bars-dir')

        for code, raw_bars in stream:
            if args.max_symbols is not None and len(symbols_done) >= args.max_symbols:
                break
            day_bars = _find_daily_for_code(code, daily_map, args.daily_dir)
            res = evaluate_symbol(
                code=code,
                profile=prof,
                input_tf=input_tf,
                daily_bars=day_bars,
                raw_bars=raw_bars,
                start_date=args.start_date,
                end_date=args.end_date,
                seed=args.seed,
                smc_mod=smc_mod,
            )
            _consume(res)
            del raw_bars, day_bars, res

    summary = _summarize_cohort(
        mtf_bull=pooled['mtf_bull'],
        mtf_warn=pooled['mtf_warn'],
        placebo_bull=pooled['placebo_bull'],
        old_buy_all=pooled['old_buy_all'],
        old_buy_tpb2=pooled['old_buy_tpb2'],
        old_sell_all=pooled['old_sell_all'],
        old_sell_tpb2=pooled['old_sell_tpb2'],
        stock_days=total_stock_days,
        cost_dec=prof.cost_bp / 1e4,
        has_old_1m=(input_tf == '1m'),
    )

    report = {
        'meta': {
            'market': prof.market,
            'input_tf': input_tf,
            'mid_tf': prof.mid_tf,
            'low_tf': prof.low_tf,
            'aux_mid_tf': prof.aux_mid_tf,
            'sma_5d_len': prof.sma_5d_len,
            'cost_bp': prof.cost_bp,
            'seed': args.seed,
            'start_date': args.start_date,
            'end_date': args.end_date,
            'symbols': symbols_done,
            'symbol_count': len(symbols_done),
            'elapsed_sec': round(time.time() - t0, 2),
        },
        'pooled': summary,
        'per_symbol': per_symbol_summary,
    }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')

    mb = summary['mtf_bull']
    c = summary['cohort_c_warning_separation']
    print(
        f"[{prof.market} {prof.mid_tf}m+{prof.low_tf}m | {input_tf}] "
        f"syms={len(symbols_done)} stock_days={total_stock_days} "
        f"bull={mb['count']} ({mb['events_per_stock_day']}/d) "
        f"close_net={mb['intraday_close']['net_mean_bp']}bp (hit={mb['intraday_close']['hit_rate']}) "
        f"+1d_net={mb['day_1']['net_mean_bp']}bp +3d_net={mb['day_3']['net_mean_bp']}bp "
        f"2R1R={mb['sim_2r_1r']['net_expectancy_r']}R "
        f"warn_sep_close={c['to_close']['warn_minus_bull_bp']}bp "
        f"elapsed={report['meta']['elapsed_sec']}s -> {args.out}"
    )
    return 0


if __name__ == '__main__':
    sys.exit(main())
