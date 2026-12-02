"""HKEX raw dqe contract-level parser, fetcher, and zero-safe option feature builder."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
import gzip
import json
import math
from pathlib import Path
import re
from typing import Any, Mapping, Sequence
import urllib.error
import urllib.request

from .splits import DEFAULT_CACHE_DIR, DEV_DQE_FILENAME, DEV_END

HKEX_DQE_URL = "https://www.hkex.com.hk/eng/stat/dmstat/dayrpt/dqe{yymmdd}.htm"
MONTH_MAP = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
# ---------------------------------------------------------------------------
# Zero-safe option math helpers (NEVER drop zero-prior or one-sided days!)
# ---------------------------------------------------------------------------

def _safe_div_floor(num: float, denom: float, floor: float = 1.0) -> float:
    """NaN-safe num / max(floor, denom); returns NaN whenever either operand is non-finite."""
    nf = float(num)
    df = float(denom)
    if not (math.isfinite(nf) and math.isfinite(df)):
        return math.nan
    return nf / max(float(floor), df)


def safe_vol_ratio(vol: float, med15: float, floor: float = 1.0) -> float:
    """Smoothed volume ratio: vol / max(floor, med15). Preserves NaN if input is unavailable, never div-by-0."""
    vf = float(vol)
    if not math.isfinite(vf):
        return math.nan
    v = max(0.0, vf)
    denom = max(float(floor), float(med15) if math.isfinite(med15) else 0.0)
    return v / denom


def safe_one_sided_share(side_vol: float, other_vol: float) -> float:
    """Call/(Call+Put) share in [0, 1]; returns 0.5 when both 0, 1.0 when other=0 & side>0, NaN if unavailable."""
    af = float(side_vol)
    bf = float(other_vol)
    if not (math.isfinite(af) and math.isfinite(bf)):
        return math.nan
    a = max(0.0, af)
    b = max(0.0, bf)
    total = a + b
    if total <= 0.0:
        return 0.5
    return a / total


def rolling_median_causal(values: Sequence[float], window: int = 15) -> list[float]:
    """Strictly causal trailing median over prior `window` observations (t-window .. t-1)."""
    out: list[float] = []
    n = len(values)
    for i in range(n):
        start = max(0, i - window)
        hist = [float(x) for x in values[start:i] if math.isfinite(x)]
        if not hist:
            out.append(0.0)
        else:
            hist.sort()
            m = len(hist)
            mid = m // 2
            out.append(hist[mid] if m % 2 == 1 else 0.5 * (hist[mid - 1] + hist[mid]))
    return out


# ---------------------------------------------------------------------------
# Raw HKEX dqeYYMMDD.htm parser & multi-threaded fetcher
# ---------------------------------------------------------------------------

_SUMMARY_ROW_RE = re.compile(
    r"^([A-Z0-9]{2,5})\s+.*?\((\d{5})\)\s+"
    r"([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+"
    r"([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+(\d+|-)\s*$"
)
_CLOSING_RE = re.compile(r"CLOSING PRICE HK\$\s*([\d,\.]+)")
_DATE_HDR_RE = re.compile(r"AS AT\s+(\d{1,2}\s+[A-Z]{3}\s+\d{4})")
_CONTRACT_RE = re.compile(
    r"^(\d{2}[A-Z]{3}\d{2}|[A-Z]{3}\d{2})\s+"
    r"([\d,]+(?:\.\d+)?)\s+([CP])\s+"
    r"([\d\.,-]+)\s+([\d\.,-]+)\s+([\d\.,-]+)\s+([\d\.,-]+)\s+"
    r"(?:([+\-\d,]+\.\d{2,3})\s+|([+\-\d,]+\.\d{2})|(-)\s+)([\d,]+|-)\s+([\d,]+)\s+([\d,]+)\s+([+\-\d,]+)\s*$"
)


def _parse_int(tok: str) -> int:
    t = tok.strip().replace(",", "")
    if not t or t == "-":
        return 0
    return int(t)


def _parse_exp_token(tok: str, trade_date: date) -> tuple[date | None, bool]:
    """Parse DDMMMYY or MMMYY contract expiry token. Returns (date_or_None, has_day)."""
    if len(tok) == 7 and tok[:2].isdigit():
        day = int(tok[:2])
        mon = MONTH_MAP.get(tok[2:5])
        yr = 2000 + int(tok[5:7])
        if mon is None:
            return None, False
        return date(yr, mon, day), True
    if len(tok) == 5:
        mon = MONTH_MAP.get(tok[:3])
        yr = 2000 + int(tok[3:5])
        if mon is None:
            return None, False
        # Placeholder last weekday of month; refined with monthly mode when needed.
        nxt = date(yr + (1 if mon == 12 else 0), 1 if mon == 12 else mon + 1, 1) - timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt -= timedelta(days=1)
        return nxt, False
    return None, False


def parse_hkex_dqe_html(
    html_text: str,
    trade_date_str: str,
    next_trading_date_str: str | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Parse one HKEX dqeYYMMDD.htm file into per-symbol contract aggregates & integrity audit.

    Verifies per-HKATS-class sum(contract vol/oi) == SUMMARY with 0 mismatch.
    Extracts fixed-deviation OTM (5%/10%/15%), IV-normalized OTM (z>=1.0/1.5),
    and exact DTE=1 (all weekly+monthly vs monthly-only).
    """
    trade_dt = date.fromisoformat(trade_date_str)
    next_td = date.fromisoformat(next_trading_date_str) if next_trading_date_str else None

    date_hdr_match = _DATE_HDR_RE.search(html_text)
    date_header_mismatch = 0
    if date_hdr_match:
        parts = date_hdr_match.group(1).split()
        try:
            hdr_dt = date(int(parts[2]), MONTH_MAP[parts[1]], int(parts[0]))
            if hdr_dt != trade_dt:
                date_header_mismatch = 1
        except Exception:
            date_header_mismatch = 1

    # 1. Parse SUMMARY table
    summary_pos = html_text.find('NAME="SUMMARY"')
    if summary_pos < 0:
        return {}, {"missing_summary": 1, "summary_mismatches": 0, "classes": 0, "contracts": 0}
    next_anchor = html_text.find("<A NAME=", summary_pos + 16)
    summary_sec = html_text[summary_pos:next_anchor] if next_anchor > 0 else html_text[summary_pos:]

    summary_map: dict[str, dict[str, Any]] = {}
    for ln in summary_sec.splitlines():
        m = _SUMMARY_ROW_RE.match(ln.strip())
        if not m:
            continue
        hkats = m.group(1)
        stock_code = f"HK.{m.group(2)}"
        summary_map[hkats] = {
            "symbol": stock_code,
            "tot_vol": _parse_int(m.group(3)),
            "tot_cv": _parse_int(m.group(4)),
            "tot_pv": _parse_int(m.group(5)),
            "tot_oi": _parse_int(m.group(6)),
            "tot_oi_c": _parse_int(m.group(7)),
            "tot_oi_p": _parse_int(m.group(8)),
            "summary_iv": float(m.group(9)) if m.group(9).isdigit() else 0.0,
        }

    # 2. Split class sections and parse contracts
    sec_re = re.compile(r'<A\s+NAME="([A-Z0-9]{2,5})">', re.I)
    anchors = [(m.group(1).upper(), m.start()) for m in sec_re.finditer(html_text)]
    class_contracts: dict[str, tuple[float, list[tuple[date | None, bool, float, str, float, int, int, int]]]] = {}
    expiry_votes_by_ym: dict[tuple[int, int], dict[date, int]] = {}

    total_contracts = 0
    summary_mismatches = 0
    mismatch_classes: list[str] = []
    quarantined_symbols: set[str] = set()

    for idx, (hkats, pos) in enumerate(anchors):
        if hkats == "SUMMARY" or hkats not in summary_map:
            continue
        end_pos = anchors[idx + 1][1] if idx + 1 < len(anchors) else len(html_text)
        sec = html_text[pos:end_pos]
        if "NIL" in sec and "CLOSING PRICE" not in sec:
            continue
        m_close = _CLOSING_RE.search(sec)
        spot = float(m_close.group(1).replace(",", "")) if m_close else 0.0

        rows: list[tuple[date | None, bool, float, str, float, int, int, int]] = []
        cv_sum = pv_sum = oic_sum = oip_sum = 0
        seen_ym_dates: set[date] = set()

        for ln in sec.splitlines():
            s = ln.strip()
            if not s or not (s[0].isdigit() or s[:3] in MONTH_MAP):
                continue
            mc = _CONTRACT_RE.match(s)
            if not mc:
                continue
            exp_dt, has_day = _parse_exp_token(mc.group(1), trade_dt)
            strike = float(mc.group(2).replace(",", ""))
            cp = mc.group(3)
            iv_tok = mc.group(11).replace(",", "")
            iv_val = float(iv_tok) if iv_tok.isdigit() else 0.0
            vol = _parse_int(mc.group(12))
            oi = _parse_int(mc.group(13))
            oi_chg = _parse_int(mc.group(14))
            rows.append((exp_dt, has_day, strike, cp, iv_val, vol, oi, oi_chg))
            total_contracts += 1
            if cp == "C":
                cv_sum += vol
                oic_sum += oi
            else:
                pv_sum += vol
                oip_sum += oi
            if exp_dt is not None and has_day:
                seen_ym_dates.add(exp_dt)

        smeta = summary_map[hkats]
        if (
            cv_sum != smeta["tot_cv"]
            or pv_sum != smeta["tot_pv"]
            or oic_sum != smeta["tot_oi_c"]
            or oip_sum != smeta["tot_oi_p"]
        ):
            summary_mismatches += 1
            mismatch_classes.append(hkats)
            quarantined_symbols.add(smeta["symbol"])
            continue  # Quarantine whole symbol for this date so partial totals are never published!

        for d in seen_ym_dates:
            ym = (d.year, d.month)
            bucket = expiry_votes_by_ym.setdefault(ym, {})
            bucket[d] = bucket.get(d, 0) + 1

        class_contracts[hkats] = (spot, rows)

    def _penultimate_weekday(ym_pair: tuple[int, int]) -> date:
        yr, mo = ym_pair
        last_day = date(yr + (1 if mo == 12 else 0), 1 if mo == 12 else mo + 1, 1) - timedelta(days=1)
        wds: list[date] = []
        cur_d = last_day
        while len(wds) < 2:
            if cur_d.weekday() < 5:
                wds.append(cur_d)
            cur_d -= timedelta(days=1)
        return wds[1]

    # Identify official monthly expiry date per (year, month) as the modal month-end date (day >= 25)
    # so a single weekly contract on partial DQE input can NEVER hijack the monthly expiry classification.
    monthly_expiry_by_ym: dict[tuple[int, int], date] = {}
    for ym, votes in expiry_votes_by_ym.items():
        month_end_votes = {d: cnt for d, cnt in votes.items() if d.day >= 25}
        if month_end_votes:
            monthly_expiry_by_ym[ym] = max(month_end_votes.items(), key=lambda kv: (kv[1], kv[0]))[0]
        else:
            monthly_expiry_by_ym[ym] = _penultimate_weekday(ym)

    # 3. Aggregate per underlying symbol (skipping any symbol with a quarantined class)
    per_symbol: dict[str, dict[str, Any]] = {}
    for hkats, (spot, rows) in class_contracts.items():
        smeta = summary_map[hkats]
        sym = smeta["symbol"]
        if sym in quarantined_symbols:
            continue
        rec = per_symbol.get(sym)
        if rec is None:
            rec = {
                "spot": spot,
                "tot_vol": 0, "tot_cv": 0, "tot_pv": 0,
                "tot_oi_c": 0, "tot_oi_p": 0,
                "otm5_cv": 0, "otm5_pv": 0, "otm5_cd": 0, "otm5_pd": 0,
                "otm10_cv": 0, "otm10_pv": 0, "otm10_cd": 0, "otm10_pd": 0,
                "otm15_cv": 0, "otm15_pv": 0,
                "iv_otm10_cv": 0, "iv_otm10_pv": 0,
                "iv_otm15_cv": 0, "iv_otm15_pv": 0,
                "has_1dte_all": 0, "has_1dte_monthly": 0,
                "dte1_all_cv": 0, "dte1_all_pv": 0,
                "dte1_all_otm5_cv": 0, "dte1_all_otm5_pv": 0,
                "dte1_all_otm10_cv": 0, "dte1_all_otm10_pv": 0,
                "dte1_all_iv10_cv": 0, "dte1_all_iv10_pv": 0,
                "dte1_mon_cv": 0, "dte1_mon_pv": 0,
                "dte1_mon_otm5_cv": 0, "dte1_mon_otm5_pv": 0,
                "dte1_mon_otm10_cv": 0, "dte1_mon_otm10_pv": 0,
                "dte1_mon_iv10_cv": 0, "dte1_mon_iv10_pv": 0,
                "iv_c5_num": 0.0, "iv_c5_den": 0.0,
                "iv_p5_num": 0.0, "iv_p5_den": 0.0,
            }
            per_symbol[sym] = rec
        elif rec["spot"] <= 0.0 and spot > 0.0:
            rec["spot"] = spot

        rec["tot_vol"] += smeta["tot_vol"]
        rec["tot_cv"] += smeta["tot_cv"]
        rec["tot_pv"] += smeta["tot_pv"]
        rec["tot_oi_c"] += smeta["tot_oi_c"]
        rec["tot_oi_p"] += smeta["tot_oi_p"]

        if spot <= 0.0:
            # Missing closing spot prevents contract-level classification: preserve unknown (None -> NaN)
            # instead of publishing fabricated zeros.
            rec["has_1dte_all"] = None
            rec["has_1dte_monthly"] = None
            continue
        fallback_iv = smeta["summary_iv"] if smeta["summary_iv"] > 0 else 35.0

        for exp_dt, has_day, strike, cp, iv_val, vol, oi, oi_chg in rows:
            if exp_dt is None:
                continue
            ym = (exp_dt.year, exp_dt.month)
            mon_exp = monthly_expiry_by_ym.get(ym) or _penultimate_weekday(ym)
            if not has_day:
                exp_dt = mon_exp
            is_monthly = (not has_day) or (exp_dt == mon_exp)

            if next_td is not None:
                is_1dte = (exp_dt == next_td)
            else:
                cal_diff = (exp_dt - trade_dt).days
                is_1dte = (cal_diff == 1) or (trade_dt.weekday() == 4 and cal_diff == 3)

            if is_1dte:
                rec["has_1dte_all"] = 1
                if is_monthly:
                    rec["has_1dte_monthly"] = 1

            # Fixed strike deviation OTM
            if cp == "C":
                dev = (strike - spot) / spot
            else:
                dev = (spot - strike) / spot

            # IV-normalized OTM distance z = ln(OTM_ratio) / (sigma * sqrt(T))
            dte_cal = max(1, (exp_dt - trade_dt).days)
            sigma = min(2.50, max(0.10, (iv_val if iv_val > 0 else fallback_iv) / 100.0))
            denom_z = sigma * math.sqrt(dte_cal / 365.0)
            z_otm = (math.log(strike / spot) if cp == "C" else math.log(spot / strike)) / max(1e-6, denom_z)

            # Near-5% OTM IV tracking for skew
            if 0.03 <= dev <= 0.08 and iv_val > 0:
                w = max(1, vol)
                if cp == "C":
                    rec["iv_c5_num"] += iv_val * w
                    rec["iv_c5_den"] += w
                else:
                    rec["iv_p5_num"] += iv_val * w
                    rec["iv_p5_den"] += w

            if vol == 0 and oi_chg == 0:
                continue

            if dev >= 0.05:
                if cp == "C":
                    rec["otm5_cv"] += vol
                    rec["otm5_cd"] += oi_chg
                else:
                    rec["otm5_pv"] += vol
                    rec["otm5_pd"] += oi_chg
            if dev >= 0.10:
                if cp == "C":
                    rec["otm10_cv"] += vol
                    rec["otm10_cd"] += oi_chg
                else:
                    rec["otm10_pv"] += vol
                    rec["otm10_pd"] += oi_chg
            if dev >= 0.15:
                if cp == "C":
                    rec["otm15_cv"] += vol
                else:
                    rec["otm15_pv"] += vol

            if z_otm >= 1.0:
                if cp == "C":
                    rec["iv_otm10_cv"] += vol
                else:
                    rec["iv_otm10_pv"] += vol
            if z_otm >= 1.5:
                if cp == "C":
                    rec["iv_otm15_cv"] += vol
                else:
                    rec["iv_otm15_pv"] += vol

            if is_1dte and vol > 0:
                if cp == "C":
                    rec["dte1_all_cv"] += vol
                    if dev >= 0.05:
                        rec["dte1_all_otm5_cv"] += vol
                    if dev >= 0.10:
                        rec["dte1_all_otm10_cv"] += vol
                    if z_otm >= 1.0:
                        rec["dte1_all_iv10_cv"] += vol
                    if is_monthly:
                        rec["dte1_mon_cv"] += vol
                        if dev >= 0.05:
                            rec["dte1_mon_otm5_cv"] += vol
                        if dev >= 0.10:
                            rec["dte1_mon_otm10_cv"] += vol
                        if z_otm >= 1.0:
                            rec["dte1_mon_iv10_cv"] += vol
                else:
                    rec["dte1_all_pv"] += vol
                    if dev >= 0.05:
                        rec["dte1_all_otm5_pv"] += vol
                    if dev >= 0.10:
                        rec["dte1_all_otm10_pv"] += vol
                    if z_otm >= 1.0:
                        rec["dte1_all_iv10_pv"] += vol
                    if is_monthly:
                        rec["dte1_mon_pv"] += vol
                        if dev >= 0.05:
                            rec["dte1_mon_otm5_pv"] += vol
                        if dev >= 0.10:
                            rec["dte1_mon_otm10_pv"] += vol
                        if z_otm >= 1.0:
                            rec["dte1_mon_iv10_pv"] += vol

    # Finalize IV averages & remove scratch accumulators
    for rec in per_symbol.values():
        rec["iv_c5"] = round(rec.pop("iv_c5_num") / rec.pop("iv_c5_den"), 2) if rec["iv_c5_den"] > 0 else 0.0
        rec["iv_p5"] = round(rec.pop("iv_p5_num") / rec.pop("iv_p5_den"), 2) if rec["iv_p5_den"] > 0 else 0.0

    audit = {
        "date": trade_date_str,
        "classes": len(class_contracts),
        "symbols": len(per_symbol),
        "contracts": total_contracts,
        "summary_mismatches": summary_mismatches,
        "mismatch_classes": mismatch_classes,
        "date_header_mismatch": date_header_mismatch,
        "missing_summary": 0,
    }
    return per_symbol, audit


def _fetch_one_dqe(trade_date_str: str, next_td: str | None, timeout: float = 15.0) -> tuple[str, str, Any]:
    yymmdd = trade_date_str[2:4] + trade_date_str[5:7] + trade_date_str[8:10]
    url = HKEX_DQE_URL.format(yymmdd=yymmdd)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("latin-1", errors="replace")
            parsed, audit = parse_hkex_dqe_html(raw, trade_date_str, next_td)
            return trade_date_str, "ok", (parsed, audit)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return trade_date_str, "404", None
            if attempt == 1:
                return trade_date_str, f"http_{exc.code}", None
        except Exception as exc:
            if attempt == 1:
                return trade_date_str, f"err:{type(exc).__name__}", None
    return trade_date_str, "err", None


def fetch_hkex_dqe_range(
    start_date: str = "2025-11-25",
    end_date: str = "2026-11-27",
    *,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    max_workers: int = 12,
    known_trading_days: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Concurrently fetch raw HKEX dqeYYMMDD.htm across date range (0 OpenD quota),
    verify 0 SUMMARY mismatch, write full cache, and immediately physically truncate
    a dev-only file (<= DEV_END) so research processes never read sealed dates.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    if known_trading_days:
        dates = [d for d in sorted(known_trading_days) if start_date <= d <= end_date]
    else:
        cur = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
        dates = []
        while cur <= end:
            if cur.weekday() < 5:
                dates.append(cur.isoformat())
            cur += timedelta(days=1)

    next_td_map = {dates[i]: (dates[i + 1] if i + 1 < len(dates) else None) for i in range(len(dates))}

    full_by_sym: dict[str, dict[str, dict[str, Any]]] = {}
    ok_dates: list[str] = []
    missing_404: list[str] = []
    failed_dates: dict[str, str] = {}
    total_mismatches = 0
    total_contracts = 0
    date_header_mismatches = 0

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_fetch_one_dqe, d, next_td_map[d]) for d in dates]
        for fut in as_completed(futs):
            d_str, status, payload = fut.result()
            if status == "ok":
                per_sym, audit = payload
                ok_dates.append(d_str)
                total_mismatches += audit["summary_mismatches"]
                total_contracts += audit["contracts"]
                date_header_mismatches += audit["date_header_mismatch"]
                for sym, rec in per_sym.items():
                    full_by_sym.setdefault(sym, {})[d_str] = rec
            elif status == "404":
                missing_404.append(d_str)
            else:
                failed_dates[d_str] = status

    ok_dates.sort()
    missing_404.sort()

    # Physical truncation: dev file contains strictly dates <= DEV_END (never >= SEALED_TEST_START)
    dev_by_sym: dict[str, dict[str, dict[str, Any]]] = {}
    for sym, day_map in full_by_sym.items():
        dev_days = {d: rec for d, rec in day_map.items() if d <= DEV_END}
        if dev_days:
            dev_by_sym[sym] = dev_days

    full_path = cache_dir / "hkex_dqe_raw_full.json.gz"
    dev_path = cache_dir / DEV_DQE_FILENAME
    audit_path = cache_dir / "hkex_dqe_audit.json"

    with gzip.open(full_path, "wt", encoding="utf-8") as f:
        json.dump(full_by_sym, f, separators=(",", ":"))
    with gzip.open(dev_path, "wt", encoding="utf-8") as f:
        json.dump(dev_by_sym, f, separators=(",", ":"))

    audit_summary = {
        "requested_range": [start_date, end_date],
        "fetched_range": [ok_dates[0], ok_dates[-1]] if ok_dates else [],
        "days_requested": len(dates),
        "days_fetched": len(ok_dates),
        "days_404": len(missing_404),
        "days_failed": len(failed_dates),
        "failed_dates": failed_dates,
        "symbols_count": len(full_by_sym),
        "total_contracts_parsed": total_contracts,
        "summary_mismatches": total_mismatches,
        "date_header_mismatches": date_header_mismatches,
        "dev_cutoff": DEV_END,
        "dev_days_count": len([d for d in ok_dates if d <= DEV_END]),
        "dev_path": str(dev_path),
    }
    audit_path.write_text(json.dumps(audit_summary, indent=2, ensure_ascii=False), encoding="utf-8")
    return audit_summary


# ---------------------------------------------------------------------------
# HKEX daily option feature builder (zero-safe + 21-field fallback)
# ---------------------------------------------------------------------------

def build_hkex_option_features_for_symbol(
    raw_day_map: Mapping[str, Mapping[str, Any]],
    fallback_day_map: Mapping[str, Mapping[str, Any]] | None,
    dates: Sequence[str],
) -> dict[str, dict[str, float]]:
    """Build strictly causal T-1 zero-safe hkex_options features for each trading date T.

    For trade date T, features come from the most recent available HKEX report strictly < T
    (i.e. T-1 20:30 ready), with 15-day trailing medians computed strictly <= T-1.
    """
    # Collect chronologically sorted records across all available option dates
    all_opt_dates = sorted(set(raw_day_map.keys()) | set(fallback_day_map.keys() if fallback_day_map else ()))
    if not all_opt_dates:
        return {}

    def _f(rec: Mapping[str, Any], key: str) -> float:
        val = rec.get(key)
        return float(val) if val is not None else math.nan

    def _get_rec(d: str) -> dict[str, float]:
        r = raw_day_map.get(d)
        fb = fallback_day_map.get(d) if fallback_day_map else None
        if r is not None:
            return {
                "tot_vol": _f(r, "tot_vol"),
                "tot_cv": _f(r, "tot_cv"),
                "tot_pv": _f(r, "tot_pv"),
                "tot_oi_c": _f(r, "tot_oi_c"),
                "tot_oi_p": _f(r, "tot_oi_p"),
                "otm5_cv": _f(r, "otm5_cv"),
                "otm5_pv": _f(r, "otm5_pv"),
                "otm5_cd": _f(r, "otm5_cd"),
                "otm5_pd": _f(r, "otm5_pd"),
                "otm10_cv": _f(r, "otm10_cv"),
                "otm10_pv": _f(r, "otm10_pv"),
                "otm10_cd": _f(r, "otm10_cd"),
                "otm10_pd": _f(r, "otm10_pd"),
                "otm15_cv": _f(r, "otm15_cv"),
                "otm15_pv": _f(r, "otm15_pv"),
                "iv_otm10_cv": _f(r, "iv_otm10_cv"),
                "iv_otm10_pv": _f(r, "iv_otm10_pv"),
                "iv_otm15_cv": _f(r, "iv_otm15_cv"),
                "iv_otm15_pv": _f(r, "iv_otm15_pv"),
                "has_1dte_all": _f(r, "has_1dte_all"),
                "has_1dte_monthly": _f(r, "has_1dte_monthly"),
                "dte1_all_cv": _f(r, "dte1_all_cv"),
                "dte1_all_pv": _f(r, "dte1_all_pv"),
                "dte1_all_otm5_cv": _f(r, "dte1_all_otm5_cv"),
                "dte1_all_otm5_pv": _f(r, "dte1_all_otm5_pv"),
                "dte1_all_otm10_cv": _f(r, "dte1_all_otm10_cv"),
                "dte1_all_otm10_pv": _f(r, "dte1_all_otm10_pv"),
                "dte1_all_iv10_cv": _f(r, "dte1_all_iv10_cv"),
                "dte1_all_iv10_pv": _f(r, "dte1_all_iv10_pv"),
                "dte1_mon_cv": _f(r, "dte1_mon_cv"),
                "dte1_mon_pv": _f(r, "dte1_mon_pv"),
                "dte1_mon_otm5_cv": _f(r, "dte1_mon_otm5_cv"),
                "dte1_mon_otm5_pv": _f(r, "dte1_mon_otm5_pv"),
                "dte1_mon_otm10_cv": _f(r, "dte1_mon_otm10_cv"),
                "dte1_mon_otm10_pv": _f(r, "dte1_mon_otm10_pv"),
                "dte1_mon_iv10_cv": _f(r, "dte1_mon_iv10_cv"),
                "dte1_mon_iv10_pv": _f(r, "dte1_mon_iv10_pv"),
                "iv_c5": _f(r, "iv_c5"),
                "iv_p5": _f(r, "iv_p5"),
            }
        # 21-field legacy fallback when raw dqe was unavailable for a historical date:
        # Leave contract-level fields that do NOT exist in legacy schema as NaN (never fabricate!).
        assert fb is not None
        nan = math.nan
        dte1_cv = float(fb.get("dte1_cv", 0.0))
        dte1_pv = float(fb.get("dte1_pv", 0.0))
        has1 = float(fb.get("has_1dte", 0.0))
        return {
            "tot_vol": float(fb.get("tot_vol", 0.0)),
            "tot_cv": float(fb.get("tot_cv", 0.0)),
            "tot_pv": float(fb.get("tot_pv", 0.0)),
            "tot_oi_c": float(fb.get("tot_oi_c", 0.0)),
            "tot_oi_p": float(fb.get("tot_oi_p", 0.0)),
            "otm5_cv": float(fb.get("otm_cv", 0.0)),
            "otm5_pv": float(fb.get("otm_pv", 0.0)),
            "otm5_cd": float(fb.get("otm_cd", 0.0)),
            "otm5_pd": float(fb.get("otm_pd", 0.0)),
            "otm10_cv": nan,
            "otm10_pv": nan,
            "otm10_cd": nan,
            "otm10_pd": nan,
            "otm15_cv": nan,
            "otm15_pv": nan,
            "iv_otm10_cv": nan,
            "iv_otm10_pv": nan,
            "iv_otm15_cv": nan,
            "iv_otm15_pv": nan,
            "has_1dte_all": has1,
            "has_1dte_monthly": nan,
            "dte1_all_cv": dte1_cv,
            "dte1_all_pv": dte1_pv,
            "dte1_all_otm5_cv": nan,
            "dte1_all_otm5_pv": nan,
            "dte1_all_otm10_cv": nan,
            "dte1_all_otm10_pv": nan,
            "dte1_all_iv10_cv": nan,
            "dte1_all_iv10_pv": nan,
            "dte1_mon_cv": nan,
            "dte1_mon_pv": nan,
            "dte1_mon_otm5_cv": nan,
            "dte1_mon_otm5_pv": nan,
            "dte1_mon_otm10_cv": nan,
            "dte1_mon_otm10_pv": nan,
            "dte1_mon_iv10_cv": nan,
            "dte1_mon_iv10_pv": nan,
            "iv_c5": float(fb.get("iv_c5", 0.0)),
            "iv_p5": float(fb.get("iv_p5", 0.0)),
        }

    recs = [_get_rec(d) for d in all_opt_dates]
    series_keys = [
        "tot_vol", "otm5_cv", "otm5_pv", "otm10_cv", "otm10_pv",
        "otm15_cv", "otm15_pv", "iv_otm10_cv", "iv_otm10_pv", "iv_otm15_cv", "iv_otm15_pv",
    ]
    meds: dict[str, list[float]] = {
        k: rolling_median_causal([r[k] for r in recs], 15) for k in series_keys
    }
    med_otm5_tot = rolling_median_causal([r["otm5_cv"] + r["otm5_pv"] for r in recs], 15)
    med_otm10_tot = rolling_median_causal([r["otm10_cv"] + r["otm10_pv"] for r in recs], 15)
    med_otm15_tot = rolling_median_causal([r["otm15_cv"] + r["otm15_pv"] for r in recs], 15)
    med_iv10_tot = rolling_median_causal([r["iv_otm10_cv"] + r["iv_otm10_pv"] for r in recs], 15)
    med_iv15_tot = rolling_median_causal([r["iv_otm15_cv"] + r["iv_otm15_pv"] for r in recs], 15)
    med_cv_tot = rolling_median_causal([r["tot_cv"] for r in recs], 15)
    med_pv_tot = rolling_median_causal([r["tot_pv"] for r in recs], 15)

    by_opt_date: dict[str, dict[str, float]] = {}
    skew_hist: list[float] = []
    days_since_mon = 99
    for i, d in enumerate(all_opt_dates):
        r = recs[i]
        o5_tot = r["otm5_cv"] + r["otm5_pv"]
        o10_tot = r["otm10_cv"] + r["otm10_pv"]
        o15_tot = r["otm15_cv"] + r["otm15_pv"]
        iv10_tot = r["iv_otm10_cv"] + r["iv_otm10_pv"]
        iv15_tot = r["iv_otm15_cv"] + r["iv_otm15_pv"]
        oi_chg_abs = abs(r["otm5_cd"]) + abs(r["otm5_pd"])
        tot_oi = r["tot_oi_c"] + r["tot_oi_p"]

        # Causal previous-day OI & call share deltas
        if i > 0:
            prev_r = recs[i - 1]
            prev_tot_oi = prev_r["tot_oi_c"] + prev_r["tot_oi_p"]
            oi_tot_chg = _safe_div_floor(tot_oi - prev_tot_oi, prev_tot_oi, 1.0)
            oi_c_chg = _safe_div_floor(r["tot_oi_c"] - prev_r["tot_oi_c"], prev_r["tot_oi_c"], 1.0)
            oi_p_chg = _safe_div_floor(r["tot_oi_p"] - prev_r["tot_oi_p"], prev_r["tot_oi_p"], 1.0)
            prev_cs = safe_one_sided_share(prev_r["tot_cv"], prev_r["tot_pv"])
            cur_cs = safe_one_sided_share(r["tot_cv"], r["tot_pv"])
            cs_chg_1d = cur_cs - prev_cs if (math.isfinite(cur_cs) and math.isfinite(prev_cs)) else math.nan
            was_1dte_all_p1 = prev_r["has_1dte_all"]
            was_1dte_mon_p1 = prev_r["has_1dte_monthly"]
            prev_mon_iv10_cv_ratio = safe_vol_ratio(prev_r["dte1_mon_iv10_cv"], meds["iv_otm10_cv"][i - 1])
            prev_mon_iv10_cs = safe_one_sided_share(prev_r["dte1_mon_iv10_cv"], prev_r["dte1_mon_iv10_pv"])
        else:
            oi_tot_chg = 0.0
            oi_c_chg = 0.0
            oi_p_chg = 0.0
            cs_chg_1d = 0.0
            was_1dte_all_p1 = 0.0
            was_1dte_mon_p1 = 0.0
            prev_mon_iv10_cv_ratio = 0.0
            prev_mon_iv10_cs = 0.5
        was_1dte_mon_p2 = recs[i - 2]["has_1dte_monthly"] if i >= 2 else 0.0

        # Causal days since monthly 1DTE
        if not math.isfinite(r["has_1dte_monthly"]):
            d_since_mon_val = math.nan
        else:
            if r["has_1dte_monthly"] >= 1.0:
                days_since_mon = 0
            elif days_since_mon < 99:
                days_since_mon += 1
            d_since_mon_val = float(days_since_mon)

        # NaN-safe deep OTM OI diff & shares
        if math.isfinite(r["otm10_cd"]) and math.isfinite(r["otm10_pd"]):
            o10_cd_abs = abs(r["otm10_cd"]) + abs(r["otm10_pd"])
            otm10_oi_diff = (r["otm10_cd"] - r["otm10_pd"]) / max(1.0, o10_cd_abs)
        else:
            otm10_oi_diff = math.nan

        deep_otm_sh = _safe_div_floor(o10_tot, r["tot_vol"], 1.0)
        iv10_tot_sh = _safe_div_floor(iv10_tot, r["tot_vol"], 1.0)

        # 3-day trailing mean OTM / IV10 volume ratios (strictly <= i)
        w3 = recs[max(0, i - 2):i + 1]
        o5_cv_w3 = [x["otm5_cv"] for x in w3 if math.isfinite(x["otm5_cv"])]
        o5_cv_3d_ratio = (
            safe_vol_ratio(sum(o5_cv_w3) / len(o5_cv_w3), meds["otm5_cv"][i])
            if (math.isfinite(r["otm5_cv"]) and o5_cv_w3)
            else math.nan
        )
        iv10_cv_w3 = [x["iv_otm10_cv"] for x in w3 if math.isfinite(x["iv_otm10_cv"])]
        iv10_pv_w3 = [x["iv_otm10_pv"] for x in w3 if math.isfinite(x["iv_otm10_pv"])]
        iv10_cv_3d_ratio = safe_vol_ratio(sum(iv10_cv_w3) / len(iv10_cv_w3), meds["iv_otm10_cv"][i]) if (math.isfinite(r["iv_otm10_cv"]) and iv10_cv_w3) else math.nan
        iv10_pv_3d_ratio = safe_vol_ratio(sum(iv10_pv_w3) / len(iv10_pv_w3), meds["iv_otm10_pv"][i]) if (math.isfinite(r["iv_otm10_pv"]) and iv10_pv_w3) else math.nan

        # Causal 20d z-score of IV skew
        iv_skew = r["iv_c5"] - r["iv_p5"]
        skew_hist.append(iv_skew)
        sw = [x for x in skew_hist[-20:] if math.isfinite(x)]
        if not math.isfinite(iv_skew):
            iv_skew_z = math.nan
        elif len(sw) >= 5:
            sm = sum(sw) / len(sw)
            sv = math.sqrt(sum((x - sm) ** 2 for x in sw) / len(sw))
            iv_skew_z = (iv_skew - sm) / max(1.0, sv)
        else:
            iv_skew_z = 0.0

        if not (math.isfinite(r["has_1dte_monthly"]) and math.isfinite(r["has_1dte_all"])):
            is_weekly_only = math.nan
        else:
            is_weekly_only = 1.0 if (r["has_1dte_all"] >= 1.0 and r["has_1dte_monthly"] < 1.0) else 0.0
        if not math.isfinite(r["has_1dte_monthly"]):
            has_1dte_quarterly = math.nan
        else:
            has_1dte_quarterly = 1.0 if (r["has_1dte_monthly"] >= 1.0 and int(d[5:7]) in (3, 6, 9, 12)) else 0.0

        by_opt_date[d] = {
            "opt_has_data": 1.0,
            "opt_tot_vol": r["tot_vol"],
            "opt_tot_vol_ratio": safe_vol_ratio(r["tot_vol"], meds["tot_vol"][i]),
            "opt_call_share": safe_one_sided_share(r["tot_cv"], r["tot_pv"]),
            "opt_put_share": safe_one_sided_share(r["tot_pv"], r["tot_cv"]),
            "opt_oi_pc_ratio": _safe_div_floor(r["tot_oi_p"], r["tot_oi_c"], 1.0),
            "opt_otm5_cv": r["otm5_cv"],
            "opt_otm5_pv": r["otm5_pv"],
            "opt_otm5_vol_ratio": safe_vol_ratio(o5_tot, med_otm5_tot[i]),
            "opt_otm5_cv_ratio": safe_vol_ratio(r["otm5_cv"], meds["otm5_cv"][i]),
            "opt_otm5_pv_ratio": safe_vol_ratio(r["otm5_pv"], meds["otm5_pv"][i]),
            "opt_otm5_call_share": safe_one_sided_share(r["otm5_cv"], r["otm5_pv"]),
            "opt_otm5_put_share": safe_one_sided_share(r["otm5_pv"], r["otm5_cv"]),
            "opt_otm10_cv": r["otm10_cv"],
            "opt_otm10_pv": r["otm10_pv"],
            "opt_otm10_vol_ratio": safe_vol_ratio(o10_tot, med_otm10_tot[i]),
            "opt_otm10_cv_ratio": safe_vol_ratio(r["otm10_cv"], meds["otm10_cv"][i]),
            "opt_otm10_pv_ratio": safe_vol_ratio(r["otm10_pv"], meds["otm10_pv"][i]),
            "opt_otm10_call_share": safe_one_sided_share(r["otm10_cv"], r["otm10_pv"]),
            "opt_otm10_put_share": safe_one_sided_share(r["otm10_pv"], r["otm10_cv"]),
            "opt_otm15_cv": r["otm15_cv"],
            "opt_otm15_pv": r["otm15_pv"],
            "opt_otm15_vol_ratio": safe_vol_ratio(o15_tot, med_otm15_tot[i]),
            "opt_otm15_cv_ratio": safe_vol_ratio(r["otm15_cv"], meds["otm15_cv"][i]),
            "opt_otm15_pv_ratio": safe_vol_ratio(r["otm15_pv"], meds["otm15_pv"][i]),
            "opt_otm15_call_share": safe_one_sided_share(r["otm15_cv"], r["otm15_pv"]),
            "opt_otm15_put_share": safe_one_sided_share(r["otm15_pv"], r["otm15_cv"]),
            "opt_iv_otm10_cv": r["iv_otm10_cv"],
            "opt_iv_otm10_pv": r["iv_otm10_pv"],
            "opt_iv_otm10_vol_ratio": safe_vol_ratio(iv10_tot, med_iv10_tot[i]),
            "opt_iv_otm10_cv_ratio": safe_vol_ratio(r["iv_otm10_cv"], meds["iv_otm10_cv"][i]),
            "opt_iv_otm10_pv_ratio": safe_vol_ratio(r["iv_otm10_pv"], meds["iv_otm10_pv"][i]),
            "opt_iv_otm10_call_share": safe_one_sided_share(r["iv_otm10_cv"], r["iv_otm10_pv"]),
            "opt_iv_otm10_put_share": safe_one_sided_share(r["iv_otm10_pv"], r["iv_otm10_cv"]),
            "opt_iv_otm15_cv": r["iv_otm15_cv"],
            "opt_iv_otm15_pv": r["iv_otm15_pv"],
            "opt_iv_otm15_vol_ratio": safe_vol_ratio(iv15_tot, med_iv15_tot[i]),
            "opt_iv_otm15_cv_ratio": safe_vol_ratio(r["iv_otm15_cv"], meds["iv_otm15_cv"][i]),
            "opt_iv_otm15_pv_ratio": safe_vol_ratio(r["iv_otm15_pv"], meds["iv_otm15_pv"][i]),
            "opt_iv_otm15_call_share": safe_one_sided_share(r["iv_otm15_cv"], r["iv_otm15_pv"]),
            "opt_iv_otm15_put_share": safe_one_sided_share(r["iv_otm15_pv"], r["iv_otm15_cv"]),
            "opt_has_1dte_all": r["has_1dte_all"],
            "opt_has_1dte_monthly": r["has_1dte_monthly"],
            # Normalize 1DTE volumes against stock's normal daily total/OTM median (since 1DTE only occurs on expiry-1 days)
            "opt_dte1_all_vol_ratio": safe_vol_ratio(r["dte1_all_cv"] + r["dte1_all_pv"], meds["tot_vol"][i]),
            "opt_dte1_all_cv_ratio": safe_vol_ratio(r["dte1_all_cv"], med_cv_tot[i]),
            "opt_dte1_all_pv_ratio": safe_vol_ratio(r["dte1_all_pv"], med_pv_tot[i]),
            "opt_dte1_all_call_share": safe_one_sided_share(r["dte1_all_cv"], r["dte1_all_pv"]),
            "opt_dte1_all_put_share": safe_one_sided_share(r["dte1_all_pv"], r["dte1_all_cv"]),
            "opt_dte1_all_otm5_vol_ratio": safe_vol_ratio(r["dte1_all_otm5_cv"] + r["dte1_all_otm5_pv"], med_otm5_tot[i]),
            "opt_dte1_all_otm5_cv_ratio": safe_vol_ratio(r["dte1_all_otm5_cv"], meds["otm5_cv"][i]),
            "opt_dte1_all_otm5_pv_ratio": safe_vol_ratio(r["dte1_all_otm5_pv"], meds["otm5_pv"][i]),
            "opt_dte1_all_otm5_call_share": safe_one_sided_share(r["dte1_all_otm5_cv"], r["dte1_all_otm5_pv"]),
            "opt_dte1_all_otm10_vol_ratio": safe_vol_ratio(r["dte1_all_otm10_cv"] + r["dte1_all_otm10_pv"], med_otm10_tot[i]),
            "opt_dte1_all_otm10_cv_ratio": safe_vol_ratio(r["dte1_all_otm10_cv"], meds["otm10_cv"][i]),
            "opt_dte1_all_otm10_pv_ratio": safe_vol_ratio(r["dte1_all_otm10_pv"], meds["otm10_pv"][i]),
            "opt_dte1_all_otm10_call_share": safe_one_sided_share(r["dte1_all_otm10_cv"], r["dte1_all_otm10_pv"]),
            "opt_dte1_all_iv10_vol_ratio": safe_vol_ratio(r["dte1_all_iv10_cv"] + r["dte1_all_iv10_pv"], med_iv10_tot[i]),
            "opt_dte1_all_iv10_cv_ratio": safe_vol_ratio(r["dte1_all_iv10_cv"], meds["iv_otm10_cv"][i]),
            "opt_dte1_all_iv10_pv_ratio": safe_vol_ratio(r["dte1_all_iv10_pv"], meds["iv_otm10_pv"][i]),
            "opt_dte1_all_iv10_call_share": safe_one_sided_share(r["dte1_all_iv10_cv"], r["dte1_all_iv10_pv"]),
            "opt_dte1_all_iv10_put_share": safe_one_sided_share(r["dte1_all_iv10_pv"], r["dte1_all_iv10_cv"]),
            "opt_dte1_all_iv10_cv": r["dte1_all_iv10_cv"],
            "opt_dte1_all_iv10_pv": r["dte1_all_iv10_pv"],
            "opt_dte1_mon_vol_ratio": safe_vol_ratio(r["dte1_mon_cv"] + r["dte1_mon_pv"], meds["tot_vol"][i]),
            "opt_dte1_mon_cv_ratio": safe_vol_ratio(r["dte1_mon_cv"], med_cv_tot[i]),
            "opt_dte1_mon_pv_ratio": safe_vol_ratio(r["dte1_mon_pv"], med_pv_tot[i]),
            "opt_dte1_mon_call_share": safe_one_sided_share(r["dte1_mon_cv"], r["dte1_mon_pv"]),
            "opt_dte1_mon_put_share": safe_one_sided_share(r["dte1_mon_pv"], r["dte1_mon_cv"]),
            "opt_dte1_mon_otm5_vol_ratio": safe_vol_ratio(r["dte1_mon_otm5_cv"] + r["dte1_mon_otm5_pv"], med_otm5_tot[i]),
            "opt_dte1_mon_otm5_cv_ratio": safe_vol_ratio(r["dte1_mon_otm5_cv"], meds["otm5_cv"][i]),
            "opt_dte1_mon_otm5_pv_ratio": safe_vol_ratio(r["dte1_mon_otm5_pv"], meds["otm5_pv"][i]),
            "opt_dte1_mon_otm5_call_share": safe_one_sided_share(r["dte1_mon_otm5_cv"], r["dte1_mon_otm5_pv"]),
            "opt_dte1_mon_otm10_vol_ratio": safe_vol_ratio(r["dte1_mon_otm10_cv"] + r["dte1_mon_otm10_pv"], med_otm10_tot[i]),
            "opt_dte1_mon_otm10_cv_ratio": safe_vol_ratio(r["dte1_mon_otm10_cv"], meds["otm10_cv"][i]),
            "opt_dte1_mon_otm10_pv_ratio": safe_vol_ratio(r["dte1_mon_otm10_pv"], meds["otm10_pv"][i]),
            "opt_dte1_mon_otm10_call_share": safe_one_sided_share(r["dte1_mon_otm10_cv"], r["dte1_mon_otm10_pv"]),
            "opt_dte1_mon_iv10_vol_ratio": safe_vol_ratio(r["dte1_mon_iv10_cv"] + r["dte1_mon_iv10_pv"], med_iv10_tot[i]),
            "opt_dte1_mon_iv10_cv_ratio": safe_vol_ratio(r["dte1_mon_iv10_cv"], meds["iv_otm10_cv"][i]),
            "opt_dte1_mon_iv10_pv_ratio": safe_vol_ratio(r["dte1_mon_iv10_pv"], meds["iv_otm10_pv"][i]),
            "opt_dte1_mon_iv10_call_share": safe_one_sided_share(r["dte1_mon_iv10_cv"], r["dte1_mon_iv10_pv"]),
            "opt_dte1_mon_iv10_put_share": safe_one_sided_share(r["dte1_mon_iv10_pv"], r["dte1_mon_iv10_cv"]),
            "opt_dte1_mon_iv10_cv": r["dte1_mon_iv10_cv"],
            "opt_dte1_mon_iv10_pv": r["dte1_mon_iv10_pv"],
            "opt_iv_skew": iv_skew,
            "opt_otm5_oi_chg_diff": _safe_div_floor(r["otm5_cd"] - r["otm5_pd"], oi_chg_abs, 1.0),
            "opt_vol_oi_ratio": _safe_div_floor(r["tot_vol"], tot_oi, 1.0),
            "opt_cv_oi_ratio": _safe_div_floor(r["tot_cv"], r["tot_oi_c"], 1.0),
            "opt_pv_oi_ratio": _safe_div_floor(r["tot_pv"], r["tot_oi_p"], 1.0),
            "opt_oi_tot_chg_ratio": oi_tot_chg,
            "opt_oi_call_chg_ratio": oi_c_chg,
            "opt_oi_put_chg_ratio": oi_p_chg,
            "opt_otm10_oi_chg_diff": otm10_oi_diff,
            "opt_otm5_fresh_open_call": _safe_div_floor(r["otm5_cd"], r["otm5_cv"], 1.0),
            "opt_otm5_fresh_open_put": _safe_div_floor(r["otm5_pd"], r["otm5_pv"], 1.0),
            "opt_deep_otm_share": deep_otm_sh,
            "opt_iv10_share_of_tot": iv10_tot_sh,
            "opt_call_share_chg_1d": cs_chg_1d,
            "opt_otm5_cv_3d_ratio": o5_cv_3d_ratio,
            "opt_iv10_cv_3d_ratio": iv10_cv_3d_ratio,
            "opt_iv10_pv_3d_ratio": iv10_pv_3d_ratio,
            "opt_iv_skew_z": iv_skew_z,
            "opt_is_weekly_only_1dte": is_weekly_only,
            "opt_was_1dte_all_prev1": was_1dte_all_p1,
            "opt_was_1dte_mon_prev1": was_1dte_mon_p1,
            "opt_was_1dte_mon_prev2": was_1dte_mon_p2,
            "opt_days_since_mon_1dte": d_since_mon_val,
            "opt_prev_dte1_mon_iv10_cv_ratio": prev_mon_iv10_cv_ratio,
            "opt_prev_dte1_mon_iv10_call_share": prev_mon_iv10_cs,
            "opt_has_1dte_quarterly": has_1dte_quarterly,
            "opt_dte1_all_otm5_put_share": safe_one_sided_share(r["dte1_all_otm5_pv"], r["dte1_all_otm5_cv"]),
            "opt_dte1_all_otm10_put_share": safe_one_sided_share(r["dte1_all_otm10_pv"], r["dte1_all_otm10_cv"]),
            "opt_dte1_mon_otm5_put_share": safe_one_sided_share(r["dte1_mon_otm5_pv"], r["dte1_mon_otm5_cv"]),
            "opt_dte1_mon_otm10_put_share": safe_one_sided_share(r["dte1_mon_otm10_pv"], r["dte1_mon_otm10_cv"]),
            "opt_dte1_all_otm5_share_of_1dte": _safe_div_floor(
                r["dte1_all_otm5_cv"] + r["dte1_all_otm5_pv"],
                r["dte1_all_cv"] + r["dte1_all_pv"],
                1.0,
            ),
        }

    # Align strictly T-1: trade date T gets the IMMEDIATELY preceding trading day strictly < T
    # (never carries forward stale expired 1DTE across missing option days!).
    out: dict[str, dict[str, float]] = {}
    ptr = -1
    for i_d, d in enumerate(dates):
        while ptr + 1 < len(all_opt_dates) and all_opt_dates[ptr + 1] < d:
            ptr += 1
        if ptr >= 0:
            prev_d = all_opt_dates[ptr]
            prev_expected = dates[i_d - 1] if i_d > 0 else None
            if prev_expected is not None:
                if prev_d == prev_expected:
                    out[d] = by_opt_date[prev_d]
            else:
                # Without a full calendar, only accept the exact previous weekday (Fri->Mon allowed, Wed->Fri rejected!)
                cur_dt = date.fromisoformat(d)
                expected_prev_wd = cur_dt - timedelta(days=3 if cur_dt.weekday() == 0 else 1)
                if prev_d == expected_prev_wd.isoformat():
                    out[d] = by_opt_date[prev_d]
    return out

