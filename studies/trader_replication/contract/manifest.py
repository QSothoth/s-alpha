"""What a result was computed on, and whether two results may be compared for promotion.

Every number that is reported or used to choose a version carries a Manifest built from the artefacts that actually
ran (not from what a report says afterwards).  `compare` is the one place that turns two results into a score
difference: when the two manifests differ in anything but the strategy itself, or either side was fed hindsight
(the trader's tickets or dates, a list chosen after the fact), the pair is shown as a diagnostic and carries no
difference and no promotion.  docs/TRADER_PROTOCOL_CN.md section 7.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math

UNKNOWN = 'unknown'
INSTRUMENTS = ('stock', 'option', 'stock_proxy')
POOL_KINDS = ('frozen_universe', 'rolling_known', 'hindsight')
# Times within a session, in the order they become known.  A decision may only use inputs known at or before the
# time its order is placed, and fills no earlier than that.
PHASES = ('prior_close', 'open', 'intraday', 'preclose', 'close', 'next_open')
PROXIES = ('', 'preclose')      # 'preclose': close-confirmed signals filled at that close, standing for the board's
                                # pre-close snapshot run (studies/trader_screens/intraday.py); a recorded approximation


@dataclass(frozen=True)
class Timing:
    signal_inputs: str = UNKNOWN  # latest phase of the bar data the entry signal reads
    rank_inputs: str = UNKNOWN    # latest phase of the data that ranks or truncates candidates
    fill: str = UNKNOWN           # phase at which the order fills
    proxy: str = ''
    paths: tuple[Timing, ...] = ()  # alternative order paths (e.g. prior-night limit plus close confirmation)

    def __post_init__(self):
        object.__setattr__(self, 'paths', tuple(Timing(**path) if isinstance(path, dict) else path
                                                for path in self.paths))

    @property
    def uses_preclose(self):
        return self.proxy == 'preclose' or any(path.uses_preclose for path in self.paths)

    def problems(self):
        if self.paths:
            return [problem for path in self.paths for problem in path.problems()]
        out = []
        for name in ('signal_inputs', 'rank_inputs', 'fill'):
            value = getattr(self, name)
            if value == UNKNOWN:
                out.append(f'timing.{name} unknown')
            elif value not in PHASES:
                raise ValueError(f'timing.{name} {value!r}: one of {PHASES}')
        if self.proxy not in PROXIES:
            raise ValueError(f'timing.proxy {self.proxy!r}: one of {PROXIES}')
        if out:
            return out
        fill = PHASES.index(self.fill)
        signal, rank = PHASES.index(self.signal_inputs), PHASES.index(self.rank_inputs)
        close = PHASES.index('close')
        if signal > fill or (signal == fill == close and self.proxy != 'preclose'):
            out.append(f'signal read at {self.signal_inputs} cannot fill at {self.fill}')
        if rank >= fill:
            # the final volume, close or range of the day cannot rank orders filled that day, proxy or not
            out.append(f'ranking read at {self.rank_inputs} cannot order fills at {self.fill}')
        return out


@dataclass(frozen=True)
class Manifest:
    trader: str
    tool: str                                   # rflow, js_harness, compare, board, ...
    instrument: str                             # what the account trades: the trader's own instrument or a proxy
    pool: dict                                  # {'id': ..., 'kind': frozen_universe | rolling_known | hindsight}
    data: dict                                  # {'tag': ..., 'digest': ...} of the panel actually read
    period: tuple                               # (first, last) session evaluated, ISO dates
    timing: Timing = field(default_factory=Timing)
    hints: dict = field(default_factory=lambda: {'tickets': False, 'dates': False})  # fed the trader's answers
    ledger: str = 'none'                        # ledger version / sha the run read, 'none' if it read none
    costs: str = UNKNOWN                        # financing, borrow and commission convention id
    seeds: tuple | None = None                  # random paths compared, None when deterministic
    code: str = UNKNOWN                         # source fingerprint (may differ between the two sides)

    def __post_init__(self):
        if self.instrument not in INSTRUMENTS:
            raise ValueError(f'instrument {self.instrument!r}: one of {INSTRUMENTS}')
        if self.pool.get('kind') not in POOL_KINDS:
            raise ValueError(f'pool.kind {self.pool.get("kind")!r}: one of {POOL_KINDS}')
        if not self.pool.get('id'):
            raise ValueError('pool.id is required')
        if set(self.hints) != {'tickets', 'dates'} or not all(isinstance(v, bool) for v in self.hints.values()):
            raise ValueError('hints must be {"tickets": bool, "dates": bool}')
        if len(self.period) != 2 or not self.period[0] <= self.period[1]:
            raise ValueError('period must be (first, last) ISO dates')
        if isinstance(self.timing, dict):
            object.__setattr__(self, 'timing', Timing(**self.timing))
        if isinstance(self.period, list):
            object.__setattr__(self, 'period', tuple(self.period))
        if isinstance(self.seeds, list):
            object.__setattr__(self, 'seeds', tuple(self.seeds))

    @property
    def hindsight(self):
        return self.pool['kind'] == 'hindsight' or any(self.hints.values())

    def problems(self):
        """Why this result alone cannot support a promotion (empty when it can)."""
        out = list(self.timing.problems())
        if self.hindsight:
            out.append('fed hindsight: ' + ', '.join(
                [f'pool {self.pool["id"]} chosen after the fact'] * (self.pool['kind'] == 'hindsight')
                + [f'{k} supplied' for k, v in self.hints.items() if v]))
        for name in ('tool', 'costs'):
            if getattr(self, name) == UNKNOWN:
                out.append(f'{name} unknown')
        if UNKNOWN in (self.data.get('tag', UNKNOWN), self.data.get('digest', UNKNOWN)):
            out.append('data identity unknown')
        return out

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, value):
        return cls(**{**value, 'timing': Timing(**value.get('timing', {}))})


MATCHED = ('trader', 'instrument', 'pool', 'data', 'period', 'timing', 'hints', 'ledger', 'costs')


def mismatches(a, b):
    out = [f'{name} differs: {getattr(a, name)!r} vs {getattr(b, name)!r}'
           for name in MATCHED if getattr(a, name) != getattr(b, name)]
    if (a.seeds is None) != (b.seeds is None) or (a.seeds is not None and sorted(a.seeds) != sorted(b.seeds)):
        out.append(f'seeds differ: {a.seeds!r} vs {b.seeds!r}')
    return out


def compare(candidate, reference, score_of):
    """candidate / reference: (Manifest, result).  score_of(result) -> float.  Returns
    {'kind': 'promotable' | 'diagnostic', 'reasons': [...], 'candidate': score, 'reference': score, 'delta': ...};
    'delta' is None for a diagnostic pair, so nothing downstream can turn it into an advance."""
    (ma, ra), (mb, rb) = candidate, reference
    reasons = [f'candidate: {p}' for p in ma.problems()] + [f'reference: {p}' for p in mb.problems()]
    reasons += mismatches(ma, mb)
    a, b = score_of(ra), score_of(rb)
    finite = all(isinstance(x, (int, float)) and math.isfinite(x) for x in (a, b))
    if not finite:
        reasons.append('score missing or not finite')
    kind = 'diagnostic' if reasons else 'promotable'
    return {'kind': kind, 'reasons': reasons, 'candidate': a, 'reference': b,
            'delta': a - b if kind == 'promotable' else None,
            'caveats': sorted({f'{m.trader}/{m.tool}: close fills stand for the pre-close run'
                               for m in (ma, mb) if m.timing.uses_preclose})}
