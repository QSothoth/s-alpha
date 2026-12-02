"""V5 VM4 (Colab 8-Core): Prototype 3 — 2025-2026 Frontier Path-Signature (Lévy Area) + Regularized GBT/Linear (15-Path CPCV).

Combines multi-scale Level-2 Path Signatures (15m/30m/60m Lévy Areas & path increments over HSImain, HSI, EW160, Basis, Tech-Fin)
with key derivatives/regime state variables (HVL, CBBC kill ratio, VRP, IV term slope, Skew, LETF rebal, VPIN, Variance Ratio).
Compares strictly inside 15 purged/embargoed CPCV splits:
  - Model 3A: Linear Path-Signature Functional (L2 Ridge)
  - Model 3B: Heavily Regularized Shallow Gradient-Boosted Stumps/Trees (pure NumPy, L14-compliant;
              historical archived JSON `v5_vm4_proto_signature.json` recorded the original Colab HistGBT run).
Reports exact CPCV PBO, DSR, H1/H2, Up/Dn, Taker 3bp vs Passive Maker 1bp, HSI 6bp, 2800.HK, HTImain 3bp.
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
    V5_START,
    build_v5_execution_bundle,
    compute_pbo_from_matrix,
    deflated_sharpe_ratio,
    make_cpcv_splits,
)
from studies.hk_index_internals.v5_eight_axis_panel import _rolling_levy_area

NPZ_PATH = Path(".cache/hk_index_internals/panel_v5_8axis_full.npz")
META_PATH = Path(".cache/hk_index_internals/panel_v5_8axis_full_meta.json")
OUT_JSON = Path("studies/hk_index_internals/reports/v5_vm4_proto_signature.json")


def _fit_ridge(X: np.ndarray, y: np.ndarray, alpha: float) -> tuple[np.ndarray, float]:
    xm = np.mean(X, axis=0)
    ym = float(np.mean(y))
    Xc = X - xm
    yc = y - ym
    w = np.linalg.solve(Xc.T @ Xc + alpha * np.eye(X.shape[1]), Xc.T @ yc)
    return w, ym - float(xm @ w)


class _PureNumpyShallowGBT:
    """L14-compliant pure-NumPy L2-regularized gradient boosted decision stumps/trees."""

    def __init__(
        self,
        max_iter: int = 80,
        min_samples_leaf: int = 80,
        l2_regularization: float = 10.0,
        learning_rate: float = 0.05,
        n_bins: int = 16,
    ) -> None:
        self.max_iter = max_iter
        self.min_samples_leaf = min_samples_leaf
        self.l2 = l2_regularization
        self.lr = learning_rate
        self.n_bins = n_bins
        self.base_ = 0.0
        self.stumps_: list[tuple[int, float, float, float]] = []

    def fit(self, X: np.ndarray, y: np.ndarray) -> "_PureNumpyShallowGBT":
        n, p = X.shape
        self.base_ = float(np.mean(y))
        pred = np.full(n, self.base_, dtype=np.float64)
        self.stumps_ = []
        qs = np.linspace(0.1, 0.9, self.n_bins)
        cand_thrs = [np.unique(np.quantile(X[:, j], qs)) for j in range(p)]

        for _ in range(self.max_iter):
            resid = y - pred
            best_gain = 0.0
            best_split: tuple[int, float, float, float] | None = None
            tot_g = float(np.sum(resid))
            parent_score = (tot_g * tot_g) / (n + self.l2)
            for j in range(p):
                xj = X[:, j]
                for thr in cand_thrs[j]:
                    left = xj <= thr
                    n_l = int(np.sum(left))
                    n_r = n - n_l
                    if n_l < self.min_samples_leaf or n_r < self.min_samples_leaf:
                        continue
                    g_l = float(np.sum(resid[left]))
                    g_r = tot_g - g_l
                    gain = (g_l * g_l) / (n_l + self.l2) + (g_r * g_r) / (n_r + self.l2) - parent_score
                    if gain > best_gain:
                        best_gain = gain
                        best_split = (j, float(thr), g_l / (n_l + self.l2), g_r / (n_r + self.l2))
            if best_split is None:
                break
            j, thr, v_l, v_r = best_split
            self.stumps_.append(best_split)
            pred += self.lr * np.where(X[:, j] <= thr, v_l, v_r)
        return self

    def predict(self, X: np.ndarray) -> np.ndarray:
        out = np.full(X.shape[0], self.base_, dtype=np.float64)
        for j, thr, v_l, v_r in self.stumps_:
            out += self.lr * np.where(X[:, j] <= thr, v_l, v_r)
        return out


def _build_multiscale_sig_features(panel: dict[str, np.ndarray], use_idx: list[int], max_m: int) -> tuple[list[str], np.ndarray]:
    """Compute strictly causal multi-scale (15m, 30m, 60m) Level-2 Path Signatures + key derivatives states."""
    ds, de = panel["day_starts"], panel["day_ends"]
    d_n = len(use_idx)

    state_keys = [
        "ax1_hvl_dist_atr", "ax1_net_gex_live", "ax1_charm_flow", "ax1_vanna_flow", "ax1_dte_monthly",
        "ax2_cbbc_kill_ratio_150", "ax2_cbbc_kill_ratio_300", "ax2_cbbc_bull_mag_atr", "ax2_cbbc_bear_mag_atr",
        "ax2_cbbc_retail_acc3d", "ax2_dw_vs_cbbc_div", "ax2_cbbc_ko_imbal_15m",
        "ax3_letf_rebal_hsi", "ax3_imom_first30_bp", "ax3_session_phase",
        "ax4_vrp_5d", "ax4_iv_term_slope", "ax4_iv_skew", "ax4_rs_asym_60m", "ax4_jump_ratio_30m", "ax4_rough_hurst_60m",
        "ax5_hsim_basis_z", "ax5_hsif_roll_chg3d", "ax5_etf2800_prem_bp", "ax5_top5_lead_hsi_5m",
        "ax6_avg_corr_30m", "ax6_cap_minus_ew_bp", "ax6_inhl_60m", "ax6_open_trin_30m", "ax6_chande_thrust_30m",
        "ax7_vpin_volclock", "ax7_kyle_lambda_30m", "ax7_amihud_30m", "ax7_hawkes_burst",
        "ax8_var_ratio_5m", "ax8_kaufman_er_30m", "ax8_camarilla_pos", "ax8_td9_15m", "hsim_15m_rsi6",
    ]
    sig_names = [
        f"sig_la_{p}_{w}m"
        for p in ("fut_spot", "ew_fut", "bas_fut", "tech_fin")
        for w in (15, 30, 60)
    ] + [
        f"sig_inc_{s}_{w}m"
        for s in ("fut", "ew", "bas")
        for w in (15, 30, 60)
    ]
    all_names = sig_names + state_keys
    X = np.full((d_n, max_m, len(all_names)), np.nan, dtype=np.float32)

    for r, di in enumerate(use_idx):
        s, e = int(ds[di]), int(de[di])
        m = e - s
        fc = panel["hsim_close"][s:e]
        hc = panel["hsi_close"][s:e]
        ho0 = float(panel["hsi_open"][s])
        fo0 = float(fc[0]) if np.isfinite(fc[0]) else np.nan
        f_bp = (fc / fo0 - 1.0) * 10000.0 if (np.isfinite(fo0) and fo0 > 0) else np.full(m, np.nan)
        h_bp = (hc / ho0 - 1.0) * 10000.0 if (np.isfinite(ho0) and ho0 > 0) else np.full(m, np.nan)
        ew_bp = panel["ax6_ew160_bp"][s:e]
        bas = panel["hsim_basis_bp"][s:e]
        t_bp = panel["sec_tech_bp"][s:e]
        fin_bp = panel["sec_fin_bp"][s:e]

        col = 0
        for x_s, y_s in ((f_bp, h_bp), (ew_bp, f_bp), (bas, f_bp), (t_bp, fin_bp)):
            for w in (15, 30, 60):
                X[r, :m, col] = _rolling_levy_area(x_s, y_s, w)
                col += 1
        for src in (f_bp, ew_bp, bas):
            for w in (15, 30, 60):
                if m > w:
                    X[r, w:m, col] = src[w:] - src[:-w]
                col += 1
        for sk in state_keys:
            X[r, :m, col] = panel[sk][s:e]
            col += 1

    return all_names, X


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

    print(f"[VM4] Building multi-scale Level-2 Path Signature + Derivatives State tensor ({d_n}d)...")
    feat_names, X_3d = _build_multiscale_sig_features(panel, use_idx, max_m)
    print(f"[VM4] Tensor shape={X_3d.shape} built in {time.time() - t0:.1f}s")

    ex_bundle = build_v5_execution_bundle(NPZ_PATH, use_idx)
    splits = make_cpcv_splits(d_n, n_blocks=6, k_test=2, embargo=3)

    step5 = np.zeros((d_n, max_m), dtype=np.bool_)
    step5[:, ::5] = True
    eval_m = elig & step5

    configs = [
        (tname, learner, q_pct)
        for tname in ("E1_fast_scalp", "E2_swing_trail", "E4_hold_60m", "E5_hold_eod")
        for learner in ("sig_ridge_only", "sig_plus_state_ridge", "sig_plus_state_hgbt")
        for q_pct in (85.0, 92.0)
    ]

    n_sig_only = 21  # first 21 cols are pure multi-scale Path Signatures & increments
    results: list[dict[str, Any]] = []
    pbo_is_cols: list[np.ndarray] = []
    pbo_oos_cols: list[np.ndarray] = []

    for tname, learner, q_pct in configs:
        y_dir = 0.5 * (ex_bundle["hsim"][(tname, +1)][0] - ex_bundle["hsim"][(tname, -1)][0])
        use_cols = slice(0, n_sig_only) if learner == "sig_ridge_only" else slice(0, X_3d.shape[2])

        is_sp = np.full(len(splits), np.nan)
        oos_sp = np.full(len(splits), np.nan)
        oos_day_cnt = np.zeros(d_n, dtype=np.int32)
        oos_day_fut = np.zeros(d_n, dtype=np.float64)
        oos_day_hsi = np.zeros(d_n, dtype=np.float64)
        oos_day_etf = np.zeros(d_n, dtype=np.float64)
        oos_day_htim = np.zeros(d_n, dtype=np.float64)
        oos_pas_sum = np.zeros(d_n, dtype=np.float64)
        oos_pas_cnt = np.zeros(d_n, dtype=np.int32)

        for si, (tr_m, te_m) in enumerate(splits):
            tr_fit = eval_m & tr_m[:, None] & np.isfinite(y_dir)
            d_tr, m_tr = np.where(tr_fit)
            if len(d_tr) < 200:
                continue
            Xtr_raw = X_3d[d_tr, m_tr, use_cols]
            y_tr = np.clip(y_dir[d_tr, m_tr], -250.0, 250.0)

            mu = np.nanmean(Xtr_raw, axis=0)
            mu = np.where(np.isfinite(mu), mu, 0.0)
            sd = np.nanstd(Xtr_raw, axis=0)
            sd = np.where(np.isfinite(sd) & (sd > 1e-6), sd, 1.0)

            def _norm(a: np.ndarray) -> np.ndarray:
                return np.clip(np.nan_to_num((a - mu) / sd, nan=0.0), -4.0, 4.0)

            Xtr = _norm(Xtr_raw)
            if learner == "sig_plus_state_hgbt":
                reg = _PureNumpyShallowGBT(
                    max_iter=80, min_samples_leaf=80, l2_regularization=10.0,
                    learning_rate=0.05,
                )
                reg.fit(Xtr, y_tr)
                pred_tr = reg.predict(Xtr)
                pred_fn = reg.predict
            else:
                w, b = _fit_ridge(Xtr, y_tr, alpha=500.0)
                pred_tr = Xtr @ w + b
                pred_fn = lambda arr, ww=w, bb=b: arr @ ww + bb

            thr = float(np.percentile(np.abs(pred_tr), q_pct))

            is_r = []
            for di in np.where(tr_m)[0]:
                ms = np.where(eval_m[di])[0]
                if len(ms) == 0:
                    continue
                sc = pred_fn(_norm(X_3d[di, ms, use_cols]))
                h = np.where(np.abs(sc) >= thr)[0]
                if len(h) > 0:
                    sd_ = +1 if sc[h[0]] > 0 else -1
                    rv = ex_bundle["hsim"][(tname, sd_)][0][di, ms[h[0]]] - COST_HSIM_TAKER
                    if np.isfinite(rv):
                        is_r.append(rv)
            if len(is_r) >= 8:
                is_sp[si] = float(np.mean(is_r))

            oos_r = []
            for di in np.where(te_m)[0]:
                ms = np.where(eval_m[di])[0]
                if len(ms) == 0:
                    continue
                sc = pred_fn(_norm(X_3d[di, ms, use_cols]))
                h = np.where(np.abs(sc) >= thr)[0]
                if len(h) > 0:
                    m0 = int(ms[h[0]])
                    sd_ = +1 if sc[h[0]] > 0 else -1
                    rv = ex_bundle["hsim"][(tname, sd_)][0][di, m0] - COST_HSIM_TAKER
                    if np.isfinite(rv):
                        oos_r.append(rv)
                        oos_day_cnt[di] += 1
                        oos_day_fut[di] += rv
                        oos_day_hsi[di] += ex_bundle["hsi"][(tname, sd_)][0][di, m0] - COST_CASH_TAKER
                        oos_day_etf[di] += ex_bundle["etf2800"][(tname, sd_)][0][di, m0] - COST_CASH_TAKER
                        oos_day_htim[di] += ex_bundle["htim"][(tname, sd_)][0][di, m0] - COST_HSIM_TAKER
                        rp = ex_bundle["hsim_passive"][(tname, sd_)][di, m0]
                        if np.isfinite(rp):
                            oos_pas_sum[di] += rp - COST_HSIM_MAKER
                            oos_pas_cnt[di] += 1
            oos_sp[si] = float(np.mean(oos_r)) if len(oos_r) >= 1 else 0.0

        pbo_is_cols.append(is_sp)
        pbo_oos_cols.append(oos_sp)

        # Deduplicated per-day strict fold-inside OOS summary (ZERO full-sample OOS quantile re-thresholding!)
        dh = np.where(oos_day_cnt > 0)[0]
        if len(dh) < 15:
            continue
        fa = oos_day_fut[dh] / oos_day_cnt[dh]
        hsi_r = oos_day_hsi[dh] / oos_day_cnt[dh]
        etf_r = oos_day_etf[dh] / oos_day_cnt[dh]
        htim_r = oos_day_htim[dh] / oos_day_cnt[dh]
        pas_d = np.where(oos_pas_cnt > 0)[0]
        pas_r = (oos_pas_sum[pas_d] / oos_pas_cnt[pas_d]).tolist() if len(pas_d) > 0 else []
        fut_r = fa.tolist()
        h1_v = fa[h1_mask[dh]]
        h2_v = fa[~h1_mask[dh]]
        up_v = fa[day_up[dh]]
        dn_v = fa[~day_up[dh]]

        results.append({
            "template": tname,
            "learner": learner,
            "q_pct": q_pct,
            "n_trades": len(fut_r),
            "cpcv_pos_splits": int(np.sum(np.nan_to_num(oos_sp, nan=-1.0) > 0)),
            "cpcv_mean_split_oos_3bp": round(float(np.nanmean(oos_sp)), 2),
            "fut_taker_3bp": round(float(np.mean(fa)), 2),
            "fut_maker_1bp": round(float(np.mean(pas_r)), 2) if len(pas_r) >= 10 else None,
            "maker_fill": round(len(pas_r) / len(fut_r), 3),
            "hsi_6bp": round(float(np.nanmean(hsi_r)), 2),
            "etf2800_6bp": round(float(np.nanmean(etf_r)), 2),
            "htim_3bp": round(float(np.nanmean(htim_r)), 2),
            "lt2_fut_3bp": round(float(np.mean(np.sort(fa)[:-2])), 2),
            "h1_3bp": round(float(np.mean(h1_v)), 2) if len(h1_v) >= 5 else None,
            "h2_3bp": round(float(np.mean(h2_v)), 2) if len(h2_v) >= 5 else None,
            "up_3bp": round(float(np.mean(up_v)), 2) if len(up_v) >= 5 else None,
            "dn_3bp": round(float(np.mean(dn_v)), 2) if len(dn_v) >= 5 else None,
            "dsr": deflated_sharpe_ratio(fa, n_trials=len(configs)),
        })

    pbo_all = compute_pbo_from_matrix(np.column_stack(pbo_is_cols), np.column_stack(pbo_oos_cols))
    results.sort(key=lambda r: (r["cpcv_pos_splits"], r["fut_taker_3bp"]), reverse=True)

    print(f"\n=== VM4 PROTOTYPE 3 (PATH SIGNATURES + HGBT/RIDGE) | CPCV PBO={pbo_all['pbo']:.3f} med_rank={pbo_all['med_oos_rank']:.2f} ===")
    for r in results[:12]:
        print(
            f"  {r['learner']:20s} {r['template']:14s} q={int(r['q_pct'])} | n={r['n_trades']:3d} sp={r['cpcv_pos_splits']:2d}/15 | "
            f"FUT3={r['fut_taker_3bp']:+5.1f} MK1={str(r['fut_maker_1bp']):>5s}({r['maker_fill']:.0%}) "
            f"HSI6={r['hsi_6bp']:+5.1f} H1/H2={r['h1_3bp']}/{r['h2_3bp']} DSR={r['dsr']:.2f}"
        )

    payload = {
        "vm": "VM4_PROTO3_PATH_SIGNATURE",
        "n_configs": len(configs),
        "cpcv_pbo": pbo_all,
        "elapsed_sec": round(time.time() - t0, 1),
        "top_results": results,
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nDONE VM4 in {time.time() - t0:.1f}s -> {OUT_JSON}")


if __name__ == "__main__":
    main()
