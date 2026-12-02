"""Non-repainting HK session multi-TF intraday feature engine (5m/15m/30m/60m)."""
from __future__ import annotations

import math
from typing import Sequence

import numpy as np

INTRADAY_FIELDS: frozenset[str] = frozenset({
    *{f"m{tf}_{field}" for tf in (5, 15, 30, 60) for field in (
        "sweep_low", "sweep_high", "range_ratio", "prev_range_ratio",
        "lower_wick", "upper_wick", "pullback_up", "pullback_down", "obv_balance",
    )},
    "intra_or15_hi_dev", "intra_or15_lo_dev", "intra_pm_open_ret",
    "intra_am_high_dev", "intra_am_low_dev", "intra_vwap_cross",
    "intra_vwap_slope_5m", "intra_gap_fill", "intra_gap_pct", "intra_gap_max_fill",
    "m5_sweep_low_6", "m5_sweep_high_6",
    "intra_day_open", "intra_day_high", "intra_day_low", "intra_day_close",
    "intra_min_of_day", "intra_is_morning", "intra_ret_open", "intra_vwap_dev",
    "intra_rel_hsi", "intra_rel_hstech", "intra_vol_ratio_5m", "intra_range_pct",
    "intra_orb15_break", "intra_orb30_break", "intra_orb15_dist_hi", "intra_orb15_dist_lo",
    "intra_pos_in_day_range", "intra_pullback_from_hod", "intra_bounce_from_lod",
    "intra_vwap_reclaim", "intra_am_high_break", "intra_pm_vol_accel",
    "intra_close_rally_30m", "intra_hsi_ret", "intra_hstech_ret",
    "m5_closed", "m5_ret", "m5_ret_3", "m5_body_ratio", "m5_close_pos",
    "m5_vol_ratio", "m5_trend", "m5_break_high_6", "m5_break_low_6",
    "m5_vwap_above", "m5_pv_agree",
    "m15_closed", "m15_ret", "m15_ret_2", "m15_body_ratio", "m15_close_pos",
    "m15_vol_ratio", "m15_trend", "m15_break_high_4", "m15_break_low_4", "m15_pv_agree",
    "m30_closed", "m30_ret", "m30_body_ratio", "m30_close_pos", "m30_vol_ratio",
    "m30_trend", "m30_break_high_3", "m30_break_low_3",
    "m60_closed", "m60_ret", "m60_body_ratio", "m60_close_pos", "m60_vol_ratio", "m60_trend",
    "cov_5m_over_15m", "cov_5m_over_30m", "cov_5m_vs_30m_hi", "cov_5m_vs_30m_lo",
    "cov_5m_engulf_30m", "cov_15m_over_60m", "cov_15m_vs_60m_hi", "cov_15m_vs_60m_lo",
    "cov_5m_turn_count",
    # 1m causal microstructure fields (Signal Lab v3 short-term / minute-level)
    "m1_ret", "m1_ret_3", "m1_ret_5", "m1_vol_ratio_15", "m1_vol_ratio_30",
    "m1_body_ratio", "m1_close_pos", "m1_break_hi_15", "m1_break_lo_15",
    "m1_sweep_lo_15", "m1_sweep_hi_15", "m1_rel_hsi_5m", "m1_turnover_hkd",
})
# ---------------------------------------------------------------------------
# Non-repainting HK session multi-TF intraday feature engine (5m/15m/30m/60m)
# ---------------------------------------------------------------------------

def _hk_session_slot(hhmm: str) -> int:
    """Map HK OpenD end-stamped minute HH:MM to trading minute index 0..329:
    AM 09:31..12:00 -> 0..149 (150 bars); PM 13:01..16:00 -> 150..329 (180 bars).
    Opening auction 09:30 and outside-session bars return -1.
    """
    hh = int(hhmm[:2])
    mm = int(hhmm[3:5])
    total = hh * 60 + mm
    if 571 <= total <= 720:
        return total - 571
    if 781 <= total <= 960:
        return 150 + (total - 781)
    return -1


def compute_non_repainting_intraday_features(
    time_keys: Sequence[str],
    opens: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    volumes: np.ndarray,
    hsi_ret_open: np.ndarray | None = None,
    hstech_ret_open: np.ndarray | None = None,
    prev_close: float | None = None,
) -> dict[str, np.ndarray]:
    """Compute strictly causal, non-repainting 5m/15m/30m/60m closed bar features for one HK day.

    Invariant: for every index t, every returned feature depends ONLY on bars [0..t].
    Modifying bars [t+1..N-1] MUST produce bit-identical values at all indices <= t.
    """
    n = len(closes)
    if any(len(x) != n for x in (time_keys, opens, highs, lows, volumes)):
        raise ValueError("Intraday OHLCV and time arrays must have equal lengths")
    if any(x is not None and len(x) != n for x in (hsi_ret_open, hstech_ret_open)):
        raise ValueError("Benchmark return arrays must align with intraday bars")
    slots = np.array([_hk_session_slot(tk[11:16] if len(tk) >= 16 else tk[:5]) for tk in time_keys], dtype=np.int32)

    # Pre-allocate output arrays (all float64, initialized to 0.0)
    out: dict[str, np.ndarray] = {
        k: np.zeros(n, dtype=np.float64) for k in INTRADAY_FIELDS
    }
    if n == 0:
        return out

    day_open = float(opens[0]) if opens[0] > 0 else float(closes[0])
    cum_pv = 0.0
    cum_vol = 0.0
    day_high = -1e18
    day_low = 1e18
    orb15_high = -1e18
    orb15_low = 1e18
    orb30_high = -1e18
    orb30_low = 1e18
    am_vol_sum = 0.0
    am_bar_count = 0
    vwap_side_hist: list[int] = []  # -1 below vwap, +1 above vwap, 0 at vwap

    # Maintain closed higher-timeframe bar histories per timeframe (strictly causal)
    # Each closed bar tuple: (open, high, low, close, vol, vwap_at_close)
    tf_list = (5, 15, 30, 60)
    cur_bucket: dict[int, int] = {tf: -1 for tf in tf_list}
    bucket_counts = {tf: 0 for tf in tf_list}
    cur_bar: dict[int, list[float]] = {tf: [0.0, 0.0, 0.0, 0.0, 0.0] for tf in tf_list}
    closed_bars: dict[int, list[tuple[float, float, float, float, float]]] = {tf: [] for tf in tf_list}
    ema_fast: dict[int, float] = {tf: 0.0 for tf in tf_list}
    ema_slow: dict[int, float] = {tf: 0.0 for tf in tf_list}

    # Track last-closed snapshot values so non-boundary minutes carry forward strictly closed TF state
    last_tf_state: dict[int, dict[str, float]] = {
        5: {"ret": 0.0, "ret_3": 0.0, "body": 0.0, "cpos": 0.5, "vr": 0.0, "trend": 0.0, "bh6": 0.0, "bl6": 0.0, "pva": 0.0, "hi": 0.0, "lo": 0.0, "close": 0.0, "open": 0.0, "turn": 0.0},
        15: {"ret": 0.0, "ret_2": 0.0, "body": 0.0, "cpos": 0.5, "vr": 0.0, "trend": 0.0, "bh4": 0.0, "bl4": 0.0, "pva": 0.0, "hi": 0.0, "lo": 0.0, "close": 0.0, "open": 0.0},
        30: {"ret": 0.0, "body": 0.0, "cpos": 0.5, "vr": 0.0, "trend": 0.0, "bh3": 0.0, "bl3": 0.0, "hi": 0.0, "lo": 0.0, "close": 0.0, "open": 0.0},
        60: {"ret": 0.0, "body": 0.0, "cpos": 0.5, "vr": 0.0, "trend": 0.0, "hi": 0.0, "lo": 0.0, "close": 0.0, "open": 0.0},
    }

    vol_hist_1m: list[float] = []
    extra_fields = ("sweep_low", "sweep_high", "range_ratio", "prev_range_ratio",
                    "lower_wick", "upper_wick", "pullback_up", "pullback_down", "obv_balance")
    extra_state = {tf: {k: math.nan for k in extra_fields} for tf in tf_list}
    or_high, or_low = -math.inf, math.inf
    or_count = 0
    strict_sweep_low = math.nan
    strict_sweep_high = math.nan
    am_high, am_low = -math.inf, math.inf
    pm_open = math.nan
    vwap_history: list[tuple[int, float]] = []
    previous_vwap_dev = math.nan
    # Strictly causal 1m history of valid bars strictly prior to index i: (slot, h, l, c, v, hsi_r)
    valid_1m_hist: list[tuple[int, float, float, float, float, float]] = []
    for key in ("intra_or15_hi_dev", "intra_or15_lo_dev", "intra_pm_open_ret",
                "intra_am_high_dev", "intra_am_low_dev", "intra_vwap_slope_5m",
                "intra_gap_fill", "intra_gap_pct", "intra_gap_max_fill",
                "m5_sweep_low_6", "m5_sweep_high_6",
                "m1_ret", "m1_ret_3", "m1_ret_5", "m1_vol_ratio_15", "m1_vol_ratio_30",
                "m1_body_ratio", "m1_close_pos", "m1_break_hi_15", "m1_break_lo_15",
                "m1_sweep_lo_15", "m1_sweep_hi_15", "m1_rel_hsi_5m", "m1_turnover_hkd"):
        out[key].fill(math.nan)

    def _close_tf_bar(tf: int, bar: list[float]) -> None:
        nonlocal strict_sweep_low, strict_sweep_high
        bo, bh, bl, bc, bv = bar[0], bar[1], bar[2], bar[3], bar[4]
        hist = closed_bars[tf]
        # Compute volume ratio against prior closed bars of this TF
        prev_vols = [b[4] for b in hist[-15:]]
        if prev_vols:
            sv = sorted(prev_vols)
            m = len(sv)
            med_v = sv[m // 2] if m % 2 == 1 else 0.5 * (sv[m // 2 - 1] + sv[m // 2])
        else:
            med_v = bv
        vr = bv / max(1.0, med_v) if med_v > 0 else (1.0 if bv > 0 else 0.0)
        ret = (bc / bo - 1.0) if bo > 0 else 0.0
        rng = bh - bl
        body = abs(bc - bo) / rng if rng > 1e-12 else 0.0
        cpos = (bc - bl) / rng if rng > 1e-12 else 0.5

        if not hist:
            ema_fast[tf] = bc
            ema_slow[tf] = bc
        else:
            ema_fast[tf] = (2.0 / 6.0) * bc + (4.0 / 6.0) * ema_fast[tf]
            ema_slow[tf] = (2.0 / 11.0) * bc + (9.0 / 11.0) * ema_slow[tf]
        trend = 1.0 if (bc > ema_fast[tf] and ema_fast[tf] > ema_slow[tf]) else (
            -1.0 if (bc < ema_fast[tf] and ema_fast[tf] < ema_slow[tf]) else 0.0
        )

        st = last_tf_state[tf]
        st["ret"] = ret
        st["body"] = body
        st["cpos"] = cpos
        st["vr"] = vr
        st["trend"] = trend
        st["hi"] = bh
        st["lo"] = bl
        st["close"] = bc
        st["open"] = bo

        if tf == 5:
            st["ret_3"] = (bc / hist[-3][3] - 1.0) if len(hist) >= 3 and hist[-3][3] > 0 else ret
            prev_h = max((b[1] for b in hist[-6:]), default=bh)
            prev_l = min((b[2] for b in hist[-6:]), default=bl)
            st["bh6"] = 1.0 if (len(hist) >= 2 and bc > prev_h) else 0.0
            st["bl6"] = 1.0 if (len(hist) >= 2 and bc < prev_l) else 0.0
            st["pva"] = math.copysign(math.log1p(max(0.0, vr)), ret) if abs(ret) > 1e-9 else 0.0
            # Consecutive 5m direction count
            if ret > 0:
                st["turn"] = st["turn"] + 1.0 if st["turn"] > 0 else 1.0
            elif ret < 0:
                st["turn"] = st["turn"] - 1.0 if st["turn"] < 0 else -1.0
            else:
                st["turn"] = 0.0
        elif tf == 15:
            st["ret_2"] = (bc / hist[-2][3] - 1.0) if len(hist) >= 2 and hist[-2][3] > 0 else ret
            prev_h = max((b[1] for b in hist[-4:]), default=bh)
            prev_l = min((b[2] for b in hist[-4:]), default=bl)
            st["bh4"] = 1.0 if (len(hist) >= 2 and bc > prev_h) else 0.0
            st["bl4"] = 1.0 if (len(hist) >= 2 and bc < prev_l) else 0.0
            st["pva"] = math.copysign(math.log1p(max(0.0, vr)), ret) if abs(ret) > 1e-9 else 0.0
        elif tf == 30:
            prev_h = max((b[1] for b in hist[-3:]), default=bh)
            prev_l = min((b[2] for b in hist[-3:]), default=bl)
            st["bh3"] = 1.0 if (len(hist) >= 1 and bc > prev_h) else 0.0
            st["bl3"] = 1.0 if (len(hist) >= 1 and bc < prev_l) else 0.0

        ex = extra_state[tf]
        prior = hist[-6:]
        ranges = [b[1] - b[2] for b in prior]
        med_range = float(np.median(ranges)) if ranges else math.nan
        ex["prev_range_ratio"] = ex["range_ratio"]
        ex["range_ratio"] = rng / med_range if med_range > 0 else math.nan
        ex["lower_wick"] = (min(bo, bc) - bl) / rng if rng > 0 else 0.0
        ex["upper_wick"] = (bh - max(bo, bc)) / rng if rng > 0 else 0.0
        ex["sweep_low"] = float(bool(prior) and bl < min(b[2] for b in prior) < bc)
        ex["sweep_high"] = float(bool(prior) and bh > max(b[1] for b in prior) > bc)
        ex["pullback_up"] = float(len(hist) >= 2 and hist[-1][3] > hist[-2][3] and bc < bo and bv < hist[-1][4])
        ex["pullback_down"] = float(len(hist) >= 2 and hist[-1][3] < hist[-2][3] and bc > bo and bv < hist[-1][4])
        obv_bars = prior + [(bo, bh, bl, bc, bv)]
        signed = sum((1 if b[3] > a[3] else -1 if b[3] < a[3] else 0) * b[4]
                     for a, b in zip(obv_bars, obv_bars[1:]))
        obv_vol = sum(b[4] for b in obv_bars[1:])
        ex["obv_balance"] = signed / obv_vol if obv_vol > 0 else math.nan
        if tf == 5:
            strict_sweep_low = float(bl < min(b[2] for b in prior) < bc) if len(prior) == 6 else math.nan
            strict_sweep_high = float(bh > max(b[1] for b in prior) > bc) if len(prior) == 6 else math.nan
        hist.append((bo, bh, bl, bc, bv))

    for i in range(n):
        slot = int(slots[i])
        o = float(opens[i])
        h = float(highs[i])
        l = float(lows[i])
        c = float(closes[i])
        v = float(volumes[i])
        if slot < 0 or not all(math.isfinite(x) for x in (o, h, l, c, v)) or min(o, h, l, c) <= 0 or v < 0:
            for arr in out.values():
                arr[i] = math.nan
            # A missing/invalid minute cannot silently become a valid closed TF bar.
            for tf in tf_list:
                cur_bucket[tf] = -1
            continue

        if h > day_high:
            day_high = h
        if l < day_low:
            day_low = l
        if 0 <= slot < 15:
            if h > orb15_high:
                orb15_high = h
            if l < orb15_low:
                orb15_low = l
        if 0 <= slot < 30:
            if h > orb30_high:
                orb30_high = h
            if l < orb30_low:
                orb30_low = l
        if 0 <= slot < 150:
            if h > am_high:
                am_high = h
            if l < am_low:
                am_low = l
            am_vol_sum += v
            am_bar_count += 1
        cum_pv += c * v
        cum_vol += v
        vwap = (cum_pv / cum_vol) if cum_vol > 0 else math.nan
        vwap_side_now = (1 if c > vwap else (-1 if c < vwap else 0)) if math.isfinite(vwap) else 0
        recent_vwap_sides = vwap_side_hist[-15:]
        vwap_side_hist.append(vwap_side_now)

        vol_hist_1m.append(v)
        v5_now = sum(vol_hist_1m[-5:])
        v5_prev = vol_hist_1m[:-5]
        if len(v5_prev) >= 5:
            chunks = [sum(v5_prev[j:j + 5]) for j in range(max(0, len(v5_prev) - 45), len(v5_prev) - 4, 5)]
            chunks.sort()
            med_v5 = chunks[len(chunks) // 2] if chunks else v5_now
        else:
            med_v5 = v5_now

        # Determine session-aligned bucket for each TF (AM 0..149, PM 150..329)
        closed_flags = {5: 0.0, 15: 0.0, 30: 0.0, 60: 0.0}
        if slot >= 0:
            sess = 0 if slot < 150 else 1
            sess_off = slot if sess == 0 else (slot - 150)
            sess_len = 150 if sess == 0 else 180
            for tf in tf_list:
                b_id = sess * 1000 + (sess_off // tf)
                if cur_bucket[tf] != b_id:
                    # Incomplete buckets are discarded, never represented as a full bar.
                    cur_bucket[tf] = b_id
                    bucket_counts[tf] = 1
                    cur_bar[tf] = [o, h, l, c, v]
                else:
                    b = cur_bar[tf]
                    if h > b[1]:
                        b[1] = h
                    if l < b[2]:
                        b[2] = l
                    b[3] = c
                    b[4] += v
                    bucket_counts[tf] += 1

                # Exact bucket boundary close (strictly non-repainting!)
                is_bucket_end = ((sess_off + 1) % tf == 0) or (sess_off + 1 == sess_len)
                if is_bucket_end:
                    expected = min(tf, sess_len - (sess_off // tf) * tf)
                    if bucket_counts[tf] == expected:
                        _close_tf_bar(tf, cur_bar[tf])
                        closed_flags[tf] = 1.0
                    cur_bucket[tf] = -1

        out["intra_day_open"][i] = day_open
        out["intra_day_high"][i] = day_high
        out["intra_day_low"][i] = day_low
        out["intra_day_close"][i] = c
        ret_open = (c / day_open - 1.0) if day_open > 0 else 0.0
        hsi_r = float(hsi_ret_open[i]) if hsi_ret_open is not None else math.nan
        hst_r = float(hstech_ret_open[i]) if hstech_ret_open is not None else math.nan
        out["intra_min_of_day"][i] = float(max(0, slot))
        out["intra_is_morning"][i] = 1.0 if 0 <= slot < 150 else 0.0
        out["intra_ret_open"][i] = ret_open
        out["intra_vwap_dev"][i] = (c / vwap - 1.0) if vwap > 0 else math.nan
        out["intra_rel_hsi"][i] = ret_open - (float(hsi_ret_open[i]) if hsi_ret_open is not None else math.nan)
        out["intra_rel_hstech"][i] = ret_open - (float(hstech_ret_open[i]) if hstech_ret_open is not None else math.nan)
        out["intra_vol_ratio_5m"][i] = v5_now / max(1.0, med_v5)
        out["intra_range_pct"][i] = (day_high - day_low) / day_open if day_open > 0 else 0.0
        out["intra_hsi_ret"][i] = hsi_r
        out["intra_hstech_ret"][i] = hst_r
        day_rng = day_high - day_low
        out["intra_pos_in_day_range"][i] = (c - day_low) / day_rng if day_rng > 1e-12 else 0.5
        out["intra_pullback_from_hod"][i] = (c / day_high - 1.0) if day_high > 0 else 0.0
        out["intra_bounce_from_lod"][i] = (c / day_low - 1.0) if day_low > 0 and day_low < 1e17 else 0.0

        if slot >= 15 and orb15_high > 0 and 0.0 < orb15_low < 1e17:
            out["intra_orb15_break"][i] = 1.0 if c > orb15_high else (-1.0 if c < orb15_low else 0.0)
            out["intra_orb15_dist_hi"][i] = c / orb15_high - 1.0
            out["intra_orb15_dist_lo"][i] = c / orb15_low - 1.0
        if slot >= 30 and orb30_high > 0 and 0.0 < orb30_low < 1e17:
            out["intra_orb30_break"][i] = 1.0 if c > orb30_high else (-1.0 if c < orb30_low else 0.0)

        # VWAP sweep & reclaim (strictly causal: dipped below/above VWAP in prior 15m and now reclaimed)
        ref_o5 = float(opens[max(0, i - 4)])
        if vwap_side_now > 0 and (-1 in recent_vwap_sides) and c > ref_o5:
            out["intra_vwap_reclaim"][i] = 1.0
        elif vwap_side_now < 0 and (1 in recent_vwap_sides) and c < ref_o5:
            out["intra_vwap_reclaim"][i] = -1.0

        if slot >= 150 and am_high > 0 and am_low < 1e17:
            out["intra_am_high_break"][i] = 1.0 if c > am_high else (-1.0 if c < am_low else 0.0)
            am_avg_15m = (am_vol_sum / max(1, am_bar_count)) * 15.0
            pm_v15 = sum(vol_hist_1m[-15:])
            out["intra_pm_vol_accel"][i] = pm_v15 / max(1.0, am_avg_15m)

        c30 = float(closes[max(0, i - 30)])
        out["intra_close_rally_30m"][i] = (c / c30 - 1.0) if c30 > 0 else 0.0

        s5 = last_tf_state[5]
        s15 = last_tf_state[15]
        s30 = last_tf_state[30]
        s60 = last_tf_state[60]

        out["m5_closed"][i] = closed_flags[5]
        out["m5_ret"][i] = s5["ret"]
        out["m5_ret_3"][i] = s5["ret_3"]
        out["m5_body_ratio"][i] = s5["body"]
        out["m5_close_pos"][i] = s5["cpos"]
        out["m5_vol_ratio"][i] = s5["vr"]
        out["m5_trend"][i] = s5["trend"]
        out["m5_break_high_6"][i] = s5["bh6"]
        out["m5_break_low_6"][i] = s5["bl6"]
        out["m5_vwap_above"][i] = 1.0 if s5["close"] > vwap else (-1.0 if s5["close"] < vwap and s5["close"] > 0 else 0.0)
        out["m5_pv_agree"][i] = s5["pva"]

        out["m15_closed"][i] = closed_flags[15]
        out["m15_ret"][i] = s15["ret"]
        out["m15_ret_2"][i] = s15["ret_2"]
        out["m15_body_ratio"][i] = s15["body"]
        out["m15_close_pos"][i] = s15["cpos"]
        out["m15_vol_ratio"][i] = s15["vr"]
        out["m15_trend"][i] = s15["trend"]
        out["m15_break_high_4"][i] = s15["bh4"]
        out["m15_break_low_4"][i] = s15["bl4"]
        out["m15_pv_agree"][i] = s15["pva"]

        out["m30_closed"][i] = closed_flags[30]
        out["m30_ret"][i] = s30["ret"]
        out["m30_body_ratio"][i] = s30["body"]
        out["m30_close_pos"][i] = s30["cpos"]
        out["m30_vol_ratio"][i] = s30["vr"]
        out["m30_trend"][i] = s30["trend"]
        out["m30_break_high_3"][i] = s30["bh3"]
        out["m30_break_low_3"][i] = s30["bl3"]

        out["m60_closed"][i] = closed_flags[60]
        out["m60_ret"][i] = s60["ret"]
        out["m60_body_ratio"][i] = s60["body"]
        out["m60_close_pos"][i] = s60["cpos"]
        out["m60_vol_ratio"][i] = s60["vr"]
        out["m60_trend"][i] = s60["trend"]

        # Small-TF overriding Big-TF features (strictly closed bars only!)
        if s5["close"] > 0 and s15["hi"] > 0:
            if s15["ret"] < 0 and s5["close"] > s15["hi"]:
                out["cov_5m_over_15m"][i] = 1.0
            elif s15["ret"] > 0 and s5["close"] < s15["lo"]:
                out["cov_5m_over_15m"][i] = -1.0

        if s5["close"] > 0 and s30["hi"] > 0:
            out["cov_5m_vs_30m_hi"][i] = (s5["close"] / s30["hi"] - 1.0)
            out["cov_5m_vs_30m_lo"][i] = (s5["close"] / s30["lo"] - 1.0) if s30["lo"] > 0 else 0.0
            if s30["ret"] < 0 and s5["close"] > s30["hi"]:
                out["cov_5m_over_30m"][i] = 1.0
            elif s30["ret"] > 0 and s5["close"] < s30["lo"]:
                out["cov_5m_over_30m"][i] = -1.0
            if s30["ret"] < 0 and s5["close"] > s30["open"]:
                out["cov_5m_engulf_30m"][i] = 1.0
            elif s30["ret"] > 0 and s5["close"] < s30["open"]:
                out["cov_5m_engulf_30m"][i] = -1.0

        if s15["close"] > 0 and s60["hi"] > 0:
            out["cov_15m_vs_60m_hi"][i] = (s15["close"] / s60["hi"] - 1.0)
            out["cov_15m_vs_60m_lo"][i] = (s15["close"] / s60["lo"] - 1.0) if s60["lo"] > 0 else 0.0
            if s60["ret"] < 0 and s15["close"] > s60["hi"]:
                out["cov_15m_over_60m"][i] = 1.0
            elif s60["ret"] > 0 and s15["close"] < s60["lo"]:
                out["cov_15m_over_60m"][i] = -1.0

        out["cov_5m_turn_count"][i] = s5["turn"]
        out["m5_sweep_low_6"][i] = strict_sweep_low
        out["m5_sweep_high_6"][i] = strict_sweep_high
        for tf in tf_list:
            for key, value in extra_state[tf].items():
                out[f"m{tf}_{key}"][i] = value
        if slot < 15:
            or_high, or_low = max(or_high, h), min(or_low, l)
            or_count += 1
        if slot >= 14 and or_count == 15:
            out["intra_or15_hi_dev"][i] = c / or_high - 1.0
            out["intra_or15_lo_dev"][i] = c / or_low - 1.0
        if slot >= 150:
            if slot == 150:
                pm_open = o
            out["intra_pm_open_ret"][i] = c / pm_open - 1.0
            if math.isfinite(am_high):
                out["intra_am_high_dev"][i] = c / am_high - 1.0
                out["intra_am_low_dev"][i] = c / am_low - 1.0
        dev = out["intra_vwap_dev"][i]
        out["intra_vwap_cross"][i] = (1.0 if dev > 0 and previous_vwap_dev <= 0 else
                                              -1.0 if dev < 0 and previous_vwap_dev >= 0 else 0.0)
        previous_vwap_dev = dev
        if len(vwap_history) >= 5 and vwap_history[-5][0] == slot - 5 and vwap_history[-5][1] > 0:
            out["intra_vwap_slope_5m"][i] = vwap / vwap_history[-5][1] - 1.0
        vwap_history.append((slot, vwap))
        if prev_close is not None and math.isfinite(prev_close) and prev_close > 0:
            gap = day_open / prev_close - 1.0
            out["intra_gap_pct"][i] = gap
            out["intra_gap_fill"][i] = (day_open - c) / (day_open - prev_close) if gap else math.nan
            gap_extreme = day_low if gap > 0 else day_high
            out["intra_gap_max_fill"][i] = (day_open - gap_extreme) / (day_open - prev_close) if gap else math.nan

        # Strictly causal 1m microstructure features (uses ONLY valid_1m_hist strictly prior to bar i)
        bar_rng = h - l
        out["m1_body_ratio"][i] = (c - o) / bar_rng if bar_rng > 1e-12 else 0.0
        out["m1_close_pos"][i] = (c - l) / bar_rng if bar_rng > 1e-12 else 0.5
        out["m1_turnover_hkd"][i] = c * v
        cur_hsi = float(hsi_ret_open[i]) if hsi_ret_open is not None else math.nan
        if not valid_1m_hist:
            out["m1_ret"][i] = (c / o - 1.0) if o > 0 else math.nan
        else:
            if valid_1m_hist[-1][0] == slot - 1 and valid_1m_hist[-1][3] > 0:
                out["m1_ret"][i] = c / valid_1m_hist[-1][3] - 1.0
            if len(valid_1m_hist) >= 3 and valid_1m_hist[-3][0] == slot - 3 and valid_1m_hist[-3][3] > 0:
                out["m1_ret_3"][i] = c / valid_1m_hist[-3][3] - 1.0
            if len(valid_1m_hist) >= 5 and valid_1m_hist[-5][0] == slot - 5 and valid_1m_hist[-5][3] > 0:
                r5_stk = c / valid_1m_hist[-5][3] - 1.0
                out["m1_ret_5"][i] = r5_stk
                prev_hsi5 = valid_1m_hist[-5][5]
                if math.isfinite(cur_hsi) and math.isfinite(prev_hsi5) and (1.0 + prev_hsi5) > 1e-9:
                    r5_hsi = (1.0 + cur_hsi) / (1.0 + prev_hsi5) - 1.0
                    out["m1_rel_hsi_5m"][i] = r5_stk - r5_hsi
            if len(valid_1m_hist) >= 5:
                v15 = sorted(x[4] for x in valid_1m_hist[-15:])
                m15 = len(v15)
                med15 = v15[m15 // 2] if m15 % 2 == 1 else 0.5 * (v15[m15 // 2 - 1] + v15[m15 // 2])
                out["m1_vol_ratio_15"][i] = v / max(1.0, med15)
            if len(valid_1m_hist) >= 10:
                v30 = sorted(x[4] for x in valid_1m_hist[-30:])
                m30 = len(v30)
                med30 = v30[m30 // 2] if m30 % 2 == 1 else 0.5 * (v30[m30 // 2 - 1] + v30[m30 // 2])
                out["m1_vol_ratio_30"][i] = v / max(1.0, med30)
            if len(valid_1m_hist) >= 15:
                p15 = valid_1m_hist[-15:]
                hi15 = max(x[1] for x in p15)
                lo15 = min(x[2] for x in p15)
                out["m1_break_hi_15"][i] = 1.0 if c > hi15 else 0.0
                out["m1_break_lo_15"][i] = 1.0 if c < lo15 else 0.0
                out["m1_sweep_lo_15"][i] = 1.0 if (l < lo15 and c > lo15) else 0.0
                out["m1_sweep_hi_15"][i] = 1.0 if (h > hi15 and c < hi15) else 0.0
        valid_1m_hist.append((slot, h, l, c, v, cur_hsi))

    return out

