"""Which dates of a trader's data have been looked at, kept per trader and not per round.

A round, a tool or a new data version inherits every earlier look at overlapping dates: a final test may be opened
once, on dates nobody has seen, after the configuration is frozen.  Results on dates already seen are a historical
review, never a first validation.  The ledger is an append-only JSONL file, studies/<trader>/notes/
HOLDOUT_LEDGER.jsonl; docs/TRADER_PROTOCOL_CN.md section 8.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PURPOSES = ('selection', 'final', 'historical_review')


def path_for(trader):
    return ROOT / 'studies' / trader / 'notes' / 'HOLDOUT_LEDGER.jsonl'


class AlreadySeen(ValueError):
    pass


class Ledger:
    def __init__(self, trader, path=None):
        self.trader = trader
        self.path = Path(path) if path else path_for(trader)

    def entries(self):
        if not self.path.exists():
            return []
        rows = [json.loads(line) for line in self.path.read_text(encoding='utf-8').splitlines() if line.strip()]
        for row in rows:
            if row['trader'] != self.trader:
                raise ValueError(f'{self.path}: entry for {row["trader"]} in the ledger of {self.trader}')
        return rows

    def overlapping(self, start, end):
        return [row for row in self.entries() if row['start'] <= end and start <= row['end']]

    def seen(self, start, end):
        return bool(self.overlapping(start, end))

    def _append(self, row):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + '\n')
        return row

    def record(self, start, end, purpose, by, data_tag, note='', at=None):
        """Register a look at [start, end] (ISO dates).  'final' refuses dates that overlap any earlier entry."""
        if purpose not in PURPOSES:
            raise ValueError(f'purpose {purpose!r}: one of {PURPOSES}')
        if not start <= end:
            raise ValueError('start after end')
        if purpose == 'final':
            prior = self.overlapping(start, end)
            if prior:
                raise AlreadySeen(f'{self.trader} {start}..{end} overlaps earlier looks: ' + '; '.join(
                    f'{r["start"]}..{r["end"]} {r["purpose"]} by {r["by"]}' for r in prior)
                    + ' -- report it as a historical review or choose unseen dates')
        return self._append({'trader': self.trader, 'start': start, 'end': end, 'purpose': purpose, 'by': by,
                             'data_tag': data_tag, 'note': note,
                             'at': at or datetime.now(timezone.utc).isoformat(timespec='seconds')})

    def open_final(self, start, end, by, data_tag, note=''):
        return self.record(start, end, 'final', by, data_tag, note)

    def label(self, start, end):
        """'first' when nobody has looked at these dates, else 'historical_review'."""
        return 'historical_review' if self.seen(start, end) else 'first'
