"""Side-by-side comparison of every replicated trader's carried configuration on the common data layer (panels):
the same panels, window, costs, engine, placebo and benchmark for everybody, each run through the engineering gate.
Writes studies/trader_replication/reports/compare.json and COMPARISON_CN.md; the numbers are for a person to judge.

    PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python"
    $PY -m studies.trader_replication.compare run [us,hk,cn] [trader ...]   # one process, one run at a time
    $PY -m studies.trader_replication.compare render
"""
from __future__ import annotations

import gc
import json
import sys
import time
from pathlib import Path

import numpy as np

from . import gate as G, human as H, panels, study, system as Y

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent / 'reports'
MARKETS = ('us', 'hk', 'cn')
DRAWS = 100
SUFFIX = '' if panels.TAG == panels.DEFAULT else '_' + panels.TAG.replace('trader-data-', '')   # e.g. _v2
FLOORS = {'us': (5.0, 20e6), 'hk': (1.0, 50e6), 'cn': (3.0, 200e6)}   # common benchmark pool: price, 20-day turnover


def traders():
    """name -> (study, configuration, version label): the registered systems (systems.py)."""
    from . import systems
    return {x.id: (x.study, x.config, x.label) for x in systems.board(versions=True)}


def ew_bench(A, seg):
    """Equal-weight daily-rebalanced holding of the market's common liquid pool, pool as of the day before."""
    price, turnover = FLOORS[A['market']]
    with np.errstate(invalid='ignore'):
        pool = (A['raw'] >= price) & (A['to20'] >= turnover)
    return study.ew_hold(A, pool, seg, lagged=True)


SHARED_SOURCES = (
    'studies/trader_replication/__init__.py',
    'studies/trader_replication/allocation.py', 'studies/trader_replication/bars.py',
    'studies/trader_replication/common.py',
    'studies/trader_replication/compare.py', 'studies/trader_replication/config.py',
    'studies/trader_replication/execution.py', 'studies/trader_replication/exposure.py',
    'studies/trader_replication/features.py', 'studies/trader_replication/fidelity.py',
    'studies/trader_replication/gate.py', 'studies/trader_replication/human.py',
    'studies/trader_replication/ledger.py', 'studies/trader_replication/mainleg.py',
    'studies/trader_replication/martin.py', 'studies/trader_replication/negations.py',
    'studies/trader_replication/panels.py', 'studies/trader_replication/pipeline.py',
    'studies/trader_replication/preference.py', 'studies/trader_replication/preopen.py',
    'studies/trader_replication/regime.py', 'studies/trader_replication/runner.py',
    'studies/trader_replication/shorts.py', 'studies/trader_replication/stage.py',
    'studies/trader_replication/standard_indicators.py', 'studies/trader_replication/study.py',
    'studies/trader_replication/success.py', 'studies/trader_replication/system.py',
    'studies/trader_replication/systems.py', 'studies/trader_replication/twin_kit.py',
    'studies/trader_replication/twin_review.py', 'studies/trader_replication/watch_study.py',
    'studies/trader_replication/contract/*.py',
    'studies/trader_data/__init__.py', 'studies/trader_data/benchmarks.py',
    'studies/trader_data/dataset.py', 'studies/trader_data/hourly.py',
    'studies/trader_data/live.py', 'studies/trader_data/panel.py',
    'studies/trader_data/providers.py', 'studies/trader_data/symbols.py',
    'studies/trader_screens/__init__.py',
    'studies/trader_screens/aggregation.py', 'studies/trader_screens/board.py',
    'studies/trader_screens/confidence.py', 'studies/trader_screens/context.py',
    'studies/trader_screens/data.py', 'studies/trader_screens/focus.py',
    'studies/trader_screens/intraday.py', 'studies/trader_screens/scan.py',
    'studies/trader_screens/screens.py',
    'studies/trend_breakout/panel.py', 'studies/trend_breakout/sources.py',
)
TRADER_SOURCES = (
    'studies/martin_luk/replicate.py', 'studies/martin_luk/legacy.py',
    'studies/martin_luk/reports/v5_preference.json',
    'studies/christian_flanders/replicate.py', 'studies/christian_flanders/reports/v5_preference.json',
    'studies/clement_ang/replicate.py', 'studies/clement_ang/reports/v5_preference.json',
    'studies/qullamaggie/replicate.py', 'studies/qullamaggie/reports/v5_preference.json',
    'studies/oliver_kell/replicate.py', 'studies/oliver_kell/reports/v5_preference.json',
    'studies/mark_minervini/replicate.py', 'studies/mark_minervini/reports/v5_preference.json',
    'studies/marios_stamatoudis/replicate.py', 'studies/marios_stamatoudis/reports/v5_preference.json',
    'studies/dan_zanger/replicate.py', 'studies/dan_zanger/reports/v5_preference.json',
    'studies/evan_medeiros/replicate.py', 'studies/evan_medeiros/reports/v5_preference.json',
)
SOURCES = SHARED_SOURCES + TRADER_SOURCES
_IMPORT_ROOT = ROOT.resolve()
_COMPILED_SIG_CACHE = {}


def _code_sig(obj):
    import math
    import types

    if isinstance(obj, types.CodeType):
        return (
            'code',
            obj.co_argcount, obj.co_posonlyargcount, obj.co_kwonlyargcount,
            obj.co_nlocals, obj.co_flags, obj.co_code,
            tuple(_code_sig(c) for c in obj.co_consts),
            obj.co_names, obj.co_varnames, obj.co_freevars, obj.co_cellvars,
            obj.co_name, obj.co_qualname,
        )
    if isinstance(obj, tuple):
        return ('tuple', tuple(_code_sig(c) for c in obj))
    if isinstance(obj, frozenset):
        return ('frozenset', tuple(sorted((_code_sig(c) for c in obj), key=repr)))
    if isinstance(obj, float):
        if math.isnan(obj):
            return ('float', 'nan')
        return ('float', math.copysign(1.0, obj), obj)
    return (type(obj).__name__, obj)


def _collect_nested_code_sigs(code, out):
    import types

    out.add(_code_sig(code))
    for c in code.co_consts:
        if isinstance(c, types.CodeType):
            _collect_nested_code_sigs(c, out)


def _compiled_sigs_for(path, src_bytes, src_sha):
    key = (path, src_sha, sys.flags.optimize)
    cached = _COMPILED_SIG_CACHE.get(key)
    if cached is not None:
        return cached
    compiled = compile(src_bytes, str(path), 'exec', dont_inherit=True, optimize=sys.flags.optimize)
    top_sig = _code_sig(compiled)
    nested = set()
    _collect_nested_code_sigs(compiled, nested)
    val = (top_sig, nested)
    _COMPILED_SIG_CACHE[key] = val
    return val


def _rel_to_module_name(rel_posix):
    if not rel_posix.endswith('.py'):
        return None
    stem = rel_posix[:-3]
    if stem.endswith('/__init__'):
        stem = stem[:-len('/__init__')]
    return stem.replace('/', '.')


def _pyc_would_be_loaded(raw, src_bytes, st):
    """True iff Python's SourceFileLoader would execute `raw` (.pyc bytes) instead of compiling `src_bytes`."""
    import importlib.util
    import struct

    if len(raw) < 16 or raw[:4] != importlib.util.MAGIC_NUMBER:
        return False
    flags = struct.unpack('<I', raw[4:8])[0]
    if flags == 0:
        pyc_mtime, pyc_size = struct.unpack('<II', raw[8:16])
        return pyc_mtime == (int(st.st_mtime) & 0xFFFFFFFF) and pyc_size == (st.st_size & 0xFFFFFFFF)
    if flags & 1:
        # Unchecked hash-based .pyc (flags & 2 == 0) is always loaded; checked hash .pyc is loaded when hash matches.
        return (flags & 2) == 0 or raw[8:16] == importlib.util.source_hash(src_bytes)
    return True


def _verify_shared_bytecode(base_dir, snapshot):
    """Verify every shared engine .py has no loadable stale/symlinked .pyc cache and every loaded module matches disk."""
    import importlib.util
    import inspect
    import marshal
    import types

    for p, src_sha in snapshot.items():
        rel = p.relative_to(base_dir).as_posix()
        src_bytes = p.read_bytes()
        top_sig, nested_sigs = _compiled_sigs_for(p, src_bytes, src_sha)

        cache_path = Path(importlib.util.cache_from_source(str(p)))
        if cache_path.parent.is_symlink() or cache_path.is_symlink():
            raise RuntimeError(f'symlinked shared bytecode cache for {rel}; remove __pycache__ and restart process')
        if cache_path.is_file():
            raw_pyc = cache_path.read_bytes()
            if _pyc_would_be_loaded(raw_pyc, src_bytes, p.stat()):
                try:
                    pyc_code = marshal.loads(raw_pyc[16:])
                except Exception as exc:
                    raise RuntimeError(f'corrupt shared bytecode cache for {rel}: {exc}') from exc
                if _code_sig(pyc_code) != top_sig:
                    raise RuntimeError(
                        f'stale shared bytecode cache {cache_path.name} differs from source {rel}; '
                        'remove __pycache__ and restart process'
                    )

        mod_name = _rel_to_module_name(rel)
        mod = sys.modules.get(mod_name) if mod_name else None
        if mod is None:
            continue
        mod_file = getattr(mod, '__file__', None)
        if not mod_file or Path(mod_file).resolve() != p:
            raise RuntimeError(f'loaded shared module {mod_name} file {mod_file!r} does not match {p}')

        def _check_fn(obj):
            try:
                fn = inspect.unwrap(obj)
            except Exception:
                fn = obj
            if not isinstance(fn, types.FunctionType):
                return
            if getattr(fn, '__module__', None) != mod_name:
                return
            co = fn.__code__
            co_fn = co.co_filename or ''
            if co_fn.startswith('<') or Path(co_fn).name != p.name:
                return
            if _code_sig(co) not in nested_sigs:
                raise RuntimeError(
                    f'loaded shared function {mod_name}.{co.co_qualname} bytecode differs from source {rel}; '
                    'remove __pycache__ and restart process'
                )

        for val in list(mod.__dict__.values()):
            if isinstance(val, types.FunctionType):
                _check_fn(val)
            elif isinstance(val, type) and getattr(val, '__module__', None) == mod_name:
                for attr in list(val.__dict__.values()):
                    if isinstance(attr, (staticmethod, classmethod)):
                        _check_fn(attr.__func__)
                    elif isinstance(attr, property):
                        for acc in (attr.fget, attr.fset, attr.fdel):
                            if acc is not None:
                                _check_fn(acc)
                    elif isinstance(attr, types.FunctionType):
                        _check_fn(attr)


_CONST_UNSET = object()


def _val_sig(val):
    import math
    from collections.abc import Mapping

    if isinstance(val, bool):
        return ('bool', val)
    if isinstance(val, int):
        return ('int', val)
    if isinstance(val, float):
        if math.isnan(val):
            return ('float', 'nan')
        return ('float', math.copysign(1.0, val), val)
    if isinstance(val, (str, bytes, type(None))):
        return (type(val).__name__, val)
    if isinstance(val, tuple):
        items = [_val_sig(x) for x in val]
        return None if any(x is None for x in items) else ('tuple', tuple(items))
    if isinstance(val, frozenset):
        items = [_val_sig(x) for x in val]
        return None if any(x is None for x in items) else ('frozenset', tuple(sorted(items, key=repr)))
    if isinstance(val, Mapping):
        pairs = []
        for k, v in val.items():
            ks, vs = _val_sig(k), _val_sig(v)
            if ks is None or vs is None:
                return None
            pairs.append((ks, vs))
        return ('mapping', tuple(sorted(pairs, key=repr)))
    return None


def _eval_const_expr(node):
    """Evaluate a pure AST constant expression (including dict / MappingProxyType), else _CONST_UNSET."""
    import ast
    from types import MappingProxyType

    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, (int, float, str, bytes, bool, type(None))) else _CONST_UNSET
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub, ast.Invert)):
        v = _eval_const_expr(node.operand)
        if v is _CONST_UNSET or isinstance(v, (str, bytes, type(None))):
            return _CONST_UNSET
        try:
            return +v if isinstance(node.op, ast.UAdd) else (-v if isinstance(node.op, ast.USub) else ~v)
        except TypeError:
            return _CONST_UNSET
    if isinstance(node, ast.BinOp) and isinstance(
        node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.LShift, ast.RShift)
    ):
        a, b = _eval_const_expr(node.left), _eval_const_expr(node.right)
        if a is _CONST_UNSET or b is _CONST_UNSET:
            return _CONST_UNSET
        if isinstance(a, (tuple, str, bytes)) or isinstance(b, (tuple, str, bytes)):
            if not (isinstance(node.op, ast.Add) and type(a) is type(b)):
                return _CONST_UNSET
        try:
            ops = {
                ast.Add: lambda x, y: x + y, ast.Sub: lambda x, y: x - y,
                ast.Mult: lambda x, y: x * y, ast.Div: lambda x, y: x / y,
                ast.FloorDiv: lambda x, y: x // y, ast.Mod: lambda x, y: x % y,
                ast.LShift: lambda x, y: x << y, ast.RShift: lambda x, y: x >> y,
            }
            return ops[type(node.op)](a, b)
        except Exception:
            return _CONST_UNSET
    if isinstance(node, ast.Tuple):
        items = [_eval_const_expr(e) for e in node.elts]
        return _CONST_UNSET if any(x is _CONST_UNSET for x in items) else tuple(items)
    if isinstance(node, ast.Dict):
        out = {}
        for k_node, v_node in zip(node.keys, node.values):
            if k_node is None:
                return _CONST_UNSET
            kv, vv = _eval_const_expr(k_node), _eval_const_expr(v_node)
            if kv is _CONST_UNSET or vv is _CONST_UNSET:
                return _CONST_UNSET
            out[kv] = vv
        return out
    if isinstance(node, ast.Call):
        fn = node.func
        cname = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else '')
        if cname in ('tuple', 'frozenset'):
            if node.keywords or len(node.args) > 1:
                return _CONST_UNSET
            if not node.args:
                return tuple() if cname == 'tuple' else frozenset()
            arg = node.args[0]
            if isinstance(arg, (ast.Tuple, ast.List, ast.Set)):
                items = [_eval_const_expr(e) for e in arg.elts]
                if any(x is _CONST_UNSET for x in items):
                    return _CONST_UNSET
                return tuple(items) if cname == 'tuple' else frozenset(items)
        elif cname == 'dict':
            if node.args:
                return _CONST_UNSET
            out = {}
            for kw in node.keywords:
                if kw.arg is None:
                    return _CONST_UNSET
                vv = _eval_const_expr(kw.value)
                if vv is _CONST_UNSET:
                    return _CONST_UNSET
                out[kw.arg] = vv
            return out
        elif cname == 'MappingProxyType' and len(node.args) == 1 and not node.keywords:
            inner = _eval_const_expr(node.args[0])
            if isinstance(inner, dict):
                return MappingProxyType(inner)
    return _CONST_UNSET


def _check_fn_defaults(fn, fn_node, label):
    import inspect
    import types

    try:
        fn = inspect.unwrap(fn)
    except Exception:
        return
    if not isinstance(fn, types.FunctionType):
        return
    pos_defs = fn_node.args.defaults or []
    actual_defs = fn.__defaults__ or ()
    if len(pos_defs) != len(actual_defs):
        raise RuntimeError(f'loaded shared function {label} positional default count differs from source on disk')
    for expr, actual in zip(pos_defs, actual_defs):
        expected = _eval_const_expr(expr)
        if expected is not _CONST_UNSET:
            e_sig, a_sig = _val_sig(expected), _val_sig(actual)
            if e_sig is not None and e_sig != a_sig:
                raise RuntimeError(f'loaded shared function {label} default {actual!r} differs from source {expected!r}')
    kw_args = fn_node.args.kwonlyargs or []
    kw_defs = fn_node.args.kw_defaults or []
    actual_kw = fn.__kwdefaults__ or {}
    for arg, expr in zip(kw_args, kw_defs):
        if expr is None:
            continue
        if arg.arg not in actual_kw:
            raise RuntimeError(f'loaded shared function {label} missing kw default {arg.arg!r} from source on disk')
        expected = _eval_const_expr(expr)
        if expected is not _CONST_UNSET:
            e_sig, a_sig = _val_sig(expected), _val_sig(actual_kw[arg.arg])
            if e_sig is not None and e_sig != a_sig:
                raise RuntimeError(
                    f'loaded shared function {label} kw default {arg.arg}={actual_kw[arg.arg]!r} '
                    f'differs from source {expected!r}'
                )


def _verify_loaded_shared_constants(base_dir, snapshot):
    """At import time, verify loaded shared modules' dataclass defaults, class/module constants, and fn defaults match disk."""
    import ast
    import dataclasses

    for p in snapshot:
        rel = p.relative_to(base_dir).as_posix()
        mod_name = _rel_to_module_name(rel)
        mod = sys.modules.get(mod_name) if mod_name else None
        if mod is None:
            continue
        try:
            tree = ast.parse(p.read_text(encoding='utf-8'), filename=str(p))
        except (OSError, SyntaxError):
            continue

        # Count top-level assignment targets so conditionally/repeatedly reassigned globals are skipped safely.
        assign_counts = {}
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign):
                for t in stmt.targets:
                    if isinstance(t, ast.Name):
                        assign_counts[t.id] = assign_counts.get(t.id, 0) + 1
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                assign_counts[stmt.target.id] = assign_counts.get(stmt.target.id, 0) + 1
            elif isinstance(stmt, (ast.If, ast.Try, ast.For, ast.While, ast.With)):
                for inner in ast.walk(stmt):
                    if isinstance(inner, ast.Name) and isinstance(inner.ctx, ast.Store):
                        assign_counts[inner.id] = assign_counts.get(inner.id, 0) + 2

        for stmt in tree.body:
            if isinstance(stmt, ast.FunctionDef) and stmt.name in mod.__dict__:
                fn = mod.__dict__[stmt.name]
                if getattr(fn, '__module__', None) == mod_name:
                    _check_fn_defaults(fn, stmt, f'{mod_name}.{stmt.name}')
            elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                name = stmt.targets[0].id
                if assign_counts.get(name) == 1 and not name.startswith('_') and name in mod.__dict__:
                    expected = _eval_const_expr(stmt.value)
                    if expected is not _CONST_UNSET:
                        e_sig, a_sig = _val_sig(expected), _val_sig(mod.__dict__[name])
                        if e_sig is not None and e_sig != a_sig:
                            raise RuntimeError(
                                f'loaded shared constant {mod_name}.{name}={mod.__dict__[name]!r} '
                                f'differs from source {expected!r} in {rel}; restart process'
                            )
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
                name = stmt.target.id
                if assign_counts.get(name) == 1 and not name.startswith('_') and name in mod.__dict__:
                    expected = _eval_const_expr(stmt.value)
                    if expected is not _CONST_UNSET:
                        e_sig, a_sig = _val_sig(expected), _val_sig(mod.__dict__[name])
                        if e_sig is not None and e_sig != a_sig:
                            raise RuntimeError(
                                f'loaded shared constant {mod_name}.{name}={mod.__dict__[name]!r} '
                                f'differs from source {expected!r} in {rel}; restart process'
                            )
            elif isinstance(stmt, ast.ClassDef) and stmt.name in mod.__dict__:
                cls = mod.__dict__[stmt.name]
                if not (isinstance(cls, type) and getattr(cls, '__module__', None) == mod_name):
                    continue
                is_dc = dataclasses.is_dataclass(cls)
                dc_fields = {f.name: f for f in dataclasses.fields(cls)} if is_dc else {}
                for item in stmt.body:
                    if isinstance(item, ast.FunctionDef) and item.name in cls.__dict__:
                        attr = cls.__dict__[item.name]
                        fn = attr.__func__ if isinstance(attr, (staticmethod, classmethod)) else attr
                        if getattr(fn, '__module__', None) == mod_name:
                            _check_fn_defaults(fn, item, f'{mod_name}.{stmt.name}.{item.name}')
                    elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                        fname = item.target.id
                        if is_dc and fname not in dc_fields:
                            raise RuntimeError(
                                f'loaded shared dataclass {mod_name}.{stmt.name} missing field {fname!r} from {rel}; '
                                'restart process'
                            )
                        if item.value is not None:
                            expected = _eval_const_expr(item.value)
                            if expected is not _CONST_UNSET:
                                if is_dc and dc_fields[fname].default is not dataclasses.MISSING:
                                    actual = dc_fields[fname].default
                                elif fname in cls.__dict__:
                                    actual = cls.__dict__[fname]
                                else:
                                    continue
                                e_sig, a_sig = _val_sig(expected), _val_sig(actual)
                                if e_sig is not None and e_sig != a_sig:
                                    raise RuntimeError(
                                        f'loaded shared attribute {mod_name}.{stmt.name}.{fname}={actual!r} '
                                        f'differs from source {expected!r} in {rel}; restart process'
                                    )
                    elif isinstance(item, ast.Assign) and len(item.targets) == 1 and isinstance(item.targets[0], ast.Name):
                        fname = item.targets[0].id
                        expected = _eval_const_expr(item.value)
                        if expected is not _CONST_UNSET and fname in cls.__dict__:
                            actual = cls.__dict__[fname]
                            e_sig, a_sig = _val_sig(expected), _val_sig(actual)
                            if e_sig is not None and e_sig != a_sig:
                                raise RuntimeError(
                                    f'loaded shared attribute {mod_name}.{stmt.name}.{fname}={actual!r} '
                                    f'differs from source {expected!r} in {rel}; restart process'
                                )


_SHARED_PKG_NAMES = ('studies.trader_replication', 'studies.trader_data', 'studies.trader_screens')


def _verify_package_import_snapshots(base_dir, current):
    """Compare package-import-time SHA-256 snapshots (taken before any submodule executed) against disk & `current`."""
    import hashlib
    for pkg_name in _SHARED_PKG_NAMES:
        pkg = sys.modules.get(pkg_name)
        pkg_snap = getattr(pkg, '_IMPORT_SOURCE_SNAPSHOT', None)
        if not isinstance(pkg_snap, dict):
            continue
        for p, expected in pkg_snap.items():
            rel = p.relative_to(base_dir).as_posix() if p.is_relative_to(base_dir) else str(p)
            if p.is_symlink() or not p.is_file():
                raise RuntimeError(
                    f'shared engine source {rel} was removed from disk since {pkg_name} was imported; restart process'
                )
            disk_hash = current[p] if p in current else hashlib.sha256(p.read_bytes()).hexdigest()
            if disk_hash != expected:
                raise RuntimeError(
                    f'shared engine source {rel} changed on disk since {pkg_name} was imported; restart process'
                )
        pkg_file = getattr(pkg, '__file__', None)
        if pkg_file:
            pkg_dir = Path(pkg_file).resolve().parent
            for p in current:
                if p.is_relative_to(pkg_dir) and p not in pkg_snap:
                    rel = p.relative_to(base_dir).as_posix() if p.is_relative_to(base_dir) else str(p)
                    raise RuntimeError(
                        f'shared engine source {rel} appeared on disk since {pkg_name} was imported; restart process'
                    )


def _snapshot_shared(base_dir):
    import hashlib
    snap = {}
    for pat in SHARED_SOURCES:
        if '*' in pat or '?' in pat:
            matches = sorted(base_dir.glob(pat))
            if not matches:
                raise RuntimeError(f'shared engine source glob {pat!r} matched no files under {base_dir}')
        else:
            f = base_dir / pat
            if f.is_symlink() or not f.is_file():
                raise RuntimeError(f'missing shared engine source {pat} under {base_dir}; restart process')
            matches = [f]
        for f in matches:
            if f.is_symlink() or not f.is_file():
                raise RuntimeError(f'shared engine source {f} is missing or a symlink; restart process')
            p = f.resolve()
            snap[p] = hashlib.sha256(p.read_bytes()).hexdigest()
    return snap


try:
    _LOADED_SHARED_SNAPSHOT = _snapshot_shared(_IMPORT_ROOT)
    _verify_package_import_snapshots(_IMPORT_ROOT, _LOADED_SHARED_SNAPSHOT)
    _verify_shared_bytecode(_IMPORT_ROOT, _LOADED_SHARED_SNAPSHOT)
    _verify_loaded_shared_constants(_IMPORT_ROOT, _LOADED_SHARED_SNAPSHOT)
    _IMPORT_BYTECODE_ERROR = None
except RuntimeError as _exc:
    _LOADED_SHARED_SNAPSHOT = {}
    _IMPORT_BYTECODE_ERROR = str(_exc)


def _verify_loaded_shared():
    """Raise if any shared engine source file or loaded bytecode in the active checkout disagrees with disk."""
    if _IMPORT_BYTECODE_ERROR is not None:
        raise RuntimeError(_IMPORT_BYTECODE_ERROR)
    current = _snapshot_shared(_IMPORT_ROOT)
    if set(current) != set(_LOADED_SHARED_SNAPSHOT):
        raise RuntimeError('shared engine source inventory changed on disk since process import; restart process')
    for p, expected in _LOADED_SHARED_SNAPSHOT.items():
        if current.get(p) != expected:
            rel = p.relative_to(_IMPORT_ROOT).as_posix()
            raise RuntimeError(f'shared engine source {rel} changed on disk since process import; restart process')
    _verify_package_import_snapshots(_IMPORT_ROOT, current)
    _verify_shared_bytecode(_IMPORT_ROOT, current)


def code_digest(trader=None, *, pref_model=None, entry_module=None, root=None):
    """SHA-256 over the shared pure-stock base plus the target trader's study & preference asset (or all registered)."""
    import hashlib
    default_root = ROOT.resolve()
    trader_root = default_root if root is None else Path(root).resolve()
    # Shared engine code is ALWAYS executed from the active process's default_root, never an unexecuted checkout copy.
    shared_root = default_root
    if shared_root == _IMPORT_ROOT:
        _verify_loaded_shared()
    h = hashlib.sha256()
    seen = set()

    def _feed(base_dir, files, tag_prefix=''):
        for f in files:
            if not f.is_file():
                continue
            rel = tag_prefix + f.resolve().relative_to(base_dir).as_posix()
            if rel in seen:
                continue
            seen.add(rel)
            h.update(rel.encode())
            h.update(f.read_bytes())

    if trader:
        from . import preference as P
        base_id = trader.split('@')[0]
        reports_dir = trader_root / 'studies' / base_id / 'reports'
        if entry_module:
            entry_mods = (entry_module,)
        else:
            entry_mods = ('replicate', 'legacy') if base_id == 'martin_luk' else ('replicate',)
        shared_files = []
        for pat in SHARED_SOURCES:
            if '*' in pat or '?' in pat:
                shared_files.extend(sorted(shared_root.glob(pat)))
            else:
                shared_files.append(shared_root / pat)
        _feed(shared_root, shared_files)
        if trader_root != default_root:
            h.update(b'alt_checkout:' + trader_root.as_posix().encode())
        trader_files = list(P.trader_module_closure(trader_root, base_id, entry_mods))
        trader_files.append(P.resolve_pref_path(reports_dir, 'v5_preference.json'))
        if isinstance(pref_model, str) and pref_model:
            trader_files.append(P.resolve_pref_path(reports_dir, pref_model))
        _feed(trader_root, trader_files)
    else:
        all_files = []
        for pat in SOURCES:
            if '*' in pat or '?' in pat:
                all_files.extend(sorted(default_root.glob(pat)))
            else:
                all_files.append(default_root / pat)
        _feed(default_root, all_files)
    return h.hexdigest()


def config_digest(cfg):
    import hashlib
    return hashlib.sha256(json.dumps(cfg, sort_keys=True, default=str).encode()).hexdigest()


def exact_ledger(st, A, tr):
    """His exact-dated longs inside the window: all of them, those on our panel (ticker and day found), and those
    the system actually bought; the rest are listed with the reason."""
    from . import fidelity as F
    inside = [t for t in st.trades() if t.side == 'long' and t.precision == 'exact'
              and panels.WINDOW[0] <= t.entry_date <= panels.WINDOW[1]]
    loc = F.locate(inside, A['days'], A['codes'], prefix=study.PREFIX.get(A['market'], ''), has=A['has'])[0]
    found = {x[0].id for x in loc}
    return dict(all=len(inside), on_panel=len(loc), bought=study.bought(A, tr, loc),
                missing=sorted({t.ticker for t in inside if t.id not in found}))


def metrics(curve, days, tr, entries, d0, d1):
    """The comparison's own definitions (one place, the same for everybody):
    total / by_year   equity at the last close (open positions valued there, not liquidated) over 1
    cagr              (1 + total) ** (365.25 / calendar days from the first to the last trading day) - 1
    maxdd             largest fall from the running peak, the starting equity 1 included
    trade statistics  closed trades only ('end' rows are positions still open at the last close: open_at_end)
    win / avg         ret = trade cash result / initial position value; win is ret > 0
    payoff            avg win / -avg loss of closed trades
    hold days         sessions from the entry close to the exit (entry day 0)
    pnl_top10         share of the gross profit (positive pnl, open positions valued) made by the top tenth of all
                      trades by pnl: the account's concentration
    stop_width        median initial stop distance of all trades
    entry_weight      first fill value / equity at the previous close (adds not included)
    open_mean         positions held at each close, averaged over the window's sessions
    candidates_day    median entries offered to the engine per window session (before the engine's daily cap)"""
    from datetime import date
    n = len(curve)
    cl = [t for t in tr if t['why'] != 'end']
    ret = np.array([t['ret'] for t in cl]) if cl else np.zeros(0)
    win = ret > 0
    span = (date.fromisoformat(str(days[-1])) - date.fromisoformat(str(days[0]))).days or 1
    years = span / 365.25
    peak = np.maximum.accumulate(np.concatenate([[1.0], curve]))[1:]
    by_year = {}
    for y in sorted({str(d)[:4] for d in days}):
        idx = [i for i, d in enumerate(days) if str(d)[:4] == y]
        base = curve[idx[0] - 1] if idx[0] > 0 else 1.0
        by_year[y] = float(curve[idx[-1]] / base - 1)
    di = {str(d): i for i, d in enumerate(days)}
    open_ = np.zeros(n)
    weights = []
    for t in tr:
        i0 = di[t['entry']]
        i1 = n if t['why'] == 'end' else di[t['exit']]
        open_[i0:i1] += 1
        ex = t.get('executions') or []
        if ex:
            weights.append(ex[0]['shares'] * ex[0]['price'] / (curve[i0 - 1] if i0 > 0 else 1.0))
    pnl = np.sort([t['pnl'] for t in tr])[::-1]
    gross = pnl[pnl > 0].sum()
    k = max(1, len(pnl) // 10)
    hold = lambda sel: [t['days'] for t, w in zip(cl, win) if w == sel]
    return dict(total=float(curve[-1] - 1), cagr=float(curve[-1] ** (1 / years) - 1),
                maxdd=float(np.max(1 - curve / peak)), by_year=by_year,
                trades=len(cl), open_at_end=len(tr) - len(cl), per_year=len(cl) / years,
                win=float(win.mean()) if len(ret) else None,
                avg_win=float(ret[win].mean()) if win.any() else None,
                avg_loss=float(ret[~win].mean()) if (~win).any() else None,
                payoff=float(ret[win].mean() / -ret[~win].mean()) if win.any() and (~win).any()
                and ret[~win].mean() < 0 else None,
                days_win=float(np.mean(hold(True))) if win.any() else None,
                days_loss=float(np.mean(hold(False))) if (~win).any() else None,
                median_days_win=float(np.median(hold(True))) if win.any() else None,
                pnl_top10=float(pnl[:k][pnl[:k] > 0].sum() / gross) if gross > 0 else None,
                stop_width=float(np.median([t['risk_pct'] for t in tr])) if tr else None,
                entry_weight=float(np.mean(weights)) if weights else None, open_mean=float(open_.mean()),
                candidates_day=float(np.median([len(entries[d]) for d in range(d0, d1)])))


def native_short_only(A, built):
    """A natively two-sided study (not wrapped by shorts.LongShort: its own build reads cfg['short']): the short entries
    of that same build, its rules, and the union of the short kinds' own pools (the long pool when it has none)."""
    entries, rules, pool = built
    only = [[e for e in lst if e[2] < 0] for lst in entries]
    kinds = {e[5] for lst in only for e in lst}
    pools = A.get('kind_pools') or {}
    spool = np.zeros_like(pool, dtype=bool)
    for kind in kinds:
        spool |= np.asarray(pools.get(kind, pool), dtype=bool)
    return only, rules, spool


def short_columns(st, A, cfg, tr, days, d0, d1, draws, seed, built=None):
    """Long-short columns: the run's long and short sides, and (with a short side, US only) the short-only account
    of the same system with its same-pool random-short placebo.  Without a short side: no_short; outside the US:
    not_applicable (docs/TRADER_PROTOCOL_CN.md section 5).  built = (entries, rules, pool) of the run: a natively
    two-sided study's short-only account comes from it (native_short_only), never from a LongShort wrapper that
    would take cfg['short'] away from its own build."""
    from . import shorts as SH
    out = dict(long=SH.side_stats(tr, 1), short=SH.side_stats(tr, -1))
    if not cfg.get('short'):
        out['status'] = 'no_short'
        return out
    if A['market'] != 'us':
        out['status'] = 'not_applicable'
        return out
    out['status'] = 'long_short'
    native = not isinstance(st, SH.LongShort) and 'short' in cfg.get('sides', ())
    if native and built is None:
        entries, rules, _, pool = st.build(A, cfg)
        built = entries, rules, pool
    se, rules, spool = native_short_only(A, built) if native else SH.wrap(st).short_only(A, cfg)
    curve, _, trs = SH.run(st if native else SH.wrap(st), A, se, rules, spool)
    m = metrics(curve, days, trs, se, d0, d1)
    px, ema = st.px(A), st.ema_inputs(A, spool, rules)
    m['placebo'] = Y.placebo_rank(px, ema, rules, se, *panels.WINDOW, spool, draws=draws, seed=seed)
    out['short_only'] = m
    return out


def one(name, st, cfg, market, src, draws=DRAWS, seed=1):
    from studies import trader_data as TD
    from . import systems as SY
    if TD.resolve_mode() != 'frozen':
        raise SystemExit('comparisons run on the frozen release: unset TRADER_DATA_MODE')
    trader_id = (getattr(st, 'id', '') or getattr(getattr(st, 'base', None), 'id', '') or name).split('@')[0]
    origin_root = SY.study_origin_root(st)
    with SY.source_only_trader(trader_id, root=origin_root):
        st = SY.ensure_fresh_study(st)
        return _one_impl(name, st, cfg, market, src, draws=draws, seed=seed)


def _one_impl(name, st, cfg, market, src, draws=DRAWS, seed=1):
    t0 = time.time()
    A = st.arrays(market)
    entries, rules, mask, pool = st.build(A, cfg)
    track = {}
    res, tr = st.run(A, entries, panels.WINDOW, pool, rules, placebo=0, audit=True, track=track)
    curve = res['_curve']
    px, ema = st.px(A), st.ema_inputs(A, pool, rules)
    placebo = Y.placebo_rank(px, ema, rules, entries, *panels.WINDOW, pool, draws=draws, seed=seed)
    d0 = int(np.searchsorted(A['days'], panels.WINDOW[0]))
    d1 = int(np.searchsorted(A['days'], panels.WINDOW[1], side='right'))
    days = A['days'][d0:d1]
    out = metrics(curve, days, tr, entries, d0, d1)
    out['human'] = H.humanized(tr, track, days)       # the hard limits of human-sized trading, as measured
    years = sorted(out['by_year'])
    out.update(placebo=placebo, ew=ew_bench(A, panels.WINDOW),
               ew_by_year={y: ew_bench(A, (f'{y}-01-01', f'{y}-12-31')) for y in years})
    if market == st.home[0] and st.ledger is not None and st.ledger.exists():
        out['exact'] = exact_ledger(st, A, tr)
    out['sides'] = short_columns(st, A, cfg, tr, days, d0, d1, draws, seed, built=(entries, rules, pool))
    by_code = {}
    for t in tr:
        n, p = by_code.get(t['code'], (0, 0.0))
        by_code[t['code']] = (n + 1, p + t['pnl'])
    out['by_code'] = {c: [n, round(p, 9)] for c, (n, p) in sorted(by_code.items())}   # trades, pnl (equity units)
    pin = panels.pinned()
    span = [str(days[0]), str(days[-1])] if len(curve) == len(days) else ['?', '?']
    from . import systems as SY
    full_tagged = dict(A, _study_load_key=SY.study_load_key(st)) if isinstance(A, dict) else A
    checks = dict(data=G.check_data(panels.TAG, A.get('digest'), span, pin['tag'], pin['markets'].get(market),
                                    panels.WINDOW, A['days']),
                  win_rate=G.check_win(tr, G.max_win_for(getattr(st, 'id', name), name)), fills=G.check_fills(A, tr),
                  lookahead=G.check_lookahead(st, cfg, market, full=full_tagged))
    out['gate'] = G.verdict(checks)
    trader_key = getattr(st, 'id', name)
    pref_model = cfg.get('pref_model') if isinstance(cfg, dict) else None
    _, orig_mod, orig_root = SY.study_origin(st)
    out['run'] = dict(source=src, config=cfg, config_digest=config_digest(cfg), data=panels.TAG,
                      data_digest=A.get('digest'), window=list(panels.WINDOW), span=span, placebo_seed=seed,
                      draws=draws,
                      code_digest=code_digest(trader_key, pref_model=pref_model, entry_module=orig_mod, root=orig_root),
                      numpy=np.__version__, seconds=round(time.time() - t0))
    print(name, market, f"total {out['total']:+.3f} dd {out['maxdd']:.2f} win {out['win']} rank "
          f"{out['placebo']['rank']:.2f} ew {out['ew']:+.3f} gate {out['gate']['ok']}",
          {k: v['ok'] for k, v in checks.items()}, f"{out['run']['seconds']}s", flush=True)
    del A, entries, mask, pool, tr
    gc.collect()
    return out


def run(names=None, markets=MARKETS):
    """Markets outer, traders inner.  Each trader x market record carries its own configuration, data digest, code
    digest and seed; a partial rerun merges only into records of the same configuration and code, otherwise the
    trader's other markets are dropped (rerun them) so one table never mixes versions."""
    path = OUT / f'compare{SUFFIX}.json'
    res = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    res['_meta'] = dict(data=panels.TAG, window=list(panels.WINDOW), draws=DRAWS, gate=dict(
        max_win=G.MAX_WIN, min_trades=G.MIN_TRADES, cuts=G.CUTS))
    from . import systems
    registered = systems.board(versions=True)
    for m in markets:
        for system in registered:
            name = system.id
            if names and name not in names and system.trader not in names:
                continue
            if m not in system.markets:            # no longer admitted there: its old record goes (other
                stale = res.get(name, {}).get('markets', {})     # registered versions keep their own rows)
                if m in stale:
                    del stale[m]
                    OUT.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps(res, indent=1, default=float, ensure_ascii=False), encoding='utf-8')
                continue
            st, cfg = system.study, system.config_for(m)
            _, orig_mod, orig_root = systems.study_origin(st)
            row = res.setdefault(name, {})
            row.update(name=st.name, his=st.his, his_behaviour=st.his_behaviour)
            kept = {}
            for other, record in row.get('markets', {}).items():
                if other == m or other not in system.markets:
                    continue
                other_cfg = system.config_for(other)
                run_meta = record.get('run', {})
                if run_meta.get('config_digest') != config_digest(other_cfg):
                    continue
                code = code_digest(system.trader or name, pref_model=other_cfg.get('pref_model'),
                                   entry_module=orig_mod, root=orig_root)
                if run_meta.get('code_digest') == code:
                    kept[other] = record
            row['markets'] = {**kept, m: one(name, st, cfg, m, system.label)}
            OUT.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(res, indent=1, default=float, ensure_ascii=False), encoding='utf-8')
    render(res)
    return res


def pct(x, f='{:+.0%}'):
    return '—' if x is None else f.format(x)


def num(x, f='{:.1f}'):
    return '—' if x is None else f.format(x)


def his_rows(his, hb):
    """His published numbers per year (win rate derived from wins / losses when that is what he gave)."""
    rows = []
    for y, v in (his or {}).items():
        w = v.get('win')
        if w is None and v.get('wins') is not None and v.get('losses') is not None:
            w = v['wins'] / (v['wins'] + v['losses'])
        rows.append((y, v.get('ret'), w, v.get('avg_win'), v.get('avg_loss'), v.get('days_win'), v.get('days_loss')))
    if not rows and hb:
        rows.append(('—', None, hb.get('win'), hb.get('avg_win'), hb.get('avg_loss'), hb.get('days_win'),
                     hb.get('days_loss')))
    return rows


def render(res=None):
    res = res or json.loads((OUT / f'compare{SUFFIX}.json').read_text(encoding='utf-8'))
    meta = res['_meta']
    from .systems import STRATEGY
    names = [k for k in res if k in STRATEGY]
    years = sorted({y for k in names for m in res[k]['markets'].values() for y in m['by_year']})
    L = ['# 交易员横向比对（统一数据层）', '',
         f"数据 `{meta['data']}`，评测区间 {meta['window'][0]} → {meta['window'][1]}（各市场相同，2023 年只作指标暖机），"
         f"同一引擎、成本、安慰剂（{meta['draws']} 次，种子固定）与基准。全部是样本内：各人的配置是在研究数据上逐轮选出的。"
         '由 `python -m studies.trader_replication.compare` 生成，不手改；每格结果在 compare.json 里带着自己的配置、'
         '数据摘要和代码指纹。指标定义见 `compare.metrics` 的说明。', '',
         f"门禁（工程检查，与策略无关）：读入的面板就是固定的数据集（摘要）、净值覆盖整个评测区间；截到 "
         f"{' / '.join(meta['gate']['cuts'])} 的面板与全量面板在截止日以前喂给引擎的一切（入场的全部字段与顺序、账户规则、"
         f"规则读取的数组、安慰剂股票池）相同（不看未来）；每笔都有成交记录且成交价在当日最低—最高价之间；已平仓胜率不超过 "
         f"{meta['gate']['max_win']:.0%}（不足 {meta['gate']['min_trades']} 笔记为未检查）。门禁只说明结果可以拿来评价，"
         '好坏由人对照下表和本人公开成绩判断。', '',
         '口径：收益按最后一个收盘估值（未平仓不清算）；交易统计只算已平仓，期末未平的另列；年化按日历天数；最大回撤含起始净值；'
         '“利润集中度”是盈利最多的前 10% 笔占全部盈利（按金额）；“候选 / 天”是评测区间内每天交给引擎的入场数中位（Martin 在'
         '交给引擎前已按每天笔数截断，其余人由引擎按成功开仓数限制）；等权持有不扣成本；安慰剂从各人自己的股票池（前一天收盘确定）'
         '随机换股，同一天、同样止损宽度和账户规则。', '']
    for m in MARKETS:
        if not any(m in res[k]['markets'] for k in names):
            continue
        L += [f'## {dict(us="美股", hk="港股", cn="A 股")[m]}', '']
        head = ['交易员', '配置', '门禁', '全段', '年化', '最大回撤'] + [f'{y}' for y in years] + \
               ['等权持有', '安慰剂中位 / 排位', '已平仓笔数（期末未平）', '笔数 / 年', '胜率', '平均赚 / 亏', '盈亏比',
                '赢家持有（中位天）', '利润集中度', '止损宽度中位', '单笔仓位', '同时持仓', '候选 / 天']
        L += ['| ' + ' | '.join(head) + ' |', '|' + '---|' * len(head)]
        for k in names:
            r = res[k]['markets'].get(m)
            if not r:
                continue
            g = r['gate']
            fails = [lab for c, lab in (('data', '数据'), ('lookahead', '不看未来'), ('fills', '成交价'),
                                        ('win_rate', '胜率')) if not g[c]['ok']]
            gate = ('通过' if g['ok'] else '不过：' + '、'.join(fails)) + \
                   ('（胜率未检查）' if g['win_rate'].get('status') == 'unchecked' else '')
            cells = [res[k]['name'], r['run']['source'], gate,
                     pct(r['total']), pct(r['cagr']), pct(r['maxdd'], '{:.0%}')] + \
                    [pct(r['by_year'].get(y)) for y in years] + \
                    [pct(r['ew']), f"{pct(r['placebo']['median'])} / {r['placebo']['rank']:.2f}",
                     f"{r['trades']}（{r['open_at_end']}）", num(r['per_year'], '{:.0f}'), pct(r['win'], '{:.0%}'),
                     f"{pct(r['avg_win'])} / {pct(r['avg_loss'])}", num(r['payoff']),
                     num(r['median_days_win'], '{:.0f}'), pct(r['pnl_top10'], '{:.0%}'),
                     pct(r['stop_width'], '{:.1%}'), pct(r['entry_weight'], '{:.0%}'), num(r['open_mean']),
                     num(r['candidates_day'], '{:.0f}')]
            L.append('| ' + ' | '.join(cells) + ' |')
        L.append('')
        L += [f'人性化（{dict(us="美股", hk="港股", cn="A 股")[m]}）：硬约束为总敞口 ≤ {H.LIMITS["gross"]:.0%}（不产生融资利息）、'
              f'同时持仓 ≤ {H.LIMITS["max_open"]} 只、每天新开 ≤ {H.LIMITS["max_new"]} 笔、每年开仓 ≤ {H.LIMITS["max_year"]} 笔、'
              f'单只 ≤ {H.LIMITS["max_position"]:.0%}、卖出当天不买回（`human.py`，reports/HUMAN_SIZING_CN.md）。', '',
              '| 交易员 | 配置 | 最大同时持仓 | 平均同时持仓 | 最大总敞口 | 每天最多新开 | 每年开仓（最多的一年） | 融资利息 | 当天买回 | 满足硬约束 |',
              '|---|---|---|---|---|---|---|---|---|---|']
        for k in names:
            r = res[k]['markets'].get(m)
            if not r or 'human' not in r:
                continue
            hm = r['human']
            L.append('| ' + ' | '.join([res[k]['name'], r['run']['source'], str(hm['max_open']), num(hm['mean_open']),
                                         pct(hm['max_gross'], '{:.0%}'), str(hm['max_new_day']), str(hm['max_year']),
                                         f"{hm['margin']:.3f}", str(hm['rebuy']), '是' if hm['ok'] else '否']) + ' |')
        L.append('')
    L += ['## 多空：多空合计与只做空', '',
          '多空合计就是上表的账户（登记版本带空头时）；只做空是同一系统去掉多头、只留空单的账户，安慰剂为同池随机做空（同一天、'
          '同样止损宽度）。空头只在美股研究，港股、A 股“不适用”（港股只有指定证券能沽空、A 股融券受限）；口径见 '
          'docs/TRADER_PROTOCOL_CN.md 第 5 节。', '',
          '| 交易员 | 市场 | 配置 | 多空合计 | 合计回撤 | 多头已平仓 / 胜率 | 空头已平仓 / 胜率 | 空单盈亏 | 只做空 全段 / 回撤 | '
          '只做空 安慰剂中位 / 排位 |', '|---|---|---|---|---|---|---|---|---|---|']
    for m in MARKETS:
        for k in names:
            r = res[k]['markets'].get(m)
            if not r or 'sides' not in r:
                continue
            sd = r['sides']
            lo, sh = sd['long'], sd['short']
            status = sd.get('status')
            if status == 'long_short':
                so = sd['short_only']
                tail = [f"{pct(sh['win'], '{:.0%}')}", f"{sh['pnl']:+.2f}",
                        f"{pct(so['total'])} / {pct(so['maxdd'], '{:.0%}')}",
                        f"{pct(so['placebo']['median'])} / {so['placebo']['rank']:.2f}"]
                both = pct(r['total'])
                shorts = f"{sh['trades']} / {pct(sh['win'], '{:.0%}')}"
            else:
                word = '不做空' if status == 'no_short' else '不适用'
                both, shorts, tail = word, '—', ['—'] * 4
            L.append('| ' + ' | '.join([res[k]['name'], dict(us='美股', hk='港股', cn='A 股')[m], r['run']['source'],
                                         both, pct(r['maxdd'], '{:.0%}'),
                                         f"{lo['trades']} / {pct(lo['win'], '{:.0%}')}", shorts] + tail[1:]) + ' |')
    L += ['', '## 本人公开成绩（供对照，口径与区间可能和上表不同）', '',
          '| 交易员 | 年份 | 收益 | 胜率 | 平均赚 / 亏 | 赢家 / 输家持有天数 |', '|---|---|---|---|---|---|']
    for k in names:
        rows = his_rows(res[k]['his'], res[k]['his_behaviour']) or [('数据期内无',) + (None,) * 6]
        for y, ret, w, aw, al, dw, dl in rows:
            L.append('| ' + ' | '.join([res[k]['name'], y, pct(ret), pct(w, '{:.0%}'), f'{pct(aw)} / {pct(al)}',
                                         f'{num(dw)} / {num(dl)}']) + ' |')
    L += ['', '## 美股：他 exact 日期的交易', '',
          '| 交易员 | 区间内全部 | 数据里能找到 | 系统实际买到 | 找不到的票 |', '|---|---|---|---|---|']
    for k in names:
        e = res[k]['markets'].get('us', {}).get('exact')
        if e:
            L.append(f"| {res[k]['name']} | {e['all']} | {e['on_panel']} | {e['bought']} | "
                     f"{'、'.join(e['missing']) or '—'} |")
    L += ['', '## 策略要点（各人当前带入的配置）', '', '| 交易员 | 配置 | 选股与形态 | 入场与止损 | 离场 | 仓位与市况 |',
          '|---|---|---|---|---|---|']
    for k in names:
        src, *parts = STRATEGY[k]
        runs = {r['run']['source'] for r in res[k]['markets'].values()}
        if runs != {src}:
            parts = ['（配置已变，要点待更新）'] * 4
        L.append('| ' + ' | '.join([res[k]['name'], '、'.join(sorted(runs))] + parts) + ' |')
    L += ['', '## 门禁明细与版本', '']
    for k in names:
        for m, r in res[k]['markets'].items():
            g = r['gate']
            bad = []
            if not g['data']['ok']:
                bad.append('数据：' + '；'.join(g['data']['why']))
            if not g['lookahead']['ok']:
                bad.append('不看未来：' + '；'.join(f"{c['cut']} {'、'.join(c['diff'])}" for c in g['lookahead']['cuts']
                                               if not c['ok']))
            if not g['fills']['ok']:
                bad.append(f"成交价：{g['fills']['n_bad']} 处问题，例 {g['fills']['bad'][:2]}")
            if not g['win_rate']['ok']:
                w = g['win_rate']
                bad.append(f"胜率 {w['win']:.1%} > {w['max_win']:.0%}（{w['trades']} 笔已平仓）" if w['win'] is not None
                           else f"胜率：{w['note']}")
            run_ = r['run']
            L.append(f"- {res[k]['name']} {m}：" + ('通过' if not bad else '；'.join(bad)) +
                     f"（配置 {run_['config_digest'][:8]}，数据 {str(run_['data_digest'])[:8]}，代码 {run_['code_digest'][:8]}，"
                     f"numpy {run_['numpy']}）")
    (OUT / f'COMPARISON{SUFFIX}_CN.md').write_text('\n'.join(L) + '\n', encoding='utf-8')


def versions(a='trader-data-v1', b='trader-data-v2'):
    """How a looser list (version b) changes each trader x market against version a: returns, trades, win rate,
    placebo, and the trades and profit on the names only b holds."""
    load = lambda t: json.loads((OUT / f"compare{'' if t == panels.DEFAULT else '_' + t.replace('trader-data-', '')}.json")
                                .read_text(encoding='utf-8'))
    ra, rb = load(a), load(b)
    lists = {t: {m: {s['code'] for s in json.loads((ROOT / 'data' / t / m / 'universe.json').read_text(
        encoding='utf-8'))['stocks']} for m in ('us', 'hk')} for t in (a, b)}
    L = [f'# 名单放宽的影响：{a} → {b}', '',
         f'{a}：美股 {len(lists[a]["us"])} 只、港股 {len(lists[a]["hk"])} 只；{b}：美股 {len(lists[b]["us"])} 只、'
         f'港股 {len(lists[b]["hk"])} 只（名单规则见 docs/DATA.md）。同一配置、区间、引擎；“新增名单上的交易”是 {b} '
         '里只有它才有的股票上的交易，盈亏按起始资金 1 计。由 `python -m studies.trader_replication.compare versions` 生成。', '']
    for m in ('us', 'hk'):
        L += [f'## {dict(us="美股", hk="港股")[m]}', '',
              '| 交易员 | 全段 a → b | 分年 a | 分年 b | 已平仓笔数 a → b | 胜率 a → b | 安慰剂排位 a → b | 门禁 a / b | '
              '新增名单上的交易（笔 / 盈亏） |', '|---|---|---|---|---|---|---|---|---|']
        new = lists[b][m] - lists[a][m]
        for k in [x for x in ra if not x.startswith('_')]:
            x, y = ra[k]['markets'].get(m), rb.get(k, {}).get('markets', {}).get(m)
            if not x or not y:
                continue
            yrs = lambda r: ' '.join(f"{pct(v)}" for _, v in sorted(r['by_year'].items()))
            add = [v for c, v in y.get('by_code', {}).items() if c in new]
            L.append('| ' + ' | '.join([
                ra[k]['name'], f"{pct(x['total'])} → {pct(y['total'])}", yrs(x), yrs(y),
                f"{x['trades']} → {y['trades']}", f"{pct(x['win'], '{:.1%}')} → {pct(y['win'], '{:.1%}')}",
                f"{x['placebo']['rank']:.2f} → {y['placebo']['rank']:.2f}",
                f"{'过' if x['gate']['ok'] else '不过'} / {'过' if y['gate']['ok'] else '不过'}",
                f"{sum(n for n, _ in add)} / {sum(p for _, p in add):+.2f}"]) + ' |')
        L.append('')
    (OUT / 'VERSIONS_CN.md').write_text('\n'.join(L) + '\n', encoding='utf-8')


if __name__ == '__main__':
    if sys.argv[1] == 'run':                     # run [us,hk,cn] [trader ...]
        args = sys.argv[2:]
        ms = tuple(args.pop(0).split(',')) if args and set(args[0].split(',')) <= set(MARKETS) else MARKETS
        run(args or None, ms)
    elif sys.argv[1] == 'render':
        render()
    elif sys.argv[1] == 'versions':                # versions [a b]
        versions(*sys.argv[2:4])
    else:
        raise SystemExit(__doc__)
