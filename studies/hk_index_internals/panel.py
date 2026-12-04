"""Memory-safe streaming builder for HK index minute-level Market Internals panel.

Streams one constituent 1m file at a time (< 60 MB peak RSS) over
data/hk-options-universe-v1 to compute strictly causal per-minute internals:
- Classic & dollar-volume TRIN (Arms Index, prev_close & open anchored)
- Rolling 15m / 30m incremental TRIN & VOLD
- ADD (Advance-Decline count & ratio), VOLD (Advancing/Declining turnover)
- 1m / 5m TICK (synchronized basket impulse)
- VWAP breadth (% of constituents above own intraday VWAP)
- Intraday New-High / New-Low breadth
- Equal-weight return, dispersion, and index-vs-EW spread
- Cross-market A-share 1m ETFs (HK.02822 A50, HK.03188 CSI300)
- T-1 HKEX option breadth & 2800 ETF option crowding (strictly < trade_date)
- Parallel Top-30 warmup-selected liquid subset for live-subscription validation
"""
from __future__ import annotations

import csv
import gzip
import json
from pathlib import Path
from typing import Any

import numpy as np

DEFAULT_DATA_DIR = Path("data/hk-options-universe-v1")
DEFAULT_CACHE_PATH = Path(".cache/hk_index_internals/panel_v1.npz")
DEFAULT_META_PATH = Path(".cache/hk_index_internals/panel_v1_meta.json")

# Time splits (aligned with Signal Lab v3)
WARMUP_END = "2025-11-28"
DEV_START = "2025-12-01"
DEV_END = "2026-06-15"
EMBARGO_START = "2026-06-16"
EMBARGO_END = "2026-06-30"
SEALED_START = "2026-07-01"

# Index/sector ETFs excluded from the stock breadth universe
EXCLUDED_ETFS = frozenset({
    "HK.02800",  # Tracker Fund (HSI)
    "HK.02822",  # CSOP A50
    "HK.02823",  # iShares A50
    "HK.02828",  # HSCEI ETF
    "HK.03033",  # CSOP HSTECH
    "HK.03188",  # ChinaAMC CSI300
})

TARGET_SERIES = {
    "hsi": ("index", "HK.800000_1m.csv.gz", "HK.800000_daily.csv.gz"),
    "hstech": ("index", "HK.800700_1m.csv.gz", "HK.800700_daily.csv.gz"),
    "etf2800": ("bars_1m", "HK.02800.csv.gz", "HK.02800.csv.gz"),
    "etf3033": ("bars_1m", "HK.03033.csv.gz", "HK.03033.csv.gz"),
    "a50": ("bars_1m", "HK.02822.csv.gz", "HK.02822.csv.gz"),
    "csi300": ("bars_1m", "HK.03188.csv.gz", "HK.03188.csv.gz"),
}


def _open_csv(path: Path):
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", newline="")
    return path.open("r", encoding="utf-8", newline="")


def _read_daily_prev_close(path: Path) -> dict[str, float]:
    """Return mapping trade_date -> strictly prior trading day's close."""
    if not path.exists():
        return {}
    rows: list[tuple[str, float]] = []
    with _open_csv(path) as f:
        reader = csv.DictReader(f)
        for r in reader:
            d = (r.get("time_key") or r.get("date") or "")[:10]
            try:
                c = float(r["close"])
            except (KeyError, TypeError, ValueError):
                continue
            if d and c > 0:
                rows.append((d, c))
    rows.sort(key=lambda x: x[0])
    out: dict[str, float] = {}
    for i in range(1, len(rows)):
        out[rows[i][0]] = rows[i - 1][1]
    return out


def _read_warmup_turnover(daily_path: Path, warmup_end: str = WARMUP_END) -> float:
    """Compute median daily HKD turnover strictly during warmup (<= warmup_end)."""
    if not daily_path.exists():
        return 0.0
    vals: list[float] = []
    with _open_csv(daily_path) as f:
        reader = csv.DictReader(f)
        for r in reader:
            d = (r.get("time_key") or r.get("date") or "")[:10]
            if not d or d < "2025-10-01" or d > warmup_end:
                continue
            try:
                c = float(r["close"])
                v = float(r["volume"])
            except (KeyError, TypeError, ValueError):
                continue
            if c > 0 and v > 0:
                vals.append(c * v)
    return float(np.median(vals)) if vals else 0.0


def _load_master_calendar(data_dir: Path) -> tuple[list[str], dict[str, int], np.ndarray, np.ndarray, np.ndarray, list[str], np.ndarray, np.ndarray]:
    """Load canonical 1m timestamps from HK.800000_1m.csv.gz."""
    hsi_path = data_dir / "index" / "HK.800000_1m.csv.gz"
    time_keys: list[str] = []
    with _open_csv(hsi_path) as f:
        reader = csv.DictReader(f)
        for r in reader:
            tk = r["time_key"].strip()
            if len(tk) >= 16:
                time_keys.append(tk)
    # Deduplicate preserving chronological order
    seen: set[str] = set()
    uniq: list[str] = []
    for tk in sorted(time_keys):
        if tk not in seen:
            seen.add(tk)
            uniq.append(tk)

    n = len(uniq)
    tk_to_idx = {tk: i for i, tk in enumerate(uniq)}
    hhmm = np.empty(n, dtype=np.int32)
    day_id = np.empty(n, dtype=np.int32)
    bar_in_day = np.empty(n, dtype=np.int32)

    dates: list[str] = []
    day_starts: list[int] = []
    day_ends: list[int] = []
    cur_d = ""
    cur_did = -1
    b_idx = 0
    for i, tk in enumerate(uniq):
        d = tk[:10]
        if d != cur_d:
            if cur_did >= 0:
                day_ends.append(i)
            cur_d = d
            cur_did += 1
            dates.append(d)
            day_starts.append(i)
            b_idx = 0
        day_id[i] = cur_did
        bar_in_day[i] = b_idx
        hhmm[i] = int(tk[11:13]) * 100 + int(tk[14:16])
        b_idx += 1
    if cur_did >= 0:
        day_ends.append(n)

    return (
        uniq,
        tk_to_idx,
        hhmm,
        day_id,
        bar_in_day,
        dates,
        np.array(day_starts, dtype=np.int32),
        np.array(day_ends, dtype=np.int32),
    )


def _load_aligned_1m(
    path: Path,
    tk_to_idx: dict[str, int],
    n: int,
    day_starts: np.ndarray,
    day_ends: np.ndarray,
    ffill_close: bool = True,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Load 1m OHLCV aligned to master calendar; strictly same-day causal forward-fill."""
    op = np.full(n, np.nan, dtype=np.float64)
    hi = np.full(n, np.nan, dtype=np.float64)
    lo = np.full(n, np.nan, dtype=np.float64)
    cl = np.full(n, np.nan, dtype=np.float64)
    vol = np.zeros(n, dtype=np.float64)
    has_bar = np.zeros(n, dtype=np.bool_)

    with _open_csv(path) as f:
        reader = csv.DictReader(f)
        for r in reader:
            idx = tk_to_idx.get(r["time_key"].strip())
            if idx is None:
                continue
            try:
                o = float(r["open"])
                h = float(r["high"])
                l = float(r["low"])
                c = float(r["close"])
                v = float(r.get("volume") or 0.0)
            except (KeyError, TypeError, ValueError):
                continue
            if c <= 0 or o <= 0:
                continue
            op[idx] = o
            hi[idx] = h
            lo[idx] = l
            cl[idx] = c
            vol[idx] = max(v, 0.0)
            has_bar[idx] = True

    if ffill_close:
        for s, e in zip(day_starts, day_ends):
            last_c = np.nan
            for i in range(s, e):
                if has_bar[i]:
                    last_c = cl[i]
                elif not np.isnan(last_c):
                    op[i] = hi[i] = lo[i] = cl[i] = last_c
                    vol[i] = 0.0

    return op, hi, lo, cl, vol, has_bar


def _compute_series_derived(
    op: np.ndarray,
    hi: np.ndarray,
    lo: np.ndarray,
    cl: np.ndarray,
    vol: np.ndarray,
    dates: list[str],
    day_starts: np.ndarray,
    day_ends: np.ndarray,
    daily_prev_map: dict[str, float],
) -> dict[str, np.ndarray]:
    """Compute strictly causal prev_close, day_open, intraday TWAP/VWAP, and ATR."""
    n = len(cl)
    prev_close = np.full(n, np.nan, dtype=np.float64)
    day_open = np.full(n, np.nan, dtype=np.float64)
    vwap = np.full(n, np.nan, dtype=np.float64)
    day_atr14 = np.full(n, np.nan, dtype=np.float64)

    n_days = len(dates)
    d_high = np.full(n_days, np.nan, dtype=np.float64)
    d_low = np.full(n_days, np.nan, dtype=np.float64)
    d_close = np.full(n_days, np.nan, dtype=np.float64)

    for di, (s, e) in enumerate(zip(day_starts, day_ends)):
        d = dates[di]
        pc = daily_prev_map.get(d, np.nan)
        if np.isnan(pc) and di > 0 and not np.isnan(d_close[di - 1]):
            pc = d_close[di - 1]
        prev_close[s:e] = pc

        valid = ~np.isnan(cl[s:e])
        if not np.any(valid):
            continue
        first_rel = int(np.argmax(valid))
        do = op[s + first_rel]
        day_open[s + first_rel : e] = do

        # Record day H/L/C for strictly future days' ATR14
        sl_h = hi[s:e]
        sl_l = lo[s:e]
        sl_c = cl[s:e]
        d_high[di] = float(np.nanmax(sl_h))
        d_low[di] = float(np.nanmin(sl_l))
        last_rel = len(sl_c) - 1 - int(np.argmax(valid[::-1]))
        d_close[di] = float(sl_c[last_rel])

        # Causal intraday VWAP (fall back to typical-price TWAP when volume == 0)
        tp = (sl_h + sl_l + sl_c) / 3.0
        sl_v = vol[s:e]
        if float(np.nansum(sl_v)) > 0:
            cum_v = np.cumsum(np.where(valid, sl_v, 0.0))
            cum_pv = np.cumsum(np.where(valid, tp * sl_v, 0.0))
            with np.errstate(divide="ignore", invalid="ignore"):
                v_arr = np.where(cum_v > 0, cum_pv / cum_v, np.nan)
            # Fill early zero-volume bars with causal running TWAP
            cum_n = np.cumsum(valid.astype(np.float64))
            cum_tp = np.cumsum(np.where(valid, tp, 0.0))
            twap = np.where(cum_n > 0, cum_tp / cum_n, np.nan)
            vwap[s:e] = np.where(~np.isnan(v_arr), v_arr, twap)
        else:
            cum_n = np.cumsum(valid.astype(np.float64))
            cum_tp = np.cumsum(np.where(valid, tp, 0.0))
            vwap[s:e] = np.where(cum_n > 0, cum_tp / cum_n, np.nan)

    # True rolling 14-day ATR strictly using days < di (zero EMA shortcut)
    tr_days = np.full(n_days, np.nan, dtype=np.float64)
    for di in range(n_days):
        if np.isnan(d_high[di]) or np.isnan(d_low[di]):
            continue
        pc = d_close[di - 1] if (di > 0 and not np.isnan(d_close[di - 1])) else daily_prev_map.get(dates[di], np.nan)
        if np.isnan(pc):
            tr_days[di] = d_high[di] - d_low[di]
        else:
            tr_days[di] = max(d_high[di] - d_low[di], abs(d_high[di] - pc), abs(d_low[di] - pc))
    for di, (s, e) in enumerate(zip(day_starts, day_ends)):
        lo_d = max(0, di - 14)
        hist = tr_days[lo_d:di]
        hist = hist[~np.isnan(hist)]
        if len(hist) >= 5:
            day_atr14[s:e] = float(np.mean(hist))

    return {
        "open": op,
        "high": hi,
        "low": lo,
        "close": cl,
        "volume": vol,
        "prev_close": prev_close,
        "day_open": day_open,
        "vwap": vwap,
        "day_atr14": day_atr14,
    }


def _empty_internals_bucket(n: int) -> dict[str, np.ndarray]:
    keys = (
        "adv_cnt", "dec_cnt", "valid_cnt",
        "adv_vol", "dec_vol", "adv_dvol", "dec_dvol",
        "oadv_cnt", "odec_cnt", "oadv_dvol", "odec_dvol",
        "r15_adv_cnt", "r15_dec_cnt", "r15_adv_dvol", "r15_dec_dvol",
        "r30_adv_cnt", "r30_dec_cnt", "r30_adv_dvol", "r30_dec_dvol",
        "tick1_up", "tick1_dn", "tick1_valid", "tick1_dvol_up", "tick1_dvol_dn",
        "tick5_up", "tick5_dn", "tick5_valid",
        "above_vwap_cnt", "vwap_valid_cnt",
        "nh_cnt", "nl_cnt",
        "ew_open_ret_sum", "ew_open_ret_sq_sum", "ew_open_cnt",
        "ew_prev_ret_sum", "ew_prev_cnt",
    )
    return {k: np.zeros(n, dtype=np.float64) for k in keys}


def _accumulate_stock_into_buckets(
    op: np.ndarray,
    hi: np.ndarray,
    lo: np.ndarray,
    cl: np.ndarray,
    vol: np.ndarray,
    has_bar: np.ndarray,
    dates: list[str],
    day_starts: np.ndarray,
    day_ends: np.ndarray,
    daily_prev_map: dict[str, float],
    buckets: list[dict[str, np.ndarray]],
) -> None:
    """Accumulate one stock's strictly causal intraday contributions into buckets."""
    last_day_close = np.nan
    for di, (s, e) in enumerate(zip(day_starts, day_ends)):
        d = dates[di]
        sl_o = op[s:e]
        sl_h = hi[s:e]
        sl_l = lo[s:e]
        sl_c = cl[s:e]
        sl_v = vol[s:e]
        sl_hb = has_bar[s:e]
        m = e - s

        valid = ~np.isnan(sl_c) & (sl_c > 0)
        if not np.any(valid):
            continue

        pc = daily_prev_map.get(d, np.nan)
        if np.isnan(pc):
            pc = last_day_close

        first_rel = int(np.argmax(valid))
        do = float(sl_o[first_rel])
        last_rel = m - 1 - int(np.argmax(valid[::-1]))
        last_day_close = float(sl_c[last_rel])

        dvol_bar = np.where(valid, sl_c * sl_v, 0.0)
        vol_bar = np.where(valid, sl_v, 0.0)
        cum_vol = np.cumsum(vol_bar)
        cum_dvol = np.cumsum(dvol_bar)

        # Rolling 15m and 30m exact window dollar volume (zero EMA)
        dvol15 = cum_dvol.copy()
        if m > 15:
            dvol15[15:] = cum_dvol[15:] - cum_dvol[:-15]
        dvol30 = cum_dvol.copy()
        if m > 30:
            dvol30[30:] = cum_dvol[30:] - cum_dvol[:-30]

        # Classic prev_close internals
        has_pc = valid & (not np.isnan(pc) and pc > 0)
        if not np.isnan(pc) and pc > 0:
            adv = valid & (sl_c > pc)
            dec = valid & (sl_c < pc)
            ret_prev = np.where(valid, sl_c / pc - 1.0, 0.0)
        else:
            adv = np.zeros(m, dtype=np.bool_)
            dec = np.zeros(m, dtype=np.bool_)
            ret_prev = np.zeros(m, dtype=np.float64)

        # Open-anchored internals (strips overnight gap)
        oadv = valid & (sl_c > do)
        odec = valid & (sl_c < do)
        ret_open = np.where(valid, sl_c / do - 1.0, 0.0)
        # Clip crazy single-stock data glitches only above +/- 80% for EW mean stability
        ret_open_c = np.clip(ret_open, -0.80, 0.80)
        ret_prev_c = np.clip(ret_prev, -0.80, 0.80)

        # Rolling 15m / 30m return direction
        r15_adv = np.zeros(m, dtype=np.bool_)
        r15_dec = np.zeros(m, dtype=np.bool_)
        if m > 15:
            v15 = valid[15:] & valid[:-15]
            r15_adv[15:] = v15 & (sl_c[15:] > sl_c[:-15])
            r15_dec[15:] = v15 & (sl_c[15:] < sl_c[:-15])

        r30_adv = np.zeros(m, dtype=np.bool_)
        r30_dec = np.zeros(m, dtype=np.bool_)
        if m > 30:
            v30 = valid[30:] & valid[:-30]
            r30_adv[30:] = v30 & (sl_c[30:] > sl_c[:-30])
            r30_dec[30:] = v30 & (sl_c[30:] < sl_c[:-30])

        # 1m and 5m TICK (strictly same-day)
        t1_up = np.zeros(m, dtype=np.bool_)
        t1_dn = np.zeros(m, dtype=np.bool_)
        t1_val = np.zeros(m, dtype=np.bool_)
        if m > 1:
            v1 = valid[1:] & valid[:-1]
            t1_val[1:] = v1
            t1_up[1:] = v1 & (sl_c[1:] > sl_c[:-1])
            t1_dn[1:] = v1 & (sl_c[1:] < sl_c[:-1])

        t5_up = np.zeros(m, dtype=np.bool_)
        t5_dn = np.zeros(m, dtype=np.bool_)
        t5_val = np.zeros(m, dtype=np.bool_)
        if m > 5:
            v5 = valid[5:] & valid[:-5]
            t5_val[5:] = v5
            t5_up[5:] = v5 & (sl_c[5:] > sl_c[:-5])
            t5_dn[5:] = v5 & (sl_c[5:] < sl_c[:-5])

        # Causal intraday VWAP
        tp = np.where(valid, (sl_h + sl_l + sl_c) / 3.0, 0.0)
        cum_pv = np.cumsum(tp * vol_bar)
        vwap_ok = valid & (cum_vol > 0)
        with np.errstate(divide="ignore", invalid="ignore"):
            stock_vwap = np.where(vwap_ok, cum_pv / cum_vol, np.nan)
        above_vwap = vwap_ok & (sl_c > stock_vwap)

        # Intraday New High / New Low (strictly breaking cumulative prior high/low after 15m)
        nh = np.zeros(m, dtype=np.bool_)
        nl = np.zeros(m, dtype=np.bool_)
        if m > 15:
            h_fill = np.where(valid, sl_h, -np.inf)
            l_fill = np.where(valid, sl_l, np.inf)
            run_h = np.maximum.accumulate(h_fill)
            run_l = np.minimum.accumulate(l_fill)
            nh[15:] = sl_hb[15:] & (sl_h[15:] > run_h[14:-1]) & np.isfinite(run_h[14:-1])
            nl[15:] = sl_hb[15:] & (sl_l[15:] < run_l[14:-1]) & np.isfinite(run_l[14:-1])

        for b in buckets:
            b["valid_cnt"][s:e] += has_pc.astype(np.float64)
            b["adv_cnt"][s:e] += adv.astype(np.float64)
            b["dec_cnt"][s:e] += dec.astype(np.float64)
            b["adv_vol"][s:e] += np.where(adv, cum_vol, 0.0)
            b["dec_vol"][s:e] += np.where(dec, cum_vol, 0.0)
            b["adv_dvol"][s:e] += np.where(adv, cum_dvol, 0.0)
            b["dec_dvol"][s:e] += np.where(dec, cum_dvol, 0.0)

            b["oadv_cnt"][s:e] += oadv.astype(np.float64)
            b["odec_cnt"][s:e] += odec.astype(np.float64)
            b["oadv_dvol"][s:e] += np.where(oadv, cum_dvol, 0.0)
            b["odec_dvol"][s:e] += np.where(odec, cum_dvol, 0.0)

            b["r15_adv_cnt"][s:e] += r15_adv.astype(np.float64)
            b["r15_dec_cnt"][s:e] += r15_dec.astype(np.float64)
            b["r15_adv_dvol"][s:e] += np.where(r15_adv, dvol15, 0.0)
            b["r15_dec_dvol"][s:e] += np.where(r15_dec, dvol15, 0.0)

            b["r30_adv_cnt"][s:e] += r30_adv.astype(np.float64)
            b["r30_dec_cnt"][s:e] += r30_dec.astype(np.float64)
            b["r30_adv_dvol"][s:e] += np.where(r30_adv, dvol30, 0.0)
            b["r30_dec_dvol"][s:e] += np.where(r30_dec, dvol30, 0.0)

            b["tick1_up"][s:e] += t1_up.astype(np.float64)
            b["tick1_dn"][s:e] += t1_dn.astype(np.float64)
            b["tick1_valid"][s:e] += t1_val.astype(np.float64)
            b["tick1_dvol_up"][s:e] += np.where(t1_up, dvol_bar, 0.0)
            b["tick1_dvol_dn"][s:e] += np.where(t1_dn, dvol_bar, 0.0)

            b["tick5_up"][s:e] += t5_up.astype(np.float64)
            b["tick5_dn"][s:e] += t5_dn.astype(np.float64)
            b["tick5_valid"][s:e] += t5_val.astype(np.float64)

            b["above_vwap_cnt"][s:e] += above_vwap.astype(np.float64)
            b["vwap_valid_cnt"][s:e] += vwap_ok.astype(np.float64)
            b["nh_cnt"][s:e] += nh.astype(np.float64)
            b["nl_cnt"][s:e] += nl.astype(np.float64)

            b["ew_open_ret_sum"][s:e] += np.where(valid, ret_open_c, 0.0)
            b["ew_open_ret_sq_sum"][s:e] += np.where(valid, ret_open_c * ret_open_c, 0.0)
            b["ew_open_cnt"][s:e] += valid.astype(np.float64)
            b["ew_prev_ret_sum"][s:e] += np.where(has_pc, ret_prev_c, 0.0)
            b["ew_prev_cnt"][s:e] += has_pc.astype(np.float64)


def _compute_t1_option_features(
    data_dir: Path,
    dates: list[str],
    day_starts: np.ndarray,
    day_ends: np.ndarray,
    n: int,
) -> dict[str, np.ndarray]:
    """Build strictly T-1 (< trade_date) HKEX option breadth & 2800 ETF crowding features."""
    dqe_path = data_dir / "hkex_otm_daily_all.json.gz"
    out = {
        "t1_mkt_call_crowd_frac": np.full(n, np.nan, dtype=np.float64),
        "t1_mkt_put_crowd_frac": np.full(n, np.nan, dtype=np.float64),
        "t1_mkt_cp_z15": np.full(n, np.nan, dtype=np.float64),
        "t1_2800_cp_ratio": np.full(n, np.nan, dtype=np.float64),
        "t1_has_1dte": np.zeros(n, dtype=np.float64),
    }
    if not dqe_path.exists():
        return out

    with gzip.open(dqe_path, "rt", encoding="utf-8") as f:
        dqe: dict[str, dict[str, dict[str, Any]]] = json.load(f)

    # Aggregate by HKEX date first
    by_date_call_crowd: dict[str, list[int]] = {}
    by_date_put_crowd: dict[str, list[int]] = {}
    by_date_cv: dict[str, float] = {}
    by_date_pv: dict[str, float] = {}
    by_date_1dte: dict[str, list[int]] = {}
    etf2800_by_date: dict[str, float] = {}

    for sym, dm in dqe.items():
        if not isinstance(dm, dict):
            continue
        for dt, rec in dm.items():
            cv = float(rec.get("otm_cv") or 0.0)
            pv = float(rec.get("otm_pv") or 0.0)
            tot = cv + pv
            if sym == "HK.02800" and tot >= 20:
                etf2800_by_date[dt] = cv / tot
            if sym in EXCLUDED_ETFS:
                continue
            by_date_cv[dt] = by_date_cv.get(dt, 0.0) + cv
            by_date_pv[dt] = by_date_pv.get(dt, 0.0) + pv
            by_date_1dte.setdefault(dt, []).append(int(rec.get("has_1dte") or 0))
            if tot >= 50:
                frac = cv / tot
                by_date_call_crowd.setdefault(dt, []).append(1 if frac >= 0.65 else 0)
                by_date_put_crowd.setdefault(dt, []).append(1 if frac <= 0.35 else 0)

    dqe_dates = sorted(by_date_cv.keys())
    log_cp = {dt: float(np.log((by_date_cv[dt] + 1.0) / (by_date_pv[dt] + 1.0))) for dt in dqe_dates}

    # Strictly map each trading day d to the latest dqe_date < d (true T-1)
    for di, (s, e) in enumerate(zip(day_starts, day_ends)):
        d = dates[di]
        prior = [dt for dt in dqe_dates if dt < d]
        if not prior:
            continue
        t1 = prior[-1]
        cc = by_date_call_crowd.get(t1)
        pc = by_date_put_crowd.get(t1)
        if cc:
            out["t1_mkt_call_crowd_frac"][s:e] = float(np.mean(cc))
        if pc:
            out["t1_mkt_put_crowd_frac"][s:e] = float(np.mean(pc))
        if t1 in etf2800_by_date:
            out["t1_2800_cp_ratio"][s:e] = etf2800_by_date[t1]
        d1 = by_date_1dte.get(t1)
        if d1 and float(np.mean(d1)) >= 0.30:
            out["t1_has_1dte"][s:e] = 1.0
        # Trailing 15-session z-score strictly using dates <= t1 (< d)
        if len(prior) >= 16:
            hist = np.array([log_cp[x] for x in prior[-16:-1]], dtype=np.float64)
            sd = float(np.std(hist))
            if sd > 1e-9:
                out["t1_mkt_cp_z15"][s:e] = (log_cp[t1] - float(np.mean(hist))) / sd

    return out


def derive_internals_ratios(bucket: dict[str, np.ndarray], prefix: str = "") -> dict[str, np.ndarray]:
    """Compute clean ratios (TRIN, VOLD, ADD, TICK, VWAP breadth, EW return, dispersion)."""
    eps = 1e-9

    def _safe_trin(adv_c, dec_c, adv_v, dec_v, min_cnt=10.0):
        ok = (adv_c >= min_cnt) & (dec_c >= min_cnt) & (adv_v > 0) & (dec_v > 0)
        with np.errstate(divide="ignore", invalid="ignore"):
            val = (adv_c / np.maximum(dec_c, eps)) / (adv_v / np.maximum(dec_v, eps))
        return np.where(ok, np.clip(val, 0.05, 20.0), np.nan)

    def _safe_ratio(num, den, min_den=1.0):
        ok = (num >= 0) & (den >= min_den)
        with np.errstate(divide="ignore", invalid="ignore"):
            val = num / np.maximum(den, eps)
        return np.where(ok, np.clip(val, 0.02, 50.0), np.nan)

    valid = np.maximum(bucket["valid_cnt"], 1.0)
    ew_cnt = np.maximum(bucket["ew_open_cnt"], 1.0)
    ew_open_mean = np.where(bucket["ew_open_cnt"] >= 20, bucket["ew_open_ret_sum"] / ew_cnt, np.nan)
    ew_open_var = np.where(
        bucket["ew_open_cnt"] >= 20,
        np.maximum(0.0, bucket["ew_open_ret_sq_sum"] / ew_cnt - np.nan_to_num(ew_open_mean) ** 2),
        np.nan,
    )
    ew_prev_mean = np.where(bucket["ew_prev_cnt"] >= 20, bucket["ew_prev_ret_sum"] / np.maximum(bucket["ew_prev_cnt"], 1.0), np.nan)

    out = {
        "trin_dvol": _safe_trin(bucket["adv_cnt"], bucket["dec_cnt"], bucket["adv_dvol"], bucket["dec_dvol"], min_cnt=5.0),
        "trin_vol": _safe_trin(bucket["adv_cnt"], bucket["dec_cnt"], bucket["adv_vol"], bucket["dec_vol"], min_cnt=5.0),
        "trin_open": _safe_trin(bucket["oadv_cnt"], bucket["odec_cnt"], bucket["oadv_dvol"], bucket["odec_dvol"], min_cnt=5.0),
        "rtrin15": _safe_trin(bucket["r15_adv_cnt"], bucket["r15_dec_cnt"], bucket["r15_adv_dvol"], bucket["r15_dec_dvol"], min_cnt=5.0),
        "rtrin30": _safe_trin(bucket["r30_adv_cnt"], bucket["r30_dec_cnt"], bucket["r30_adv_dvol"], bucket["r30_dec_dvol"], min_cnt=5.0),
        "add_ratio": np.where(bucket["valid_cnt"] >= 20, (bucket["adv_cnt"] - bucket["dec_cnt"]) / valid, np.nan),
        "oadd_ratio": np.where(bucket["ew_open_cnt"] >= 20, (bucket["oadv_cnt"] - bucket["odec_cnt"]) / ew_cnt, np.nan),
        "r15_breadth": np.where((bucket["r15_adv_cnt"] + bucket["r15_dec_cnt"]) >= 20, bucket["r15_adv_cnt"] / np.maximum(bucket["r15_adv_cnt"] + bucket["r15_dec_cnt"], 1.0), np.nan),
        "vold": _safe_ratio(bucket["adv_dvol"], bucket["dec_dvol"], min_den=1e6),
        "ovold": _safe_ratio(bucket["oadv_dvol"], bucket["odec_dvol"], min_den=1e6),
        "rvold30": _safe_ratio(bucket["r30_adv_dvol"], bucket["r30_dec_dvol"], min_den=1e5),
        "tick1": np.where(bucket["tick1_valid"] >= 20, (bucket["tick1_up"] - bucket["tick1_dn"]) / np.maximum(bucket["tick1_valid"], 1.0), np.nan),
        "tick5": np.where(bucket["tick5_valid"] >= 20, (bucket["tick5_up"] - bucket["tick5_dn"]) / np.maximum(bucket["tick5_valid"], 1.0), np.nan),
        "vwap_breadth": np.where(bucket["vwap_valid_cnt"] >= 20, bucket["above_vwap_cnt"] / np.maximum(bucket["vwap_valid_cnt"], 1.0), np.nan),
        "nh_frac": np.where(bucket["ew_open_cnt"] >= 20, bucket["nh_cnt"] / ew_cnt, np.nan),
        "nl_frac": np.where(bucket["ew_open_cnt"] >= 20, bucket["nl_cnt"] / ew_cnt, np.nan),
        "ew_open_ret": ew_open_mean,
        "ew_prev_ret": ew_prev_mean,
        "dispersion": np.sqrt(ew_open_var),
    }
    return {f"{prefix}{k}": v for k, v in out.items()}


def build_panel(
    data_dir: Path = DEFAULT_DATA_DIR,
    cache_path: Path = DEFAULT_CACHE_PATH,
    meta_path: Path = DEFAULT_META_PATH,
    force_rebuild: bool = False,
) -> tuple[dict[str, np.ndarray], dict[str, Any]]:
    """Build or load cached minute-level HK index + Market Internals panel."""
    if not force_rebuild and cache_path.exists() and meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        with np.load(cache_path, allow_pickle=False) as z:
            arrays = {k: z[k] for k in z.files}
        return arrays, meta

    uniq, tk_to_idx, hhmm, day_id, bar_in_day, dates, day_starts, day_ends = _load_master_calendar(data_dir)
    n = len(uniq)

    arrays: dict[str, np.ndarray] = {
        "hhmm": hhmm,
        "day_id": day_id,
        "bar_in_day": bar_in_day,
        "day_starts": day_starts,
        "day_ends": day_ends,
    }

    # 1. Load target indices, HK ETFs, and cross-market A-share ETFs
    for name, (subdir, fn_1m, fn_daily) in TARGET_SERIES.items():
        p_1m = data_dir / subdir / fn_1m
        p_daily = data_dir / ("index" if subdir == "index" else "daily") / fn_daily
        d_prev = _read_daily_prev_close(p_daily)
        op, hi, lo, cl, vol, _ = _load_aligned_1m(p_1m, tk_to_idx, n, day_starts, day_ends, ffill_close=True)
        derived = _compute_series_derived(op, hi, lo, cl, vol, dates, day_starts, day_ends, d_prev)
        for k, arr in derived.items():
            arrays[f"{name}_{k}"] = arr

    # 2. Identify 160 constituent stocks & select Top-30 strictly on warmup turnover
    stock_files = sorted(
        p for p in (data_dir / "bars_1m").glob("*.csv.gz")
        if p.name.replace(".csv.gz", "") not in EXCLUDED_ETFS
    )
    stock_syms = [p.name.replace(".csv.gz", "") for p in stock_files]
    warmup_turn = [
        (sym, _read_warmup_turnover(data_dir / "daily" / f"{sym}.csv.gz", WARMUP_END))
        for sym in stock_syms
    ]
    warmup_turn.sort(key=lambda x: x[1], reverse=True)
    top30_set = {sym for sym, _ in warmup_turn[:30]}

    # 3. Stream one stock at a time into full-160 and top-30 buckets
    b_all = _empty_internals_bucket(n)
    b_top30 = _empty_internals_bucket(n)

    for p, sym in zip(stock_files, stock_syms):
        d_prev = _read_daily_prev_close(data_dir / "daily" / f"{sym}.csv.gz")
        op, hi, lo, cl, vol, has_bar = _load_aligned_1m(p, tk_to_idx, n, day_starts, day_ends, ffill_close=True)
        targets = [b_all, b_top30] if sym in top30_set else [b_all]
        _accumulate_stock_into_buckets(op, hi, lo, cl, vol, has_bar, dates, day_starts, day_ends, d_prev, targets)

    arrays.update(derive_internals_ratios(b_all, prefix=""))
    arrays.update(derive_internals_ratios(b_top30, prefix="top30_"))

    # 4. Strictly T-1 HKEX option breadth & 2800 ETF option crowding
    arrays.update(_compute_t1_option_features(data_dir, dates, day_starts, day_ends, n))

    meta = {
        "n_minutes": n,
        "n_days": len(dates),
        "dates": dates,
        "stock_universe_count": len(stock_syms),
        "excluded_etfs": sorted(EXCLUDED_ETFS),
        "top30_warmup_symbols": [sym for sym, _ in warmup_turn[:30]],
        "splits": {
            "warmup_end": WARMUP_END,
            "dev_start": DEV_START,
            "dev_end": DEV_END,
            "embargo_start": EMBARGO_START,
            "embargo_end": EMBARGO_END,
            "sealed_start": SEALED_START,
        },
    }

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(cache_path, **arrays)
    meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    return arrays, meta


if __name__ == "__main__":
    arrs, meta = build_panel(force_rebuild=True)
    print(
        f"Built panel: {meta['n_days']} days, {meta['n_minutes']} minutes, "
        f"{meta['stock_universe_count']} stocks, Top-30 sample={meta['top30_warmup_symbols'][:5]}"
    )
