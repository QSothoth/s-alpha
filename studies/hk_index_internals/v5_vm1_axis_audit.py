"""V5 VM1 (Colab 8-Core): Stage A — Complete 8-Axis Raw Signal & Execution Sensitivity Census.

Evaluates every single feature across all 8 orthogonal axes on 209 active 2026 days:
  1. Gross predictive power BEFORE cost (daily mean Spearman Rank IC, day-level t-stat, Top10%-Bot10% gross spread)
  2. Execution Sensitivity Matrix: HSImain 3bp Taker vs HSImain 1bp Passive Pullback Limit (with fill rate) vs HSI 6bp vs 2800.HK vs HTImain 3bp
  3. 15-path Combinatorial Purged CV (CPCV) PBO & Bailey-Lopez de Prado DSR per axis!
"""
from __future__ import annotations

import json
import os
import time
from concurrent.futures import ProcessPoolExecutor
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
OUT_JSON = Path("studies/hk_index_internals/reports/v5_vm1_axis_audit.json")


def _rank_1d(x: np.ndarray) -> np.ndarray:
    order = np.argsort(x, kind="mergesort")
    ranks = np.empty_like(order, dtype=np.float64)
    ranks[order] = np.arange(len(x), dtype=np.float64)
    return ranks


def _eval_axis_worker(args: tuple) -> dict[str, Any]:
    ax_name, feat_names, feat_mats, elig, h1_mask, day_up, splits, ex_bundle = args
    d_n, m_n = elig.shape
    tpls = ("E1_fast_scalp", "E2_swing_trail", "E4_hold_60m", "E5_hold_eod")

    # Reference gross 60m & EOD HSImain long raw returns for IC
    raw60 = ex_bundle["hsim"][("E4_hold_60m", +1)][0]
    raweod = ex_bundle["hsim"][("E5_hold_eod", +1)][0]

    feat_reports: list[dict[str, Any]] = []
    # Collect per-candidate IS & OOS scores across 15 CPCV splits for axis-level PBO
    cand_is_rows: list[np.ndarray] = []
    cand_oos_rows: list[np.ndarray] = []

    rng = np.random.default_rng(20265100 + sum(ord(c) for c in ax_name))

    for fname in feat_names:
        mat = feat_mats[fname]  # [D, M]
        # 1. Gross Rank IC across all eligible bars (computed per-day to avoid cross-day correlation bias!)
        ic60_days = []
        iceod_days = []
        for di in range(d_n):
            el = elig[di] & np.isfinite(mat[di]) & np.isfinite(raw60[di])
            if int(el.sum()) >= 30:
                xv = mat[di, el]
                if float(np.std(xv)) > 1e-9:
                    rx = _rank_1d(xv)
                    ry = _rank_1d(raw60[di, el])
                    ic60_days.append(float(np.corrcoef(rx, ry)[0, 1]))
            el2 = elig[di] & np.isfinite(mat[di]) & np.isfinite(raweod[di])
            if int(el2.sum()) >= 30:
                xv2 = mat[di, el2]
                if float(np.std(xv2)) > 1e-9:
                    rx2 = _rank_1d(xv2)
                    ry2 = _rank_1d(raweod[di, el2])
                    iceod_days.append(float(np.corrcoef(rx2, ry2)[0, 1]))

        # Strictly in-fold CPCV 15-split quantile calibration (ZERO full-sample quantile leakage!)
        vals_all = mat[elig & np.isfinite(mat)]
        if len(vals_all) < 500 or float(np.std(vals_all)) < 1e-9:
            continue

        # Precompute strictly fold-inside q20/q80 thresholds per CPCV split
        split_thrs: list[tuple[float, float]] = []
        for tr_m, _ in splits:
            tv = mat[tr_m][elig[tr_m] & np.isfinite(mat[tr_m])]
            if len(tv) >= 100:
                t20, t80 = np.percentile(tv, [20, 80])
                split_thrs.append((float(t20), float(t80)))
            else:
                split_thrs.append((np.nan, np.nan))

        # Test Top-20% (tail="hi") & Bot-20% (tail="lo") x BOTH sides x 4 exits
        best_cfg = None
        best_score = -1e9
        for tail_name in ("hi", "lo"):
            # Precompute strictly fold-inside OOS first-hit (di, m_hit) across splits
            split_tr_hits: list[tuple[np.ndarray, np.ndarray]] = []
            split_te_hits: list[tuple[np.ndarray, np.ndarray]] = []
            for si_s, (tr_m, te_m) in enumerate(splits):
                t20, t80 = split_thrs[si_s]
                thr = t80 if tail_name == "hi" else t20
                if not np.isfinite(thr):
                    split_tr_hits.append((np.array([], dtype=np.int64), np.array([], dtype=np.int64)))
                    split_te_hits.append((np.array([], dtype=np.int64), np.array([], dtype=np.int64)))
                    continue
                trig_s = elig & np.isfinite(mat) & ((mat >= thr) if tail_name == "hi" else (mat <= thr))
                tr_d = np.where(tr_m & trig_s.any(axis=1))[0]
                te_d = np.where(te_m & trig_s.any(axis=1))[0]
                tr_mh = np.argmax(trig_s[tr_d], axis=1) if len(tr_d) > 0 else np.array([], dtype=np.int64)
                te_mh = np.argmax(trig_s[te_d], axis=1) if len(te_d) > 0 else np.array([], dtype=np.int64)
                split_tr_hits.append((tr_d, tr_mh))
                split_te_hits.append((te_d, te_mh))

            for tname in tpls:
                for side in (+1, -1):
                    raw_fut_mat = ex_bundle["hsim"][(tname, side)][0]
                    is_vec = np.full(len(splits), np.nan)
                    oos_vec = np.full(len(splits), np.nan)
                    # Collect deduplicated per-day strict OOS trade returns (each day averaged across its 5 OOS splits)
                    oos_day_cnt = np.zeros(d_n, dtype=np.int32)
                    oos_day_raw_sum = np.zeros(d_n, dtype=np.float64)
                    oos_day_m_first = np.full(d_n, -1, dtype=np.int32)

                    for si_s in range(len(splits)):
                        tr_d, tr_mh = split_tr_hits[si_s]
                        te_d, te_mh = split_te_hits[si_s]
                        if len(tr_d) >= 10:
                            rv_tr = raw_fut_mat[tr_d, tr_mh]
                            ok_tr = np.isfinite(rv_tr)
                            if int(ok_tr.sum()) >= 10:
                                # Write IS strictly from train count ONLY (zero OOS-availability leakage!)
                                is_vec[si_s] = float(np.mean(rv_tr[ok_tr] - COST_HSIM_TAKER))
                                if len(te_d) > 0:
                                    rv_te = raw_fut_mat[te_d, te_mh]
                                    ok_te = np.isfinite(rv_te)
                                    if np.any(ok_te):
                                        oos_vec[si_s] = float(np.mean(rv_te[ok_te] - COST_HSIM_TAKER))
                                    else:
                                        oos_vec[si_s] = 0.0
                                else:
                                    oos_vec[si_s] = 0.0
                        if len(te_d) > 0:
                            rv_te = raw_fut_mat[te_d, te_mh]
                            ok_te = np.isfinite(rv_te)
                            for d_i, m_i, r_v in zip(te_d[ok_te].tolist(), te_mh[ok_te].tolist(), rv_te[ok_te].tolist()):
                                oos_day_cnt[d_i] += 1
                                oos_day_raw_sum[d_i] += r_v
                                if oos_day_m_first[d_i] < 0:
                                    oos_day_m_first[d_i] = m_i

                    dh = np.where(oos_day_cnt > 0)[0]
                    if len(dh) < 20 or int(np.sum(np.isfinite(is_vec))) < 8:
                        continue
                    cand_is_rows.append(is_vec)
                    cand_oos_rows.append(oos_vec)

                    raw_fut = oos_day_raw_sum[dh] / oos_day_cnt[dh]
                    net_fut = raw_fut - COST_HSIM_TAKER
                    mh = oos_day_m_first[dh]
                    mean_fut = float(np.mean(net_fut))
                    sc = mean_fut * np.sqrt(len(net_fut))
                    if sc > best_score:
                        best_score = sc
                        best_cfg = (tail_name, tname, side, dh, mh, net_fut, raw_fut)

        if best_cfg is None:
            continue
        tail_name, tname, side, dh, mh, net_fut, raw_fut = best_cfg
        r_hsi = ex_bundle["hsi"][(tname, side)][0][dh, mh] - COST_CASH_TAKER
        r_2800 = ex_bundle["etf2800"][(tname, side)][0][dh, mh] - COST_CASH_TAKER
        r_htim = ex_bundle["htim"][(tname, side)][0][dh, mh] - COST_HSIM_TAKER
        r_pas_raw = ex_bundle["hsim_passive"][(tname, side)][dh, mh]
        ok_p = np.isfinite(r_pas_raw)
        fill_rate = float(np.mean(ok_p))
        net_pas = r_pas_raw[ok_p] - COST_HSIM_MAKER

        # H1 vs H2, Up vs Dn, LT2, p_slot (B=1000)
        h1_v = net_fut[h1_mask[dh]]
        h2_v = net_fut[~h1_mask[dh]]
        up_v = net_fut[day_up[dh]]
        dn_v = net_fut[~day_up[dh]]
        lt2 = float(np.mean(np.sort(net_fut)[:-2])) if len(net_fut) > 2 else float(np.mean(net_fut))
        mfe_fut = float(np.nanmean(ex_bundle["hsim"][(tname, side)][1][dh, mh]))

        # Fast slot permutation p-value on HSImain 3bp
        full_fut = ex_bundle["hsim"][(tname, side)][0]
        obs_m = float(np.mean(net_fut))
        ge = 0
        for _ in range(1000):
            pd = rng.choice(d_n, size=len(dh), replace=False)
            pv = full_fut[pd, mh] - COST_HSIM_TAKER
            okpv = np.isfinite(pv)
            if np.any(okpv) and float(np.mean(pv[okpv])) >= obs_m:
                ge += 1
        p_slot = round((ge + 1) / 1001.0, 4)

        ic60_m = float(np.mean(ic60_days)) if ic60_days else 0.0
        ic60_t = ic60_m / (float(np.std(ic60_days, ddof=1)) / np.sqrt(len(ic60_days)) + 1e-9) if len(ic60_days) > 5 else 0.0
        iceod_m = float(np.mean(iceod_days)) if iceod_days else 0.0
        iceod_t = iceod_m / (float(np.std(iceod_days, ddof=1)) / np.sqrt(len(iceod_days)) + 1e-9) if len(iceod_days) > 5 else 0.0

        feat_reports.append({
            "axis": ax_name,
            "feature": fname,
            "ic60_mean": round(ic60_m, 4),
            "ic60_t": round(ic60_t, 2),
            "iceod_mean": round(iceod_m, 4),
            "iceod_t": round(iceod_t, 2),
            "best_tail": tail_name,
            "best_side": "LONG" if side == 1 else "SHORT",
            "best_template": tname,
            "n_trades": int(len(net_fut)),
            "gross_fut_bp": round(float(np.mean(raw_fut)), 2),
            "fut_taker_3bp": round(float(np.mean(net_fut)), 2),
            "fut_maker_1bp": round(float(np.mean(net_pas)), 2) if len(net_pas) >= 10 else None,
            "maker_fill_rate": round(fill_rate, 3),
            "hsi_taker_6bp": round(float(np.nanmean(r_hsi)), 2),
            "etf2800_6bp": round(float(np.nanmean(r_2800)), 2),
            "htim_3bp": round(float(np.nanmean(r_htim)), 2),
            "mfe_bp": round(mfe_fut, 1),
            "lt2_fut_3bp": round(lt2, 2),
            "h1_fut_3bp": round(float(np.mean(h1_v)), 2) if len(h1_v) >= 5 else None,
            "h2_fut_3bp": round(float(np.mean(h2_v)), 2) if len(h2_v) >= 5 else None,
            "up_fut_3bp": round(float(np.mean(up_v)), 2) if len(up_v) >= 5 else None,
            "dn_fut_3bp": round(float(np.mean(dn_v)), 2) if len(dn_v) >= 5 else None,
            "p_slot": p_slot,
            "dsr_axis_trials": deflated_sharpe_ratio(net_fut, n_trials=max(1, len(feat_names) * 16)),
        })

    pbo_stats = {"pbo": 1.0, "med_oos_rank": 0.5, "mean_oos_top1": 0.0}
    if len(cand_is_rows) >= 2:
        is_m = np.column_stack(cand_is_rows)
        oos_m = np.column_stack(cand_oos_rows)
        pbo_stats = compute_pbo_from_matrix(is_m, oos_m)

    feat_reports.sort(key=lambda r: (r["fut_taker_3bp"] if r["h1_fut_3bp"] and r["h2_fut_3bp"] and r["h1_fut_3bp"] > 0 and r["h2_fut_3bp"] > 0 else -999.0, r["fut_taker_3bp"]), reverse=True)
    return {
        "axis": ax_name,
        "n_features": len(feat_reports),
        "n_axis_trials": len(cand_is_rows),
        "cpcv_pbo": pbo_stats,
        "top_features": feat_reports[:8],
        "all_features": feat_reports,
    }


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

    print(f"[VM1] {d_n} active days ({use_dates[0]}..{use_dates[-1]}) | H1={int(h1_mask.sum())} H2={int((~h1_mask).sum())}")
    ex_bundle = build_v5_execution_bundle(NPZ_PATH, use_idx)
    print(f"[VM1] Execution bundle (Taker + Passive Limit) built in {time.time() - t0:.1f}s")

    splits = make_cpcv_splits(d_n, n_blocks=6, k_test=2, embargo=3)

    # Slice feature matrices per axis
    jobs = []
    for ax_name, fnames in V5_AXES.items():
        present = [f for f in fnames if f in panel]
        fmats = {}
        for fn in present:
            m2 = np.full((d_n, max_m), np.nan, dtype=np.float64)
            arr = panel[fn]
            for r, di in enumerate(use_idx):
                s, e = int(ds[di]), int(de[di])
                m2[r, : e - s] = arr[s:e]
            fmats[fn] = m2
        jobs.append((ax_name, present, fmats, elig, h1_mask, day_up, splits, ex_bundle))

    with ProcessPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as pool:
        axis_results = list(pool.map(_eval_axis_worker, jobs))

    print("\n=== VM1 8-AXIS LEADERBOARD (CPCV PBO + TOP H1&H2 POSITIVE FEATURES) ===")
    for ar in axis_results:
        pbo = ar["cpcv_pbo"]
        print(f"\n[{ar['axis']}] n_feat={ar['n_features']} trials={ar['n_axis_trials']} | CPCV PBO={pbo['pbo']:.3f} med_oos_rank={pbo['med_oos_rank']:.2f} top1_oos={pbo['mean_oos_top1']:+.2f}bp")
        for f in ar["top_features"][:4]:
            print(
                f"  {f['feature']:24s} {f['best_tail']:2s}->{f['best_side']:5s} {f['best_template']:14s} | "
                f"n={f['n_trades']:3d} IC60={f['ic60_mean']:+.3f}(t={f['ic60_t']:+4.1f}) | "
                f"FUT3={f['fut_taker_3bp']:+5.1f} MAKER1={str(f['fut_maker_1bp']):>5s}(fill={f['maker_fill_rate']:.0%}) "
                f"HSI6={f['hsi_taker_6bp']:+5.1f} | H1/H2={f['h1_fut_3bp']}/{f['h2_fut_3bp']} p={f['p_slot']:.3f} DSR={f['dsr_axis_trials']:.2f}"
            )

    payload = {
        "vm": "VM1_8AXIS_AUDIT",
        "window": f"{use_dates[0]}..{use_dates[-1]}",
        "n_days": d_n,
        "n_cpcv_splits": len(splits),
        "elapsed_sec": round(time.time() - t0, 1),
        "axes": axis_results,
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nDONE VM1 in {time.time() - t0:.1f}s -> {OUT_JSON}")


if __name__ == "__main__":
    main()
