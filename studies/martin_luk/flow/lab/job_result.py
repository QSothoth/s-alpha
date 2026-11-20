"""Persist systemd's final status while the service cgroup still exists."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from time import monotonic


def main(out, unit, started, fallback=None):
    target = Path(out) / 'job-result.json'
    if fallback is not None and target.exists():
        return
    result = os.environ.get('SERVICE_RESULT', 'wrapper-failed')
    status = os.environ.get('EXIT_STATUS', fallback)
    if result == 'success' and os.environ.get('EXIT_CODE') == 'killed':
        result = 'signal'
    exit_code = int(status) if status and status.isdecimal() else (
        143 if status == 'TERM' else 137 if status == 'KILL' else 1)
    group = Path('/sys/fs/cgroup') / 'system.slice' / unit
    peak = group / 'memory.peak'
    payload = dict(unit=unit, status='success' if result == 'success' else 'failed',
                   result=result, exit_code=exit_code, elapsed_s=monotonic() - float(started),
                   cgroup_peak_mib=int(peak.read_text()) / 1024**2 if peak.exists() else None,
                   finished_at=datetime.now(timezone.utc).isoformat())
    temporary = target.with_name(f'.job-result.{os.getpid()}.json')
    temporary.write_text(json.dumps(payload, indent=2) + '\n', encoding='utf-8')
    temporary.replace(target)


if __name__ == '__main__':
    main(*sys.argv[1:])
