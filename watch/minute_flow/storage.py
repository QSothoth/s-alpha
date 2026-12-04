"""Durable local artifacts and streaming checks for one collection day."""
import csv
from datetime import date, timedelta
import errno
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from contextlib import closing, contextmanager


def check_disk_reserve(directory):
    if shutil.disk_usage(directory).free < 128 * 1024 * 1024:
        raise OSError(errno.ENOSPC, "minute-flow disk reserve reached", str(directory))


def sync_directory(directory):
    fd = os.open(directory, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def atomic_path(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    check_disk_reserve(path.parent)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".")
    os.close(fd)
    tmp = Path(name)
    try:
        yield tmp
        with tmp.open("rb") as f:
            os.fsync(f.fileno())
        os.replace(tmp, path)
        sync_directory(path.parent)
    finally:
        tmp.unlink(missing_ok=True)


def trim_partial_line(stream):
    end = stream.seek(0, os.SEEK_END)
    if not end:
        return
    stream.seek(-1, os.SEEK_END)
    if stream.read(1) == b"\n":
        return
    while end:
        start = max(0, end - 8192)
        stream.seek(start)
        newline = stream.read(end - start).rfind(b"\n")
        end = start
        if newline >= 0:
            end += newline + 1
            break
    stream.truncate(end)
    stream.flush()
    os.fsync(stream.fileno())


def append_line(path, line):
    # Callers serialize writers. Persist the directory entry for a newly created journal.
    new_file = not path.exists()
    with path.open("a+b") as stream:
        trim_partial_line(stream)
        stream.write((line + "\n").encode())
        stream.flush()
        os.fsync(stream.fileno())
    if new_file:
        sync_directory(path.parent)


def append_event_once(path, record, key_fields):
    """Index the durable JSONL by key; replay any unindexed append after a crash."""
    check_disk_reserve(path.parent)
    parts = path.parent / ".parts"
    parts.mkdir(exist_ok=True)

    def event_key(row):
        return json.dumps([row[field] for field in key_fields], separators=(",", ":"))

    with closing(sqlite3.connect(parts / (path.stem + ".sqlite3"))) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS seen (key TEXT PRIMARY KEY) WITHOUT ROWID")
        db.execute("CREATE TABLE IF NOT EXISTS cursor (id INTEGER PRIMARY KEY, pos INTEGER)")
        saved = db.execute("SELECT pos FROM cursor WHERE id=1").fetchone()
        offset = saved[0] if saved else 0
        if path.exists():
            with path.open("rb") as stream:
                if stream.seek(0, os.SEEK_END) < offset:
                    raise ValueError(f"{path.name}: journal truncated")
                stream.seek(offset)
                for line in stream:
                    if not line.endswith(b"\n"):
                        break
                    db.execute("INSERT OR IGNORE INTO seen VALUES (?)", (event_key(json.loads(line)),))
                    offset += len(line)
        elif offset:
            raise ValueError(f"{path.name}: journal missing")
        key = event_key(record)
        inserted = db.execute("INSERT OR IGNORE INTO seen VALUES (?)", (key,)).rowcount
        if inserted:
            append_line(path, json.dumps(record, ensure_ascii=False, default=str))
            offset = path.stat().st_size
        db.execute("INSERT OR REPLACE INTO cursor VALUES (1, ?)", (offset,))
        return bool(inserted)


def write_json(path, value):
    with atomic_path(path) as tmp:
        tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def write_frame(path, frame):
    with atomic_path(path) as tmp:
        frame.to_csv(tmp, index=False, compression={"method": "gzip", "compresslevel": 2})


def merge_frames(path, parts, validate=None):
    with atomic_path(path) as tmp:
        with gzip.open(tmp, "wb", compresslevel=2) as dst:
            header = None
            for part in parts:
                with gzip.open(part, "rb") as src:
                    first = src.readline()
                    if header is None:
                        header = first
                        dst.write(first)
                    elif header != first:
                        raise ValueError(f"inconsistent columns in {part}")
                    shutil.copyfileobj(src, dst)
        if validate is not None:
            validate(tmp)


BARS = ["code", "time_key", "open", "high", "low", "close", "volume", "turnover"]
CHAIN = ["code", "stock_owner", "option_type", "strike_price", "strike_time"]
FLOW = ["code", "capital_flow_item_time", "in_flow"]
SNAP = ["code", "stock_owner", "volume", "last_price"]


_SESSION_MINUTES = {
    f"{m // 60:02}:{m % 60:02}": 1 << m
    for m in (*range(570, 721), *range(780, 961))
}


def inspect_csv(path, required, expected, day, half=False):
    """Read through gzip CRC and count unique regular-session minutes per code."""
    stamp = next((k for k in ("time_key", "capital_flow_item_time") if k in required), None)
    counts = {}
    rows = 0
    with gzip.open(path, "rt", newline="") as src:
        reader = csv.reader(src)
        header = next(reader, [])
        if not set(required).issubset(header):
            raise ValueError(f"{path.name}: missing required columns")
        indices = [header.index(k) for k in required]
        code_idx = header.index("code")
        time_idx = header.index(stamp) if stamp else None
        for row in reader:
            if len(row) != len(header) or any(not row[k] for k in indices):
                raise ValueError(f"{path.name}: empty required value")
            code = row[code_idx]
            if expected is not None and code not in expected:
                raise ValueError(f"{path.name}: unexpected {code}")
            if stamp:
                t = row[time_idx]
                if t[:10] != day:
                    raise ValueError(f"{path.name}: unexpected date {t}")
                hm = t[11:16]
                bit = _SESSION_MINUTES.get(hm)
                if bit and (not half or hm <= "12:00"):
                    counts[code] = counts.get(code, 0) | bit
            else:
                counts[code] = 1
            rows += 1
    return rows, {c: bits.bit_count() for c, bits in counts.items()}


def prune_synced_days(root, today, keep_days):
    """Delete local day folders older than keep_days whose Drive upload was verified (`done` receipt)."""
    cutoff = date.fromisoformat(today) - timedelta(days=keep_days)
    removed = []
    for path in sorted(Path(root).iterdir()):
        try:
            day = date.fromisoformat(path.name)
        except ValueError:
            continue
        if not path.is_dir() or day >= cutoff:
            continue
        try:
            receipt = json.loads((path / "done").read_text())
        except (OSError, ValueError):
            continue
        if receipt.get("day") == path.name:
            shutil.rmtree(path)
            removed.append(path.name)
    return removed
