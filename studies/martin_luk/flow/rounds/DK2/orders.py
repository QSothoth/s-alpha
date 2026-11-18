"""DN-b order supply with optional prior-close structure gates and signal union."""
import hashlib
import math
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow import js1_system
from studies.martin_luk.flow.rounds.DK1.structure import FACTORS, legacy_setup
from studies.martin_luk.flow.rounds.DN1 import run as dn

SETUPS = ('EP', 'pullback', 'breakout', 'short', 'other')


def ranked(scores, ties, ids, limit):
    ids = np.asarray(list(ids), dtype=int)
    values = scores[ids]
    values = np.where(np.isfinite(values), values, -np.inf)
    order = np.lexsort((ties[ids], -values))
    return ids[order[:limit]].tolist()


class Orders:
    def __init__(self, gate, features, hits, rank_filter, union, mask=None, excluded=None,
                 *, diagnostic=False, trace=False, order_filters=dn.order_filters):
        self.gate, self.features, self.hits = gate, features, hits
        self.rank_filter, self.union = rank_filter, union
        self.diagnostic, self.trace = diagnostic, trace
        self.raw, self.legacy = set(), set()
        self.notes, self.entries, self.new_setups = {}, {}, {}
        self.tied_calls = 0
        self.ties = np.fromiter((int.from_bytes(hashlib.blake2b(c.encode(), digest_size=8).digest(), 'big')
                                  for c in gate.codes), dtype=np.uint64)
        self.base_shape, self.base_top = gate.shape, gate.top
        self.base_morning, self.base_close, self.rejected = order_filters(
            gate.A, gate, 'ema', mask, excluded or {})
        if rank_filter or diagnostic:
            gate.top = self.top
        if rank_filter or union:
            gate.shape = self.shape
        if rank_filter:
            retries = gate.retries
            gate.retries = lambda d, p, night: [j for j in retries(d, p, night) if hits[d, j] == 15]
            self.gate_morning = gate.morning
            gate.morning = self.rank_pending

    def sort(self, ids, d, limit=None):
        scores = self.gate.scores[d-1]
        result = ranked(scores, self.ties, ids, limit)
        if self.diagnostic:
            values = scores[result]
            self.tied_calls += int(np.any(values[1:] == values[:-1]))
        return result

    def top(self, ids, d, limit=None):
        if self.rank_filter:
            ids = [j for j in ids if self.hits[d, j] == 15]
        if self.diagnostic and limit is None:
            self.raw.update(ids)
        return self.sort(ids, d, limit) if self.rank_filter else self.base_top(ids, d, limit)

    def shape(self, d, ids):
        # H is defined before applying the structural filter.
        gate = self.gate
        with patch.object(gate, 'top', self.sort if self.rank_filter else self.base_top):
            self.legacy = set(self.base_shape(d, ids))
        if not self.union:
            return self.legacy
        ids = np.asarray(ids, dtype=int)
        ep = self.features['ep'][d, ids]
        pullback = self.features['pullback'][d, ids]
        signaled = ep | pullback
        self.new_setups = {j: tuple(s for s, yes in (('EP', is_ep), ('pullback', is_pullback)) if yes)
                           for j, is_ep, is_pullback in zip(ids[signaled], ep[signaled], pullback[signaled])}
        return self.legacy | self.new_setups.keys()

    def morning(self, d, orders, positions, trades):
        self.raw.clear()
        self.new_setups.clear()
        self.legacy.clear()
        short = self.base_morning(d, orders, positions, trades)
        if self.diagnostic:
            self.raw.update(e[1] for e in self.gate.resolved.get(d, ()) if e[2] > 0)
        return short

    def rank_pending(self, d, orders, positions, trades):
        intents = self.gate_morning(d, orders, positions, trades)
        ranked = self.sort({e[1] for e in intents if e[2] > 0}, d)
        ranks = {j: rank for rank, j in enumerate(ranked)}
        # JS1 appends watched retries to the shortlisted names. Rank the resulting
        # long batch as a whole before DN-b defers it to the close.
        return [((e[0][0], (ranks[e[1]], *e[0][1][1:])), *e[1:]) if e[2] > 0 else e for e in intents]

    def setup(self, d, entry):
        j = entry[1]
        if entry[5].startswith('js1_pending'):
            return 'breakout', 'pending', ()
        extra = self.new_setups.get(j, ())
        old = (j in self.legacy or
               (entry[5].endswith('_retry') and js1_system.L.E.D.buy_points(self.gate.A, d, j)))
        if extra:
            return extra[0], 'overlap' if old else 'added', extra
        label = legacy_setup(self.gate, d, j)
        return label if label in SETUPS else 'other', label, ()

    def close(self, d, orders, positions, trades):
        gate = self.gate
        entries = self.base_close(d, orders, positions, trades)
        if self.diagnostic:
            return entries
        day = gate.days[d]
        for entry in entries:
            j = entry[1]
            key = day, gate.codes[j]
            setup, source, extra = self.setup(d, entry)
            self.entries.setdefault(key, (setup, source))
            if self.trace and key not in self.notes:
                score = float(gate.scores[d-1, j])
                flags = int(self.hits[d, j])
                factors = [float(v) if math.isfinite(v) else None for v in self.features['factors'][:, d, j]]
                self.notes[key] = dict(setup=setup, source=source, added_shapes=extra, score=score if math.isfinite(score)
                                       else None, batch=entry[0][1][0], rank=entry[0][1][1]+1,
                                       factors=dict(zip(FACTORS, factors, strict=True)),
                                       hits={k: bool(flags & (1 << i)) for i, k in enumerate(FACTORS)})
        return entries
