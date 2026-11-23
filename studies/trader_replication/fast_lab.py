"""Fast Knob Lab: many knob settings of the registered stock systems on the selection period, each through the one
shared engine (system.simulate), in one process that keeps what does not change between settings.

Research only.  Nothing on the board path (runner, systems, invariants, trader_screens) imports this module, and a
lab number is never a registered result: a candidate is promoted only through the usual cold replay
(twin_kit.replay / runner.run) and contract.compare.

What is kept, and why the replay is still the registered one
    L0  the bounded frozen US panel cut before forward adjustment at 2025-12-31 (panels.arrays(..., bounded=True)),
        read once; its arrays are made read-only.  Derived features live in one FeatureCache per trader (two
        traders' studies use the same cache keys for different measures, so a cache is never shared between
        traders) and the JS1 stage panel (stage.panel_stages, a pure function of its input arrays) is memoised on
        the content hash of every array it is given.
    L1  a trader's build (entries, rules, mask, pool and the arrays build() leaves on its own copy of the panel)
        for one upstream configuration (everything but rule_opts).  A setting that changes only rule_opts reuses
        it: the rules are the cached ones with the changed fields replaced.  Each (trader, rule_opts key) is
        admitted to that path only after a probe: the full rebuild with that setting gives the same build
        outputs, rules equal in value and type, and the same trade ledger.  Otherwise the key always rebuilds.
    L2  records, ablations and the 9-trader broadcast (sweep).

The replay is system.simulate with its default entry_day_stop=True; no override may name entry_day_stop.  The data
are locked to the frozen release through 2025-12-31 (the selection period); a later end raises.

    PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python -B"
    $PY -m studies.trader_replication.fast_lab profile [--traders martin_luk,clement_ang]
    $PY -m studies.trader_replication.fast_lab verify [--all | martin_luk ...] [--out verify.json]
    $PY -m studies.trader_replication.fast_lab baseline [--all | trader ...] [--out baseline.json]
    $PY -m studies.trader_replication.fast_lab sweep --spec spec.json [--out rows.jsonl]

Sweep spec (JSON):
    {"traders": "all" | ["martin_luk", ...],
     "candidates": [{"name": "wol_off", "override": {"rule_opts.winner_only_leverage": false}}, ...],
     "ablate": {"rule_opts.max_open": 10, ...},         # optional: each key alone against the baseline
     "funnel": false, "recheck": false}
Overrides are nested dicts or dotted keys ('rule_opts.exposure.trial_gross'); dicts merge recursively, any other
value replaces.  A key the trader's configuration does not have is reported in `new_keys` (a misspelt knob would
otherwise look like a knob without effect).
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import resource
import sys
import time
from collections import Counter, OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, fields
from pathlib import Path

import numpy as np

from . import panels, stage as SG, study as ST, system as Y, systems as SY, twin_kit as TK
from .contract import hard_lines as HL

SELECTION = ('2024-01-02', '2025-12-31')
LOCK_END = '2025-12-31'           # the last session the lab may read (the selection period's end)
BOARD_US = ('martin_luk', 'mark_minervini', 'christian_flanders', 'qullamaggie', 'oliver_kell', 'clement_ang',
            'marios_stamatoudis', 'dan_zanger', 'evan_medeiros')
FEATURE_MIB = 96                  # one trader's derived-feature cache
MAX_BUILDS = 2                    # cached builds kept (the current trader's base and one more)
FORBIDDEN = ('entry_day_stop',)   # never a knob: the engine's entry-day stop stays on


# ----- small helpers -----
def rss_now():
    """Resident set size now (MiB), from /proc; the peak is rss_peak()."""
    try:
        with open('/proc/self/statm') as f:
            return int(f.read().split()[1]) * resource.getpagesize() / 2 ** 20
    except OSError:
        return float('nan')


def rss_peak():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def canon(x):
    """A JSON-ready, order-stable copy: numpy scalars as Python numbers, non-finite floats as strings, tuples as
    lists, sets sorted, dict keys as strings."""
    if isinstance(x, dict):
        return {str(k): canon(v) for k, v in sorted(x.items(), key=lambda kv: str(kv[0]))}
    if isinstance(x, (list, tuple)):
        return [canon(v) for v in x]
    if isinstance(x, (set, frozenset)):
        return sorted((canon(v) for v in x), key=repr)
    if isinstance(x, np.ndarray):
        return canon(x.tolist())
    if isinstance(x, (np.bool_, bool)):
        return bool(x)
    if isinstance(x, (np.integer, int)):
        return int(x)
    if isinstance(x, (np.floating, float)):
        v = float(x)
        return v if math.isfinite(v) else repr(v)
    if x is None or isinstance(x, str):
        return x
    return repr(x)


def sha(value):
    return hashlib.sha256(json.dumps(canon(value), sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def ledger_hash(trades):
    """SHA-256 of every trade with every field (executions, fees in pnl, the open positions' state), in order."""
    return sha(trades)


def curve_hash(curve):
    return hashlib.sha256(np.ascontiguousarray(np.asarray(curve, np.float64)).tobytes()).hexdigest()


def expand(change):
    """Dotted keys to nested dicts: {'rule_opts.exposure.trial_gross': .8} -> {'rule_opts': {'exposure': {...}}}."""
    out = {}
    for key, value in (change or {}).items():
        parts = str(key).split('.')
        node = out
        for p in parts[:-1]:
            node = node.setdefault(p, {})
            if not isinstance(node, dict):
                raise ValueError(f'override {key!r} goes through a non-dict value')
        value = expand(value) if isinstance(value, dict) else value
        if isinstance(node.get(parts[-1]), dict) and isinstance(value, dict):
            node[parts[-1]] = merge(node[parts[-1]], value)
        else:
            node[parts[-1]] = value
    return out


def merge(base, change):
    """A deep copy of base with change merged in: dicts recursively, any other value replaced."""
    out = copy.deepcopy(base)
    for k, v in change.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def forbidden(change, path=''):
    """Dotted names of forbidden keys anywhere in an override."""
    out = []
    for k, v in change.items():
        name = f'{path}{k}'
        if str(k) in FORBIDDEN:
            out.append(name)
        if isinstance(v, dict):
            out += forbidden(v, name + '.')
    return out


def new_keys(base, change, path=''):
    """Dotted keys of the override the base configuration does not have."""
    out = []
    for k, v in change.items():
        name = f'{path}{k}'
        if k not in base:
            out.append(name)
        elif isinstance(v, dict) and isinstance(base[k], dict):
            out += new_keys(base[k], v, name + '.')
    return out


def freeze(x):
    """Make every array reachable through dicts / lists / tuples / namedtuples read-only."""
    if isinstance(x, np.ndarray):
        x.setflags(write=False)
    elif isinstance(x, dict):
        for v in x.values():
            freeze(v)
    elif isinstance(x, (list, tuple)):
        for v in x:
            if isinstance(v, (np.ndarray, dict, list, tuple)):
                freeze(v)


def same_value(a, b):
    """Equal values, arrays compared with NaN == NaN, nested containers element by element."""
    if isinstance(a, np.ndarray) or isinstance(b, np.ndarray):
        if not (isinstance(a, np.ndarray) and isinstance(b, np.ndarray)) or a.shape != b.shape or a.dtype != b.dtype:
            return False
        return bool(np.array_equal(a, b, equal_nan=a.dtype.kind in 'fc'))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(same_value(a[k], b[k]) for k in a)
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return type(a) is type(b) and len(a) == len(b) and all(same_value(x, y) for x, y in zip(a, b))
    return sha(a) == sha(b)


class FrozenCache(TK.FeatureCache):
    """twin_kit.FeatureCache whose arrays are read-only once stored (a study writing into a cached feature would
    otherwise change every later setting of the session)."""

    def __setitem__(self, key, value):
        freeze(value)
        super().__setitem__(key, value)


@contextmanager
def stage_memo(memo):
    """stage.panel_stages memoised on the content of every array it is given (and its other arguments)."""
    original = SG.panel_stages

    def cached(panel, *args, **kwargs):
        h = hashlib.sha256()
        for k in sorted(panel):
            v = np.ascontiguousarray(panel[k])
            h.update(k.encode())
            h.update(str((v.dtype.str, v.shape)).encode())
            h.update(v.tobytes())
        h.update(repr((args, sorted(kwargs.items()))).encode())
        key = h.hexdigest()
        if key not in memo:
            got = original(panel, *args, **kwargs)
            freeze(list(vars(got).values()) if hasattr(got, '__dict__') else list(got))
            memo[key] = got
        return memo[key]

    SG.panel_stages = cached
    try:
        yield
    finally:
        SG.panel_stages = original


@dataclass
class Build:
    trader: str
    up_key: str
    A: dict                   # the trader's own copy of the panel dict, with what build() added to it
    st: object
    cfg: dict
    entries: list
    rules: object
    mask: np.ndarray
    pool: np.ndarray
    seconds: float
    keys: frozenset = frozenset()     # the panel dict's keys when build() returned (ema_inputs adds more later)


def build_outputs(b):
    """What a build hands to the replay, for the probe: entries, rules, mask, pool and every non-panel array or value
    build() left on its panel dict."""
    extra = {k: b.A[k] for k in b.keys if k != 'F'}
    return dict(entries=b.entries, mask=b.mask, pool=b.pool, extra=extra)


# ----- the session -----
class LabSession:
    """One process, one bounded panel, many settings.  `A` (tests) replaces the frozen panel; its last day may not
    pass LOCK_END either."""

    def __init__(self, A=None, *, start=SELECTION[0], end=SELECTION[1], feature_mib=FEATURE_MIB,
                 max_builds=MAX_BUILDS, systems=None):
        if str(end) > LOCK_END:
            raise ValueError(f'fast_lab reads the selection period only: end {end} is after {LOCK_END}')
        TK.tune_malloc()
        self.start, self.end = str(start), str(end)
        t = time.time()
        if A is None:
            A = panels.arrays('us', self.end, 'frozen', bounded=True)
            A['F'].p = {}                       # Feat holds its own float copies (as runner.run)
        if str(A['days'][-1]) > LOCK_END or str(A['days'][-1]) > self.end:
            raise ValueError(f'panel reaches {A["days"][-1]}, past {self.end}')
        self.panel_seconds = time.time() - t
        F = A['F']
        for name in ('o', 'h', 'l', 'c', 'v', 'volume', 'turnover', 'raw', 'raw_close'):
            if isinstance(getattr(F, name, None), np.ndarray):
                getattr(F, name).setflags(write=False)
        freeze({k: v for k, v in A.items() if k != 'F'})
        self.A0 = A
        self.feature_bytes = int(feature_mib) << 20
        self.max_builds = max_builds
        self._systems = systems or {}            # tests: trader -> (study, configuration)
        self._cache_owner = None
        self._stages = {}
        self._builds = OrderedDict()
        self._safe = {}                          # (trader, rule_opts key) -> True (probe passed) / False

    # -- what a trader is
    def system(self, trader):
        if trader in self._systems:
            st, cfg = self._systems[trader]
        else:
            x = SY.get(trader)
            st, cfg = x.study, x.config
        return st, copy.deepcopy(cfg)

    def _features_for(self, trader):
        if self._cache_owner != trader:
            old = getattr(self.A0['F'], '_c', None)
            if old is not None:
                old.clear()
            self.A0['F']._c = FrozenCache(self.feature_bytes)
            self._cache_owner = trader
            for key in [k for k in self._builds if k[0] != trader]:
                del self._builds[key]
            TK.release()

    @contextmanager
    def _trader(self, trader, st):
        root = SY.study_origin_root(st) if hasattr(SY, 'study_origin_root') else None
        with SY.source_only_trader(trader.split('@')[0], root=root):
            yield SY.ensure_fresh_study(st)

    # -- L1
    def _build(self, trader, st, cfg):
        self._features_for(trader)
        A = dict(self.A0)
        t = time.time()
        with self._trader(trader, st) as fresh, stage_memo(self._stages):
            entries, rules, mask, pool = fresh.build(A, cfg)
        seconds = time.time() - t
        freeze(mask)
        freeze(pool)
        freeze({k: v for k, v in A.items() if k != 'F' and k not in self.A0})
        return Build(trader, up_key(cfg), A, fresh, cfg, entries, rules, mask, pool, seconds, frozenset(A))

    def _cached_build(self, trader, st, cfg):
        key = (trader, up_key(cfg))
        b = self._builds.get(key)
        if b is not None:
            self._builds.move_to_end(key)
            return b, False
        b = self._build(trader, st, cfg)
        self._builds[key] = b
        while len(self._builds) > self.max_builds:
            self._builds.popitem(last=False)
        return b, True

    def _replay(self, b, rules, track, end=None):
        with self._trader(b.trader, b.st) as fresh:
            ema = fresh.ema_inputs(b.A, b.pool, rules)
            freeze(ema)
            px = dict(fresh.px(b.A))
            if px.get('resting_orders') is not None:
                px['resting_orders'] = [list(row) for row in px['resting_orders']]
            if px.get('kind_pools') is not None:
                px['kind_pools'] = dict(px['kind_pools'])
            entries = [list(row) for row in b.entries]
            curve, dates, tr = Y.simulate(px, ema, rules, entries, self.start, end or self.end, audit=True,
                                          track=track)
        return np.asarray(curve, float), [str(d) for d in dates], tr, entries

    # -- one setting
    def run(self, trader, override=None, *, recheck=False):
        """(record of how it ran, run dict): the setting's replay.  path: 'cached' (same build, same rules),
        'exec' (cached build, rules with changed rule_opts, all probed), 'probe' (rebuilt to admit new rule_opts
        keys), 'rebuild'."""
        st, base = self.system(trader)
        change = expand(override)
        bad = forbidden(change)
        if bad:
            raise ValueError(f'{bad}: entry_day_stop is not a knob (the engine keeps the entry-day stop on)')
        cfg = merge(base, change)
        t0 = time.time()
        b, built = self._cached_build(trader, st, cfg)
        changed = sorted(k for k in set(cfg.get('rule_opts', {})) | set(b.cfg.get('rule_opts', {}))
                         if not same_value(cfg.get('rule_opts', {}).get(k), b.cfg.get('rule_opts', {}).get(k)))
        probe = None
        if built or not changed:
            path, use, rules = ('rebuild' if built else 'cached'), b, b.rules
        elif all(self._safe.get((trader, k)) for k in changed):
            path, use, rules = 'exec', b, derived_rules(b.rules, cfg, changed)
        else:
            probing = not any(self._safe.get((trader, k)) is False for k in changed)
            seen = None
            if probing:                          # the cached build's replay with the derived rules, before the rebuild
                try:
                    c1, _, tr1, _ = self._replay(b, derived_rules(b.rules, cfg, changed), self.track())
                    seen = (ledger_hash(tr1), curve_hash(c1))
                    del c1, tr1
                except (KeyError, TypeError, ValueError):
                    seen = None
            self.A0['F']._c.clear()              # one build's arrays at a time: the rebuild recomputes its features
            TK.release()
            nb = self._build(trader, st, cfg)
            ok = probe_build(b, nb, cfg, changed) if probing else None
            if ok is not None:
                probe = dict(keys=changed, outputs=ok['outputs'], rules=ok['rules'])
            path, use, rules = 'probe' if ok is not None else 'rebuild', nb, nb.rules
            if ok is not None and ok['outputs'] and ok['rules'] and seen is not None:
                c2, _, tr2, _ = self._replay(nb, nb.rules, self.track())
                probe['ledger'] = seen == (ledger_hash(tr2), curve_hash(c2))
            for k in changed:
                if self._safe.get((trader, k)) is not False:
                    self._safe[(trader, k)] = bool(probe and probe['outputs'] and probe['rules']
                                                   and probe.get('ledger'))
        if path in ('probe', 'rebuild'):
            TK.release()                         # what the build or the probe's second replay left goes back
        track = self.track()
        t1 = time.time()
        curve, dates, tr, entries = self._replay(use, rules, track)
        sim = time.time() - t1
        run = dict(curve=curve, dates=dates, trades=tr, entries=entries, rules=rules, track=track, build=use, cfg=cfg)
        how = dict(path=path, build_seconds=round(b.seconds if built else (use.seconds if use is not b else 0.0), 3),
                   simulate_seconds=round(sim, 3), elapsed_sec=round(time.time() - t0, 3),
                   new_keys=new_keys(base, change), probe=probe)
        if recheck and path in ('exec', 'cached'):
            nb = self._build(trader, st, cfg)
            c2, _, tr2, _ = self._replay(nb, nb.rules, self.track())
            how['recheck'] = ledger_hash(tr2) == ledger_hash(tr) and curve_hash(c2) == curve_hash(curve)
        return how, run

    @staticmethod
    def track():
        return dict(phases=[], positions=[], budgets=[], pending_orders=[], proof_adds=[], entry_attempts=[],
                    compact_attempts=True)

    def evaluate(self, trader, override=None, *, funnel='fast', recheck=False, label=''):
        """The standard record of one setting (see record())."""
        how, run = self.run(trader, override, recheck=recheck)
        rec = record(trader, self, run, how, funnel=funnel)
        rec.update(label=label, override=canon(expand(override)))
        return rec


def up_key(cfg):
    """Digest of the configuration without rule_opts: one cached build per value."""
    return sha({k: v for k, v in cfg.items() if k != 'rule_opts'})


def derived_rules(rules, cfg, changed):
    """The cached rules with the changed rule_opts fields set from cfg (each in the type the cached field has:
    a tuple stays a tuple, a list a list)."""
    ro = cfg.get('rule_opts', {})
    opts = {}
    names = {f.name for f in fields(rules)}
    for k in changed:
        if k not in ro:
            raise KeyError(f'rule_opts.{k} removed: rebuild')
        v = copy.deepcopy(ro[k])
        if k in names and isinstance(getattr(rules, k), tuple) and isinstance(v, list):
            v = tuple(v)
        opts[k] = v
    return Y.rules_with(rules, **opts)


def probe_build(b, nb, cfg, changed):
    """Whether the rebuilt setting nb hands the replay what the cached build b does (outputs) and whether the
    cached rules with the changed fields equal nb's rules in value and type."""
    try:
        derived = derived_rules(b.rules, cfg, changed)
        rules_ok = type(derived) is type(nb.rules) and derived == nb.rules
    except (KeyError, TypeError, ValueError):
        rules_ok = False
    a, z = build_outputs(b), build_outputs(nb)
    outputs_ok = (same_value(a['entries'], z['entries']) and same_value(a['mask'], z['mask'])
                  and same_value(a['pool'], z['pool']) and a['extra'].keys() == z['extra'].keys()
                  and all(same_value(a['extra'][k], z['extra'][k]) for k in a['extra']))
    return dict(outputs=bool(outputs_ok), rules=bool(rules_ok))


# ----- the record -----
def payoff(rets):
    r = np.asarray(rets, float)
    win = r > 0
    return float(r[win].mean() / -r[~win].mean()) if win.any() and (~win).any() and r[~win].mean() < 0 else None


def entry_day_stopped(t):
    return any(e.get('action') == 'stop_day0' for e in t.get('executions') or ())


def by_kind(trades, total):
    """Per (kind, side): trades, closed, win rate, payoff, entry-day stops and the pnl (equity units, open positions
    valued at the last close), with the account's remainder (financing, borrow) as its own row."""
    groups = {}
    for t in trades:
        groups.setdefault(f"{t['kind']}{'' if t['side'] > 0 else ':short'}", []).append(t)
    out = {}
    for name, ts in sorted(groups.items()):
        cl = [t for t in ts if t['why'] != 'end']
        ret = np.array([t['ret'] for t in cl], float)
        win = ret > 0
        d0 = sum(entry_day_stopped(t) for t in ts)
        out[name] = dict(trades=len(ts), closed=len(cl), win_rate=float(win.mean()) if len(cl) else None,
                         payoff=float(ret[win].mean() / -ret[~win].mean())
                         if win.any() and (~win).any() and ret[~win].mean() < 0 else None,
                         payoff_invested=payoff([t['ret_invested'] for t in cl]),
                         entry_day_stops=d0, entry_day_stop_rate=d0 / len(ts) if ts else None,
                         pnl=float(sum(t['pnl'] for t in ts)),
                         pnl_2024=float(sum(t['pnl'] for t in ts if t['entry'][:4] == '2024')),
                         pnl_2025=float(sum(t['pnl'] for t in ts if t['entry'][:4] == '2025')))
    out['_account_remainder'] = dict(pnl=float(total - sum(t['pnl'] for t in trades)))
    return out


def daily_cap(rules, cfg):
    """The daily entry cap exactly as invariants reads it for the hard line (invariants.py, behavior_red
    daily_entry_cap): max_new_all, else, for a long-only configuration, max_new_long plus the per-kind caps."""
    cap = rules.max_new_all
    if not cap and not cfg.get('short') and not (isinstance(cfg.get('sides'), (list, tuple)) and 'short' in cfg['sides']):
        cap = rules.max_new_long + sum(rules.max_new_by_kind.values()) if rules.max_new_long else 0
    return cap


def record(trader, lab, run, how, funnel='fast'):
    from .compare import metrics as M
    A, rules, tr, curve, dates = run['build'].A, run['rules'], run['trades'], run['curve'], run['dates']
    days = [str(d) for d in A['days']]
    d0, d1 = int(np.searchsorted(days, lab.start)), int(np.searchsorted(days, lab.end, side='right'))
    m = M(curve, A['days'][d0:d1], tr, run['entries'], d0, d1)
    closed = [t for t in tr if t['why'] != 'end']
    opened = Counter(t['entry'][:4] for t in tr)
    total = float(curve[-1] - 1)
    stopped = [t for t in tr if entry_day_stopped(t)]
    g = np.asarray(run['track'].get('gross', []), float)
    g = g[:len(curve)] if len(g) >= len(curve) else g
    held = np.zeros(len(curve))
    di = {d: i for i, d in enumerate(dates)}
    for t in tr:
        held[di[t['entry']]:(len(curve) if t['why'] == 'end' else di[t['exit']])] += 1
    problems = HL.account_problems(trader.split('@')[0], len(closed), m['win'], dict(opened), total,
                                   years=('2024', '2025'))
    cap = daily_cap(rules, run['cfg'])
    problems += HL.limits_problems(rules.max_position, rules.max_open, cap)
    if held.max(initial=0) > HL.MAX_OPEN:
        problems.append('realized_open')
    out = dict(trader=trader, period=[lab.start, lab.end],
               ret_2024=m['by_year'].get('2024'), ret_2025=m['by_year'].get('2025'), ret_2y=total,
               maxdd=m['maxdd'], trades_closed=len(closed), trades_2024=opened.get('2024', 0),
               trades_2025=opened.get('2025', 0), win_rate=m['win'], payoff_ratio=m['payoff'],
               payoff_invested=payoff([t['ret_invested'] for t in closed]),
               avg_win=m['avg_win'], avg_loss=m['avg_loss'], pnl_top10=m['pnl_top10'],
               entry_day_stops=len(stopped), entry_day_stop_rate=len(stopped) / len(tr) if tr else None,
               entry_day_stop_pnl_drag=float(sum(t['pnl'] for t in stopped)),
               gross_median=float(np.median(g)) if len(g) else None,
               gross_p90=float(np.percentile(g, 90)) if len(g) else None,
               gross_max=float(g.max()) if len(g) else None,
               zero_days_frac=float(np.mean(g <= 1e-9)) if len(g) else None,
               open_max=int(held.max(initial=0)),
               hard_lines_ok=not problems, hard_lines_problems=problems,
               kinds=by_kind(tr, total),
               ledger_hash=ledger_hash(tr), curve_hash=curve_hash(curve),
               rss_mib=round(rss_now(), 1), rss_peak_mib=round(rss_peak(), 1), **how)
    if funnel:
        out['funnel'] = ledger_funnel(trader, lab, run, deep=funnel == 'full')
    return out


# ----- his dated longs through the layers -----
def ledger_funnel(trader, lab, run, deep=False):
    """His dated longs entered in the period, per layer (any day of the matching window): in a pool as of the
    prior close, armed (an order or setup known the night before; EP gaps counted apart), reserved (inside the
    night's reservation), offered to the engine, bought; and each one's first missing layer.  `reserved` of the
    engine's own resting book (rules.resting) needs one short replay per night (deep=True); otherwise None."""
    b, cfg = run['build'], run['cfg']
    A, st = b.A, b.st
    if not getattr(SY._unwrap_study(st), 'ledger', None):
        return None                             # no trade ledger (Dan Zanger)
    loc = TK.located(st, A, lab.start, lab.end)
    if not loc:
        return dict(ledger_n=0)
    base = SY._unwrap_study(st)
    shape = b.pool.shape
    none = np.zeros(shape, bool)
    inpool = none.copy()
    for k, m in (A.get('kind_pools') or {}).items():
        if not str(k).startswith('s_'):
            inpool |= np.asarray(m, bool)
    if isinstance(base, ST.SetupStudy):
        inpool |= ST.lag(base.pool(A, cfg))
    armed, gaps = none.copy(), none.copy()
    v5 = A.get('v5') or {}
    for k, info in v5.items():
        if str(k).startswith('s_'):
            continue
        (gaps if info.get('pivot') is None else armed)[...] |= info['armed']
    resting = A.get('resting_orders')
    if resting is not None:
        for d, row in enumerate(resting[:shape[0]]):
            for e in row:
                if e[2] > 0:
                    armed[d, e[1]] = True
    if not v5 and resting is None:
        armed |= b.mask
    reserved, reserved_known = None, True
    if v5 and isinstance(base, ST.SetupStudy):
        sets = base.reserve(A, cfg, dict.fromkeys(v5), base.priority(A, cfg))
        reserved = armed.copy() if sets is None else np.zeros(shape, bool)
        if sets is not None:
            for d, js in enumerate(sets[:shape[0]]):
                reserved[d, list(js)] = True
            reserved &= armed
    elif resting is not None and getattr(run['rules'], 'resting', ''):
        reserved_known = deep
        reserved = nightly_reserved(lab, run, loc, armed) if deep else None
    else:
        reserved = armed.copy()
    attempts = {(a['code'], a['day']) for a in run['track'].get('entry_attempts', ()) if not str(a['kind']).startswith('s_')}
    offered_cells = {(d, e[1]) for d, lst in enumerate(run['entries']) for e in lst if e[2] > 0}
    bought = {(t['code'], t['entry']) for t in run['trades'] if t['side'] > 0}
    codes, days = [str(c) for c in A['codes']], [str(d) for d in A['days']]
    rows, first = [], Counter()
    count = Counter()
    for t, j, a, z, d in loc:
        w = range(a, z + 1)
        c = codes[j]
        has = dict(pool=any(inpool[x, j] for x in w), armed=any(armed[x, j] for x in w),
                   ep_gap=any(gaps[x, j] for x in w),
                   reserved=None if reserved is None else any(reserved[x, j] for x in w),
                   offered=any((c, days[x]) in attempts or (x, j) in offered_cells for x in w),
                   bought=any((c, days[x]) in bought for x in w))
        for k, v in has.items():
            count[k] += bool(v)
        if has['bought']:
            stage = 'bought'
        elif has['offered']:
            stage = 'offered_not_bought'
        elif has['reserved']:
            stage = 'reserved_not_triggered'
        elif has['armed']:
            stage = 'armed_not_reserved' if reserved is not None else 'armed_reservation_unknown'
        elif has['ep_gap']:
            stage = 'ep_gap_not_triggered'
        elif has['pool']:
            stage = 'pool_no_pattern'
        else:
            stage = 'out_of_pool'
        first[stage] += 1
        rows.append(dict(id=t.id, ticker=t.ticker, day=t.entry_date, stage=stage))
    return dict(ledger_n=len(loc), in_pool=count['pool'], armed=count['armed'], ep_gap=count['ep_gap'],
                reserved=count['reserved'] if reserved is not None else None, reserved_known=reserved_known,
                offered=count['offered'], bought=count['bought'],
                armed_not_reserved=first['armed_not_reserved'], first_missing=dict(first), rows=rows)


def nightly_reserved(lab, run, loc, armed):
    """The engine's own reservation for the nights his names were armed: the replay ended the session before, its
    report_next_session() is the same reserve() the full replay makes that night."""
    b = run['build']
    nights = sorted({x for _, j, a, z, _ in loc for x in range(a, z + 1) if armed[x, j]})
    days = [str(d) for d in b.A['days']]
    d0 = int(np.searchsorted(days, lab.start))
    out = np.zeros(armed.shape, bool)
    codes = {str(c): j for j, c in enumerate(b.A['codes'])}
    for x in nights:
        if x - 1 < d0:
            continue
        track = dict(pending_orders=[])
        lab._replay(b, run['rules'], track, end=days[x - 1])
        for o in track['pending_orders']:
            if o['side'] > 0 and o['code'] in codes:
                out[x, codes[o['code']]] = True
    return out & armed


# ----- commands -----
def board_traders():
    got = tuple(x.id for x in SY.board('us'))
    if got != BOARD_US:
        raise AssertionError(f'the US board changed: {got}')
    return list(got)


def traders_of(args):
    if getattr(args, 'all', False) or not getattr(args, 'traders', None):
        return board_traders()
    out = []
    for x in args.traders:
        out += [t for t in x.split(',') if t]
    return out


def official(trader, cfg, A, start, end):
    """The registered replay on a fresh copy of a cold panel (twin_kit.replay, its F cache emptied first)."""
    x = SY.get(trader)
    A['F']._c.clear()
    TK.release()
    track = dict(phases=[], positions=[], budgets=[], pending_orders=[], proof_adds=[])
    run = TK.replay(x.study, cfg, dict(A), start, end, track=track)
    closed = [t for t in run['trades'] if t['why'] != 'end']
    peak = np.maximum.accumulate(np.concatenate([[1.0], run['curve']]))[1:]
    return dict(ledger=ledger_hash(run['trades']), curve=curve_hash(run['curve']), trades=len(run['trades']),
                ret=float(run['curve'][-1] - 1), curve_values=np.asarray(run['curve'], float),
                rows=[sha(t)[:16] for t in run['trades']],     # one short digest per trade: where they part
                account=dict(ret=float(run['curve'][-1] - 1), trades=len(closed),
                             maxdd=float(np.max(1 - run['curve'] / peak))))


def board_account(trader, A):
    """runner.run (the board's entry) on the same cut panel: its account block (return, closed trades, drawdown)."""
    from . import runner
    A['F']._c.clear()
    TK.release()
    out = runner.run(SY.get(trader), 'us', 'frozen', A=dict(A), pending=False)['account']
    return dict(ret=float(out['ret']), trades=int(out['trades']), maxdd=float(out['maxdd']))


def variants(trader, cfg):
    """The settings verify replays: the base, a rule_opts change, an upstream change for three traders, a nested
    exposure change (Martin) and winner_only_leverage off (Clement); the base again at the end (A -> B -> A)."""
    out = [('base', {})]
    risk = cfg.get('rule_opts', {}).get('risk')
    if risk:
        out.append(('risk_x0.8', {'rule_opts.risk': round(risk * .8, 6)}))     # first change of the key: probe
        out.append(('risk_x0.9', {'rule_opts.risk': round(risk * .9, 6)}))     # admitted key: the fast path
    up = {'martin_luk': {'universe.adr_low': .05}, 'clement_ang': {'orders': 15}, 'qullamaggie': {'orders': 15}}
    if trader in up:
        out.append(('upstream', up[trader]))
    if trader == 'martin_luk':
        out.append(('exposure_trial_0.8', {'rule_opts.exposure.trial_gross': .8}))
    if trader == 'clement_ang':
        out.append(('wol_off', {'rule_opts.winner_only_leverage': False}))
    out.append(('base_again', {}))
    return out


def cmd_verify(args):
    traders = traders_of(args)
    start, end = SELECTION
    TK.tune_malloc()
    t = time.time()
    A = panels.arrays('us', end, 'frozen', bounded=True)
    A['F'].p, A['F']._c = {}, TK.FeatureCache(FEATURE_MIB << 20)     # as runner.run: values do not depend on it
    print(f'official panel {time.time() - t:.1f}s rss {rss_now():.0f} MiB', flush=True)
    ref = {}
    for trader in traders:
        cfg0 = SY.get(trader).config
        for name, ov in variants(trader, cfg0):
            if name == 'base_again':
                continue
            t = time.time()
            ref[trader, name] = official(trader, merge(cfg0, expand(ov)), A, start, end)
            print(f'official {trader} {name} {time.time() - t:.1f}s ret {ref[trader, name]["ret"]:+.4f} '
                  f'trades {ref[trader, name]["trades"]} rss {rss_now():.0f}', flush=True)
            if name == 'base':
                board = board_account(trader, A)
                ref[trader, 'runner'] = board
                print(f'runner.run {trader} account {board} same as twin_kit.replay: '
                      f'{board == ref[trader, name]["account"]}', flush=True)
    del A
    TK.release()
    lab = LabSession()
    print(f'lab panel {lab.panel_seconds:.1f}s rss {rss_now():.0f} MiB', flush=True)
    rows, ok_all = [], True
    for trader in traders:
        for name, ov in variants(trader, SY.get(trader).config):
            how, run = lab.run(trader, ov)
            want = ref[trader, 'base' if name == 'base_again' else name]
            mine = [sha(t)[:16] for t in run['trades']]
            curve_err = float(np.max(np.abs(run['curve'] - want['curve_values']))) \
                if len(run['curve']) == len(want['curve_values']) else float('inf')
            first_diff = next((i for i, (p, q) in enumerate(zip(mine, want['rows'])) if p != q), None)
            ok = (ledger_hash(run['trades']) == want['ledger'] and curve_hash(run['curve']) == want['curve']
                  and len(mine) == len(want['rows']))
            if how['path'] == 'probe':           # a probe that did not admit the key would have rebuilt silently
                ok &= bool(how['probe'] and how['probe']['outputs'] and how['probe']['rules'] and how['probe'].get('ledger'))
            if name == 'risk_x0.9':
                ok &= how['path'] == 'exec'
            board = ref.get((trader, 'runner')) if name in ('base', 'base_again') else None
            if board is not None:
                ok &= board == want['account']
            ok_all &= ok
            row = dict(trader=trader, variant=name, override=ov, ok=ok, path=how['path'], probe=how['probe'],
                       trades=len(mine), official_trades=want['trades'], ret=float(run['curve'][-1] - 1),
                       official_ret=want['ret'], curve_max_abs_err=curve_err, first_trade_diff=first_diff,
                       ledger_hash=ledger_hash(run['trades']), elapsed_sec=how['elapsed_sec'],
                       runner_account=board, replay_account=want['account'] if board is not None else None,
                       rss_mib=round(rss_now(), 1))
            rows.append(row)
            print(f"verify {trader} {name} {'PASS' if ok else 'FAIL'} path {how['path']} "
                  f"{how['elapsed_sec']:.2f}s trades {len(mine)} err {curve_err:.1e} rss {rss_now():.0f}", flush=True)
    out = dict(ok=ok_all, rows=rows, rss_peak_mib=round(rss_peak(), 1), period=list(SELECTION))
    write(args.out, out)
    print('ALL PASS' if ok_all else 'FAIL', f'peak rss {rss_peak():.0f} MiB')
    return 0 if ok_all else 1


def cmd_profile(args):
    traders = traders_of(args)
    t = time.time()
    lab = LabSession()
    rows = [dict(step='panel_load_cold', seconds=round(time.time() - t, 2), rss_mib=round(rss_now(), 1))]
    print(rows[-1], flush=True)
    for trader in traders:
        st, cfg = lab.system(trader)
        cold = lab._build(trader, st, cfg).seconds           # cold: this trader's features, the stage memo
        TK.release()
        b = lab._build(trader, st, cfg)                      # warm: same session, features and stages kept
        warm = b.seconds
        lab._builds[(trader, b.up_key)] = b
        t = time.time()
        c, _, tr, _ = lab._replay(b, b.rules, lab.track())
        sim = time.time() - t
        t = time.time()
        how, run = lab.run(trader)                            # cached: same configuration
        cached = time.time() - t
        risk = cfg.get('rule_opts', {}).get('risk')
        ov = {'rule_opts.risk': round(risk * .8, 6)} if risk else {}
        t = time.time()
        how1, _ = lab.run(trader, ov)                         # first rule_opts change: probe (one rebuild)
        probe = time.time() - t
        t = time.time()
        how2, _ = lab.run(trader, {'rule_opts.risk': round(risk * .9, 6)} if risk else {})   # admitted key: exec
        exe = time.time() - t
        t = time.time()
        rec = record(trader, lab, run, how)
        rec_s = time.time() - t
        row = dict(trader=trader, build_cold=round(cold, 2), build_warm=round(warm, 2), simulate=round(sim, 3),
                   run_cached=round(cached, 3), run_probe=round(probe, 2), run_exec=round(exe, 3),
                   exec_path=how2['path'], record=round(rec_s, 3), ret_2y=rec['ret_2y'], trades=len(tr),
                   rss_mib=round(rss_now(), 1), rss_peak_mib=round(rss_peak(), 1))
        rows.append(row)
        print(row, flush=True)
    write(args.out, dict(rows=rows, rss_peak_mib=round(rss_peak(), 1)))
    return 0


def cmd_baseline(args):
    traders = traders_of(args)
    lab = LabSession(start=args.start or SELECTION[0])
    rows = []
    for trader in traders:
        rec = lab.evaluate(trader, funnel='full', label='baseline')
        rows.append(rec)
        f = rec.get('funnel') or {}
        print(trader, f"2y {rec['ret_2y']:+.3f} 24 {rec['ret_2024']:+.3f} 25 {rec['ret_2025']:+.3f}",
              f"win {rec['win_rate']:.3f} payoff {rec['payoff_ratio']}",
              f"d0 {rec['entry_day_stops']} ({rec['entry_day_stop_rate']:.2f}) drag {rec['entry_day_stop_pnl_drag']:+.3f}",
              f"gross {rec['gross_median']:.2f}/{rec['gross_p90']:.2f}/{rec['gross_max']:.2f}",
              'funnel', {k: f.get(k) for k in ('ledger_n', 'in_pool', 'armed', 'ep_gap', 'reserved', 'offered',
                                               'bought')},
              'hard', rec['hard_lines_problems'], f"{rec['elapsed_sec']:.1f}s rss {rec['rss_mib']:.0f}", flush=True)
    write(args.out, dict(rows=rows, rss_peak_mib=round(rss_peak(), 1), period=[lab.start, lab.end]))
    return 0


def cmd_sweep(args):
    spec = json.loads(Path(args.spec).read_text(encoding='utf-8'))
    traders = board_traders() if spec.get('traders', 'all') == 'all' else list(spec['traders'])
    settings = [('baseline', {})] + [(c['name'], c.get('override', {})) for c in spec.get('candidates', [])]
    settings += [(f'ablate:{k}', {k: v}) for k, v in spec.get('ablate', {}).items()]
    funnel = 'full' if spec.get('funnel') == 'full' else ('fast' if spec.get('funnel') else None)
    lab = LabSession()
    out = Path(args.out) if args.out else None
    for trader in traders:
        base_hash = None
        for name, ov in settings:
            try:
                rec = lab.evaluate(trader, ov, funnel=funnel, recheck=bool(spec.get('recheck')), label=name)
            except (TypeError, ValueError, KeyError) as error:     # e.g. a misspelt rule_opts field
                st, base = lab.system(trader)
                rec = dict(trader=trader, label=name, override=canon(expand(ov)), error=f'{type(error).__name__}: {error}',
                           new_keys=new_keys(base, expand(ov)))
                print(trader, name, 'ERROR', rec['error'], rec['new_keys'], flush=True)
                if out is not None:
                    with out.open('a', encoding='utf-8') as f:
                        f.write(json.dumps(rec, ensure_ascii=False) + '\n')
                continue
            base_hash = rec['ledger_hash'] if name == 'baseline' else base_hash
            rec['same_as_baseline'] = rec['ledger_hash'] == base_hash
            print(trader, name, f"{rec['ret_2y']:+.3f}", rec['path'], f"{rec['elapsed_sec']:.2f}s",
                  'same' if rec['same_as_baseline'] and name != 'baseline' else '', rec['new_keys'] or '', flush=True)
            if out is not None:
                with out.open('a', encoding='utf-8') as f:
                    f.write(json.dumps(canon(rec), ensure_ascii=False) + '\n')
    return 0


def write(path, value):
    if path:
        Path(path).write_text(json.dumps(canon(value), ensure_ascii=False, indent=1) + '\n', encoding='utf-8')


def main(argv=None):
    p = argparse.ArgumentParser(prog='fast_lab')
    sub = p.add_subparsers(dest='cmd', required=True)
    for name in ('profile', 'verify', 'baseline'):
        q = sub.add_parser(name)
        q.add_argument('traders', nargs='*')
        q.add_argument('--traders', dest='traders_opt')
        q.add_argument('--all', action='store_true')
        q.add_argument('--out')
        if name == 'baseline':
            q.add_argument('--start', help='an earlier account start for a diagnostic window (>= 2023-02-01)')
    q = sub.add_parser('sweep')
    q.add_argument('--spec', required=True)
    q.add_argument('--out')
    args = p.parse_args(argv)
    if getattr(args, 'traders_opt', None):
        args.traders = (args.traders or []) + [args.traders_opt]
    return dict(profile=cmd_profile, verify=cmd_verify, baseline=cmd_baseline, sweep=cmd_sweep)[args.cmd](args)


if __name__ == '__main__':
    sys.exit(main())
