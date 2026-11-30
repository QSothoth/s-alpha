"""Read the frozen E2E2 inputs and identify the round's exact artifacts."""

from pathlib import Path
import shutil
from unittest.mock import patch

from studies.martin_luk.flow.rounds.E2E1 import run as ea
from studies.martin_luk.flow.rounds.E2E2.diagnose import OUT as BASE_DIR, identity
from studies.martin_luk.flow.rounds.LK1.likeness import read_rows

from .signals import BASE, price_signals

ROOT = Path(__file__).resolve().parent
JOBS = BASE_DIR.parent
OUT = JOBS / 'e2e5'
BASE_ACCOUNTS = BASE_DIR / 'accounts.jsonl'
BASE_LEDGERS = BASE_DIR / 'ledgers.jsonl.gz'


def controls():
    return {identity(row): row for row in read_rows(BASE_ACCOUNTS)
            if row['arm'] == BASE and row['fold'] == 'pooled' and not row['delayed']}


def prepare(out):
    assert shutil.disk_usage(out).free >= 3*1024**3
    locked = ROOT/'PREREG_CN.md'
    assert locked.read_bytes() == (out/locked.name).read_bytes()
    guard = ea.Q.guard
    logits = JOBS/'ad1'/'logits.npy'

    def guarded(directory, extra_arrays=()):
        guard(directory, (*extra_arrays, logits.resolve()))

    with patch.object(ea.Q, 'guard', guarded):
        context, stages, panel = ea.load()
    ea.Q.OUT = out
    original = ea.reading(BASE_DIR/'manifest.json')
    assert context['pins'] == original['pins']
    features = ea.Features(panel)
    flags = price_signals(panel, features.atr, context['di'][ea.PERIOD[0]])
    return context, stages, panel, features, flags, original
