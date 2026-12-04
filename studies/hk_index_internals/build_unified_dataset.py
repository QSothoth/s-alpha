"""Build & package the unified 1-year Hang Seng Intraday Quant Dataset (hk-index-intraday-v1).

Collects and aligns all quantifiable data layers into data/hk-index-intraday-v1/:
1. 1m OHLCV (losslessly resamplable to 3m/5m/15m/30m/60m):
   - HSI (HK.800000), HSTECH (HK.800700), ETFs (2800, 3033, 2828, 2822 A50, 3188 CSI300)
   - HSI Futures Main (HK.HSImain) & HSTECH Futures Main (HK.HTImain) 1m via OpenD (2 quota slots)
     including regular + after-hours T+1 sessions -> exact minute-by-minute Futures-Spot Basis!
2. 60m & Daily Global Cross-Market (Yahoo Finance, 1y aligned, 0 OpenD quota):
   - NQ=F, ES=F, USDCNY=X, DX-Y.NYB, ^VIX, KWEB, FXI, ^TNX, CNH=F
3. Southbound Stock Connect Daily Flows (Eastmoney SH+SZ Southbound, 300d, 0 quota)
4. Official HKEX 2026 Derivatives (0 quota):
   - HSI CBBC (CBBC01..11, zero-lookahead causal alive filter, MCE column strictly ignored)
   - HSI Derivative Warrants (DW01..11, Call/Put street qty & retail net flow)
   - HSI / HSTECH / HSCEI Index Options (hsio / htio / hhio) & Futures (hsif / htif / hhif)
5. Precomputed aligned minute panels (full 2026 + physically DEV-only <= 2026-06-15)
   including 160-stock Market Internals + Top-30 live proxy + all layers above.
6. SHA256 checksums + manifest + clean tarballs ready for gdrive:colab-trader-data/.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import csv
import datetime as dt
import gzip
import hashlib
import io
import json
from pathlib import Path
import shutil
import time
from typing import Any
import urllib.parse
import urllib.request
import zipfile

import numpy as np

from studies.hk_index_internals.deriv_panel import (
    ALIGNED_START,
    DEV_DERIV_START,
    _compute_day_cbbc_intraday,
    _compute_day_hsio_intraday,
    _extract_atm_iv_and_skew,
)
from studies.hk_index_internals.fetch_hkex_derivatives import (
    CACHE_DIR as HKEX_RAW_DIR,
    UA,
    _fetch_bytes,
    _num,
    _parse_index_futures_csv,
    _parse_index_options_csv,
    fetch_and_parse_cbbc_months,
    fetch_daily_dmstat,
)
from studies.hk_index_internals.panel import (
    DEFAULT_DATA_DIR as UNIVERSE_DIR,
    DEV_END,
    EMBARGO_END,
    EMBARGO_START,
    SEALED_START,
    build_panel,
)

DATASET_NAME = "hk-index-intraday-v1"
DATASET_DIR = Path("data") / DATASET_NAME
HKT = dt.timezone(dt.timedelta(hours=8))

YF_60M_SYMBOLS = {
    "NQ_F": "NQ=F",
    "ES_F": "ES=F",
    "USDCNY": "USDCNY=X",
    "DXY": "DX-Y.NYB",
    "VIX": "^VIX",
    "KWEB": "KWEB",
    "FXI": "FXI",
}
YF_DAILY_SYMBOLS = {
    "NQ_F": "NQ=F",
    "ES_F": "ES=F",
    "USDCNY": "USDCNY=X",
    "CNH_F": "CNH=F",
    "DXY": "DX-Y.NYB",
    "VIX": "^VIX",
    "TNX": "^TNX",
    "KWEB": "KWEB",
    "FXI": "FXI",
}


def fetch_opend_futures_1m(
    code: str,
    out_path: Path,
    start: str = "2025-11-03",
    end: str = "2026-11-30",
) -> int:
    """Fetch 1m futures bars (regular + after-hours) via local OpenD in monthly chunks."""
    if out_path.exists() and out_path.stat().st_size > 50_000:
        with gzip.open(out_path, "rt", encoding="utf-8") as f:
            return sum(1 for _ in f) - 1

    from futu import KLType, OpenQuoteContext, RET_OK

    ctx = OpenQuoteContext(host="127.0.0.1", port=11111)
    rows: list[tuple[str, float, float, float, float, float]] = []
    seen: set[str] = set()
    try:
        # Page forward using Futu's page_req_key
        page_key = None
        while True:
            ret, df, page_key = ctx.request_history_kline(
                code,
                start=start,
                end=end,
                ktype=KLType.K_1M,
                max_count=1000,
                page_req_key=page_key,
            )
            if ret != RET_OK:
                raise RuntimeError(f"OpenD request_history_kline failed for {code}: {df}")
            if df is not None and len(df):
                for rec in df.itertuples(index=False):
                    tk = str(rec.time_key).strip()
                    if tk in seen:
                        continue
                    seen.add(tk)
                    rows.append((
                        tk,
                        float(rec.open),
                        float(rec.high),
                        float(rec.low),
                        float(rec.close),
                        float(rec.volume),
                    ))
            if page_key is None:
                break
            time.sleep(0.12)
    finally:
        ctx.close()

    rows.sort(key=lambda x: x[0])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(out_path, "wt", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["code", "time_key", "open", "high", "low", "close", "volume"])
        for tk, o, h, l, c, v in rows:
            w.writerow([code, tk, o, h, l, c, v])
    return len(rows)


def fetch_yahoo_series(sym: str, interval: str = "60m", range_str: str = "1y") -> list[dict[str, Any]]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range={range_str}&interval={interval}"
    data = _fetch_bytes(url, timeout=15)
    if not data:
        return []
    j = json.loads(data.decode("utf-8"))
    res = j["chart"]["result"][0]
    ts = res.get("timestamp") or []
    q = res["indicators"]["quote"][0]
    op, hi, lo, cl, vol = q.get("open", []), q.get("high", []), q.get("low", []), q.get("close", []), q.get("volume", [])
    rows: list[dict[str, Any]] = []
    for i, t in enumerate(ts):
        if i >= len(cl) or cl[i] is None:
            continue
        t_hkt = dt.datetime.fromtimestamp(int(t), tz=dt.timezone.utc).astimezone(HKT)
        rows.append({
            "ts_utc": int(t),
            "time_hkt": t_hkt.strftime("%Y-%m-%d %H:%M:%S"),
            "date_hkt": t_hkt.strftime("%Y-%m-%d"),
            "open": float(op[i]) if op[i] is not None else float(cl[i]),
            "high": float(hi[i]) if hi[i] is not None else float(cl[i]),
            "low": float(lo[i]) if lo[i] is not None else float(cl[i]),
            "close": float(cl[i]),
            "volume": float(vol[i]) if (i < len(vol) and vol[i] is not None) else 0.0,
        })
    return rows


def fetch_southbound_daily(out_path: Path) -> dict[str, dict[str, float]]:
    """Fetch SH + SZ Southbound daily turnover & net buy from Eastmoney (300+ days)."""
    by_date: dict[str, dict[str, float]] = {}
    for mt, tag in (("002", "sh"), ("004", "sz")):
        url = (
            "https://datacenter-web.eastmoney.com/api/data/v1/get?"
            "reportName=RPT_MUTUAL_DEAL_HISTORY&columns=TRADE_DATE,NET_DEAL_AMT,BUY_AMT,SELL_AMT"
            f"&filter=(MUTUAL_TYPE%3D%22{mt}%22)&pageNumber=1&pageSize=350&sortColumns=TRADE_DATE&sortTypes=-1"
        )
        raw = _fetch_bytes(url, timeout=15)
        if not raw:
            continue
        j = json.loads(raw.decode("utf-8"))
        for r in (j.get("result") or {}).get("data") or []:
            d = str(r.get("TRADE_DATE") or "")[:10]
            if len(d) != 10:
                continue
            rec = by_date.setdefault(d, {"sh_net": 0.0, "sz_net": 0.0, "sh_buy": 0.0, "sh_sell": 0.0, "sz_buy": 0.0, "sz_sell": 0.0})
            rec[f"{tag}_net"] = float(r.get("NET_DEAL_AMT") or 0.0)
            rec[f"{tag}_buy"] = float(r.get("BUY_AMT") or 0.0)
            rec[f"{tag}_sell"] = float(r.get("SELL_AMT") or 0.0)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(out_path, "wt", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "total_net_hkd_m", "total_buy_hkd_m", "total_sell_hkd_m", "sh_net", "sz_net"])
        for d in sorted(by_date.keys()):
            r = by_date[d]
            tot_net = r["sh_net"] + r["sz_net"]
            tot_buy = r["sh_buy"] + r["sz_buy"]
            tot_sell = r["sh_sell"] + r["sz_sell"]
            r["total_net"] = tot_net
            r["total_buy"] = tot_buy
            r["total_sell"] = tot_sell
            w.writerow([d, round(tot_net, 2), round(tot_buy, 2), round(tot_sell, 2), round(r["sh_net"], 2), round(r["sz_net"], 2)])
    return by_date


def fetch_and_parse_dw_months(months: list[int] | None = None) -> dict[str, dict[str, float]]:
    """Download official HKEX Derivative Warrants (DW01..DW11.zip) and aggregate HSI Call/Put street & flows."""
    if months is None:
        months = list(range(1, 12))
    HKEX_RAW_DIR.mkdir(parents=True, exist_ok=True)

    def _dl(m: int) -> tuple[int, Path | None]:
        fn = f"DW{m:02d}.zip"
        dest = HKEX_RAW_DIR / fn
        if dest.exists() and dest.stat().st_size > 10_000:
            return m, dest
        data = _fetch_bytes(f"https://www.hkex.com.hk/eng/dwrc/download/{fn}", timeout=30)
        if data and len(data) > 10_000:
            dest.write_bytes(data)
            return m, dest
        return m, None

    paths: list[tuple[int, Path]] = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        for m, p in ex.map(_dl, months):
            if p is not None:
                paths.append((m, p))

    by_date: dict[str, dict[str, float]] = {}
    for _, p in sorted(paths):
        with zipfile.ZipFile(p) as zf:
            raw = zf.read(zf.namelist()[0]).decode("utf-16", errors="replace")
        reader = csv.DictReader(io.StringIO(raw), delimiter="\t")
        for r in reader:
            und = (r.get("Underlying") or "").strip()
            if und != "HSI":
                continue
            dt_s = (r.get("Trade Date") or "").strip()
            if len(dt_s) != 10 or not dt_s.startswith("2026-"):
                continue
            cp = (r.get("Call/Put") or "").strip()
            if cp not in ("Call", "Put"):
                continue
            ent = _num(r.get("Ent. Ratio^"))
            if ent <= 0:
                continue
            street_qty = _num(r.get("No. of Warrants still out in market *"))
            bought_issuer = abs(_num(r.get("No. of Warrants Bought *")))
            sold_issuer = abs(_num(r.get("No. of Warrants Sold *")))
            retail_net = (sold_issuer - bought_issuer) / (ent * 50.0)
            eq_street = street_qty / (ent * 50.0)
            turn = _num(r.get("Turnover"))

            rec = by_date.setdefault(dt_s, {
                "call_street_eq": 0.0, "put_street_eq": 0.0,
                "call_retail_net_eq": 0.0, "put_retail_net_eq": 0.0,
                "call_turnover": 0.0, "put_turnover": 0.0,
            })
            if cp == "Call":
                rec["call_street_eq"] += eq_street
                rec["call_retail_net_eq"] += retail_net
                rec["call_turnover"] += turn
            else:
                rec["put_street_eq"] += eq_street
                rec["put_retail_net_eq"] += retail_net
                rec["put_turnover"] += turn

    for rec in by_date.values():
        for k in list(rec.keys()):
            rec[k] = round(rec[k], 1)
    return by_date


def _align_futures_1m_to_calendar(
    fut_csv_gz: Path,
    uniq_time_keys: list[str],
    day_starts: np.ndarray,
    day_ends: np.ndarray,
    dates: list[str],
) -> dict[str, np.ndarray]:
    """Align futures 1m OHLCV to regular HK session AND compute overnight T+1 AH return causally."""
    tk_to_idx = {tk: i for i, tk in enumerate(uniq_time_keys)}
    n = len(uniq_time_keys)
    op = np.full(n, np.nan, dtype=np.float64)
    hi = np.full(n, np.nan, dtype=np.float64)
    lo = np.full(n, np.nan, dtype=np.float64)
    cl = np.full(n, np.nan, dtype=np.float64)
    vol = np.zeros(n, dtype=np.float64)

    # Also track overnight T+1 session (17:15..03:00 HKT) mapped to the FOLLOWING HK trading day!
    ah_bars_by_next_day: dict[str, list[tuple[str, float, float, float, float, float]]] = {}
    date_set = set(dates)
    next_td_map: dict[str, str] = {}
    for i in range(len(dates) - 1):
        next_td_map[dates[i]] = dates[i + 1]

    with gzip.open(fut_csv_gz, "rt", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for r in reader:
            tk = r["time_key"].strip()
            o, h, l, c, v = float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]), float(r["volume"])
            idx = tk_to_idx.get(tk)
            if idx is not None:
                op[idx], hi[idx], lo[idx], cl[idx], vol[idx] = o, h, l, c, v
                continue
            # Overnight after-hours bar: 17:00..23:59 belongs to next trading day; 00:00..04:00 belongs to SAME calendar date (or next td)
            d_part = tk[:10]
            hm = tk[11:16]
            if hm >= "17:00":
                target_d = next_td_map.get(d_part)
            elif hm <= "04:00":
                if d_part in date_set:
                    target_d = d_part
                else:
                    # Find first trading day > d_part
                    later = [x for x in dates if x > d_part]
                    target_d = later[0] if later else None
            else:
                target_d = None
            if target_d:
                ah_bars_by_next_day.setdefault(target_d, []).append((tk, o, h, l, c, v))

    # Same-day causal forward-fill for regular session
    for s, e in zip(day_starts, day_ends):
        last_c = np.nan
        for i in range(s, e):
            if np.isfinite(cl[i]) and cl[i] > 0:
                last_c = cl[i]
            elif np.isfinite(last_c):
                op[i] = hi[i] = lo[i] = cl[i] = last_c
                vol[i] = 0.0

    # Strictly causal pre-open overnight AH summary (known by 03:00 HKT, 6.5 hours before 09:30 open!)
    ah_ret_bp = np.full(n, np.nan, dtype=np.float64)
    ah_range_bp = np.full(n, np.nan, dtype=np.float64)
    ah_close_px = np.full(n, np.nan, dtype=np.float64)
    ah_vol_tot = np.full(n, np.nan, dtype=np.float64)
    for di, (s, e) in enumerate(zip(day_starts, day_ends)):
        bars = ah_bars_by_next_day.get(dates[di])
        if not bars:
            continue
        bars.sort(key=lambda x: x[0])
        o0 = bars[0][1]
        c_end = bars[-1][4]
        hi_max = max(x[2] for x in bars)
        lo_min = min(x[3] for x in bars)
        v_sum = sum(x[5] for x in bars)
        if o0 > 0:
            ah_ret_bp[s:e] = (c_end / o0 - 1.0) * 10000.0
            ah_range_bp[s:e] = (hi_max - lo_min) / o0 * 10000.0
            ah_close_px[s:e] = c_end
            ah_vol_tot[s:e] = v_sum

    return {
        "open": op, "high": hi, "low": lo, "close": cl, "volume": vol,
        "ah_ret_bp": ah_ret_bp, "ah_range_bp": ah_range_bp,
        "ah_close": ah_close_px, "ah_vol": ah_vol_tot,
    }


def _align_60m_to_1m_causal(
    rows_60m: list[dict[str, Any]],
    uniq_time_keys: list[str],
) -> tuple[np.ndarray, np.ndarray]:
    """Strictly causally align 60m bars to HK 1m calendar (bar only visible AFTER ts_utc + 3600s)."""
    n = len(uniq_time_keys)
    close_arr = np.full(n, np.nan, dtype=np.float64)
    ret3h_arr = np.full(n, np.nan, dtype=np.float64)
    if not rows_60m:
        return close_arr, ret3h_arr

    # Yahoo 60m timestamp is bar OPEN time -> bar is settled only at ts_utc + 3600!
    rows_sorted = sorted(rows_60m, key=lambda r: r["ts_utc"])
    settle_ts = np.array([r["ts_utc"] + 3600 for r in rows_sorted], dtype=np.int64)
    closes = np.array([r["close"] for r in rows_sorted], dtype=np.float64)

    # Convert HK 1m bar time_key (HKT = UTC+8) to UTC epoch seconds
    cal_ts = np.empty(n, dtype=np.int64)
    for i, tk in enumerate(uniq_time_keys):
        t_obj = dt.datetime.strptime(tk, "%Y-%m-%d %H:%M:%S").replace(tzinfo=HKT)
        cal_ts[i] = int(t_obj.timestamp())

    # For each minute t, find latest settled 60m bar with settle_ts <= cal_ts[t]
    pos = np.searchsorted(settle_ts, cal_ts, side="right") - 1
    valid = pos >= 0
    close_arr[valid] = closes[pos[valid]]
    valid3 = pos >= 3
    ret3h_arr[valid3] = (closes[pos[valid3]] / closes[pos[valid3] - 3] - 1.0) * 10000.0
    return close_arr, ret3h_arr


def _write_checksums(root: Path) -> None:
    lines: list[str] = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.name == "CHECKSUMS.sha256":
            continue
        rel = p.relative_to(root).as_posix()
        h = hashlib.sha256(p.read_bytes()).hexdigest()
        lines.append(f"{h}  {rel}")
    (root / "CHECKSUMS.sha256").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    DATASET_DIR.mkdir(parents=True, exist_ok=True)
    for sub in ("bars_1m", "cross_market_60m", "flows_daily", "panels"):
        (DATASET_DIR / sub).mkdir(parents=True, exist_ok=True)

    # 1. Copy base index & ETF 1m files from hk-options-universe-v1
    print("[1/6] Copying base HSI/HSTECH/ETF 1m bars...")
    copy_map = {
        UNIVERSE_DIR / "index" / "HK.800000_1m.csv.gz": DATASET_DIR / "bars_1m" / "HK.800000_1m.csv.gz",
        UNIVERSE_DIR / "index" / "HK.800700_1m.csv.gz": DATASET_DIR / "bars_1m" / "HK.800700_1m.csv.gz",
        UNIVERSE_DIR / "bars_1m" / "HK.02800.csv.gz": DATASET_DIR / "bars_1m" / "HK.02800_1m.csv.gz",
        UNIVERSE_DIR / "bars_1m" / "HK.03033.csv.gz": DATASET_DIR / "bars_1m" / "HK.03033_1m.csv.gz",
        UNIVERSE_DIR / "bars_1m" / "HK.02828.csv.gz": DATASET_DIR / "bars_1m" / "HK.02828_1m.csv.gz",
        UNIVERSE_DIR / "bars_1m" / "HK.02822.csv.gz": DATASET_DIR / "bars_1m" / "HK.02822_1m.csv.gz",
        UNIVERSE_DIR / "bars_1m" / "HK.03188.csv.gz": DATASET_DIR / "bars_1m" / "HK.03188_1m.csv.gz",
    }
    for src, dst in copy_map.items():
        if not dst.exists():
            shutil.copy2(src, dst)

    # 2. Fetch HK.HSImain & HK.HTImain 1m via OpenD (2 history quota slots, user-approved)
    print("[2/6] Fetching HK.HSImain & HK.HTImain 1m futures bars via OpenD...")
    hsim_path = DATASET_DIR / "bars_1m" / "HK.HSImain_1m.csv.gz"
    htim_path = DATASET_DIR / "bars_1m" / "HK.HTImain_1m.csv.gz"
    n_hsim = fetch_opend_futures_1m("HK.HSImain", hsim_path)
    n_htim = fetch_opend_futures_1m("HK.HTImain", htim_path)
    print(f"  HK.HSImain: {n_hsim} 1m bars | HK.HTImain: {n_htim} 1m bars")

    # 3. Fetch Global Cross-Market 60m + Daily from Yahoo Finance
    print("[3/6] Fetching 1-year global cross-market 60m & daily series...")
    yf_60m_data: dict[str, list[dict[str, Any]]] = {}
    for alias, sym in YF_60M_SYMBOLS.items():
        rows = fetch_yahoo_series(sym, interval="60m", range_str="1y")
        yf_60m_data[alias] = rows
        p = DATASET_DIR / "cross_market_60m" / f"{alias}_60m.csv.gz"
        with gzip.open(p, "wt", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["ts_utc", "time_hkt", "open", "high", "low", "close", "volume"])
            for r in rows:
                w.writerow([r["ts_utc"], r["time_hkt"], r["open"], r["high"], r["low"], r["close"], r["volume"]])
        print(f"  60m {alias:8s} ({sym:8s}): {len(rows)} bars")

    yf_daily_data: dict[str, dict[str, float]] = {}
    daily_rows_all: list[tuple[str, str, float, float, float, float, float]] = []
    for alias, sym in YF_DAILY_SYMBOLS.items():
        rows = fetch_yahoo_series(sym, interval="1d", range_str="1y")
        yf_daily_data[alias] = {r["date_hkt"]: r["close"] for r in rows}
        for r in rows:
            daily_rows_all.append((alias, r["date_hkt"], r["open"], r["high"], r["low"], r["close"], r["volume"]))
    with gzip.open(DATASET_DIR / "cross_market_60m" / "macro_daily.csv.gz", "wt", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["symbol", "date", "open", "high", "low", "close", "volume"])
        for row in sorted(daily_rows_all):
            w.writerow(row)

    # 4. Fetch Southbound Stock Connect & Complete HKEX 2026 Derivatives (CBBC + DW + HSIO/HTIO/HHIO + HSIF/HTIF/HHIF)
    print("[4/6] Fetching Southbound daily flows & HKEX DW/CBBC/HSIO/HTIO/HHIO/HSIF/HTIF/HHIF...")
    sb_map = fetch_southbound_daily(DATASET_DIR / "flows_daily" / "southbound_daily.csv.gz")
    print(f"  Southbound Stock Connect: {len(sb_map)} days ({min(sb_map)}..{max(sb_map)})")

    base_panel, base_meta = build_panel()
    dates_2026 = [d for d in base_meta["dates"] if d >= ALIGNED_START]
    cbbc = fetch_and_parse_cbbc_months(list(range(1, 12)))
    dw = fetch_and_parse_dw_months(list(range(1, 12)))
    hsif = fetch_daily_dmstat(dates_2026, "hsif", _parse_index_futures_csv)
    hsio = fetch_daily_dmstat(dates_2026, "hsio", _parse_index_options_csv)
    htif = fetch_daily_dmstat(dates_2026, "htif", _parse_index_futures_csv)
    htio = fetch_daily_dmstat(dates_2026, "htio", _parse_index_options_csv)
    hhif = fetch_daily_dmstat(dates_2026, "hhif", _parse_index_futures_csv)
    hhio = fetch_daily_dmstat(dates_2026, "hhio", _parse_index_options_csv)
    print(
        f"  HKEX 2026: CBBC={len(cbbc)} DW={len(dw)} HSIF={len(hsif)} HSIO={len(hsio)} "
        f"HTIF={len(htif)} HTIO={len(htio)} HHIF={len(hhif)} HHIO={len(hhio)}"
    )

    deriv_all = {
        "dates": dates_2026,
        "cbbc_hsi": cbbc,
        "dw_hsi": dw,
        "hsif": hsif, "hsio": hsio,
        "htif": htif, "htio": htio,
        "hhif": hhif, "hhio": hhio,
    }
    with gzip.open(DATASET_DIR / "flows_daily" / "hkex_derivatives_2026.json.gz", "wt", encoding="utf-8") as f:
        json.dump(deriv_all, f)

    # 5. Build Unified Aligned 2026 Panel (Full + Physically DEV-Only <= 2026-06-15)
    print("[5/6] Building unified aligned 2026 minute panel (all layers merged causally)...")
    base_dates: list[str] = base_meta["dates"]
    keep_di = [i for i, d in enumerate(base_dates) if d >= ALIGNED_START]
    first_di = keep_di[0]
    offset = int(base_panel["day_starts"][first_di])

    dates = [base_dates[i] for i in keep_di]
    day_starts = (base_panel["day_starts"][first_di:] - offset).astype(np.int32)
    day_ends = (base_panel["day_ends"][first_di:] - offset).astype(np.int32)
    n = int(day_ends[-1])

    # Reconstruct exact time_keys for aligned 2026 slice
    uniq_tks: list[str] = []
    for di, (s, e) in enumerate(zip(day_starts, day_ends)):
        d = dates[di]
        for hh in base_panel["hhmm"][offset + s : offset + e]:
            hi_int = int(hh)
            uniq_tks.append(f"{d} {hi_int // 100:02d}:{hi_int % 100:02d}:00")

    arrays: dict[str, np.ndarray] = {"day_starts": day_starts, "day_ends": day_ends}
    for k, arr in base_panel.items():
        if k in ("day_starts", "day_ends"):
            continue
        arrays[k] = arr[offset : offset + n].copy()

    # Align live 1m HSImain & HTImain futures + compute REAL-TIME 1m Futures-Spot Basis (bp)!
    for alias, fpath, spot_key in (
        ("hsim", hsim_path, "hsi"),
        ("htim", htim_path, "hstech"),
    ):
        fa = _align_futures_1m_to_calendar(fpath, uniq_tks, day_starts, day_ends, dates)
        for fk, fv in fa.items():
            arrays[f"{alias}_{fk}"] = fv
        with np.errstate(divide="ignore", invalid="ignore"):
            sp_c = arrays[f"{spot_key}_close"]
            fc = fa["close"]
            arrays[f"{alias}_basis_bp"] = np.where(np.isfinite(sp_c) & (sp_c > 0) & np.isfinite(fc), (fc / sp_c - 1.0) * 10000.0, np.nan)

    # Align 60m global cross-market strictly causally (settled bar only!)
    for alias, rows in yf_60m_data.items():
        cl_a, r3_a = _align_60m_to_1m_causal(rows, uniq_tks)
        arrays[f"x60_{alias.lower()}_close"] = cl_a
        arrays[f"x60_{alias.lower()}_ret3h_bp"] = r3_a

    # Allocate T-1 daily features (CBBC, DW, HSIO/HTIO/HHIO, HSIF/HTIF/HHIF, Southbound, Macro KWEB/FXI/VIX/TNX)
    t1_keys = (
        "cbbc_bull_near150", "cbbc_bear_near150", "cbbc_bull_near080", "cbbc_bear_near080",
        "cbbc_near_imb", "cbbc_bull_top_dist", "cbbc_bear_top_dist",
        "cbbc_bull_killed_cum", "cbbc_bear_killed_cum", "cbbc_bull_killed_15m", "cbbc_bear_killed_15m",
        "t1_cbbc_retail_net_diff", "t1_cbbc_retail_z10", "t1_cbbc_total_bb_logratio",
        "t1_dw_retail_net_diff", "t1_dw_cp_street_logratio",
        "hsio_call_wall_dist", "hsio_put_wall_dist", "hsio_near_gex",
        "t1_hsio_vol_pcr", "t1_hsio_oi_pcr", "t1_hsio_oi_chg_diff", "t1_hsio_atm_iv", "t1_hsio_skew",
        "t1_hsif_basis_bp", "t1_hsif_oi_chg_pct", "t1_hsif_oi_dir", "t1_hsif_ah_ret_bp",
        "htio_call_wall_dist", "htio_put_wall_dist", "htio_near_gex",
        "t1_htif_basis_bp", "t1_htif_oi_dir",
        "t1_hhif_oi_dir", "t1_hhio_vol_pcr",
        "t1_sb_net_hkd_m", "t1_sb_net_z10", "t1_sb_buy_ratio",
        "t1_kweb_ret_bp", "t1_fxi_ret_bp", "t1_vix_close", "t1_tnx_close",
    )
    for k in t1_keys:
        arrays[k] = np.full(n, np.nan, dtype=np.float64)

    cbbc_dates = sorted(cbbc.keys())
    dw_dates = sorted(dw.keys())
    hsio_dates = sorted(hsio.keys())
    hsif_dates = sorted(hsif.keys())
    htio_dates = sorted(htio.keys())
    htif_dates = sorted(htif.keys())
    hhio_dates = sorted(hhio.keys())
    hhif_dates = sorted(hhif.keys())
    sb_dates = sorted(sb_map.keys())
    retail_diff_by_dt = {x: float(cbbc[x]["bull_retail_net_eq"] - cbbc[x]["bear_retail_net_eq"]) for x in cbbc_dates}

    # Precompute daily returns for KWEB / FXI (US close at 05:00 HKT is strictly BEFORE HK 09:30 open!)
    def _daily_ret_map(alias: str) -> dict[str, float]:
        dm = yf_daily_data.get(alias, {})
        ds_s = sorted(dm.keys())
        return {ds_s[i]: (dm[ds_s[i]] / dm[ds_s[i - 1]] - 1.0) * 10000.0 for i in range(1, len(ds_s)) if dm[ds_s[i - 1]] > 0}

    kweb_ret = _daily_ret_map("KWEB")
    fxi_ret = _daily_ret_map("FXI")
    vix_d = yf_daily_data.get("VIX", {})
    tnx_d = yf_daily_data.get("TNX", {})
    us_dates = sorted(kweb_ret.keys())

    for di, (s, e) in enumerate(zip(day_starts, day_ends)):
        d = dates[di]
        hsi_pc = float(arrays["hsi_prev_close"][s])
        tech_pc = float(arrays["hstech_prev_close"][s])

        # CBBC (strictly T-1 < d)
        prior_c = [x for x in cbbc_dates if x < d]
        if prior_c:
            t1 = prior_c[-1]
            rec = cbbc[t1]
            if di > 0:
                ps, pe = int(day_starts[di - 1]), int(day_ends[di - 1])
                t1_lo, t1_hi = float(np.nanmin(arrays["hsi_low"][ps:pe])), float(np.nanmax(arrays["hsi_high"][ps:pe]))
            else:
                t1_lo = t1_hi = hsi_pc
            for k, v in _compute_day_cbbc_intraday(arrays["hsi_close"][s:e], arrays["hsi_high"][s:e], arrays["hsi_low"][s:e], t1_lo, t1_hi, rec).items():
                arrays[k][s:e] = v
            rd = retail_diff_by_dt[t1]
            arrays["t1_cbbc_retail_net_diff"][s:e] = rd
            arrays["t1_cbbc_total_bb_logratio"][s:e] = float(np.log((rec["bull_total_eq"] + 10.0) / (rec["bear_total_eq"] + 10.0)))
            if len(prior_c) >= 11:
                hist = np.array([retail_diff_by_dt[x] for x in prior_c[-11:-1]], dtype=np.float64)
                sd = float(np.std(hist))
                if sd > 1e-9:
                    arrays["t1_cbbc_retail_z10"][s:e] = (rd - float(np.mean(hist))) / sd

        # Derivative Warrants (strictly T-1 < d)
        prior_dw = [x for x in dw_dates if x < d]
        if prior_dw:
            rec = dw[prior_dw[-1]]
            arrays["t1_dw_retail_net_diff"][s:e] = rec["call_retail_net_eq"] - rec["put_retail_net_eq"]
            arrays["t1_dw_cp_street_logratio"][s:e] = float(np.log((rec["call_street_eq"] + 10.0) / (rec["put_street_eq"] + 10.0)))

        # HSIO / HSIF (strictly T-1 < d)
        prior_o = [x for x in hsio_dates if x < d]
        if prior_o and np.isfinite(hsi_pc) and hsi_pc > 0:
            rec = hsio[prior_o[-1]]
            for k, v in _compute_day_hsio_intraday(arrays["hsi_close"][s:e], hsi_pc, rec, "hsio").items():
                arrays[k][s:e] = v
            arrays["t1_hsio_vol_pcr"][s:e] = rec["tot_put_vol"] / max(rec["tot_call_vol"], 1.0)
            arrays["t1_hsio_oi_pcr"][s:e] = rec["front_put_oi"] / max(rec["front_call_oi"], 1.0)
            arrays["t1_hsio_oi_chg_diff"][s:e] = (rec["front_call_oi_chg"] - rec["front_put_oi_chg"]) / max(rec["front_call_oi"] + rec["front_put_oi"], 1.0)
            atm_iv, skew = _extract_atm_iv_and_skew(rec["iv_c"], rec["iv_p"], hsi_pc)
            arrays["t1_hsio_atm_iv"][s:e] = atm_iv
            arrays["t1_hsio_skew"][s:e] = skew

        prior_f = [x for x in hsif_dates if x < d]
        if prior_f and np.isfinite(hsi_pc) and hsi_pc > 0:
            rec = hsif[prior_f[-1]]
            if rec["settle"] > 0:
                arrays["t1_hsif_basis_bp"][s:e] = (rec["settle"] / hsi_pc - 1.0) * 10000.0
            oi_pct = rec["tot_oi_chg"] / max(rec["tot_oi"], 1.0)
            arrays["t1_hsif_oi_chg_pct"][s:e] = oi_pct
            arrays["t1_hsif_oi_dir"][s:e] = (1.0 if rec["settle_chg"] > 0 else (-1.0 if rec["settle_chg"] < 0 else 0.0)) * oi_pct
            if rec["ah_open"] > 0 and rec["ah_close"] > 0:
                arrays["t1_hsif_ah_ret_bp"][s:e] = (rec["ah_close"] / rec["ah_open"] - 1.0) * 10000.0

        # HTIO / HTIF / HHIO / HHIF (strictly T-1 < d)
        prior_to = [x for x in htio_dates if x < d]
        if prior_to and np.isfinite(tech_pc) and tech_pc > 0:
            for k, v in _compute_day_hsio_intraday(arrays["hstech_close"][s:e], tech_pc, htio[prior_to[-1]], "htio").items():
                arrays[k][s:e] = v
        prior_tf = [x for x in htif_dates if x < d]
        if prior_tf and np.isfinite(tech_pc) and tech_pc > 0:
            rec = htif[prior_tf[-1]]
            if rec["settle"] > 0:
                arrays["t1_htif_basis_bp"][s:e] = (rec["settle"] / tech_pc - 1.0) * 10000.0
            oi_pct = rec["tot_oi_chg"] / max(rec["tot_oi"], 1.0)
            arrays["t1_htif_oi_dir"][s:e] = (1.0 if rec["settle_chg"] > 0 else (-1.0 if rec["settle_chg"] < 0 else 0.0)) * oi_pct
        prior_hf = [x for x in hhif_dates if x < d]
        if prior_hf:
            rec = hhif[prior_hf[-1]]
            oi_pct = rec["tot_oi_chg"] / max(rec["tot_oi"], 1.0)
            arrays["t1_hhif_oi_dir"][s:e] = (1.0 if rec["settle_chg"] > 0 else (-1.0 if rec["settle_chg"] < 0 else 0.0)) * oi_pct
        prior_ho = [x for x in hhio_dates if x < d]
        if prior_ho:
            rec = hhio[prior_ho[-1]]
            arrays["t1_hhio_vol_pcr"][s:e] = rec["tot_put_vol"] / max(rec["tot_call_vol"], 1.0)

        # Southbound (strictly T-1 < d)
        prior_sb = [x for x in sb_dates if x < d]
        if prior_sb:
            t1_sb = prior_sb[-1]
            rec = sb_map[t1_sb]
            arrays["t1_sb_net_hkd_m"][s:e] = rec["total_net"]
            tot_turn = rec["total_buy"] + rec["total_sell"]
            if tot_turn > 0:
                arrays["t1_sb_buy_ratio"][s:e] = rec["total_buy"] / tot_turn
            if len(prior_sb) >= 11:
                hist = np.array([sb_map[x]["total_net"] for x in prior_sb[-11:-1]], dtype=np.float64)
                sd = float(np.std(hist))
                if sd > 1e-9:
                    arrays["t1_sb_net_z10"][s:e] = (rec["total_net"] - float(np.mean(hist))) / sd

        # US Overnight close (US trade date < HK trade date d; settled ~04:00-05:00 HKT, strictly before 09:30 HK open!)
        prior_us = [x for x in us_dates if x < d]
        if prior_us:
            u1 = prior_us[-1]
            arrays["t1_kweb_ret_bp"][s:e] = kweb_ret[u1]
            if u1 in fxi_ret:
                arrays["t1_fxi_ret_bp"][s:e] = fxi_ret[u1]
            if u1 in vix_d:
                arrays["t1_vix_close"][s:e] = vix_d[u1]
            if u1 in tnx_d:
                arrays["t1_tnx_close"][s:e] = tnx_d[u1]

    meta_full = {
        "dataset": DATASET_NAME,
        "created_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "n_days": len(dates),
        "n_minutes": n,
        "dates": dates,
        "n_features": len(arrays),
        "feature_keys": sorted(arrays.keys()),
        "splits": {
            "aligned_start": ALIGNED_START,
            "dev_start": DEV_DERIV_START,
            "dev_end": DEV_END,
            "embargo_start": EMBARGO_START,
            "embargo_end": EMBARGO_END,
            "sealed_start": SEALED_START,
        },
        "sources": {
            "hsim_1m_bars": n_hsim,
            "htim_1m_bars": n_htim,
            "yf_60m": {k: len(v) for k, v in yf_60m_data.items()},
            "southbound_days": len(sb_map),
            "hkex_2026_days": {
                "cbbc": len(cbbc), "dw": len(dw),
                "hsif": len(hsif), "hsio": len(hsio),
                "htif": len(htif), "htio": len(htio),
                "hhif": len(hhif), "hhio": len(hhio),
            },
        },
    }

    full_npz = DATASET_DIR / "panels" / "panel_full_2026.npz"
    full_meta = DATASET_DIR / "panels" / "panel_full_2026_meta.json"
    np.savez_compressed(full_npz, **arrays)
    full_meta.write_text(json.dumps(meta_full, indent=2, ensure_ascii=False), encoding="utf-8")

    # Physically air-gapped DEV-only slice (<= 2026-06-15)
    keep_dev = [i for i, d in enumerate(dates) if d <= DEV_END]
    last_dev = keep_dev[-1]
    cut_min = int(day_ends[last_dev])
    dev_arrs = {
        k: (v[: last_dev + 1].copy() if k in ("day_starts", "day_ends") else v[:cut_min].copy())
        for k, v in arrays.items()
    }
    meta_dev = dict(meta_full)
    meta_dev["dates"] = dates[: last_dev + 1]
    meta_dev["n_days"] = len(meta_dev["dates"])
    meta_dev["n_minutes"] = cut_min
    meta_dev["physically_sealed_excluded"] = True
    dev_npz = DATASET_DIR / "panels" / "panel_dev_only_2026.npz"
    dev_meta = DATASET_DIR / "panels" / "panel_dev_only_2026_meta.json"
    np.savez_compressed(dev_npz, **dev_arrs)
    dev_meta.write_text(json.dumps(meta_dev, indent=2, ensure_ascii=False), encoding="utf-8")

    (DATASET_DIR / "manifest.json").write_text(json.dumps(meta_full, indent=2, ensure_ascii=False), encoding="utf-8")

    print("[6/6] Computing SHA256 checksums...")
    _write_checksums(DATASET_DIR)
    print(
        f"DONE: {DATASET_DIR} | {meta_full['n_days']} days ({dates[0]}..{dates[-1]}) | "
        f"{len(arrays)} aligned arrays | full_npz={full_npz.stat().st_size / 1e6:.2f} MB | "
        f"dev_npz={dev_npz.stat().st_size / 1e6:.2f} MB"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
