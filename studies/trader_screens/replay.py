"""One trader's board replay (runner.run) in a short-lived Python process, so a market's board never holds more than
one trader's replay: when the process exits the OS takes back all of its memory (numpy buffers and glibc arena
fragmentation alike), and the next trader starts clean.  scan.run uses it for the stored-panel boards (live and
frozen); the provisional board shares its one snapshot panel in-process (intraday.shared).

The parent (``replay``) sends the request pickled on stdin; the child (``python -m studies.trader_screens.replay
OUTPUT``) resolves the system by id from systems.board -- the systems themselves do not pickle -- runs it and writes
('ok', result, peak MiB) or ('error', exception, traceback, peak MiB) to OUTPUT.  The child's exception is raised
again in the parent with its own type, so scan.run treats it exactly as it would in-process; a child that dies
with a non-zero exit (killed, out of memory -- even after writing OUTPUT) is a ReplayError naming the system, which
stops the board as the death of the in-process loop did (the publisher must not post a board that silently lost
traders).
"""
from __future__ import annotations

import os
import pickle
import resource
import subprocess
import sys
import tempfile
import traceback
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class ReplayTraceback(Exception):
    """The child's traceback, chained as the cause of the exception raised again in the parent."""


class ReplayError(Exception):
    """A child that left no result (killed), or whose exception does not pickle and is neither a RuntimeError nor a
    FileNotFoundError: it stops the board, as it would in-process."""


def _peak_mib(who=resource.RUSAGE_SELF):
    return round(resource.getrusage(who).ru_maxrss / 1024, 1)


ENTRY = 'studies.trader_screens.replay'


def replay(system_id, market, mode, days, versions, peaks=None, *, entry=ENTRY, every=False):
    """runner.run of the board system `system_id` (systems.board(market, versions=versions)) in a fresh process;
    `peaks` (a dict) receives the child's peak RSS in MiB.  `entry` is the child's `-m` module (tests run their
    stand-in systems through their own entry calling _child).  every=True resolves the id in systems.board_all
    (admitted and unadmitted systems alike)."""
    request = pickle.dumps(dict(id=system_id, market=market, mode=mode, days=days, versions=versions, every=every))
    flags = ['-B'] if sys.flags.dont_write_bytecode else []
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, (str(ROOT), os.environ.get('PYTHONPATH')))))
    with tempfile.TemporaryDirectory(prefix='trader-screens-replay-') as tmp:
        out = Path(tmp) / 'result.pickle'
        # cwd=ROOT: `-m` puts the working directory first on sys.path, so another checkout's studies/ cannot shadow
        # this one
        proc = subprocess.run([sys.executable, *flags, '-m', entry, str(out)],
                              input=request, cwd=ROOT, env=env, check=False)
        if proc.returncode != 0 or not out.exists():      # a killed child's result is never read
            raise ReplayError(f'{system_id}: replay process exited {proc.returncode} without a result')
        got = pickle.loads(out.read_bytes())
    if peaks is not None:
        peaks[system_id] = got[-1]
    if got[0] == 'ok':
        return got[1]
    raise got[1] from ReplayTraceback(got[2])


def _child(out, board=None, run=None):
    """The child: board / run default to systems.board / runner.run."""
    request = pickle.loads(sys.stdin.buffer.read())
    try:
        import numpy as np
        from studies.trader_replication import runner, systems as SY
        warnings.simplefilter('ignore', RuntimeWarning)         # as scan.run sets for its in-process replays
        np.seterr(invalid='ignore', divide='ignore')
        board, run = board or SY.board, run or runner.run
        found = (SY.board_all(request['market']) if request.get('every')
                 else board(request['market'], versions=request['versions']))
        x = next((s for s in found if s.id == request['id']), None)
        if x is None:
            raise RuntimeError(f"{request['id']}: not on the {request['market']} board")
        got = ('ok', run(x, request['market'], request['mode'], request['days']))
    except Exception as exc:                                    # noqa: BLE001 -- handed back to the parent as is
        tb = traceback.format_exc()
        try:
            pickle.loads(pickle.dumps(exc))
        except Exception:                                       # noqa: BLE001 -- an exception that does not travel
            # keeps the class scan.run decides on: missing inputs (RuntimeError / FileNotFoundError) or a bug
            kind = next((k for k in (FileNotFoundError, RuntimeError) if isinstance(exc, k)), ReplayError)
            exc = kind(f'{type(exc).__name__}: {exc}')
        got = ('error', exc, tb)
    data = pickle.dumps(got + (_peak_mib(),), protocol=pickle.HIGHEST_PROTOCOL)
    tmp = Path(str(out) + '.tmp')
    tmp.write_bytes(data)
    tmp.replace(out)


if __name__ == '__main__':
    # through the importable module, so that its exceptions (ReplayError) unpickle in the parent
    from studies.trader_screens import replay as _module
    _module._child(sys.argv[1])
