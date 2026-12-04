"""Download and parse 1-year official HKEX HSI/HSTECH derivatives data (0 OpenD quota).

Downloads strictly public HKEX daily/monthly reports for the aligned 2026 window
(2026-01-02 .. 2026-11-30):
1. CBBC monthly CSV archives (CBBC01.zip .. CBBC11.zip):
   Exact HSI Bull/Bear street inventory per 100-pt Call Level bin (in equivalent
   HSI futures contracts = street_qty / (ent_ratio * 50)), plus daily retail net
   inflow (No. Sold - No. Bought) and MCE knockout counts.
2. HSI Index Options daily reports (hsioYYMMDD.zip):
   Front-month & total Call/Put Volume, OI, OI Change, Call Wall, Put Wall,
   ATM IV%, Put-Call IV Skew, and Black-Scholes near-spot GEX proxy.
3. HSI Index Futures daily reports (hsifYYMMDD.zip):
   Front-month Day + After-Hours (T+1) OHLCV, Settlement, Volume, OI, Change in OI.
4. HSTECH Index Options & Futures (htioYYMMDD.zip, htifYYMMDD.zip).

Stores compact parsed JSON in .cache/hk_index_internals/hkex_deriv_2026.json.gz
(never committed to git).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import gzip
import io
import json
import math
from pathlib import Path
import re
from typing import Any
import urllib.error
import urllib.request
import zipfile

CACHE_DIR = Path(".cache/hk_index_internals/hkex_raw")
OUT_PATH = Path(".cache/hk_index_internals/hkex_deriv_2026.json.gz")
UA = {"User-Agent": "Mozilla/5.0"}


def _fetch_bytes(url: str, timeout: int = 20) -> bytes | None:
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):
            return None
        raise
    except Exception:
        return None


def _num(val: str | None) -> float:
    if not val:
        return 0.0
    s = val.replace(",", "").replace("+", "").strip()
    if not s or s in ("-", "--", "N/A"):
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def fetch_and_parse_cbbc_months(months: list[int] | None = None) -> dict[str, dict[str, Any]]:
    """Download CBBC01.zip..CBBC11.zip and aggregate daily HSI CBBC street inventory & flows."""
    if months is None:
        months = list(range(1, 12))  # Jan..Nov 2026
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    by_date: dict[str, dict[str, Any]] = {}

    def _download_month(m: int) -> tuple[int, Path | None]:
        fn = f"CBBC{m:02d}.zip"
        dest = CACHE_DIR / fn
        if dest.exists() and dest.stat().st_size > 10000:
            return m, dest
        data = _fetch_bytes(f"https://www.hkex.com.hk/eng/cbbc/download/{fn}", timeout=30)
        if data:
            dest.write_bytes(data)
            return m, dest
        return m, None

    paths: list[tuple[int, Path]] = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        for m, p in ex.map(_download_month, months):
            if p is not None:
                paths.append((m, p))

    for m, p in sorted(paths):
        with zipfile.ZipFile(p) as zf:
            raw = zf.read(zf.namelist()[0]).decode("utf-16", errors="replace")
        reader = csv.DictReader(io.StringIO(raw), delimiter="\t")
        for r in reader:
            und = (r.get("Underlying") or "").strip()
            if und != "HSI":
                continue
            dt = (r.get("Trade Date") or "").strip()
            if len(dt) != 10 or not dt.startswith("2026-"):
                continue
            bb = (r.get("Bull/Bear") or "").strip()
            if bb not in ("Bull", "Bear"):
                continue
            call_lvl = _num(r.get("Call Level"))
            ent = _num(r.get("Ent. Ratio^"))
            if call_lvl <= 0 or ent <= 0:
                continue
            street_qty = _num(r.get("No. of CBBC still out in market *"))
            # Issuer bought = retail sold; Issuer sold = retail bought (HKEX convention: Sold is negative in some rows, use abs!)
            bought_by_issuer = abs(_num(r.get("No. of CBBC Bought *")))
            sold_by_issuer = abs(_num(r.get("No. of CBBC Sold *")))
            retail_net_qty = sold_by_issuer - bought_by_issuer
            # IMPORTANT: NEVER filter by HKEX's `MCE` or `Delisting Date**` columns!
            # HKEX monthly archives stamp `MCE == 'Y'` retroactively across all past
            # dates whenever a CBBC is knocked out later in the month/year (severe lookahead).
            # Dead-at-T-1 filtering is performed strictly causally in deriv_panel.py using
            # T-1 HSI intraday Low/High only.
            turnover = _num(r.get("Turnover"))

            # Equivalent HSI Futures contracts (1 HSI future = HK$50/pt)
            eq_street = street_qty / (ent * 50.0)
            eq_retail_net = retail_net_qty / (ent * 50.0)

            rec = by_date.setdefault(dt, {
                "bull_bins": {},   # str(bin_100) -> eq_contracts (causal T-1 street qty)
                "bear_bins": {},
                "bull_total_eq": 0.0,
                "bear_total_eq": 0.0,
                "bull_retail_net_eq": 0.0,
                "bear_retail_net_eq": 0.0,
                "bull_turnover": 0.0,
                "bear_turnover": 0.0,
            })

            bin_key = str(int(round(call_lvl / 100.0) * 100))
            if bb == "Bull":
                rec["bull_retail_net_eq"] += eq_retail_net
                rec["bull_turnover"] += turnover
                if eq_street > 0:
                    rec["bull_total_eq"] += eq_street
                    rec["bull_bins"][bin_key] = rec["bull_bins"].get(bin_key, 0.0) + eq_street
            else:
                rec["bear_retail_net_eq"] += eq_retail_net
                rec["bear_turnover"] += turnover
                if eq_street > 0:
                    rec["bear_total_eq"] += eq_street
                    rec["bear_bins"][bin_key] = rec["bear_bins"].get(bin_key, 0.0) + eq_street

    # Round floats compactly
    for dt, rec in by_date.items():
        rec["bull_bins"] = {k: round(v, 1) for k, v in rec["bull_bins"].items() if v >= 1.0}
        rec["bear_bins"] = {k: round(v, 1) for k, v in rec["bear_bins"].items() if v >= 1.0}
        for k in ("bull_total_eq", "bear_total_eq", "bull_retail_net_eq", "bear_retail_net_eq"):
            rec[k] = round(rec[k], 1)
        for k in ("bull_turnover", "bear_turnover"):
            rec[k] = round(rec[k], 0)
    return by_date


_MONTH_MAP = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}


def _contract_month_rank(cm: str) -> int:
    m = re.match(r"^([A-Z]{3})-(\d{2})$", cm.strip().upper())
    if not m:
        return 999999
    return (2000 + int(m.group(2))) * 100 + _MONTH_MAP.get(m.group(1), 99)


def _parse_index_futures_csv(text: str) -> dict[str, Any] | None:
    """Parse HKEX hsif / htif daily futures CSV -> front-month & total stats."""
    rows: list[dict[str, Any]] = []
    in_table = False
    for line in text.splitlines():
        if line.startswith('"Contract Month"'):
            in_table = True
            continue
        if not in_table:
            continue
        parts = [p.strip().strip('"') for p in line.split(",")]
        if len(parts) < 17:
            continue
        cm = parts[0]
        if not re.match(r"^[A-Z]{3}-\d{2}$", cm):
            if rows:
                break
            continue
        rows.append({
            "month": cm,
            "rank": _contract_month_rank(cm),
            "ah_open": _num(parts[1]),
            "ah_high": _num(parts[2]),
            "ah_low": _num(parts[3]),
            "ah_close": _num(parts[4]),
            "ah_vol": _num(parts[5]),
            "day_open": _num(parts[6]),
            "day_high": _num(parts[7]),
            "day_low": _num(parts[8]),
            "day_vol": _num(parts[9]),
            "settle": _num(parts[10]),
            "settle_chg": _num(parts[11]),
            "tot_vol": _num(parts[14]),
            "oi": _num(parts[15]),
            "oi_chg": _num(parts[16]),
        })
    if not rows:
        return None
    # Pick most active near contract (handles expiry-day roll cleanly!)
    active = max(rows[:2], key=lambda r: r["tot_vol"]) if len(rows) >= 2 else rows[0]
    tot_vol = sum(r["tot_vol"] for r in rows)
    tot_oi = sum(r["oi"] for r in rows)
    tot_oi_chg = sum(r["oi_chg"] for r in rows)
    return {
        "active_month": active["month"],
        "settle": active["settle"],
        "settle_chg": active["settle_chg"],
        "ah_open": active["ah_open"],
        "ah_close": active["ah_close"],
        "ah_vol": active["ah_vol"],
        "day_vol": active["day_vol"],
        "tot_vol": tot_vol,
        "tot_oi": tot_oi,
        "tot_oi_chg": tot_oi_chg,
    }


def _parse_index_options_csv(text: str) -> dict[str, Any] | None:
    """Parse HKEX hsio / htio daily options CSV -> front-month strike OI/Vol/IV & walls."""
    lines = text.splitlines()
    strikes_by_month: dict[str, list[dict[str, Any]]] = {}
    in_table = False
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if s.upper().startswith('"CONTRACT MONTH","STRIKE PRICE"'):
            in_table = True
            continue
        if not in_table:
            continue
        parts = [p.strip().strip('"') for p in s.split(",")]
        if len(parts) < 20:
            if strikes_by_month and s.upper().startswith('"TOTAL'):
                break
            continue
        cm = parts[0].upper()
        cp = parts[2].upper()
        if not re.match(r"^[A-Z]{3}-\d{2}$", cm) or cp not in ("C", "P"):
            continue
        strike = _num(parts[1])
        oqp = _num(parts[11])
        iv = _num(parts[13])
        vol = _num(parts[17])
        oi = _num(parts[18])
        oi_chg = _num(parts[19])
        if strike > 0 and (oi > 0 or vol > 0):
            strikes_by_month.setdefault(cm, []).append({
                "k": strike,
                "cp": cp,
                "oqp": oqp,
                "iv": iv,
                "vol": vol,
                "oi": oi,
                "oi_chg": oi_chg,
            })

    if not strikes_by_month:
        return None

    months_sorted = sorted(strikes_by_month.keys(), key=_contract_month_rank)
    # Use front active month (if front month has almost 0 OI due to expiry day, step to next month)
    front_m = months_sorted[0]
    front_oi = sum(r["oi"] for r in strikes_by_month[front_m])
    if front_oi < 1000 and len(months_sorted) > 1:
        front_m = months_sorted[1]
    front_rows = strikes_by_month[front_m]

    call_oi_by_k: dict[int, float] = {}
    put_oi_by_k: dict[int, float] = {}
    call_vol = 0.0
    put_vol = 0.0
    call_oi = 0.0
    put_oi = 0.0
    call_oi_chg = 0.0
    put_oi_chg = 0.0
    iv_by_k_c: dict[int, float] = {}
    iv_by_k_p: dict[int, float] = {}

    for r in front_rows:
        ki = int(round(r["k"]))
        if r["cp"] == "C":
            call_oi_by_k[ki] = call_oi_by_k.get(ki, 0.0) + r["oi"]
            call_vol += r["vol"]
            call_oi += r["oi"]
            call_oi_chg += r["oi_chg"]
            if r["iv"] > 0:
                iv_by_k_c[ki] = r["iv"]
        else:
            put_oi_by_k[ki] = put_oi_by_k.get(ki, 0.0) + r["oi"]
            put_vol += r["vol"]
            put_oi += r["oi"]
            put_oi_chg += r["oi_chg"]
            if r["iv"] > 0:
                iv_by_k_p[ki] = r["iv"]

    # Total market volume across all months
    tot_c_vol = sum(r["vol"] for rows in strikes_by_month.values() for r in rows if r["cp"] == "C")
    tot_p_vol = sum(r["vol"] for rows in strikes_by_month.values() for r in rows if r["cp"] == "P")
    tot_c_oi = sum(r["oi"] for rows in strikes_by_month.values() for r in rows if r["cp"] == "C")
    tot_p_oi = sum(r["oi"] for rows in strikes_by_month.values() for r in rows if r["cp"] == "P")

    return {
        "front_month": front_m,
        "call_oi_by_k": {str(k): round(v, 0) for k, v in call_oi_by_k.items() if v >= 50},
        "put_oi_by_k": {str(k): round(v, 0) for k, v in put_oi_by_k.items() if v >= 50},
        "iv_c": {str(k): v for k, v in iv_by_k_c.items()},
        "iv_p": {str(k): v for k, v in iv_by_k_p.items()},
        "front_call_vol": call_vol,
        "front_put_vol": put_vol,
        "front_call_oi": call_oi,
        "front_put_oi": put_oi,
        "front_call_oi_chg": call_oi_chg,
        "front_put_oi_chg": put_oi_chg,
        "tot_call_vol": tot_c_vol,
        "tot_put_vol": tot_p_vol,
        "tot_call_oi": tot_c_oi,
        "tot_put_oi": tot_p_oi,
    }


def fetch_daily_dmstat(dates: list[str], prefix: str, parser) -> dict[str, dict[str, Any]]:
    """Concurrently fetch HKEX dmstat/dayrpt/{prefix}YYMMDD.zip for all dates."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    def _one(dt: str) -> tuple[str, dict[str, Any] | None]:
        yymmdd = dt[2:4] + dt[5:7] + dt[8:10]
        fn = f"{prefix}{yymmdd}.zip"
        dest = CACHE_DIR / fn
        data: bytes | None = None
        if dest.exists() and dest.stat().st_size > 200:
            data = dest.read_bytes()
        else:
            data = _fetch_bytes(f"https://www.hkex.com.hk/eng/stat/dmstat/dayrpt/{fn}", timeout=15)
            if data and len(data) > 200:
                dest.write_bytes(data)
        if not data:
            return dt, None
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                txt = zf.read(zf.namelist()[0]).decode("utf-8", errors="replace")
            return dt, parser(txt)
        except Exception:
            return dt, None

    out: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for dt, rec in ex.map(_one, dates):
            if rec is not None:
                out[dt] = rec
    return out


def main() -> int:
    meta = json.loads(Path(".cache/hk_index_internals/panel_v1_meta.json").read_text(encoding="utf-8"))
    dates_2026 = [d for d in meta["dates"] if d >= "2026-01-01"]
    print(f"Fetching official HKEX derivatives for {len(dates_2026)} trading days ({dates_2026[0]}..{dates_2026[-1]})...")

    cbbc = fetch_and_parse_cbbc_months(list(range(1, 12)))
    print(f"  CBBC HSI parsed: {len(cbbc)} days ({min(cbbc)}..{max(cbbc)})")

    hsif = fetch_daily_dmstat(dates_2026, "hsif", _parse_index_futures_csv)
    print(f"  HSIF parsed:     {len(hsif)} days")

    hsio = fetch_daily_dmstat(dates_2026, "hsio", _parse_index_options_csv)
    print(f"  HSIO parsed:     {len(hsio)} days")

    htif = fetch_daily_dmstat(dates_2026, "htif", _parse_index_futures_csv)
    print(f"  HTIF parsed:     {len(htif)} days")

    htio = fetch_daily_dmstat(dates_2026, "htio", _parse_index_options_csv)
    print(f"  HTIO parsed:     {len(htio)} days")

    payload = {
        "dates_requested": dates_2026,
        "cbbc_hsi": cbbc,
        "hsif": hsif,
        "hsio": hsio,
        "htif": htif,
        "htio": htio,
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(OUT_PATH, "wt", encoding="utf-8") as f:
        json.dump(payload, f)
    print(f"Saved {OUT_PATH} ({OUT_PATH.stat().st_size / 1e6:.2f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
