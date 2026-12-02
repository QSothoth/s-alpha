"""Colab 8-core Dual-Ensemble Miner & 3-Fold Out-of-Fold CV Comparator (HK-IDX-ENS-V3).

Physically DEV-only (<= 2026-06-15, zero SEALED data loaded on Colab).
Runs two strongly regularized ensemble architectures head-to-head on 3-fold chronological OOF CV
over the unified 7-family derivatives-trader space (hk-index-intraday-v1) x 5 discrete exit templates:

- Track A (Family-Capped Voting Ensemble):
  Exhaustively evaluates all ~76 single atoms + ~2,450 cross-family 2-factor orthogonal rules on
  training folds -> keeps <=2 dual-index robust weak rules per family -> caps each of the 7 families
  to <=1 vote per minute -> triggers when >= K independent families agree (K in {2, 3, 4}).
- Track B (Decorrelated Equal-Weight Continuous Score Ensemble):
  Uses strictly causal expanding-window z-scores across 28 factors (7 families) -> selects sign-consistent
  dual-index factors on training folds (<=2 per family) -> equal-weight signed mean score (zero free weights)
  -> triggers when composite score >= thr (thr in {0.60, 0.80, 1.00, 1.20}).

All DEV evaluation metrics are STRICTLY OUT-OF-FOLD across the 3 chronological folds (33d each).
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
import json
from pathlib import Path
from typing import Any

import numpy as np

from studies.hk_index_internals.census import PRIMARY_COST_BP, STRESS_COST_BP, _summarize_returns
from studies.hk_index_internals.deriv_panel import DEV_DERIV_START
from studies.hk_index_internals.ensemble_features import (
    EXIT_TEMPLATES,
    build_causal_continuous_zscores,
    build_v3_family_atoms,
    compute_v3_day_features,
    precompute_exit_matrices,
)
from studies.hk_index_internals.mine_combos_colab import _first_triggers
from studies.hk_index_internals.panel import DEV_END

DEFAULT_DEV_NPZ = Path("data/hk-index-intraday-v1/panels/panel_dev_only_2026.npz")
DEFAULT_DEV_META = Path("data/hk-index-intraday-v1/panels/panel_dev_only_2026_meta.json")

_CTX: dict[str, Any] = {}


def _worker_precompute_series(job: tuple[str, str | None]):
    return precompute_exit_matrices(_CTX["_pre_panel"], _CTX["_pre_idx"], job[0], atr_series=job[1])


def _load_dev_only(npz_path: Path, meta_path: Path) -> tuple[dict[str, np.ndarray], dict[str, Any]]:
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if max(meta["dates"]) > DEV_END:
        raise RuntimeError(f"Physical air-gap breach: {max(meta['dates'])} > {DEV_END}")
    with np.load(npz_path, allow_pickle=False) as z:
        return {k: z[k] for k in z.files}, meta


def _make_3_folds(n_days: int) -> list[np.ndarray]:
    b1 = n_days // 3
    b2 = (2 * n_days) // 3
    return [
        np.arange(0, b1, dtype=np.int32),
        np.arange(b1, b2, dtype=np.int32),
        np.arange(b2, n_days, dtype=np.int32),
    ]


def _enumerate_candidate_rules(specs: list[tuple[str, str]]) -> list[tuple[int, ...]]:
    """All single atoms + all cross-family 2-factor orthogonal pairs."""
    n = len(specs)
    fams = [f for _, f in specs]
    rules: list[tuple[int, ...]] = [(i,) for i in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            if fams[i] != fams[j]:
                rules.append((i, j))
    return rules


def _rule_primary_family(tup: tuple[int, ...], specs: list[tuple[str, str]]) -> str:
    # Assign cross-family pair to its first non-PRICE_MTF family (or first family)
    for i in tup:
        if specs[i][1] != "F6_PRICE_MTF":
            return specs[i][1]
    return specs[tup[0]][1]


def _select_family_rules_on_subset(
    rules: list[tuple[int, ...]],
    specs: list[tuple[str, str]],
    atoms_h: np.ndarray,
    atoms_t: np.ndarray,
    mat_h: np.ndarray,
    mat_t: np.ndarray,
    sub_folds: list[np.ndarray],
    max_per_family: int = 2,
) -> dict[str, list[tuple[int, ...]]]:
    """Select robust weak rules on training folds ONLY (must be dual-index positive & consistent across sub_folds)."""
    train_rows = np.concatenate(sub_folds)
    min_n = max(5, len(train_rows) // 14)
    max_n = int(len(train_rows) * 0.60)

    by_fam: dict[str, list[tuple[float, tuple[int, ...], set[int]]]] = {}
    for tup in rules:
        mh = atoms_h[tup[0], train_rows]
        mt = atoms_t[tup[0], train_rows]
        for ix in tup[1:]:
            mh = mh & atoms_h[ix, train_rows]
            mt = mt & atoms_t[ix, train_rows]
        rh_loc, sh = _first_triggers(mh)
        if len(rh_loc) < min_n or len(rh_loc) > max_n:
            continue
        rt_loc, st = _first_triggers(mt)
        if len(rt_loc) < min_n or len(rt_loc) > max_n:
            continue

        rh = train_rows[rh_loc]
        rt = train_rows[rt_loc]
        vh = mat_h[rh, sh] - PRIMARY_COST_BP
        vt = mat_t[rt, st] - PRIMARY_COST_BP
        okh = np.isfinite(vh)
        okt = np.isfinite(vt)
        if int(np.sum(okh)) < min_n or int(np.sum(okt)) < min_n:
            continue
        vh, rh = vh[okh], rh[okh]
        vt, rt = vt[okt], rt[okt]
        mean_h = float(np.mean(vh))
        mean_t = float(np.mean(vt))
        if mean_h <= 5.0 or mean_t <= 5.0:
            continue

        # Must be positive in EVERY sub-fold when len(sub_folds)==2, or >=2/3 folds when len==3
        pos_folds = 0
        for sf in sub_folds:
            m_sf = np.isin(rh, sf)
            m_sft = np.isin(rt, sf)
            if np.any(m_sf) and np.any(m_sft):
                if float(np.mean(vh[m_sf])) > 0.0 and float(np.mean(vt[m_sft])) > 0.0:
                    pos_folds += 1
        req_folds = 2
        if pos_folds < req_folds:
            continue

        sd_h = float(np.std(vh, ddof=1)) if len(vh) > 1 else 1e9
        sd_t = float(np.std(vt, ddof=1)) if len(vt) > 1 else 1e9
        th = mean_h / (sd_h / np.sqrt(len(vh))) if sd_h > 1e-9 else 0.0
        tt = mean_t / (sd_t / np.sqrt(len(vt))) if sd_t > 1e-9 else 0.0
        score = min(th, tt)
        fam = _rule_primary_family(tup, specs)
        by_fam.setdefault(fam, []).append((score, tup, set(rh.tolist())))

    selected: dict[str, list[tuple[int, ...]]] = {}
    for fam, items in by_fam.items():
        items.sort(key=lambda x: x[0], reverse=True)
        kept_tups: list[tuple[int, ...]] = []
        kept_sets: list[set[int]] = []
        for _sc, tup, dset in items:
            # Jaccard dedup within family
            if any(len(dset & ks) / max(len(dset | ks), 1) >= 0.55 for ks in kept_sets):
                continue
            kept_tups.append(tup)
            kept_sets.append(dset)
            if len(kept_tups) >= max_per_family:
                break
        if kept_tups:
            selected[fam] = kept_tups
    return selected


def _build_family_vote_matrix(
    selected_by_fam: dict[str, list[tuple[int, ...]]],
    atoms: np.ndarray,
    rows: np.ndarray,
) -> np.ndarray:
    """Each family casts AT MOST 1 vote per minute -> integer matrix [len(rows), max_bars]."""
    votes = np.zeros((len(rows), atoms.shape[2]), dtype=np.int16)
    for _fam, tups in selected_by_fam.items():
        fam_hit = np.zeros((len(rows), atoms.shape[2]), dtype=np.bool_)
        for tup in tups:
            m = atoms[tup[0], rows]
            for ix in tup[1:]:
                m = m & atoms[ix, rows]
            fam_hit |= m
        votes += fam_hit.astype(np.int16)
    return votes


def _eval_oof_trades(
    rows: list[int],
    slots: list[int],
    exits_hsi: tuple[np.ndarray, np.ndarray, np.ndarray],
    exits_tech: tuple[np.ndarray, np.ndarray, np.ndarray],
    exits_2800: tuple[np.ndarray, np.ndarray, np.ndarray],
    exits_3033: tuple[np.ndarray, np.ndarray, np.ndarray],
    exits_hsim: tuple[np.ndarray, np.ndarray, np.ndarray],
    folds: list[np.ndarray],
    perms: np.ndarray,
) -> dict[str, Any]:
    """Compute comprehensive OOF metrics across HSI, HSTECH, 2800, 3033, HSImain + 3 folds + B=2000 perm."""
    m_raw_h, m_mfe_h, m_mae_h = exits_hsi
    m_raw_t, m_mfe_t, m_mae_t = exits_tech
    m_raw_28, _, _ = exits_2800
    m_raw_30, _, _ = exits_3033
    m_raw_fm, _, _ = exits_hsim

    raw_h, mfe_h, mae_h, v_rows, v_slots = [], [], [], [], []
    raw_t, mfe_t, mae_t = [], [], []
    raw_28, raw_30, raw_fm = [], [], []

    for r, sl in zip(rows, slots):
        rh = float(m_raw_h[r, sl])
        if not np.isfinite(rh):
            continue
        raw_h.append(rh); mfe_h.append(float(m_mfe_h[r, sl])); mae_h.append(float(m_mae_h[r, sl]))
        v_rows.append(r); v_slots.append(sl)
        rt = float(m_raw_t[r, sl])
        if np.isfinite(rt):
            raw_t.append(rt); mfe_t.append(float(m_mfe_t[r, sl])); mae_t.append(float(m_mae_t[r, sl]))
        r28 = float(m_raw_28[r, sl])
        if np.isfinite(r28):
            raw_28.append(r28)
        r30 = float(m_raw_30[r, sl])
        if np.isfinite(r30):
            raw_30.append(r30)
        rfm = float(m_raw_fm[r, sl])
        if np.isfinite(rfm):
            raw_fm.append(rfm)

    sh = _summarize_returns(raw_h, mfe_h, mae_h)
    st = _summarize_returns(raw_t, mfe_t, mae_t)
    sh["etf2800_net_bp"] = round(float(np.mean(np.array(raw_28) - PRIMARY_COST_BP)), 2) if raw_28 else None
    st["etf3033_net_bp"] = round(float(np.mean(np.array(raw_30) - PRIMARY_COST_BP)), 2) if raw_30 else None
    sh["hsim_3bp_net_bp"] = round(float(np.mean(np.array(raw_fm) - 3.0)), 2) if raw_fm else None

    # Per-fold breakdown on HSI
    r_arr = np.array(v_rows, dtype=np.int32)
    net_h_arr = np.array(raw_h, dtype=np.float64) - PRIMARY_COST_BP
    fold_nets = []
    fold_ns = []
    for f in folds:
        mf = np.isin(r_arr, f)
        fold_ns.append(int(np.sum(mf)))
        fold_nets.append(round(float(np.mean(net_h_arr[mf])), 2) if np.any(mf) else None)
    sh["fold_ns"] = fold_ns
    sh["fold_nets"] = fold_nets
    sh["pos_folds"] = sum(1 for x in fold_nets if x is not None and x > 0.0)

    # Time-slot matched permutation p_slot (B=2000)
    n_tr = len(v_rows)
    if n_tr >= 5:
        s_arr = np.array(v_slots, dtype=np.int32)
        pr = perms[:, r_arr]
        vals = m_raw_h[pr, s_arr[None, :]] - PRIMARY_COST_BP
        vc = np.sum(np.isfinite(vals), axis=1)
        mn = np.nanmean(vals, axis=1)
        ok = vc >= max(3, n_tr // 2)
        ge = int(np.sum(np.where(ok, mn >= sh["mean_net_bp"], False)))
        sh["p_slot"] = round((1 + ge) / (len(perms) + 1), 4)
    else:
        sh["p_slot"] = 1.0

    return {"hsi": sh, "hstech": st}


def _select_continuous_factors_on_subset(
    z_h: np.ndarray,
    z_t: np.ndarray,
    f_specs: list[tuple[str, str]],
    mat_h: np.ndarray,
    mat_t: np.ndarray,
    elig_mask: np.ndarray,
    sub_folds: list[np.ndarray],
    max_per_family: int = 2,
) -> list[tuple[int, int, str, str]]:
    """Select sign-consistent continuous factors strictly on training folds (<=2 per family)."""
    train_rows = np.concatenate(sub_folds)
    by_fam: dict[str, list[tuple[float, int, int, str, str]]] = {}

    for fi, (col, fam) in enumerate(f_specs):
        best_sign = 0
        best_score = -999.0
        for sgn in (+1, -1):
            mask_h = elig_mask[train_rows] & np.isfinite(z_h[fi, train_rows]) & ((sgn * z_h[fi, train_rows]) >= 1.0)
            mask_t = elig_mask[train_rows] & np.isfinite(z_t[fi, train_rows]) & ((sgn * z_t[fi, train_rows]) >= 1.0)
            rh_loc, sh = _first_triggers(mask_h)
            rt_loc, st = _first_triggers(mask_t)
            if len(rh_loc) < 6 or len(rt_loc) < 6:
                continue
            rh, rt = train_rows[rh_loc], train_rows[rt_loc]
            vh = mat_h[rh, sh] - PRIMARY_COST_BP
            vt = mat_t[rt, st] - PRIMARY_COST_BP
            okh, okt = np.isfinite(vh), np.isfinite(vt)
            if int(np.sum(okh)) < 6 or int(np.sum(okt)) < 6:
                continue
            vh, rh = vh[okh], rh[okh]
            vt, rt = vt[okt], rt[okt]
            mh_val, mt_val = float(np.mean(vh)), float(np.mean(vt))
            if mh_val <= 3.0 or mt_val <= 3.0:
                continue
            pos_f = sum(
                1 for sf in sub_folds
                if np.any(np.isin(rh, sf)) and float(np.mean(vh[np.isin(rh, sf)])) > 0.0
                and np.any(np.isin(rt, sf)) and float(np.mean(vt[np.isin(rt, sf)])) > 0.0
            )
            if pos_f < 2:
                continue
            sc = min(mh_val, mt_val)
            if sc > best_score:
                best_score = sc
                best_sign = sgn
        if best_sign != 0:
            by_fam.setdefault(fam, []).append((best_score, fi, best_sign, col, fam))

    kept: list[tuple[int, int, str, str]] = []
    for fam, items in by_fam.items():
        items.sort(key=lambda x: x[0], reverse=True)
        for _sc, fi, sgn, col, fm in items[:max_per_family]:
            kept.append((fi, sgn, col, fm))
    return kept


def _worker_eval_pair(task: tuple[str, int]) -> dict[str, Any]:
    """Run BOTH Track A (Family Voting) and Track B (Continuous Score) OOF CV for one (exit_template, side)."""
    tname, side = task
    specs = _CTX["specs"]
    rules = _CTX["rules"]
    atoms_h = _CTX["atoms_hsi"]
    atoms_t = _CTX["atoms_tech"]
    f_specs_h = _CTX["f_specs_hsi"]
    z_h = _CTX["z_hsi"]
    z_t = _CTX["z_tech"]
    elig = _CTX["elig_mask"]
    folds = _CTX["folds"]
    perms = _CTX["perms"]

    ex_h = _CTX["ex_hsi"][(tname, side)]
    ex_t = _CTX["ex_tech"][(tname, side)]
    ex_28 = _CTX["ex_2800"][(tname, side)]
    ex_30 = _CTX["ex_3033"][(tname, side)]
    ex_fm = _CTX["ex_hsim"][(tname, side)]
    mat_h, mat_t = ex_h[0], ex_t[0]

    # --- TRACK A: Family-Capped Voting Ensemble (3-fold OOF) ---
    fold_votes: dict[int, np.ndarray] = {}
    fold_fam_counts: list[int] = []
    for fi in range(3):
        train_folds = [folds[j] for j in range(3) if j != fi]
        sel = _select_family_rules_on_subset(rules, specs, atoms_h, atoms_t, mat_h, mat_t, train_folds, max_per_family=2)
        fold_fam_counts.append(len(sel))
        fold_votes[fi] = _build_family_vote_matrix(sel, atoms_h, folds[fi])

    # Full-DEV refit for freezing (exact same criteria on all 3 folds, requiring >=2/3 folds positive)
    full_sel_a = _select_family_rules_on_subset(rules, specs, atoms_h, atoms_t, mat_h, mat_t, folds, max_per_family=2)
    full_sel_a_named = {
        fam: [[specs[ix][0] for ix in tup] for tup in tups]
        for fam, tups in full_sel_a.items()
    }

    track_a_rows: list[dict[str, Any]] = []
    for k_thr in (2, 3, 4):
        oof_rows: list[int] = []
        oof_slots: list[int] = []
        for fi in range(3):
            rloc, sloc = _first_triggers(fold_votes[fi] >= k_thr)
            for rl, sl in zip(rloc.tolist(), sloc.tolist()):
                oof_rows.append(int(folds[fi][rl]))
                oof_slots.append(int(sl))
        ev = _eval_oof_trades(oof_rows, oof_slots, ex_h, ex_t, ex_28, ex_30, ex_fm, folds, perms)
        sh, st = ev["hsi"], ev["hstech"]
        ok_freq = 15 <= sh["n_days"] <= 50
        ok_pass = bool(
            ok_freq
            and sh["mean_net_bp"] > 8.0
            and sh["mean_stress_bp"] > 0.0
            and sh["leave_top2_net_bp"] > 0.0
            and sh["pos_folds"] >= 2
            and sh["p_slot"] <= 0.05
            and st["mean_net_bp"] > 5.0
            and (sh["etf2800_net_bp"] is not None and sh["etf2800_net_bp"] > 3.0)
        )
        track_a_rows.append({
            "track": "A_FAMILY_VOTE",
            "exit_template": tname,
            "side": "LONG" if side > 0 else "SHORT",
            "threshold": k_thr,
            "oof_active_families_per_fold": fold_fam_counts,
            "full_dev_frozen_families": full_sel_a_named,
            "n_frozen_families": len(full_sel_a_named),
            "oof": ev,
            "dev_oof_pass": ok_pass,
        })

    # --- TRACK B: Decorrelated Equal-Weight Continuous Score Ensemble (3-fold OOF) ---
    fold_scores: dict[int, np.ndarray] = {}
    fold_n_factors: list[int] = []
    for fi in range(3):
        train_folds = [folds[j] for j in range(3) if j != fi]
        kept = _select_continuous_factors_on_subset(z_h, z_t, f_specs_h, mat_h, mat_t, elig, train_folds, max_per_family=2)
        fold_n_factors.append(len(kept))
        val_rows = folds[fi]
        sc_mat = np.full((len(val_rows), z_h.shape[2]), np.nan, dtype=np.float64)
        if kept:
            stack = np.array([sgn * z_h[f_ix, val_rows] for f_ix, sgn, _, _ in kept], dtype=np.float64)
            cnt = np.sum(np.isfinite(stack), axis=0)
            with np.errstate(invalid="ignore"):
                mean_sc = np.nanmean(stack, axis=0)
            sc_mat = np.where((cnt >= max(2, len(kept) // 2)) & elig[val_rows], mean_sc, np.nan)
        fold_scores[fi] = sc_mat

    full_kept_b = _select_continuous_factors_on_subset(z_h, z_t, f_specs_h, mat_h, mat_t, elig, folds, max_per_family=2)
    full_kept_b_named = [{"col": col, "family": fam, "sign": sgn} for _, sgn, col, fam in full_kept_b]

    track_b_rows: list[dict[str, Any]] = []
    for thr in (0.60, 0.80, 1.00, 1.20):
        oof_rows, oof_slots = [], []
        for fi in range(3):
            rloc, sloc = _first_triggers(np.isfinite(fold_scores[fi]) & (fold_scores[fi] >= thr))
            for rl, sl in zip(rloc.tolist(), sloc.tolist()):
                oof_rows.append(int(folds[fi][rl]))
                oof_slots.append(int(sl))
        ev = _eval_oof_trades(oof_rows, oof_slots, ex_h, ex_t, ex_28, ex_30, ex_fm, folds, perms)
        sh, st = ev["hsi"], ev["hstech"]
        ok_freq = 15 <= sh["n_days"] <= 50
        ok_pass = bool(
            ok_freq
            and sh["mean_net_bp"] > 8.0
            and sh["mean_stress_bp"] > 0.0
            and sh["leave_top2_net_bp"] > 0.0
            and sh["pos_folds"] >= 2
            and sh["p_slot"] <= 0.05
            and st["mean_net_bp"] > 5.0
            and (sh["etf2800_net_bp"] is not None and sh["etf2800_net_bp"] > 3.0)
        )
        track_b_rows.append({
            "track": "B_CONT_SCORE",
            "exit_template": tname,
            "side": "LONG" if side > 0 else "SHORT",
            "threshold": thr,
            "oof_n_factors_per_fold": fold_n_factors,
            "full_dev_frozen_factors": full_kept_b_named,
            "n_frozen_factors": len(full_kept_b_named),
            "oof": ev,
            "dev_oof_pass": ok_pass,
        })

    return {"track_a": track_a_rows, "track_b": track_b_rows}


def main() -> int:
    ap = argparse.ArgumentParser(description="Colab 8-core Dual-Ensemble Miner (HK-IDX-ENS-V3)")
    ap.add_argument("--npz", type=Path, default=DEFAULT_DEV_NPZ)
    ap.add_argument("--meta", type=Path, default=DEFAULT_DEV_META)
    ap.add_argument("--n-perm", type=int, default=2000)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--seed", type=int, default=20261206)
    ap.add_argument("--out", type=Path, default=Path("studies/hk_index_internals/reports/colab_ensemble_v3_dev.json"))
    args = ap.parse_args()

    panel, meta = _load_dev_only(args.npz, args.meta)
    dates: list[str] = meta["dates"]
    warm_idx = [i for i, d in enumerate(dates) if d < DEV_DERIV_START]
    dev_idx = [i for i, d in enumerate(dates) if DEV_DERIV_START <= d <= DEV_END]
    n_days = len(dev_idx)
    folds = _make_3_folds(n_days)

    warm_feat = compute_v3_day_features(panel, warm_idx)
    dev_feat = compute_v3_day_features(panel, dev_idx)

    specs, atoms_hsi = build_v3_family_atoms(dev_feat, "hsi")
    _, atoms_tech = build_v3_family_atoms(dev_feat, "hstech")
    rules = _enumerate_candidate_rules(specs)

    f_specs_h, z_hsi = build_causal_continuous_zscores(dev_feat, warm_feat, "hsi")
    _, z_tech = build_causal_continuous_zscores(dev_feat, warm_feat, "hstech")

    # Execution eligibility mask [n_days, max_bars]
    max_bars = atoms_hsi.shape[2]
    elig = np.zeros((n_days, max_bars), dtype=np.bool_)
    for di, d in enumerate(dev_feat):
        m = len(d["hhmm"])
        hhmm = d["hhmm"]
        eod_rel = int(d["eod_rel"][0])
        max_t = 1130 if int(hhmm[-1]) <= 1205 else 1535
        el = (hhmm >= 945) & (hhmm <= max_t)
        if eod_rel - 1 < m:
            el[max(0, eod_rel - 1) :] = False
        elig[di, :m] = el

    _PRE_CTX = {"panel": panel, "dev_idx": dev_idx}

    print(f"[V3] Precomputing 5-series x 5-exit matrices in parallel (n_days={n_days})...", flush=True)
    series_jobs = [
        ("hsi", None),
        ("hstech", None),
        ("etf2800", "hsi"),
        ("etf3033", "hstech"),
        ("hsim", "hsi"),
    ]
    if args.workers > 1:
        _CTX["_pre_panel"] = panel
        _CTX["_pre_idx"] = dev_idx
        with ProcessPoolExecutor(max_workers=min(args.workers, len(series_jobs))) as ex:
            res_ex = list(ex.map(_worker_precompute_series, series_jobs))
        ex_hsi, ex_tech, ex_2800, ex_3033, ex_hsim = res_ex
    else:
        ex_hsi = precompute_exit_matrices(panel, dev_idx, "hsi")
        ex_tech = precompute_exit_matrices(panel, dev_idx, "hstech")
        ex_2800 = precompute_exit_matrices(panel, dev_idx, "etf2800", atr_series="hsi")
        ex_3033 = precompute_exit_matrices(panel, dev_idx, "etf3033", atr_series="hstech")
        ex_hsim = precompute_exit_matrices(panel, dev_idx, "hsim", atr_series="hsi")
    print("[V3] Exit matrices ready; launching 8-core 3-fold OOF Dual-Ensemble mining...", flush=True)

    rng = np.random.default_rng(args.seed)
    perms = np.array([rng.permutation(n_days) for _ in range(args.n_perm)], dtype=np.int32)

    _CTX.update({
        "specs": specs, "rules": rules,
        "atoms_hsi": atoms_hsi, "atoms_tech": atoms_tech,
        "f_specs_hsi": f_specs_h, "z_hsi": z_hsi, "z_tech": z_tech,
        "elig_mask": elig, "folds": folds, "perms": perms,
        "ex_hsi": ex_hsi, "ex_tech": ex_tech, "ex_2800": ex_2800, "ex_3033": ex_3033, "ex_hsim": ex_hsim,
    })

    tasks = [(tpl["name"], side) for tpl in EXIT_TEMPLATES for side in (+1, -1)]
    all_a: list[dict[str, Any]] = []
    all_b: list[dict[str, Any]] = []
    workers = max(1, min(args.workers, len(tasks)))
    if workers == 1:
        for t in tasks:
            r = _worker_eval_pair(t)
            all_a.extend(r["track_a"]); all_b.extend(r["track_b"])
    else:
        with ProcessPoolExecutor(max_workers=workers) as ex:
            for r in ex.map(_worker_eval_pair, tasks):
                all_a.extend(r["track_a"]); all_b.extend(r["track_b"])

    def _sort_key(r: dict[str, Any]):
        sh = r["oof"]["hsi"]
        st = r["oof"]["hstech"]
        return (r["dev_oof_pass"], sh["pos_folds"] >= 2, min(sh["t_stat"], st["t_stat"]))

    all_a.sort(key=_sort_key, reverse=True)
    all_b.sort(key=_sort_key, reverse=True)

    payload = {
        "split": "dev_only_3fold_oof",
        "date_range": [dates[dev_idx[0]], dates[dev_idx[-1]]],
        "n_days_dev": n_days,
        "n_atoms": len(specs),
        "n_rules_enumerated_per_fold": len(rules),
        "n_continuous_factors": len(f_specs_h),
        "n_perm": args.n_perm,
        "track_a_pass_count": sum(1 for r in all_a if r["dev_oof_pass"]),
        "track_b_pass_count": sum(1 for r in all_b if r["dev_oof_pass"]),
        "track_a": all_a,
        "track_b": all_b,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    print(
        f"=== V3 DUAL-ENSEMBLE 3-FOLD OOF DEV ({payload['date_range'][0]}..{payload['date_range'][1]}, "
        f"{n_days}d, {len(rules)} rules/fold) ==="
    )
    print(f"Track A (Family-Capped Voting) pass={payload['track_a_pass_count']}/{len(all_a)}:")
    for r in all_a[:10]:
        sh, st = r["oof"]["hsi"], r["oof"]["hstech"]
        fl = "PASS" if r["dev_oof_pass"] else "    "
        print(
            f"  [{fl}] {r['side']:5s} {r['exit_template']:14s} K={r['threshold']} fams={r['oof_active_families_per_fold']} | "
            f"HSI n={sh['n_days']:2d} {sh['mean_net_bp']:+6.1f}bp lt2={sh['leave_top2_net_bp']:+5.1f} pf={sh['profit_factor']:4.2f} "
            f"folds={sh['fold_nets']} p={sh['p_slot']:.4f} 2800={str(sh['etf2800_net_bp']):>5s} hsim3={str(sh['hsim_3bp_net_bp']):>5s} | "
            f"TECH {st['mean_net_bp']:+6.1f}bp | mfe={sh.get('mean_mfe_bp',0):.0f}"
        )
    print(f"\nTrack B (Decorrelated Equal-Weight Continuous Score) pass={payload['track_b_pass_count']}/{len(all_b)}:")
    for r in all_b[:10]:
        sh, st = r["oof"]["hsi"], r["oof"]["hstech"]
        fl = "PASS" if r["dev_oof_pass"] else "    "
        print(
            f"  [{fl}] {r['side']:5s} {r['exit_template']:14s} thr={r['threshold']:.2f} nf={r['oof_n_factors_per_fold']} | "
            f"HSI n={sh['n_days']:2d} {sh['mean_net_bp']:+6.1f}bp lt2={sh['leave_top2_net_bp']:+5.1f} pf={sh['profit_factor']:4.2f} "
            f"folds={sh['fold_nets']} p={sh['p_slot']:.4f} 2800={str(sh['etf2800_net_bp']):>5s} hsim3={str(sh['hsim_3bp_net_bp']):>5s} | "
            f"TECH {st['mean_net_bp']:+6.1f}bp | mfe={sh.get('mean_mfe_bp',0):.0f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
