"""The registered trader systems: one definition per trader and version, used by everything that runs a trader
(the comparison, the trader-screens board, live running).  A system is a study module (its build), the configuration
carried out of the research, a version label and the freeze day (the last day of the data it was chosen on, so
later days are out of sample).  A better configuration out of the research is a new version here; the forward
record restarts at its freeze day.  docs/TRADER_PROTOCOL_CN.md.
"""
from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FREEZE = '2026-10-16'                 # the last day of trader-data-v1
START = '2024-01-02'                  # every account starts here (panels.WINDOW)


@dataclass
class System:
    id: str
    version: str                      # the research configuration it carries, e.g. 'R15 C4'
    status: str                       # 'frozen' (approved by the user) | 'research' (carried, not frozen) | 'baseline'
    loader: object = field(repr=False)  # () -> (study, configuration[, market_overrides])
    freeze: str = FREEZE
    registered: str = ''              # the day this version was registered (its commit): records after the freeze day
                                      # and before this day are a continued replay, not observations kept day by day
    markets: tuple = ('us', 'hk', 'cn')  # the markets the board runs it on
    wrap: bool = True                 # False: the study's own `short` key is its own short side, not a short round
    trader: str = ''                  # another registered version of this trader; comparison name selects both
    comparison: Path | None = None   # independent research record, preserving earlier versions' saved results
    instrument: str = 'stock'         # what the account trades: 'stock', 'option' (his own tool), 'stock_proxy'
    timing: dict | None = None        # contract.Timing fields once checked for this version; None = unknown
    era: str = ''                     # the trader's era this version replicates (TRADER_PROFILE.json eras), e.g. '2025-26'
    replicability_tier: str = ''      # contract/profile.TIERS: how far daily bars reach his rules; '' = not graded
    skip_provisional: bool = False    # True: not run on the provisional (pre-close) panel, e.g. it trades at the open

    @property
    def board_run(self):
        """Every registered system runs on the shared engine through runner.run: there is no other runner."""
        return None

    @property
    def style(self):
        return STYLE.get(self.id, '')

    @property
    def profile(self):
        """The trader's versioned profile (contract/profile.py), or None while he has none."""
        from .contract import profile
        trader = self.trader or self.id
        return profile.load(trader) if profile.path_for(trader).exists() else None

    def manifest(self, market, period, mode=None, tool='board'):
        """What a run of this registered version is computed on (contract/manifest.py): board and live rows carry
        it so a reader can tell the tool, instrument and data, and comparisons refuse mismatched pairs."""
        from studies import trader_data as TD
        from .contract import Manifest, Timing
        tag = TD.tag()
        if TD.resolve_mode(mode) == 'frozen':
            pin = json.loads((Path(__file__).with_name('DATA_PIN.json')).read_text(encoding='utf-8'))
            digest = pin.get(tag, {}).get(market, 'unknown')
        else:                                         # each live snapshot is its own data: hash what it holds
            digest = TD.dataset(market, 'live').digest()
        costs = registered_costs(self, market)
        timing = self.timing or REGISTERED_TIMING.get(self.id, {})
        if callable(timing):
            timing = timing(market)
        return Manifest(trader=self.trader or self.id, tool=f'{tool}:{self.version}', instrument=self.instrument,
                        pool={'id': f'{tag}/{market}', 'kind': 'frozen_universe'},
                        data={'tag': tag, 'digest': digest}, period=tuple(period),
                        timing=Timing(**timing), costs=costs, code=self.version)

    @property
    def label(self):
        return {'frozen': f'{self.version}（已冻结）', 'baseline': f'{self.version}（B 级，基线）',
                'research': f'{self.version}（研究版）'}.get(self.status, self.version)

    def load(self):
        """(study, configuration); the study is wrapped by shorts.LongShort, which adds the short side when the
        configuration has a 'short' dict and otherwise calls the study's own build unchanged."""
        import sys
        trader_id = (self.trader or self.id).split('@')[0]
        cur_key = _trader_closure_key(ROOT, trader_id) if trader_id else None
        if hasattr(self, '_loaded') and trader_id:
            stale = not _trader_modules_verified(trader_id)
            prev_key = getattr(self, '_loaded_key', None)
            if prev_key != cur_key or (cur_key is not None and f'studies.{trader_id}' not in sys.modules):
                stale = True
            if stale:
                delattr(self, '_loaded')
        if not hasattr(self, '_loaded'):
            from .shorts import wrap
            st, cfg, *market_overrides = self.loader()
            overrides, = market_overrides or ({},)
            if not isinstance(overrides, dict) or any(
                market not in ('hk', 'cn') or not isinstance(options, dict) for market, options in overrides.items()
            ):
                raise ValueError('market_overrides must map hk or cn to configuration fields')
            self._loaded = (wrap(st) if self.wrap else st), cfg
            self._market_overrides = overrides
            self._loaded_key = _trader_closure_key(ROOT, trader_id) if trader_id else None
        return self._loaded

    @property
    def study(self):
        return self.load()[0]

    @property
    def config(self):
        return self.load()[1]

    def config_for(self, market):
        config = self.config
        overrides = self._market_overrides.get(market)
        return merge_config(config, overrides) if overrides else config

    @property
    def name(self):
        return self.study.name

    @property
    def strategy(self):
        return dict(zip(('选股与形态', '入场与止损', '离场', '仓位与市况'), STRATEGY[self.id][1:]))


CLOSE = dict(signal_inputs='close', rank_inputs='prior_close', fill='close', proxy='preclose')
RESTING = dict(signal_inputs='prior_close', rank_inputs='prior_close', fill='intraday')
OPEN = dict(RESTING, fill='open')
EP_OPEN = dict(signal_inputs='open', rank_inputs='prior_close', fill='open')   # a gap decided and bought at the open
# v5.2: a gap read at the open, bought through a resting buy-stop above the open (the opening-range buffer): filled
# intraday, after the open
EP_ORH = dict(signal_inputs='open', rank_inputs='prior_close', fill='intraday')


def with_short(*short_paths):
    return lambda market: dict(paths=(CLOSE, *short_paths)) if market == 'us' else CLOSE


REGISTERED_TIMING = {
    'martin_luk': dict(paths=(RESTING, OPEN)),        # buy-stops over the prior high: at the open print or later
    'martin_luk_r74': with_short(RESTING),
    # C1C puts the same-day EP (including its completed volume) ahead of other close signals.
    'christian_flanders': dict(paths=(RESTING, EP_ORH)),
    'christian_flanders_r15': lambda market: dict(paths=(dict(CLOSE, rank_inputs='close'), RESTING))
    if market == 'us' else dict(CLOSE, rank_inputs='close'),
    'clement_ang': dict(paths=(RESTING, EP_ORH, OPEN)),
    'clement_ang_r15': with_short(RESTING),
    'qullamaggie': dict(paths=(RESTING, EP_ORH, OPEN)),
    'qullamaggie_r11': with_short(OPEN, RESTING),
    'oliver_kell': dict(paths=(RESTING, OPEN)),
    'oliver_kell_r6': with_short(RESTING),
    'mark_minervini': RESTING,
    'mark_minervini_r0b': CLOSE,
    'marios_stamatoudis': dict(paths=(RESTING, EP_ORH, OPEN)),
    'marios_stamatoudis_r1': CLOSE,
    'dan_zanger': CLOSE,                                # v5: the breakout's volume under the pre-close proxy, RS of t-1
    'dan_zanger_r13': dict(CLOSE, rank_inputs='close'),  # ranked by the day's final relative volume: not causal
    'evan_medeiros': dict(paths=(OPEN, RESTING)),
    # ERR6 let a limit reached later in the day compete with one filled at the open: the touched ones' ranking reads
    # what is known at the touch, so the declared phases hold, but its open batch is not settled first (v5 fixes it)
    'evan_medeiros_err6': dict(paths=(OPEN, RESTING)),
}


def stock_costs(buy, sell, margin, borrow, gross=None):
    rates = f'buy={buy:g};sell={sell:g};margin_ann={margin:g};borrow_ann={borrow:g}'
    return rates if gross is None else f'{rates};gross={gross:g}'


def merge_config(base, change):
    """Merge nested configuration objects. Lists and scalar values replace the entire field."""
    out = deepcopy(base)
    for key, value in change.items():
        out[key] = (merge_config(base[key], value) if isinstance(value, dict) and isinstance(base.get(key), dict)
                    else deepcopy(value))
    return out


def effective_config(system, market):
    """Read the registered market configuration, including systems supplied as runner fixtures."""
    config_for = getattr(system, 'config_for', None)
    return config_for(market) if config_for else system.config


def registered_costs(system, market):
    trader = system.trader or system.id
    from .study import COSTS
    if market not in COSTS:
        return 'unknown'
    buy, sell = COSTS[market]
    config = effective_config(system, market)
    short = config.get('short')
    borrow = (short or {}).get('borrow', .03) if market == 'us' and short else 0.
    if trader == 'evan_medeiros':
        borrow = .03
    options = config.get('rule_opts', {})
    return stock_costs(options.get('buy_cost', buy), options.get('sell_cost', sell),
                       options.get('margin_rate', .07), options.get('borrow_rate', borrow))



def _short(st, short):
    """The short side carried by a short round (studies/<id>/reports/s*.json, key) or None."""
    if not short:
        return None
    report, key = short
    return json.loads((st.reports / report).read_text(encoding='utf-8'))['configs'][key]


def _martin(short=None):
    def load():
        from .martin import Martin
        m = Martin()
        m.unified = True
        cfg = json.loads((ROOT / 'studies/martin_luk/reports/final_system_r74.json').read_text(encoding='utf-8'))['config']
        sc = _short(m, short)
        return m, dict(cfg, short=sc) if sc else cfg
    return load


def _study(module, report, short=None, common=None, fix=None):
    """The study's carried long configuration from a round report, plus (short = (report, key)) the short side of a
    short round (docs/TRADER_PROTOCOL_CN.md section 5), (common) the shared-mechanism switches of
    trader_replication/common.py carried for this trader (reports/COMMON_RESULTS_CN.md) and (fix) account-rule
    corrections that make the configuration do what its rule card says (version suffix RV1)."""
    def load():
        import importlib
        st = importlib.import_module(f'studies.{module}.replicate').STUDY
        cfg, sc = st.config(report), _short(st, short)
        if common:
            cfg = dict(cfg, common=common)
        if fix:
            cfg = dict(cfg, rule_opts={**cfg.get('rule_opts', {}), **fix})
        return st, dict(cfg, short=sc) if sc else cfg
    return load


def _carried(module, report, key, fix=None):
    """A whole configuration carried out of a later round (studies/<id>/reports/<report>, key), short side included;
    fix: rule_opts overrides of a later round (as _study)."""
    def load():
        import importlib
        st = importlib.import_module(f'studies.{module}.replicate').STUDY
        cfg = json.loads((st.reports / report).read_text(encoding='utf-8'))['configs'][key]
        if fix:
            cfg = dict(cfg, rule_opts={**cfg.get('rule_opts', {}), **fix})
        return st, cfg
    return load


def all_(versions=False):
    """Carried stock systems; versions=True also exposes legacy stock baselines for side-by-side comparison."""
    result = [
            # P3A selection across US, HK and CN: close confirmation with prior-close RS and a 30% position cap.
            System('dan_zanger', 'v5 CVB-P + RS P3A', 'research', _twin('dan_zanger'),
                   freeze='2025-12-31', registered='2026-11-24', markets=('us', 'hk'),
                   timing=CLOSE, replicability_tier='B-rule', era='1998-2010')]
    if versions:
        # 2026-10-30: put on the board by the user as a research version (no dated trades of his inside the data;
        # passes success rules 1, 3, 5, 7 of seven, not 2 (61 a year vs his "at least 200" in 23 months) or 6
        # (2026 already used)), studies/dan_zanger/notes/PROGRESS.md
        result.append(System('dan_zanger_r13', 'R13 NOCAP_SLEEP10', 'research',
                             _carried('dan_zanger', 'r13.json', 'NOCAP_SLEEP10'), registered='2026-10-30',
                             trader='dan_zanger'))
        # 2026-11-21 Batch A2: the earlier board versions of three more v5 twins (primary_us), kept under their own
        # ids.  Two were long-short versions the user froze 2026-10-19 (gate v2,
        # studies/<id>/notes/SHORTS_CONCLUSION_CN.md); the v5 twins are research versions, not approved to replace them
        result += [
            # RV1 (2026-10-25 review R04): the extension trim is taken once a position, as the rule card says ("sell a
            # third, trail the rest"); before, every close the extension held sold another third.  ADR (review M02,
            # user approved 2026-10-25): his "2 ADR" partial and breakeven in ADRs of the session before entry, not R
            # (chosen on the same window, no independent validation: trader_screens/reports/
            # STRATEGY_REVIEW_20261025_FIXES_CN.md)
            System('clement_ang_r15', 'R15 AA3 + C4A + S5 + RV1 + ADR', 'research',
                   _study('clement_ang', 'r15.json', ('s5.json', 'C5A'), {'ep_slots': 1},
                          {'trim_signal_max': 1, 'unit_adr': 'adr'}), registered='2026-10-25', trader='clement_ang'),
            # 2026-10-21: + his risk per trade, half size after losses and in a weak market, kept because his
            # published win rate came closer (user approved; trader_replication/notes/SHARED_ROUNDS_CN.md, P1)
            # RB1 (2026-10-25, user approved; qullamaggie/notes/PREREG_RB1.md): on the fixed engine the third-day half
            # sale keeps the initial stop (no breakeven move), B2; same window, not a new validation
            System('oliver_kell_r6', 'R6 A5 + S5 + RV1', 'research',
                   _study('oliver_kell', 'r6.json', ('s5.json', 'K5B'), fix={'trim_signal_max': 1}),
                   registered='2026-10-25', trader='oliver_kell'),
            # 2026-10-20: put on the board by the user as a research version (B ledger; the 2026 validation segment
            # did not beat same-pool random entry), studies/marios_stamatoudis/reports/FINAL_CN.md
            System('marios_stamatoudis_r1', 'R1 L4 + C4B + S1 P4', 'research',
                   _study('marios_stamatoudis', 'r1.json', ('s1.json', 'P4'), {'ep_slots': 2}),
                   registered='2026-10-20', trader='marios_stamatoudis')]
        # 2026-11-21: the 2026-10-19 frozen board version, kept for its research tools and historical comparisons;
        # the board's martin_luk is the v5 twin (primary_us)
        result.append(System('martin_luk_r74', 'R74 + S7', 'research', _martin(('s7.json', 'S7C')),
                             registered='2026-10-19', trader='martin_luk'))
        # 2026-11-21: the earlier board versions of the v5 twins (primary_us), kept for their research tools and
        # historical comparisons under their own ids
        # 2026-10-20 frozen board version (+ the common-gap version validated on 2026, user approved,
        # reports/COMMON_RESULTS_CN.md)
        result.append(System('christian_flanders_r15', 'R15 C4 + C1C + S4', 'research',
                             _study('christian_flanders', 'r15.json', ('s4.json', 'F4A'), {'rank': 'ep_own'}),
                             registered='2026-10-20', trader='christian_flanders'))
        # 2026-10-25 frozen board version (P1B 2026-10-21; RB1 2026-10-25, qullamaggie/notes/PREREG_RB1.md)
        result.append(System('qullamaggie_r11', 'R11 N3 + S7 + P1B + RB1', 'research',
                             _carried('qullamaggie', 'p1.json', 'P1B', {'breakeven_r': 0.0}), registered='2026-10-25',
                             trader='qullamaggie'))
        result.append(System('mark_minervini_r0b', 'R0b', 'baseline', _study('mark_minervini', 'r0b.json'),
                             registered='2026-10-19', trader='mark_minervini'))
    return result


def _make_trader_source_finder(base_root, trader, *, reuse_map=None):
    """Build an authoritative source-only MetaPathFinder for `studies.<trader>` (never reads .pyc or sourceless .pyc)."""
    import hashlib
    import importlib.abc
    import importlib.machinery
    from . import preference as P

    pkg_name = f'studies.{trader}'
    pkg_dir = base_root / 'studies' / trader
    reuse_map = reuse_map or {}

    class _SourceOnlyLoader(importlib.abc.Loader):
        def __init__(self, path, raw_bytes, *, is_pkg=False, reuse=None):
            self.path = path
            self.raw_bytes = raw_bytes
            self.is_pkg = is_pkg
            self.reuse = reuse

        def create_module(self, spec):
            if self.reuse is not None:
                for k in list(self.reuse.__dict__):
                    if k not in ('__name__', '__package__', '__spec__', '__loader__', '__path__'):
                        self.reuse.__dict__.pop(k, None)
                return self.reuse
            return None

        def exec_module(self, mod):
            if self.path is not None:
                mod.__file__ = str(self.path)
            mod._source_sha256 = hashlib.sha256(self.raw_bytes).hexdigest() if self.raw_bytes is not None else None
            if self.raw_bytes is not None:
                exec(compile(self.raw_bytes, str(self.path), 'exec'), mod.__dict__)

    class _SourceOnlyFinder(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path, target=None):
            if fullname == pkg_name:
                init_p = P.safe_subpath(base_root, 'studies', trader, '__init__.py')
                raw = init_p.read_bytes() if init_p.is_file() else None
                loader = _SourceOnlyLoader(init_p if raw is not None else None, raw, is_pkg=True)
                spec = importlib.machinery.ModuleSpec(
                    fullname, loader,
                    origin=str(init_p) if raw is not None else None,
                    is_package=True,
                )
                spec.submodule_search_locations = [str(pkg_dir.resolve())]
                return spec
            if not fullname.startswith(pkg_name + '.'):
                return None
            parts = fullname[len(pkg_name) + 1:].split('.')
            if len(parts) == 1:
                sub_dir = pkg_dir / parts[0]
                sub_py_raw = pkg_dir / f'{parts[0]}.py'
                if (sub_dir.is_symlink() or sub_dir.is_dir()) and not (sub_py_raw.is_symlink() or sub_py_raw.exists()):
                    sub_init = P.safe_subpath(base_root, 'studies', trader, parts[0], '__init__.py')
                    raw = sub_init.read_bytes() if sub_init.is_file() else None
                    loader = _SourceOnlyLoader(sub_init if raw is not None else None, raw, is_pkg=True)
                    spec = importlib.machinery.ModuleSpec(
                        fullname, loader, origin=str(sub_init) if raw is not None else None, is_package=True,
                    )
                    spec.submodule_search_locations = [str(sub_dir.resolve())]
                    return spec
                try:
                    sub_path = P.safe_study_module(base_root, trader, parts[0])
                except FileNotFoundError as exc:
                    raise ModuleNotFoundError(f'no verified .py source for {fullname}', name=fullname) from exc
                loader = _SourceOnlyLoader(sub_path, sub_path.read_bytes(), reuse=reuse_map.get(fullname))
                return importlib.machinery.ModuleSpec(fullname, loader, origin=str(sub_path), is_package=False)
            pkg_init = P.safe_subpath(base_root, 'studies', trader, *parts, '__init__.py')
            sub_dir = pkg_dir.joinpath(*parts)
            sub_py = P.safe_subpath(base_root, 'studies', trader, *parts[:-1], f'{parts[-1]}.py')
            if (sub_dir.is_symlink() or sub_dir.is_dir()) and (sub_py.is_symlink() or sub_py.exists()):
                raise ValueError(f'study module {fullname!r} is shadowed by package {sub_dir}')
            if pkg_init.is_file():
                loader = _SourceOnlyLoader(pkg_init, pkg_init.read_bytes(), is_pkg=True)
                spec = importlib.machinery.ModuleSpec(fullname, loader, origin=str(pkg_init), is_package=True)
                spec.submodule_search_locations = [str(pkg_init.parent)]
                return spec
            if sub_py.is_file():
                loader = _SourceOnlyLoader(sub_py, sub_py.read_bytes(), reuse=reuse_map.get(fullname))
                return importlib.machinery.ModuleSpec(fullname, loader, origin=str(sub_py), is_package=False)
            if sub_dir.is_dir() and not sub_dir.is_symlink():
                P.safe_subpath(base_root, 'studies', trader, *parts)
                loader = _SourceOnlyLoader(None, None, is_pkg=True)
                spec = importlib.machinery.ModuleSpec(fullname, loader, is_package=True)
                spec.submodule_search_locations = [str(sub_dir.resolve())]
                return spec
            # Authoritative for studies.<trader>.*: NEVER fall back to Python's default .pyc-capable PathFinder!
            raise ModuleNotFoundError(f'no verified .py source for {fullname}', name=fullname)

    return _SourceOnlyFinder()


def _trader_closure_key(base_root, trader, module='replicate'):
    """Hash of the trader's static import closure under `base_root`, or None if no study file exists there."""
    import hashlib
    from . import preference as P

    rep = Path(base_root) / 'studies' / trader / f'{module}.py'
    shadow = Path(base_root) / 'studies' / trader / module
    if not (rep.exists() or rep.is_symlink() or shadow.exists() or shadow.is_symlink()):
        return None
    expected = P.safe_study_module(base_root, trader, module)
    closure = P.trader_module_closure(base_root, trader, (module,))
    return (
        expected.resolve(),
        tuple((p.resolve(), hashlib.sha256(p.read_bytes()).hexdigest()) for p in closure),
    )


def _is_module_verified(mod):
    """True iff `mod` was loaded by _SourceOnlyLoader and its backing .py file still matches _source_sha256."""
    import hashlib

    if not hasattr(mod, '_source_sha256'):
        return False
    mfile = getattr(mod, '__file__', None)
    if mfile:
        p = Path(mfile)
        if p.is_symlink() or not p.is_file():
            return False
        if hashlib.sha256(p.read_bytes()).hexdigest() != mod._source_sha256:
            return False
    return True


def _trader_modules_verified(trader, *, root=None):
    """True iff every loaded studies.<trader>.* module was loaded by _SourceOnlyLoader and its closure matches disk."""
    import sys

    base_root = ROOT if root is None else Path(root)
    pkg_name = f'studies.{trader}'
    for name, mod in list(sys.modules.items()):
        if name != pkg_name and not name.startswith(pkg_name + '.'):
            continue
        if not _is_module_verified(mod):
            return False
        lk = getattr(mod, '_load_key', None)
        if lk is not None:
            sub = name[len(pkg_name) + 1:]
            if '.' not in sub:
                if _trader_closure_key(base_root, trader, sub) != lk:
                    return False
    return True


def _evict_trader_modules(trader):
    """Remove `studies.<trader>` and all its submodules (and stale parent attribute) from sys.modules."""
    import sys

    pkg_name = f'studies.{trader}'
    for k in list(sys.modules):
        if k == pkg_name or k.startswith(pkg_name + '.'):
            sys.modules.pop(k, None)
    studies_pkg = sys.modules.get('studies')
    if studies_pkg is not None and hasattr(studies_pkg, trader):
        delattr(studies_pkg, trader)


def source_only_trader(trader, *, root=None, reuse_map=None):
    """Context manager keeping source-only .py loading active for `studies.<trader>.*` (including lazy runtime imports)."""
    from contextlib import contextmanager
    import sys

    @contextmanager
    def _ctx():
        if not trader:
            yield
            return
        base_root = ROOT if root is None else Path(root)
        if not _trader_modules_verified(trader, root=base_root):
            _evict_trader_modules(trader)
        finder = _make_trader_source_finder(base_root, trader, reuse_map=reuse_map)
        sys.meta_path.insert(0, finder)
        try:
            yield
        finally:
            if finder in sys.meta_path:
                sys.meta_path.remove(finder)

    return _ctx()


def load_study(trader, module='replicate', *, root=None):
    """Load studies.<trader>.<module>.STUDY directly from verified .py source bytes via a source-only finder.

    Hashes the entire static import closure inside `studies.<trader>` so editing replicate.py, __init__.py, or any
    helper module (e.g. signals.py) forces a clean source-only reload, and never reads .pyc caches.
    """
    import importlib
    import sys
    from . import preference as P

    base_root = ROOT if root is None else Path(root)
    expected = P.safe_study_module(base_root, trader, module)
    load_key = _trader_closure_key(base_root, trader, module)
    pkg_name = f'studies.{trader}'
    full_name = f'{pkg_name}.{module}'

    existing = sys.modules.get(full_name)
    if existing is not None and getattr(existing, '_load_key', None) == load_key:
        if pkg_name in sys.modules and _trader_modules_verified(trader, root=base_root):
            return existing.STUDY

    reuse_map = {}
    if existing is not None:
        ex_file = getattr(existing, '__file__', None)
        if ex_file and Path(ex_file).resolve() == expected.resolve():
            reuse_map[full_name] = existing

    _evict_trader_modules(trader)

    with source_only_trader(trader, root=base_root, reuse_map=reuse_map):
        mod = importlib.import_module(full_name)

    mod_file = getattr(mod, '__file__', None)
    if not mod_file or Path(mod_file).resolve() != expected.resolve():
        raise ValueError(f'{full_name} resolved to {mod_file!r}, expected {expected}')
    mod._load_key = load_key
    study_obj = mod.STUDY
    try:
        study_obj._entry_origin = (trader, module, base_root.resolve())
        study_obj._study_load_key = load_key
    except Exception:
        pass
    return study_obj


def _unwrap_study(st):
    """Unwrap any `shorts.LongShort` wrapper(s) to the underlying Study instance."""
    from . import shorts
    cur = st
    while isinstance(cur, shorts.LongShort):
        cur = cur.base
    return cur


def study_origin(st):
    """Return (trader, module, root_path) recorded on `st` by load_study(), or (None, None, None)."""
    if st is None:
        return None, None, None
    inner = _unwrap_study(st)
    origin = getattr(inner, '_entry_origin', None)
    if origin is not None and len(origin) >= 3:
        return origin[0], origin[1], origin[2]
    return None, None, None


def study_origin_root(st):
    """Return the explicit checkout root recorded on `st` by load_study(), or None to use default ROOT."""
    return study_origin(st)[2]


def study_load_key(st):
    """Return the immutable closure _study_load_key stamped directly on `st` at load time, or None."""
    if st is None:
        return None
    inner = _unwrap_study(st)
    return getattr(inner, '_study_load_key', None)


def ensure_fresh_study(st):
    """Return `st` if its trader module closure still matches disk; otherwise reload strictly from verified source."""
    import sys
    from . import shorts

    wrapped = isinstance(st, shorts.LongShort)
    inner = _unwrap_study(st)
    origin = getattr(inner, '_entry_origin', None)
    if origin is not None:
        trader_id, sub = origin[0], origin[1]
        origin_root = origin[2] if len(origin) >= 3 else ROOT
    else:
        mod_name = getattr(type(inner), '__module__', '')
        parts = mod_name.split('.')
        if len(parts) < 3 or parts[0] != 'studies' or parts[1] in ('trader_replication', 'trader_screens', 'trader_data'):
            return st
        trader_id = parts[1]
        sub = parts[2] if parts[2] in ('replicate', 'legacy') else 'replicate'
        origin_root = ROOT
    entry_mod_name = f'studies.{trader_id}.{sub}'
    cur_key = _trader_closure_key(origin_root, trader_id, sub)
    mod = sys.modules.get(entry_mod_name)
    if (
        mod is not None
        and cur_key is not None
        and getattr(mod, '_load_key', None) == cur_key
        and getattr(mod, 'STUDY', None) is inner
        and _trader_modules_verified(trader_id, root=origin_root)
    ):
        return st
    fresh = load_study(trader_id, sub, root=origin_root)
    return shorts.wrap(fresh) if wrapped else fresh


def _twin(module, era=None, study='replicate'):
    """A v5 twin: the study and the frozen configuration of studies/<module>/reports/v5_chosen.json (twin_kit.py,
    twin_review.py), or the configuration that spec carries for another era of the trader."""
    def load():
        from . import preference as P
        st = load_study(module, study)
        spec_path = P.resolve_pref_path(st.reports, 'v5_chosen.json')
        spec = json.loads(spec_path.read_text(encoding='utf-8'))
        if era:
            return st, spec['eras'][era]
        return st, spec['chosen_config'], spec.get('market_overrides', {})
    return load


def primary_us():
    """Martin Luk P2 K4 retains the M3.5 index tier and unimodal model. See V5_PERF_BOOST_P2_CN.md."""
    return [System('martin_luk', 'v5 MW-b+SKWC P2 K4 (L2.8)', 'research', _twin('martin_luk'),
                   freeze='2025-12-31', registered='2026-11-24', markets=('us',), wrap=False,
                   timing=dict(paths=(RESTING, OPEN)), era='2025-26', replicability_tier='A'),
            # P3A selection: a wider resting book, larger pilots and two close adds retain prior-close ranking.
            System('mark_minervini', 'v5 VCP-C P3A', 'research', _twin('mark_minervini'),
                   freeze='2025-12-31', registered='2026-11-24',
                   markets=('us', 'hk'), timing=RESTING, replicability_tier='A'),
            # S4 shorts: a sell limit at the prior close's 200-day line (RESTING); EPs read at the open and bought
            # through a buy-stop above it (EP_ORH)
            System('christian_flanders', 'v5 VPE-C + S4 P3B-2b', 'research', _twin('christian_flanders'),
                   freeze='2025-12-31', registered='2026-11-24', markets=('us',), timing=dict(paths=(RESTING, EP_ORH)), era='2025-26',
                   replicability_tier='A'),
            # S7 shorts: a limit at the prior day's typical price (RESTING; at the open when the day opens at or
            # above it: OPEN) or the open after a red day (OPEN)
            System('qullamaggie', 'v5 EPB-C P3A', 'research', _twin('qullamaggie'),
                   freeze='2025-12-31', registered='2026-11-24',
                   markets=('us',), timing=dict(paths=(RESTING, EP_ORH, OPEN)), era='2023-26',
                   replicability_tier='A'),
            # 2026-11-21 Batch A2 (research, studies/<id>/reports/V5_TWIN_CN.md).  Their shorts carry open_first: a
            # limit the day opens through, or a parabolic short, sells at the open (OPEN); the rest are RESTING
            System('oliver_kell', 'v5 CYC-C + S5 (L1.5)', 'research', _twin('oliver_kell'), registered='2026-11-21',
                   markets=('us',), timing=dict(paths=(RESTING, OPEN)), era='2023-26', replicability_tier='A'),
            System('clement_ang', 'v5 FPE-C P3A', 'research', _twin('clement_ang'),
                   freeze='2025-12-31', registered='2026-11-24',
                   markets=('us',), timing=dict(paths=(RESTING, EP_ORH, OPEN)), era='2025-26',
                   replicability_tier='A'),
            System('marios_stamatoudis', 'v5 FEP-C P3A', 'research', _twin('marios_stamatoudis'),
                   freeze='2025-12-31', registered='2026-11-24', markets=('us', 'hk'), timing=dict(paths=(RESTING, EP_ORH, OPEN)),
                   era='2023-26', replicability_tier='A')]


def new_styles(versions=False):
    """US-only stock-style research versions (2026-11-22 unified stock-only pivot: option systems and stock proxies
    such as Holguin and Emanuela Elias are archived off the board registry)."""
    result = [System('evan_medeiros', 'v5 MR-C P3B-2a', 'research', _twin('evan_medeiros'),
                     freeze='2025-12-31', registered='2026-11-24',
                     markets=('us',), wrap=False, timing=dict(paths=(OPEN, RESTING)), era='2021-26',
                     replicability_tier='B-rule')]
    if versions:
        result += [System('evan_medeiros_err6', 'ERR6 XS5TO50L1', 'research',
                          _carried('evan_medeiros', 'err6.json', 'XS5TO50L1'), registered='2026-10-27',
                          markets=('us',), wrap=False, trader='evan_medeiros')]
    return result


def board(market=None, versions=False):
    """The board's carried systems; explicit version selection additionally exposes independent research versions."""
    return [x for x in primary_us() + all_(versions) + new_styles(versions)
            if market is None or market in getattr(x, 'markets', ('us', 'hk', 'cn'))]


def get(id_):
    """A registered version by id, or 'id@era' (e.g. 'martin_luk@2025-26'): the version of that id replicating the
    era, as registered (System.era) or listed in the trader's profile eras when the version names none; else the
    trader's own version registered for that era ('emanuela_elias@2025_swing_key_level')."""
    base, _, era = id_.partition('@')
    known = board(versions=True)
    for x in known:
        if x.id != base:
            continue
        if not era or x.era == era:
            return x
        if not x.era:
            p = x.profile
            if p and era in {e.get('id') for e in p.get('eras', [])}:
                return x
    if era:
        for x in known:
            if x.trader == base and x.era == era:
                return x
    raise KeyError(f'no registered system {id_!r}')


STYLE = {'martin_luk': '动量波段', 'martin_luk_r74': '动量波段',
         'christian_flanders': '动量波段', 'christian_flanders_r15': '动量波段', 'clement_ang': '动量波段', 'qullamaggie': '动量波段', 'qullamaggie_r11': '动量波段',
         'oliver_kell': '动量波段', 'marios_stamatoudis': '动量波段', 'dan_zanger': '动量波段',
         'oliver_kell_r6': '动量波段', 'clement_ang_r15': '动量波段', 'marios_stamatoudis_r1': '动量波段',
         'mark_minervini': '成长股趋势', 'mark_minervini_r0b': '成长股趋势',
         'dan_zanger_r13': '动量波段', 'evan_medeiros': '均值回归', 'evan_medeiros_err6': '均值回归',
         'sean_ryan': '动量波段', 'emanuela_elias': '趋势回踩'}


STRATEGY = {        # (source label, 选股与形态, 入场与止损, 离场, 仓位与市况); hand-written from each configuration
    'martin_luk': ('v5 MW-b+SKWC P2 K4 (L2.8)（研究版）',
                   '流动池（前 20 日日均成交额 ≥ 3000 万、之前 20 日 ≥ 6500 万美元，ADR 4%–12%，量能放大且个股或题材阶段不弱，'
                   '或 60 / 126 日涨幅居前 55%）里，选距 9 EMA −0.8 至 +1.0 ADR、近 5 天有内包、回踩或缩量形态的票。'
                   '按 2024–25 截断面板拟合的偏好区间分（ADR、成交额、离 9 / 50 EMA、1 / 3 月涨幅，五档单峰）排序，'
                   '同分看前一日 RS；'
                   '个股与题材阶段只用日 K 面板计算',
                   '前一晚按分数从高到低给挂单预留资金（不够就停），次日挂在前一天高点的买入止损单：开盘已到前高按开盘价，'
                   '盘中触到按前高。初始止损放在前日低点下方 0.25 个 ADR。买入当天触及即止损。每笔风险 0.5%，首仓 ≤ 15%。',
                   '止损保持计划位，收盘 ≥ 1R 且站上 9 EMA 后才上移到买入日低点；收盘跌破 9 EMA 次日开盘卖，浮盈到过 2R 后改为'
                   '21 EMA；5 天没证实且不赚钱就卖；≥ 3R 放量冲顶或远离 9 EMA 各减 15%',
                   'MW-b 动态仓位：新开仓总仓位 ≤ 1.0x、7 只、每天 3 笔；有已证实赢家且最近 10 笔正常时 ≤ 1.8x、8 只、4 笔；'
                   '最近 10 笔转差时 ≤ 1.0x、5 只；赢家次日开盘加到单只 30%，总仓位 ≤ 2.8x。美股看 QQQ 与 IWM，'
                   '一条在 50 EMA 下方时上限 1.8x，两条都在下方时 1.0x、每天 ≤ 2 笔；'
                   '账户高位回撤时改用 9 EMA、暂停加码。只做美股多头'),
    'martin_luk_r74': ('R74 + S7（研究版，原冻结看板版）',
                   '流动池里 1 / 3 / 6 月涨幅前 10%（近 5 天出现过）进观察名单；突破、内包、周线突破、基底路径，加 EP 跳空（≥ max(5%, 1 ADR)、2 倍量、收在开盘上方）',
                   '收盘买，当日低点止损，宽度 1% ~ min(5%, 0.5 ADR)，宽了就上移到上限',
                   '+10R 卖 30%，余下收盘跌破 21 日 EMA',
                   '每笔风险 0.5%（近 5 笔赚钱时 0.8%），指数回踩 9 / 21 EMA 时 ×1.6；+10R、+20R 加码；单只 ≤ 50%，总敞口 ≤ 280%；池等权指数在 50 EMA 上方才开新多，每天 ≤ 4 笔。'
                   '空头 S7：前领涨股（成交额 ≥ 1 亿）前一日收在下行 21 EMA 下方，次日反抽到它限价卖空，止损 min(5%, 半个 ADR)；指数 < 50 EMA 才开、每天 1 笔；第 1 天盈利回补一半、余下站上 9 EMA 回补，最多 5 天'),
    'christian_flanders': ('v5 VPE-C + S4 P3B-2b（研究版，只美股，2025-26 代际）',
                           '池子：前 20 日成交额 ≥ 2000 万、ADR ≥ 2%、前一日收在 50 日线上方，2024–25 拟合的偏好区间分 ≥ 0（成交额、ADR、RS、'
                           '离 52 周低点、离 52 周高、10 日振幅、离 50 日线七项）；形态都按前一日收盘判断：VCP 收缩、power play、离 52 周高 10% 内的'
                           '窄幅枢轴、10 / 20 EMA 回踩；EP：开盘跳空 ≥ 10%、离 52 周低点 ≥ 50%（可来自 ≥ 2 美元、500 万成交额的小盘），不看当天成交量',
                           '每晚按偏好分（同分按 RS）取前 10 只挂买入止损单在枢轴：当日最高 ≥ 枢轴按枢轴成交，开盘已 ≥ 枢轴按开盘价；止损在前一日低点，'
                           '夹在成交价下方 1%–6%；EP 在开盘价上方 0.2 ADR 挂买入止损盘中成交（当日最高 ≥ 该价才成交），止损在成交价下方 6%；当天最低触及止损就当天止损',
                           '收盘高于 200 日线 120% 时卖原始仓位 80%（每笔一次），余下收盘跌破 21 EMA 离场',
                           '每笔风险 0.5%（最近 4 笔合计亏时 0.25%、赚时 1%），单只 ≤ 30%；突破每天 ≤ 2 笔、EP 另计 ≤ 1 笔，最多 12 只；'
                           '赢家再出现买点且在成本上方时收盘加半个首仓。隔夜挂单可按 1.5 倍超配预留。'
                           '已有多仓曾收盘达到 1R 后，按一半计入 1.2 倍试仓敞口，名义总敞口上限为 2.2 倍。'
                           '每月按新开交易最多亏 5%，亏损月后依次 3%、2%、1%、0.5%。多空合计每天最多 4 笔。'
                           '美股 QQQ、IWM 的前一日市况档须 ≤ 1。开仓与加码核对费用后敞口。'
                           '空头 S4（原样）：前一日收在下行 200 日线下方、60 天内压回过反抽，在 200 日线挂限价卖空，止损 min(5%, 半个 ADR)；'
                           '指数 < 50 EMA 才开、每天 1 笔；第 1 天盈利全部回补，最多 3 天。研究版：未经用户批准替代 R15 冻结版'),
    'christian_flanders_r15': ('R15 C4 + C1C + S4（研究版，原冻结看板版）',
                           '10 天底部后的 52 周新高突破（20 日成交额 ≥ 2000 万、ADR ≥ 3%、50 日线上方：看板筛选里写死的门槛，配置的 ADR 2% 对它不生效；按相对强度排序）；EP（跳空 ≥ 10%、3 倍量、离 52 周低点 ≥ 50%，可来自 ≥ 2 美元、500 万成交额的小盘）',
                           '收盘买，当日低点止损，宽度 1% ~ 6%',
                           '第 3 天卖一半，余下收盘跌破 10 日线',
                           '每笔风险 0.5%，单只 ≤ 30%，总敞口 ≤ 100%，最多 8 只，每天 ≤ 2 笔，当天 EP 先买（C1C）；无市况过滤。'
                           '空头 S4：前一日收在下行 200 日线下方、该线 60 天内压回过反抽，次日反抽到它限价卖空，止损 min(5%, 半个 ADR)；指数 < 50 EMA 才开、每天 1 笔；第 1 天盈利全部回补，最多 3 天'),
    'clement_ang': ('v5 FPE-C P3A（研究版，只美股）',
                    '精选池：前一日 20 日成交额 ≥ 3000 万、价格 ≥ 5、ADR ≥ 4%、50 / 200 日线上方、离 52 周高 25% 内、高出 50 日线不到 4 ATR，'
                    '2024–25 拟合的偏好区间分 ≥ 0（成交额、ADR、RS、RS phase、离 52 周高、离 50 日线、5 日振幅 / ADR）；形态按前一日收盘判断：'
                    '5 日窄幅的 low cheat、10 / 20 EMA 回踩；EP：开盘跳空 ≥ 8%（只要前一日成交额 ≥ 3000 万、价格 ≥ 5），不看当天成交量',
                    '每晚按偏好分（同分按 RS）取前 20 只挂买入止损单在前一日高点：当日最高 ≥ 枢轴按枢轴盘中成交，开盘已 ≥ 枢轴按开盘价并先结算；'
                    '开盘高于枢轴 0.6 ATR 以上不追，开盘低于枢轴 0.6 ATR 以上当天不接触价单；EP 在开盘价上方 0.15 ADR 挂买入止损盘中成交（当日最高 ≥ 该价才成交）；'
                    '突破以昨低为止损，离成交价至少 1%，至多 min(4%, 0.6 ADR)。EP 止损在开盘价下方 min(6%, 0.8 ADR)，'
                    '并限制在成交价下方 6% 以内。当天最低触及就当天止损',
                    '浮盈到 2 倍 ADR（入场前一日的 ADR）卖 1/3 并保本；高出 50 日线 8 ATR 再卖 1/3（每笔一次）；余下收盘跌破 10 EMA 离场',
                    '每笔风险 0.4%（最近 3 笔合计亏时 0.2%；池等权指数在 20 EMA 下方再减半；离净值高点回撤超过 15% 再减半），单只 ≤ 25%，'
                    '每天突破 ≤ 10 笔、EP 另计 ≤ 1 笔，多空合计 ≤ 11 笔，最多 15 只。'
                    '当月亏过 5%（亏损月之后 2.5%）就停开新仓，不强平。赢家再出买点时收盘加半个首仓（每笔一次）。'
                    '新开仓后总仓位 ≤ 1.0x，只有给浮盈仓位加码可到 2.0x。'
                    '空头 S5：晚期失败底部的前领涨股缩量反抽到 20 EMA 限价卖空（开盘已 ≥ 限价且低于止损时按开盘价并先结算）；'
                    '指数连续 5 个收盘 < 50 EMA 才开、每天 1 笔；2 ADR 回补 1/3 并保本，站上 10 EMA 回补，最多 5 天。研究版：未经用户批准替代 R15 冻结版'),
    'clement_ang_r15': ('R15 AA3 + C4A + S5 + RV1 + ADR（研究版，原冻结看板版）',
                    '精选清单（ADR ≥ 4%、离 52 周高 25% 内、高出 50 日线不到 4 ATR、5 日窄幅）越过昨高；清单内的 10 / 20 EMA 回踩；EP。池：成交额 ≥ 5000 万、ADR ≥ 3%、50 日线上方，按成交额排序',
                    '收盘买，当日低点止损（≥ 1%，不封顶）',
                    '浮盈到 2 倍 ADR（入场前一日的 ADR）卖 1/3 并保本，高出 50 日线 8 ATR 再卖 1/3（每笔一次，RV1），余下收盘跌破 20 EMA',
                    '每笔风险 0.5%，单只 ≤ 30%，总敞口 ≤ 200%，最多 30 只，每天 ≤ 10 笔（EP 另计，每天 ≤ 1 笔，C4A）；池等权指数在 20 EMA 上方才开新仓。'
                    '空头 S5：晚期失败底部——大型前领涨股（成交额 ≥ 5 亿、3 个月高点 ≥ 52 周低点 2 倍）收破 20 EMA 后缩量反抽，次日到 20 EMA 限价卖空；指数连续 5 个收盘 < 50 EMA 才开、每天 1 笔；沿用多头的 2 ADR 回补 1/3 与 2 ADR 移到成本，站上 10 EMA 回补，最多 5 天'),
    'qullamaggie': ('v5 EPB-C P3A（研究版，只美股）',
                    'EP 优先：开盘跳空 ≥ 10%（前一日成交额 ≥ 1000 万、价格 ≥ 5），不看当天成交量；突破：前一日 ADR ≥ 4%、离 52 周高 25% 内、'
                    '10 日振幅 ≤ 15%、1 / 3 / 6 月强度前 2%，2023–25 拟合的偏好区间分 ≥ 0（成交额、ADR、1/3/6 月涨幅、10 日振幅 / ADR、离 20 EMA）',
                    'EP 在开盘价上方 0.2 ADR 挂买入止损盘中成交（当日最高 ≥ 该价才成交），止损在开盘价下方 min(10%, 1 ADR)、且不低于成交价下方 10%；'
                    '突破每晚按偏好分取前 10 只挂买入止损单在 10 日高点：当日最高 ≥ 枢轴按枢轴成交，开盘已 ≥ 枢轴按开盘价；止损在前一日低点、'
                    '不超过 1 ADR；当天最低触及止损就当天止损',
                    '第 3 天收盘赚钱时卖三分之一并把止损移到成本，余下收盘跌破 20 EMA 离场',
                    '每笔风险 0.5%（最近 5 笔合计亏时 0.25%。池等权指数不是绿灯时再减半），单只 ≤ 25%，每天多头 ≤ 5 笔、'
                    '多空合计 ≤ 7 笔、最多 15 只。赢家再出现买点且在成本上方时收盘加半个首仓。开仓和加码均按费用后总敞口 1.5x 约束。'
                    '空头 S7（开盘单优先）：小盘抛物线（20 日涨 ≥ 300%、连涨 ≥ 3 天）收红后，次日开盘或反弹到 VWAP 近似价卖空（开盘已 ≥ 限价且低于止损时按开盘价，同票只留先成交的一张），止损在顶部上方且 ≤ 1.5 ADR；'
                    '10 日线回补，最多 10 天。P3A 选择期截至 2025 年末'),
    'qullamaggie_r11': ('R11 N3 + S7 + P1B + RB1（研究版，原冻结看板版）',
                    'EP 优先；10 天收紧底部的突破（1 / 3 / 6 月强度前 2%）。池：成交额 ≥ 2000 万、ADR ≥ 4%',
                    '收盘买，当日低点止损；突破单止损宽于 1 ADR 就不做',
                    '第 3 天赚钱时卖一半，止损不移到成本（RB1，偏离“卖后立刻保本”：原话版胜率超过门禁 35%），余下收盘跌破 20 EMA',
                    '每笔风险 0.5%（最近 5 笔合计亏时 0.25%；池等权指数在 20 日线下方时再减半，P1B），单只 ≤ 30%，总敞口 ≤ 100%，最多 15 只，每天 ≤ 5 笔；池等权指数 10 日线在 20 日线上方且都向上（他的“绿灯”）。'
                    '空头 S7：小盘抛物线（20 日涨 ≥ 300%、连涨 ≥ 3 天）收红后，次日开盘或反弹到 VWAP 近似价卖空，止损在顶部上方且 ≤ 1.5 ADR；10 日线回补，最多 10 天'),
    'oliver_kell': ('v5 CYC-C + S5 (L1.5)（研究版，只美股，2023-26 代际）',
                    '池子：前一日 20 日成交额 ≥ 2000 万、价格 ≥ 5、ADR ≥ 3%、收盘不高于 10 EMA 15%，2023–25 拟合的偏好区间分 ≥ 0'
                    '（成交额、ADR、RS、离 10 / 20 EMA、10 日振幅 / ADR、两日相对大盘强度）；形态都按前一日收盘判断：Wedge Pop'
                    '（收缩后还在 10 / 20 EMA 下方 1 ADR 内）、EMA Crossback、10 / 20 EMA 回踩、VCP、两根内包、离 52 周高 25% 内的窄幅底部；不做 EP',
                    '每晚按偏好分（同分按 RS）取前 10 只挂买入止损单（Wedge Pop 挂在均线，其余挂在回踩日、10 日或母线高点）：当日最高 ≥ 枢轴'
                    '按枢轴盘中成交，开盘已 ≥ 枢轴按开盘价并先结算；止损在前一日低点，夹在成交价下方 1%–5%；当天最低触及就当天止损',
                    '高出 10 日线 30% 卖原始仓位 1/3（每笔一次）；第一次收盘跌破 10 EMA 卖原始仓位一半；余下收盘跌破 20 EMA 离场',
                    '每笔风险 0.4%（最近 5 笔合计亏时 0.2%；池等权指数在 20 EMA 下方时再减半，不停止开仓），首仓 ≤ 15%，每天 ≤ 4 笔、最多 12 只；'
                    '收盘 ≥ 1.5R 加一次、单只 ≤ 30%、止损移到首仓成交价；新开仓后总仓位 ≤ 1.0x，只有给浮盈仓位加码可到 1.5x。'
                    '空头 S5：Wedge Drop 后反抽到下行 10 / 20 EMA 限价卖空（开盘已 ≥ 限价且低于止损时按开盘价并先结算），止损 min(5%, 半个 ADR)；'
                    '指数 < 50 EMA 才开、每天 ≤ 2 笔；站上 10 EMA 回补，最多 10 天。研究版：未经用户批准替代 R6 冻结版'),
    'oliver_kell_r6': ('R6 A5 + S5 + RV1（研究版，原冻结看板版）',
                    'Wedge Pop、EMA Crossback、10 / 20 EMA 回踩、VCP、52 周突破、两根内包、跌破又收回 20 EMA；只做相对强度前 10%。池：成交额 ≥ 1 亿、ADR ≥ 3%（Wedge Pop / EMA Crossback 用看板筛选写死的 2000 万、ADR ≥ 3%），按成交额排序',
                    '收盘买，当日低点止损（≥ 1%，不封顶）',
                    '高出 10 日线 30% 卖 1/3（每笔一次，RV1），余下收盘跌破 20 EMA',
                    '每笔风险 0.5%，单只 ≤ 9%，总敞口 ≤ 150%，最多 12 只，每天 ≤ 4 笔；池等权指数在 20 EMA 上方才开新仓。'
                    '空头 S5：Wedge Drop 后反抽到下行 10 / 20 EMA，次日到线限价卖空，止损 min(5%, 半个 ADR)；指数 < 50 EMA 才开、每天 ≤ 2 笔；站上 10 EMA 回补，最多 10 天'),
    'mark_minervini': ('v5 VCP-C P3A（研究版）',
                       '流动池（前 20 日成交额 ≥ 2000 万）里前一日站在向上的 200 日线上方、2024–25 拟合的偏好区间分 ≥ 0'
                       '（成交额、ADR、RS、离 52 周高、离 200 日线、10 日振幅、量缩七项的五档单峰分）。港股移除该阈值，按前收 RS 排序。形态都按前一日收盘判断：'
                       'VCP 收缩、power play（40 日翻倍后窄旗）、离 52 周高 25% 内且收在 10 日高 5% 内的窄幅枢轴',
                       '每晚按当地排序取前 25 只，仅挂买入止损单在 10 日高点（旗面高点）。'
                       '当日最高 ≥ 枢轴按枢轴成交，开盘已 ≥ 枢轴按开盘价。止损在前一日 5 日最低价，夹在成交价下方 1%–8%。'
                       '当天最低触及就当天止损，首仓不超过 10%',
                       '1R 卖原始仓位 45%、4R 再卖 45%，日内到 2R 止损移到成本，剩下约 10% 收盘跌破 50 日线离场',
                       '每笔风险 0.5%（最近 5 笔合计亏时 0.25%、赚时 0.75%），每天 ≤ 2 笔、最多 12 只。'
                       '赢家再出现合格买点且在成本上方时，收盘加一倍首仓，最多两次，单只 ≤ 25%。'
                       '新开仓后总仓位 ≤ 1.0x，给浮盈仓位加码可到 1.25x。无市况过滤，只做多。P3A 选择期截至 2025 年末'),
    'mark_minervini_r0b': ('R0b（B 级，基线，原看板版）',
                       '趋势模板 + VCP 突破（看板初版）。池：成交额 ≥ 2000 万',
                       '收盘买，当日低点止损（≥ 1%）',
                       '收盘跌破 50 日线',
                       '每笔风险 0.5%，单只 ≤ 30%，总敞口 ≤ 100%，最多 8 只，每天 ≤ 2 笔；无市况过滤'),
    'marios_stamatoudis': ('v5 FEP-C P3A（研究版）',
                           '突破：前一日成交额 ≥ 200 万、价格 ≥ 1、ADR ≥ 5%、1 / 3 / 6 月强度前 2%，2023–25 拟合的偏好区间分 ≥ 0（成交额、ADR、'
                           '40 日均量一年分位、1 / 3 / 6 月涨幅、10 日振幅 / ADR），右侧 3 ADR 内收紧或内包日；EP：开盘跳空 ≥ 5% 且高于前 63 个收盘的最高'
                           '（只要前一日成交额 ≥ 200 万、价格 ≥ 1），不看当天成交量',
                           '美股突破按偏好分（同分按 RS），港股取消该偏好门槛，按前收 RS。每晚取前 20 只挂买入止损单在 10 日高点：当日最高 ≥ 枢轴按枢轴盘中成交，开盘已 ≥ 枢轴按开盘价并先结算，'
                           '开盘低于枢轴 1 ATR 以上当天不接触价单，止损在前一日低点、不超过 1 ADR；EP 在开盘价上方 0.15 ADR 挂买入止损盘中成交'
                           '（当日最高 ≥ 该价才成交），止损离成交价不超过 1.2 ADR 与 10%；当天最低触及就当天止损',
                           '入场当天收盘仍亏就按该收盘卖（不带亏损过夜，多空相同）；2.75、8 倍 ADR（入场前一日）各卖 1/4，到 2.75 ADR 止损移到成本；'
                           '收盘跌破 10 日线离场，分批后改跌破 20 EMA',
                           '每笔风险 0.35%（最近 5 笔合计亏时 0.2%、赚时 0.5%），单只 ≤ 25%，每天突破 ≤ 3 笔、EP 另计 ≤ 2 笔，'
                           '多空合计 ≤ 4 笔，最多 15 只。收盘 ≥ 2R 加一次、止损移到平均成本。开仓和加码均按费用后总敞口 1.15x 约束。无市况过滤。'
                           '美股空头 S1：抛物线（连涨 ≥ 3 天，20 日涨 ≥ 300%，大票 ≥ 50%）收阴的次日开盘卖空、止损在顶部上方；止损宽于 1.5 ADR 时改在反弹到'
                           ' VWAP 近似价限价卖空；指数 < 50 EMA 才开、每天 1 笔、最多 5 天。研究版：未经用户批准替代 R1 研究版'),
    'marios_stamatoudis_r1': ('R1 L4 + C4B + S1 P4（研究版，B 级，原看板版）',
                           '10 天收紧底部的突破（1 / 3 / 6 月强度前 2%）；EP（高开 ≥ 5%、3 倍量）。池：20 日成交额 ≥ 200 万、价格 ≥ 1 美元、突破另要 ADR ≥ 4%',
                           '收盘买，当日低点止损（≥ 1%）；突破单止损宽于 1 ADR、EP 宽于 3 ADR 就不做',
                           '+3R 卖 1/4 并把止损移到成本（R 是入场到止损的距离；他说的 2.5–3 ADR 只在止损约 1 ADR 时相当），余下收盘跌破 10 日线',
                           '每笔风险 0.3%，单只 ≤ 25%，总敞口 ≤ 100%，最多 15 只，每天突破 ≤ 3 笔、EP 另计 ≤ 2 笔（C4B）；无市况过滤。'
                           '空头 S1：抛物线（连涨 ≥ 3 天，20 日涨 ≥ 300%，大票 ≥ 50%）收阴且收在昨收下方，收盘卖空，止损当日高点；指数 < 50 EMA 才开、每天 1 笔；沿用多头的 +3R 回补 1/4 与 +3R 移到成本，最多 5 天'),
    'dan_zanger': ('v5 CVB-P + RS P3A（研究版，美股、港股，无台账）',
                   '五种形态的收盘突破：25 日底部（深 ≤ 25%）、50 日长底部（≤ 35%）、旗形（10 日旗面 ≤ 15%、之前旗杆 ≥ 30%）、'
                   '上升三角（40 日平顶 + 低点抬高）、下降趋势线，形态与上沿只用前一日及以前。收盘越过上沿不超过 8%，全天成交量 ≥ 20 日均量 3 倍'
                   '（量与收盘按收盘前快照近似）；前一日 RS ≥ 80。池：前一日成交额 ≥ 2000 万、50 日线上方。只按前一日 RS 排先后，没有偏好拟合',
                   '收盘买（盘中模式按收盘前 10–15 分钟快照下单），止损成交价下方 5%；次日收盘仍低于成本就走',
                   '+15% 卖 1/4；余下收盘跌破 10 EMA（卖出 1/4 后改 21 EMA），或收盘不高于 10 天前（“睡着了”）离场；最长 50 个交易日',
                   '每笔风险 1.25%（约 25% 首仓），收盘 ≥ +10% 加一次。单票按三市场最高买入费率预留费用，'
                   '保证扣费后不超过 30%。同时最多 6 只，每日新开最多 4 只。'
                   '开仓和加码均受费用后敞口 2.0x 约束。用个股相对强度筛选，停用池等权指数趋势过滤。P3A 选择期截至 2025 年末'),
    'dan_zanger_r13': ('R13 NOCAP_SLEEP10（研究版，原看板版，按当日相对量排序，时点不因果）',
                   '五种形态的收盘突破：25 日底部（深 ≤ 25%）、50 日长底部（≤ 35%）、旗形（10 日旗面 ≤ 15%、之前旗杆 ≥ 30%）、上升三角（40 日平顶 + 低点抬高）、下降趋势线；收盘越过形态上沿不超过 5%、成交量 ≥ 20 日均量 3 倍；个股 RS ≥ 80。池：成交额 ≥ 2000 万、50 日线上方',
                   '收盘买，止损成交价下方 5%；次日收盘仍低于成本就走',
                   '+15% 卖 1/4；余下收盘跌破 10 EMA（卖出 1/4 后改 21 EMA），或收盘不高于 10 天前（“睡着了”）离场；最长 50 个交易日',
                   '每笔风险 1.25%，+10% 加仓一倍，单只 ≤ 50%，总敞口 ≤ 200%，最多 4 只，每天不限只数；池等权指数前一日收在 50 EMA 上方才开新仓'),
    'evan_medeiros': ('v5 MR-C P3B-2a（研究版，只美股多空）',
                      '都按前一日收盘判断。多：200 日线向上且在其上方、RSI2 首日跌破 5 或 3 日跌 10%（首日）、连跌 ≥ 3 天；'
                      '空：RSI2 首日升破 99、连涨 ≥ 3 天、3 日涨 ≥ 10%。HV100 15–35（按他基金的单笔赚亏倒推的取值；他文章原话是 ≥ 40）；'
                      '池：成交额 ≥ 5000 万、价格 ≥ 5，同批按前一日 HV100 高的先',
                      '前夜挂限价：多在前收 −1.5%、空在前收 +1%；开盘已达限价按开盘成交并先结算，其余盘中触及（含恰好等于）按限价成交；20% 灾难止损',
                      '多收盘站上 5 日线卖、最多 10 天；空收盘跌破 5 日线回补、最多 5 天',
                      '每只 15%，最多 15 只，每日多空合计新开 ≤ 4 笔，开仓后按费用核算总敞口 ≤ 1.5x；前一日池等权指数在 200 日线上方才开多、下方才开空；'
                      '没有信号就回到现金。研究版：未经用户批准替代 ERR6'),
    'evan_medeiros_err6': ('ERR6 XS5TO50L1（研究版，原看板版，开盘成交未优先于盘中触价）',
                      '200 日线向上且在其上方、RSI2 首日跌破 5 或 3 日跌 10%、连跌 ≥ 3 天；HV100 15–35（按他基金的单笔赚亏倒推，原话是 ≥ 40）；池：成交额 ≥ 5000 万、价格 ≥ 5，同日波动高的先',
                      '次日限价前收 −1%（开盘已低于限价按开盘成交），20% 灾难止损',
                      '收盘站上 5 日线卖，最多持有 10 天',
                      '每只 15%，最多 15 只、总敞口 150%；池等权指数在 200 日线上方才开多'),
    # not admitted (UNADMITTED below): shown on the board beside the admitted versions, never registered by this
    'sean_ryan': ('v5 causal pivot audit（研究版，未登记）',
                  '成交额 ≥ 2000 万、价格 ≥ 5 的池里，40 日内涨过 50% 的强势股，等第二浪整理或洗盘形态；RS 前 20%',
                  '前一晚按形态定好触发价与止损，次日盘中触价或开盘成交；止损宽 3%–6%，每天最多 3 笔',
                  '+2R 卖三分之二，余下跟踪离场或反转信号离场；1R 后止损提到保本',
                  '每笔风险 1%，单只 ≤ 50%，总敞口 ≤ 1.0x；信号再现时加三分之一'),
    'emanuela_elias': ('v5 SWING stock proxy（研究版，未登记）',
                       '价格 ≥ 10、成交额 ≥ 2 亿的池里，站上 200 / 250 日线的趋势股，回踩 50 日突破位或 10 天内的窄幅底部',
                       '回踩止跌反弹时买，止损至少 2%',
                       '+2R、+4R 各卖一半，余下收盘跌破 20 EMA 离场',
                       '每笔风险 2%，单只 ≤ 25%，最多 6 只，总敞口 ≤ 1.5x；只做多'),
}


# Runnable research versions that are not admitted to the board (systems.board): the board may show them beside
# the admitted ones, marked as such.  Listing a trader here admits nothing: board(), the lint and the
# replicability gates read only the registrations above.  (module, study module); 2026-11-24, user: "render every
# trader's results, including the ones that did not pass".  Not runnable on the shared stock engine, so absent:
# alfredo_holguin (option system), ark_invest / sam_miesse / karl_domm / david_trullas (no v5 daily model).
UNADMITTED = {'sean_ryan': 'replicate', 'emanuela_elias': 'swing'}
ALL_MARKETS = ('us', 'hk', 'cn')


def unadmitted_systems():
    out = []
    for trader, study in UNADMITTED.items():
        spec = json.loads((Path(__file__).resolve().parents[1] / trader / 'reports/v5_chosen.json').read_text(encoding='utf-8'))
        out.append(System(trader, spec['version'], 'research', _twin(trader, study=study),
                          freeze=spec['selection'][-1],                 # rules fixed after the selection window
                          markets=ALL_MARKETS, wrap=bool(spec.get('wrap', True)), replicability_tier=''))
    return out


def board_all(market=None):
    """Every runnable trader on every market: the admitted board systems first (board(), unchanged), then the same
    systems on the markets they are not admitted to, then the unadmitted research versions.  Use admitted() to tell
    them apart; only board() is the admission."""
    from dataclasses import replace
    first = {x.id for x in board(market)} if market else set()
    out = [replace(x, markets=ALL_MARKETS) for x in board() + unadmitted_systems()]
    return sorted(out, key=lambda x: x.id not in first)


def admitted(system_id, market):
    """Whether board(market) runs this system: the board's admission."""
    return any(x.id == system_id for x in board(market))


def admission_note(system_id, market):
    """Why a system is not admitted on a market, in a few words; '' when it is."""
    if admitted(system_id, market):
        return ''
    if system_id in UNADMITTED:
        return '研究版未登记'
    return {'cn': 'A 股未含 T+1 与涨停撮合', 'hk': '港股未验证'}.get(market, '未登记该市场')
