"""Durable local artifacts and streaming checks for one collection day."""
import csv
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
from contextlib import contextmanager


@contextmanager
def atomic_path(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".")
    os.close(fd)
    tmp = Path(name)
    try:
        yield tmp
        with tmp.open("rb") as f:
            os.fsync(f.fileno())
        os.replace(tmp, path)
        fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        tmp.unlink(missing_ok=True)


def append_line(path, line):
    with atomic_path(path) as tmp, tmp.open("wb") as out:
        if path.exists():
            with path.open("rb") as src:
                shutil.copyfileobj(src, out)
        out.write((line + "\n").encode())


def write_json(path, value):
    with atomic_path(path) as tmp:
        tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def write_frame(path, frame):
    with atomic_path(path) as tmp:
        frame.to_csv(tmp, index=False, compression="gzip")


def merge_frames(path, parts):
    with atomic_path(path) as tmp, gzip.open(tmp, "wt", newline="") as dst:
        header = None
        for part in parts:
            with gzip.open(part, "rt", newline="") as src:
                first = src.readline()
                if header is None:
                    header = first
                    dst.write(first)
                elif header != first:
                    raise ValueError(f"inconsistent columns in {part}")
                shutil.copyfileobj(src, dst)


BARS = ["code", "time_key", "open", "high", "low", "close", "volume", "turnover"]
CHAIN = ["code", "stock_owner", "option_type", "strike_price", "strike_time"]
FLOW = ["code", "capital_flow_item_time", "in_flow"]
SNAP = ["code", "stock_owner", "volume", "last_price"]


def inspect_csv(path, required, expected, day, half=False):
    """Read through gzip CRC and count unique regular-session minutes per code."""
    stamp = next((k for k in ("time_key", "capital_flow_item_time") if k in required), None)
    counts = {}
    rows = 0
    with gzip.open(path, "rt", newline="") as src:
        reader = csv.DictReader(src)
        if not set(required).issubset(reader.fieldnames or []):
            raise ValueError(f"{path.name}: missing required columns")
        for row in reader:
            if any(row[k] in (None, "") for k in required):
                raise ValueError(f"{path.name}: empty required value")
            code = row["code"]
            if expected is not None and code not in expected:
                raise ValueError(f"{path.name}: unexpected {code}")
            if stamp:
                t = row[stamp]
                if t[:10] != day:
                    raise ValueError(f"{path.name}: unexpected date {t}")
                hm = t[11:16]
                if "09:30" <= hm <= "12:00" or (not half and "13:00" <= hm <= "16:00"):
                    # A bitset keeps memory bounded even across all option contracts.
                    minute = int(hm[:2]) * 60 + int(hm[3:])
                    counts[code] = counts.get(code, 0) | (1 << minute)
            else:
                counts[code] = 1
            rows += 1
    return rows, {c: bits.bit_count() for c, bits in counts.items()}
