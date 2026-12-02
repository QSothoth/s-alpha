"""Whitelisted data sources, physical dev-split truncation, and memory-bounded panel loader.

Module layout (all sub-modules re-exported here for backwards compatibility):
- splits.py            : Single source of truth for DEV/SEALED dates & hard access locks.
- hkex_dqe.py          : HKEX raw dqe parser, fetcher, and zero-safe option feature builder.
- intraday_features.py : Non-repainting HK session 5m/15m/30m/60m intraday feature engine.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, timedelta
import gzip
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence
import zipfile

import numpy as np

from .hkex_dqe import (
    HKEX_DQE_URL,
    MONTH_MAP,
    build_hkex_option_features_for_symbol,
    fetch_hkex_dqe_range,
    parse_hkex_dqe_html,
    rolling_median_causal,
    safe_one_sided_share,
    safe_vol_ratio,
)
from .intraday_features import (
    INTRADAY_FIELDS,
    _hk_session_slot,
    compute_non_repainting_intraday_features,
)
from .splits import (
    DEFAULT_CACHE_DIR,
    DEFAULT_DATA_ROOT,
    DEFAULT_MAX_HORIZON_DAYS,
    DEV_DATA_SUBDIR,
    DEV_DQE_FILENAME,
    DEV_END,
    DEV_START,
    DEV_TRUNCATED_MARKER,
    MONTH_REGIME_LABELS,
    SEALED_TEST_END,
    SEALED_TEST_START,
    SEALED_UNLOCK_ENV,
    SEALED_UNLOCK_TOKEN,
    SealedTestAccessError,
    SplitLeakageError,
    guard_date_access,
    guard_label_horizon,
    is_sealed_unlocked,
)

__all__ = [
    "DEFAULT_CACHE_DIR",
    "DEFAULT_DATA_ROOT",
    "DEFAULT_MAX_HORIZON_DAYS",
    "DEV_DATA_SUBDIR",
    "DEV_DQE_FILENAME",
    "DEV_END",
    "DEV_START",
    "DEV_TRUNCATED_MARKER",
    "FIELD_TO_SOURCE",
    "HKEX_DQE_URL",
    "MONTH_MAP",
    "MONTH_REGIME_LABELS",
    "SEALED_TEST_END",
    "SEALED_TEST_START",
    "SEALED_UNLOCK_ENV",
    "SEALED_UNLOCK_TOKEN",
    "SOURCE_REGISTRY",
    "DayPanel",
    "SealedTestAccessError",
    "SourceDefinition",
    "SplitLeakageError",
    "_hk_session_slot",
    "_index_daily_stats",
    "_index_intraday_ret_open",
    "_read_csv_gz",
    "audit_dev_tree_zero_sealed",
    "build_daily_features_for_symbol",
    "build_dev_zip_bundle",
    "build_flow_and_vol_features",
    "build_hkex_option_features_for_symbol",
    "compute_non_repainting_intraday_features",
    "fetch_hkex_dqe_range",
    "guard_date_access",
    "guard_label_horizon",
    "is_sealed_unlocked",
    "load_dev_panels",
    "parse_hkex_dqe_html",
    "prepare_dev_truncated_dataset",
    "rolling_median_causal",
    "safe_one_sided_share",
    "safe_vol_ratio",
]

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
            "opt_has_1dte_quarterly",
            "opt_dte1_all_otm5_put_share",
            "opt_dte1_all_otm10_put_share",
            "opt_dte1_mon_otm5_put_share",
            "opt_dte1_mon_otm10_put_share",
            "opt_dte1_all_otm5_share_of_1dte",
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
        fields=INTRADAY_FIELDS,
    ),
}

FIELD_TO_SOURCE: dict[str, str] = {
    field: src_name
    for src_name, src_def in SOURCE_REGISTRY.items()
    for field in src_def.fields
}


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
        hsi_r1 = float(hsi["ret_1d"]) if "ret_1d" in hsi else math.nan
        hsi_r5 = float(hsi["ret_5d"]) if "ret_5d" in hsi else math.nan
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
            "d1_hsi_trend": float(hsi["trend"]) if "trend" in hsi else math.nan,
            "d1_hstech_ret_1d": float(hst["ret_1d"]) if "ret_1d" in hst else math.nan,
            "d1_hstech_trend": float(hst["trend"]) if "trend" in hst else math.nan,
            "d1_market_breadth": float(breadth_by_date[d]) if d in breadth_by_date else math.nan,
            "d1_prev_close": c,
            "d1_rel_hsi_1d": (r1d - hsi_r1) if math.isfinite(hsi_r1) else math.nan,
            "d1_rel_hsi_5d": (r5d - hsi_r5) if math.isfinite(hsi_r5) else math.nan,
            "d1_hsi_vol_20d": float(hsi["vol_20d"]) if "vol_20d" in hsi else math.nan,
            "d1_hstech_ret_5d": float(hst["ret_5d"]) if "ret_5d" in hst else math.nan,
            "d1_hsi_dist_ma20": float(hsi["dist_ma20"]) if "dist_ma20" in hsi else math.nan,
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
# Index helpers & physical dev-period truncation + zero-sealed audit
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


def audit_dev_tree_zero_sealed(
    dev_root: Path,
    dqe_dev_path: Path | None = None,
    *,
    require_marker: bool = True,
) -> dict[str, Any]:
    """Mechanically verify a dev-truncated tree contains ZERO dates >= SEALED_TEST_START
    and ZERO 1m/feature/option rows > DEV_END. Raises SealedTestAccessError on ANY violation
    or incomplete/empty dev tree.
    """
    if not dev_root.is_dir():
        raise SealedTestAccessError(f"Dev tree root is not a directory: {dev_root}")

    max_daily = ""
    max_1m = ""
    max_feat = ""
    max_opt = ""
    files_checked = 0

    for sub, col_idx, cutoff, kind in (
        ("daily", 0, SEALED_TEST_START, "daily"),
        ("index", 0, SEALED_TEST_START, "index"),
        ("bars_1m", 1, DEV_END, "1m"),
    ):
        dpath = dev_root / sub
        if not dpath.is_dir():
            continue
        for p in sorted(dpath.glob("*.csv.gz")):
            files_checked += 1
            is_1m_idx = (kind == "index" and p.name.endswith("_1m.csv.gz"))
            eff_cutoff = DEV_END if (kind == "1m" or is_1m_idx) else SEALED_TEST_START
            strict_lt = not (kind == "1m" or is_1m_idx)
            with gzip.open(p, "rt", encoding="utf-8") as f:
                _ = f.readline()
                for ln in f:
                    parts = ln.split(",", col_idx + 1)
                    if len(parts) <= col_idx:
                        continue
                    d = parts[col_idx][:10]
                    if not d or len(d) != 10:
                        continue
                    if (strict_lt and d >= eff_cutoff) or ((not strict_lt) and d > eff_cutoff):
                        raise SealedTestAccessError(
                            f"Dev tree isolation violation in {p}: date {d!r} breaches cutoff {eff_cutoff!r}."
                        )
                    if strict_lt:
                        if d > max_daily:
                            max_daily = d
                    else:
                        if d > max_1m:
                            max_1m = d

    feat_dir = dev_root / "features"
    if feat_dir.is_dir():
        for p in sorted(feat_dir.glob("*.json")):
            files_checked += 1
            raw = json.loads(p.read_text(encoding="utf-8"))
            for d in raw:
                if d > DEV_END:
                    raise SealedTestAccessError(
                        f"Dev feature isolation violation in {p}: date {d!r} > DEV_END ({DEV_END})."
                    )
                if d > max_feat:
                    max_feat = d

    for opt_path in [dev_root / "hkex_otm_daily_all.json.gz", dqe_dev_path]:
        if opt_path is not None and opt_path.is_file():
            files_checked += 1
            with gzip.open(opt_path, "rt", encoding="utf-8") as f:
                raw_opt = json.load(f)
            for sym, dm in raw_opt.items():
                for d in dm:
                    if d > DEV_END:
                        raise SealedTestAccessError(
                            f"Dev options isolation violation in {opt_path} ({sym}): date {d!r} > DEV_END ({DEV_END})."
                        )
                    if d > max_opt:
                        max_opt = d

    if not (dev_root / "manifest.json").is_file():
        raise SealedTestAccessError(
            f"Dev tree {dev_root} is missing manifest.json; refusing fail-open audit."
        )
    if require_marker and not (dev_root / DEV_TRUNCATED_MARKER).is_file():
        raise SealedTestAccessError(
            f"Dev tree {dev_root} is missing {DEV_TRUNCATED_MARKER}; refusing untrusted dev directory."
        )
    if files_checked == 0 or not max_daily or not max_1m:
        raise SealedTestAccessError(
            f"Dev tree {dev_root} failed completeness audit "
            f"(files_checked={files_checked}, max_daily={max_daily!r}, max_1m={max_1m!r})."
        )

    return {
        "files_checked": files_checked,
        "max_daily_date": max_daily,
        "max_1m_date": max_1m,
        "max_feature_date": max_feat,
        "max_option_date": max_opt,
        "sealed_test_start": SEALED_TEST_START,
        "dev_end": DEV_END,
        "zero_sealed_verified": True,
    }


def prepare_dev_truncated_dataset(
    data_root: Path = DEFAULT_DATA_ROOT,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    *,
    force_rebuild: bool = False,
) -> Path:
    """Physically materialize a dev-only truncated dataset under `cache_dir/dev_data_v2`
    containing ZERO dates >= SEALED_TEST_START (daily < 2026-07-01; 1m/features/options <= 2026-06-15)
    and a point-in-time dev manifest excluding post-DEV_END IPO symbols.
    """
    dev_root = cache_dir / DEV_DATA_SUBDIR
    marker = dev_root / DEV_TRUNCATED_MARKER
    dqe_dev_path = cache_dir / DEV_DQE_FILENAME
    if marker.is_file() and not force_rebuild:
        return dev_root

    for sub in ("daily", "bars_1m", "features", "index"):
        (dev_root / sub).mkdir(parents=True, exist_ok=True)

    manifest = json.loads((data_root / "manifest.json").read_text(encoding="utf-8"))

    # Truncate index files
    for idx_sym in ("HK.800000", "HK.800700"):
        src_d = data_root / "index" / f"{idx_sym}_daily.csv.gz"
        if src_d.is_file():
            with gzip.open(src_d, "rt", encoding="utf-8") as fi, gzip.open(
                dev_root / "index" / f"{idx_sym}_daily.csv.gz", "wt", encoding="utf-8"
            ) as fo:
                fo.write(fi.readline())
                for ln in fi:
                    if ln[:10] < SEALED_TEST_START:
                        fo.write(ln)
        src_m = data_root / "index" / f"{idx_sym}_1m.csv.gz"
        if src_m.is_file():
            with gzip.open(src_m, "rt", encoding="utf-8") as fi, gzip.open(
                dev_root / "index" / f"{idx_sym}_1m.csv.gz", "wt", encoding="utf-8"
            ) as fo:
                fo.write(fi.readline())
                for ln in fi:
                    if ln[:10] <= DEV_END:
                        fo.write(ln)

    # Truncate legacy fallback options file (strictly <= DEV_END)
    fb_src = data_root / "hkex_otm_daily_all.json.gz"
    if fb_src.is_file():
        with gzip.open(fb_src, "rt", encoding="utf-8") as fi:
            raw_fb = json.load(fi)
        dev_fb = {
            s: {d: v for d, v in dm.items() if d <= DEV_END}
            for s, dm in raw_fb.items()
            if any(d <= DEV_END for d in dm)
        }
        with gzip.open(dev_root / "hkex_otm_daily_all.json.gz", "wt", encoding="utf-8") as fo:
            json.dump(dev_fb, fo, separators=(",", ":"))

    # Truncate raw HKEX DQE file (strictly <= DEV_END) into cache_dir/hkex_dqe_dev_v2.json.gz
    raw_dqe_full = cache_dir / "hkex_dqe_raw_full.json.gz"
    if raw_dqe_full.is_file():
        with gzip.open(raw_dqe_full, "rt", encoding="utf-8") as fi:
            raw_dqe = json.load(fi)
        dev_dqe = {
            s: {d: v for d, v in dm.items() if d <= DEV_END}
            for s, dm in raw_dqe.items()
            if any(d <= DEV_END for d in dm)
        }
        with gzip.open(dqe_dev_path, "wt", encoding="utf-8") as fo:
            json.dump(dev_dqe, fo, separators=(",", ":"))

    # Point-in-time dev manifest: keep ONLY symbols with real daily AND 1m rows <= DEV_END
    dev_active_symbols: list[str] = []
    for sym in manifest["universe_symbols"]:
        sd = data_root / "daily" / f"{sym}.csv.gz"
        sm = data_root / "bars_1m" / f"{sym}.csv.gz"
        daily_rows_kept = 0
        m1_rows_kept = 0
        if sd.is_file():
            out_lines: list[str] = []
            with gzip.open(sd, "rt", encoding="utf-8") as fi:
                hdr = fi.readline()
                for ln in fi:
                    if ln[:10] < SEALED_TEST_START:
                        out_lines.append(ln)
                        if ln[:10] <= DEV_END:
                            daily_rows_kept += 1
            if daily_rows_kept > 0:
                with gzip.open(dev_root / "daily" / f"{sym}.csv.gz", "wt", encoding="utf-8") as fo:
                    fo.write(hdr)
                    fo.writelines(out_lines)

        if sm.is_file() and daily_rows_kept > 0:
            m1_lines: list[str] = []
            with gzip.open(sm, "rt", encoding="utf-8") as fi:
                hdr_m = fi.readline()
                for ln in fi:
                    parts = ln.split(",", 2)
                    if len(parts) >= 2 and parts[1][:10] <= DEV_END:
                        m1_lines.append(ln)
                        m1_rows_kept += 1
            if m1_rows_kept > 0:
                with gzip.open(dev_root / "bars_1m" / f"{sym}.csv.gz", "wt", encoding="utf-8") as fo:
                    fo.write(hdr_m)
                    fo.writelines(m1_lines)

        if daily_rows_kept > 0 and m1_rows_kept > 0:
            dev_active_symbols.append(sym)
            sf = data_root / "features" / f"{sym}_daily.json"
            if sf.is_file():
                raw_f = json.loads(sf.read_text(encoding="utf-8"))
                dev_f = {d: v for d, v in raw_f.items() if d <= DEV_END}
                (dev_root / "features" / f"{sym}_daily.json").write_text(
                    json.dumps(dev_f, separators=(",", ":")), encoding="utf-8"
                )
        else:
            # Remove any stale daily file for future-IPO symbols
            stale_d = dev_root / "daily" / f"{sym}.csv.gz"
            if stale_d.is_file():
                stale_d.unlink()

    dev_manifest = dict(manifest)
    dev_manifest["universe_symbols"] = dev_active_symbols
    dev_manifest["dev_truncated"] = True
    dev_manifest["dev_end"] = DEV_END
    dev_manifest["sealed_excluded_from"] = SEALED_TEST_START
    (dev_root / "manifest.json").write_text(json.dumps(dev_manifest, indent=2), encoding="utf-8")

    # Mechanically verify zero sealed dates exist anywhere in the materialized dev tree!
    audit = audit_dev_tree_zero_sealed(
        dev_root,
        dqe_dev_path if dqe_dev_path.is_file() else None,
        require_marker=False,
    )
    marker.write_text(
        json.dumps(
            {
                "dev_start": DEV_START,
                "dev_end": DEV_END,
                "sealed_excluded_from": SEALED_TEST_START,
                "symbols": len(dev_active_symbols),
                "excluded_future_symbols": len(manifest["universe_symbols"]) - len(dev_active_symbols),
                "audit": audit,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return dev_root


def build_dev_zip_bundle(
    dev_root: Path,
    dqe_dev_path: Path,
    zip_out: Path,
) -> dict[str, Any]:
    """Package physically stripped dev_data_v2 + hkex_dqe_dev_v2.json.gz into one Colab-safe zip."""
    audit = audit_dev_tree_zero_sealed(dev_root, dqe_dev_path)
    zip_out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_out, "w", compression=zipfile.ZIP_STORED) as zf:
        for p in sorted(dev_root.rglob("*")):
            if p.is_file():
                zf.write(p, arcname=f"dev_data_v2/{p.relative_to(dev_root)}")
        if dqe_dev_path.is_file():
            zf.write(dqe_dev_path, arcname=DEV_DQE_FILENAME)
    h = hashlib.sha256()
    with zip_out.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return {
        "zip_path": str(zip_out),
        "size_bytes": zip_out.stat().st_size,
        "sha256": h.hexdigest(),
        "audit": audit,
    }


# ---------------------------------------------------------------------------
# Memory-bounded DayPanel & parallel panel loader
# ---------------------------------------------------------------------------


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
    feat_dtype = np.float64 if ctx.get("feature_dtype") == "float64" else np.float32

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
    sorted_close_dates = sorted(close_by_date)
    sym_panels: list[DayPanel] = []
    for d in eval_dates:
        day_bars = bars_by_day.get(d)
        if not day_bars or len(day_bars) < 30:
            continue
        tks = tuple(b[0] for b in day_bars)
        opens64 = np.array([b[1] for b in day_bars], dtype=np.float64)
        highs64 = np.array([b[2] for b in day_bars], dtype=np.float64)
        lows64 = np.array([b[3] for b in day_bars], dtype=np.float64)
        closes64 = np.array([b[4] for b in day_bars], dtype=np.float64)
        vols64 = np.array([b[5] for b in day_bars], dtype=np.float64)

        hsi_d = hsi_intra.get(d, {})
        hst_d = hstech_intra.get(d, {})
        hsi_arr = np.array([hsi_d.get(tk[11:16], math.nan) for tk in tks], dtype=np.float64)
        hst_arr = np.array([hst_d.get(tk[11:16], math.nan) for tk in tks], dtype=np.float64)

        prev_c = next((close_by_date[pd] for pd in reversed(sorted_close_dates) if pd < d), None)
        # Compute intraday features in float64 BEFORE float32 storage so flat opens (open == prev_close)
        # NEVER produce phantom non-zero intra_gap_pct from float32 rounding!
        feats64 = compute_non_repainting_intraday_features(
            tks,
            opens64,
            highs64,
            lows64,
            closes64,
            vols64,
            hsi_arr,
            hst_arr,
            prev_close=prev_c,
        )
        # Keep OHLC prices in float64 so exact decimal barriers (e.g. 1.00 -> 1.02) never lose precision;
        # keep volumes & feature maps in float32 by default for memory-bounded multi-month loading.
        opens = opens64
        highs = highs64
        lows = lows64
        closes = closes64
        vols = vols64.astype(np.float32)
        feats_stored = {k: (v if feat_dtype is np.float64 else v.astype(np.float32)) for k, v in feats64.items()}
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
            features=feats_stored,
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
    require_prebuilt_dev: bool = False,
    feature_dtype: str = "float32",
) -> tuple[list[DayPanel], list[str]]:
    """Load strictly causal DayPanels. Dev mode ONLY reads physically truncated dev_data_v2."""
    if split == "dev":
        if end_date > DEV_END or end_date >= SEALED_TEST_START:
            raise SealedTestAccessError(
                f"Dev split end_date {end_date!r} exceeds DEV_END ({DEV_END}) or hits sealed holdout."
            )
        if (data_root / DEV_TRUNCATED_MARKER).is_file():
            effective_root = data_root
        elif require_prebuilt_dev:
            raise SealedTestAccessError(
                f"Prebuilt dev tree required but {data_root / DEV_TRUNCATED_MARKER} is missing; "
                "refusing to run prepare_dev_truncated_dataset inside dev mining."
            )
        else:
            effective_root = prepare_dev_truncated_dataset(data_root, cache_dir)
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
    hsi_rows = [
        r for r in _read_csv_gz(effective_root / "index" / "HK.800000_daily.csv.gz")
        if r["time_key"][:10] < max_label_date
    ]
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

    # Load HKEX raw dqe file: dev & locked paths ONLY ever read DEV_DQE_FILENAME!
    sealed_unlocked = is_sealed_unlocked(allow_sealed=allow_sealed)
    if split == "dev" or not sealed_unlocked:
        raw_dqe_path = cache_dir / DEV_DQE_FILENAME
        if not raw_dqe_path.is_file():
            alt = effective_root.parent / DEV_DQE_FILENAME
            if alt.is_file():
                raw_dqe_path = alt
    else:
        guard_date_access(end_date, allow_sealed=allow_sealed)
        raw_dqe_path = cache_dir / "hkex_dqe_raw_full.json.gz"
        if not raw_dqe_path.is_file():
            raw_dqe_path = cache_dir / DEV_DQE_FILENAME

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

    # Pre-read daily files to compute causal daily market breadth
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
        "feature_dtype": feature_dtype,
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
    ap = argparse.ArgumentParser(description="Signal Lab v2 dev dataset isolator & HKEX dqe utility.")
    ap.add_argument("--build-dev-bundle", action="store_true", help="Build physically stripped dev_data_v2 + zip.")
    ap.add_argument("--zip-out", default=str(DEFAULT_CACHE_DIR / "dev_bundle_v2_20260630.zip"))
    ap.add_argument("--fetch-dqe", action="store_true")
    ap.add_argument("--start", default="2025-11-25")
    ap.add_argument("--end", default=SEALED_TEST_END)
    ap.add_argument("--workers", type=int, default=12)
    args = ap.parse_args()

    if args.fetch_dqe:
        hsi_p = DEFAULT_DATA_ROOT / "index" / "HK.800000_daily.csv.gz"
        known = [r["time_key"][:10] for r in _read_csv_gz(hsi_p)] if hsi_p.is_file() else None
        res = fetch_hkex_dqe_range(args.start, args.end, max_workers=args.workers, known_trading_days=known)
        print(json.dumps(res, indent=2, ensure_ascii=False))
    if args.build_dev_bundle:
        dev_root = prepare_dev_truncated_dataset(force_rebuild=True)
        info = build_dev_zip_bundle(dev_root, DEFAULT_CACHE_DIR / DEV_DQE_FILENAME, Path(args.zip_out))
        print(json.dumps(info, indent=2, ensure_ascii=False))
