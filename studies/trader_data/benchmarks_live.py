"""Append the newest finished sessions to the live benchmark ETF files (data/trader-benchmarks-live), by hand.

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
import math
import os
import sys
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .benchmarks import LIVE_BENCHMARKS, sha

FIELDS = ('open', 'high', 'low', 'close')
TOLERANCE = 1e-6
NEW_YORK = ZoneInfo('America/New_York')
FINISHED = time(16, 15)               # a US session's daily bar is final after this New York time


def last_finished(now=None):
    """The newest calendar day whose US daily bar can be final at `now` (aware datetime, default: now)."""
    now = (now or datetime.now(NEW_YORK)).astimezone(NEW_YORK)
    return now.date() if now.time() >= FINISHED else now.date() - timedelta(days=1)


def sync_metadata(meta, folder):
    """rows / last / sha256 of every file (and actions.csv if present) from the files on disk."""
    for name, info in meta['files'].items():
        path = folder / name
        rows = stored(path)
        info.update(rows=len(rows), last=max(rows), sha256=sha(path))
    act_path = folder / 'actions.csv'
    if act_path.is_file():
        acts = stored_actions(act_path)
        meta.update(actions_file='actions.csv', actions_rows=len(acts), actions_sha256=sha(act_path))
    return meta


def stored_actions(path, *, required=False):
    """Existing corporate actions keyed by `(code, ex_date) -> (factor_a, factor_b)` (one action per symbol & ex_date)."""
    if not path.is_file():
        if required:
            raise FileNotFoundError(f'missing live corporate actions file: {path}; restore it before refreshing')
        return {}
    out = {}
    with path.open(encoding='utf-8') as stream:
        for row in csv.DictReader(stream):
            key = (row['code'].strip().upper(), row['ex_date'][:10])
            out[key] = (float(row['factor_a']), float(row['factor_b']))
    return out


def write_actions(path, actions):
    pending = path.with_suffix('.tmp')
    items = [(c, d, fa, fb) for (c, d), (fa, fb) in actions.items()] if isinstance(actions, dict) else list(actions)
    with pending.open('w', encoding='utf-8', newline='') as stream:
        w = csv.writer(stream, lineterminator='\n')
        w.writerow(('code', 'ex_date', 'factor_a', 'factor_b'))
        for code, ex_date, fa, fb in sorted(items):
            w.writerow((code, ex_date, f'{float(fa):.10f}', f'{float(fb):.10f}' if float(fb) else '0.0'))
    os.replace(pending, path)


def infer_actions_from_bars(code, raw, qfq, *, required_days=()):
    """Fallback multiplicative ex-date action inference from `(raw, qfq)` pairs when a source lacks `.actions()`.

    Fails closed with `ValueError` if `qfq` is missing or lacks any required session (anchor + newly appended days),
    preventing unadjusted split bars from ever being published without corporate-action coverage.
    """
    req = {str(d)[:10] for d in required_days}
    if not raw or not qfq:
        if req:
            raise ValueError(f'{code}: cannot verify corporate actions without source.actions() or paired qfq bars')
        return []
    rmap = {r[1][:10]: float(r[5]) for r in raw}
    qmap = {r[1][:10]: float(r[5]) for r in qfq}
    missing = sorted(req - (set(rmap) & set(qmap)))
    if missing:
        raise ValueError(f'{code}: paired raw/qfq bars missing sessions required for action check: {missing}')
    bad = sorted(d for d in req if not (math.isfinite(rmap[d]) and rmap[d] > 0 and math.isfinite(qmap[d]) and qmap[d] > 0))
    if bad:
        raise ValueError(f'{code}: non-positive or non-finite raw/qfq close on required sessions: {bad}')
    days = sorted(set(rmap) & set(qmap))
    if len(days) < 2:
        return []
    ratios = [qmap[d] / rmap[d] for d in days]
    out = []
    for i in range(1, len(days)):
        if ratios[i] > 0 and ratios[i - 1] > 0:
            step = ratios[i - 1] / ratios[i]
            if abs(step - 1.0) > 1e-6:
                out.append((code, days[i], float(step), 0.0))
    return out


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
    """Append every file's missing finished sessions and finished corporate actions; returns {file: rows appended}."""
    meta_path = LIVE_BENCHMARKS / 'metadata.json'
    meta = json.loads(meta_path.read_text(encoding='utf-8'))
    act_path = LIVE_BENCHMARKS / 'actions.csv'
    has_raw = any(info.get('kind', 'raw') == 'raw' for info in meta['files'].values())
    acts = stored_actions(act_path, required=has_raw)
    own = source is None
    if own:
        from studies.trend_breakout.sources import OpenDSource
        source = OpenDSource('us')
    end = last_finished(now).isoformat()
    start = (date.fromisoformat(min(status().values())) - timedelta(days=14)).isoformat()
    codes = [name[:-4] for name in meta['files']]
    acts_dirty = False
    done = {}
    try:
        for code, raw, qfq in source.bars(codes, start, end):
            name = f'{code}.csv'
            info = meta['files'][name]
            kind = info.get('kind', 'raw')
            fetched = qfq if kind == 'qfq' else raw
            if not fetched:
                raise ValueError(f'{code}: OpenD returned no usable bars')
            path = LIVE_BENCHMARKS / name
            existing = stored(path)
            add = {d: r for d, r in splice(existing, fetched, float(info.get('splice_ratio', 1.))).items()
                   if d <= end}
            # Fetch & commit finished corporate actions BEFORE publishing new raw bars so a get_rehab failure
            # or unpaired raw-only fallback never exposes an unadjusted post-split bar to readers.
            if kind == 'raw':
                anchor = str(info.get('anchor') or meta.get('anchor') or '')
                if hasattr(source, 'actions'):
                    got_acts = source.actions(code, raw, qfq)
                else:
                    req_days = ({max(existing)} | set(add)) if add else set()
                    got_acts = infer_actions_from_bars(code, raw, qfq, required_days=req_days)
                sym_dirty = False
                for a_code, ex_date, fa, fb in got_acts:
                    ex = str(ex_date)[:10]
                    if (not anchor or ex > anchor) and ex <= end:
                        key = (str(a_code).strip().upper(), ex)
                        val = (float(fa), float(fb))
                        if acts.get(key) != val:
                            acts[key] = val
                            sym_dirty = True
                            acts_dirty = True
                if sym_dirty:
                    write_actions(act_path, acts)
                    acts_dirty = False
            if add:
                with path.open('a', encoding='utf-8', newline='') as stream:
                    w = csv.writer(stream, lineterminator='\n')
                    for d, r in add.items():
                        w.writerow((d, *(r[f] for f in FIELDS)))
            done[name] = len(add)
    finally:
        if acts_dirty:
            write_actions(act_path, acts)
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
