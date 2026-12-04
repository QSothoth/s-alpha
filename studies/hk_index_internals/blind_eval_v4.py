"""One-shot write-once SEALED blind evaluator for V4 Pure-Local Deep Institutional Signals.

Locked behind --confirm-unseal-2026-07-01 and O_EXCL write-once output guard.
Evaluates strictly frozen pure-local HK institutional strategies on the untouched SEALED period
(2026-07-02 .. 2026-11-27, 105d) across:
  HSI (6bp primary / 12bp stress), HSImain Futures (3bp), 2800.HK ETF (6bp),
  HSTECH (6bp), HTImain Futures (3bp), 3033.HK ETF (6bp),
plus B=2,000 slot-permutation p_slot, slate-level Westfall-Young p_fwer_slate,
and combined Long+Short equal-weight slate portfolio diagnostics.
"""
from __future__ import annotations

import argparse
import json
import os
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np

from studies.hk_index_internals.census import PRIMARY_COST_BP, STRESS_COST_BP, _summarize_returns
from studies.hk_index_internals.deep_census_v4_colab import build_deep_conditions_matrix
from studies.hk_index_internals.ensemble_features import EXIT_TEMPLATES, precompute_exit_matrices
from studies.hk_index_internals.panel import SEALED_START

FULL_V4_NPZ = Path("data/hk-index-intraday-v1/panels/panel_v4_deep_full.npz")
FULL_V4_META = Path("data/hk-index-intraday-v1/panels/panel_v4_deep_full_meta.json")


def _precomp_worker(args: tuple) -> tuple[str, dict[tuple[str, int], tuple[np.ndarray, np.ndarray, np.ndarray]]]:
    npz_str, sealed_idx, exec_s, atr_s, need_tpl_names, need_sides = args
    with np.load(npz_str, allow_pickle=False) as z:
        panel = {k: z[k] for k in z.files}
    tpls = tuple(t for t in EXIT_TEMPLATES if t["name"] in need_tpl_names)
    return exec_s, precompute_exit_matrices(
        panel, sealed_idx, exec_series=exec_s, atr_series=atr_s, templates=tpls, sides=need_sides
    )


def evaluate_frozen_v4_sealed(
    npz_path: Path,
    meta_path: Path,
    frozen_list: list[dict[str, Any]],
    n_perm: int = 2000,
    seed: int = 20261209,
    confirm_unseal: bool = False,
) -> dict[str, Any]:
    if not confirm_unseal:
        raise RuntimeError("SEALED split (>= 2026-07-01) is locked; pass --confirm-unseal-2026-07-01.")

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    dates: list[str] = meta["dates"]
    sealed_idx = [i for i, d in enumerate(dates) if d >= SEALED_START]
    sealed_dates = [dates[i] for i in sealed_idx]
    n_days = len(sealed_idx)

    with np.load(npz_path, allow_pickle=False) as z:
        panel = {k: z[k] for k in z.files}

    ds, de = panel["day_starts"], panel["day_ends"]
    days = [
        {k: v[int(ds[i]):int(de[i])] for k, v in panel.items() if k not in ("day_starts", "day_ends")}
        for i in sealed_idx
    ]
    max_m = max(len(d["hhmm"]) for d in days)
    elig = np.zeros((n_days, max_m), dtype=np.bool_)
    day_up = np.zeros(n_days, dtype=np.bool_)
    for di, day in enumerate(days):
        hh = day["hhmm"]
        m = len(hh)
        is_half = int(hh[-1]) <= 1205
        elig[di, :m] = (hh >= 945) & (hh <= (1130 if is_half else 1535))
        day_up[di] = bool(day["hsi_close"][-1] > day["hsi_open"][0])

    specs, cmat = build_deep_conditions_matrix(days, elig)
    cid_to_idx = {s.cid: i for i, s in enumerate(specs)}

    need_tpl_names = tuple(sorted({c["exit_template"] for c in frozen_list}))
    need_sides = tuple(sorted({+1 if c["side"] == "LONG" else -1 for c in frozen_list}))

    s_jobs = [
        (str(npz_path), sealed_idx, "hsi", "hsi", need_tpl_names, need_sides),
        (str(npz_path), sealed_idx, "hsim", "hsi", need_tpl_names, need_sides),
        (str(npz_path), sealed_idx, "etf2800", "hsi", need_tpl_names, need_sides),
        (str(npz_path), sealed_idx, "hstech", "hstech", need_tpl_names, need_sides),
        (str(npz_path), sealed_idx, "htim", "hstech", need_tpl_names, need_sides),
        (str(npz_path), sealed_idx, "etf3033", "hstech", need_tpl_names, need_sides),
    ]
    exits: dict[str, dict[tuple[str, int], tuple[np.ndarray, np.ndarray, np.ndarray]]] = {}
    with ProcessPoolExecutor(max_workers=min(4, os.cpu_count() or 2)) as pool:
        for s_name, res in pool.map(_precomp_worker, s_jobs):
            exits[s_name] = res

    rng = np.random.default_rng(seed)
    perms = np.array([rng.permutation(n_days) for _ in range(n_perm)], dtype=np.int32)
    max_null_t = np.full(n_perm, -np.inf, dtype=np.float64)

    results: list[dict[str, Any]] = []
    slate_day_pnl = np.zeros(n_days, dtype=np.float64)
    slate_day_cnt = np.zeros(n_days, dtype=np.int32)
    slate_fut_pnl = np.zeros(n_days, dtype=np.float64)
    slate_fut_cnt = np.zeros(n_days, dtype=np.int32)

    for cand in frozen_list:
        side = +1 if cand["side"] == "LONG" else -1
        tname = cand["exit_template"]
        cids: list[str] = cand["conditions"]

        fire = cmat[cid_to_idx[cids[0]]].copy()
        for cid in cids[1:]:
            fire &= cmat[cid_to_idx[cid]]

        has = fire.any(axis=1)
        rows = np.where(has)[0]
        slots = np.argmax(fire[rows], axis=1)

        m_raw_h, m_mfe_h, m_mae_h = exits["hsi"][(tname, side)]
        m_raw_t, m_mfe_t, m_mae_t = exits["hstech"][(tname, side)]
        m_raw_28, _, _ = exits["etf2800"][(tname, side)]
        m_raw_30, _, _ = exits["etf3033"][(tname, side)]
        m_raw_fm, _, _ = exits["hsim"][(tname, side)]
        m_raw_tm, _, _ = exits["htim"][(tname, side)]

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
            slate_day_pnl[r] += rh - PRIMARY_COST_BP
            slate_day_cnt[r] += 1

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
                slate_fut_pnl[r] += rfm - 3.0
                slate_fut_cnt[r] += 1
            rtm = float(m_raw_tm[r, sl])
            if np.isfinite(rtm):
                raw_tm.append(rtm)

            trades.append({
                "date": sealed_dates[r],
                "hhmm": int(days[r]["hhmm"][sl]),
                "day_up": bool(day_up[r]),
                "hsi_raw_bp": round(rh, 2),
                "hsi_net_6bp": round(rh - PRIMARY_COST_BP, 2),
                "hsim_net_3bp": round(rfm - 3.0, 2) if np.isfinite(rfm) else None,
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

        # Up-Day vs Down-Day sealed breakdown
        if v_rows:
            vr = np.array(v_rows, dtype=np.int32)
            rn = np.array(raw_h, dtype=np.float64) - PRIMARY_COST_BP
            um = day_up[vr]
            sh["up_n"] = int(np.sum(um))
            sh["dn_n"] = int(np.sum(~um))
            sh["up_mean_6bp"] = round(float(np.mean(rn[um])), 2) if np.any(um) else None
            sh["dn_mean_6bp"] = round(float(np.mean(rn[~um])), 2) if np.any(~um) else None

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
            "side": cand["side"],
            "exit_template": tname,
            "conditions": cids,
            "desc": cand.get("desc", ""),
            "dev_hsi_6bp": cand.get("dev_hsi_6bp"),
            "dev_n": cand.get("dev_n"),
            "sealed_hsi": sh,
            "sealed_hstech": st,
            "sealed_pass": passed,
            "verdict": "PROVISIONAL_PASS" if passed else "BLIND_FAILED",
            "trades": trades,
        })

    for r in results:
        t_obs = r["sealed_hsi"]["t_stat"]
        r["sealed_hsi"]["p_fwer_slate"] = round(float((1 + np.sum(max_null_t >= t_obs)) / (n_perm + 1)), 4)

    # Combined equal-weight Long+Short slate portfolio summary
    act_h = slate_day_cnt > 0
    act_f = slate_fut_cnt > 0
    day_eq_h = slate_day_pnl[act_h] / slate_day_cnt[act_h] if np.any(act_h) else np.array([])
    day_eq_f = slate_fut_pnl[act_f] / slate_fut_cnt[act_f] if np.any(act_f) else np.array([])
    slate_summary = {
        "active_days": int(np.sum(act_h)),
        "total_trades": int(np.sum(slate_day_cnt)),
        "hsi_6bp_mean_per_active_day": round(float(np.mean(day_eq_h)), 2) if len(day_eq_h) else None,
        "hsi_6bp_cum_bp": round(float(np.sum(day_eq_h)), 1) if len(day_eq_h) else None,
        "hsim_3bp_mean_per_active_day": round(float(np.mean(day_eq_f)), 2) if len(day_eq_f) else None,
        "hsim_3bp_cum_bp": round(float(np.sum(day_eq_f)), 1) if len(day_eq_f) else None,
    }

    return {
        "split": "sealed_one_shot_blind_v4_deep",
        "date_range": [sealed_dates[0], sealed_dates[-1]],
        "n_days_sealed": n_days,
        "sealed_up_days": int(day_up.sum()),
        "sealed_dn_days": int((~day_up).sum()),
        "n_candidates": len(results),
        "n_passed": sum(1 for r in results if r["sealed_pass"]),
        "slate_portfolio": slate_summary,
        "results": results,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="One-shot write-once SEALED blind test for V4 pure-local deep signals")
    ap.add_argument("--frozen", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--n-perm", type=int, default=2000)
    ap.add_argument("--confirm-unseal-2026-07-01", action="store_true")
    args = ap.parse_args()

    if not args.confirm_unseal_2026_07_01:
        raise SystemExit("Refusing to unseal without --confirm-unseal-2026-07-01")
    if args.out.exists():
        raise SystemExit(f"Write-once blind output already exists: {args.out}")

    frozen_doc = json.loads(args.frozen.read_text(encoding="utf-8"))
    rep = evaluate_frozen_v4_sealed(
        FULL_V4_NPZ, FULL_V4_META, frozen_doc["candidates"], n_perm=args.n_perm, confirm_unseal=True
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
        f"=== V4 DEEP ONE-SHOT SEALED BLIND TEST ({rep['date_range'][0]}..{rep['date_range'][1]}, "
        f"{rep['n_days_sealed']}d | Up={rep['sealed_up_days']} Dn={rep['sealed_dn_days']}) | "
        f"passed={rep['n_passed']}/{rep['n_candidates']} ==="
    )
    for r in rep["results"]:
        sh, st = r["sealed_hsi"], r["sealed_hstech"]
        print(
            f"  [{r['verdict']:16s}] {r['name']:32s} {r['side']:5s} {r['exit_template']:14s} | "
            f"HSI n={sh['n_days']:2d} net6={sh['mean_net_bp']:+6.1f} s12={sh['mean_stress_bp']:+6.1f} "
            f"lt1={sh['leave_top1_net_bp']:+6.1f} pf={sh['profit_factor']:4.2f} p={sh['p_slot']:.4f} fwer={sh['p_fwer_slate']:.3f} "
            f"2800={str(sh['etf2800_net_6bp']):>6s} fut3={str(sh['hsim_net_3bp']):>6s} | "
            f"TECH={st['mean_net_bp']:+6.1f} 3033={str(st['etf3033_net_6bp']):>6s}"
        )
    print("  SLATE PORTFOLIO:", rep["slate_portfolio"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
