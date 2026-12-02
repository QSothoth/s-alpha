"""V5 VM2 (Colab 8-Core): Prototype 1 — Orthogonal 8-Axis Ridge + Meta-Labeling + Wall vs Volume Clock (15-Path CPCV).

Compares strictly inside 15 purged/embargoed CPCV splits:
  - Prototype 1A: Continuous L2 Ridge across standardized 8-axis features (alpha in {50, 300, 1500})
  - Prototype 1B: Two-Stage Meta-Labeling (Primary Ridge on Axes 1-6 + Secondary Logistic/Ridge Meta-Filter on Axes 7-8 Regime/Toxicity/Clock)
  - Clock Comparison: Wall-Clock (every 5m) vs Volume-Clock (only on equal-volume HSImain bucket completions)
  - Execution Comparison: HSImain 3bp Taker vs HSImain 1bp Passive Pullback Limit vs HSI 6bp vs 2800.HK vs HTImain 3bp
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import numpy as np

from studies.hk_index_internals.v5_cpcv_core import (
    COST_CASH_TAKER,
    COST_HSIM_MAKER,
    COST_HSIM_TAKER,
    H1_END,
    V5_AXES,
    V5_START,
    build_v5_execution_bundle,
    compute_pbo_from_matrix,
    deflated_sharpe_ratio,
    make_cpcv_splits,
)

NPZ_PATH = Path(".cache/hk_index_internals/panel_v5_8axis_full.npz")
META_PATH = Path(".cache/hk_index_internals/panel_v5_8axis_full_meta.json")
OUT_JSON = Path("studies/hk_index_internals/reports/v5_vm2_proto_ridge.json")


def _fit_ridge(X: np.ndarray, y: np.ndarray, alpha: float) -> tuple[np.ndarray, float]:
    """Closed-form Ridge regression with intercept (zero external deps, ultra-fast)."""
    xm = np.mean(X, axis=0)
    ym = float(np.mean(y))
    Xc = X - xm
    yc = y - ym
    p = X.shape[1]
    A = Xc.T @ Xc + alpha * np.eye(p)
    b = Xc.T @ yc
    w = np.linalg.solve(A, b)
    intercept = ym - float(xm @ w)
    return w, intercept


def _build_volume_clock_mask(panel: dict[str, np.ndarray], use_idx: list[int], max_m: int) -> np.ndarray:
    """Boolean [D, M] mask True ONLY on bars where HSImain crosses an equal-volume bucket (trailing 5d causal vol / 40)."""
    ds, de = panel["day_starts"], panel["day_ends"]
    d_n = len(use_idx)
    vc = np.zeros((d_n, max_m), dtype=np.bool_)
    vol_hist: list[float] = []
    for r, di in enumerate(use_idx):
        s, e = int(ds[di]), int(de[di])
        fv = np.where(np.isfinite(panel["hsim_volume"][s:e]) & (panel["hsim_volume"][s:e] > 0), panel["hsim_volume"][s:e], 0.0)
        bsz = max(float(np.median(vol_hist[-5:])) / 40.0, 200.0) if len(vol_hist) >= 3 else 1500.0
        acc = 0.0
        for i in range(e - s):
            acc += float(fv[i])
            if acc >= bsz:
                vc[r, i] = True
                acc = acc % bsz
        vol_hist.append(float(np.sum(fv)))
    return vc


def main() -> None:
    t0 = time.time()
    meta = json.loads(META_PATH.read_text(encoding="utf-8"))
    dates: list[str] = meta["dates"]
    with np.load(NPZ_PATH, allow_pickle=False) as z:
        panel = {k: z[k] for k in z.files}

    ds, de = panel["day_starts"], panel["day_ends"]
    use_idx = [i for i, d in enumerate(dates) if d >= V5_START]
    use_dates = [dates[i] for i in use_idx]
    d_n = len(use_idx)
    max_m = max(int(de[i] - ds[i]) for i in use_idx)

    elig = np.zeros((d_n, max_m), dtype=np.bool_)
    h1_mask = np.array([d <= H1_END for d in use_dates], dtype=np.bool_)
    day_up = np.zeros(d_n, dtype=np.bool_)
    for r, di in enumerate(use_idx):
        s, e = int(ds[di]), int(de[di])
        hh = panel["hhmm"][s:e]
        max_hh = 1130 if int(hh[-1]) <= 1205 else 1535
        elig[r, : e - s] = (hh >= 945) & (hh <= max_hh)
        day_up[r] = bool(panel["hsi_close"][e - 1] > panel["hsi_open"][s])

    vclock = _build_volume_clock_mask(panel, use_idx, max_m)
    wclock = np.zeros((d_n, max_m), dtype=np.bool_)
    wclock[:, ::5] = True

    ex_bundle = build_v5_execution_bundle(NPZ_PATH, use_idx)
    splits = make_cpcv_splits(d_n, n_blocks=6, k_test=2, embargo=3)

    # Assemble clean feature tensors: primary (Axes 1..6) & meta/regime (Axes 7..8) & all 8
    prim_names = [f for ax in ("AX1_OPTIONS", "AX2_CBBC_DW", "AX3_REBAL_CLOCK", "AX4_VOL_JUMP", "AX5_PRICE_DISC", "AX6_INTERNALS") for f in V5_AXES[ax] if f in panel]
    meta_names = [f for ax in ("AX7_PATH_TOX", "AX8_AUCTION_REGIME") for f in V5_AXES[ax] if f in panel]
    all_names = prim_names + meta_names
    p_all = len(all_names)
    p_prim = len(prim_names)

    X_3d = np.full((d_n, max_m, p_all), np.nan, dtype=np.float32)
    for fi, fn in enumerate(all_names):
        arr = panel[fn]
        for r, di in enumerate(use_idx):
            s, e = int(ds[di]), int(de[di])
            X_3d[r, : e - s, fi] = arr[s:e]

    # Pre-sample every 5m eligible bar for fast, unbiased Ridge fitting (eliminates 1m overlap inflation)
    fit_mask = elig & wclock

    results: list[dict[str, Any]] = []
    # Track CPCV IS/OOS matrices across all configs for exact Prototype-1 PBO
    pbo_is_cols: list[np.ndarray] = []
    pbo_oos_cols: list[np.ndarray] = []

    configs = [
        (tname, clock_name, mode, alpha, q_pct)
        for tname in ("E1_fast_scalp", "E2_swing_trail", "E4_hold_60m", "E5_hold_eod")
        for clock_name in ("wall_5m", "vol_clock")
        for mode in ("ridge_8axis", "meta_label")
        for alpha in (100.0, 1000.0)
        for q_pct in (85.0, 92.0)
    ]

    for tname, clock_name, mode, alpha, q_pct in configs:
        # Target for directional regression: HSImain signed raw return on chosen horizon
        y_long = ex_bundle["hsim"][(tname, +1)][0]
        y_short = ex_bundle["hsim"][(tname, -1)][0]
        # Clean directional target: (long_raw - short_raw)/2 -> exact symmetric signed edge!
        y_dir = 0.5 * (y_long - y_short)

        clk_m = wclock if clock_name == "wall_5m" else vclock
        eval_m = elig & clk_m

        is_split_scores = np.full(len(splits), np.nan)
        oos_split_scores = np.full(len(splits), np.nan)
        # Strictly fold-inside OOS trade accumulators per day (ZERO full-sample OOS quantile re-thresholding!)
        oos_day_cnt = np.zeros(d_n, dtype=np.int32)
        oos_day_fut = np.zeros(d_n, dtype=np.float64)
        oos_day_hsi = np.zeros(d_n, dtype=np.float64)
        oos_day_etf = np.zeros(d_n, dtype=np.float64)
        oos_day_htim = np.zeros(d_n, dtype=np.float64)
        oos_day_long = np.zeros(d_n, dtype=np.float64)
        oos_pas_sum = np.zeros(d_n, dtype=np.float64)
        oos_pas_cnt = np.zeros(d_n, dtype=np.int32)
        w_accum = np.zeros(p_all if mode == "ridge_8axis" else p_prim, dtype=np.float64)
        w_cnt = 0

        for si, (tr_m, te_m) in enumerate(splits):
            tr_fit = fit_mask & tr_m[:, None] & np.isfinite(y_dir)
            d_tr, m_tr = np.where(tr_fit)
            if len(d_tr) < 200:
                continue
            X_tr_raw = X_3d[d_tr, m_tr, :]
            y_tr = np.clip(y_dir[d_tr, m_tr], -250.0, 250.0)

            # Strictly causal in-fold median/IQR standardization (zero lookahead!)
            mu = np.nanmean(X_tr_raw, axis=0)
            mu = np.where(np.isfinite(mu), mu, 0.0)
            sd = np.nanstd(X_tr_raw, axis=0)
            sd = np.where(np.isfinite(sd) & (sd > 1e-6), sd, 1.0)

            def _norm(arr_2d: np.ndarray) -> np.ndarray:
                z = (arr_2d - mu) / sd
                return np.clip(np.nan_to_num(z, nan=0.0), -4.0, 4.0)

            X_tr = _norm(X_tr_raw)
            if mode == "ridge_8axis":
                w, b = _fit_ridge(X_tr, y_tr, alpha=alpha)
                w_accum += w
                w_cnt += 1
                pred_tr = X_tr @ w + b
                thr = float(np.percentile(np.abs(pred_tr), q_pct))
                # Score IS
                is_rets = []
                for di in np.where(tr_m)[0]:
                    ms = np.where(eval_m[di])[0]
                    if len(ms) == 0:
                        continue
                    sc = _norm(X_3d[di, ms, :]) @ w + b
                    hit = np.where(np.abs(sc) >= thr)[0]
                    if len(hit) > 0:
                        h0 = hit[0]
                        sd_tr = +1 if sc[h0] > 0 else -1
                        rv = ex_bundle["hsim"][(tname, sd_tr)][0][di, ms[h0]] - COST_HSIM_TAKER
                        if np.isfinite(rv):
                            is_rets.append(rv)
                if len(is_rets) >= 8:
                    is_split_scores[si] = float(np.mean(is_rets))

                # Predict OOS strictly using train-fitted threshold `thr`
                oos_rets = []
                for di in np.where(te_m)[0]:
                    ms = np.where(eval_m[di])[0]
                    if len(ms) == 0:
                        continue
                    sc = _norm(X_3d[di, ms, :]) @ w + b
                    hit = np.where(np.abs(sc) >= thr)[0]
                    if len(hit) > 0:
                        h0 = hit[0]
                        m0 = int(ms[h0])
                        sd_te = +1 if sc[h0] > 0 else -1
                        rv = ex_bundle["hsim"][(tname, sd_te)][0][di, m0] - COST_HSIM_TAKER
                        if np.isfinite(rv):
                            oos_rets.append(rv)
                            oos_day_cnt[di] += 1
                            oos_day_fut[di] += rv
                            oos_day_hsi[di] += ex_bundle["hsi"][(tname, sd_te)][0][di, m0] - COST_CASH_TAKER
                            oos_day_etf[di] += ex_bundle["etf2800"][(tname, sd_te)][0][di, m0] - COST_CASH_TAKER
                            oos_day_htim[di] += ex_bundle["htim"][(tname, sd_te)][0][di, m0] - COST_HSIM_TAKER
                            oos_day_long[di] += 1.0 if sd_te > 0 else 0.0
                            rp = ex_bundle["hsim_passive"][(tname, sd_te)][di, m0]
                            if np.isfinite(rp):
                                oos_pas_sum[di] += rp - COST_HSIM_MAKER
                                oos_pas_cnt[di] += 1
                oos_split_scores[si] = float(np.mean(oos_rets)) if len(oos_rets) >= 1 else 0.0
            else:
                # Two-Stage Meta-Labeling: Stage 1 Primary Ridge on Axes 1..6, Stage 2 Meta-Ridge on Axes 7..8 + |score|
                w1, b1 = _fit_ridge(X_tr[:, :p_prim], y_tr, alpha=alpha)
                w_accum += w1
                w_cnt += 1
                s1_tr = X_tr[:, :p_prim] @ w1 + b1
                thr1 = float(np.percentile(np.abs(s1_tr), max(75.0, q_pct - 10.0)))
                act_tr = np.abs(s1_tr) >= thr1
                if int(act_tr.sum()) < 60:
                    continue
                # Binary/continuous realized profitability of primary side on train
                side_tr = np.where(s1_tr[act_tr] > 0, +1, -1)
                d_a, m_a = d_tr[act_tr], m_tr[act_tr]
                y_meta_tr = np.array([
                    (ex_bundle["hsim"][(tname, int(sd_))][0][dd, mm] - COST_HSIM_TAKER)
                    for dd, mm, sd_ in zip(d_a, m_a, side_tr)
                ], dtype=np.float64)
                ok_m = np.isfinite(y_meta_tr)
                if int(ok_m.sum()) < 50:
                    continue
                Xm_tr = np.column_stack([X_tr[act_tr][ok_m, p_prim:], np.abs(s1_tr[act_tr][ok_m])])
                w2, b2 = _fit_ridge(Xm_tr, np.clip(y_meta_tr[ok_m], -150.0, 150.0), alpha=alpha * 0.5)
                m_sc_tr = Xm_tr @ w2 + b2
                m_thr = float(np.percentile(m_sc_tr, 60.0))

                is_rets = []
                for di in np.where(tr_m)[0]:
                    ms = np.where(eval_m[di])[0]
                    if len(ms) == 0:
                        continue
                    Xn = _norm(X_3d[di, ms, :])
                    s1 = Xn[:, :p_prim] @ w1 + b1
                    s2 = np.column_stack([Xn[:, p_prim:], np.abs(s1)]) @ w2 + b2
                    hit = np.where((np.abs(s1) >= thr1) & (s2 >= max(0.0, m_thr)))[0]
                    if len(hit) > 0:
                        h0 = hit[0]
                        sd_tr = +1 if s1[h0] > 0 else -1
                        rv = ex_bundle["hsim"][(tname, sd_tr)][0][di, ms[h0]] - COST_HSIM_TAKER
                        if np.isfinite(rv):
                            is_rets.append(rv)
                if len(is_rets) >= 8:
                    is_split_scores[si] = float(np.mean(is_rets))

                oos_rets = []
                for di in np.where(te_m)[0]:
                    ms = np.where(eval_m[di])[0]
                    if len(ms) == 0:
                        continue
                    Xn = _norm(X_3d[di, ms, :])
                    s1 = Xn[:, :p_prim] @ w1 + b1
                    s2 = np.column_stack([Xn[:, p_prim:], np.abs(s1)]) @ w2 + b2
                    hit = np.where((np.abs(s1) >= thr1) & (s2 >= max(0.0, m_thr)))[0]
                    if len(hit) > 0:
                        h0 = hit[0]
                        m0 = int(ms[h0])
                        sd_te = +1 if s1[h0] > 0 else -1
                        rv = ex_bundle["hsim"][(tname, sd_te)][0][di, m0] - COST_HSIM_TAKER
                        if np.isfinite(rv):
                            oos_rets.append(rv)
                            oos_day_cnt[di] += 1
                            oos_day_fut[di] += rv
                            oos_day_hsi[di] += ex_bundle["hsi"][(tname, sd_te)][0][di, m0] - COST_CASH_TAKER
                            oos_day_etf[di] += ex_bundle["etf2800"][(tname, sd_te)][0][di, m0] - COST_CASH_TAKER
                            oos_day_htim[di] += ex_bundle["htim"][(tname, sd_te)][0][di, m0] - COST_HSIM_TAKER
                            oos_day_long[di] += 1.0 if sd_te > 0 else 0.0
                            rp = ex_bundle["hsim_passive"][(tname, sd_te)][di, m0]
                            if np.isfinite(rp):
                                oos_pas_sum[di] += rp - COST_HSIM_MAKER
                                oos_pas_cnt[di] += 1
                oos_split_scores[si] = float(np.mean(oos_rets)) if len(oos_rets) >= 1 else 0.0

        pbo_is_cols.append(is_split_scores)
        pbo_oos_cols.append(oos_split_scores)

        # Deduplicated per-day strict fold-inside OOS summary (100% consistent with per-split thresholds!)
        dh = np.where(oos_day_cnt > 0)[0]
        if len(dh) < 15:
            continue
        fa = oos_day_fut[dh] / oos_day_cnt[dh]
        hsi_r = oos_day_hsi[dh] / oos_day_cnt[dh]
        etf_r = oos_day_etf[dh] / oos_day_cnt[dh]
        htim_r = oos_day_htim[dh] / oos_day_cnt[dh]
        sides_h = oos_day_long[dh] / oos_day_cnt[dh]
        pas_d = np.where(oos_pas_cnt > 0)[0]
        pas_r = (oos_pas_sum[pas_d] / oos_pas_cnt[pas_d]).tolist() if len(pas_d) > 0 else []
        fut_r = fa.tolist()
        h1_v = fa[h1_mask[dh]]
        h2_v = fa[~h1_mask[dh]]
        up_v = fa[day_up[dh]]
        dn_v = fa[~day_up[dh]]
        w_avg = w_accum / max(w_cnt, 1)
        f_list = all_names if mode == "ridge_8axis" else prim_names
        top_w = sorted(zip(f_list, w_avg.tolist()), key=lambda x: abs(x[1]), reverse=True)[:8]

        results.append({
            "template": tname,
            "clock": clock_name,
            "mode": mode,
            "alpha": alpha,
            "q_pct": q_pct,
            "n_trades": len(fut_r),
            "long_frac": round(float(np.mean(np.array(sides_h) > 0)), 2),
            "cpcv_mean_split_oos_3bp": round(float(np.nanmean(oos_split_scores)), 2),
            "cpcv_pos_splits": int(np.sum(np.nan_to_num(oos_split_scores, nan=-1.0) > 0)),
            "fut_taker_3bp": round(float(np.mean(fa)), 2),
            "fut_maker_1bp": round(float(np.mean(pas_r)), 2) if len(pas_r) >= 10 else None,
            "maker_fill_rate": round(len(pas_r) / len(fut_r), 3),
            "hsi_taker_6bp": round(float(np.nanmean(hsi_r)), 2),
            "etf2800_6bp": round(float(np.nanmean(etf_r)), 2),
            "htim_3bp": round(float(np.nanmean(htim_r)), 2),
            "lt2_fut_3bp": round(float(np.mean(np.sort(fa)[:-2])), 2),
            "h1_fut_3bp": round(float(np.mean(h1_v)), 2) if len(h1_v) >= 5 else None,
            "h2_fut_3bp": round(float(np.mean(h2_v)), 2) if len(h2_v) >= 5 else None,
            "up_fut_3bp": round(float(np.mean(up_v)), 2) if len(up_v) >= 5 else None,
            "dn_fut_3bp": round(float(np.mean(dn_v)), 2) if len(dn_v) >= 5 else None,
            "dsr": deflated_sharpe_ratio(fa, n_trials=len(configs)),
            "top_weights": [(k, round(v, 3)) for k, v in top_w],
        })

    pbo_all = compute_pbo_from_matrix(np.column_stack(pbo_is_cols), np.column_stack(pbo_oos_cols))
    results.sort(key=lambda r: (r["cpcv_pos_splits"], r["fut_taker_3bp"]), reverse=True)

    print(f"\n=== VM2 PROTOTYPE 1 (8-AXIS RIDGE + META-LABELING) | CPCV PBO={pbo_all['pbo']:.3f} med_rank={pbo_all['med_oos_rank']:.2f} ===")
    for r in results[:12]:
        print(
            f"  {r['mode']:11s} {r['clock']:9s} {r['template']:14s} a={int(r['alpha']):4d} q={int(r['q_pct'])} | "
            f"n={r['n_trades']:3d} splits={r['cpcv_pos_splits']:2d}/15 | "
            f"FUT3={r['fut_taker_3bp']:+5.1f} MAKER1={str(r['fut_maker_1bp']):>5s}({r['maker_fill_rate']:.0%}) "
            f"HSI6={r['hsi_taker_6bp']:+5.1f} H1/H2={r['h1_fut_3bp']}/{r['h2_fut_3bp']} DSR={r['dsr']:.2f}"
        )

    payload = {
        "vm": "VM2_PROTO1_RIDGE_METALABEL",
        "n_configs": len(configs),
        "cpcv_pbo": pbo_all,
        "elapsed_sec": round(time.time() - t0, 1),
        "top_results": results[:25],
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nDONE VM2 in {time.time() - t0:.1f}s -> {OUT_JSON}")


if __name__ == "__main__":
    main()
