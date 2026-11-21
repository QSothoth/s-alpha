"""Append the newest finished sessions to the live benchmark ETF files (data/martin-luk-benchmarks-live), by hand.

    PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python"
    $PY -m studies.trader_data.benchmarks_live status            # last stored session per file, no network
    $PY -m studies.trader_data.benchmarks_live refresh           # OpenD get_cur_kline (no history quota)

Append-only: rows already stored are never rewritten.  The fetched series is spliced onto the stored one only when
its close on the last stored session matches (relative 1e-6) with the file's adjustment kind (metadata.json
`kind`); a mismatch (a dividend or split re-adjusted the vendor's history) stops with an error, so the splice ratio
is decided by hand, never silently.  Only finished sessions are appended: the New York session of today counts
after 16:15 ET.  metadata.json's rows / last / sha256 are rebuilt from the files on disk after every refresh, also
when it stops midway, so a retry never leaves them behind the CSVs.  Not wired into any scheduled job: the board's refresh path calls nothing here.
"""
from __future__ import annotations

import csv
import json
import os
import sys
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .supplemental import LIVE_BENCHMARKS, sha

FIELDS = ('open', 'high', 'low', 'close')
TOLERANCE = 1e-6
NEW_YORK = ZoneInfo('America/New_York')
FINISHED = time(16, 15)               # a US session's daily bar is final after this New York time


def last_finished(now=None):
    """The newest calendar day whose US daily bar can be final at `now` (aware datetime, default: now)."""
    now = (now or datetime.now(NEW_YORK)).astimezone(NEW_YORK)
    return now.date() if now.time() >= FINISHED else now.date() - timedelta(days=1)


def sync_metadata(meta, folder):
    """rows / last / sha256 of every file from the file itself (first and the provenance fields are kept)."""
    for name, info in meta['files'].items():
        path = folder / name
        rows = stored(path)
        info.update(rows=len(rows), last=max(rows), sha256=sha(path))
    return meta


def write_json(path, value):
    pending = path.with_suffix('.tmp')
    pending.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')
    os.replace(pending, path)


def stored(path):
    with path.open(encoding='utf-8') as stream:
        return {row['time_key'][:10]: row for row in csv.DictReader(stream)}


def status():
    meta = json.loads((LIVE_BENCHMARKS / 'metadata.json').read_text(encoding='utf-8'))
    return {name: max(stored(LIVE_BENCHMARKS / name)) for name in meta['files']}


def splice(rows, fetched, ratio=1.):
    """New rows (day -> {field: text}) after the last stored day; raises when the anchor close disagrees."""
    last = max(rows)
    by_day = {r[1]: r for r in fetched}
    if last not in by_day:
        raise ValueError(f'fetched bars do not contain the last stored session {last}')
    old = float(rows[last]['close'])
    new = float(by_day[last][5]) * ratio
    if abs(new / old - 1) > TOLERANCE:
        raise ValueError(f'close on {last} moved {new / old - 1:+.2e}: re-adjusted history, splice by hand')
    return {d: {f: repr(float(r[2 + i]) * ratio) for i, f in enumerate(FIELDS)}
            for d, r in sorted(by_day.items()) if d > last}


def refresh(source=None, now=None):
    """Append every file's missing finished sessions; returns {file: rows appended}."""
    meta_path = LIVE_BENCHMARKS / 'metadata.json'
    meta = json.loads(meta_path.read_text(encoding='utf-8'))
    own = source is None
    if own:
        from studies.trend_breakout.sources import OpenDSource
        source = OpenDSource('us')
    end = last_finished(now).isoformat()
    start = (date.fromisoformat(min(status().values())) - timedelta(days=14)).isoformat()
    codes = [name[:-4] for name in meta['files']]
    done = {}
    try:
        for code, raw, qfq in source.bars(codes, start, end):
            name = f'{code}.csv'
            info = meta['files'][name]
            fetched = qfq if info.get('kind', 'qfq') == 'qfq' else raw
            if not fetched:
                raise ValueError(f'{code}: OpenD returned no usable bars')
            path = LIVE_BENCHMARKS / name
            add = {d: r for d, r in splice(stored(path), fetched, float(info.get('splice_ratio', 1.))).items()
                   if d <= end}
            if add:
                with path.open('a', encoding='utf-8', newline='') as stream:
                    w = csv.writer(stream, lineterminator='\n')
                    for d, r in add.items():
                        w.writerow((d, *(r[f] for f in FIELDS)))
            done[name] = len(add)
    finally:
        if own:
            source.close()
        write_json(meta_path, sync_metadata(meta, LIVE_BENCHMARKS))
    return done


def main(argv):
    if argv[1:] == ['status']:
        print(json.dumps(status(), indent=1))
    elif argv[1:] == ['refresh']:
        print(json.dumps(refresh(), indent=1))
    else:
        raise SystemExit(__doc__)


if __name__ == '__main__':
    main(sys.argv)
