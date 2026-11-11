"""Append-only workflow events and the derived state snapshot."""
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path

from . import machine


def _snapshot(directory, state):
    tmp = directory / 'state.json.tmp'
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    os.replace(tmp, directory / 'state.json')


def read(path):
    path = Path(path)
    if not path.exists():
        return []
    with path.open(encoding='utf-8') as stream:
        return [json.loads(line) for line in stream if line.strip()]


def append(directory, items):
    """Validate the entire batch while holding the journal lock, then append it."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / 'events.jsonl'
    with path.open('a+', encoding='utf-8') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.seek(0)
        existing = [json.loads(line) for line in stream if line.strip()]
        now = datetime.now(timezone.utc).isoformat()
        batch = [dict(seq=len(existing)+i+1, at=now, **item) for i, item in enumerate(items)]
        state = machine.replay(existing + batch)
        stream.seek(0, os.SEEK_END)
        stream.write(''.join(json.dumps(e, ensure_ascii=False, separators=(',', ':'))+'\n' for e in batch))
        stream.flush()
        os.fsync(stream.fileno())
        _snapshot(directory, state)
    return state


def rebuild(directory):
    directory = Path(directory)
    with (directory / 'events.jsonl').open('r', encoding='utf-8') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        state = machine.replay(json.loads(line) for line in stream if line.strip())
        _snapshot(directory, state)
    return state
