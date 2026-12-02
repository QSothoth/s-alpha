"""One-shot SEALED blind evaluator for frozen orthogonal Market Internals composites.

Strictly write-once (O_EXCL) and locked behind --confirm-unseal-2026-07-01.
Evaluates ONLY the frozen (atoms, side, horizon) tuples selected strictly on DEV
against the untouched SEALED period (2026-07-01 .. 2026-11-27):
- Individual composite performance on HSI, HSTECH, 2800.HK, 3033.HK
- Exact B=2000 time-slot matched permutation p_slot + family FWER across the frozen slate
- Leave-top-1-day-out robustness
- Top-30 warmup live-subscription proxy blind verification
- Combined Portfolio Ensemble (equal-risk combination of frozen composites)
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

import numpy as np

from studies.hk_index_internals.census import (
    PRIMARY_COST_BP,
    STRESS_COST_BP,
    _slot_return_matrix,
    _split_day_indices,
    _summarize_returns,
    _trade_metrics,
)
from studies.hk_index_internals.mine_colab import _precompute_day_features
from studies.hk_index_internals.mine_combos_colab import _first_triggers, build_orthogonal_atoms
from studies.hk_index_internals.panel import build_panel


def evaluate_frozen_composites_sealed(
    panel: dict[str, np.ndarray],
    meta: dict[str, Any],
    frozen_list: list[dict[str, Any]],
    n_perm: int = 2000,
    seed: int = 20261204,
    confirm_unseal: bool = False,
) -> dict[str, Any]:
    dates: list[str] = meta["dates"]
    day_indices = _split_day_indices(dates, "sealed", confirm_unseal=confirm_unseal)
    day_starts = panel["day_starts"]
    day_ends = panel["day_ends"]
    n_days = len(day_indices)

    days_feat = _precompute_day_features(panel, day_indices, use_top30=False)
    days_feat_top30 = _precompute_day_features(panel, day_indices, use_top30=True)

    specs, atoms_hsi = build_orthogonal_atoms(days_feat, "hsi")
    _, atoms_tech = build_orthogonal_atoms(days_feat, "hstech")
    _, atoms_hsi30 = build_orthogonal_atoms(days_feat_top30, "hsi")
    _, atoms_tech30 = build_orthogonal_atoms(days_feat_top30, "hstech")
    atom_idx = {name: i for i, (name, _) in enumerate(specs)}

    slot_hsi = _slot_return_matrix(panel, day_indices, "hsi")
    slot_tech = _slot_return_matrix(panel, day_indices, "hstech")

    rng = np.random.default_rng(seed)
    perms = np.array([rng.permutation(n_days) for _ in range(n_perm)], dtype=np.int32)
    max_null_t_hsi = np.full(n_perm, -np.inf, dtype=np.float64)

    def _eval_one(
        atoms_tensor: np.ndarray,
        atom_names: list[str],
        side: int,
        target: str,
        etf_target: str,
        horizon: str,
        slot_mat: np.ndarray,
        collect_fwer: bool = False,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        idxs = [atom_idx[a] for a in atom_names]
        mask = atoms_tensor[idxs[0]]
        for ix in idxs[1:]:
            mask = mask & atoms_tensor[ix]
        rows, slots = _first_triggers(mask)

        raw_bps, mfe_bps, mae_bps, etf_bps = [], [], [], []
        valid_rows, valid_slots = [], []
        trades: list[dict[str, Any]] = []
        for r_i, sl_i in zip(rows.tolist(), slots.tolist()):
            di = day_indices[r_i]
            s, e = int(day_starts[di]), int(day_ends[di])
            m = _trade_metrics(panel, s, e, sl_i, side, target)
            if horizon not in m:
                continue
            r_bp, mfe, mae = m[horizon]
            raw_bps.append(r_bp)
            mfe_bps.append(mfe)
            mae_bps.append(mae)
            valid_rows.append(r_i)
            valid_slots.append(sl_i)
            me = _trade_metrics(panel, s, e, sl_i, side, etf_target)
            etf_bp = me[horizon][0] if horizon in me else None
            if etf_bp is not None:
                etf_bps.append(etf_bp)
            trades.append({
                "date": dates[di],
                "hhmm": int(panel["hhmm"][s + sl_i]),
                "raw_bp": round(r_bp, 2),
                "net_bp": round(r_bp - PRIMARY_COST_BP, 2),
                "mfe_bp": round(mfe, 1),
                "mae_bp": round(mae, 1),
            })

        summ = _summarize_returns(raw_bps, mfe_bps, mae_bps)
        summ["etf_mean_net_bp"] = round(float(np.mean(np.array(etf_bps) - PRIMARY_COST_BP)), 2) if etf_bps else None
        n_tr = len(valid_rows)
        if n_tr >= 3:
            r_arr = np.array(valid_rows, dtype=np.int32)
            s_arr = np.array(valid_slots, dtype=np.int32)
            perm_r = perms[:, r_arr]
            vals = side * slot_mat[perm_r, s_arr[None, :]] - PRIMARY_COST_BP
            vc = np.sum(np.isfinite(vals), axis=1)
            mn = np.nanmean(vals, axis=1)
            sd = np.nanstd(vals, axis=1, ddof=1)
            ok = vc >= max(2, n_tr // 2)
            ge = int(np.sum(np.where(ok, mn >= summ["mean_net_bp"], False)))
            summ["p_slot"] = round((1 + ge) / (n_perm + 1), 4)
            if collect_fwer:
                nonlocal max_null_t_hsi
                t_v = np.where(ok & (sd > 1e-9), mn / (sd / np.sqrt(np.maximum(vc, 1))), -999.0)
                max_null_t_hsi = np.maximum(max_null_t_hsi, t_v)
        else:
            summ["p_slot"] = 1.0
        return summ, trades

    results: list[dict[str, Any]] = []
    # Portfolio daily PnL accumulation across frozen slate (all 8) and passing subset
    port_hsi_all: list[float] = []
    port_tech_all: list[float] = []
    port_hsi_all_dates: dict[str, list[float]] = {}
    port_tech_all_dates: dict[str, list[float]] = {}

    for cand in frozen_list:
        side = +1 if cand["side"] == "LONG" else -1
        h_name = cand["horizon"]
        atoms = cand["atoms"]

        sh, tr_h = _eval_one(atoms_hsi, atoms, side, "hsi", "etf2800", h_name, slot_hsi[h_name], collect_fwer=True)
        st, tr_t = _eval_one(atoms_tech, atoms, side, "hstech", "etf3033", h_name, slot_tech[h_name], collect_fwer=False)
        sh30, _ = _eval_one(atoms_hsi30, atoms, side, "hsi", "etf2800", h_name, slot_hsi[h_name], collect_fwer=False)
        st30, _ = _eval_one(atoms_tech30, atoms, side, "hstech", "etf3033", h_name, slot_tech[h_name], collect_fwer=False)

        for tr in tr_h:
            port_hsi_all.append(tr["net_bp"])
            port_hsi_all_dates.setdefault(tr["date"], []).append(tr["net_bp"])
        for tr in tr_t:
            port_tech_all.append(tr["net_bp"])
            port_tech_all_dates.setdefault(tr["date"], []).append(tr["net_bp"])

        # Pre-registered blind pass criteria on HSI (primary) and dual-index coherence
        hsi_pass = bool(
            sh["n_days"] >= 5
            and sh["mean_net_bp"] > 5.0
            and sh["profit_factor"] >= 1.3
            and sh["leave_top1_net_bp"] > 0.0
            and sh["p_slot"] <= 0.10
            and (sh["etf_mean_net_bp"] is not None and sh["etf_mean_net_bp"] > 0.0)
        )
        tech_pass = bool(
            st["n_days"] >= 5
            and st["mean_net_bp"] > 5.0
            and st["profit_factor"] >= 1.3
            and st["leave_top1_net_bp"] > 0.0
            and st["p_slot"] <= 0.10
            and (st["etf_mean_net_bp"] is not None and st["etf_mean_net_bp"] > 0.0)
        )
        dual_pass = hsi_pass and tech_pass
        results.append({
            "name": cand["name"],
            "atoms": atoms,
            "families": cand.get("families", []),
            "side": cand["side"],
            "horizon": h_name,
            "dev_hsi_net": cand.get("dev_hsi_net"),
            "dev_hstech_net": cand.get("dev_hstech_net"),
            "sealed_hsi": sh,
            "sealed_hstech": st,
            "sealed_top30_hsi_net": sh30["mean_net_bp"],
            "sealed_top30_hsi_n": sh30["n_days"],
            "sealed_top30_hstech_net": st30["mean_net_bp"],
            "sealed_top30_hstech_n": st30["n_days"],
            "hsi_pass": hsi_pass,
            "hstech_pass": tech_pass,
            "dual_pass": dual_pass,
            "verdict": "PROVISIONAL_DUAL_PASS" if dual_pass else ("PROVISIONAL_SINGLE_PASS" if (hsi_pass or tech_pass) else "BLIND_FAILED"),
            "hsi_trades": tr_h,
            "hstech_trades": tr_t,
        })

    for r in results:
        t_obs = r["sealed_hsi"]["t_stat"]
        r["sealed_hsi"]["p_fwer_slate"] = round(float((1 + np.sum(max_null_t_hsi >= t_obs)) / (n_perm + 1)), 4)

    def _port_summary(by_date: dict[str, list[float]]) -> dict[str, Any]:
        if not by_date:
            return {"active_days": 0, "total_trades": 0, "mean_day_net_bp": 0.0, "sum_net_bp": 0.0}
        day_means = np.array([float(np.mean(v)) for _, v in sorted(by_date.items())], dtype=np.float64)
        gains = float(np.sum(day_means[day_means > 0]))
        losses = float(-np.sum(day_means[day_means < 0]))
        pf = gains / losses if losses > 1e-9 else (99.0 if gains > 0 else 0.0)
        return {
            "active_days": len(day_means),
            "total_trades": sum(len(v) for v in by_date.values()),
            "win_day_rate": round(float(np.mean(day_means > 0)), 4),
            "mean_day_net_bp": round(float(np.mean(day_means)), 2),
            "sum_day_net_bp": round(float(np.sum(day_means)), 1),
            "profit_factor": round(pf, 3),
        }

    return {
        "split": "sealed_one_shot_blind",
        "date_range": [dates[day_indices[0]], dates[day_indices[-1]]],
        "n_days_sealed": n_days,
        "n_candidates": len(frozen_list),
        "n_dual_pass": sum(1 for r in results if r["dual_pass"]),
        "n_any_pass": sum(1 for r in results if (r["hsi_pass"] or r["hstech_pass"])),
        "equal_weight_slate_portfolio": {
            "hsi": _port_summary(port_hsi_all_dates),
            "hstech": _port_summary(port_tech_all_dates),
        },
        "results": results,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="One-shot write-once SEALED blind test for frozen HK index composites")
    ap.add_argument("--frozen", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--n-perm", type=int, default=2000)
    ap.add_argument("--confirm-unseal-2026-07-01", action="store_true")
    args = ap.parse_args()

    if not args.confirm_unseal_2026_07_01:
        raise SystemExit("Refusing to unseal SEALED split without --confirm-unseal-2026-07-01")
    if args.out.exists():
        raise SystemExit(f"Write-once blind output already exists (refusing overwrite): {args.out}")

    frozen_doc = json.loads(args.frozen.read_text(encoding="utf-8"))
    frozen_list = frozen_doc["candidates"] if isinstance(frozen_doc, dict) else frozen_doc
    panel, meta = build_panel()
    rep = evaluate_frozen_composites_sealed(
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
        f"=== ONE-SHOT SEALED BLIND TEST ({rep['date_range'][0]}..{rep['date_range'][1]}, "
        f"{rep['n_days_sealed']}d) | dual_pass={rep['n_dual_pass']}/{rep['n_candidates']} | any_pass={rep['n_any_pass']}/{rep['n_candidates']} ==="
    )
    for r in rep["results"]:
        sh, st = r["sealed_hsi"], r["sealed_hstech"]
        print(
            f"  [{r['verdict']:23s}] {r['name']:44s} @{r['horizon']:4s} | "
            f"HSI n={sh['n_days']:2d} {sh['mean_net_bp']:+6.1f}bp lt1={sh['leave_top1_net_bp']:+6.1f} pf={sh['profit_factor']:4.2f} p={sh['p_slot']:.4f} etf={str(sh['etf_mean_net_bp']):>6s} | "
            f"TECH n={st['n_days']:2d} {st['mean_net_bp']:+6.1f}bp pf={st['profit_factor']:4.2f} p={st['p_slot']:.4f} | "
            f"T30={r['sealed_top30_hsi_net']:+.1f}/{r['sealed_top30_hstech_net']:+.1f}"
        )
    p_all = rep["equal_weight_slate_portfolio"]
    print(f"\n  [SLATE PORTFOLIO HSI]    {p_all['hsi']}")
    print(f"  [SLATE PORTFOLIO HSTECH] {p_all['hstech']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
