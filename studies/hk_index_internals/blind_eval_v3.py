"""One-shot write-once SEALED blind evaluator for frozen V3 Family-Capped Voting Ensembles.

Locked behind --confirm-unseal-2026-07-01 and O_EXCL write-once output guard.
Evaluates frozen Track A ensembles on the untouched SEALED period (2026-07-02 .. 2026-11-27, 105d)
across HSI (6bp / 12bp), HSTECH (6bp), 2800.HK ETF (6bp), 3033.HK ETF (6bp), and HSImain Futures (3bp).
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

import numpy as np

from studies.hk_index_internals.census import PRIMARY_COST_BP, STRESS_COST_BP, _summarize_returns
from studies.hk_index_internals.ensemble_features import (
    EXIT_TEMPLATES,
    build_v3_family_atoms,
    compute_v3_day_features,
    precompute_exit_matrices,
)
from studies.hk_index_internals.mine_combos_colab import _first_triggers
from studies.hk_index_internals.panel import SEALED_START

FULL_PANEL_NPZ = Path("data/hk-index-intraday-v1/panels/panel_full_2026.npz")
FULL_PANEL_META = Path("data/hk-index-intraday-v1/panels/panel_full_2026_meta.json")


def evaluate_frozen_v3_sealed(
    panel: dict[str, np.ndarray],
    meta: dict[str, Any],
    frozen_list: list[dict[str, Any]],
    n_perm: int = 2000,
    seed: int = 20261207,
    confirm_unseal: bool = False,
) -> dict[str, Any]:
    if not confirm_unseal:
        raise RuntimeError("SEALED split (>= 2026-07-01) is locked; pass --confirm-unseal-2026-07-01.")
    dates: list[str] = meta["dates"]
    sealed_idx = [i for i, d in enumerate(dates) if d >= SEALED_START]
    n_days = len(sealed_idx)

    sealed_feat = compute_v3_day_features(panel, sealed_idx)
    specs, atoms_hsi = build_v3_family_atoms(sealed_feat, "hsi")
    atom_map = {name: i for i, (name, _) in enumerate(specs)}

    need_tpl_names = {c["exit_template"] for c in frozen_list}
    need_tpls = tuple(t for t in EXIT_TEMPLATES if t["name"] in need_tpl_names)
    need_sides = tuple(sorted({+1 if c["side"] == "LONG" else -1 for c in frozen_list}))

    ex_hsi = precompute_exit_matrices(panel, sealed_idx, "hsi", templates=need_tpls, sides=need_sides)
    ex_tech = precompute_exit_matrices(panel, sealed_idx, "hstech", templates=need_tpls, sides=need_sides)
    ex_2800 = precompute_exit_matrices(panel, sealed_idx, "etf2800", atr_series="hsi", templates=need_tpls, sides=need_sides)
    ex_3033 = precompute_exit_matrices(panel, sealed_idx, "etf3033", atr_series="hstech", templates=need_tpls, sides=need_sides)
    ex_hsim = precompute_exit_matrices(panel, sealed_idx, "hsim", atr_series="hsi", templates=need_tpls, sides=need_sides)
    ex_htim = precompute_exit_matrices(panel, sealed_idx, "htim", atr_series="hstech", templates=need_tpls, sides=need_sides)

    rng = np.random.default_rng(seed)
    perms = np.array([rng.permutation(n_days) for _ in range(n_perm)], dtype=np.int32)
    max_null_t = np.full(n_perm, -np.inf, dtype=np.float64)

    results: list[dict[str, Any]] = []
    for cand in frozen_list:
        side = +1 if cand["side"] == "LONG" else -1
        tname = cand["exit_template"]
        k_thr = int(cand["threshold"])
        fam_rules: dict[str, list[list[str]]] = cand["frozen_families"]

        # Build family-capped vote matrix [n_days, max_bars]
        votes = np.zeros((n_days, atoms_hsi.shape[2]), dtype=np.int16)
        for _fam, rlist in fam_rules.items():
            fhit = np.zeros((n_days, atoms_hsi.shape[2]), dtype=np.bool_)
            for atom_names in rlist:
                m = atoms_hsi[atom_map[atom_names[0]]]
                for an in atom_names[1:]:
                    m = m & atoms_hsi[atom_map[an]]
                fhit |= m
            votes += fhit.astype(np.int16)

        rows, slots = _first_triggers(votes >= k_thr)
        m_raw_h, m_mfe_h, m_mae_h = ex_hsi[(tname, side)]
        m_raw_t, m_mfe_t, m_mae_t = ex_tech[(tname, side)]
        m_raw_28, _, _ = ex_2800[(tname, side)]
        m_raw_30, _, _ = ex_3033[(tname, side)]
        m_raw_fm, _, _ = ex_hsim[(tname, side)]
        m_raw_tm, _, _ = ex_htim[(tname, side)]

        raw_h, mfe_h, mae_h, v_rows, v_slots = [], [], [], [], []
        raw_t, mfe_t, mae_t = [], [], []
        raw_28, raw_30, raw_fm, raw_tm = [], [], [], []
        trades: list[dict[str, Any]] = []

        for r, sl in zip(rows.tolist(), slots.tolist()):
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
            rtm = float(m_raw_tm[r, sl])
            if np.isfinite(rtm):
                raw_tm.append(rtm)
            trades.append({
                "date": dates[sealed_idx[r]],
                "hhmm": int(sealed_feat[r]["hhmm"][sl]),
                "votes": int(votes[r, sl]),
                "hsi_raw_bp": round(rh, 2),
                "hsi_net_6bp": round(rh - PRIMARY_COST_BP, 2),
                "hsi_mfe_bp": round(float(m_mfe_h[r, sl]), 1),
                "hsi_mae_bp": round(float(m_mae_h[r, sl]), 1),
                "hstech_net_6bp": round(rt - PRIMARY_COST_BP, 2) if np.isfinite(rt) else None,
            })

        sh = _summarize_returns(raw_h, mfe_h, mae_h)
        st = _summarize_returns(raw_t, mfe_t, mae_t)
        sh["etf2800_net_6bp"] = round(float(np.mean(np.array(raw_28) - PRIMARY_COST_BP)), 2) if raw_28 else None
        st["etf3033_net_6bp"] = round(float(np.mean(np.array(raw_30) - PRIMARY_COST_BP)), 2) if raw_30 else None
        sh["hsim_net_3bp"] = round(float(np.mean(np.array(raw_fm) - 3.0)), 2) if raw_fm else None
        st["htim_net_3bp"] = round(float(np.mean(np.array(raw_tm) - 3.0)), 2) if raw_tm else None

        n_tr = len(v_rows)
        if n_tr >= 3:
            r_arr = np.array(v_rows, dtype=np.int32)
            s_arr = np.array(v_slots, dtype=np.int32)
            pr = perms[:, r_arr]
            vals = m_raw_h[pr, s_arr[None, :]] - PRIMARY_COST_BP
            vc = np.sum(np.isfinite(vals), axis=1)
            mn = np.nanmean(vals, axis=1)
            sd = np.nanstd(vals, axis=1, ddof=1)
            ok = vc >= max(2, n_tr // 2)
            ge = int(np.sum(np.where(ok, mn >= sh["mean_net_bp"], False)))
            sh["p_slot"] = round((1 + ge) / (n_perm + 1), 4)
            t_null = np.where(ok & (sd > 1e-9), mn / (sd / np.sqrt(np.maximum(vc, 1))), -999.0)
            max_null_t = np.maximum(max_null_t, t_null)
        else:
            sh["p_slot"] = 1.0

        passed = bool(
            sh["n_days"] >= 8
            and sh["mean_net_bp"] > 5.0
            and sh["profit_factor"] >= 1.30
            and sh["leave_top1_net_bp"] > 0.0
            and sh["p_slot"] <= 0.10
            and (sh["etf2800_net_6bp"] is not None and sh["etf2800_net_6bp"] > 0.0)
            and st["mean_net_bp"] > 0.0
        )
        results.append({
            "name": cand["name"],
            "tier": cand.get("tier", "primary"),
            "side": cand["side"],
            "exit_template": tname,
            "threshold": k_thr,
            "dev_oof_hsi_net_bp": cand.get("dev_oof_hsi_net_bp"),
            "sealed_hsi": sh,
            "sealed_hstech": st,
            "sealed_pass": passed,
            "verdict": "PROVISIONAL_PASS" if passed else "BLIND_FAILED",
            "trades": trades,
        })

    for r in results:
        t_obs = r["sealed_hsi"]["t_stat"]
        r["sealed_hsi"]["p_fwer_slate"] = round(float((1 + np.sum(max_null_t >= t_obs)) / (n_perm + 1)), 4)

    return {
        "split": "sealed_one_shot_blind_v3",
        "date_range": [dates[sealed_idx[0]], dates[sealed_idx[-1]]],
        "n_days_sealed": n_days,
        "n_candidates": len(results),
        "n_passed": sum(1 for r in results if r["sealed_pass"]),
        "results": results,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="One-shot write-once SEALED blind test for V3 ensembles")
    ap.add_argument("--frozen", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--n-perm", type=int, default=2000)
    ap.add_argument("--confirm-unseal-2026-07-01", action="store_true")
    args = ap.parse_args()

    if not args.confirm_unseal_2026_07_01:
        raise SystemExit("Refusing to unseal without --confirm-unseal-2026-07-01")
    if args.out.exists():
        raise SystemExit(f"Write-once blind output already exists: {args.out}")

    meta = json.loads(FULL_PANEL_META.read_text(encoding="utf-8"))
    with np.load(FULL_PANEL_NPZ, allow_pickle=False) as z:
        panel = {k: z[k] for k in z.files}
    frozen_doc = json.loads(args.frozen.read_text(encoding="utf-8"))
    frozen_list = frozen_doc["candidates"]

    rep = evaluate_frozen_v3_sealed(
        panel, meta, frozen_list, n_perm=args.n_perm, confirm_unseal=True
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

    print(
        f"=== V3 ONE-SHOT SEALED BLIND TEST ({rep['date_range'][0]}..{rep['date_range'][1]}, "
        f"{rep['n_days_sealed']}d) | passed={rep['n_passed']}/{rep['n_candidates']} ==="
    )
    for r in rep["results"]:
        sh, st = r["sealed_hsi"], r["sealed_hstech"]
        print(
            f"  [{r['verdict']:16s}] {r['name']:28s} | "
            f"HSI n={sh['n_days']:2d} net={sh['mean_net_bp']:+6.1f}bp stress12={sh['mean_stress_bp']:+6.1f} "
            f"lt1={sh['leave_top1_net_bp']:+6.1f} pf={sh['profit_factor']:4.2f} p={sh['p_slot']:.4f} fwer={sh['p_fwer_slate']:.3f} "
            f"2800={str(sh['etf2800_net_6bp']):>5s} hsim3={str(sh['hsim_net_3bp']):>5s} mfe={sh.get('mean_mfe_bp',0):.0f} | "
            f"TECH n={st['n_days']:2d} {st['mean_net_bp']:+6.1f}bp 3033={str(st['etf3033_net_6bp']):>5s}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
