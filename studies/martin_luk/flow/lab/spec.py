"""Validate a declared set of candidates, controls and seed tracks."""
from dataclasses import dataclass, fields
import re

from .breadth_gate import MODES as BREADTH_MODES
from .cache import FOLDS, STAGES, pf0
from .engine import EntryQueueHook, GateHook, ManagerHook, RankerHook, UniverseHook
from .feedback_gate import MODES
from .guard import read_json
from .replay import Candidate

HOOKS = {'gate': GateHook, 'universe': UniverseHook, 'ranker': RankerHook,
         'queue': EntryQueueHook, 'manager': ManagerHook}
PYTHON_HOOKS = {'customize', 'short_orders'}
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9+_.-]{0,63}')


@dataclass(frozen=True)
class Experiment:
    name: str
    candidates: tuple
    leverages: tuple
    fast_seeds: tuple
    full_seeds: tuple
    reference: str | None

    def seeds(self, track):
        return self.fast_seeds if track == 'fast' else self.full_seeds


def _name(value):
    if not isinstance(value, str) or not NAME.fullmatch(value) or '..' in value:
        raise ValueError(f'Invalid name: {value!r}')
    return value


def _seeds(value):
    if (not isinstance(value, list) or not value or len(set(value)) != len(value)
            or any(type(seed) is not int or not 0 <= seed <= 10 for seed in value)):
        raise ValueError('Seeds must be unique integers from 0 to 10')
    return tuple(value)


def _hook(cls, raw):
    if set(raw) & PYTHON_HOOKS:
        raise ValueError('Custom functions are available through the Python API')
    for f in fields(cls):
        if isinstance(f.default, tuple) and f.name in raw:
            raw[f.name] = tuple(raw[f.name])
    return cls(**raw)


def _candidate(raw):
    options = dict(raw)
    _name(options['name'])
    options['model'] = _name(options.get('model', 'PF1'))
    columns = tuple(options.get('columns', ()))
    if len(set(columns)) != len(columns) or not set(columns) <= set(pf0.NAMES) - set(STAGES):
        raise ValueError(f'Invalid technical columns for {options["name"]}')
    options['columns'] = columns
    for name, cls in HOOKS.items():
        options[name] = _hook(cls, dict(options.get(name, {})))
    item = Candidate(**options)
    if item.fold not in FOLDS:
        raise ValueError(f'Unknown fold: {item.fold}')
    if item.ranker.mode not in ('score', 'code_order') or item.queue.mode not in ('funded_prefix', 'uncut', 'next_open'):
        raise ValueError('Unknown ranker or queue mode')
    if item.gate.mode not in ('R-idx', 'R-fb', 'R-both', 'DR1', 'none'):
        raise ValueError(f'Unknown gate mode: {item.gate.mode}')
    if item.gate.feedback_mode is not None and (
            item.gate.mode != 'R-idx' or item.gate.feedback_mode not in MODES):
        raise ValueError('Stepped feedback requires R-idx and a known feedback mode')
    if item.gate.breadth_mode is not None and (
            item.gate.mode != 'R-idx' or item.gate.breadth_mode not in BREADTH_MODES
            or item.gate.feedback_mode != ('FB-DD' if item.gate.breadth_mode == 'BR-c' else None)):
        raise ValueError('Breadth gates require R-idx and BR-c additionally requires FB-DD')
    if (len(item.gate.gross_caps) != 3 or len(item.gate.daily_caps) != 3
            or any(not 0 < cap <= 2.8 for cap in item.gate.gross_caps)
            or any(type(cap) is not int or not 0 <= cap <= 5 for cap in item.gate.daily_caps)
            or not 0 <= item.gate.deep_red_breadth <= 1):
        raise ValueError('Invalid gate limits')
    if not 0 < item.queue.trial_weight <= .30 or not 0 <= item.queue.min_order_equity_frac < item.queue.trial_weight:
        raise ValueError('Invalid trial sizing')
    if not 0 < item.queue.risk <= .03:
        raise ValueError('Invalid per-trade risk fraction')
    if item.manager.weak_close not in ('C-50', 'C-uw', 'K-pre', 'off'):
        raise ValueError('Unknown weak-close rule')
    if any(not 0 < v <= .30 for v in item.manager.proof_targets) or any(
            a >= b for a, b in zip(item.manager.proof_targets, item.manager.proof_targets[1:])):
        raise ValueError('Proof targets must increase within the single-name cap')
    return item


def load_spec(path):
    spec = read_json(path)
    allowed = {'name', 'candidates', 'leverages', 'fast_seeds', 'full_seeds', 'reference'}
    if set(spec) - allowed:
        raise ValueError(f'Unknown spec fields: {sorted(set(spec) - allowed)}')
    candidates = tuple(map(_candidate, spec['candidates']))
    names = {c.name for c in candidates}
    if not 1 <= len(names) == len(candidates) <= 5:
        raise ValueError('Declare one to five uniquely named candidates')
    leverage = tuple(spec.get('leverages', ['L2.8', 'L1']))
    if (not leverage or len(set(leverage)) != len(leverage) or any(
            not re.fullmatch(r'L[12](?:\.\d+)?', x) or not 1 <= float(x[1:]) <= 2.8 for x in leverage)):
        raise ValueError('Leverage must be between L1 and L2.8')
    fast = _seeds(spec.get('fast_seeds', [0, 1, 2]))
    full = _seeds(spec.get('full_seeds', list(range(11))))
    reference = spec.get('reference')
    if not set(fast) <= set(full) or reference is not None and reference not in names:
        raise ValueError('Tracks or reference differ from the declared candidates')
    if reference is not None and len({c.fold for c in candidates}) != 1:
        raise ValueError('A reference requires candidates on the same fold')
    return Experiment(_name(spec['name']), candidates, leverage, fast, full, reference)
