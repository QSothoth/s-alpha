"""Whitelisted data sources, HKEX raw dqe contract fetcher, non-repainting multi-TF
resampling, zero-safe option ratios, and physical sealed-test locks.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import gzip
import json
import math
import os
from pathlib import Path
import re
from typing import Any, Mapping, Sequence
import urllib.error
import urllib.request

import numpy as np

# ---------------------------------------------------------------------------
# Physical time splits & sealed holdout lock
# ---------------------------------------------------------------------------

DEV_START = "2025-12-01"
DEV_END = "2026-07-31"
SEALED_TEST_START = "2026-08-15"
DEFAULT_MAX_HORIZON_DAYS = 10
SEALED_UNLOCK_ENV = "SIGNAL_LAB_SEALED_UNLOCK"
SEALED_UNLOCK_TOKEN = "ALLOW_SEALED_FINAL_AUDIT"

DEFAULT_DATA_ROOT = Path("/opt/opend-us-options/data/hk-options-universe-v1")
DEFAULT_CACHE_DIR = Path(__file__).resolve().parents[2] / ".cache" / "signal_lab"

HKEX_DQE_URL = "https://www.hkex.com.hk/eng/stat/dmstat/dayrpt/dqe{yymmdd}.htm"
MONTH_MAP = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}


class SealedTestAccessError(RuntimeError):
    """Raised when research code attempts to read sealed holdout dates (>= 2026-08-15)."""


class SplitLeakageError(RuntimeError):
    """Raised when a label or feature crosses the dynamic embargo into the sealed holdout."""


def guard_date_access(date_str: str, *, allow_sealed: bool = False) -> None:
    """Block any read of dates >= SEALED_TEST_START unless explicitly unlocked."""
    if not date_str:
        return
    if date_str >= SEALED_TEST_START:
        if allow_sealed and os.environ.get(SEALED_UNLOCK_ENV) == SEALED_UNLOCK_TOKEN:
            return
        raise SealedTestAccessError(
            f"Sealed holdout date {date_str!r} (>= {SEALED_TEST_START}) is physically locked."
        )


def guard_label_horizon(
    entry_date: str,
    exit_date: str | None,
    *,
    max_horizon_days: int = DEFAULT_MAX_HORIZON_DAYS,
    trading_days: Sequence[str] | None = None,
    split: str = "dev",
    allow_sealed: bool = False,
) -> None:
    """Enforce dynamic embargo so no dev-split entry or forward label touches >= 2026-08-15."""
    if split == "dev":
        if entry_date < DEV_START or entry_date > DEV_END:
            raise SplitLeakageError(
                f"Entry date {entry_date!r} outside dev range [{DEV_START}, {DEV_END}]."
            )
        if exit_date is not None and exit_date >= SEALED_TEST_START:
            raise SplitLeakageError(
                f"Forward label exit_date {exit_date!r} for entry {entry_date!r} "
                f"crosses dynamic embargo into sealed holdout (>= {SEALED_TEST_START})."
            )
        if trading_days is not None and max_horizon_days > 0:
            try:
                idx = trading_days.index(entry_date)
            except ValueError:
                idx = -1
            if idx >= 0:
                end_idx = idx + max_horizon_days
                if end_idx < len(trading_days) and trading_days[end_idx] >= SEALED_TEST_START:
                    raise SplitLeakageError(
                        f"Dynamic embargo violation: entry {entry_date!r} + {max_horizon_days}d "
                        f"= {trading_days[end_idx]!r} >= {SEALED_TEST_START}."
                    )
    else:
        guard_date_access(entry_date, allow_sealed=allow_sealed)
        if exit_date is not None:
            guard_date_access(exit_date, allow_sealed=allow_sealed)


# ---------------------------------------------------------------------------
# Whitelisted Source Registry (explicit fields & ready times)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SourceDefinition:
    name: str
    ready_time: str
    description: str
    fields: frozenset[str]


SOURCE_REGISTRY: dict[str, SourceDefinition] = {
    "hkex_options": SourceDefinition(
        name="hkex_options",
        ready_time="T-1 20:30",
        description="HKEX raw dqe contract-level OTM/deep-OTM/1DTE options (zero-safe ratios & shares)",
        fields=frozenset({
            "opt_has_data",
            "opt_tot_vol",
            "opt_tot_vol_ratio",
            "opt_call_share",
            "opt_put_share",
            "opt_oi_pc_ratio",
            "opt_otm5_cv",
            "opt_otm5_pv",
            "opt_otm5_vol_ratio",
            "opt_otm5_cv_ratio",
            "opt_otm5_pv_ratio",
            "opt_otm5_call_share",
            "opt_otm5_put_share",
            "opt_otm10_cv",
            "opt_otm10_pv",
            "opt_otm10_vol_ratio",
            "opt_otm10_cv_ratio",
            "opt_otm10_pv_ratio",
            "opt_otm10_call_share",
            "opt_otm10_put_share",
            "opt_otm15_cv",
            "opt_otm15_pv",
            "opt_otm15_vol_ratio",
            "opt_otm15_cv_ratio",
            "opt_otm15_pv_ratio",
            "opt_otm15_call_share",
            "opt_otm15_put_share",
            "opt_iv_otm10_cv",
            "opt_iv_otm10_pv",
            "opt_iv_otm10_vol_ratio",
            "opt_iv_otm10_cv_ratio",
            "opt_iv_otm10_pv_ratio",
            "opt_iv_otm10_call_share",
            "opt_iv_otm10_put_share",
            "opt_iv_otm15_cv",
            "opt_iv_otm15_pv",
            "opt_iv_otm15_vol_ratio",
            "opt_iv_otm15_call_share",
            "opt_has_1dte_all",
            "opt_has_1dte_monthly",
            "opt_dte1_all_vol_ratio",
            "opt_dte1_all_cv_ratio",
            "opt_dte1_all_pv_ratio",
            "opt_dte1_all_call_share",
            "opt_dte1_all_put_share",
            "opt_dte1_all_otm5_vol_ratio",
            "opt_dte1_all_otm5_cv_ratio",
            "opt_dte1_all_otm5_pv_ratio",
            "opt_dte1_all_otm5_call_share",
            "opt_dte1_all_otm10_vol_ratio",
            "opt_dte1_all_otm10_cv_ratio",
            "opt_dte1_all_otm10_pv_ratio",
            "opt_dte1_all_otm10_call_share",
            "opt_dte1_all_iv10_vol_ratio",
            "opt_dte1_all_iv10_cv_ratio",
            "opt_dte1_all_iv10_pv_ratio",
            "opt_dte1_all_iv10_call_share",
            "opt_dte1_mon_vol_ratio",
            "opt_dte1_mon_cv_ratio",
            "opt_dte1_mon_pv_ratio",
            "opt_dte1_mon_call_share",
            "opt_dte1_mon_put_share",
            "opt_dte1_mon_otm5_vol_ratio",
            "opt_dte1_mon_otm5_cv_ratio",
            "opt_dte1_mon_otm5_pv_ratio",
            "opt_dte1_mon_otm5_call_share",
            "opt_dte1_mon_otm10_vol_ratio",
            "opt_dte1_mon_otm10_cv_ratio",
            "opt_dte1_mon_otm10_pv_ratio",
            "opt_dte1_mon_otm10_call_share",
            "opt_dte1_mon_iv10_vol_ratio",
            "opt_dte1_mon_iv10_cv_ratio",
            "opt_dte1_mon_iv10_pv_ratio",
            "opt_dte1_mon_iv10_call_share",
            "opt_iv_skew",
            "opt_otm5_oi_chg_diff",
            "opt_vol_oi_ratio",
            "opt_cv_oi_ratio",
            "opt_pv_oi_ratio",
            "opt_oi_tot_chg_ratio",
            "opt_oi_call_chg_ratio",
            "opt_oi_put_chg_ratio",
            "opt_otm10_oi_chg_diff",
            "opt_otm5_fresh_open_call",
            "opt_otm5_fresh_open_put",
            "opt_iv_otm15_cv_ratio",
            "opt_iv_otm15_pv_ratio",
            "opt_iv_otm15_put_share",
            "opt_deep_otm_share",
            "opt_iv10_share_of_tot",
            "opt_call_share_chg_1d",
            "opt_otm5_cv_3d_ratio",
            "opt_iv10_cv_3d_ratio",
            "opt_iv10_pv_3d_ratio",
            "opt_iv_skew_z",
            "opt_dte1_all_iv10_put_share",
            "opt_dte1_mon_iv10_put_share",
            "opt_dte1_mon_iv10_cv",
            "opt_dte1_mon_iv10_pv",
            "opt_dte1_all_iv10_cv",
            "opt_dte1_all_iv10_pv",
            "opt_is_weekly_only_1dte",
            "opt_was_1dte_all_prev1",
            "opt_was_1dte_mon_prev1",
            "opt_was_1dte_mon_prev2",
            "opt_days_since_mon_1dte",
            "opt_prev_dte1_mon_iv10_cv_ratio",
            "opt_prev_dte1_mon_iv10_call_share",
        }),
    ),
    "opend_flow": SourceDefinition(
        name="opend_flow",
        ready_time="T-1 20:30",
        description="OpenD daily capital flow normalized by trailing turnover",
        fields=frozenset({
            "flow_in_ratio",
            "flow_main_ratio",
            "flow_super_ratio",
            "flow_retail_ratio",
            "flow_main_3d_ratio",
            "flow_divergence",
            "flow_main_chg_1d",
            "flow_main_z15",
            "flow_super_3d_ratio",
            "flow_retail_3d_ratio",
        }),
    ),
    "opend_vol": SourceDefinition(
        name="opend_vol",
        ready_time="T-1 20:30",
        description="OpenD daily IV / HV levels, spread, and trailing changes",
        fields=frozenset({
            "vol_iv",
            "vol_hv",
            "vol_iv_hv_diff",
            "vol_iv_chg_1d",
            "vol_iv_chg_5d",
            "vol_iv_rank_20d",
            "vol_iv_hv_ratio",
            "vol_iv_chg_3d",
            "vol_hv_chg_5d",
            "vol_iv_z20",
        }),
    ),
    "daily_bars": SourceDefinition(
        name="daily_bars",
        ready_time="T-1 20:30",
        description="Underlying and HK index daily OHLCV structure (MAs, ATR, drawdown, regime)",
        fields=frozenset({
            "d1_prev_close",
            "d1_ret_1d",
            "d1_ret_3d",
            "d1_ret_5d",
            "d1_ret_20d",
            "d1_atr_pct",
            "d1_dist_ma5",
            "d1_dist_ma20",
            "d1_dist_ma60",
            "d1_drawdown_20d",
            "d1_vol_ratio_15d",
            "d1_close_pos",
            "d1_prev_high_dist",
            "d1_prev_low_dist",
            "d1_hsi_ret_1d",
            "d1_hsi_ret_5d",
            "d1_hsi_trend",
            "d1_hstech_ret_1d",
            "d1_hstech_trend",
            "d1_market_breadth",
            "d1_rel_hsi_1d",
            "d1_rel_hsi_5d",
            "d1_hsi_vol_20d",
            "d1_hstech_ret_5d",
            "d1_hsi_dist_ma20",
            "d1_range_atr_ratio",
            "d1_runup_20d",
        }),
    ),
    "intraday_bars": SourceDefinition(
        name="intraday_bars",
        ready_time="T-day closed 1m bars",
        description="Non-repainting HK session 5m/15m/30m/60m closed bars, VWAP, rel strength, small-over-big TF",
        fields=frozenset({
            *{f"m{tf}_{field}" for tf in (5, 15, 30, 60) for field in (
                "sweep_low", "sweep_high", "range_ratio", "prev_range_ratio",
                "lower_wick", "upper_wick", "pullback_up", "pullback_down", "obv_balance",
            )},
            "intra_or15_hi_dev", "intra_or15_lo_dev", "intra_pm_open_ret",
            "intra_am_high_dev", "intra_am_low_dev", "intra_vwap_cross",
            "intra_vwap_slope_5m", "intra_gap_fill", "intra_gap_pct", "intra_gap_max_fill",
            "m5_sweep_low_6", "m5_sweep_high_6",
            "intra_day_open", "intra_day_high", "intra_day_low", "intra_day_close",
            "intra_min_of_day",
            "intra_is_morning",
            "intra_ret_open",
            "intra_vwap_dev",
            "intra_rel_hsi",
            "intra_rel_hstech",
            "intra_vol_ratio_5m",
            "intra_range_pct",
            "intra_orb15_break",
            "intra_orb30_break",
            "intra_orb15_dist_hi",
            "intra_orb15_dist_lo",
            "intra_pos_in_day_range",
            "intra_pullback_from_hod",
            "intra_bounce_from_lod",
            "intra_vwap_reclaim",
            "intra_am_high_break",
            "intra_pm_vol_accel",
            "intra_close_rally_30m",
            "intra_hsi_ret",
            "intra_hstech_ret",
            "m5_closed",
            "m5_ret",
            "m5_ret_3",
            "m5_body_ratio",
            "m5_close_pos",
            "m5_vol_ratio",
            "m5_trend",
            "m5_break_high_6",
            "m5_break_low_6",
            "m5_vwap_above",
            "m5_pv_agree",
            "m15_closed",
            "m15_ret",
            "m15_ret_2",
            "m15_body_ratio",
            "m15_close_pos",
            "m15_vol_ratio",
            "m15_trend",
            "m15_break_high_4",
            "m15_break_low_4",
            "m15_pv_agree",
            "m30_closed",
            "m30_ret",
            "m30_body_ratio",
            "m30_close_pos",
            "m30_vol_ratio",
            "m30_trend",
            "m30_break_high_3",
            "m30_break_low_3",
            "m60_closed",
            "m60_ret",
            "m60_body_ratio",
            "m60_close_pos",
            "m60_vol_ratio",
            "m60_trend",
            "cov_5m_over_15m",
            "cov_5m_over_30m",
            "cov_5m_vs_30m_hi",
            "cov_5m_vs_30m_lo",
            "cov_5m_engulf_30m",
            "cov_15m_over_60m",
            "cov_15m_vs_60m_hi",
            "cov_15m_vs_60m_lo",
            "cov_5m_turn_count",
        }),
    ),
}

FIELD_TO_SOURCE: dict[str, str] = {
    field: src_name
    for src_name, src_def in SOURCE_REGISTRY.items()
    for field in src_def.fields
}


# ---------------------------------------------------------------------------
# Zero-safe option math helpers (NEVER drop zero-prior or one-sided days!)
# ---------------------------------------------------------------------------

def safe_vol_ratio(vol: float, med15: float, floor: float = 1.0) -> float:
    """Smoothed volume ratio: vol / max(floor, med15). Preserves NaN if input is unavailable, never div-by-0."""
    vf = float(vol)
    if not math.isfinite(vf):
        return math.nan
    v = max(0.0, vf)
    denom = max(float(floor), float(med15) if math.isfinite(med15) else 0.0)
    return v / denom


def safe_one_sided_share(side_vol: float, other_vol: float) -> float:
    """Call/(Call+Put) share in [0, 1]; returns 0.5 when both 0, 1.0 when other=0 & side>0, NaN if unavailable."""
    af = float(side_vol)
    bf = float(other_vol)
    if not (math.isfinite(af) and math.isfinite(bf)):
        return math.nan
    a = max(0.0, af)
    b = max(0.0, bf)
    total = a + b
    if total <= 0.0:
        return 0.5
    return a / total


def rolling_median_causal(values: Sequence[float], window: int = 15) -> list[float]:
    """Strictly causal trailing median over prior `window` observations (t-window .. t-1)."""
    out: list[float] = []
    n = len(values)
    for i in range(n):
        start = max(0, i - window)
        hist = [float(x) for x in values[start:i] if math.isfinite(x)]
        if not hist:
            out.append(0.0)
        else:
            hist.sort()
            m = len(hist)
            mid = m // 2
            out.append(hist[mid] if m % 2 == 1 else 0.5 * (hist[mid - 1] + hist[mid]))
    return out


# ---------------------------------------------------------------------------
# Raw HKEX dqeYYMMDD.htm parser & multi-threaded fetcher
# ---------------------------------------------------------------------------

_SUMMARY_ROW_RE = re.compile(
    r"^([A-Z0-9]{2,5})\s+.*?\((\d{5})\)\s+"
    r"([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+"
    r"([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+(\d+|-)\s*$"
)
_CLOSING_RE = re.compile(r"CLOSING PRICE HK\$\s*([\d,\.]+)")
_DATE_HDR_RE = re.compile(r"AS AT\s+(\d{1,2}\s+[A-Z]{3}\s+\d{4})")
_CONTRACT_RE = re.compile(
    r"^(\d{2}[A-Z]{3}\d{2}|[A-Z]{3}\d{2})\s+"
    r"([\d,]+(?:\.\d+)?)\s+([CP])\s+"
    r"([\d\.,-]+)\s+([\d\.,-]+)\s+([\d\.,-]+)\s+([\d\.,-]+)\s+"
    r"(?:([+\-\d,]+\.\d{2,3})\s+|([+\-\d,]+\.\d{2})|(-)\s+)([\d,]+|-)\s+([\d,]+)\s+([\d,]+)\s+([+\-\d,]+)\s*$"
)


def _parse_int(tok: str) -> int:
    t = tok.strip().replace(",", "")
    if not t or t == "-":
        return 0
    return int(t)


def _parse_exp_token(tok: str, trade_date: date) -> tuple[date | None, bool]:
    """Parse DDMMMYY or MMMYY contract expiry token. Returns (date_or_None, has_day)."""
    if len(tok) == 7 and tok[:2].isdigit():
        day = int(tok[:2])
        mon = MONTH_MAP.get(tok[2:5])
        yr = 2000 + int(tok[5:7])
        if mon is None:
            return None, False
        return date(yr, mon, day), True
    if len(tok) == 5:
        mon = MONTH_MAP.get(tok[:3])
        yr = 2000 + int(tok[3:5])
        if mon is None:
            return None, False
        # Placeholder last weekday of month; refined with monthly mode when needed.
        nxt = date(yr + (1 if mon == 12 else 0), 1 if mon == 12 else mon + 1, 1) - timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt -= timedelta(days=1)
        return nxt, False
    return None, False


def parse_hkex_dqe_html(
    html_text: str,
    trade_date_str: str,
    next_trading_date_str: str | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Parse one HKEX dqeYYMMDD.htm file into per-symbol contract aggregates & integrity audit.

    Verifies per-HKATS-class sum(contract vol/oi) == SUMMARY with 0 mismatch.
    Extracts fixed-deviation OTM (5%/10%/15%), IV-normalized OTM (z>=1.0/1.5),
    and exact DTE=1 (all weekly+monthly vs monthly-only).
    """
    trade_dt = date.fromisoformat(trade_date_str)
    next_td = date.fromisoformat(next_trading_date_str) if next_trading_date_str else None

    date_hdr_match = _DATE_HDR_RE.search(html_text)
    date_header_mismatch = 0
    if date_hdr_match:
        parts = date_hdr_match.group(1).split()
        try:
            hdr_dt = date(int(parts[2]), MONTH_MAP[parts[1]], int(parts[0]))
            if hdr_dt != trade_dt:
                date_header_mismatch = 1
        except Exception:
            date_header_mismatch = 1

    # 1. Parse SUMMARY table
    summary_pos = html_text.find('NAME="SUMMARY"')
    if summary_pos < 0:
        return {}, {"missing_summary": 1, "summary_mismatches": 0, "classes": 0, "contracts": 0}
    next_anchor = html_text.find("<A NAME=", summary_pos + 16)
    summary_sec = html_text[summary_pos:next_anchor] if next_anchor > 0 else html_text[summary_pos:]

    summary_map: dict[str, dict[str, Any]] = {}
    for ln in summary_sec.splitlines():
        m = _SUMMARY_ROW_RE.match(ln.strip())
        if not m:
            continue
        hkats = m.group(1)
        stock_code = f"HK.{m.group(2)}"
        summary_map[hkats] = {
            "symbol": stock_code,
            "tot_vol": _parse_int(m.group(3)),
            "tot_cv": _parse_int(m.group(4)),
            "tot_pv": _parse_int(m.group(5)),
            "tot_oi": _parse_int(m.group(6)),
            "tot_oi_c": _parse_int(m.group(7)),
            "tot_oi_p": _parse_int(m.group(8)),
            "summary_iv": float(m.group(9)) if m.group(9).isdigit() else 0.0,
        }

    # 2. Split class sections and parse contracts
    sec_re = re.compile(r'<A\s+NAME="([A-Z0-9]{2,5})">', re.I)
    anchors = [(m.group(1).upper(), m.start()) for m in sec_re.finditer(html_text)]
    class_contracts: dict[str, tuple[float, list[tuple[date | None, bool, float, str, float, int, int, int]]]] = {}
    expiry_votes_by_ym: dict[tuple[int, int], dict[date, int]] = {}

    total_contracts = 0
    summary_mismatches = 0
    mismatch_classes: list[str] = []
    quarantined_symbols: set[str] = set()

    for idx, (hkats, pos) in enumerate(anchors):
        if hkats == "SUMMARY" or hkats not in summary_map:
            continue
        end_pos = anchors[idx + 1][1] if idx + 1 < len(anchors) else len(html_text)
        sec = html_text[pos:end_pos]
        if "NIL" in sec and "CLOSING PRICE" not in sec:
            continue
        m_close = _CLOSING_RE.search(sec)
        spot = float(m_close.group(1).replace(",", "")) if m_close else 0.0

        rows: list[tuple[date | None, bool, float, str, float, int, int, int]] = []
        cv_sum = pv_sum = oic_sum = oip_sum = 0
        seen_ym_dates: set[date] = set()

        for ln in sec.splitlines():
            s = ln.strip()
            if not s or not (s[0].isdigit() or s[:3] in MONTH_MAP):
                continue
            mc = _CONTRACT_RE.match(s)
            if not mc:
                continue
            exp_dt, has_day = _parse_exp_token(mc.group(1), trade_dt)
            strike = float(mc.group(2).replace(",", ""))
            cp = mc.group(3)
            iv_tok = mc.group(11).replace(",", "")
            iv_val = float(iv_tok) if iv_tok.isdigit() else 0.0
            vol = _parse_int(mc.group(12))
            oi = _parse_int(mc.group(13))
            oi_chg = _parse_int(mc.group(14))
            rows.append((exp_dt, has_day, strike, cp, iv_val, vol, oi, oi_chg))
            total_contracts += 1
            if cp == "C":
                cv_sum += vol
                oic_sum += oi
            else:
                pv_sum += vol
                oip_sum += oi
            if exp_dt is not None and has_day:
                seen_ym_dates.add(exp_dt)

        smeta = summary_map[hkats]
        if (
            cv_sum != smeta["tot_cv"]
            or pv_sum != smeta["tot_pv"]
            or oic_sum != smeta["tot_oi_c"]
            or oip_sum != smeta["tot_oi_p"]
        ):
            summary_mismatches += 1
            mismatch_classes.append(hkats)
            quarantined_symbols.add(smeta["symbol"])
            continue  # Quarantine whole symbol for this date so partial totals are never published!

        for d in seen_ym_dates:
            ym = (d.year, d.month)
            bucket = expiry_votes_by_ym.setdefault(ym, {})
            bucket[d] = bucket.get(d, 0) + 1

        class_contracts[hkats] = (spot, rows)

    # Identify official monthly expiry date per (year, month) as the modal date across classes
    monthly_expiry_by_ym: dict[tuple[int, int], date] = {}
    for ym, votes in expiry_votes_by_ym.items():
        monthly_expiry_by_ym[ym] = max(votes.items(), key=lambda kv: kv[1])[0]

    # 3. Aggregate per underlying symbol (skipping any symbol with a quarantined class)
    per_symbol: dict[str, dict[str, Any]] = {}
    for hkats, (spot, rows) in class_contracts.items():
        smeta = summary_map[hkats]
        sym = smeta["symbol"]
        if sym in quarantined_symbols:
            continue
        rec = per_symbol.get(sym)
        if rec is None:
            rec = {
                "spot": spot,
                "tot_vol": 0, "tot_cv": 0, "tot_pv": 0,
                "tot_oi_c": 0, "tot_oi_p": 0,
                "otm5_cv": 0, "otm5_pv": 0, "otm5_cd": 0, "otm5_pd": 0,
                "otm10_cv": 0, "otm10_pv": 0, "otm10_cd": 0, "otm10_pd": 0,
                "otm15_cv": 0, "otm15_pv": 0,
                "iv_otm10_cv": 0, "iv_otm10_pv": 0,
                "iv_otm15_cv": 0, "iv_otm15_pv": 0,
                "has_1dte_all": 0, "has_1dte_monthly": 0,
                "dte1_all_cv": 0, "dte1_all_pv": 0,
                "dte1_all_otm5_cv": 0, "dte1_all_otm5_pv": 0,
                "dte1_all_otm10_cv": 0, "dte1_all_otm10_pv": 0,
                "dte1_all_iv10_cv": 0, "dte1_all_iv10_pv": 0,
                "dte1_mon_cv": 0, "dte1_mon_pv": 0,
                "dte1_mon_otm5_cv": 0, "dte1_mon_otm5_pv": 0,
                "dte1_mon_otm10_cv": 0, "dte1_mon_otm10_pv": 0,
                "dte1_mon_iv10_cv": 0, "dte1_mon_iv10_pv": 0,
                "iv_c5_num": 0.0, "iv_c5_den": 0.0,
                "iv_p5_num": 0.0, "iv_p5_den": 0.0,
            }
            per_symbol[sym] = rec
        elif rec["spot"] <= 0.0 and spot > 0.0:
            rec["spot"] = spot

        rec["tot_vol"] += smeta["tot_vol"]
        rec["tot_cv"] += smeta["tot_cv"]
        rec["tot_pv"] += smeta["tot_pv"]
        rec["tot_oi_c"] += smeta["tot_oi_c"]
        rec["tot_oi_p"] += smeta["tot_oi_p"]

        if spot <= 0.0:
            continue
        fallback_iv = smeta["summary_iv"] if smeta["summary_iv"] > 0 else 35.0

        for exp_dt, has_day, strike, cp, iv_val, vol, oi, oi_chg in rows:
            if exp_dt is None:
                continue
            ym = (exp_dt.year, exp_dt.month)
            mon_exp = monthly_expiry_by_ym.get(ym)
            if not has_day and mon_exp is not None:
                exp_dt = mon_exp
            is_monthly = (not has_day) or (mon_exp is not None and exp_dt == mon_exp)

            if next_td is not None:
                is_1dte = (exp_dt == next_td)
            else:
                cal_diff = (exp_dt - trade_dt).days
                is_1dte = (cal_diff == 1) or (trade_dt.weekday() == 4 and cal_diff == 3)

            if is_1dte:
                rec["has_1dte_all"] = 1
                if is_monthly:
                    rec["has_1dte_monthly"] = 1

            # Fixed strike deviation OTM
            if cp == "C":
                dev = (strike - spot) / spot
            else:
                dev = (spot - strike) / spot

            # IV-normalized OTM distance z = ln(OTM_ratio) / (sigma * sqrt(T))
            dte_cal = max(1, (exp_dt - trade_dt).days)
            sigma = min(2.50, max(0.10, (iv_val if iv_val > 0 else fallback_iv) / 100.0))
            denom_z = sigma * math.sqrt(dte_cal / 365.0)
            z_otm = (math.log(strike / spot) if cp == "C" else math.log(spot / strike)) / max(1e-6, denom_z)

            # Near-5% OTM IV tracking for skew
            if 0.03 <= dev <= 0.08 and iv_val > 0:
                w = max(1, vol)
                if cp == "C":
                    rec["iv_c5_num"] += iv_val * w
                    rec["iv_c5_den"] += w
                else:
                    rec["iv_p5_num"] += iv_val * w
                    rec["iv_p5_den"] += w

            if vol == 0 and oi_chg == 0:
                continue

            if dev >= 0.05:
                if cp == "C":
                    rec["otm5_cv"] += vol
                    rec["otm5_cd"] += oi_chg
                else:
                    rec["otm5_pv"] += vol
                    rec["otm5_pd"] += oi_chg
            if dev >= 0.10:
                if cp == "C":
                    rec["otm10_cv"] += vol
                    rec["otm10_cd"] += oi_chg
                else:
                    rec["otm10_pv"] += vol
                    rec["otm10_pd"] += oi_chg
            if dev >= 0.15:
                if cp == "C":
                    rec["otm15_cv"] += vol
                else:
                    rec["otm15_pv"] += vol

            if z_otm >= 1.0:
                if cp == "C":
                    rec["iv_otm10_cv"] += vol
                else:
                    rec["iv_otm10_pv"] += vol
            if z_otm >= 1.5:
                if cp == "C":
                    rec["iv_otm15_cv"] += vol
                else:
                    rec["iv_otm15_pv"] += vol

            if is_1dte and vol > 0:
                if cp == "C":
                    rec["dte1_all_cv"] += vol
                    if dev >= 0.05:
                        rec["dte1_all_otm5_cv"] += vol
                    if dev >= 0.10:
                        rec["dte1_all_otm10_cv"] += vol
                    if z_otm >= 1.0:
                        rec["dte1_all_iv10_cv"] += vol
                    if is_monthly:
                        rec["dte1_mon_cv"] += vol
                        if dev >= 0.05:
                            rec["dte1_mon_otm5_cv"] += vol
                        if dev >= 0.10:
                            rec["dte1_mon_otm10_cv"] += vol
                        if z_otm >= 1.0:
                            rec["dte1_mon_iv10_cv"] += vol
                else:
                    rec["dte1_all_pv"] += vol
                    if dev >= 0.05:
                        rec["dte1_all_otm5_pv"] += vol
                    if dev >= 0.10:
                        rec["dte1_all_otm10_pv"] += vol
                    if z_otm >= 1.0:
                        rec["dte1_all_iv10_pv"] += vol
                    if is_monthly:
                        rec["dte1_mon_pv"] += vol
                        if dev >= 0.05:
                            rec["dte1_mon_otm5_pv"] += vol
                        if dev >= 0.10:
                            rec["dte1_mon_otm10_pv"] += vol
                        if z_otm >= 1.0:
                            rec["dte1_mon_iv10_pv"] += vol

    # Finalize IV averages & remove scratch accumulators
    for rec in per_symbol.values():
        rec["iv_c5"] = round(rec.pop("iv_c5_num") / rec.pop("iv_c5_den"), 2) if rec["iv_c5_den"] > 0 else 0.0
        rec["iv_p5"] = round(rec.pop("iv_p5_num") / rec.pop("iv_p5_den"), 2) if rec["iv_p5_den"] > 0 else 0.0

    audit = {
        "date": trade_date_str,
        "classes": len(class_contracts),
        "symbols": len(per_symbol),
        "contracts": total_contracts,
        "summary_mismatches": summary_mismatches,
        "mismatch_classes": mismatch_classes,
        "date_header_mismatch": date_header_mismatch,
        "missing_summary": 0,
    }
    return per_symbol, audit


def _fetch_one_dqe(trade_date_str: str, next_td: str | None, timeout: float = 15.0) -> tuple[str, str, Any]:
    yymmdd = trade_date_str[2:4] + trade_date_str[5:7] + trade_date_str[8:10]
    url = HKEX_DQE_URL.format(yymmdd=yymmdd)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("latin-1", errors="replace")
            parsed, audit = parse_hkex_dqe_html(raw, trade_date_str, next_td)
            return trade_date_str, "ok", (parsed, audit)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return trade_date_str, "404", None
            if attempt == 1:
                return trade_date_str, f"http_{exc.code}", None
        except Exception as exc:
            if attempt == 1:
                return trade_date_str, f"err:{type(exc).__name__}", None
    return trade_date_str, "err", None


def fetch_hkex_dqe_range(
    start_date: str = "2025-11-25",
    end_date: str = "2026-11-27",
    *,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    max_workers: int = 12,
    known_trading_days: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Concurrently fetch raw HKEX dqeYYMMDD.htm across date range (0 OpenD quota),
    verify 0 SUMMARY mismatch, write full cache, and immediately physically truncate
    a dev-only file (<= DEV_END) so research processes never read sealed dates.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    if known_trading_days:
        dates = [d for d in sorted(known_trading_days) if start_date <= d <= end_date]
    else:
        cur = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
        dates = []
        while cur <= end:
            if cur.weekday() < 5:
                dates.append(cur.isoformat())
            cur += timedelta(days=1)

    next_td_map = {dates[i]: (dates[i + 1] if i + 1 < len(dates) else None) for i in range(len(dates))}

    full_by_sym: dict[str, dict[str, dict[str, Any]]] = {}
    ok_dates: list[str] = []
    missing_404: list[str] = []
    failed_dates: dict[str, str] = {}
    total_mismatches = 0
    total_contracts = 0
    date_header_mismatches = 0

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_fetch_one_dqe, d, next_td_map[d]) for d in dates]
        for fut in as_completed(futs):
            d_str, status, payload = fut.result()
            if status == "ok":
                per_sym, audit = payload
                ok_dates.append(d_str)
                total_mismatches += audit["summary_mismatches"]
                total_contracts += audit["contracts"]
                date_header_mismatches += audit["date_header_mismatch"]
                for sym, rec in per_sym.items():
                    full_by_sym.setdefault(sym, {})[d_str] = rec
            elif status == "404":
                missing_404.append(d_str)
            else:
                failed_dates[d_str] = status

    ok_dates.sort()
    missing_404.sort()

    # Physical truncation: dev file contains strictly dates <= DEV_END (never >= SEALED_TEST_START)
    dev_by_sym: dict[str, dict[str, dict[str, Any]]] = {}
    for sym, day_map in full_by_sym.items():
        dev_days = {d: rec for d, rec in day_map.items() if d <= DEV_END}
        if dev_days:
            dev_by_sym[sym] = dev_days

    full_path = cache_dir / "hkex_dqe_raw_full.json.gz"
    dev_path = cache_dir / "hkex_dqe_dev.json.gz"
    audit_path = cache_dir / "hkex_dqe_audit.json"

    with gzip.open(full_path, "wt", encoding="utf-8") as f:
        json.dump(full_by_sym, f, separators=(",", ":"))
    with gzip.open(dev_path, "wt", encoding="utf-8") as f:
        json.dump(dev_by_sym, f, separators=(",", ":"))

    audit_summary = {
        "requested_range": [start_date, end_date],
        "fetched_range": [ok_dates[0], ok_dates[-1]] if ok_dates else [],
        "days_requested": len(dates),
        "days_fetched": len(ok_dates),
        "days_404": len(missing_404),
        "days_failed": len(failed_dates),
        "failed_dates": failed_dates,
        "symbols_count": len(full_by_sym),
        "total_contracts_parsed": total_contracts,
        "summary_mismatches": total_mismatches,
        "date_header_mismatches": date_header_mismatches,
        "dev_cutoff": DEV_END,
        "dev_days_count": len([d for d in ok_dates if d <= DEV_END]),
        "dev_path": str(dev_path),
    }
    audit_path.write_text(json.dumps(audit_summary, indent=2, ensure_ascii=False), encoding="utf-8")
    return audit_summary


# ---------------------------------------------------------------------------
# HKEX daily option feature builder (zero-safe + 21-field fallback)
# ---------------------------------------------------------------------------

def build_hkex_option_features_for_symbol(
    raw_day_map: Mapping[str, Mapping[str, Any]],
    fallback_day_map: Mapping[str, Mapping[str, Any]] | None,
    dates: Sequence[str],
) -> dict[str, dict[str, float]]:
    """Build strictly causal T-1 zero-safe hkex_options features for each trading date T.

    For trade date T, features come from the most recent available HKEX report strictly < T
    (i.e. T-1 20:30 ready), with 15-day trailing medians computed strictly <= T-1.
    """
    # Collect chronologically sorted records across all available option dates
    all_opt_dates = sorted(set(raw_day_map.keys()) | set(fallback_day_map.keys() if fallback_day_map else ()))
    if not all_opt_dates:
        return {}

    def _get_rec(d: str) -> dict[str, float]:
        r = raw_day_map.get(d)
        fb = fallback_day_map.get(d) if fallback_day_map else None
        if r is not None:
            return {
                "tot_vol": float(r["tot_vol"]) if r.get("tot_vol") is not None else math.nan,
                "tot_cv": float(r.get("tot_cv", 0.0)),
                "tot_pv": float(r.get("tot_pv", 0.0)),
                "tot_oi_c": float(r.get("tot_oi_c", 0.0)),
                "tot_oi_p": float(r.get("tot_oi_p", 0.0)),
                "otm5_cv": float(r.get("otm5_cv", 0.0)),
                "otm5_pv": float(r.get("otm5_pv", 0.0)),
                "otm5_cd": float(r.get("otm5_cd", 0.0)),
                "otm5_pd": float(r.get("otm5_pd", 0.0)),
                "otm10_cv": float(r["otm10_cv"]) if r.get("otm10_cv") is not None else math.nan,
                "otm10_pv": float(r["otm10_pv"]) if r.get("otm10_pv") is not None else math.nan,
                "otm10_cd": float(r.get("otm10_cd", 0.0)),
                "otm10_pd": float(r.get("otm10_pd", 0.0)),
                "otm15_cv": float(r.get("otm15_cv", 0.0)),
                "otm15_pv": float(r.get("otm15_pv", 0.0)),
                "iv_otm10_cv": float(r.get("iv_otm10_cv", 0.0)),
                "iv_otm10_pv": float(r.get("iv_otm10_pv", 0.0)),
                "iv_otm15_cv": float(r.get("iv_otm15_cv", 0.0)),
                "iv_otm15_pv": float(r.get("iv_otm15_pv", 0.0)),
                "has_1dte_all": float(r["has_1dte_all"]) if r.get("has_1dte_all") is not None else math.nan,
                "has_1dte_monthly": float(r["has_1dte_monthly"]) if r.get("has_1dte_monthly") is not None else math.nan,
                "dte1_all_cv": float(r.get("dte1_all_cv", 0.0)),
                "dte1_all_pv": float(r.get("dte1_all_pv", 0.0)),
                "dte1_all_otm5_cv": float(r.get("dte1_all_otm5_cv", 0.0)),
                "dte1_all_otm5_pv": float(r.get("dte1_all_otm5_pv", 0.0)),
                "dte1_all_otm10_cv": float(r.get("dte1_all_otm10_cv", 0.0)),
                "dte1_all_otm10_pv": float(r.get("dte1_all_otm10_pv", 0.0)),
                "dte1_all_iv10_cv": float(r.get("dte1_all_iv10_cv", 0.0)),
                "dte1_all_iv10_pv": float(r.get("dte1_all_iv10_pv", 0.0)),
                "dte1_mon_cv": float(r.get("dte1_mon_cv", 0.0)),
                "dte1_mon_pv": float(r.get("dte1_mon_pv", 0.0)),
                "dte1_mon_otm5_cv": float(r.get("dte1_mon_otm5_cv", 0.0)),
                "dte1_mon_otm5_pv": float(r.get("dte1_mon_otm5_pv", 0.0)),
                "dte1_mon_otm10_cv": float(r.get("dte1_mon_otm10_cv", 0.0)),
                "dte1_mon_otm10_pv": float(r.get("dte1_mon_otm10_pv", 0.0)),
                "dte1_mon_iv10_cv": float(r.get("dte1_mon_iv10_cv", 0.0)),
                "dte1_mon_iv10_pv": float(r.get("dte1_mon_iv10_pv", 0.0)),
                "iv_c5": float(r.get("iv_c5", 0.0)),
                "iv_p5": float(r.get("iv_p5", 0.0)),
            }
        # 21-field legacy fallback when raw dqe was unavailable for a historical date:
        # Leave contract-level fields that do NOT exist in legacy schema as NaN (never fabricate!).
        assert fb is not None
        nan = math.nan
        dte1_cv = float(fb.get("dte1_cv", 0.0))
        dte1_pv = float(fb.get("dte1_pv", 0.0))
        has1 = float(fb.get("has_1dte", 0.0))
        return {
            "tot_vol": float(fb.get("tot_vol", 0.0)),
            "tot_cv": float(fb.get("tot_cv", 0.0)),
            "tot_pv": float(fb.get("tot_pv", 0.0)),
            "tot_oi_c": float(fb.get("tot_oi_c", 0.0)),
            "tot_oi_p": float(fb.get("tot_oi_p", 0.0)),
            "otm5_cv": float(fb.get("otm_cv", 0.0)),
            "otm5_pv": float(fb.get("otm_pv", 0.0)),
            "otm5_cd": float(fb.get("otm_cd", 0.0)),
            "otm5_pd": float(fb.get("otm_pd", 0.0)),
            "otm10_cv": nan,
            "otm10_pv": nan,
            "otm10_cd": nan,
            "otm10_pd": nan,
            "otm15_cv": nan,
            "otm15_pv": nan,
            "iv_otm10_cv": nan,
            "iv_otm10_pv": nan,
            "iv_otm15_cv": nan,
            "iv_otm15_pv": nan,
            "has_1dte_all": has1,
            "has_1dte_monthly": nan,
            "dte1_all_cv": dte1_cv,
            "dte1_all_pv": dte1_pv,
            "dte1_all_otm5_cv": nan,
            "dte1_all_otm5_pv": nan,
            "dte1_all_otm10_cv": nan,
            "dte1_all_otm10_pv": nan,
            "dte1_all_iv10_cv": nan,
            "dte1_all_iv10_pv": nan,
            "dte1_mon_cv": nan,
            "dte1_mon_pv": nan,
            "dte1_mon_otm5_cv": nan,
            "dte1_mon_otm5_pv": nan,
            "dte1_mon_otm10_cv": nan,
            "dte1_mon_otm10_pv": nan,
            "dte1_mon_iv10_cv": nan,
            "dte1_mon_iv10_pv": nan,
            "iv_c5": float(fb.get("iv_c5", 0.0)),
            "iv_p5": float(fb.get("iv_p5", 0.0)),
        }

    recs = [_get_rec(d) for d in all_opt_dates]
    series_keys = [
        "tot_vol", "otm5_cv", "otm5_pv", "otm10_cv", "otm10_pv",
        "otm15_cv", "otm15_pv", "iv_otm10_cv", "iv_otm10_pv", "iv_otm15_cv", "iv_otm15_pv",
    ]
    meds: dict[str, list[float]] = {
        k: rolling_median_causal([r[k] for r in recs], 15) for k in series_keys
    }
    med_otm5_tot = rolling_median_causal([r["otm5_cv"] + r["otm5_pv"] for r in recs], 15)
    med_otm10_tot = rolling_median_causal([r["otm10_cv"] + r["otm10_pv"] for r in recs], 15)
    med_otm15_tot = rolling_median_causal([r["otm15_cv"] + r["otm15_pv"] for r in recs], 15)
    med_iv10_tot = rolling_median_causal([r["iv_otm10_cv"] + r["iv_otm10_pv"] for r in recs], 15)
    med_iv15_tot = rolling_median_causal([r["iv_otm15_cv"] + r["iv_otm15_pv"] for r in recs], 15)
    med_cv_tot = rolling_median_causal([r["tot_cv"] for r in recs], 15)
    med_pv_tot = rolling_median_causal([r["tot_pv"] for r in recs], 15)

    by_opt_date: dict[str, dict[str, float]] = {}
    skew_hist: list[float] = []
    days_since_mon = 99
    for i, d in enumerate(all_opt_dates):
        r = recs[i]
        o5_tot = r["otm5_cv"] + r["otm5_pv"]
        o10_tot = r["otm10_cv"] + r["otm10_pv"]
        o15_tot = r["otm15_cv"] + r["otm15_pv"]
        iv10_tot = r["iv_otm10_cv"] + r["iv_otm10_pv"]
        iv15_tot = r["iv_otm15_cv"] + r["iv_otm15_pv"]
        oi_chg_abs = abs(r["otm5_cd"]) + abs(r["otm5_pd"])
        tot_oi = r["tot_oi_c"] + r["tot_oi_p"]

        # Causal previous-day OI & call share deltas
        if i > 0:
            prev_r = recs[i - 1]
            prev_tot_oi = prev_r["tot_oi_c"] + prev_r["tot_oi_p"]
            oi_tot_chg = (tot_oi - prev_tot_oi) / max(1.0, prev_tot_oi)
            oi_c_chg = (r["tot_oi_c"] - prev_r["tot_oi_c"]) / max(1.0, prev_r["tot_oi_c"])
            oi_p_chg = (r["tot_oi_p"] - prev_r["tot_oi_p"]) / max(1.0, prev_r["tot_oi_p"])
            prev_cs = safe_one_sided_share(prev_r["tot_cv"], prev_r["tot_pv"])
            cur_cs = safe_one_sided_share(r["tot_cv"], r["tot_pv"])
            cs_chg_1d = cur_cs - prev_cs if (math.isfinite(cur_cs) and math.isfinite(prev_cs)) else math.nan
            was_1dte_all_p1 = prev_r["has_1dte_all"]
            was_1dte_mon_p1 = prev_r["has_1dte_monthly"]
            prev_mon_iv10_cv_ratio = safe_vol_ratio(prev_r["dte1_mon_iv10_cv"], meds["iv_otm10_cv"][i - 1])
            prev_mon_iv10_cs = safe_one_sided_share(prev_r["dte1_mon_iv10_cv"], prev_r["dte1_mon_iv10_pv"])
        else:
            oi_tot_chg = 0.0
            oi_c_chg = 0.0
            oi_p_chg = 0.0
            cs_chg_1d = 0.0
            was_1dte_all_p1 = 0.0
            was_1dte_mon_p1 = 0.0
            prev_mon_iv10_cv_ratio = 0.0
            prev_mon_iv10_cs = 0.5
        was_1dte_mon_p2 = recs[i - 2]["has_1dte_monthly"] if i >= 2 else 0.0

        # Causal days since monthly 1DTE
        if not math.isfinite(r["has_1dte_monthly"]):
            d_since_mon_val = math.nan
        else:
            if r["has_1dte_monthly"] >= 1.0:
                days_since_mon = 0
            elif days_since_mon < 99:
                days_since_mon += 1
            d_since_mon_val = float(days_since_mon)

        # NaN-safe deep OTM OI diff & shares
        if math.isfinite(r["otm10_cd"]) and math.isfinite(r["otm10_pd"]):
            o10_cd_abs = abs(r["otm10_cd"]) + abs(r["otm10_pd"])
            otm10_oi_diff = (r["otm10_cd"] - r["otm10_pd"]) / max(1.0, o10_cd_abs)
        else:
            otm10_oi_diff = math.nan

        deep_otm_sh = (
            (o10_tot / max(1.0, r["tot_vol"]))
            if (math.isfinite(o10_tot) and math.isfinite(r["tot_vol"]))
            else math.nan
        )
        iv10_tot_sh = (
            (iv10_tot / max(1.0, r["tot_vol"]))
            if (math.isfinite(iv10_tot) and math.isfinite(r["tot_vol"]))
            else math.nan
        )

        # 3-day trailing mean OTM / IV10 volume ratios (strictly <= i)
        w3 = recs[max(0, i - 2):i + 1]
        o5_cv_3d = sum(x["otm5_cv"] for x in w3) / len(w3)
        o5_cv_3d_ratio = safe_vol_ratio(o5_cv_3d, meds["otm5_cv"][i])
        iv10_cv_w3 = [x["iv_otm10_cv"] for x in w3 if math.isfinite(x["iv_otm10_cv"])]
        iv10_pv_w3 = [x["iv_otm10_pv"] for x in w3 if math.isfinite(x["iv_otm10_pv"])]
        iv10_cv_3d_ratio = safe_vol_ratio(sum(iv10_cv_w3) / len(iv10_cv_w3), meds["iv_otm10_cv"][i]) if (math.isfinite(r["iv_otm10_cv"]) and iv10_cv_w3) else math.nan
        iv10_pv_3d_ratio = safe_vol_ratio(sum(iv10_pv_w3) / len(iv10_pv_w3), meds["iv_otm10_pv"][i]) if (math.isfinite(r["iv_otm10_pv"]) and iv10_pv_w3) else math.nan

        # Causal 20d z-score of IV skew
        iv_skew = r["iv_c5"] - r["iv_p5"]
        skew_hist.append(iv_skew)
        sw = [x for x in skew_hist[-20:] if math.isfinite(x)]
        if len(sw) >= 5:
            sm = sum(sw) / len(sw)
            sv = math.sqrt(sum((x - sm) ** 2 for x in sw) / len(sw))
            iv_skew_z = (iv_skew - sm) / max(1.0, sv)
        else:
            iv_skew_z = 0.0

        if not math.isfinite(r["has_1dte_monthly"]):
            is_weekly_only = math.nan
        else:
            is_weekly_only = 1.0 if (r["has_1dte_all"] >= 1.0 and r["has_1dte_monthly"] < 1.0) else 0.0

        by_opt_date[d] = {
            "opt_has_data": 1.0,
            "opt_tot_vol": r["tot_vol"],
            "opt_tot_vol_ratio": safe_vol_ratio(r["tot_vol"], meds["tot_vol"][i]),
            "opt_call_share": safe_one_sided_share(r["tot_cv"], r["tot_pv"]),
            "opt_put_share": safe_one_sided_share(r["tot_pv"], r["tot_cv"]),
            "opt_oi_pc_ratio": r["tot_oi_p"] / max(1.0, r["tot_oi_c"]),
            "opt_otm5_cv": r["otm5_cv"],
            "opt_otm5_pv": r["otm5_pv"],
            "opt_otm5_vol_ratio": safe_vol_ratio(o5_tot, med_otm5_tot[i]),
            "opt_otm5_cv_ratio": safe_vol_ratio(r["otm5_cv"], meds["otm5_cv"][i]),
            "opt_otm5_pv_ratio": safe_vol_ratio(r["otm5_pv"], meds["otm5_pv"][i]),
            "opt_otm5_call_share": safe_one_sided_share(r["otm5_cv"], r["otm5_pv"]),
            "opt_otm5_put_share": safe_one_sided_share(r["otm5_pv"], r["otm5_cv"]),
            "opt_otm10_cv": r["otm10_cv"],
            "opt_otm10_pv": r["otm10_pv"],
            "opt_otm10_vol_ratio": safe_vol_ratio(o10_tot, med_otm10_tot[i]),
            "opt_otm10_cv_ratio": safe_vol_ratio(r["otm10_cv"], meds["otm10_cv"][i]),
            "opt_otm10_pv_ratio": safe_vol_ratio(r["otm10_pv"], meds["otm10_pv"][i]),
            "opt_otm10_call_share": safe_one_sided_share(r["otm10_cv"], r["otm10_pv"]),
            "opt_otm10_put_share": safe_one_sided_share(r["otm10_pv"], r["otm10_cv"]),
            "opt_otm15_cv": r["otm15_cv"],
            "opt_otm15_pv": r["otm15_pv"],
            "opt_otm15_vol_ratio": safe_vol_ratio(o15_tot, med_otm15_tot[i]),
            "opt_otm15_cv_ratio": safe_vol_ratio(r["otm15_cv"], meds["otm15_cv"][i]),
            "opt_otm15_pv_ratio": safe_vol_ratio(r["otm15_pv"], meds["otm15_pv"][i]),
            "opt_otm15_call_share": safe_one_sided_share(r["otm15_cv"], r["otm15_pv"]),
            "opt_otm15_put_share": safe_one_sided_share(r["otm15_pv"], r["otm15_cv"]),
            "opt_iv_otm10_cv": r["iv_otm10_cv"],
            "opt_iv_otm10_pv": r["iv_otm10_pv"],
            "opt_iv_otm10_vol_ratio": safe_vol_ratio(iv10_tot, med_iv10_tot[i]),
            "opt_iv_otm10_cv_ratio": safe_vol_ratio(r["iv_otm10_cv"], meds["iv_otm10_cv"][i]),
            "opt_iv_otm10_pv_ratio": safe_vol_ratio(r["iv_otm10_pv"], meds["iv_otm10_pv"][i]),
            "opt_iv_otm10_call_share": safe_one_sided_share(r["iv_otm10_cv"], r["iv_otm10_pv"]),
            "opt_iv_otm10_put_share": safe_one_sided_share(r["iv_otm10_pv"], r["iv_otm10_cv"]),
            "opt_iv_otm15_cv": r["iv_otm15_cv"],
            "opt_iv_otm15_pv": r["iv_otm15_pv"],
            "opt_iv_otm15_vol_ratio": safe_vol_ratio(iv15_tot, med_iv15_tot[i]),
            "opt_iv_otm15_cv_ratio": safe_vol_ratio(r["iv_otm15_cv"], meds["iv_otm15_cv"][i]),
            "opt_iv_otm15_pv_ratio": safe_vol_ratio(r["iv_otm15_pv"], meds["iv_otm15_pv"][i]),
            "opt_iv_otm15_call_share": safe_one_sided_share(r["iv_otm15_cv"], r["iv_otm15_pv"]),
            "opt_iv_otm15_put_share": safe_one_sided_share(r["iv_otm15_pv"], r["iv_otm15_cv"]),
            "opt_has_1dte_all": r["has_1dte_all"],
            "opt_has_1dte_monthly": r["has_1dte_monthly"],
            # Normalize 1DTE volumes against stock's normal daily total/OTM median (since 1DTE only occurs on expiry-1 days)
            "opt_dte1_all_vol_ratio": safe_vol_ratio(r["dte1_all_cv"] + r["dte1_all_pv"], meds["tot_vol"][i]),
            "opt_dte1_all_cv_ratio": safe_vol_ratio(r["dte1_all_cv"], med_cv_tot[i]),
            "opt_dte1_all_pv_ratio": safe_vol_ratio(r["dte1_all_pv"], med_pv_tot[i]),
            "opt_dte1_all_call_share": safe_one_sided_share(r["dte1_all_cv"], r["dte1_all_pv"]),
            "opt_dte1_all_put_share": safe_one_sided_share(r["dte1_all_pv"], r["dte1_all_cv"]),
            "opt_dte1_all_otm5_vol_ratio": safe_vol_ratio(r["dte1_all_otm5_cv"] + r["dte1_all_otm5_pv"], med_otm5_tot[i]),
            "opt_dte1_all_otm5_cv_ratio": safe_vol_ratio(r["dte1_all_otm5_cv"], meds["otm5_cv"][i]),
            "opt_dte1_all_otm5_pv_ratio": safe_vol_ratio(r["dte1_all_otm5_pv"], meds["otm5_pv"][i]),
            "opt_dte1_all_otm5_call_share": safe_one_sided_share(r["dte1_all_otm5_cv"], r["dte1_all_otm5_pv"]),
            "opt_dte1_all_otm10_vol_ratio": safe_vol_ratio(r["dte1_all_otm10_cv"] + r["dte1_all_otm10_pv"], med_otm10_tot[i]),
            "opt_dte1_all_otm10_cv_ratio": safe_vol_ratio(r["dte1_all_otm10_cv"], meds["otm10_cv"][i]),
            "opt_dte1_all_otm10_pv_ratio": safe_vol_ratio(r["dte1_all_otm10_pv"], meds["otm10_pv"][i]),
            "opt_dte1_all_otm10_call_share": safe_one_sided_share(r["dte1_all_otm10_cv"], r["dte1_all_otm10_pv"]),
            "opt_dte1_all_iv10_vol_ratio": safe_vol_ratio(r["dte1_all_iv10_cv"] + r["dte1_all_iv10_pv"], med_iv10_tot[i]),
            "opt_dte1_all_iv10_cv_ratio": safe_vol_ratio(r["dte1_all_iv10_cv"], meds["iv_otm10_cv"][i]),
            "opt_dte1_all_iv10_pv_ratio": safe_vol_ratio(r["dte1_all_iv10_pv"], meds["iv_otm10_pv"][i]),
            "opt_dte1_all_iv10_call_share": safe_one_sided_share(r["dte1_all_iv10_cv"], r["dte1_all_iv10_pv"]),
            "opt_dte1_all_iv10_put_share": safe_one_sided_share(r["dte1_all_iv10_pv"], r["dte1_all_iv10_cv"]),
            "opt_dte1_all_iv10_cv": r["dte1_all_iv10_cv"],
            "opt_dte1_all_iv10_pv": r["dte1_all_iv10_pv"],
            "opt_dte1_mon_vol_ratio": safe_vol_ratio(r["dte1_mon_cv"] + r["dte1_mon_pv"], meds["tot_vol"][i]),
            "opt_dte1_mon_cv_ratio": safe_vol_ratio(r["dte1_mon_cv"], med_cv_tot[i]),
            "opt_dte1_mon_pv_ratio": safe_vol_ratio(r["dte1_mon_pv"], med_pv_tot[i]),
            "opt_dte1_mon_call_share": safe_one_sided_share(r["dte1_mon_cv"], r["dte1_mon_pv"]),
            "opt_dte1_mon_put_share": safe_one_sided_share(r["dte1_mon_pv"], r["dte1_mon_cv"]),
            "opt_dte1_mon_otm5_vol_ratio": safe_vol_ratio(r["dte1_mon_otm5_cv"] + r["dte1_mon_otm5_pv"], med_otm5_tot[i]),
            "opt_dte1_mon_otm5_cv_ratio": safe_vol_ratio(r["dte1_mon_otm5_cv"], meds["otm5_cv"][i]),
            "opt_dte1_mon_otm5_pv_ratio": safe_vol_ratio(r["dte1_mon_otm5_pv"], meds["otm5_pv"][i]),
            "opt_dte1_mon_otm5_call_share": safe_one_sided_share(r["dte1_mon_otm5_cv"], r["dte1_mon_otm5_pv"]),
            "opt_dte1_mon_otm10_vol_ratio": safe_vol_ratio(r["dte1_mon_otm10_cv"] + r["dte1_mon_otm10_pv"], med_otm10_tot[i]),
            "opt_dte1_mon_otm10_cv_ratio": safe_vol_ratio(r["dte1_mon_otm10_cv"], meds["otm10_cv"][i]),
            "opt_dte1_mon_otm10_pv_ratio": safe_vol_ratio(r["dte1_mon_otm10_pv"], meds["otm10_pv"][i]),
            "opt_dte1_mon_otm10_call_share": safe_one_sided_share(r["dte1_mon_otm10_cv"], r["dte1_mon_otm10_pv"]),
            "opt_dte1_mon_iv10_vol_ratio": safe_vol_ratio(r["dte1_mon_iv10_cv"] + r["dte1_mon_iv10_pv"], med_iv10_tot[i]),
            "opt_dte1_mon_iv10_cv_ratio": safe_vol_ratio(r["dte1_mon_iv10_cv"], meds["iv_otm10_cv"][i]),
            "opt_dte1_mon_iv10_pv_ratio": safe_vol_ratio(r["dte1_mon_iv10_pv"], meds["iv_otm10_pv"][i]),
            "opt_dte1_mon_iv10_call_share": safe_one_sided_share(r["dte1_mon_iv10_cv"], r["dte1_mon_iv10_pv"]),
            "opt_dte1_mon_iv10_put_share": safe_one_sided_share(r["dte1_mon_iv10_pv"], r["dte1_mon_iv10_cv"]),
            "opt_dte1_mon_iv10_cv": r["dte1_mon_iv10_cv"],
            "opt_dte1_mon_iv10_pv": r["dte1_mon_iv10_pv"],
            "opt_iv_skew": iv_skew,
            "opt_otm5_oi_chg_diff": (r["otm5_cd"] - r["otm5_pd"]) / max(1.0, oi_chg_abs),
            "opt_vol_oi_ratio": r["tot_vol"] / max(1.0, tot_oi),
            "opt_cv_oi_ratio": r["tot_cv"] / max(1.0, r["tot_oi_c"]),
            "opt_pv_oi_ratio": r["tot_pv"] / max(1.0, r["tot_oi_p"]),
            "opt_oi_tot_chg_ratio": oi_tot_chg,
            "opt_oi_call_chg_ratio": oi_c_chg,
            "opt_oi_put_chg_ratio": oi_p_chg,
            "opt_otm10_oi_chg_diff": otm10_oi_diff,
            "opt_otm5_fresh_open_call": r["otm5_cd"] / max(1.0, r["otm5_cv"]),
            "opt_otm5_fresh_open_put": r["otm5_pd"] / max(1.0, r["otm5_pv"]),
            "opt_deep_otm_share": deep_otm_sh,
            "opt_iv10_share_of_tot": iv10_tot_sh,
            "opt_call_share_chg_1d": cs_chg_1d,
            "opt_otm5_cv_3d_ratio": o5_cv_3d_ratio,
            "opt_iv10_cv_3d_ratio": iv10_cv_3d_ratio,
            "opt_iv10_pv_3d_ratio": iv10_pv_3d_ratio,
            "opt_iv_skew_z": iv_skew_z,
            "opt_is_weekly_only_1dte": is_weekly_only,
            "opt_was_1dte_all_prev1": was_1dte_all_p1,
            "opt_was_1dte_mon_prev1": was_1dte_mon_p1,
            "opt_was_1dte_mon_prev2": was_1dte_mon_p2,
            "opt_days_since_mon_1dte": d_since_mon_val,
            "opt_prev_dte1_mon_iv10_cv_ratio": prev_mon_iv10_cv_ratio,
            "opt_prev_dte1_mon_iv10_call_share": prev_mon_iv10_cs,
        }

    # Align strictly T-1: trade date T gets the IMMEDIATELY preceding trading day strictly < T
    # (never carries forward stale expired 1DTE across missing option days!).
    out: dict[str, dict[str, float]] = {}
    ptr = -1
    for i_d, d in enumerate(dates):
        while ptr + 1 < len(all_opt_dates) and all_opt_dates[ptr + 1] < d:
            ptr += 1
        if ptr >= 0:
            prev_d = all_opt_dates[ptr]
            prev_expected = dates[i_d - 1] if i_d > 0 else None
            if prev_expected is not None:
                if prev_d == prev_expected:
                    out[d] = by_opt_date[prev_d]
            else:
                # Without a full calendar, only accept the exact previous weekday (Fri->Mon allowed, Wed->Fri rejected!)
                cur_dt = date.fromisoformat(d)
                expected_prev_wd = cur_dt - timedelta(days=3 if cur_dt.weekday() == 0 else 1)
                if prev_d == expected_prev_wd.isoformat():
                    out[d] = by_opt_date[prev_d]
    return out


# ---------------------------------------------------------------------------
# Non-repainting HK session multi-TF intraday feature engine (5m/15m/30m/60m)
# ---------------------------------------------------------------------------

def _hk_session_slot(hhmm: str) -> int:
    """Map HK OpenD end-stamped minute HH:MM to trading minute index 0..329:
    AM 09:31..12:00 -> 0..149 (150 bars); PM 13:01..16:00 -> 150..329 (180 bars).
    Opening auction 09:30 and outside-session bars return -1.
    """
    hh = int(hhmm[:2])
    mm = int(hhmm[3:5])
    total = hh * 60 + mm
    if 571 <= total <= 720:
        return total - 571
    if 781 <= total <= 960:
        return 150 + (total - 781)
    return -1


def compute_non_repainting_intraday_features(
    time_keys: Sequence[str],
    opens: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    volumes: np.ndarray,
    hsi_ret_open: np.ndarray | None = None,
    hstech_ret_open: np.ndarray | None = None,
    prev_close: float | None = None,
) -> dict[str, np.ndarray]:
    """Compute strictly causal, non-repainting 5m/15m/30m/60m closed bar features for one HK day.

    Invariant: for every index t, every returned feature depends ONLY on bars [0..t].
    Modifying bars [t+1..N-1] MUST produce bit-identical values at all indices <= t.
    """
    n = len(closes)
    if any(len(x) != n for x in (time_keys, opens, highs, lows, volumes)):
        raise ValueError("Intraday OHLCV and time arrays must have equal lengths")
    if any(x is not None and len(x) != n for x in (hsi_ret_open, hstech_ret_open)):
        raise ValueError("Benchmark return arrays must align with intraday bars")
    slots = np.array([_hk_session_slot(tk[11:16] if len(tk) >= 16 else tk[:5]) for tk in time_keys], dtype=np.int32)

    # Pre-allocate output arrays (all float64, initialized to 0.0)
    out: dict[str, np.ndarray] = {
        k: np.zeros(n, dtype=np.float64) for k in SOURCE_REGISTRY["intraday_bars"].fields
    }
    if n == 0:
        return out

    day_open = float(opens[0]) if opens[0] > 0 else float(closes[0])
    cum_pv = 0.0
    cum_vol = 0.0
    day_high = -1e18
    day_low = 1e18
    orb15_high = -1e18
    orb15_low = 1e18
    orb30_high = -1e18
    orb30_low = 1e18
    am_vol_sum = 0.0
    am_bar_count = 0
    vwap_side_hist: list[int] = []  # -1 below vwap, +1 above vwap, 0 at vwap

    # Maintain closed higher-timeframe bar histories per timeframe (strictly causal)
    # Each closed bar tuple: (open, high, low, close, vol, vwap_at_close)
    tf_list = (5, 15, 30, 60)
    cur_bucket: dict[int, int] = {tf: -1 for tf in tf_list}
    bucket_counts = {tf: 0 for tf in tf_list}
    cur_bar: dict[int, list[float]] = {tf: [0.0, 0.0, 0.0, 0.0, 0.0] for tf in tf_list}
    closed_bars: dict[int, list[tuple[float, float, float, float, float]]] = {tf: [] for tf in tf_list}
    ema_fast: dict[int, float] = {tf: 0.0 for tf in tf_list}
    ema_slow: dict[int, float] = {tf: 0.0 for tf in tf_list}

    # Track last-closed snapshot values so non-boundary minutes carry forward strictly closed TF state
    last_tf_state: dict[int, dict[str, float]] = {
        5: {"ret": 0.0, "ret_3": 0.0, "body": 0.0, "cpos": 0.5, "vr": 0.0, "trend": 0.0, "bh6": 0.0, "bl6": 0.0, "pva": 0.0, "hi": 0.0, "lo": 0.0, "close": 0.0, "open": 0.0, "turn": 0.0},
        15: {"ret": 0.0, "ret_2": 0.0, "body": 0.0, "cpos": 0.5, "vr": 0.0, "trend": 0.0, "bh4": 0.0, "bl4": 0.0, "pva": 0.0, "hi": 0.0, "lo": 0.0, "close": 0.0, "open": 0.0},
        30: {"ret": 0.0, "body": 0.0, "cpos": 0.5, "vr": 0.0, "trend": 0.0, "bh3": 0.0, "bl3": 0.0, "hi": 0.0, "lo": 0.0, "close": 0.0, "open": 0.0},
        60: {"ret": 0.0, "body": 0.0, "cpos": 0.5, "vr": 0.0, "trend": 0.0, "hi": 0.0, "lo": 0.0, "close": 0.0, "open": 0.0},
    }

    vol_hist_1m: list[float] = []
    extra_fields = ("sweep_low", "sweep_high", "range_ratio", "prev_range_ratio",
                    "lower_wick", "upper_wick", "pullback_up", "pullback_down", "obv_balance")
    extra_state = {tf: {k: math.nan for k in extra_fields} for tf in tf_list}
    or_high, or_low = -math.inf, math.inf
    or_count = 0
    strict_sweep_low = math.nan
    strict_sweep_high = math.nan
    am_high, am_low = -math.inf, math.inf
    pm_open = math.nan
    vwap_history: list[tuple[int, float]] = []
    previous_vwap_dev = math.nan
    for key in ("intra_or15_hi_dev", "intra_or15_lo_dev", "intra_pm_open_ret",
                "intra_am_high_dev", "intra_am_low_dev", "intra_vwap_slope_5m",
                "intra_gap_fill", "intra_gap_pct", "intra_gap_max_fill",
                "m5_sweep_low_6", "m5_sweep_high_6"):
        out[key].fill(math.nan)

    def _close_tf_bar(tf: int, bar: list[float]) -> None:
        nonlocal strict_sweep_low, strict_sweep_high
        bo, bh, bl, bc, bv = bar[0], bar[1], bar[2], bar[3], bar[4]
        hist = closed_bars[tf]
        # Compute volume ratio against prior closed bars of this TF
        prev_vols = [b[4] for b in hist[-15:]]
        if prev_vols:
            sv = sorted(prev_vols)
            m = len(sv)
            med_v = sv[m // 2] if m % 2 == 1 else 0.5 * (sv[m // 2 - 1] + sv[m // 2])
        else:
            med_v = bv
        vr = bv / max(1.0, med_v) if med_v > 0 else (1.0 if bv > 0 else 0.0)
        ret = (bc / bo - 1.0) if bo > 0 else 0.0
        rng = bh - bl
        body = abs(bc - bo) / rng if rng > 1e-12 else 0.0
        cpos = (bc - bl) / rng if rng > 1e-12 else 0.5

        if not hist:
            ema_fast[tf] = bc
            ema_slow[tf] = bc
        else:
            ema_fast[tf] = (2.0 / 6.0) * bc + (4.0 / 6.0) * ema_fast[tf]
            ema_slow[tf] = (2.0 / 11.0) * bc + (9.0 / 11.0) * ema_slow[tf]
        trend = 1.0 if (bc > ema_fast[tf] and ema_fast[tf] > ema_slow[tf]) else (
            -1.0 if (bc < ema_fast[tf] and ema_fast[tf] < ema_slow[tf]) else 0.0
        )

        st = last_tf_state[tf]
        st["ret"] = ret
        st["body"] = body
        st["cpos"] = cpos
        st["vr"] = vr
        st["trend"] = trend
        st["hi"] = bh
        st["lo"] = bl
        st["close"] = bc
        st["open"] = bo

        if tf == 5:
            st["ret_3"] = (bc / hist[-3][3] - 1.0) if len(hist) >= 3 and hist[-3][3] > 0 else ret
            prev_h = max((b[1] for b in hist[-6:]), default=bh)
            prev_l = min((b[2] for b in hist[-6:]), default=bl)
            st["bh6"] = 1.0 if (len(hist) >= 2 and bc > prev_h) else 0.0
            st["bl6"] = 1.0 if (len(hist) >= 2 and bc < prev_l) else 0.0
            st["pva"] = math.copysign(math.log1p(max(0.0, vr)), ret) if abs(ret) > 1e-9 else 0.0
            # Consecutive 5m direction count
            if ret > 0:
                st["turn"] = st["turn"] + 1.0 if st["turn"] > 0 else 1.0
            elif ret < 0:
                st["turn"] = st["turn"] - 1.0 if st["turn"] < 0 else -1.0
            else:
                st["turn"] = 0.0
        elif tf == 15:
            st["ret_2"] = (bc / hist[-2][3] - 1.0) if len(hist) >= 2 and hist[-2][3] > 0 else ret
            prev_h = max((b[1] for b in hist[-4:]), default=bh)
            prev_l = min((b[2] for b in hist[-4:]), default=bl)
            st["bh4"] = 1.0 if (len(hist) >= 2 and bc > prev_h) else 0.0
            st["bl4"] = 1.0 if (len(hist) >= 2 and bc < prev_l) else 0.0
            st["pva"] = math.copysign(math.log1p(max(0.0, vr)), ret) if abs(ret) > 1e-9 else 0.0
        elif tf == 30:
            prev_h = max((b[1] for b in hist[-3:]), default=bh)
            prev_l = min((b[2] for b in hist[-3:]), default=bl)
            st["bh3"] = 1.0 if (len(hist) >= 1 and bc > prev_h) else 0.0
            st["bl3"] = 1.0 if (len(hist) >= 1 and bc < prev_l) else 0.0

        ex = extra_state[tf]
        prior = hist[-6:]
        ranges = [b[1] - b[2] for b in prior]
        med_range = float(np.median(ranges)) if ranges else math.nan
        ex["prev_range_ratio"] = ex["range_ratio"]
        ex["range_ratio"] = rng / med_range if med_range > 0 else math.nan
        ex["lower_wick"] = (min(bo, bc) - bl) / rng if rng > 0 else 0.0
        ex["upper_wick"] = (bh - max(bo, bc)) / rng if rng > 0 else 0.0
        ex["sweep_low"] = float(bool(prior) and bl < min(b[2] for b in prior) < bc)
        ex["sweep_high"] = float(bool(prior) and bh > max(b[1] for b in prior) > bc)
        ex["pullback_up"] = float(len(hist) >= 2 and hist[-1][3] > hist[-2][3] and bc < bo and bv < hist[-1][4])
        ex["pullback_down"] = float(len(hist) >= 2 and hist[-1][3] < hist[-2][3] and bc > bo and bv < hist[-1][4])
        obv_bars = prior + [(bo, bh, bl, bc, bv)]
        signed = sum((1 if b[3] > a[3] else -1 if b[3] < a[3] else 0) * b[4]
                     for a, b in zip(obv_bars, obv_bars[1:]))
        obv_vol = sum(b[4] for b in obv_bars[1:])
        ex["obv_balance"] = signed / obv_vol if obv_vol > 0 else math.nan
        if tf == 5:
            strict_sweep_low = float(bl < min(b[2] for b in prior) < bc) if len(prior) == 6 else math.nan
            strict_sweep_high = float(bh > max(b[1] for b in prior) > bc) if len(prior) == 6 else math.nan
        hist.append((bo, bh, bl, bc, bv))

    for i in range(n):
        slot = int(slots[i])
        o = float(opens[i])
        h = float(highs[i])
        l = float(lows[i])
        c = float(closes[i])
        v = float(volumes[i])
        if slot < 0 or not all(math.isfinite(x) for x in (o, h, l, c, v)) or min(o, h, l, c) <= 0 or v < 0:
            for arr in out.values():
                arr[i] = math.nan
            # A missing/invalid minute cannot silently become a valid closed TF bar.
            for tf in tf_list:
                cur_bucket[tf] = -1
            continue

        if h > day_high:
            day_high = h
        if l < day_low:
            day_low = l
        if 0 <= slot < 15:
            if h > orb15_high:
                orb15_high = h
            if l < orb15_low:
                orb15_low = l
        if 0 <= slot < 30:
            if h > orb30_high:
                orb30_high = h
            if l < orb30_low:
                orb30_low = l
        if 0 <= slot < 150:
            if h > am_high:
                am_high = h
            if l < am_low:
                am_low = l
            am_vol_sum += v
            am_bar_count += 1
        cum_pv += c * v
        cum_vol += v
        vwap = (cum_pv / cum_vol) if cum_vol > 0 else math.nan
        vwap_side_now = (1 if c > vwap else (-1 if c < vwap else 0)) if math.isfinite(vwap) else 0
        recent_vwap_sides = vwap_side_hist[-15:]
        vwap_side_hist.append(vwap_side_now)

        vol_hist_1m.append(v)
        v5_now = sum(vol_hist_1m[-5:])
        v5_prev = vol_hist_1m[:-5]
        if len(v5_prev) >= 5:
            chunks = [sum(v5_prev[j:j + 5]) for j in range(max(0, len(v5_prev) - 45), len(v5_prev) - 4, 5)]
            chunks.sort()
            med_v5 = chunks[len(chunks) // 2] if chunks else v5_now
        else:
            med_v5 = v5_now

        # Determine session-aligned bucket for each TF (AM 0..149, PM 150..329)
        closed_flags = {5: 0.0, 15: 0.0, 30: 0.0, 60: 0.0}
        if slot >= 0:
            sess = 0 if slot < 150 else 1
            sess_off = slot if sess == 0 else (slot - 150)
            sess_len = 150 if sess == 0 else 180
            for tf in tf_list:
                b_id = sess * 1000 + (sess_off // tf)
                if cur_bucket[tf] != b_id:
                    # Incomplete buckets are discarded, never represented as a full bar.
                    cur_bucket[tf] = b_id
                    bucket_counts[tf] = 1
                    cur_bar[tf] = [o, h, l, c, v]
                else:
                    b = cur_bar[tf]
                    if h > b[1]:
                        b[1] = h
                    if l < b[2]:
                        b[2] = l
                    b[3] = c
                    b[4] += v
                    bucket_counts[tf] += 1

                # Exact bucket boundary close (strictly non-repainting!)
                is_bucket_end = ((sess_off + 1) % tf == 0) or (sess_off + 1 == sess_len)
                if is_bucket_end:
                    expected = min(tf, sess_len - (sess_off // tf) * tf)
                    if bucket_counts[tf] == expected:
                        _close_tf_bar(tf, cur_bar[tf])
                        closed_flags[tf] = 1.0
                    cur_bucket[tf] = -1

        out["intra_day_open"][i] = day_open
        out["intra_day_high"][i] = day_high
        out["intra_day_low"][i] = day_low
        out["intra_day_close"][i] = c
        ret_open = (c / day_open - 1.0) if day_open > 0 else 0.0
        hsi_r = float(hsi_ret_open[i]) if hsi_ret_open is not None else math.nan
        hst_r = float(hstech_ret_open[i]) if hstech_ret_open is not None else math.nan
        out["intra_min_of_day"][i] = float(max(0, slot))
        out["intra_is_morning"][i] = 1.0 if 0 <= slot < 150 else 0.0
        out["intra_ret_open"][i] = ret_open
        out["intra_vwap_dev"][i] = (c / vwap - 1.0) if vwap > 0 else math.nan
        out["intra_rel_hsi"][i] = ret_open - (float(hsi_ret_open[i]) if hsi_ret_open is not None else math.nan)
        out["intra_rel_hstech"][i] = ret_open - (float(hstech_ret_open[i]) if hstech_ret_open is not None else math.nan)
        out["intra_vol_ratio_5m"][i] = v5_now / max(1.0, med_v5)
        out["intra_range_pct"][i] = (day_high - day_low) / day_open if day_open > 0 else 0.0
        out["intra_hsi_ret"][i] = hsi_r
        out["intra_hstech_ret"][i] = hst_r
        day_rng = day_high - day_low
        out["intra_pos_in_day_range"][i] = (c - day_low) / day_rng if day_rng > 1e-12 else 0.5
        out["intra_pullback_from_hod"][i] = (c / day_high - 1.0) if day_high > 0 else 0.0
        out["intra_bounce_from_lod"][i] = (c / day_low - 1.0) if day_low > 0 and day_low < 1e17 else 0.0

        if slot >= 15 and orb15_high > 0 and 0.0 < orb15_low < 1e17:
            out["intra_orb15_break"][i] = 1.0 if c > orb15_high else (-1.0 if c < orb15_low else 0.0)
            out["intra_orb15_dist_hi"][i] = c / orb15_high - 1.0
            out["intra_orb15_dist_lo"][i] = c / orb15_low - 1.0
        if slot >= 30 and orb30_high > 0 and 0.0 < orb30_low < 1e17:
            out["intra_orb30_break"][i] = 1.0 if c > orb30_high else (-1.0 if c < orb30_low else 0.0)

        # VWAP sweep & reclaim (strictly causal: dipped below/above VWAP in prior 15m and now reclaimed)
        ref_o5 = float(opens[max(0, i - 4)])
        if vwap_side_now > 0 and (-1 in recent_vwap_sides) and c > ref_o5:
            out["intra_vwap_reclaim"][i] = 1.0
        elif vwap_side_now < 0 and (1 in recent_vwap_sides) and c < ref_o5:
            out["intra_vwap_reclaim"][i] = -1.0

        if slot >= 150 and am_high > 0 and am_low < 1e17:
            out["intra_am_high_break"][i] = 1.0 if c > am_high else (-1.0 if c < am_low else 0.0)
            am_avg_15m = (am_vol_sum / max(1, am_bar_count)) * 15.0
            pm_v15 = sum(vol_hist_1m[-15:])
            out["intra_pm_vol_accel"][i] = pm_v15 / max(1.0, am_avg_15m)

        c30 = float(closes[max(0, i - 30)])
        out["intra_close_rally_30m"][i] = (c / c30 - 1.0) if c30 > 0 else 0.0

        s5 = last_tf_state[5]
        s15 = last_tf_state[15]
        s30 = last_tf_state[30]
        s60 = last_tf_state[60]

        out["m5_closed"][i] = closed_flags[5]
        out["m5_ret"][i] = s5["ret"]
        out["m5_ret_3"][i] = s5["ret_3"]
        out["m5_body_ratio"][i] = s5["body"]
        out["m5_close_pos"][i] = s5["cpos"]
        out["m5_vol_ratio"][i] = s5["vr"]
        out["m5_trend"][i] = s5["trend"]
        out["m5_break_high_6"][i] = s5["bh6"]
        out["m5_break_low_6"][i] = s5["bl6"]
        out["m5_vwap_above"][i] = 1.0 if s5["close"] > vwap else (-1.0 if s5["close"] < vwap and s5["close"] > 0 else 0.0)
        out["m5_pv_agree"][i] = s5["pva"]

        out["m15_closed"][i] = closed_flags[15]
        out["m15_ret"][i] = s15["ret"]
        out["m15_ret_2"][i] = s15["ret_2"]
        out["m15_body_ratio"][i] = s15["body"]
        out["m15_close_pos"][i] = s15["cpos"]
        out["m15_vol_ratio"][i] = s15["vr"]
        out["m15_trend"][i] = s15["trend"]
        out["m15_break_high_4"][i] = s15["bh4"]
        out["m15_break_low_4"][i] = s15["bl4"]
        out["m15_pv_agree"][i] = s15["pva"]

        out["m30_closed"][i] = closed_flags[30]
        out["m30_ret"][i] = s30["ret"]
        out["m30_body_ratio"][i] = s30["body"]
        out["m30_close_pos"][i] = s30["cpos"]
        out["m30_vol_ratio"][i] = s30["vr"]
        out["m30_trend"][i] = s30["trend"]
        out["m30_break_high_3"][i] = s30["bh3"]
        out["m30_break_low_3"][i] = s30["bl3"]

        out["m60_closed"][i] = closed_flags[60]
        out["m60_ret"][i] = s60["ret"]
        out["m60_body_ratio"][i] = s60["body"]
        out["m60_close_pos"][i] = s60["cpos"]
        out["m60_vol_ratio"][i] = s60["vr"]
        out["m60_trend"][i] = s60["trend"]

        # Small-TF overriding Big-TF features (strictly closed bars only!)
        if s5["close"] > 0 and s15["hi"] > 0:
            if s15["ret"] < 0 and s5["close"] > s15["hi"]:
                out["cov_5m_over_15m"][i] = 1.0
            elif s15["ret"] > 0 and s5["close"] < s15["lo"]:
                out["cov_5m_over_15m"][i] = -1.0

        if s5["close"] > 0 and s30["hi"] > 0:
            out["cov_5m_vs_30m_hi"][i] = (s5["close"] / s30["hi"] - 1.0)
            out["cov_5m_vs_30m_lo"][i] = (s5["close"] / s30["lo"] - 1.0) if s30["lo"] > 0 else 0.0
            if s30["ret"] < 0 and s5["close"] > s30["hi"]:
                out["cov_5m_over_30m"][i] = 1.0
            elif s30["ret"] > 0 and s5["close"] < s30["lo"]:
                out["cov_5m_over_30m"][i] = -1.0
            if s30["ret"] < 0 and s5["close"] > s30["open"]:
                out["cov_5m_engulf_30m"][i] = 1.0
            elif s30["ret"] > 0 and s5["close"] < s30["open"]:
                out["cov_5m_engulf_30m"][i] = -1.0

        if s15["close"] > 0 and s60["hi"] > 0:
            out["cov_15m_vs_60m_hi"][i] = (s15["close"] / s60["hi"] - 1.0)
            out["cov_15m_vs_60m_lo"][i] = (s15["close"] / s60["lo"] - 1.0) if s60["lo"] > 0 else 0.0
            if s60["ret"] < 0 and s15["close"] > s60["hi"]:
                out["cov_15m_over_60m"][i] = 1.0
            elif s60["ret"] > 0 and s15["close"] < s60["lo"]:
                out["cov_15m_over_60m"][i] = -1.0

        out["cov_5m_turn_count"][i] = s5["turn"]
        out["m5_sweep_low_6"][i] = strict_sweep_low
        out["m5_sweep_high_6"][i] = strict_sweep_high
        for tf in tf_list:
            for key, value in extra_state[tf].items():
                out[f"m{tf}_{key}"][i] = value
        if slot < 15:
            or_high, or_low = max(or_high, h), min(or_low, l)
            or_count += 1
        if slot >= 14 and or_count == 15:
            out["intra_or15_hi_dev"][i] = c / or_high - 1.0
            out["intra_or15_lo_dev"][i] = c / or_low - 1.0
        if slot >= 150:
            if slot == 150:
                pm_open = o
            out["intra_pm_open_ret"][i] = c / pm_open - 1.0
            if math.isfinite(am_high):
                out["intra_am_high_dev"][i] = c / am_high - 1.0
                out["intra_am_low_dev"][i] = c / am_low - 1.0
        dev = out["intra_vwap_dev"][i]
        out["intra_vwap_cross"][i] = (1.0 if dev > 0 and previous_vwap_dev <= 0 else
                                              -1.0 if dev < 0 and previous_vwap_dev >= 0 else 0.0)
        previous_vwap_dev = dev
        if len(vwap_history) >= 5 and vwap_history[-5][0] == slot - 5 and vwap_history[-5][1] > 0:
            out["intra_vwap_slope_5m"][i] = vwap / vwap_history[-5][1] - 1.0
        vwap_history.append((slot, vwap))
        if prev_close is not None and math.isfinite(prev_close) and prev_close > 0:
            gap = day_open / prev_close - 1.0
            out["intra_gap_pct"][i] = gap
            out["intra_gap_fill"][i] = (day_open - c) / (day_open - prev_close) if gap else math.nan
            gap_extreme = day_low if gap > 0 else day_high
            out["intra_gap_max_fill"][i] = (day_open - gap_extreme) / (day_open - prev_close) if gap else math.nan

    return out


# ---------------------------------------------------------------------------
# Daily / Flow / Vol feature loaders (strictly T-1 causal, sealed-locked)
# ---------------------------------------------------------------------------

def _read_csv_gz(path: Path) -> list[dict[str, str]]:
    opener = gzip.open if path.suffix == ".gz" else open
    rows: list[dict[str, str]] = []
    with opener(path, "rt", encoding="utf-8") as f:
        header = f.readline().strip().split(",")
        for ln in f:
            parts = ln.strip().split(",")
            if len(parts) == len(header):
                rows.append(dict(zip(header, parts)))
    return rows


def build_daily_features_for_symbol(
    daily_rows: Sequence[Mapping[str, str]],
    hsi_by_date: Mapping[str, dict[str, float]],
    hstech_by_date: Mapping[str, dict[str, float]],
    breadth_by_date: Mapping[str, float],
    target_dates: Sequence[str],
) -> tuple[dict[str, dict[str, float]], dict[str, float]]:
    """Build T-1 daily_bars features and a close-price lookup by date."""
    dates = [r["time_key"][:10] for r in daily_rows]
    opens = [float(r["open"]) for r in daily_rows]
    highs = [float(r["high"]) for r in daily_rows]
    lows = [float(r["low"]) for r in daily_rows]
    closes = [float(r["close"]) for r in daily_rows]
    vols = [float(r["volume"]) for r in daily_rows]

    close_by_date = dict(zip(dates, closes))
    n = len(dates)
    trs = []
    for i in range(n):
        pc = closes[i - 1] if i > 0 else closes[i]
        tr = max(highs[i] - lows[i], abs(highs[i] - pc), abs(lows[i] - pc))
        trs.append(tr)
    med_vol15 = rolling_median_causal(vols, 15)

    by_src_date: dict[str, dict[str, float]] = {}
    for i, d in enumerate(dates):
        c = closes[i]
        if c <= 0:
            continue
        atr14 = sum(trs[max(0, i - 13):i + 1]) / max(1, min(14, i + 1))
        ma5 = sum(closes[max(0, i - 4):i + 1]) / max(1, min(5, i + 1))
        ma20 = sum(closes[max(0, i - 19):i + 1]) / max(1, min(20, i + 1))
        ma60 = sum(closes[max(0, i - 59):i + 1]) / max(1, min(60, i + 1))
        hi20 = max(highs[max(0, i - 19):i + 1])
        lo20 = min(lows[max(0, i - 19):i + 1])
        rng = highs[i] - lows[i]
        hsi = hsi_by_date.get(d, {})
        hst = hstech_by_date.get(d, {})
        r1d = (c / closes[i - 1] - 1.0) if i >= 1 and closes[i - 1] > 0 else 0.0
        r5d = (c / closes[i - 5] - 1.0) if i >= 5 and closes[i - 5] > 0 else 0.0
        hsi_r1 = hsi.get("ret_1d", 0.0)
        hsi_r5 = hsi.get("ret_5d", 0.0)
        by_src_date[d] = {
            "d1_ret_1d": r1d,
            "d1_ret_3d": (c / closes[i - 3] - 1.0) if i >= 3 and closes[i - 3] > 0 else 0.0,
            "d1_ret_5d": r5d,
            "d1_ret_20d": (c / closes[i - 20] - 1.0) if i >= 20 and closes[i - 20] > 0 else 0.0,
            "d1_atr_pct": atr14 / c,
            "d1_dist_ma5": c / ma5 - 1.0 if ma5 > 0 else 0.0,
            "d1_dist_ma20": c / ma20 - 1.0 if ma20 > 0 else 0.0,
            "d1_dist_ma60": c / ma60 - 1.0 if ma60 > 0 else 0.0,
            "d1_drawdown_20d": c / hi20 - 1.0 if hi20 > 0 else 0.0,
            "d1_vol_ratio_15d": safe_vol_ratio(vols[i], med_vol15[i]),
            "d1_close_pos": (c - lows[i]) / rng if rng > 1e-12 else 0.5,
            "d1_prev_high_dist": (highs[i] / c - 1.0),
            "d1_prev_low_dist": (lows[i] / c - 1.0),
            "d1_hsi_ret_1d": hsi_r1,
            "d1_hsi_ret_5d": hsi_r5,
            "d1_hsi_trend": hsi.get("trend", 0.0),
            "d1_hstech_ret_1d": hst.get("ret_1d", 0.0),
            "d1_hstech_trend": hst.get("trend", 0.0),
            "d1_market_breadth": breadth_by_date.get(d, 0.5),
            "d1_prev_close": c,
            "d1_rel_hsi_1d": r1d - hsi_r1,
            "d1_rel_hsi_5d": r5d - hsi_r5,
            "d1_hsi_vol_20d": hsi.get("vol_20d", 0.20),
            "d1_hstech_ret_5d": hst.get("ret_5d", 0.0),
            "d1_hsi_dist_ma20": hsi.get("dist_ma20", 0.0),
            "d1_range_atr_ratio": rng / max(1e-6, atr14),
            "d1_runup_20d": c / lo20 - 1.0 if lo20 > 0 else 0.0,
        }

    # Strictly T-1 alignment: date T gets daily features from latest trading date strictly < T
    out: dict[str, dict[str, float]] = {}
    ptr = -1
    for td in target_dates:
        while ptr + 1 < n and dates[ptr + 1] < td:
            ptr += 1
        if ptr >= 0 and dates[ptr] in by_src_date:
            out[td] = by_src_date[dates[ptr]]
    return out, close_by_date


def build_flow_and_vol_features(
    feat_json: Mapping[str, Mapping[str, Any]],
    daily_rows: Sequence[Mapping[str, str]],
    target_dates: Sequence[str],
) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, float]]]:
    """Build strictly causal T-1 opend_flow and opend_vol features."""
    turnover_by_date: dict[str, float] = {}
    dates_d = [r["time_key"][:10] for r in daily_rows]
    turnovers = [float(r["close"]) * float(r["volume"]) for r in daily_rows]
    med_turn = rolling_median_causal(turnovers, 15)
    for d, mt in zip(dates_d, med_turn):
        turnover_by_date[d] = max(1e5, mt)

    f_dates = sorted(feat_json.keys())
    ivs = [float(feat_json[d].get("iv", 0.0) or 0.0) for d in f_dates]
    hvs = [float(feat_json[d].get("hv", 0.0) or 0.0) for d in f_dates]
    main_ratios: list[float] = []
    super_ratios: list[float] = []
    retail_ratios: list[float] = []

    flow_src: dict[str, dict[str, float]] = {}
    vol_src: dict[str, dict[str, float]] = {}
    for i, d in enumerate(f_dates):
        rec = feat_json[d]
        denom = turnover_by_date.get(d, 1e7)
        raw_in = rec.get("in_flow")
        raw_main = rec.get("main_in_flow")
        raw_sup = rec.get("super_in_flow")
        has_valid_flow = (
            raw_main is not None
            and raw_in is not None
            and (float(raw_main) != 0.0 or float(raw_in) != 0.0)
        )
        if has_valid_flow:
            in_f = float(raw_in)
            main_f = float(raw_main)
            sup_f = float(raw_sup or 0.0)
            retail_f = in_f - main_f
            mr = main_f / denom
            sr = sup_f / denom
            rr = retail_f / denom
            prev_mr = main_ratios[-1] if main_ratios else mr
            main_ratios.append(mr)
            super_ratios.append(sr)
            retail_ratios.append(rr)
            mr3 = sum(main_ratios[-3:]) / len(main_ratios[-3:])
            sr3 = sum(super_ratios[-3:]) / len(super_ratios[-3:])
            rr3 = sum(retail_ratios[-3:]) / len(retail_ratios[-3:])
            w15 = main_ratios[-15:]
            if len(w15) >= 5:
                mw = sum(w15) / len(w15)
                sw = math.sqrt(sum((x - mw) ** 2 for x in w15) / len(w15))
                mr_z15 = (mr - mw) / max(1e-4, sw)
            else:
                mr_z15 = 0.0
            flow_src[d] = {
                "flow_in_ratio": in_f / denom,
                "flow_main_ratio": mr,
                "flow_super_ratio": sr,
                "flow_retail_ratio": rr,
                "flow_main_3d_ratio": mr3,
                "flow_divergence": (main_f - retail_f) / denom,
                "flow_main_chg_1d": mr - prev_mr,
                "flow_main_z15": mr_z15,
                "flow_super_3d_ratio": sr3,
                "flow_retail_3d_ratio": rr3,
            }

        iv = ivs[i]
        hv = hvs[i]
        if iv > 0.0 and hv > 0.0:
            win = [x for x in ivs[max(0, i - 19):i + 1] if x > 0]
            if len(win) >= 2 and max(win) > min(win):
                iv_rank = (iv - min(win)) / (max(win) - min(win))
            else:
                iv_rank = 0.5
            if len(win) >= 5:
                iv_m = sum(win) / len(win)
                iv_s = math.sqrt(sum((x - iv_m) ** 2 for x in win) / len(win))
                iv_z20 = (iv - iv_m) / max(1.0, iv_s)
            else:
                iv_z20 = 0.0
            vol_src[d] = {
                "vol_iv": iv,
                "vol_hv": hv,
                "vol_iv_hv_diff": iv - hv,
                "vol_iv_chg_1d": (iv - ivs[i - 1]) if i >= 1 and ivs[i - 1] > 0 else 0.0,
                "vol_iv_chg_5d": (iv - ivs[i - 5]) if i >= 5 and ivs[i - 5] > 0 else 0.0,
                "vol_iv_rank_20d": iv_rank,
                "vol_iv_hv_ratio": iv / max(1.0, hv),
                "vol_iv_chg_3d": (iv - ivs[i - 3]) if i >= 3 and ivs[i - 3] > 0 else 0.0,
                "vol_hv_chg_5d": (hv - hvs[i - 5]) if i >= 5 and hvs[i - 5] > 0 else 0.0,
                "vol_iv_z20": iv_z20,
            }

    def _align_t1(src: dict[str, dict[str, float]]) -> dict[str, dict[str, float]]:
        keys = sorted(src.keys())
        res: dict[str, dict[str, float]] = {}
        ptr = -1
        for i_td, td in enumerate(target_dates):
            while ptr + 1 < len(keys) and keys[ptr + 1] < td:
                ptr += 1
            if ptr >= 0:
                prev_d = keys[ptr]
                prev_expected = target_dates[i_td - 1] if i_td > 0 else None
                if prev_expected is not None:
                    if prev_d == prev_expected:
                        res[td] = src[prev_d]
                else:
                    cur_dt = date.fromisoformat(td)
                    expected_prev_wd = cur_dt - timedelta(days=3 if cur_dt.weekday() == 0 else 1)
                    if prev_d == expected_prev_wd.isoformat():
                        res[td] = src[prev_d]
        return res

    return _align_t1(flow_src), _align_t1(vol_src)


# ---------------------------------------------------------------------------
# Physical dev-period truncation & memory-bounded panel loader
# ---------------------------------------------------------------------------

def _index_daily_stats(path: Path, max_date_excl: str | None = None) -> dict[str, dict[str, float]]:
    rows = _read_csv_gz(path)
    if max_date_excl:
        rows = [r for r in rows if r["time_key"][:10] < max_date_excl]
    closes = [float(r["close"]) for r in rows]
    dates = [r["time_key"][:10] for r in rows]
    rets: list[float] = [
        (closes[i] / closes[i - 1] - 1.0) if i >= 1 and closes[i - 1] > 0 else 0.0
        for i in range(len(closes))
    ]
    out: dict[str, dict[str, float]] = {}
    for i, d in enumerate(dates):
        c = closes[i]
        ma20 = sum(closes[max(0, i - 19):i + 1]) / max(1, min(20, i + 1))
        ma60 = sum(closes[max(0, i - 59):i + 1]) / max(1, min(60, i + 1))
        trend = 1.0 if (c > ma20 and ma20 > ma60) else (-1.0 if (c < ma20 and ma20 < ma60) else 0.0)
        rw = rets[max(1, i - 19):i + 1]
        if len(rw) >= 5:
            rm = sum(rw) / len(rw)
            vol20 = math.sqrt(sum((x - rm) ** 2 for x in rw) / len(rw)) * math.sqrt(252.0)
        else:
            vol20 = 0.20
        out[d] = {
            "ret_1d": rets[i],
            "ret_5d": (c / closes[i - 5] - 1.0) if i >= 5 and closes[i - 5] > 0 else 0.0,
            "trend": trend,
            "vol_20d": vol20,
            "dist_ma20": (c / ma20 - 1.0) if ma20 > 0 else 0.0,
        }
    return out


def _index_intraday_ret_open(path: Path, max_date: str) -> dict[str, dict[str, float]]:
    """Map date -> {HH:MM: ret_from_open} strictly <= max_date."""
    out: dict[str, dict[str, float]] = {}
    day_open: dict[str, float] = {}
    with gzip.open(path, "rt", encoding="utf-8") as f:
        f.readline()
        for ln in f:
            parts = ln.strip().split(",")
            if len(parts) < 5:
                continue
            tk = parts[0]
            d = tk[:10]
            if d > max_date:
                break
            hhmm = tk[11:16]
            o = float(parts[1])
            c = float(parts[4])
            if d not in day_open:
                day_open[d] = o if o > 0 else c
            op = day_open[d]
            out.setdefault(d, {})[hhmm] = (c / op - 1.0) if op > 0 else 0.0
    return out


def prepare_dev_truncated_dataset(
    data_root: Path = DEFAULT_DATA_ROOT,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> Path:
    """Physically materialize a dev-only truncated dataset under `cache_dir/dev_data`
    containing ZERO dates >= SEALED_TEST_START (daily closes < 2026-08-15; 1m/features/options <= 2026-07-31).
    Research processes in dev mode ONLY read this physically truncated tree.
    """
    dev_root = cache_dir / "dev_data"
    marker = dev_root / ".dev_truncated_v1.json"
    if marker.is_file():
        return dev_root

    for sub in ("daily", "bars_1m", "features", "index"):
        (dev_root / sub).mkdir(parents=True, exist_ok=True)

    manifest = json.loads((data_root / "manifest.json").read_text(encoding="utf-8"))
    (dev_root / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    # Truncate index files
    for idx_sym in ("HK.800000", "HK.800700"):
        src_d = data_root / "index" / f"{idx_sym}_daily.csv.gz"
        if src_d.is_file():
            with gzip.open(src_d, "rt", encoding="utf-8") as fi, gzip.open(dev_root / "index" / f"{idx_sym}_daily.csv.gz", "wt", encoding="utf-8") as fo:
                fo.write(fi.readline())
                for ln in fi:
                    if ln[:10] < SEALED_TEST_START:
                        fo.write(ln)
        src_m = data_root / "index" / f"{idx_sym}_1m.csv.gz"
        if src_m.is_file():
            with gzip.open(src_m, "rt", encoding="utf-8") as fi, gzip.open(dev_root / "index" / f"{idx_sym}_1m.csv.gz", "wt", encoding="utf-8") as fo:
                fo.write(fi.readline())
                for ln in fi:
                    if ln[:10] <= DEV_END:
                        fo.write(ln)

    # Truncate legacy fallback options file (strictly <= DEV_END)
    fb_src = data_root / "hkex_otm_daily_all.json.gz"
    if fb_src.is_file():
        with gzip.open(fb_src, "rt", encoding="utf-8") as fi:
            raw_fb = json.load(fi)
        dev_fb = {s: {d: v for d, v in dm.items() if d <= DEV_END} for s, dm in raw_fb.items()}
        with gzip.open(dev_root / "hkex_otm_daily_all.json.gz", "wt", encoding="utf-8") as fo:
            json.dump(dev_fb, fo, separators=(",", ":"))

    # Truncate per-symbol daily (< SEALED_TEST_START), 1m (<= DEV_END), and features (<= DEV_END)
    for sym in manifest["universe_symbols"]:
        sd = data_root / "daily" / f"{sym}.csv.gz"
        if sd.is_file():
            with gzip.open(sd, "rt", encoding="utf-8") as fi, gzip.open(dev_root / "daily" / f"{sym}.csv.gz", "wt", encoding="utf-8") as fo:
                fo.write(fi.readline())
                for ln in fi:
                    if ln[:10] < SEALED_TEST_START:
                        fo.write(ln)
        sm = data_root / "bars_1m" / f"{sym}.csv.gz"
        if sm.is_file():
            with gzip.open(sm, "rt", encoding="utf-8") as fi, gzip.open(dev_root / "bars_1m" / f"{sym}.csv.gz", "wt", encoding="utf-8") as fo:
                fo.write(fi.readline())
                for ln in fi:
                    parts = ln.split(",", 2)
                    if len(parts) >= 2 and parts[1][:10] <= DEV_END:
                        fo.write(ln)
        sf = data_root / "features" / f"{sym}_daily.json"
        if sf.is_file():
            raw_f = json.loads(sf.read_text(encoding="utf-8"))
            dev_f = {d: v for d, v in raw_f.items() if d <= DEV_END}
            (dev_root / "features" / f"{sym}_daily.json").write_text(
                json.dumps(dev_f, separators=(",", ":")), encoding="utf-8"
            )

    marker.write_text(json.dumps({
        "dev_end": DEV_END,
        "sealed_excluded_from": SEALED_TEST_START,
        "symbols": len(manifest["universe_symbols"]),
    }, indent=2), encoding="utf-8")
    return dev_root


@dataclass
class DayPanel:
    """Memory-bounded per-(symbol, date) panel: float32 intraday arrays + T-1 scalar dict."""
    symbol: str
    date: str
    time_keys: tuple[str, ...]
    opens: np.ndarray
    highs: np.ndarray
    lows: np.ndarray
    closes: np.ndarray
    volumes: np.ndarray
    atr_pct: float
    features: dict[str, np.ndarray]          # intraday float32 arrays only
    available_sources: frozenset[str]
    future_closes: dict[int, float]          # {1: close_t+1, ..., 10: close_t+10}
    future_dates: dict[int, str]
    scalar_features: dict[str, float] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.scalar_features is None:
            self.scalar_features = {}


_LOADER_CTX: dict[str, Any] | None = None


def _load_symbol_panels_worker(sym: str) -> list[DayPanel]:
    assert _LOADER_CTX is not None
    ctx = _LOADER_CTX
    effective_root: Path = ctx["effective_root"]
    d_rows = ctx["daily_rows_by_sym"].get(sym)
    b1m_path = effective_root / "bars_1m" / f"{sym}.csv.gz"
    if not d_rows or not b1m_path.is_file():
        return []

    eval_dates = ctx["eval_dates"]
    all_cal_dates = ctx["all_cal_dates"]
    cal_idx_map = ctx["cal_idx_map"]
    start_date = ctx["start_date"]
    end_date = ctx["end_date"]
    max_horizon_days = ctx["max_horizon_days"]
    split = ctx["split"]
    allow_sealed = ctx["allow_sealed"]

    d1_feats, close_by_date = build_daily_features_for_symbol(
        d_rows, ctx["hsi_daily"], ctx["hstech_daily"], ctx["breadth_by_date"], all_cal_dates
    )
    feat_path = effective_root / "features" / f"{sym}_daily.json"
    flow_feats: dict[str, dict[str, float]] = {}
    vol_feats: dict[str, dict[str, float]] = {}
    if feat_path.is_file():
        raw_feat = json.loads(feat_path.read_text(encoding="utf-8"))
        if split != "dev":
            raw_feat = {k: v for k, v in raw_feat.items() if k <= end_date}
        flow_feats, vol_feats = build_flow_and_vol_features(raw_feat, d_rows, all_cal_dates)

    opt_feats = build_hkex_option_features_for_symbol(
        ctx["raw_dqe_by_sym"].get(sym, {}),
        ctx["fallback_by_sym"].get(sym),
        all_cal_dates,
    )

    bars_by_day: dict[str, list[tuple[str, float, float, float, float, float]]] = {}
    with gzip.open(b1m_path, "rt", encoding="utf-8") as f:
        f.readline()
        for ln in f:
            parts = ln.strip().split(",")
            if len(parts) < 7:
                continue
            tk = parts[1]
            d = tk[:10]
            if d < start_date or d > end_date:
                continue
            bars_by_day.setdefault(d, []).append((
                tk, float(parts[2]), float(parts[3]), float(parts[4]), float(parts[5]), float(parts[6])
            ))

    hsi_intra = ctx["hsi_intra"]
    hstech_intra = ctx["hstech_intra"]
    sym_panels: list[DayPanel] = []
    for d in eval_dates:
        day_bars = bars_by_day.get(d)
        if not day_bars or len(day_bars) < 30:
            continue
        tks = tuple(b[0] for b in day_bars)
        opens = np.array([b[1] for b in day_bars], dtype=np.float32)
        highs = np.array([b[2] for b in day_bars], dtype=np.float32)
        lows = np.array([b[3] for b in day_bars], dtype=np.float32)
        closes = np.array([b[4] for b in day_bars], dtype=np.float32)
        vols = np.array([b[5] for b in day_bars], dtype=np.float32)

        hsi_d = hsi_intra.get(d, {})
        hst_d = hstech_intra.get(d, {})
        hsi_arr = np.array([hsi_d.get(tk[11:16], math.nan) for tk in tks], dtype=np.float64)
        hst_arr = np.array([hst_d.get(tk[11:16], math.nan) for tk in tks], dtype=np.float64)

        feats64 = compute_non_repainting_intraday_features(
            tks,
            opens.astype(np.float64),
            highs.astype(np.float64),
            lows.astype(np.float64),
            closes.astype(np.float64),
            vols.astype(np.float64),
            hsi_arr,
            hst_arr,
            prev_close=next((close_by_date[pd] for pd in reversed(sorted(close_by_date)) if pd < d), None),
        )
        feats32 = {k: v.astype(np.float32) for k, v in feats64.items()}
        avail = {"intraday_bars"}

        scalars: dict[str, float] = {}
        if d in d1_feats:
            avail.add("daily_bars")
            scalars.update(d1_feats[d])
        if d in opt_feats:
            avail.add("hkex_options")
            scalars.update(opt_feats[d])
        if d in flow_feats:
            avail.add("opend_flow")
            scalars.update(flow_feats[d])
        if d in vol_feats:
            avail.add("opend_vol")
            scalars.update(vol_feats[d])

        fut_closes: dict[int, float] = {}
        fut_dates: dict[int, str] = {}
        c_idx = cal_idx_map[d]
        for h_day in range(1, max_horizon_days + 1):
            if c_idx + h_day < len(all_cal_dates):
                fd = all_cal_dates[c_idx + h_day]
                guard_label_horizon(
                    d, fd, max_horizon_days=max_horizon_days,
                    trading_days=all_cal_dates, split=split, allow_sealed=allow_sealed,
                )
                if fd in close_by_date:
                    fut_closes[h_day] = close_by_date[fd]
                    fut_dates[h_day] = fd

        atr_pct = d1_feats[d]["d1_atr_pct"] if d in d1_feats else 0.025
        sym_panels.append(DayPanel(
            symbol=sym,
            date=d,
            time_keys=tks,
            opens=opens,
            highs=highs,
            lows=lows,
            closes=closes,
            volumes=vols,
            atr_pct=atr_pct,
            features=feats32,
            available_sources=frozenset(avail),
            future_closes=fut_closes,
            future_dates=fut_dates,
            scalar_features=scalars,
        ))
    return sym_panels


def load_dev_panels(
    data_root: Path = DEFAULT_DATA_ROOT,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    *,
    symbols: Sequence[str] | None = None,
    start_date: str = DEV_START,
    end_date: str = DEV_END,
    max_horizon_days: int = DEFAULT_MAX_HORIZON_DAYS,
    split: str = "dev",
    allow_sealed: bool = False,
    workers: int = 1,
) -> tuple[list[DayPanel], list[str]]:
    """Load strictly causal dev-period DayPanels from physically truncated dev tree (zero sealed reads)."""
    if split == "dev":
        if end_date > DEV_END or end_date >= SEALED_TEST_START:
            raise SealedTestAccessError(
                f"Dev split end_date {end_date!r} exceeds DEV_END ({DEV_END}) or hits sealed holdout."
            )
        # Always read from physically truncated dev copy so sealed dates (>= 2026-08-15) are never opened!
        effective_root = data_root if (data_root / ".dev_truncated_v1.json").is_file() else prepare_dev_truncated_dataset(data_root, cache_dir)
    else:
        guard_date_access(start_date, allow_sealed=allow_sealed)
        guard_date_access(end_date, allow_sealed=allow_sealed)
        effective_root = data_root

    manifest = json.loads((effective_root / "manifest.json").read_text(encoding="utf-8"))
    uni_syms = list(symbols) if symbols else list(manifest["universe_symbols"])

    max_label_date = (
        SEALED_TEST_START
        if split == "dev"
        else (date.fromisoformat(end_date) + timedelta(days=1)).isoformat()
    )
    hsi_rows = [r for r in _read_csv_gz(effective_root / "index" / "HK.800000_daily.csv.gz") if r["time_key"][:10] < max_label_date]
    all_cal_dates = [r["time_key"][:10] for r in hsi_rows]
    eval_dates = [d for d in all_cal_dates if start_date <= d <= end_date]
    for d in eval_dates:
        guard_label_horizon(
            d, None, max_horizon_days=max_horizon_days,
            trading_days=all_cal_dates, split=split, allow_sealed=allow_sealed,
        )

    hsi_daily = _index_daily_stats(effective_root / "index" / "HK.800000_daily.csv.gz", max_label_date)
    hstech_daily = _index_daily_stats(effective_root / "index" / "HK.800700_daily.csv.gz", max_label_date)
    hsi_intra = _index_intraday_ret_open(effective_root / "index" / "HK.800000_1m.csv.gz", end_date)
    hstech_intra = _index_intraday_ret_open(effective_root / "index" / "HK.800700_1m.csv.gz", end_date)

    # Load HKEX raw dqe file (only unlock full archive when explicitly authorized; dev/locked paths stay on dev file)
    sealed_unlocked = bool(allow_sealed and os.environ.get(SEALED_UNLOCK_ENV) == SEALED_UNLOCK_TOKEN)
    if split == "dev" or not sealed_unlocked:
        raw_dqe_path = cache_dir / "hkex_dqe_dev.json.gz"
    else:
        guard_date_access(end_date, allow_sealed=allow_sealed)
        raw_dqe_path = cache_dir / "hkex_dqe_raw_full.json.gz"
        if not raw_dqe_path.is_file():
            raw_dqe_path = cache_dir / "hkex_dqe_dev.json.gz"
    raw_dqe_by_sym: dict[str, dict[str, Any]] = {}
    if raw_dqe_path.is_file():
        with gzip.open(raw_dqe_path, "rt", encoding="utf-8") as f:
            raw_loaded = json.load(f)
        if split == "dev":
            raw_dqe_by_sym = raw_loaded
        else:
            raw_dqe_by_sym = {
                s: {d: v for d, v in dm.items() if d <= end_date}
                for s, dm in raw_loaded.items()
            }
    fallback_path = effective_root / "hkex_otm_daily_all.json.gz"
    fallback_by_sym: dict[str, dict[str, Any]] = {}
    if fallback_path.is_file():
        with gzip.open(fallback_path, "rt", encoding="utf-8") as f:
            fb_loaded = json.load(f)
        if split == "dev":
            fallback_by_sym = fb_loaded
        else:
            fallback_by_sym = {
                s: {d: v for d, v in dm.items() if d <= end_date}
                for s, dm in fb_loaded.items()
            }

    # Pre-read dev-truncated daily files to compute causal daily market breadth
    daily_rows_by_sym: dict[str, list[dict[str, str]]] = {}
    up_counts: dict[str, int] = {}
    tot_counts: dict[str, int] = {}
    for sym in uni_syms:
        dp = effective_root / "daily" / f"{sym}.csv.gz"
        if not dp.is_file():
            continue
        rows = [r for r in _read_csv_gz(dp) if r["time_key"][:10] < max_label_date]
        daily_rows_by_sym[sym] = rows
        for i in range(1, len(rows)):
            d = rows[i]["time_key"][:10]
            c0 = float(rows[i - 1]["close"])
            c1 = float(rows[i]["close"])
            if c0 > 0:
                tot_counts[d] = tot_counts.get(d, 0) + 1
                if c1 > c0:
                    up_counts[d] = up_counts.get(d, 0) + 1
    breadth_by_date = {d: up_counts.get(d, 0) / max(1, tot_counts[d]) for d in tot_counts}

    global _LOADER_CTX
    _LOADER_CTX = {
        "effective_root": effective_root,
        "daily_rows_by_sym": daily_rows_by_sym,
        "hsi_daily": hsi_daily,
        "hstech_daily": hstech_daily,
        "breadth_by_date": breadth_by_date,
        "hsi_intra": hsi_intra,
        "hstech_intra": hstech_intra,
        "raw_dqe_by_sym": raw_dqe_by_sym,
        "fallback_by_sym": fallback_by_sym,
        "eval_dates": eval_dates,
        "all_cal_dates": all_cal_dates,
        "cal_idx_map": {d: i for i, d in enumerate(all_cal_dates)},
        "start_date": start_date,
        "end_date": end_date,
        "max_horizon_days": max_horizon_days,
        "split": split,
        "allow_sealed": allow_sealed,
    }
    panels: list[DayPanel] = []
    try:
        if workers > 1 and len(uni_syms) > 4:
            import multiprocessing as mp
            ctx_mp = mp.get_context("fork") if "fork" in mp.get_all_start_methods() else mp.get_context()
            if ctx_mp.get_start_method() == "fork":
                with ctx_mp.Pool(processes=workers) as pool:
                    for sym_panels in pool.map(_load_symbol_panels_worker, uni_syms, chunksize=2):
                        panels.extend(sym_panels)
            else:
                for sym in uni_syms:
                    panels.extend(_load_symbol_panels_worker(sym))
        else:
            for sym in uni_syms:
                panels.extend(_load_symbol_panels_worker(sym))
    finally:
        _LOADER_CTX = None

    return panels, eval_dates


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Fetch raw HKEX dqe contract details and truncate dev cache.")
    ap.add_argument("--fetch-hkex", action="store_true")
    ap.add_argument("--start", default="2025-11-25")
    ap.add_argument("--end", default="2026-11-27")
    ap.add_argument("--workers", type=int, default=12)
    args = ap.parse_args()
    if args.fetch_hkex:
        # Use known trading days from hkex_audit.json / HSI daily if present to avoid wasted 404s
        hsi_path = DEFAULT_DATA_ROOT / "index" / "HK.800000_daily.csv.gz"
        known = [r["time_key"][:10] for r in _read_csv_gz(hsi_path)] if hsi_path.is_file() else None
        res = fetch_hkex_dqe_range(args.start, args.end, max_workers=args.workers, known_trading_days=known)
        print(json.dumps(res, indent=2, ensure_ascii=False))
