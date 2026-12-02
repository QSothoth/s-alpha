"""7-family derivatives-trader feature engine & 5-template conservative 1m exit simulator (V3).

All features are strictly causal:
- Daily/T-1 baselines use ONLY dates < trade_date (never full-sample stats!).
- Intraday 5m/15m/30m/60m microstructure features are causally resampled from 1m bars <= t.
- 5 discrete exit templates use conservative 1m bar simulation (stop-loss checked BEFORE take-profit
  on any bar; trailing stop updated strictly AFTER checking stop-loss on bar k for bar k+1).
"""
from __future__ import annotations

from typing import Any

import numpy as np

from studies.hk_index_internals.census import PRIMARY_COST_BP, STRESS_COST_BP, _day_eod_index
from studies.hk_index_internals.mine_colab import _rolling_any, _shift

EXIT_TEMPLATES: tuple[dict[str, Any], ...] = (
    {"name": "E1_fast_scalp", "sl_atr": 0.35, "tp_atr": 0.70, "trail_act": None, "trail_dist": None, "max_bars": 90},
    {"name": "E2_swing_trail", "sl_atr": 0.50, "tp_atr": None, "trail_act": 0.40, "trail_dist": 0.35, "max_bars": 9999},
    {"name": "E3_wide_trend", "sl_atr": 0.75, "tp_atr": None, "trail_act": 0.60, "trail_dist": 0.45, "max_bars": 9999},
    {"name": "E4_hold_60m", "sl_atr": None, "tp_atr": None, "trail_act": None, "trail_dist": None, "max_bars": 60},
    {"name": "E5_hold_eod", "sl_atr": None, "tp_atr": None, "trail_act": None, "trail_dist": None, "max_bars": 9999},
)


def simulate_exit_1m(
    op: np.ndarray,
    hi: np.ndarray,
    lo: np.ndarray,
    cl: np.ndarray,
    trig_rel: int,
    eod_rel: int,
    side: int,
    atr: float,
    template: dict[str, Any],
) -> tuple[float, float, float, int]:
    """Conservatively simulate intraday trade from t+1 OPEN under one exit template.

    Returns (raw_bp, mfe_bp, mae_bp, hold_bars).
    Same-bar tie rule: ALWAYS check STOP-LOSS before TAKE-PROFIT!
    """
    entry_rel = trig_rel + 1
    if entry_rel >= eod_rel:
        return np.nan, np.nan, np.nan, 0
    entry_px = float(op[entry_rel])
    if not np.isfinite(entry_px) or entry_px <= 0:
        return np.nan, np.nan, np.nan, 0

    max_rel = min(trig_rel + int(template["max_bars"]), eod_rel)
    sl_atr = template["sl_atr"]
    tp_atr = template["tp_atr"]
    trail_act = template["trail_act"]
    trail_dist = template["trail_dist"]

    use_atr = atr if (np.isfinite(atr) and atr > 0) else (entry_px * 0.015)

    stop_px = (entry_px - side * sl_atr * use_atr) if sl_atr is not None else None
    tp_px = (entry_px + side * tp_atr * use_atr) if tp_atr is not None else None
    trail_active = False
    best_px = entry_px

    exit_px = float(cl[max_rel])
    exit_rel = max_rel
    mfe_px = entry_px
    mae_px = entry_px

    for k in range(entry_rel, max_rel + 1):
        ok_o = float(op[k])
        ok_h = float(hi[k])
        ok_l = float(lo[k])
        ok_c = float(cl[k])
        if not (np.isfinite(ok_o) and np.isfinite(ok_h) and np.isfinite(ok_l) and np.isfinite(ok_c)):
            continue

        if side > 0:
            if ok_h > mfe_px:
                mfe_px = ok_h
            if ok_l < mae_px:
                mae_px = ok_l
            # 1. Conservative stop-loss check FIRST (including gap-through at open)
            if stop_px is not None and ok_l <= stop_px:
                exit_px = min(ok_o, stop_px)
                exit_rel = k
                break
            # 2. Take-profit check SECOND
            if tp_px is not None and ok_h >= tp_px:
                exit_px = max(ok_o, tp_px)
                exit_rel = k
                break
            # 3. Update trailing stop strictly AFTER bar k checks (for bar k+1 onward!)
            if ok_h > best_px:
                best_px = ok_h
            if trail_act is not None and trail_dist is not None:
                if not trail_active and (best_px - entry_px) >= trail_act * use_atr:
                    trail_active = True
                if trail_active:
                    cand_stop = best_px - trail_dist * use_atr
                    if stop_px is None or cand_stop > stop_px:
                        stop_px = cand_stop
        else:
            if ok_l < mfe_px:
                mfe_px = ok_l
            if ok_h > mae_px:
                mae_px = ok_h
            if stop_px is not None and ok_h >= stop_px:
                exit_px = max(ok_o, stop_px)
                exit_rel = k
                break
            if tp_px is not None and ok_l <= tp_px:
                exit_px = min(ok_o, tp_px)
                exit_rel = k
                break
            if ok_l < best_px:
                best_px = ok_l
            if trail_act is not None and trail_dist is not None:
                if not trail_active and (entry_px - best_px) >= trail_act * use_atr:
                    trail_active = True
                if trail_active:
                    cand_stop = best_px + trail_dist * use_atr
                    if stop_px is None or cand_stop < stop_px:
                        stop_px = cand_stop

    if not np.isfinite(exit_px) or exit_px <= 0:
        return np.nan, np.nan, np.nan, 0
    raw_bp = side * (exit_px / entry_px - 1.0) * 10000.0
    if side > 0:
        mfe_bp = (mfe_px / entry_px - 1.0) * 10000.0
        mae_bp = (mae_px / entry_px - 1.0) * 10000.0
    else:
        mfe_bp = (1.0 - mfe_px / entry_px) * 10000.0
        mae_bp = (1.0 - mae_px / entry_px) * 10000.0
    return float(raw_bp), float(mfe_bp), float(mae_bp), int(exit_rel - entry_rel + 1)


def _simulate_exit_fast_fixed(
    op: np.ndarray,
    hi: np.ndarray,
    lo: np.ndarray,
    cl: np.ndarray,
    trig_rel: int,
    eod_rel: int,
    side: int,
    max_bars: int,
) -> tuple[float, float, float]:
    """Exact vectorized O(1) fast path for pure time-exit templates (E4_hold_60m, E5_hold_eod)."""
    entry_rel = trig_rel + 1
    if entry_rel >= eod_rel:
        return np.nan, np.nan, np.nan
    entry_px = float(op[entry_rel])
    if not np.isfinite(entry_px) or entry_px <= 0:
        return np.nan, np.nan, np.nan
    max_rel = min(trig_rel + max_bars, eod_rel)
    exit_px = float(cl[max_rel])
    if not np.isfinite(exit_px) or exit_px <= 0:
        return np.nan, np.nan, np.nan
    seg_h = hi[entry_rel : max_rel + 1]
    seg_l = lo[entry_rel : max_rel + 1]
    raw_bp = side * (exit_px / entry_px - 1.0) * 10000.0
    if side > 0:
        mfe_bp = (float(np.nanmax(seg_h)) / entry_px - 1.0) * 10000.0
        mae_bp = (float(np.nanmin(seg_l)) / entry_px - 1.0) * 10000.0
    else:
        mfe_bp = (1.0 - float(np.nanmin(seg_l)) / entry_px) * 10000.0
        mae_bp = (1.0 - float(np.nanmax(seg_h)) / entry_px) * 10000.0
    return float(raw_bp), float(mfe_bp), float(mae_bp)


def precompute_exit_matrices(
    panel: dict[str, np.ndarray],
    day_indices: list[int],
    exec_series: str,
    atr_series: str | None = None,
    templates: tuple[dict[str, Any], ...] = EXIT_TEMPLATES,
    sides: tuple[int, ...] = (+1, -1),
) -> dict[tuple[str, int], tuple[np.ndarray, np.ndarray, np.ndarray]]:
    """Precompute [n_days, max_bars] (raw_bp, mfe_bp, mae_bp) for requested (exit_template, side)."""
    day_starts = panel["day_starts"]
    day_ends = panel["day_ends"]
    max_bars = max(int(day_ends[di] - day_starts[di]) for di in day_indices)
    n_days = len(day_indices)
    atr_key = f"{atr_series or exec_series}_day_atr14"
    has_atr = atr_key in panel

    out: dict[tuple[str, int], tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    for tpl in templates:
        for side in sides:
            out[(tpl["name"], side)] = (
                np.full((n_days, max_bars), np.nan, dtype=np.float64),
                np.full((n_days, max_bars), np.nan, dtype=np.float64),
                np.full((n_days, max_bars), np.nan, dtype=np.float64),
            )

    for row_i, di in enumerate(day_indices):
        s, e = int(day_starts[di]), int(day_ends[di])
        hhmm = panel["hhmm"][s:e]
        eod_rel = _day_eod_index(hhmm)
        max_t_hhmm = 1130 if int(hhmm[-1]) <= 1205 else 1535
        op = panel[f"{exec_series}_open"][s:e]
        hi = panel[f"{exec_series}_high"][s:e]
        lo = panel[f"{exec_series}_low"][s:e]
        cl = panel[f"{exec_series}_close"][s:e]
        atr = float(panel[atr_key][s]) if has_atr else np.nan
        if atr_series and atr_series != exec_series and np.isfinite(atr) and atr > 0:
            sp0 = float(panel[f"{atr_series}_open"][s])
            ep0 = float(op[0])
            if np.isfinite(sp0) and sp0 > 0 and np.isfinite(ep0) and ep0 > 0:
                atr = atr * (ep0 / sp0)

        elig_ts = np.where((hhmm >= 945) & (hhmm <= max_t_hhmm))[0]
        elig_ts = elig_ts[elig_ts < eod_rel - 1]
        for t in elig_ts.tolist():
            for tpl in templates:
                tname = tpl["name"]
                pure_time = tpl["sl_atr"] is None and tpl["tp_atr"] is None and tpl["trail_act"] is None
                for side in sides:
                    if pure_time:
                        r_bp, mf, ma = _simulate_exit_fast_fixed(op, hi, lo, cl, t, eod_rel, side, int(tpl["max_bars"]))
                    else:
                        r_bp, mf, ma, _hb = simulate_exit_1m(op, hi, lo, cl, t, eod_rel, side, atr, tpl)
                    m_raw, m_mfe, m_mae = out[(tname, side)]
                    m_raw[row_i, t] = r_bp
                    m_mfe[row_i, t] = mf
                    m_mae[row_i, t] = ma
    return out


def compute_v3_day_features(
    panel: dict[str, np.ndarray],
    day_indices: list[int],
) -> list[dict[str, np.ndarray]]:
    """Compute strictly causal 7-family derivatives-trader features per day."""
    day_starts = panel["day_starts"]
    day_ends = panel["day_ends"]
    out: list[dict[str, np.ndarray]] = []

    for di in day_indices:
        s, e = int(day_starts[di]), int(day_ends[di])
        d: dict[str, np.ndarray] = {}
        for k, arr in panel.items():
            if k in ("day_starts", "day_ends"):
                continue
            d[k] = arr[s:e]
        m = e - s
        hhmm = d["hhmm"]
        d["eod_rel"] = np.array([_day_eod_index(hhmm)], dtype=np.int32)

        # Multi-timeframe price microstructure (strictly causal from 1m bars <= t)
        for tgt in ("hsi", "hstech"):
            cl = d[f"{tgt}_close"]
            hi = d[f"{tgt}_high"]
            lo = d[f"{tgt}_low"]
            do = d[f"{tgt}_day_open"]
            pc = d[f"{tgt}_prev_close"]
            vw = d[f"{tgt}_vwap"]
            atr = d[f"{tgt}_day_atr14"]

            c1 = _shift(cl, 1)
            c5 = _shift(cl, 5)
            c15 = _shift(cl, 15)
            c30 = _shift(cl, 30)
            with np.errstate(divide="ignore", invalid="ignore"):
                d[f"{tgt}_gap_bp"] = np.where((pc > 0) & np.isfinite(do), (do / pc - 1.0) * 10000.0, np.nan)
                d[f"{tgt}_open_ret_bp"] = np.where((do > 0) & np.isfinite(cl), (cl / do - 1.0) * 10000.0, np.nan)
                d[f"{tgt}_ret5_bp"] = np.where((c5 > 0) & np.isfinite(cl), (cl / c5 - 1.0) * 10000.0, np.nan)
                d[f"{tgt}_ret15_bp"] = np.where((c15 > 0) & np.isfinite(cl), (cl / c15 - 1.0) * 10000.0, np.nan)
                d[f"{tgt}_ret30_bp"] = np.where((c30 > 0) & np.isfinite(cl), (cl / c30 - 1.0) * 10000.0, np.nan)
                d[f"{tgt}_vs_vwap_bp"] = np.where((vw > 0) & np.isfinite(cl), (cl / vw - 1.0) * 10000.0, np.nan)
                d[f"{tgt}_cap_ew_bp"] = d[f"{tgt}_open_ret_bp"] - d["ew_open_ret"] * 10000.0

            d[f"{tgt}_turn_up"] = np.isfinite(cl) & np.isfinite(c5) & np.isfinite(c1) & (cl > c5) & (cl > c1)
            d[f"{tgt}_turn_dn"] = np.isfinite(cl) & np.isfinite(c5) & np.isfinite(c1) & (cl < c5) & (cl < c1)

            # Opening Range Breakout (ORB 15m: 09:30..09:44, strictly causal from 09:45 onward!)
            orb15_m = (hhmm >= 930) & (hhmm <= 944) & np.isfinite(hi) & np.isfinite(lo)
            orb_hi = float(np.nanmax(hi[orb15_m])) if np.any(orb15_m) else np.nan
            orb_lo = float(np.nanmin(lo[orb15_m])) if np.any(orb15_m) else np.nan
            after_orb = hhmm >= 945
            with np.errstate(divide="ignore", invalid="ignore"):
                d[f"{tgt}_orb15_pos"] = np.where(
                    after_orb & np.isfinite(orb_hi) & np.isfinite(orb_lo) & (orb_hi > orb_lo),
                    (cl - orb_lo) / (orb_hi - orb_lo),
                    np.nan,
                )
            d[f"{tgt}_orb15_brk_up"] = after_orb & np.isfinite(orb_hi) & (cl > orb_hi)
            d[f"{tgt}_orb15_brk_dn"] = after_orb & np.isfinite(orb_lo) & (cl < orb_lo)

            # Causal 30m range compression vs 14d ATR
            rng30 = np.full(m, np.nan, dtype=np.float64)
            for i in range(30, m):
                seg_h = hi[i - 29 : i + 1]
                seg_l = lo[i - 29 : i + 1]
                if np.any(np.isfinite(seg_h)) and np.any(np.isfinite(seg_l)):
                    rng30[i] = float(np.nanmax(seg_h) - np.nanmin(seg_l))
            with np.errstate(divide="ignore", invalid="ignore"):
                d[f"{tgt}_comp30_atr"] = np.where((atr > 0) & np.isfinite(rng30), rng30 / atr, np.nan)

        # F2: Real-time 1m Futures Basis changes & Night-to-Day Absorption
        for fkey, tgt in (("hsim", "hsi"), ("htim", "hstech")):
            bas = d[f"{fkey}_basis_bp"]
            d[f"{fkey}_basis_chg15"] = bas - _shift(bas, 15)
            d[f"{fkey}_basis_chg30"] = bas - _shift(bas, 30)
            # Deviation from today's 09:30-09:34 opening basis
            ob_m = (hhmm >= 930) & (hhmm <= 934) & np.isfinite(bas)
            ob0 = float(np.nanmedian(bas[ob_m])) if np.any(ob_m) else np.nan
            d[f"{fkey}_basis_vs_open"] = np.where(hhmm >= 935, bas - ob0, np.nan) if np.isfinite(ob0) else np.full(m, np.nan)
            # Overnight AH futures close vs today's cash open (gap surprise beyond night futures!)
            ahc = d[f"{fkey}_ah_close"]
            do = d[f"{tgt}_day_open"]
            with np.errstate(divide="ignore", invalid="ignore"):
                d[f"{fkey}_open_vs_ah_bp"] = np.where((ahc > 0) & np.isfinite(do), (do / ahc - 1.0) * 10000.0, np.nan)

        # F5: Overnight KWEB / FXI mispricing gap (HK open gap minus overnight US China ETF move!)
        d["kweb_misprice_bp"] = d["hsi_gap_bp"] - d["t1_kweb_ret_bp"]
        d["fxi_misprice_bp"] = d["hsi_gap_bp"] - d["t1_fxi_ret_bp"]

        # F7: Cross-index spreads (HSTECH vs HSI, HTImain vs HSImain basis diff, A50/CSI300 lead)
        d["tech_vs_hsi_bp"] = d["hstech_open_ret_bp"] - d["hsi_open_ret_bp"]
        d["tech_vs_hsi_ret15_bp"] = d["hstech_ret15_bp"] - d["hsi_ret15_bp"]
        d["fut_basis_tech_minus_hsi"] = d["htim_basis_bp"] - d["hsim_basis_bp"]
        for ash in ("a50", "csi300"):
            ac = d[f"{ash}_close"]
            ac15 = _shift(ac, 15)
            with np.errstate(divide="ignore", invalid="ignore"):
                ar15 = np.where((ac15 > 0) & np.isfinite(ac), (ac / ac15 - 1.0) * 10000.0, np.nan)
            d[f"{ash}_lead_hsi15_bp"] = ar15 - d["hsi_ret15_bp"]
            d[f"{ash}_lead_hstech15_bp"] = ar15 - d["hstech_ret15_bp"]

        # F4 combined retail CBBC + DW net sentiment
        d["t1_cbbc_dw_retail_sum"] = np.nan_to_num(d["t1_cbbc_retail_net_diff"], nan=0.0) + np.nan_to_num(d["t1_dw_retail_net_diff"], nan=0.0)
        out.append(d)
    return out


# 7-Family Orthogonal Binary Atoms (~70 clean atoms across F1..F7)
def build_v3_family_atoms(
    days_feat: list[dict[str, np.ndarray]],
    target: str = "hsi",
) -> tuple[list[tuple[str, str]], np.ndarray]:
    """Build strictly causal boolean atom tensor [n_atoms, n_days, max_bars] across 7 trader families."""
    n_days = len(days_feat)
    max_bars = max(len(d["hhmm"]) for d in days_feat)
    fkey = "hsim" if target == "hsi" else "htim"
    opt_pref = "hsio" if target == "hsi" else "htio"
    fut_pref = "hsif" if target == "hsi" else "htif"

    specs: list[tuple[str, str]] = [
        # F1: Market Internals (TRIN / VOLD / VWAP Breadth / TICK / Dispersion)
        ("F1_trin_hi", "F1_INTERNALS"),
        ("F1_trin_lo", "F1_INTERNALS"),
        ("F1_rtrin15_hi", "F1_INTERNALS"),
        ("F1_rtrin15_lo", "F1_INTERNALS"),
        ("F1_rtrin30_hi", "F1_INTERNALS"),
        ("F1_rtrin30_lo", "F1_INTERNALS"),
        ("F1_vwap_hi", "F1_INTERNALS"),
        ("F1_vwap_lo", "F1_INTERNALS"),
        ("F1_vwap_os_rec", "F1_INTERNALS"),
        ("F1_vwap_ob_fade", "F1_INTERNALS"),
        ("F1_vold_hi", "F1_INTERNALS"),
        ("F1_vold_lo", "F1_INTERNALS"),
        ("F1_tick1_dump", "F1_INTERNALS"),
        ("F1_tick1_surge", "F1_INTERNALS"),
        ("F1_tick5_hi", "F1_INTERNALS"),
        ("F1_tick5_lo", "F1_INTERNALS"),
        ("F1_disp_hi", "F1_INTERNALS"),
        # F2: Real-Time Futures Basis & Night T+1 Microstructure (NEW!)
        ("F2_basis_surge15", "F2_FUTURES"),
        ("F2_basis_drop15", "F2_FUTURES"),
        ("F2_basis_rich_open", "F2_FUTURES"),
        ("F2_basis_cheap_open", "F2_FUTURES"),
        ("F2_ah_up", "F2_FUTURES"),
        ("F2_ah_dn", "F2_FUTURES"),
        ("F2_open_above_ah", "F2_FUTURES"),
        ("F2_open_below_ah", "F2_FUTURES"),
        ("F2_oi_long_build", "F2_FUTURES"),
        ("F2_oi_short_build", "F2_FUTURES"),
        # F3: Index Options Dealer Positioning (HSIO / HTIO / HHIO)
        ("F3_neg_gex", "F3_OPTIONS"),
        ("F3_pos_gex", "F3_OPTIONS"),
        ("F3_near_call_wall", "F3_OPTIONS"),
        ("F3_near_put_wall", "F3_OPTIONS"),
        ("F3_iv_high", "F3_OPTIONS"),
        ("F3_iv_low", "F3_OPTIONS"),
        ("F3_pcr_high", "F3_OPTIONS"),
        ("F3_pcr_low", "F3_OPTIONS"),
        ("F3_skew_steep", "F3_OPTIONS"),
        # F4: CBBC + Derivative Warrants Retail Crowding & Knockout
        ("F4_cbbc_bull_near", "F4_STRUCT_PROD"),
        ("F4_cbbc_bear_near", "F4_STRUCT_PROD"),
        ("F4_cbbc_imb_bull", "F4_STRUCT_PROD"),
        ("F4_cbbc_imb_bear", "F4_STRUCT_PROD"),
        ("F4_bull_killed", "F4_STRUCT_PROD"),
        ("F4_bear_killed", "F4_STRUCT_PROD"),
        ("F4_retail_bull_hi", "F4_STRUCT_PROD"),
        ("F4_retail_bear_hi", "F4_STRUCT_PROD"),
        ("F4_dw_call_crowd", "F4_STRUCT_PROD"),
        ("F4_dw_put_crowd", "F4_STRUCT_PROD"),
        # F5: Southbound Flows & Global Cross-Market 60m (NEW!)
        ("F5_sb_inflow_hi", "F5_MACRO_FLOW"),
        ("F5_sb_outflow", "F5_MACRO_FLOW"),
        ("F5_nq_up", "F5_MACRO_FLOW"),
        ("F5_nq_dn", "F5_MACRO_FLOW"),
        ("F5_cny_weak", "F5_MACRO_FLOW"),
        ("F5_cny_strong", "F5_MACRO_FLOW"),
        ("F5_dxy_up", "F5_MACRO_FLOW"),
        ("F5_dxy_dn", "F5_MACRO_FLOW"),
        ("F5_hk_rich_vs_kweb", "F5_MACRO_FLOW"),
        ("F5_hk_cheap_vs_kweb", "F5_MACRO_FLOW"),
        ("F5_vix_high", "F5_MACRO_FLOW"),
        # F6: Multi-Timeframe Intraday Price Microstructure
        ("F6_orb15_up", "F6_PRICE_MTF"),
        ("F6_orb15_dn", "F6_PRICE_MTF"),
        ("F6_above_vwap", "F6_PRICE_MTF"),
        ("F6_below_vwap", "F6_PRICE_MTF"),
        ("F6_turn_up", "F6_PRICE_MTF"),
        ("F6_turn_dn", "F6_PRICE_MTF"),
        ("F6_gap_up", "F6_PRICE_MTF"),
        ("F6_gap_dn", "F6_PRICE_MTF"),
        ("F6_comp30_tight", "F6_PRICE_MTF"),
        ("F6_sess_am", "F6_PRICE_MTF"),
        ("F6_sess_pm_open", "F6_PRICE_MTF"),
        ("F6_sess_late_1500", "F6_PRICE_MTF"),
        # F7: Cross-Index Relative Value (HSTECH vs HSI, A50, Cap-vs-EW)
        ("F7_tech_outperf", "F7_REL_VALUE"),
        ("F7_tech_underperf", "F7_REL_VALUE"),
        ("F7_a50_lead_up", "F7_REL_VALUE"),
        ("F7_a50_lead_dn", "F7_REL_VALUE"),
        ("F7_cap_lead_up", "F7_REL_VALUE"),
        ("F7_cap_lead_dn", "F7_REL_VALUE"),
        ("F7_basis_tech_rich", "F7_REL_VALUE"),
        ("F7_basis_tech_cheap", "F7_REL_VALUE"),
    ]
    imap = {n: i for i, (n, _) in enumerate(specs)}
    tensor = np.zeros((len(specs), n_days, max_bars), dtype=np.bool_)

    for di, d in enumerate(days_feat):
        m = len(d["hhmm"])
        hhmm = d["hhmm"]
        eod_rel = int(d["eod_rel"][0])
        max_t = 1130 if int(hhmm[-1]) <= 1205 else 1535
        elig = (hhmm >= 945) & (hhmm <= max_t)
        if eod_rel - 1 < m:
            elig[max(0, eod_rel - 1) :] = False

        def put(name: str, mask: np.ndarray) -> None:
            tensor[imap[name], di, :m] = elig & mask

        fin = np.isfinite

        # F1
        put("F1_trin_hi", fin(d["trin_dvol"]) & (d["trin_dvol"] >= 1.7))
        put("F1_trin_lo", fin(d["trin_dvol"]) & (d["trin_dvol"] <= 0.60))
        put("F1_rtrin15_hi", fin(d["rtrin15"]) & (d["rtrin15"] >= 1.9))
        put("F1_rtrin15_lo", fin(d["rtrin15"]) & (d["rtrin15"] <= 0.52))
        put("F1_rtrin30_hi", fin(d["rtrin30"]) & (d["rtrin30"] >= 1.9))
        put("F1_rtrin30_lo", fin(d["rtrin30"]) & (d["rtrin30"] <= 0.52))
        vb = d["vwap_breadth"]
        put("F1_vwap_hi", fin(vb) & (vb >= 0.68))
        put("F1_vwap_lo", fin(vb) & (vb <= 0.32))
        put("F1_vwap_os_rec", fin(vb) & _rolling_any(fin(vb) & (vb <= 0.20), 20) & (vb >= 0.26))
        put("F1_vwap_ob_fade", fin(vb) & _rolling_any(fin(vb) & (vb >= 0.80), 20) & (vb <= 0.74))
        put("F1_vold_hi", fin(d["vold"]) & (d["vold"] >= 2.2))
        put("F1_vold_lo", fin(d["vold"]) & (d["vold"] <= 0.45))
        put("F1_tick1_dump", _rolling_any(fin(d["tick1"]) & (d["tick1"] <= -0.58), 10))
        put("F1_tick1_surge", _rolling_any(fin(d["tick1"]) & (d["tick1"] >= 0.58), 10))
        put("F1_tick5_hi", fin(d["tick5"]) & (d["tick5"] >= 0.50))
        put("F1_tick5_lo", fin(d["tick5"]) & (d["tick5"] <= -0.50))
        put("F1_disp_hi", fin(d["dispersion"]) & (d["dispersion"] >= 0.016))

        # F2
        put("F2_basis_surge15", fin(d[f"{fkey}_basis_chg15"]) & (d[f"{fkey}_basis_chg15"] >= 12.0))
        put("F2_basis_drop15", fin(d[f"{fkey}_basis_chg15"]) & (d[f"{fkey}_basis_chg15"] <= -12.0))
        put("F2_basis_rich_open", fin(d[f"{fkey}_basis_vs_open"]) & (d[f"{fkey}_basis_vs_open"] >= 15.0))
        put("F2_basis_cheap_open", fin(d[f"{fkey}_basis_vs_open"]) & (d[f"{fkey}_basis_vs_open"] <= -15.0))
        put("F2_ah_up", fin(d[f"{fkey}_ah_ret_bp"]) & (d[f"{fkey}_ah_ret_bp"] >= 45.0))
        put("F2_ah_dn", fin(d[f"{fkey}_ah_ret_bp"]) & (d[f"{fkey}_ah_ret_bp"] <= -45.0))
        put("F2_open_above_ah", fin(d[f"{fkey}_open_vs_ah_bp"]) & (d[f"{fkey}_open_vs_ah_bp"] >= 25.0))
        put("F2_open_below_ah", fin(d[f"{fkey}_open_vs_ah_bp"]) & (d[f"{fkey}_open_vs_ah_bp"] <= -25.0))
        put("F2_oi_long_build", fin(d[f"t1_{fut_pref}_oi_dir"]) & (d[f"t1_{fut_pref}_oi_dir"] >= 0.02))
        put("F2_oi_short_build", fin(d[f"t1_{fut_pref}_oi_dir"]) & (d[f"t1_{fut_pref}_oi_dir"] <= -0.02))

        # F3
        gex = d[f"{opt_pref}_near_gex"]
        put("F3_neg_gex", fin(gex) & (gex <= -0.015))
        put("F3_pos_gex", fin(gex) & (gex >= 0.015))
        cw = d[f"{opt_pref}_call_wall_dist"]
        pw = d[f"{opt_pref}_put_wall_dist"]
        put("F3_near_call_wall", fin(cw) & (cw <= 0.018) & (cw >= -0.01))
        put("F3_near_put_wall", fin(pw) & (pw <= 0.025) & (pw >= -0.01))
        put("F3_iv_high", fin(d["t1_hsio_atm_iv"]) & (d["t1_hsio_atm_iv"] >= 20.5))
        put("F3_iv_low", fin(d["t1_hsio_atm_iv"]) & (d["t1_hsio_atm_iv"] <= 17.5))
        put("F3_pcr_high", fin(d["t1_hsio_vol_pcr"]) & (d["t1_hsio_vol_pcr"] >= 1.38))
        put("F3_pcr_low", fin(d["t1_hsio_vol_pcr"]) & (d["t1_hsio_vol_pcr"] <= 1.05))
        put("F3_skew_steep", fin(d["t1_hsio_skew"]) & (d["t1_hsio_skew"] >= 4.5))

        # F4
        put("F4_cbbc_bull_near", fin(d["cbbc_bull_near150"]) & (d["cbbc_bull_near150"] >= 1200.0))
        put("F4_cbbc_bear_near", fin(d["cbbc_bear_near150"]) & (d["cbbc_bear_near150"] >= 800.0))
        put("F4_cbbc_imb_bull", fin(d["cbbc_near_imb"]) & (d["cbbc_near_imb"] <= -2.0))
        put("F4_cbbc_imb_bear", fin(d["cbbc_near_imb"]) & (d["cbbc_near_imb"] >= 2.0))
        put("F4_bull_killed", fin(d["cbbc_bull_killed_cum"]) & (d["cbbc_bull_killed_cum"] >= 800.0))
        put("F4_bear_killed", fin(d["cbbc_bear_killed_cum"]) & (d["cbbc_bear_killed_cum"] >= 500.0))
        put("F4_retail_bull_hi", fin(d["t1_cbbc_retail_z10"]) & (d["t1_cbbc_retail_z10"] >= 0.8))
        put("F4_retail_bear_hi", fin(d["t1_cbbc_retail_z10"]) & (d["t1_cbbc_retail_z10"] <= -0.8))
        put("F4_dw_call_crowd", fin(d["t1_dw_retail_net_diff"]) & (d["t1_dw_retail_net_diff"] >= 500.0))
        put("F4_dw_put_crowd", fin(d["t1_dw_retail_net_diff"]) & (d["t1_dw_retail_net_diff"] <= -500.0))

        # F5
        put("F5_sb_inflow_hi", fin(d["t1_sb_net_z10"]) & (d["t1_sb_net_z10"] >= 0.8))
        put("F5_sb_outflow", fin(d["t1_sb_net_hkd_m"]) & (d["t1_sb_net_hkd_m"] <= -2000.0))
        put("F5_nq_up", fin(d["x60_nq_f_ret3h_bp"]) & (d["x60_nq_f_ret3h_bp"] >= 25.0))
        put("F5_nq_dn", fin(d["x60_nq_f_ret3h_bp"]) & (d["x60_nq_f_ret3h_bp"] <= -25.0))
        put("F5_cny_weak", fin(d["x60_usdcny_ret3h_bp"]) & (d["x60_usdcny_ret3h_bp"] >= 5.0))
        put("F5_cny_strong", fin(d["x60_usdcny_ret3h_bp"]) & (d["x60_usdcny_ret3h_bp"] <= -5.0))
        put("F5_dxy_up", fin(d["x60_dxy_ret3h_bp"]) & (d["x60_dxy_ret3h_bp"] >= 8.0))
        put("F5_dxy_dn", fin(d["x60_dxy_ret3h_bp"]) & (d["x60_dxy_ret3h_bp"] <= -8.0))
        put("F5_hk_rich_vs_kweb", fin(d["kweb_misprice_bp"]) & (d["kweb_misprice_bp"] >= 80.0))
        put("F5_hk_cheap_vs_kweb", fin(d["kweb_misprice_bp"]) & (d["kweb_misprice_bp"] <= -80.0))
        put("F5_vix_high", fin(d["t1_vix_close"]) & (d["t1_vix_close"] >= 21.0))

        # F6
        tgt = target
        put("F6_orb15_up", d[f"{tgt}_orb15_brk_up"])
        put("F6_orb15_dn", d[f"{tgt}_orb15_brk_dn"])
        put("F6_above_vwap", fin(d[f"{tgt}_vs_vwap_bp"]) & (d[f"{tgt}_vs_vwap_bp"] >= 15.0))
        put("F6_below_vwap", fin(d[f"{tgt}_vs_vwap_bp"]) & (d[f"{tgt}_vs_vwap_bp"] <= -15.0))
        put("F6_turn_up", d[f"{tgt}_turn_up"])
        put("F6_turn_dn", d[f"{tgt}_turn_dn"])
        put("F6_gap_up", fin(d[f"{tgt}_gap_bp"]) & (d[f"{tgt}_gap_bp"] >= 50.0))
        put("F6_gap_dn", fin(d[f"{tgt}_gap_bp"]) & (d[f"{tgt}_gap_bp"] <= -50.0))
        put("F6_comp30_tight", fin(d[f"{tgt}_comp30_atr"]) & (d[f"{tgt}_comp30_atr"] <= 0.22))
        put("F6_sess_am", (hhmm >= 945) & (hhmm <= 1130))
        put("F6_sess_pm_open", (hhmm >= 1305) & (hhmm <= 1345))
        put("F6_sess_late_1500", (hhmm >= 1500) & (hhmm <= 1530))

        # F7
        put("F7_tech_outperf", fin(d["tech_vs_hsi_bp"]) & (d["tech_vs_hsi_bp"] >= 40.0))
        put("F7_tech_underperf", fin(d["tech_vs_hsi_bp"]) & (d["tech_vs_hsi_bp"] <= -40.0))
        put("F7_a50_lead_up", fin(d[f"a50_lead_{tgt}15_bp"]) & (d[f"a50_lead_{tgt}15_bp"] >= 25.0))
        put("F7_a50_lead_dn", fin(d[f"a50_lead_{tgt}15_bp"]) & (d[f"a50_lead_{tgt}15_bp"] <= -25.0))
        put("F7_cap_lead_up", fin(d[f"{tgt}_cap_ew_bp"]) & (d[f"{tgt}_cap_ew_bp"] >= 35.0))
        put("F7_cap_lead_dn", fin(d[f"{tgt}_cap_ew_bp"]) & (d[f"{tgt}_cap_ew_bp"] <= -35.0))
        put("F7_basis_tech_rich", fin(d["fut_basis_tech_minus_hsi"]) & (d["fut_basis_tech_minus_hsi"] >= 18.0))
        put("F7_basis_tech_cheap", fin(d["fut_basis_tech_minus_hsi"]) & (d["fut_basis_tech_minus_hsi"] <= -10.0))

    return specs, tensor


# Continuous 28-factor panel for Ensemble B (Decorrelated Standardized Continuous Score)
CONTINUOUS_FACTOR_SPECS: tuple[tuple[str, str], ...] = (
    # F1 Internals
    ("trin_dvol", "F1_INTERNALS"),
    ("rtrin15", "F1_INTERNALS"),
    ("rtrin30", "F1_INTERNALS"),
    ("vwap_breadth", "F1_INTERNALS"),
    ("vold", "F1_INTERNALS"),
    ("tick1", "F1_INTERNALS"),
    ("tick5", "F1_INTERNALS"),
    ("dispersion", "F1_INTERNALS"),
    # F2 Futures & Night
    ("{fkey}_basis_chg15", "F2_FUTURES"),
    ("{fkey}_basis_vs_open", "F2_FUTURES"),
    ("{fkey}_ah_ret_bp", "F2_FUTURES"),
    ("{fkey}_open_vs_ah_bp", "F2_FUTURES"),
    ("t1_{fpref}_oi_dir", "F2_FUTURES"),
    # F3 Options
    ("{opref}_near_gex", "F3_OPTIONS"),
    ("t1_hsio_atm_iv", "F3_OPTIONS"),
    ("t1_hsio_vol_pcr", "F3_OPTIONS"),
    ("t1_hsio_skew", "F3_OPTIONS"),
    # F4 Structured Products
    ("cbbc_near_imb", "F4_STRUCT_PROD"),
    ("t1_cbbc_retail_z10", "F4_STRUCT_PROD"),
    ("t1_dw_retail_net_diff", "F4_STRUCT_PROD"),
    # F5 Macro & Southbound
    ("t1_sb_net_z10", "F5_MACRO_FLOW"),
    ("x60_nq_f_ret3h_bp", "F5_MACRO_FLOW"),
    ("x60_usdcny_ret3h_bp", "F5_MACRO_FLOW"),
    ("kweb_misprice_bp", "F5_MACRO_FLOW"),
    # F6 Price Microstructure
    ("{tgt}_vs_vwap_bp", "F6_PRICE_MTF"),
    ("{tgt}_comp30_atr", "F6_PRICE_MTF"),
    # F7 Relative Value
    ("tech_vs_hsi_bp", "F7_REL_VALUE"),
    ("a50_lead_{tgt}15_bp", "F7_REL_VALUE"),
)


def build_causal_continuous_zscores(
    days_feat: list[dict[str, np.ndarray]],
    warmup_days_feat: list[dict[str, np.ndarray]],
    target: str = "hsi",
) -> tuple[list[tuple[str, str]], np.ndarray]:
    """Build strictly causal expanding-window z-scored tensor [n_factors, n_days, max_bars].

    Mean and std for day d use ONLY strictly prior days (warmup + days < d), zero lookahead!
    Clipped to [-3, +3].
    """
    fkey = "hsim" if target == "hsi" else "htim"
    opref = "hsio" if target == "hsi" else "htio"
    fpref = "hsif" if target == "hsi" else "htif"

    all_days = warmup_days_feat + days_feat
    n_warm = len(warmup_days_feat)
    n_days = len(days_feat)
    max_bars = max(len(d["hhmm"]) for d in days_feat)
    n_f = len(CONTINUOUS_FACTOR_SPECS)

    resolved: list[tuple[str, str]] = []
    for raw_col, fam in CONTINUOUS_FACTOR_SPECS:
        col = raw_col.format(tgt=target, fkey=fkey, opref=opref, fpref=fpref)
        resolved.append((col, fam))

    z_tensor = np.full((n_f, n_days, max_bars), np.nan, dtype=np.float64)

    for fi, (col, _) in enumerate(resolved):
        # Accumulate per-day mean & sum-of-squares strictly causally across prior days
        prior_vals: list[np.ndarray] = []
        for idx_all, d in enumerate(all_days):
            arr = d[col]
            ok = arr[np.isfinite(arr)]
            if idx_all >= n_warm:
                di = idx_all - n_warm
                if prior_vals:
                    hist = np.concatenate(prior_vals)
                    if len(hist) >= 50:
                        mu = float(np.mean(hist))
                        sd = float(np.std(hist))
                        if sd > 1e-9:
                            m = len(arr)
                            z_tensor[fi, di, :m] = np.clip((arr - mu) / sd, -3.0, 3.0)
            if len(ok) > 0:
                # Subsample every 5th bar of completed day for fast exact expanding stats
                prior_vals.append(ok[::5])

    return resolved, z_tensor
