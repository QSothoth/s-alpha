"""DEV census & one-shot SEALED blind evaluator for HK index Market Internals.

Strict execution rules:
- Entry at t+1 bar OPEN after signal at bar t close (never close[t]).
- Intraday only: exits clipped to 15:59 (11:59 on half-days), zero overnight.
- At most 1 trigger per (strategy, date) — first valid trigger of the day.
- Explicit round-trip costs: 6 bp primary (futures/tight ETF), 12 bp stress.
- Time-slot matched without-replacement permutation test (B=500, fixed seed)
  plus Westfall-Young FWER across the full 40-strategy census.
- Hard sealed-data lock: >= 2026-07-01 requires --confirm-unseal-2026-07-01.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

import numpy as np

from studies.hk_index_internals.panel import (
    DEV_END,
    DEV_START,
    SEALED_START,
    build_panel,
)
from studies.hk_index_internals.strategies import ALL_STRATEGIES, StrategySpec

HORIZONS: tuple[tuple[str, int], ...] = (
    ("15m", 15),
    ("30m", 30),
    ("60m", 60),
    ("120m", 120),
    ("eod", 9999),
)
PRIMARY_COST_BP = 6.0
STRESS_COST_BP = 12.0
ETF_MAP = {"hsi": "etf2800", "hstech": "etf3033"}


def _slice_day(panel: dict[str, np.ndarray], s: int, e: int, use_top30: bool = False) -> dict[str, np.ndarray]:
    """Extract a single trading day's slice; optionally swap internals to top30_ proxy."""
    out: dict[str, np.ndarray] = {}
    for k, arr in panel.items():
        if k in ("day_starts", "day_ends"):
            continue
        if len(arr) >= e:
            out[k] = arr[s:e]
    if use_top30:
        for k in list(out.keys()):
            if k.startswith("top30_"):
                out[k[len("top30_"):]] = out[k]
    return out


def _day_eod_index(hhmm: np.ndarray) -> int:
    """Last continuous-session bar index: 15:59 on full days, 11:59 on half-days."""
    if len(hhmm) == 0:
        return 0
    cutoff = 1159 if int(hhmm[-1]) <= 1205 else 1559
    idx = np.where(hhmm <= cutoff)[0]
    return int(idx[-1]) if len(idx) else len(hhmm) - 1


def _split_day_indices(dates: list[str], split: str, confirm_unseal: bool = False) -> list[int]:
    if split == "dev":
        return [i for i, d in enumerate(dates) if DEV_START <= d <= DEV_END]
    if split == "sealed":
        if not confirm_unseal:
            raise RuntimeError(
                "SEALED split (>= 2026-07-01) is locked. Pass --confirm-unseal-2026-07-01 only for one-shot blind test."
            )
        return [i for i, d in enumerate(dates) if d >= SEALED_START]
    raise ValueError(f"Unsupported split: {split!r} (expected 'dev' or 'sealed')")


def _trade_metrics(
    panel: dict[str, np.ndarray],
    s: int,
    e: int,
    trig_rel: int,
    side: int,
    exec_series: str,
) -> dict[str, tuple[float, float, float]]:
    """Compute raw return, MFE, MAE (all in bp) for each horizon at t+1 OPEN entry."""
    hhmm = panel["hhmm"][s:e]
    eod_rel = _day_eod_index(hhmm)
    entry_rel = trig_rel + 1
    if entry_rel >= eod_rel:
        return {}
    op = panel[f"{exec_series}_open"][s:e]
    hi = panel[f"{exec_series}_high"][s:e]
    lo = panel[f"{exec_series}_low"][s:e]
    cl = panel[f"{exec_series}_close"][s:e]

    entry_px = float(op[entry_rel])
    if not np.isfinite(entry_px) or entry_px <= 0:
        return {}

    res: dict[str, tuple[float, float, float]] = {}
    for h_name, h_bars in HORIZONS:
        ex_rel = min(trig_rel + h_bars, eod_rel)
        exit_px = float(cl[ex_rel])
        if not np.isfinite(exit_px) or exit_px <= 0:
            continue
        raw_bp = side * (exit_px / entry_px - 1.0) * 10000.0
        seg_hi = hi[entry_rel : ex_rel + 1]
        seg_lo = lo[entry_rel : ex_rel + 1]
        if side > 0:
            mfe_bp = (float(np.nanmax(seg_hi)) / entry_px - 1.0) * 10000.0
            mae_bp = (float(np.nanmin(seg_lo)) / entry_px - 1.0) * 10000.0
        else:
            mfe_bp = (1.0 - float(np.nanmin(seg_lo)) / entry_px) * 10000.0
            mae_bp = (1.0 - float(np.nanmax(seg_hi)) / entry_px) * 10000.0
        res[h_name] = (raw_bp, mfe_bp, mae_bp)
    return res


def _summarize_returns(
    raw_bps: list[float],
    mfe_bps: list[float],
    mae_bps: list[float],
    cost_bp: float = PRIMARY_COST_BP,
    stress_cost_bp: float = STRESS_COST_BP,
) -> dict[str, Any]:
    n = len(raw_bps)
    if n == 0:
        return {"n_days": 0, "mean_net_bp": 0.0, "mean_stress_bp": 0.0, "t_stat": 0.0}
    arr = np.array(raw_bps, dtype=np.float64)
    net = arr - cost_bp
    stress = arr - stress_cost_bp
    mean_net = float(np.mean(net))
    sd = float(np.std(net, ddof=1)) if n > 1 else 0.0
    t_stat = float(mean_net / (sd / np.sqrt(n))) if (n > 1 and sd > 1e-9) else 0.0

    # Leave-top-k-days-out robustness
    s_net = np.sort(net)
    lt1 = float(np.mean(s_net[:-1])) if n > 1 else mean_net
    lt2 = float(np.mean(s_net[:-2])) if n > 2 else lt1

    gains = float(np.sum(net[net > 0]))
    losses = float(-np.sum(net[net < 0]))
    pf = float(gains / losses) if losses > 1e-9 else (99.0 if gains > 0 else 0.0)

    return {
        "n_days": n,
        "win_rate": round(float(np.mean(net > 0)), 4),
        "mean_raw_bp": round(float(np.mean(arr)), 2),
        "mean_net_bp": round(mean_net, 2),
        "median_net_bp": round(float(np.median(net)), 2),
        "mean_stress_bp": round(float(np.mean(stress)), 2),
        "sum_net_bp": round(float(np.sum(net)), 1),
        "profit_factor": round(pf, 3),
        "leave_top1_net_bp": round(lt1, 2),
        "leave_top2_net_bp": round(lt2, 2),
        "t_stat": round(t_stat, 3),
        "mean_mfe_bp": round(float(np.mean(mfe_bps)), 1),
        "p75_mfe_bp": round(float(np.percentile(mfe_bps, 75)), 1),
        "mean_mae_bp": round(float(np.mean(mae_bps)), 1),
    }


def _slot_return_matrix(
    panel: dict[str, np.ndarray],
    day_indices: list[int],
    exec_series: str,
) -> dict[str, np.ndarray]:
    """Precompute raw unsigned return matrix [n_days, max_bars] per horizon for fast slot permutation."""
    day_starts = panel["day_starts"]
    day_ends = panel["day_ends"]
    max_bars = max(int(day_ends[di] - day_starts[di]) for di in day_indices)
    n_days = len(day_indices)
    mats = {h_name: np.full((n_days, max_bars), np.nan, dtype=np.float64) for h_name, _ in HORIZONS}

    for row_i, di in enumerate(day_indices):
        s, e = int(day_starts[di]), int(day_ends[di])
        hhmm = panel["hhmm"][s:e]
        eod_rel = _day_eod_index(hhmm)
        op = panel[f"{exec_series}_open"][s:e]
        cl = panel[f"{exec_series}_close"][s:e]
        for t in range(eod_rel - 1):
            ep = float(op[t + 1])
            if not np.isfinite(ep) or ep <= 0:
                continue
            for h_name, h_bars in HORIZONS:
                ex = min(t + h_bars, eod_rel)
                xp = float(cl[ex])
                if np.isfinite(xp) and xp > 0:
                    mats[h_name][row_i, t] = (xp / ep - 1.0) * 10000.0
    return mats


def compute_top30_correlations(
    panel: dict[str, np.ndarray],
    dates: list[str],
    split: str = "dev",
    confirm_unseal: bool = False,
) -> dict[str, float]:
    """Measure DEV correlation between full-160 and warmup-Top-30 internals."""
    day_indices = _split_day_indices(dates, split, confirm_unseal=confirm_unseal)
    day_starts = panel["day_starts"]
    day_ends = panel["day_ends"]
    mask = np.zeros(len(panel["hhmm"]), dtype=np.bool_)
    for di in day_indices:
        mask[int(day_starts[di]) : int(day_ends[di])] = True

    keys = ("trin_dvol", "rtrin15", "rtrin30", "add_ratio", "vold", "tick1", "tick5", "vwap_breadth", "ew_open_ret")
    corrs: dict[str, float] = {}
    for k in keys:
        a = panel[k][mask]
        b = panel[f"top30_{k}"][mask]
        ok = np.isfinite(a) & np.isfinite(b)
        if int(np.sum(ok)) >= 100:
            corrs[k] = round(float(np.corrcoef(a[ok], b[ok])[0, 1]), 4)
        else:
            corrs[k] = float("nan")
    return corrs


def run_census(
    panel: dict[str, np.ndarray],
    meta: dict[str, Any],
    target: str = "hsi",
    split: str = "dev",
    strategies: tuple[StrategySpec, ...] = ALL_STRATEGIES,
    n_perm: int = 500,
    seed: int = 20261202,
    use_top30: bool = False,
    confirm_unseal: bool = False,
) -> dict[str, Any]:
    """Run structured Market Internals census on target index (+ ETF counterpart)."""
    dates: list[str] = meta["dates"]
    day_indices = _split_day_indices(dates, split, confirm_unseal=confirm_unseal)
    day_starts = panel["day_starts"]
    day_ends = panel["day_ends"]
    etf_series = ETF_MAP[target]

    # Collect triggers per strategy across days in split
    # Store list of (row_i, trig_rel, date_str, hhmm_int)
    triggers: dict[str, list[tuple[int, int, str, int]]] = {sp.name: [] for sp in strategies}

    for row_i, di in enumerate(day_indices):
        s, e = int(day_starts[di]), int(day_ends[di])
        day_d = _slice_day(panel, s, e, use_top30=use_top30)
        hhmm = day_d["hhmm"]
        eod_rel = _day_eod_index(hhmm)
        is_half = int(hhmm[-1]) <= 1205
        max_trig_hhmm = 1130 if is_half else 1525

        for sp in strategies:
            sig = sp.fn(day_d, target)
            # First valid trigger strictly before half-day/EOD cutoff with t+1 open available
            valid_idx = np.where(sig & (hhmm <= max_trig_hhmm))[0]
            for t in valid_idx:
                t_int = int(t)
                if t_int + 1 < eod_rel:
                    triggers[sp.name].append((row_i, t_int, dates[di], int(hhmm[t_int])))
                    break

    # Precompute slot return matrices for fast exact permutation + FWER
    slot_mats = _slot_return_matrix(panel, day_indices, target)
    n_days_split = len(day_indices)
    rng = np.random.default_rng(seed)
    # Paired day permutations across ALL strategies so cross-strategy correlation is preserved
    perm_orders = np.array([rng.permutation(n_days_split) for _ in range(n_perm)], dtype=np.int32)

    results: list[dict[str, Any]] = []
    # Track max null t-stat per permutation across all (strategy, horizon) for Westfall-Young FWER
    max_null_t = np.full(n_perm, -np.inf, dtype=np.float64)

    raw_records: dict[str, dict[str, Any]] = {}
    for sp in strategies:
        trigs = triggers[sp.name]
        h_stats: dict[str, Any] = {}
        best_h = None
        best_score = -1e18

        for h_name, _ in HORIZONS:
            raw_bps: list[float] = []
            mfe_bps: list[float] = []
            mae_bps: list[float] = []
            etf_raw_bps: list[float] = []
            trig_slots: list[int] = []
            trig_rows: list[int] = []
            trade_dates: list[str] = []

            for row_i, t_rel, d_str, _hh in trigs:
                di = day_indices[row_i]
                s, e = int(day_starts[di]), int(day_ends[di])
                m_idx = _trade_metrics(panel, s, e, t_rel, sp.side, target)
                if h_name not in m_idx:
                    continue
                r_bp, mfe, mae = m_idx[h_name]
                raw_bps.append(r_bp)
                mfe_bps.append(mfe)
                mae_bps.append(mae)
                trig_slots.append(t_rel)
                trig_rows.append(row_i)
                trade_dates.append(d_str)

                m_etf = _trade_metrics(panel, s, e, t_rel, sp.side, etf_series)
                if h_name in m_etf:
                    etf_raw_bps.append(m_etf[h_name][0])

            summary = _summarize_returns(raw_bps, mfe_bps, mae_bps)
            summary["etf_mean_net_bp"] = (
                round(float(np.mean(np.array(etf_raw_bps) - PRIMARY_COST_BP)), 2) if etf_raw_bps else None
            )
            summary["etf_n_days"] = len(etf_raw_bps)

            # Time-slot matched permutation test
            n_tr = len(trig_slots)
            if n_tr >= 5:
                mat = slot_mats[h_name]
                slots_arr = np.array(trig_slots, dtype=np.int32)
                obs_mean = summary["mean_net_bp"]
                obs_t = summary["t_stat"]
                ge_mean = 0
                for b in range(n_perm):
                    perm_rows = perm_orders[b][trig_rows]
                    vals = sp.side * mat[perm_rows, slots_arr] - PRIMARY_COST_BP
                    ok = vals[np.isfinite(vals)]
                    if len(ok) < max(3, n_tr // 2):
                        continue
                    pm = float(np.mean(ok))
                    if pm >= obs_mean:
                        ge_mean += 1
                    psd = float(np.std(ok, ddof=1)) if len(ok) > 1 else 0.0
                    pt = pm / (psd / np.sqrt(len(ok))) if psd > 1e-9 else 0.0
                    if pt > max_null_t[b]:
                        max_null_t[b] = pt
                summary["p_slot"] = round((1 + ge_mean) / (n_perm + 1), 4)
            else:
                summary["p_slot"] = 1.0

            h_stats[h_name] = summary
            # Rank horizons by t-stat (subject to n_days >= 5)
            score = summary["t_stat"] if summary["n_days"] >= 5 else -999.0
            if score > best_score:
                best_score = score
                best_h = h_name

        raw_records[sp.name] = {
            "name": sp.name,
            "family": sp.family,
            "side": "LONG" if sp.side > 0 else "SHORT",
            "description_cn": sp.description_cn,
            "n_triggers": len(trigs),
            "best_horizon": best_h,
            "horizons": h_stats,
            "sample_dates": [x[2] for x in trigs[:10]],
        }

    # Attach exact Westfall-Young FWER p-value across all 40 strategies x 5 horizons
    for sp in strategies:
        rec = raw_records[sp.name]
        for h_name, _ in HORIZONS:
            hs = rec["horizons"][h_name]
            if hs["n_days"] >= 5:
                ge_fwer = int(np.sum(max_null_t >= hs["t_stat"]))
                hs["p_fwer"] = round((1 + ge_fwer) / (n_perm + 1), 4)
            else:
                hs["p_fwer"] = 1.0
        bh = rec["best_horizon"]
        bhs = rec["horizons"][bh] if bh else {"n_days": 0, "mean_net_bp": 0.0, "mean_stress_bp": 0.0, "leave_top2_net_bp": 0.0, "p_slot": 1.0, "p_fwer": 1.0, "etf_mean_net_bp": None}
        rec["best"] = bhs
        rec["dev_gate_pass"] = bool(
            bhs["n_days"] >= 8
            and bhs["mean_net_bp"] > 10.0
            and bhs["mean_stress_bp"] > 0.0
            and bhs["leave_top2_net_bp"] > 0.0
            and bhs["p_slot"] <= 0.05
            and (bhs.get("etf_mean_net_bp") is not None and bhs["etf_mean_net_bp"] > 0.0)
        )
        results.append(rec)

    results.sort(key=lambda r: (r["dev_gate_pass"], r["best"]["t_stat"]), reverse=True)
    return {
        "target": target,
        "etf_counterpart": etf_series,
        "split": split,
        "use_top30": use_top30,
        "n_days_in_split": n_days_split,
        "date_range": [dates[day_indices[0]], dates[day_indices[-1]]],
        "n_strategies": len(strategies),
        "n_perm": n_perm,
        "seed": seed,
        "n_dev_gate_pass": sum(1 for r in results if r["dev_gate_pass"]),
        "results": results,
    }


def run_sealed_blind(
    panel: dict[str, np.ndarray],
    meta: dict[str, Any],
    frozen_candidates: list[dict[str, Any]],
    n_perm: int = 500,
    seed: int = 20261203,
    confirm_unseal: bool = False,
) -> dict[str, Any]:
    """One-shot SEALED blind evaluation ONLY on frozen (strategy, target, horizon) tuples."""
    dates: list[str] = meta["dates"]
    day_indices = _split_day_indices(dates, "sealed", confirm_unseal=confirm_unseal)
    day_starts = panel["day_starts"]
    day_ends = panel["day_ends"]
    spec_map = {sp.name: sp for sp in ALL_STRATEGIES}

    rng = np.random.default_rng(seed)
    n_days_split = len(day_indices)
    perm_orders = np.array([rng.permutation(n_days_split) for _ in range(n_perm)], dtype=np.int32)
    slot_cache: dict[str, dict[str, np.ndarray]] = {}

    evals: list[dict[str, Any]] = []
    for cand in frozen_candidates:
        sp = spec_map[cand["name"]]
        target = cand["target"]
        h_name = cand["horizon"]
        use_top30 = bool(cand.get("use_top30", False))
        etf_series = ETF_MAP[target]

        if target not in slot_cache:
            slot_cache[target] = _slot_return_matrix(panel, day_indices, target)

        raw_bps: list[float] = []
        mfe_bps: list[float] = []
        mae_bps: list[float] = []
        etf_raw_bps: list[float] = []
        trig_slots: list[int] = []
        trig_rows: list[int] = []
        trades: list[dict[str, Any]] = []

        for row_i, di in enumerate(day_indices):
            s, e = int(day_starts[di]), int(day_ends[di])
            day_d = _slice_day(panel, s, e, use_top30=use_top30)
            hhmm = day_d["hhmm"]
            eod_rel = _day_eod_index(hhmm)
            max_trig_hhmm = 1130 if int(hhmm[-1]) <= 1205 else 1525

            sig = sp.fn(day_d, target)
            valid_idx = np.where(sig & (hhmm <= max_trig_hhmm))[0]
            for t in valid_idx:
                t_int = int(t)
                if t_int + 1 >= eod_rel:
                    continue
                m_idx = _trade_metrics(panel, s, e, t_int, sp.side, target)
                if h_name not in m_idx:
                    continue
                r_bp, mfe, mae = m_idx[h_name]
                raw_bps.append(r_bp)
                mfe_bps.append(mfe)
                mae_bps.append(mae)
                trig_slots.append(t_int)
                trig_rows.append(row_i)
                m_etf = _trade_metrics(panel, s, e, t_int, sp.side, etf_series)
                etf_bp = m_etf[h_name][0] if h_name in m_etf else None
                if etf_bp is not None:
                    etf_raw_bps.append(etf_bp)
                trades.append({
                    "date": dates[di],
                    "hhmm": int(hhmm[t_int]),
                    "raw_bp": round(r_bp, 2),
                    "net_bp": round(r_bp - PRIMARY_COST_BP, 2),
                    "mfe_bp": round(mfe, 1),
                    "mae_bp": round(mae, 1),
                })
                break

        summary = _summarize_returns(raw_bps, mfe_bps, mae_bps)
        summary["etf_mean_net_bp"] = (
            round(float(np.mean(np.array(etf_raw_bps) - PRIMARY_COST_BP)), 2) if etf_raw_bps else None
        )
        n_tr = len(trig_slots)
        if n_tr >= 3:
            mat = slot_cache[target][h_name]
            slots_arr = np.array(trig_slots, dtype=np.int32)
            ge_mean = 0
            for b in range(n_perm):
                perm_rows = perm_orders[b][trig_rows]
                vals = sp.side * mat[perm_rows, slots_arr] - PRIMARY_COST_BP
                ok = vals[np.isfinite(vals)]
                if len(ok) >= max(2, n_tr // 2) and float(np.mean(ok)) >= summary["mean_net_bp"]:
                    ge_mean += 1
            summary["p_slot"] = round((1 + ge_mean) / (n_perm + 1), 4)
        else:
            summary["p_slot"] = 1.0

        passed = bool(
            summary["n_days"] >= 5
            and summary["mean_net_bp"] > 5.0
            and summary["profit_factor"] >= 1.3
            and summary["leave_top1_net_bp"] > 0.0
            and summary["p_slot"] <= 0.10
            and (summary["etf_mean_net_bp"] is not None and summary["etf_mean_net_bp"] > 0.0)
        )
        evals.append({
            "name": sp.name,
            "family": sp.family,
            "side": "LONG" if sp.side > 0 else "SHORT",
            "target": target,
            "horizon": h_name,
            "use_top30": use_top30,
            "description_cn": sp.description_cn,
            "sealed": summary,
            "sealed_pass": passed,
            "verdict": "PROVISIONAL_PASS" if passed else "BLIND_FAILED",
            "trades": trades,
        })

    return {
        "split": "sealed",
        "date_range": [dates[day_indices[0]], dates[day_indices[-1]]],
        "n_days_in_split": n_days_split,
        "n_candidates": len(frozen_candidates),
        "n_passed": sum(1 for x in evals if x["sealed_pass"]),
        "results": evals,
    }


def _write_exclusive(path: Path, payload: dict[str, Any], allow_overwrite: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    if allow_overwrite:
        path.write_text(text, encoding="utf-8")
        return
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def main() -> int:
    ap = argparse.ArgumentParser(description="HK Index Market Internals DEV census & one-shot SEALED blind test")
    ap.add_argument("--mode", choices=("dev-census", "sealed-blind"), default="dev-census")
    ap.add_argument("--targets", nargs="+", default=["hsi", "hstech"])
    ap.add_argument("--n-perm", type=int, default=500)
    ap.add_argument("--top30", action="store_true", help="Evaluate using warmup Top-30 subset instead of all 160 stocks")
    ap.add_argument("--frozen", type=Path, help="Frozen candidate JSON for sealed-blind mode")
    ap.add_argument("--confirm-unseal-2026-07-01", action="store_true", help="Required unlock flag for sealed blind test")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()

    panel, meta = build_panel()
    if args.mode == "dev-census":
        payload = {
            "top30_dev_correlations": compute_top30_correlations(panel, meta["dates"], split="dev"),
            "targets": {
                t: run_census(panel, meta, target=t, split="dev", n_perm=args.n_perm, use_top30=args.top30)
                for t in args.targets
            },
        }
        _write_exclusive(args.out, payload, allow_overwrite=True)
        for t, rep in payload["targets"].items():
            print(f"\n=== DEV CENSUS: {t.upper()} ({rep['date_range'][0]}..{rep['date_range'][1]}, {rep['n_days_in_split']}d, top30={args.top30}) | gate_pass={rep['n_dev_gate_pass']}/{rep['n_strategies']} ===")
            for r in rep["results"][:12]:
                b = r["best"]
                flag = "PASS" if r["dev_gate_pass"] else "    "
                print(
                    f"  [{flag}] {r['name']:38s} {r['side']:5s} @{r['best_horizon']:4s} "
                    f"n={b['n_days']:3d} net={b['mean_net_bp']:+6.1f}bp stress={b['mean_stress_bp']:+6.1f} "
                    f"lt2={b['leave_top2_net_bp']:+6.1f} pf={b['profit_factor']:4.2f} "
                    f"t={b['t_stat']:+5.2f} p={b['p_slot']:.3f} fwer={b['p_fwer']:.3f} etf={str(b['etf_mean_net_bp']):>6s}"
                )
        return 0

    if not args.frozen:
        raise SystemExit("--frozen is required for sealed-blind mode")
    frozen = json.loads(args.frozen.read_text(encoding="utf-8"))
    cands = frozen["candidates"] if isinstance(frozen, dict) else frozen
    rep = run_sealed_blind(
        panel,
        meta,
        cands,
        n_perm=args.n_perm,
        confirm_unseal=args.confirm_unseal_2026_07_01,
    )
    _write_exclusive(args.out, rep, allow_overwrite=False)
    print(f"\n=== ONE-SHOT SEALED BLIND ({rep['date_range'][0]}..{rep['date_range'][1]}, {rep['n_days_in_split']}d) | passed={rep['n_passed']}/{rep['n_candidates']} ===")
    for r in rep["results"]:
        s = r["sealed"]
        print(
            f"  [{r['verdict']:16s}] {r['name']:38s} {r['target']:6s} @{r['horizon']:4s} "
            f"n={s['n_days']:2d} net={s['mean_net_bp']:+6.1f}bp stress={s['mean_stress_bp']:+6.1f} "
            f"lt1={s['leave_top1_net_bp']:+6.1f} pf={s['profit_factor']:4.2f} p={s['p_slot']:.3f} etf={str(s['etf_mean_net_bp']):>6s}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
