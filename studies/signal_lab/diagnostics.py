"""Causal post-entry intraday MFE/MAE, TP/SL barrier, BH-FDR, and overlap diagnostics."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Mapping, Sequence

import numpy as np

from .signal_spec import SignalSpec, evaluate_signal_vectorized
from .verify import COST_RATE, VerifyUniverse


@dataclass
class IntradayMfeTables:
    """Precomputed post-entry same-day MFE/MAE arrays aligned with VerifyUniverse.prepared."""
    long_mfe: list[np.ndarray]
    short_mfe: list[np.ndarray]
    long_mae: list[np.ndarray]
    short_mae: list[np.ndarray]
    pool_long_mfe: dict[tuple[str, int], np.ndarray]
    pool_short_mfe: dict[tuple[str, int], np.ndarray]
    opt_pool_long_mfe: dict[tuple[str, int], np.ndarray]
    opt_pool_short_mfe: dict[tuple[str, int], np.ndarray]


def build_intraday_mfe_tables(universe: VerifyUniverse) -> IntradayMfeTables:
    """Compute exact same-day post-entry MFE/MAE from entry bar j0 (s_i + 1) open to day end."""
    long_mfe_list: list[np.ndarray] = []
    short_mfe_list: list[np.ndarray] = []
    long_mae_list: list[np.ndarray] = []
    short_mae_list: list[np.ndarray] = []
    pool_l_acc: dict[tuple[str, int], list[float]] = {}
    pool_s_acc: dict[tuple[str, int], list[float]] = {}
    opt_l_acc: dict[tuple[str, int], list[float]] = {}
    opt_s_acc: dict[tuple[str, int], list[float]] = {}

    for prep in universe.prepared:
        p = prep.panel
        n = len(p.closes)
        lmfe = np.full(n, np.nan, dtype=np.float64)
        smfe = np.full(n, np.nan, dtype=np.float64)
        lmae = np.full(n, np.nan, dtype=np.float64)
        smae = np.full(n, np.nan, dtype=np.float64)
        has_opt = "hkex_options" in p.available_sources
        if n > 0:
            hi64 = p.highs.astype(np.float64)
            lo64 = p.lows.astype(np.float64)
            hi_clean = np.where(np.isfinite(hi64), hi64, -np.inf)
            lo_clean = np.where(np.isfinite(lo64) & (lo64 > 0), lo64, np.inf)
            suf_hi = np.maximum.accumulate(hi_clean[::-1])[::-1]
            suf_lo = np.minimum.accumulate(lo_clean[::-1])[::-1]
            slot_to_idx: dict[int, int] = {}
            for idx in range(n):
                s = int(prep.minute_slots[idx])
                if s >= 0 and s not in slot_to_idx:
                    slot_to_idx[s] = idx

            for i in range(n):
                if not prep.fillable_0m[i]:
                    continue
                s_i = int(prep.minute_slots[i])
                j0 = slot_to_idx.get(s_i + 1)
                if j0 is None:
                    continue
                ep0 = float(p.opens[j0])
                hi_after = float(suf_hi[j0])
                lo_after = float(suf_lo[j0])
                if ep0 <= 0.0 or not (math.isfinite(hi_after) and math.isfinite(lo_after)):
                    continue
                lv = max(0.0, hi_after / ep0 - 1.0)
                sv = max(0.0, 1.0 - lo_after / ep0)
                lmfe[i] = lv
                smfe[i] = sv
                lmae[i] = lo_after / ep0 - 1.0
                smae[i] = 1.0 - hi_after / ep0
                key = (p.date, s_i)
                pool_l_acc.setdefault(key, []).append(lv)
                pool_s_acc.setdefault(key, []).append(sv)
                if has_opt:
                    opt_l_acc.setdefault(key, []).append(lv)
                    opt_s_acc.setdefault(key, []).append(sv)

        long_mfe_list.append(lmfe)
        short_mfe_list.append(smfe)
        long_mae_list.append(lmae)
        short_mae_list.append(smae)

    return IntradayMfeTables(
        long_mfe=long_mfe_list,
        short_mfe=short_mfe_list,
        long_mae=long_mae_list,
        short_mae=short_mae_list,
        pool_long_mfe={k: np.array(v, dtype=np.float64) for k, v in pool_l_acc.items()},
        pool_short_mfe={k: np.array(v, dtype=np.float64) for k, v in pool_s_acc.items()},
        opt_pool_long_mfe={k: np.array(v, dtype=np.float64) for k, v in opt_l_acc.items()},
        opt_pool_short_mfe={k: np.array(v, dtype=np.float64) for k, v in opt_s_acc.items()},
    )


def _weighted_quantile(values: np.ndarray, weights: np.ndarray, q: float) -> float:
    if len(values) == 0:
        return 0.0
    order = np.argsort(values)
    v_s = values[order]
    w_s = weights[order]
    cdf = np.cumsum(w_s) / max(1e-12, float(np.sum(w_s)))
    return float(np.interp(q, cdf, v_s))


def compute_candidate_mfe_stats(
    spec: SignalSpec,
    universe: VerifyUniverse,
    mfe_tables: IntradayMfeTables,
) -> dict[str, Any]:
    """Compute post-entry MFE/MAE tail stats & causal intraday TP/SL barriers vs source-matched pool."""
    uses_opt = "hkex_options" in spec.sources
    pool_long = mfe_tables.opt_pool_long_mfe if uses_opt else mfe_tables.pool_long_mfe
    pool_short = mfe_tables.opt_pool_short_mfe if uses_opt else mfe_tables.pool_short_mfe

    tr_mfe: list[float] = []
    tr_mae: list[float] = []
    pool_ge2: list[float] = []
    pool_ge3: list[float] = []
    pool_ge5: list[float] = []
    pool_mix_vals: list[np.ndarray] = []
    pool_mix_wts: list[np.ndarray] = []
    tp2_sl15: list[float] = []
    tp3_sl15: list[float] = []
    n_long = 0
    n_short = 0

    for p_idx, prep in enumerate(universe.prepared):
        p = prep.panel
        sig_arr = evaluate_signal_vectorized(
            spec, p.features, p.available_sources, len(p.closes), scalar_features=p.scalar_features
        )
        if not np.any(sig_arr):
            continue
        slot_to_idx: dict[int, int] | None = None
        seen_dir: set[int] = set()
        for idx in np.flatnonzero(sig_arr):
            d_val = int(sig_arr[idx])
            if d_val in seen_dir:
                continue
            seen_dir.add(d_val)
            if not prep.fillable_0m[idx]:
                continue
            s_i = int(prep.minute_slots[idx])
            key = (p.date, s_i)
            if d_val > 0:
                mv = float(mfe_tables.long_mfe[p_idx][idx])
                av = float(mfe_tables.long_mae[p_idx][idx])
                pool_arr = pool_long.get(key)
            else:
                mv = float(mfe_tables.short_mfe[p_idx][idx])
                av = float(mfe_tables.short_mae[p_idx][idx])
                pool_arr = pool_short.get(key)
            if not (math.isfinite(mv) and math.isfinite(av)):
                continue
            if d_val > 0:
                n_long += 1
            else:
                n_short += 1
            tr_mfe.append(mv)
            tr_mae.append(av)
            if pool_arr is not None and len(pool_arr) > 0:
                pa64 = pool_arr.astype(np.float64)
                pa64 = pa64[np.isfinite(pa64)]
                if len(pa64) > 0:
                    pool_ge2.append(float(np.mean(pa64 >= 0.02)))
                    pool_ge3.append(float(np.mean(pa64 >= 0.03)))
                    pool_ge5.append(float(np.mean(pa64 >= 0.05)))
                    pool_mix_vals.append(pa64)
                    pool_mix_wts.append(np.full(len(pa64), 1.0 / len(pa64), dtype=np.float64))

            # Causal bar-by-bar intraday barrier race (conservative tie-break: SL wins on same-bar hit)
            if slot_to_idx is None:
                slot_to_idx = {}
                for k_idx in range(len(p.closes)):
                    sk = int(prep.minute_slots[k_idx])
                    if sk >= 0 and sk not in slot_to_idx:
                        slot_to_idx[sk] = k_idx
            j0 = slot_to_idx.get(s_i + 1)
            if j0 is not None and p.opens[j0] > 0:
                ep = float(p.opens[j0])
                op_a = p.opens[j0:].astype(np.float64)
                hi_a = p.highs[j0:].astype(np.float64)
                lo_a = p.lows[j0:].astype(np.float64)
                eod = float(p.closes[-1])
                if d_val > 0:
                    op_ret = op_a / ep - 1.0
                    fav = hi_a / ep - 1.0
                    adv = lo_a / ep - 1.0
                    eod_r = eod / ep - 1.0
                else:
                    op_ret = 1.0 - op_a / ep
                    fav = 1.0 - lo_a / ep
                    adv = 1.0 - hi_a / ep
                    eod_r = 1.0 - eod / ep
                for tp, sl, bucket in ((0.02, 0.015, tp2_sl15), (0.03, 0.015, tp3_sl15)):
                    h_tp = np.flatnonzero(fav >= tp)
                    h_sl = np.flatnonzero(adv <= -sl)
                    t_tp = int(h_tp[0]) if len(h_tp) else 999999
                    t_sl = int(h_sl[0]) if len(h_sl) else 999999
                    if t_tp < t_sl:
                        bucket.append(tp - COST_RATE)
                    elif t_sl <= t_tp and t_sl < 999999:
                        # If the stop-crossing bar opens past -sl, fill at the actual gap-through open.
                        sl_fill = min(-sl, float(op_ret[t_sl]))
                        bucket.append(sl_fill - COST_RATE)
                    else:
                        bucket.append(eod_r - COST_RATE)

    if not tr_mfe:
        return {
            "n_filled": 0, "n_long": 0, "n_short": 0,
            "mfe_ge_2pct": None, "pool_mfe_ge_2pct": None, "lift_ge_2pct": None,
            "mfe_ge_3pct": None, "pool_mfe_ge_3pct": None, "lift_ge_3pct": None,
            "mfe_ge_5pct": None, "pool_mfe_ge_5pct": None, "lift_ge_5pct": None,
            "mfe_p50_bp": None, "mfe_p75_bp": None, "mfe_p90_bp": None, "pool_mfe_p90_bp": None,
            "mae_p50_bp": None, "mfe_mae_p50_ratio": None,
            "barrier_tp2_sl15_bp": None, "barrier_tp3_sl15_bp": None,
        }

    arr = np.array(tr_mfe, dtype=np.float64)
    mae_arr = np.array(tr_mae, dtype=np.float64)
    r2, r3, r5 = float(np.mean(arr >= 0.02)), float(np.mean(arr >= 0.03)), float(np.mean(arr >= 0.05))
    p2 = float(np.mean(pool_ge2)) if pool_ge2 else 0.0
    p3 = float(np.mean(pool_ge3)) if pool_ge3 else 0.0
    p5 = float(np.mean(pool_ge5)) if pool_ge5 else 0.0
    m50, m75, m90 = float(np.percentile(arr, 50)), float(np.percentile(arr, 75)), float(np.percentile(arr, 90))
    pp90 = _weighted_quantile(np.concatenate(pool_mix_vals), np.concatenate(pool_mix_wts), 0.90) if pool_mix_vals else 0.0
    mae50 = float(np.percentile(np.abs(mae_arr), 50))

    return {
        "n_filled": len(tr_mfe),
        "n_long": n_long,
        "n_short": n_short,
        "mfe_ge_2pct": round(r2, 4),
        "pool_mfe_ge_2pct": round(p2, 4),
        "lift_ge_2pct": round(r2 / max(1e-4, p2), 2),
        "mfe_ge_3pct": round(r3, 4),
        "pool_mfe_ge_3pct": round(p3, 4),
        "lift_ge_3pct": round(r3 / max(1e-4, p3), 2),
        "mfe_ge_5pct": round(r5, 4),
        "pool_mfe_ge_5pct": round(p5, 4),
        "lift_ge_5pct": round(r5 / max(1e-4, p5), 2),
        "mfe_p50_bp": round(m50 * 10000.0, 1),
        "mfe_p75_bp": round(m75 * 10000.0, 1),
        "mfe_p90_bp": round(m90 * 10000.0, 1),
        "pool_mfe_p90_bp": round(pp90 * 10000.0, 1),
        "mae_p50_bp": round(mae50 * 10000.0, 1),
        "mfe_mae_p50_ratio": round(m50 / max(1e-4, mae50), 2),
        "barrier_tp2_sl15_bp": round(float(np.mean(tp2_sl15)) * 10000.0, 2) if tp2_sl15 else None,
        "barrier_tp3_sl15_bp": round(float(np.mean(tp3_sl15)) * 10000.0, 2) if tp3_sl15 else None,
    }


def compute_bh_qvalues(p_values: Sequence[float], total_m: int | None = None) -> list[float]:
    n = len(p_values)
    if n == 0:
        return []
    m = max(n, int(total_m)) if total_m is not None else n
    order = sorted(range(n), key=lambda i: p_values[i])
    q_vals = [1.0] * n
    running_min = 1.0
    for rank_rev in range(n - 1, -1, -1):
        idx = order[rank_rev]
        rank = rank_rev + 1
        q = min(1.0, float(p_values[idx]) * m / rank)
        running_min = min(running_min, q)
        q_vals[idx] = running_min
    return q_vals
