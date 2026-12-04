"""Low-DOF physical HKEX Derivatives (CBBC + HSIO + HSIF) x Market Internals study (Colab 8-core).

Strict methodology:
- Aligned 1-year window across all datasets:
  * DEV (physically air-gapped on Colab): 2026-01-16 .. 2026-06-15 (99 trading days)
  * EMBARGO: 2026-06-16 .. 2026-06-30 (10 trading days)
  * SEALED (local one-shot blind test only): 2026-07-02 .. 2026-11-27 (105 trading days)
- 32 pre-registered physical dealer-hedging / CBBC knockout / HSIO GEX / HSIF OI composites
  (NO 80,000-combo blind grid search!).
- Evaluates HSI, HSTECH, 2800.HK, 3033.HK with t+1 OPEN entry, 6bp/12bp costs,
  DEV-A / DEV-B split-half, leave-top-2-days-out, and exact B=2000 Westfall-Young FWER.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
import json
import os
from pathlib import Path
from typing import Any, Callable

import numpy as np

from studies.hk_index_internals.census import (
    HORIZONS,
    PRIMARY_COST_BP,
    STRESS_COST_BP,
    _day_eod_index,
    _slot_return_matrix,
    _summarize_returns,
    _trade_metrics,
)
from studies.hk_index_internals.deriv_panel import (
    DERIV_DEV_META,
    DERIV_DEV_NPZ,
    DEV_DERIV_START,
    build_deriv_panel,
)
from studies.hk_index_internals.mine_colab import _precompute_day_features, _rolling_any
from studies.hk_index_internals.panel import DEV_END, SEALED_START


def _elig(d: dict[str, np.ndarray], sh: int = 945, eh: int = 1515) -> np.ndarray:
    hhmm = d["hhmm"]
    return (hhmm >= sh) & (hhmm <= eh)


def _fin(arr: np.ndarray) -> np.ndarray:
    return np.isfinite(arr)


# --- 32 Pre-Registered Physical Derivatives x Internals Composites ---

def build_deriv_composites() -> list[tuple[str, str, int, str, Callable[[dict[str, np.ndarray]], np.ndarray]]]:
    """Return list of (name, family, side, desc_cn, fn(day_dict) -> bool_mask)."""

    def _spec(name, fam, side, desc, fn):
        return (name, fam, side, desc, fn)

    return [
        # M1: CBBC Magnet Hunt (4)
        _spec(
            "D1a_bull_magnet_hunt_S", "M1_CBBC_MAGNET", -1,
            "贴身0.8%牛证重货>=600张 + 盘中宽度偏弱/TRIN高 -> 顺势杀牛做空",
            lambda d: _elig(d, 945, 1500) & (d["cbbc_bull_near080"] >= 600.0) & (
                (_fin(d["vwap_breadth"]) & (d["vwap_breadth"] <= 0.45)) | (_fin(d["trin_dvol"]) & (d["trin_dvol"] >= 1.4))
            ),
        ),
        _spec(
            "D1b_bull_magnet_imb_S", "M1_CBBC_MAGNET", -1,
            "下方牛重货远厚于熊(imb<=-2.0且>=1200张) + 价在VWAP下转阴 -> 做空杀牛",
            lambda d: _elig(d, 945, 1500) & (d["cbbc_near_imb"] <= -2.0) & (d["cbbc_bull_near150"] >= 1200.0)
            & _fin(d["hsi_vs_vwap"]) & (d["hsi_vs_vwap"] < 0.0) & d["hsi_turn_dn"],
        ),
        _spec(
            "D1c_bear_magnet_hunt_L", "M1_CBBC_MAGNET", +1,
            "贴身0.8%熊证重货>=400张 + 盘中宽度偏强/TRIN低 -> 顺势杀熊做多",
            lambda d: _elig(d, 945, 1500) & (d["cbbc_bear_near080"] >= 400.0) & (
                (_fin(d["vwap_breadth"]) & (d["vwap_breadth"] >= 0.55)) | (_fin(d["trin_dvol"]) & (d["trin_dvol"] <= 0.70))
            ),
        ),
        _spec(
            "D1d_bear_magnet_imb_L", "M1_CBBC_MAGNET", +1,
            "上方熊重货远厚于牛(imb>=+2.0且>=800张) + 价在VWAP上转阳 -> 做多杀熊",
            lambda d: _elig(d, 945, 1500) & (d["cbbc_near_imb"] >= 2.0) & (d["cbbc_bear_near150"] >= 800.0)
            & _fin(d["hsi_vs_vwap"]) & (d["hsi_vs_vwap"] > 0.0) & d["hsi_turn_up"],
        ),

        # M2: CBBC Post-Kill Reversal vs Cascade Continuation (6)
        _spec(
            "D2a_bull_killed_snapback_L", "M2_CBBC_KILL", +1,
            "盘中已打爆牛证>=800张 + 5m止跌拐头 -> 杀牛出清后反弹做多",
            lambda d: _elig(d, 945, 1515) & (d["cbbc_bull_killed_cum"] >= 800.0) & d["hsi_turn_up"],
        ),
        _spec(
            "D2b_bull_killed_heavy_snapback_L", "M2_CBBC_KILL", +1,
            "盘中打爆重度牛证>=1800张 + 5m止跌拐头 -> 极端杀牛洗盘反抽做多",
            lambda d: _elig(d, 945, 1515) & (d["cbbc_bull_killed_cum"] >= 1800.0) & d["hsi_turn_up"],
        ),
        _spec(
            "D2c_bull_killed_cascade_S", "M2_CBBC_KILL", -1,
            "盘中打爆牛证>=800张 + 宽度极弱<=30% -> 强平踩踏延续做空",
            lambda d: _elig(d, 945, 1500) & (d["cbbc_bull_killed_cum"] >= 800.0)
            & _fin(d["vwap_breadth"]) & (d["vwap_breadth"] <= 0.30),
        ),
        _spec(
            "D2d_bear_killed_fade_S", "M2_CBBC_KILL", -1,
            "盘中已打爆熊证>=500张 + 5m滞涨拐头 -> 杀熊结束回落做空",
            lambda d: _elig(d, 945, 1515) & (d["cbbc_bear_killed_cum"] >= 500.0) & d["hsi_turn_dn"],
        ),
        _spec(
            "D2e_bear_killed_heavy_fade_S", "M2_CBBC_KILL", -1,
            "盘中打爆重度熊证>=1100张 + 5m滞涨拐头 -> 极端杀熊回落做空",
            lambda d: _elig(d, 945, 1515) & (d["cbbc_bear_killed_cum"] >= 1100.0) & d["hsi_turn_dn"],
        ),
        _spec(
            "D2f_bear_killed_squeeze_L", "M2_CBBC_KILL", +1,
            "盘中打爆熊证>=500张 + 宽度极强>=70% -> 杀熊逼空延续做多",
            lambda d: _elig(d, 945, 1500) & (d["cbbc_bear_killed_cum"] >= 500.0)
            & _fin(d["vwap_breadth"]) & (d["vwap_breadth"] >= 0.70),
        ),

        # M3: T-1 Retail CBBC Net Flow & Structural Positioning (6)
        _spec(
            "D3a_retail_bull_crowd_fade_S", "M3_CBBC_FLOW", -1,
            "T-1散户大买牛证(z>=1.0或净买>=2000张) + 今日宽度<=45% -> 杀散户做空",
            lambda d: _elig(d, 945, 1510)
            & ((_fin(d["t1_cbbc_retail_z10"]) & (d["t1_cbbc_retail_z10"] >= 1.0)) | (_fin(d["t1_cbbc_retail_net_diff"]) & (d["t1_cbbc_retail_net_diff"] >= 2000.0)))
            & _fin(d["vwap_breadth"]) & (d["vwap_breadth"] <= 0.45),
        ),
        _spec(
            "D3b_retail_bull_crowd_trin_S", "M3_CBBC_FLOW", -1,
            "T-1散户大买牛证(z>=0.8) + 今日TRIN>=1.5 -> 散户拥挤+资金抛压做空",
            lambda d: _elig(d, 945, 1510)
            & _fin(d["t1_cbbc_retail_z10"]) & (d["t1_cbbc_retail_z10"] >= 0.8)
            & _fin(d["trin_dvol"]) & (d["trin_dvol"] >= 1.5),
        ),
        _spec(
            "D3c_retail_bear_crowd_squeeze_L", "M3_CBBC_FLOW", +1,
            "T-1散户大买熊证(z<=-1.0或净空<=-1500张) + 今日宽度>=55% -> 轧散户做多",
            lambda d: _elig(d, 945, 1510)
            & ((_fin(d["t1_cbbc_retail_z10"]) & (d["t1_cbbc_retail_z10"] <= -1.0)) | (_fin(d["t1_cbbc_retail_net_diff"]) & (d["t1_cbbc_retail_net_diff"] <= -1500.0)))
            & _fin(d["vwap_breadth"]) & (d["vwap_breadth"] >= 0.55),
        ),
        _spec(
            "D3d_retail_bear_crowd_trin_L", "M3_CBBC_FLOW", +1,
            "T-1散户大买熊证(z<=-0.8) + 今日TRIN<=0.65 -> 散户做空拥挤+买盘推力做多",
            lambda d: _elig(d, 945, 1510)
            & _fin(d["t1_cbbc_retail_z10"]) & (d["t1_cbbc_retail_z10"] <= -0.8)
            & _fin(d["trin_dvol"]) & (d["trin_dvol"] <= 0.65),
        ),
        _spec(
            "D3e_cbbc_struct_bull_heavy_S", "M3_CBBC_FLOW", -1,
            "T-1总牛熊比极高(logratio>=0.80) + 盘中宽度<=40%转阴 -> 牛重熊轻遇弱做空",
            lambda d: _elig(d, 945, 1510)
            & _fin(d["t1_cbbc_total_bb_logratio"]) & (d["t1_cbbc_total_bb_logratio"] >= 0.80)
            & _fin(d["vwap_breadth"]) & (d["vwap_breadth"] <= 0.40) & d["hsi_turn_dn"],
        ),
        _spec(
            "D3f_cbbc_struct_bear_heavy_L", "M3_CBBC_FLOW", +1,
            "T-1总牛熊比偏低(logratio<=0.25) + 盘中宽度>=60%转阳 -> 熊重遇强轧空做多",
            lambda d: _elig(d, 945, 1510)
            & _fin(d["t1_cbbc_total_bb_logratio"]) & (d["t1_cbbc_total_bb_logratio"] <= 0.25)
            & _fin(d["vwap_breadth"]) & (d["vwap_breadth"] >= 0.60) & d["hsi_turn_up"],
        ),

        # M4: HSIO Official Index Options OI Walls, GEX, PCR, IV/Skew (8)
        _spec(
            "D4a_call_wall_pos_gex_fade_S", "M4_HSIO", -1,
            "贴近前月Call Wall(<=1.5%) + 正Gamma + 5m拐头 -> 期权顶墙压制做空",
            lambda d: _elig(d, 945, 1515)
            & _fin(d["hsio_call_wall_dist"]) & (d["hsio_call_wall_dist"] <= 0.015) & (d["hsio_call_wall_dist"] >= -0.01)
            & _fin(d["hsio_near_gex"]) & (d["hsio_near_gex"] >= 0.01) & d["hsi_turn_dn"],
        ),
        _spec(
            "D4b_put_wall_pos_gex_bounce_L", "M4_HSIO", +1,
            "贴近前月Put Wall(<=2.5%) + 正Gamma + 5m拐头 -> 期权底墙支撑做多",
            lambda d: _elig(d, 945, 1515)
            & _fin(d["hsio_put_wall_dist"]) & (d["hsio_put_wall_dist"] <= 0.025) & (d["hsio_put_wall_dist"] >= -0.01)
            & _fin(d["hsio_near_gex"]) & (d["hsio_near_gex"] >= 0.01) & d["hsi_turn_up"],
        ),
        _spec(
            "D4c_neg_gex_trend_down_S", "M4_HSIO", -1,
            "负Gamma放大区(gex<=-0.02) + 宽度<=35% + TRIN>=1.5 -> 负Gamma加速做空",
            lambda d: _elig(d, 945, 1500)
            & _fin(d["hsio_near_gex"]) & (d["hsio_near_gex"] <= -0.02)
            & _fin(d["vwap_breadth"]) & (d["vwap_breadth"] <= 0.35)
            & _fin(d["trin_dvol"]) & (d["trin_dvol"] >= 1.5),
        ),
        _spec(
            "D4d_neg_gex_trend_up_L", "M4_HSIO", +1,
            "负Gamma放大区(gex<=-0.02) + 宽度>=65% + TRIN<=0.65 -> 负Gamma加速做多",
            lambda d: _elig(d, 945, 1500)
            & _fin(d["hsio_near_gex"]) & (d["hsio_near_gex"] <= -0.02)
            & _fin(d["vwap_breadth"]) & (d["vwap_breadth"] >= 0.65)
            & _fin(d["trin_dvol"]) & (d["trin_dvol"] <= 0.65),
        ),
        _spec(
            "D4e_hsio_pcr_high_reclaim_L", "M4_HSIO", +1,
            "T-1恒指期权PCR极高(>=1.40恐慌) + 盘中宽度>=55% -> 恐慌回补做多",
            lambda d: _elig(d, 945, 1510)
            & _fin(d["t1_hsio_vol_pcr"]) & (d["t1_hsio_vol_pcr"] >= 1.40)
            & _fin(d["vwap_breadth"]) & (d["vwap_breadth"] >= 0.55),
        ),
        _spec(
            "D4f_hsio_pcr_low_fade_S", "M4_HSIO", -1,
            "T-1恒指期权PCR偏低(<=1.05乐观) + 盘中宽度<=45% -> 乐观衰竭做空",
            lambda d: _elig(d, 945, 1510)
            & _fin(d["t1_hsio_vol_pcr"]) & (d["t1_hsio_vol_pcr"] <= 1.05)
            & _fin(d["vwap_breadth"]) & (d["vwap_breadth"] <= 0.45),
        ),
        _spec(
            "D4g_hsio_high_iv_washout_L", "M4_HSIO", +1,
            "高波环境(IV>=21%) + 盘中1m-TICK砸盘后5m拐头 -> 高波洗盘反抽做多",
            lambda d: _elig(d, 945, 1515)
            & _fin(d["t1_hsio_atm_iv"]) & (d["t1_hsio_atm_iv"] >= 21.0)
            & _rolling_any(_fin(d["tick1"]) & (d["tick1"] <= -0.60), 10) & d["hsi_turn_up"],
        ),
        _spec(
            "D4h_hsio_skew_steep_down_S", "M4_HSIO", -1,
            "期权偏度陡峭(skew>=4.8) + 盘中宽度<=40% -> 机构买Put避险兑现做空",
            lambda d: _elig(d, 945, 1510)
            & _fin(d["t1_hsio_skew"]) & (d["t1_hsio_skew"] >= 4.8)
            & _fin(d["vwap_breadth"]) & (d["vwap_breadth"] <= 0.40),
        ),

        # M5: HSIF Futures Overnight T+1, Basis & Institutional OI Flow (6)
        _spec(
            "D5a_hsif_ah_up_fade_S", "M5_HSIF", -1,
            "T-1夜盘期指大涨(>=+55bp) + 日盘宽度不跟(<=45%) -> 夜盘诱多回吐做空",
            lambda d: _elig(d, 945, 1500)
            & _fin(d["t1_hsif_ah_ret_bp"]) & (d["t1_hsif_ah_ret_bp"] >= 55.0)
            & _fin(d["vwap_breadth"]) & (d["vwap_breadth"] <= 0.45),
        ),
        _spec(
            "D5b_hsif_ah_dn_rebound_L", "M5_HSIF", +1,
            "T-1夜盘期指大跌(<=-55bp) + 日盘宽度转强(>=55%) -> 夜盘恐慌修复做多",
            lambda d: _elig(d, 945, 1500)
            & _fin(d["t1_hsif_ah_ret_bp"]) & (d["t1_hsif_ah_ret_bp"] <= -55.0)
            & _fin(d["vwap_breadth"]) & (d["vwap_breadth"] >= 0.55),
        ),
        _spec(
            "D5c_hsif_oi_long_build_L", "M5_HSIF", +1,
            "T-1期指增仓上涨(oi_dir>=+0.025) + 日盘宽度>=55%转阳 -> 机构多仓延续做多",
            lambda d: _elig(d, 945, 1500)
            & _fin(d["t1_hsif_oi_dir"]) & (d["t1_hsif_oi_dir"] >= 0.025)
            & _fin(d["vwap_breadth"]) & (d["vwap_breadth"] >= 0.55) & d["hsi_turn_up"],
        ),
        _spec(
            "D5d_hsif_oi_short_build_S", "M5_HSIF", -1,
            "T-1期指增仓下跌(oi_dir<=-0.025) + 日盘宽度<=45%转阴 -> 机构空仓延续做空",
            lambda d: _elig(d, 945, 1500)
            & _fin(d["t1_hsif_oi_dir"]) & (d["t1_hsif_oi_dir"] <= -0.025)
            & _fin(d["vwap_breadth"]) & (d["vwap_breadth"] <= 0.45) & d["hsi_turn_dn"],
        ),
        _spec(
            "D5e_hsif_deep_discount_L", "M5_HSIF", +1,
            "T-1期指深度贴水(<=-35bp) + 盘中宽度>=60% -> 贴水修复做多",
            lambda d: _elig(d, 945, 1500)
            & _fin(d["t1_hsif_basis_bp"]) & (d["t1_hsif_basis_bp"] <= -35.0)
            & _fin(d["vwap_breadth"]) & (d["vwap_breadth"] >= 0.60),
        ),
        _spec(
            "D5f_hsif_premium_fade_S", "M5_HSIF", -1,
            "T-1期指升水(>=+5bp) + 盘中宽度<=40% -> 升水回落做空",
            lambda d: _elig(d, 945, 1500)
            & _fin(d["t1_hsif_basis_bp"]) & (d["t1_hsif_basis_bp"] >= 5.0)
            & _fin(d["vwap_breadth"]) & (d["vwap_breadth"] <= 0.40),
        ),

        # M6: 3-Way Physical Resonance (CBBC + HSIO + Internals) (2)
        _spec(
            "D6a_triple_cbbc_hsio_short_S", "M6_TRIPLE", -1,
            "下方牛重货>=1200张 + (负GEX或散户净买牛) + 宽度<=45% -> 三重空头共振",
            lambda d: _elig(d, 945, 1500) & (d["cbbc_bull_near150"] >= 1200.0)
            & ((_fin(d["hsio_near_gex"]) & (d["hsio_near_gex"] <= 0.0)) | (_fin(d["t1_cbbc_retail_z10"]) & (d["t1_cbbc_retail_z10"] >= 0.5)))
            & _fin(d["vwap_breadth"]) & (d["vwap_breadth"] <= 0.45),
        ),
        _spec(
            "D6b_triple_cbbc_hsio_long_L", "M6_TRIPLE", +1,
            "(上方熊重货>=800或已杀牛>=1000) + (高PCR或散户买熊) + 宽度>=55%转阳 -> 三重多头共振",
            lambda d: _elig(d, 945, 1500)
            & ((d["cbbc_bear_near150"] >= 800.0) | (d["cbbc_bull_killed_cum"] >= 1000.0))
            & ((_fin(d["t1_hsio_vol_pcr"]) & (d["t1_hsio_vol_pcr"] >= 1.30)) | (_fin(d["t1_cbbc_retail_z10"]) & (d["t1_cbbc_retail_z10"] <= -0.5)))
            & _fin(d["vwap_breadth"]) & (d["vwap_breadth"] >= 0.55) & d["hsi_turn_up"],
        ),
    ]


def evaluate_deriv_slate(
    panel: dict[str, np.ndarray],
    meta: dict[str, Any],
    split: str = "dev",
    frozen_list: list[dict[str, Any]] | None = None,
    n_perm: int = 2000,
    seed: int = 20261205,
    confirm_unseal: bool = False,
) -> dict[str, Any]:
    dates: list[str] = meta["dates"]
    if split == "dev":
        day_indices = [i for i, d in enumerate(dates) if DEV_DERIV_START <= d <= DEV_END]
    elif split == "sealed":
        if not confirm_unseal:
            raise RuntimeError("SEALED split (>= 2026-07-01) is locked; pass --confirm-unseal-2026-07-01.")
        day_indices = [i for i, d in enumerate(dates) if d >= SEALED_START]
    else:
        raise ValueError(f"Bad split: {split}")

    n_days = len(day_indices)
    mid_row = n_days // 2
    day_starts = panel["day_starts"]
    day_ends = panel["day_ends"]

    days_feat = _precompute_day_features(panel, day_indices, use_top30=False)
    days_feat_top30 = _precompute_day_features(panel, day_indices, use_top30=True)

    slot_hsi = _slot_return_matrix(panel, day_indices, "hsi")
    slot_tech = _slot_return_matrix(panel, day_indices, "hstech")

    rng = np.random.default_rng(seed)
    perms = np.array([rng.permutation(n_days) for _ in range(n_perm)], dtype=np.int32)
    max_null_t_hsi = np.full(n_perm, -np.inf, dtype=np.float64)

    all_specs = build_deriv_composites()
    spec_map = {s[0]: s for s in all_specs}

    if frozen_list is not None:
        eval_items = [(spec_map[c["name"]], [c["horizon"]]) for c in frozen_list]
    else:
        eval_items = [(sp, [h for h, _ in HORIZONS]) for sp in all_specs]

    out_rows: list[dict[str, Any]] = []
    for (name, fam, side, desc, fn), h_list in eval_items:
        # Collect first trigger per day (full-160 and top-30 proxy)
        trigs_full: list[tuple[int, int, str]] = []
        trigs_t30: list[tuple[int, int]] = []
        for row_i, d in enumerate(days_feat):
            hhmm = d["hhmm"]
            eod_rel = int(d["eod_rel"][0])
            max_t = 1130 if int(hhmm[-1]) <= 1205 else 1525
            sig = fn(d)
            idx = np.where(sig & (hhmm <= max_t))[0]
            for t in idx:
                ti = int(t)
                if ti + 1 < eod_rel:
                    trigs_full.append((row_i, ti, dates[day_indices[row_i]]))
                    break

            d30 = days_feat_top30[row_i]
            sig30 = fn(d30)
            idx30 = np.where(sig30 & (hhmm <= max_t))[0]
            for t in idx30:
                ti = int(t)
                if ti + 1 < eod_rel:
                    trigs_t30.append((row_i, ti))
                    break

        h_results: dict[str, Any] = {}
        best_h = None
        best_t = -999.0

        for h_name in h_list:
            # Evaluate HSI, HSTECH, 2800, 3033, and Top-30 proxy
            raw_h, mfe_h, mae_h, raw_28 = [], [], [], []
            raw_t, mfe_t, mae_t, raw_30 = [], [], [], []
            rows_h, slots_h = [], []
            net_a_h, net_b_h = [], []
            net_a_t, net_b_t = [], []

            for row_i, ti, _dstr in trigs_full:
                di = day_indices[row_i]
                s, e = int(day_starts[di]), int(day_ends[di])
                mh = _trade_metrics(panel, s, e, ti, side, "hsi")
                if h_name not in mh:
                    continue
                r_h, mf_h, ma_h = mh[h_name]
                raw_h.append(r_h); mfe_h.append(mf_h); mae_h.append(ma_h)
                rows_h.append(row_i); slots_h.append(ti)
                if row_i < mid_row:
                    net_a_h.append(r_h - PRIMARY_COST_BP)
                else:
                    net_b_h.append(r_h - PRIMARY_COST_BP)

                m28 = _trade_metrics(panel, s, e, ti, side, "etf2800")
                if h_name in m28:
                    raw_28.append(m28[h_name][0])

                mt = _trade_metrics(panel, s, e, ti, side, "hstech")
                if h_name in mt:
                    r_t, mf_t, ma_t = mt[h_name]
                    raw_t.append(r_t); mfe_t.append(mf_t); mae_t.append(ma_t)
                    if row_i < mid_row:
                        net_a_t.append(r_t - PRIMARY_COST_BP)
                    else:
                        net_b_t.append(r_t - PRIMARY_COST_BP)
                m30 = _trade_metrics(panel, s, e, ti, side, "etf3033")
                if h_name in m30:
                    raw_30.append(m30[h_name][0])

            # Top-30 proxy on HSI
            raw_t30 = []
            for row_i, ti in trigs_t30:
                di = day_indices[row_i]
                s, e = int(day_starts[di]), int(day_ends[di])
                m_ = _trade_metrics(panel, s, e, ti, side, "hsi")
                if h_name in m_:
                    raw_t30.append(m_[h_name][0])

            sh = _summarize_returns(raw_h, mfe_h, mae_h)
            st = _summarize_returns(raw_t, mfe_t, mae_t)
            sh["etf_net_bp"] = round(float(np.mean(np.array(raw_28) - PRIMARY_COST_BP)), 2) if raw_28 else None
            st["etf_net_bp"] = round(float(np.mean(np.array(raw_30) - PRIMARY_COST_BP)), 2) if raw_30 else None
            sh["net_a"] = round(float(np.mean(net_a_h)), 2) if net_a_h else None
            sh["net_b"] = round(float(np.mean(net_b_h)), 2) if net_b_h else None
            sh["n_a"] = len(net_a_h)
            sh["n_b"] = len(net_b_h)
            st["net_a"] = round(float(np.mean(net_a_t)), 2) if net_a_t else None
            st["net_b"] = round(float(np.mean(net_b_t)), 2) if net_b_t else None
            sh["top30_net_bp"] = round(float(np.mean(np.array(raw_t30) - PRIMARY_COST_BP)), 2) if raw_t30 else None
            sh["top30_n"] = len(raw_t30)

            n_tr = len(rows_h)
            if n_tr >= 5:
                r_arr = np.array(rows_h, dtype=np.int32)
                s_arr = np.array(slots_h, dtype=np.int32)
                perm_r = perms[:, r_arr]

                vh = side * slot_hsi[h_name][perm_r, s_arr[None, :]] - PRIMARY_COST_BP
                vch = np.sum(np.isfinite(vh), axis=1)
                mnh = np.nanmean(vh, axis=1)
                sdh = np.nanstd(vh, axis=1, ddof=1)
                okh = vch >= max(3, n_tr // 2)
                sh["p_slot"] = round(float((1 + np.sum(np.where(okh, mnh >= sh["mean_net_bp"], False))) / (n_perm + 1)), 4)
                th_null = np.where(okh & (sdh > 1e-9), mnh / (sdh / np.sqrt(np.maximum(vch, 1))), -999.0)
                max_null_t_hsi = np.maximum(max_null_t_hsi, th_null)

                vt = side * slot_tech[h_name][perm_r, s_arr[None, :]] - PRIMARY_COST_BP
                vct = np.sum(np.isfinite(vt), axis=1)
                mnt = np.nanmean(vt, axis=1)
                okt = vct >= max(3, n_tr // 2)
                st["p_slot"] = round(float((1 + np.sum(np.where(okt, mnt >= st["mean_net_bp"], False))) / (n_perm + 1)), 4)
            else:
                sh["p_slot"] = 1.0
                st["p_slot"] = 1.0

            h_results[h_name] = {"hsi": sh, "hstech": st}
            if sh["n_days"] >= 6 and sh["t_stat"] > best_t:
                best_t = sh["t_stat"]
                best_h = h_name

        if best_h is None:
            best_h = h_list[0]
        out_rows.append({
            "name": name,
            "family": fam,
            "side": "LONG" if side > 0 else "SHORT",
            "description_cn": desc,
            "best_horizon": best_h,
            "best": h_results[best_h],
            "horizons": h_results,
            "trigger_dates": [x[2] for x in trigs_full],
        })

    # Attach exact Westfall-Young FWER across the 32-strategy slate
    for r in out_rows:
        bh = r["best_horizon"]
        t_obs = r["best"]["hsi"]["t_stat"]
        r["best"]["hsi"]["p_fwer"] = round(float((1 + np.sum(max_null_t_hsi >= t_obs)) / (n_perm + 1)), 4)
        sh = r["best"]["hsi"]
        st = r["best"]["hstech"]
        if split == "dev":
            r["gate_pass"] = bool(
                sh["n_days"] >= 7
                and sh["mean_net_bp"] > 10.0
                and sh["mean_stress_bp"] > 0.0
                and sh["leave_top2_net_bp"] > 0.0
                and sh["p_slot"] <= 0.05
                and (sh["net_a"] is not None and sh["net_a"] > 0.0 and sh["net_b"] is not None and sh["net_b"] > 0.0)
                and (sh["etf_net_bp"] is not None and sh["etf_net_bp"] > 0.0)
                and st["mean_net_bp"] > 0.0
            )
        else:
            r["gate_pass"] = bool(
                sh["n_days"] >= 5
                and sh["mean_net_bp"] > 5.0
                and sh["profit_factor"] >= 1.3
                and sh["leave_top1_net_bp"] > 0.0
                and sh["p_slot"] <= 0.10
                and (sh["etf_net_bp"] is not None and sh["etf_net_bp"] > 0.0)
            )
            r["verdict"] = "PROVISIONAL_PASS" if r["gate_pass"] else "BLIND_FAILED"

    out_rows.sort(key=lambda r: (r["gate_pass"], r["best"]["hsi"]["t_stat"]), reverse=True)
    return {
        "split": split,
        "date_range": [dates[day_indices[0]], dates[day_indices[-1]]],
        "n_days": n_days,
        "n_strategies": len(out_rows),
        "n_perm": n_perm,
        "n_gate_pass": sum(1 for r in out_rows if r["gate_pass"]),
        "results": out_rows,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Low-DOF HKEX CBBC + HSIO + HSIF x Internals study")
    ap.add_argument("--mode", choices=("dev", "sealed"), default="dev")
    ap.add_argument("--npz", type=Path, default=DERIV_DEV_NPZ)
    ap.add_argument("--meta", type=Path, default=DERIV_DEV_META)
    ap.add_argument("--frozen", type=Path)
    ap.add_argument("--n-perm", type=int, default=2000)
    ap.add_argument("--confirm-unseal-2026-07-01", action="store_true")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()

    if args.mode == "dev":
        meta = json.loads(args.meta.read_text(encoding="utf-8"))
        if max(meta["dates"]) > DEV_END:
            raise RuntimeError(f"Air-gap breach: {max(meta['dates'])} > {DEV_END}")
        with np.load(args.npz, allow_pickle=False) as z:
            panel = {k: z[k] for k in z.files}
        rep = evaluate_deriv_slate(panel, meta, split="dev", n_perm=args.n_perm)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(rep, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"=== DERIVATIVES x INTERNALS DEV ({rep['date_range'][0]}..{rep['date_range'][1]}, {rep['n_days']}d) | gate_pass={rep['n_gate_pass']}/{rep['n_strategies']} ===")
        for r in rep["results"][:18]:
            sh = r["best"]["hsi"]
            st = r["best"]["hstech"]
            fl = "PASS" if r["gate_pass"] else "    "
            print(
                f"  [{fl}] {r['name']:34s} {r['side']:5s} @{r['best_horizon']:4s} | "
                f"HSI n={sh['n_days']:2d} {sh['mean_net_bp']:+6.1f}bp (A:{str(sh['net_a']):>5s}/B:{str(sh['net_b']):>5s}) "
                f"lt2={sh['leave_top2_net_bp']:+5.1f} pf={sh['profit_factor']:4.2f} p={sh['p_slot']:.4f} fwer={sh['p_fwer']:.3f} etf={str(sh['etf_net_bp']):>5s} | "
                f"TECH {st['mean_net_bp']:+6.1f}bp | T30={str(sh['top30_net_bp']):>5s}"
            )
        return 0

    if not args.confirm_unseal_2026_07_01:
        raise SystemExit("Refusing sealed blind test without --confirm-unseal-2026-07-01")
    if not args.frozen:
        raise SystemExit("--frozen required in sealed mode")
    if args.out.exists():
        raise SystemExit(f"Write-once output exists: {args.out}")

    panel, meta = build_deriv_panel(force_rebuild=False)
    frozen_doc = json.loads(args.frozen.read_text(encoding="utf-8"))
    frozen_list = frozen_doc["candidates"] if isinstance(frozen_doc, dict) else frozen_doc
    rep = evaluate_deriv_slate(
        panel, meta, split="sealed", frozen_list=frozen_list, n_perm=args.n_perm, confirm_unseal=True
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(args.out), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(rep, indent=2, ensure_ascii=False))
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    print(f"=== DERIVATIVES x INTERNALS ONE-SHOT SEALED ({rep['date_range'][0]}..{rep['date_range'][1]}, {rep['n_days']}d) | pass={rep['n_gate_pass']}/{rep['n_strategies']} ===")
    for r in rep["results"]:
        sh = r["best"]["hsi"]
        st = r["best"]["hstech"]
        print(
            f"  [{r['verdict']:16s}] {r['name']:34s} {r['side']:5s} @{r['best_horizon']:4s} | "
            f"HSI n={sh['n_days']:2d} {sh['mean_net_bp']:+6.1f}bp lt1={sh['leave_top1_net_bp']:+6.1f} pf={sh['profit_factor']:4.2f} "
            f"p={sh['p_slot']:.4f} fwer={sh['p_fwer']:.3f} etf={str(sh['etf_net_bp']):>5s} | TECH {st['mean_net_bp']:+6.1f}bp | T30={str(sh['top30_net_bp']):>5s}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
