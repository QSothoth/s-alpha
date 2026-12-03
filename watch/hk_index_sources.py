"""HKEX trading sessions and public derivatives reports for the V5 watch."""
from __future__ import annotations

import calendar
import csv
import io
import json
import math
import re
import shutil
import statistics
import tempfile
from collections import defaultdict
from datetime import date, datetime, timedelta
from functools import lru_cache
from http.client import HTTPException
from pathlib import Path
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile

from watch.feeds import LIVE_CACHE_DIR

CACHE = LIVE_CACHE_DIR / "hk_index"
DAY = timedelta(days=1)
# Published HKEX Non-Holiday Trading Exchange Contract calendars.
HOLIDAYS = {
    "2025-12-25", "2025-12-26",
    "2026-01-01", "2026-02-17", "2026-02-18", "2026-02-19", "2026-04-03", "2026-04-06", "2026-04-07",
    "2026-05-01", "2026-05-25", "2026-06-19", "2026-07-01", "2026-10-01", "2026-10-19", "2026-12-25",
    "2027-01-01", "2027-02-08", "2027-02-09", "2027-03-26", "2027-03-29", "2027-04-05", "2027-05-13",
    "2027-06-09", "2027-07-01", "2027-09-16", "2027-10-01", "2027-10-08", "2027-12-27",
}
HALF_DAYS = {"2026-02-16", "2026-12-24", "2026-12-31", "2027-02-05", "2027-12-24", "2027-12-31"}


def sessions(start, end):
    while start <= end:
        if start.weekday() < 5 and start.isoformat() not in HOLIDAYS:
            yield start
        start += DAY


def live_month(day):
    """Contract key and trading sessions remaining before its expiry."""
    for offset in (0, 1):
        year, month0 = divmod(day.year * 12 + day.month - 1 + offset, 12)
        if year not in (2026, 2027):
            break
        month = month0 + 1
        end = date(year, month, calendar.monthrange(year, month)[1])
        expiry = list(sessions(end.replace(day=1), end))[-2]
        if expiry >= day:
            return end.strftime("%b-%y").upper(), len(list(sessions(day + DAY, expiry)))
    return None, None


def number(value):
    try:
        result = float(value.replace(",", ""))
        return result if math.isfinite(result) else None
    except (AttributeError, ValueError):
        return None


def download(url, path):
    """Atomically replace a ZIP only after its directory can be read."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as dst:
        tmp = Path(dst.name)
        try:
            with urlopen(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=12) as src:
                shutil.copyfileobj(src, dst, length=65536)
            dst.flush()
            with ZipFile(tmp) as archive:
                if len(archive.namelist()) != 1:
                    raise ValueError("unexpected archive members")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


@lru_cache(maxsize=5)
def read_daily(kind, day):
    name = kind + day.strftime("%y%m%d")
    path = CACHE / (name + ".zip")
    def parse():
        with ZipFile(path) as archive, archive.open(name + ".csv") as raw:
            return parse_daily(kind, day, csv.reader(io.TextIOWrapper(raw, "utf-8-sig")))

    if path.exists():
        try:
            return parse()
        except (ValueError, BadZipFile, KeyError, IndexError, EOFError, csv.Error):
            pass
    download("https://www.hkex.com.hk/eng/stat/dmstat/dayrpt/" + path.name, path)
    return parse()


def parse_daily(kind, day, rows):
    months = defaultdict(list)
    report_dates = []
    in_table = False
    for row in rows:
        if not row:
            continue
        if not in_table:
            dates = [c.strip().split(",")[0] for c in row if re.match(r"\d\d [A-Z]{3} \d{4},", c.strip())]
            if dates:
                report_dates = [datetime.strptime(d, "%d %b %Y").date() for d in dates]
            if row[0].upper() == "CONTRACT MONTH":
                if not report_dates or report_dates[-1] != day:
                    raise ValueError("wrong HKEX report date")
                in_table = True
            continue
        if any("ALL CONTRACTS" in c.upper() for c in row):
            break
        if not re.fullmatch(r"[A-Z]{3}-\d{2}", row[0]):
            continue
        if kind == "hsif":
            months[row[0]].append((number(row[10]), number(row[4]), number(row[14])))
        elif row[2] in ("C", "P"):
            months[row[0]].append((number(row[1]), row[2], number(row[13]), number(row[17]), number(row[18])))
    ordered = sorted(months, key=lambda m: datetime.strptime(m, "%b-%y"))
    if not ordered:
        raise ValueError("empty HKEX report")
    if kind == "hsif":
        front = [months[m][0] for m in ordered[:2]]
        roll = None
        if len(front) == 2 and all(r[0] and r[0] > 0 for r in front):
            roll = (front[0][0] - front[1][0]) / front[0][0] * 10000
        active = max(front, key=lambda r: r[2]) if all(r[2] is not None for r in front) else None
        return {"roll": roll, "ah_close": active[1] if active else None,
                "ah_session": report_dates[0].isoformat() if len(report_dates) == 2 else None}
    volume = {"C": [], "P": []}
    for chain in months.values():
        for _, side, _, vol, _ in chain:
            volume[side].append(vol)
    pcr = None
    if all(volume.values()) and all(v is not None for vols in volume.values() for v in vols):
        pcr = sum(volume["P"]) / max(sum(volume["C"]), 1)
    return {"pcr": pcr, "chains": {m: months[m] for m in ordered[:2]}}


def atm_iv(chains):
    for chain in chains.values():
        quotes = [(k, iv / 100, max(oi, 1)) for k, _, iv, _, oi in chain
                  if k and iv and 5 <= iv <= 150 and oi is not None]
        if len(quotes) >= 10:
            ref = sum(k * w for k, _, w in quotes) / sum(w for _, _, w in quotes)
            near = [iv for k, iv, _ in quotes if abs(k - ref) <= .02 * ref]
            return statistics.median(near) if near else min(quotes, key=lambda q: abs(q[0] - ref))[1]
    return None


def parse_retail(rows, kind, month):
    """Aggregate daily street and flow in futures equivalents. Stream one row at a time."""
    cbbc = kind == "CBBC"
    product = "CBBC" if cbbc else "Warrants"
    positive, negative = ("Bull", "Bear") if cbbc else ("Call", "Put")
    days = {}
    for row in rows:
        day = (row["Trade Date"] or "").strip()
        if not day.startswith(month + "-"):
            continue
        side = (row["Bull/Bear" if cbbc else "Call/Put"] or "").strip()
        if (row["Underlying"] or "").strip() != "HSI" or side not in (positive, negative):
            continue
        rec = days.setdefault(day, {"net": [0., 0.], "street": [0., 0.], "bins": {},
                                    "flow_ok": True, "bins_ok": True})
        i = int(side == negative)
        ent = number(row["Ent. Ratio^"])
        bought = number(row[f"No. of {product} Bought *"])
        sold = number(row[f"No. of {product} Sold *"])
        qty = number(row[f"No. of {product} still out in market *"])
        level = number(row["Call Level"]) if cbbc else None
        if not ent or ent < 0 or (cbbc and (not level or level < 0)):
            rec["flow_ok"] = rec["bins_ok"] = False
            continue
        if bought is None or sold is None or (cbbc and qty is None):
            rec["flow_ok"] = False
        else:
            rec["net"][i] += (abs(sold) - abs(bought)) / (50 * ent)
        if cbbc and qty is not None and qty > 0:
            street = qty / (50 * ent)
            rec["street"][i] += street
            if side == positive:
                k = str(round(level / 100) * 100)
                rec["bins"][k] = rec["bins"].get(k, 0.) + street
        elif side == "Bull" and qty is None:
            rec["bins_ok"] = False
    result = {}
    for day, rec in days.items():
        flow = round(rec["net"][0], 1) - round(rec["net"][1], 1)
        if cbbc:
            flow /= max(100, sum(round(v, 1) for v in rec["street"]))
        result[day] = {"flow": flow if rec["flow_ok"] else None,
                       "bins": {k: round(v, 1) for k, v in rec["bins"].items() if v >= 1} if rec["bins_ok"] else None}
    return result


def retail_month(kind, last):
    """The same monthly URL is revised daily and reused each year; verify embedded dates."""
    month = last.strftime("%Y-%m")
    path = CACHE / str(last.year) / (kind + last.strftime("%m") + ".zip")
    summary = path.with_suffix(".json")
    if summary.exists():
        try:
            data = json.loads(summary.read_text())
            if last.isoformat() in data:
                return data
        except (OSError, ValueError):
            pass
    directory = "cbbc" if kind == "CBBC" else "dwrc"
    download(f"https://www.hkex.com.hk/eng/{directory}/download/{path.name}", path)
    with ZipFile(path) as archive, archive.open(archive.namelist()[0]) as raw:
        data = parse_retail(csv.DictReader(io.TextIOWrapper(raw, "utf-16"), delimiter="\t"), kind, month)
    if last.isoformat() not in data:
        raise ValueError("missing " + last.isoformat())
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        json.dump(data, f)
    Path(f.name).replace(summary)
    return data


def divergence(cbbc, dw, day):
    histories = []
    for data in (cbbc, dw):
        values = [data[d]["flow"] for d in sorted(data) if d < day and data[d]["flow"] is not None]
        current = data.get(day, {}).get("flow")
        if current is None or len(values) < 9:
            return None
        histories.append((current - statistics.mean(values)) / (statistics.pstdev(values) + 1e-6))
    return max(-5., min(5., histories[1] - histories[0]))


def load_reports(history, warnings):
    def read(name, fn, *args):
        try:
            return fn(*args)
        except (OSError, HTTPException, ValueError, KeyError, IndexError, BadZipFile, EOFError, csv.Error) as exc:
            warnings.append(f"{name}: {exc}")
            return {}

    last = history[-1]
    options = read("hsio " + str(last), read_daily, "hsio", last)
    futures = [read("hsif " + str(d), read_daily, "hsif", d) for d in (history[-4], last)]
    past, current = (r.get("roll") for r in futures)
    # The panel standardizes against *all* earlier observations, population SD.
    month_ends = {d.strftime("%Y-%m"): d for d in history if d.year >= 2026}
    tables = {}
    day = last.isoformat()
    complete = True
    for kind in ("CBBC", "DW"):
        merged = {}
        for d in month_ends.values():
            data = read(f"{kind} {d}", retail_month, kind, d)
            complete &= bool(data)
            merged.update((k, v) for k, v in data.items() if k <= day)
        tables[kind] = merged
    return {"options": options, "futures": futures[-1],
            "roll_change": current - past if current is not None and past is not None else None,
            "bull_bins": tables["CBBC"].get(day, {}).get("bins"),
            "divergence": divergence(tables["CBBC"], tables["DW"], day) if complete else None}
