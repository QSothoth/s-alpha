#!/usr/bin/env python3
"""Trader base lint (L1-L15): the shared base offers the abilities, a trader's replication only sets parameters and
switches.  Standard library only (git hook, system python3), milliseconds; a repository without studies/ passes.

    python3 scripts/lint_trader_base.py [--json] [--rule L5]     # exit 1 on any violation not in the debt
    python3 scripts/lint_trader_base.py --write-debt-shrink        # drop or lower debt entries that no longer apply

Historical gaps live in scripts/trader_base_debt.json and may only shrink: new code and every upgraded configuration
must pass every rule.  When the base cannot express a trader, ask the user first, then extend
studies/trader_replication with a parameter or switch -- never private logic in studies/<trader>/ and never a branch
on a trader's id in the shared engine.

    L1  a trader outside the debt: replicate.py is declarative (imports, literal settings, a thin subclass of the
        shared Study / SetupStudy / BurstStudy without def, STUDY = ..., the __main__ call); no other .py but tests/
    L2  traders in the debt: their replicate.py methods, effective lines and .py files only shrink
    L3  shared engine modules hold no trader id literal (no per-trader branch)
    L4  a board trader's signature channels (TRADER_PROFILE mechanisms marked "signature") stay on, unless waived
    L5  no ticket lists, no hints.tickets / hints.dates, no same-session ranking keys, light bounded preference JSON
    L6  selection, fit and preference fits end by 2025-12-31 (the 2026 holdout)
    L7  daily bars only: no intraday / option fields, entry_day_stop=False, board_run, private binary caches, schedulers
    L8  board configurations within contract/hard_lines.py (position, open names, daily cap, gross caps, win rate)
    L9  rule_opts keys are engine fields; the profile's active mechanisms and the configuration agree both ways
    L10 the default board is stock-only on the shared engine (instrument 'stock', board_run None)
    L11 a board trader with dated trades ranks by his fitted preference, with no threshold above the fit's own
    L12 a board configuration declares a market / sector / stage switch, or the profile waives it by his words
    L13 no data or cache in git: no binary data files, no CSV but small ledgers, nothing over 500 KB
    L14 imports: the standard library and requirements.lock only (no heavy libraries)
    L15 a board configuration comes with its profile, sources, evidence and existing provenance files
"""
from __future__ import annotations

import argparse
import ast
import csv
import copy
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import deque
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEBT = Path(__file__).with_name('trader_base_debt.json')
DEBT_PATH = 'scripts/trader_base_debt.json'
PRINCIPLE = ('先向用户确认；再增强公共底座 studies/trader_replication 的能力并以参数/开关暴露；'
             '不在单交易员目录私写策略逻辑，不在公共引擎按人名特判')
RULES = tuple(f'L{i}' for i in range(1, 16))
HOLDOUT_START = '2026-01-01'
SELECTION_END = '2025-12-31'
ENGINE = ('system', 'execution', 'allocation', 'exposure', 'study', 'shorts', 'regime', 'features')
BOARD_FUNCS = ('primary_us', 'all_', 'new_styles')
PUBLIC_STUDIES = ('Study', 'SetupStudy', 'BurstStudy')
MAX_PREF_BYTES = 50_000                     # onboard.MAX_PREF_BYTES
MAX_FILE_BYTES = 500 * 1024
MAX_LEDGER_BYTES = 50 * 1024
DATA_SUFFIXES = ('.csv', '.parquet', '.feather', '.zip', '.tar.gz', '.tgz', '.db', '.sqlite', '.sqlite3', '.npz',
                 '.npy', '.pkl', '.pickle')
LEDGER = re.compile(r'^studies/([^/]+)/notes/trades[^/]*\.csv$')
INTRADAY = ('minute', 'minutes', 'hourly', 'load_hourly', 'hourly_dataset', 'intraday_bars', 'bars_1m', 'bars_5m')
DERIVATIVE = ('iv', 'implied_vol', 'option_volume', 'call_volume', 'put_volume', 'option_open_interest',
              'open_interest', 'option_chain')
PRIVATE_PATHS = ('martin-luk-', '-etf-', '.npz', '.npy', '.pkl', '.pickle')
SCHEDULERS = ('sched', 'schedule', 'apscheduler', 'crontab', 'celery')
SAME_SESSION_RANK = ('rvol',)
HEAVY = ('torch', 'sklearn', 'scipy', 'xgboost', 'lightgbm', 'tensorflow', 'statsmodels', 'keras', 'catboost',
         'jax', 'numba', 'polars', 'pyarrow')
LOCK_IMPORTS = {'futu-api': ('futu',), 'numpy': ('numpy',), 'pandas': ('pandas',), 'protobuf': ('google',),
                'pycryptodome': ('Crypto',), 'python-dateutil': ('dateutil',), 'simplejson': ('simplejson',),
                'six': ('six',)}
REGIME_KEYS = ('filter', 'etf_tier', 'etf_stage', 'regime', 'risk_scale', 'gate', 'index_source')
REGIME_EXPOSURE = ('index', 'index_gross', 'gate')
OFF = ('', None, False)


@dataclass
class Violation:
    rule: str
    path: str
    line: int
    what: str
    fix: str
    key: str

    def text(self):
        return f'{self.path}:{self.line} [{self.rule}] {self.what} — {self.fix}'


# ----- the repository, read once -----
class Index:
    """One Git index listing. Subsequent metadata and content reads address its immutable object IDs."""

    def __init__(self, root):
        self.git = ['git', '-C', str(root)]
        self.entries = {}
        listing = subprocess.check_output([*self.git, 'ls-files', '--stage', '-z'])
        for row in listing.rstrip(b'\0').split(b'\0') if listing else ():
            meta, rel = row.split(b'\t', 1)
            mode, oid, stage = meta.split()
            if stage != b'0':
                raise ValueError(f'{os.fsdecode(rel)}: unmerged Git index entry')
            self.entries[os.fsdecode(rel)] = (mode, oid)
        objects = dict.fromkeys(oid for mode, oid in self.entries.values() if mode != b'160000')
        result = subprocess.run([*self.git, 'cat-file', '--batch-check=%(objectname) %(objectsize)'],
                                input=b'\n'.join(objects) + (b'\n' if objects else b''), stdout=subprocess.PIPE,
                                check=True)
        self.sizes = {oid: int(size) for oid, size in (row.split() for row in result.stdout.splitlines())}
        if self.sizes.keys() != objects.keys():
            raise ValueError('incomplete Git index object metadata')

    def __enter__(self):
        self.reader = subprocess.Popen([*self.git, 'cat-file', '--batch'], stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE)
        return self

    def __exit__(self, kind, value, trace):
        self.reader.stdin.close()
        self.reader.stdout.close()
        if self.reader.wait() and kind is None:
            raise ValueError('cannot read Git index objects')

    def regular(self, rel):
        return rel in self.entries and self.entries[rel][0].startswith(b'100')

    def size(self, rel):
        entry = self.entries.get(rel)
        return self.sizes.get(entry[1]) if entry else None

    def read(self, rel):
        if not self.regular(rel):
            if rel in self.entries:
                raise ValueError(f'{rel}: expected a regular staged file')
            return None
        oid = self.entries[rel][1]
        self.reader.stdin.write(oid + b'\n')
        self.reader.stdin.flush()
        header = self.reader.stdout.readline().split()
        size = self.sizes[oid]
        if header != [oid, b'blob', str(size).encode()]:
            raise ValueError(f'{rel}: cannot read staged Git blob')
        value = self.reader.stdout.read(size)
        if len(value) != size or self.reader.stdout.read(1) != b'\n':
            raise ValueError(f'{rel}: incomplete staged Git blob')
        return value


class Context:
    def __init__(self, root, tracked=None, index=None, trees=None):
        self.market = 'us'
        self.root = Path(root)
        self.studies = self.root / 'studies'
        self.engine_dir = self.studies / 'trader_replication'
        self.index = index
        self._files = list(index.entries) if index is not None else None if tracked is None else sorted(filter(None, tracked))
        parsed = {} if trees is None or index is not None else trees
        self._trees = {path: tree for path, (tree, _) in parsed.items()}
        self._nodes = {path: nodes for path, (_, nodes) in parsed.items()}
        self._text, self._json, self._ledgers = {}, {}, {}
        if index is not None:
            self.traders = sorted(rel.split('/')[1] for rel in self._files if rel.startswith('studies/')
                                  and rel.endswith('/replicate.py') and rel.count('/') == 2)
        else:
            self.traders = sorted(q.parent.name for q in self.studies.glob('*/replicate.py'))
        self.extra_engine = ()
        systems = self.parse(self.engine_dir / 'systems.py')
        self.systems_tree = systems
        self.board_markets, self.system_ids = self._board(systems)
        self.board = list(self.board_markets)
        self.configs = {t: self.json(self.studies / t / 'reports' / 'v5_chosen.json') for t in self.traders}
        self.profiles = {t: self.json(self.studies / t / 'notes' / 'TRADER_PROFILE.json') for t in self.traders}

    def read(self, path):
        if self.index is not None:
            return self.index.read(self.rel(path))
        try:
            return path.read_bytes()
        except OSError:
            return None

    def text(self, path):
        if path not in self._text:
            data = self.read(path)
            try:
                self._text[path] = data.decode('utf-8') if data is not None else None
            except UnicodeDecodeError:
                self._text[path] = None
        return self._text[path]

    def json(self, path):
        if path not in self._json:
            try:
                data = json.loads(self.text(path) or 'null')
            except ValueError:
                data = None
            self._json[path] = data if isinstance(data, dict) else None
        return self._json[path]

    def parse(self, path):
        if path not in self._trees:
            text = self.text(path)
            try:
                self._trees[path] = ast.parse(text, filename=str(path)) if text is not None else None
            except (SyntaxError, ValueError):
                self._trees[path] = None
        return self._trees[path]

    def nodes(self, path):
        if path not in self._nodes:
            tree = self.parse(path)
            todo = deque([tree] if tree is not None else ())
            nodes = []
            while todo:
                node = todo.popleft()
                if not isinstance(node, ast.AST):
                    continue
                nodes.append(node)
                for field in node._fields:
                    value = getattr(node, field, None)
                    if type(value) is list:
                        todo.extend(value)
                    elif isinstance(value, ast.AST):
                        todo.append(value)
            self._nodes[path] = nodes
        return self._nodes[path]

    def exists(self, path):
        return self.index.regular(self.rel(path)) if self.index is not None else path.is_file()

    def size(self, rel):
        if self.index is not None:
            return self.index.size(rel)
        try:
            return os.stat(os.path.join(self.root, rel)).st_size
        except OSError:
            return None

    def rel(self, path):
        try:
            return str(Path(path).relative_to(self.root))
        except ValueError:
            return str(path)

    @staticmethod
    def _board(tree):
        if tree is None:
            return {}, set()
        board, ids = {}, set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, 'id', None) == 'System' and node.args \
                    and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                ids.add(node.args[0].value)
        for fn in tree.body:
            if isinstance(fn, ast.FunctionDef) and fn.name in BOARD_FUNCS:
                skip = {id(n) for s in ast.walk(fn) if isinstance(s, ast.If) and _is_versions(s.test)
                        for b in s.body for n in ast.walk(b)}
                for node in ast.walk(fn):
                    if id(node) in skip or not (isinstance(node, ast.Call) and getattr(node.func, 'id', None) == 'System'):
                        continue
                    if node.args and isinstance(node.args[0], ast.Constant):
                        markets = next((kw.value for kw in node.keywords if kw.arg == 'markets'), None)
                        board[node.args[0].value] = (tuple(m.value for m in markets.elts if isinstance(m, ast.Constant))
                                                     if isinstance(markets, (ast.Tuple, ast.List)) else ('us', 'hk', 'cn'))
        return board, ids

    def files(self):
        """Tracked files (the index: staged additions included); outside git, every file but .git."""
        if self._files is None:
            try:
                out = subprocess.run(['git', '-C', str(self.root), 'ls-files', '-z'], capture_output=True, check=True,
                                     timeout=20).stdout
                self._files = [x for x in out.decode('utf-8', 'replace').split('\0') if x]
            except (OSError, subprocess.SubprocessError):
                self._files = [str(p.relative_to(self.root)) for p in self.root.rglob('*')
                               if p.is_file() and '.git' not in p.parts]
        return self._files

    def board_traders(self):
        return [t for t in self.board if t in self.traders]

    def market_views(self):
        """Read local configurations from the same index blobs as the US checks."""
        for market in ('hk', 'cn'):
            view = copy.copy(self)
            view.market = market
            view.board, view.configs, view.profiles = [], {}, {}
            for trader in self.board_traders():
                spec = self.configs.get(trader) or {}
                overrides = spec.get('market_overrides', {})
                profile = self.profiles.get(trader) or {}
                local_claim = any(isinstance(m.get('market_params'), dict) and market in m['market_params']
                                  for m in profile.get('mechanisms', ()))
                selections = spec.get('market_selection_results') or {}
                if not isinstance(overrides, dict) or not isinstance(overrides.get(market, {}), dict):
                    continue
                if market not in self.board_markets[trader] and market not in overrides and market not in selections and not local_claim:
                    continue
                view.board.append(trader)
                cfg = _merge_config(_cfg(self, trader), overrides.get(market, {}))
                view.configs[trader] = dict(spec, chosen_config=cfg)
                view.profiles[trader] = profile
            view.traders = view.board
            if view.board:
                yield view


def _is_versions(test):
    return isinstance(test, ast.Name) and test.id == 'versions'


def _strings(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node


def effective_lines(tree):
    """Lines carrying code: every simple statement's span, the header line of a compound one, no docstrings."""
    lines = set()
    todo = list(tree.body)
    if ast.get_docstring(tree, clean=False) is not None:
        todo = todo[1:]
    compound = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.If, ast.For, ast.While,
                ast.With, ast.Try, ast.AsyncFor, ast.AsyncWith, ast.Match)
    while todo:
        node = todo.pop()
        if not isinstance(node, ast.stmt):
            if isinstance(node, (ast.ExceptHandler, ast.match_case)):
                todo.extend(node.body)
            continue
        if isinstance(node, compound):
            first = min((d.lineno for d in getattr(node, 'decorator_list', ())), default=node.lineno)
            lines.update(range(first, node.lineno + 1))
            for key, children in ast.iter_fields(node):
                if key in ('body', 'orelse', 'handlers', 'finalbody', 'cases'):
                    if key == 'body' and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) \
                            and ast.get_docstring(node, clean=False) is not None:
                        children = children[1:]
                    todo.extend(children)
        else:
            lines.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
    return len(lines)


def definitions(tree):
    out = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            out.append(node.name)
            out += [f'{node.name}.{m.name}' for m in node.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.append(node.name)
    return out


def trader_py(ctx, t):
    """The trader directory's tracked .py files (tests/ apart), relative to it."""
    prefix = f'studies/{t}/'
    return sorted(rel[len(prefix):] for rel in ctx.files() if rel.startswith(prefix) and rel.endswith('.py')
                  and 'tests' not in rel[len(prefix):].split('/'))


def _flatten(cfg, prefix=''):
    out = {}
    for k, v in (cfg or {}).items():
        key = f'{prefix}{k}'
        if isinstance(v, dict) and k != 'short':
            out.update(_flatten(v, key + '.'))
        else:
            out[key] = v
    return out


def _same(a, b):
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, float) or isinstance(b, float):
        try:
            return a is not None and b is not None and abs(float(a) - float(b)) < 1e-12
        except (TypeError, ValueError):
            return False
    return a == b


def _line_of(text, needle):
    i = text.find(needle)
    return text.count('\n', 0, i) + 1 if i >= 0 else 1


# ----- L1 / L2: the trader directories -----
DECLARATIVE_CALLS = ('dict', 'tuple', 'list', 'set', 'frozenset', 'Path')


def _declarative(node):
    """An expression of literals, names, attributes, subscripts, arithmetic on them, and calls of dict / tuple / list
    / set / Path or of a method of such a chain (Path(__file__).resolve().parents[2]): settings, no computation."""
    for n in ast.walk(node):
        if isinstance(n, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.IfExp,
                          ast.NamedExpr, ast.Await, ast.Yield, ast.YieldFrom, ast.Compare, ast.BoolOp)):
            return False
        if isinstance(n, ast.Call):
            f = n.func
            if isinstance(f, ast.Name) and f.id not in DECLARATIVE_CALLS and not f.id[:1].isupper():
                return False
    return True


def _main_guard(node):
    t = node.test
    return (isinstance(t, ast.Compare) and isinstance(t.left, ast.Name) and t.left.id == '__name__'
            and all(isinstance(s, ast.Expr) and isinstance(s.value, ast.Call) for s in node.body) and not node.orelse)


def _base_name(b):
    return b.attr if isinstance(b, ast.Attribute) else getattr(b, 'id', '')


def declarative_problems(tree):
    """(line, what) of each statement a declarative replicate.py may not hold."""
    out = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None and _declarative(node.value):
            continue
        if isinstance(node, ast.If) and _main_guard(node):
            continue
        if isinstance(node, ast.ClassDef):
            bad = [b for b in node.bases if _base_name(b) not in PUBLIC_STUDIES]
            if bad or node.decorator_list or node.keywords:
                out.append((node.lineno, f'class {node.name} must subclass {"/".join(PUBLIC_STUDIES)} only'))
            for s in node.body:
                if isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant):
                    continue
                if isinstance(s, (ast.Assign, ast.AnnAssign)) and s.value is not None and _declarative(s.value):
                    continue
                what = f'def {s.name}' if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)) else type(s).__name__
                out.append((s.lineno, f'{node.name}: {what} (private strategy logic)'))
            continue
        what = f'def {node.name}' if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else type(node).__name__
        out.append((node.lineno, f'{what} (private strategy logic)'))
    return out


def rule_L1(ctx, debt):
    out = []
    for t in ctx.traders:
        if t in debt.get('L2', {}):
            continue
        path = ctx.studies / t / 'replicate.py'
        tree = ctx.parse(path)
        if tree is None:
            out.append(Violation('L1', ctx.rel(path), 1, 'replicate.py does not parse', 'fix the syntax', f'{t}:parse'))
            continue
        for line, what in declarative_problems(tree):
            out.append(Violation('L1', ctx.rel(path), line, f'new trader {t}: {what}',
                                 '只用参数/开关声明；' + PRINCIPLE, f'{t}:{line}:{what}'))
        for f in trader_py(ctx, t):
            if f != 'replicate.py':
                out.append(Violation('L1', f'studies/{t}/{f}', 1, f'new trader {t}: private module {f}',
                                     '研究脚本放 studies/trader_replication/ 或 /root/replication-jobs/；' + PRINCIPLE,
                                     f'{t}:file:{f}'))
    return out


def _sha(text):
    return hashlib.sha256((text or '').encode('utf-8')).hexdigest()


def l2_snapshot(ctx, t):
    path = ctx.studies / t / 'replicate.py'
    tree = ctx.parse(path)
    if tree is None:
        return None
    return dict(methods=sorted(definitions(tree)), lines=effective_lines(tree), py_files=trader_py(ctx, t),
                sha256=_sha(ctx.text(path)))


def rule_L2(ctx, debt):
    out = []
    for t, base in sorted(debt.get('L2', {}).items()):
        if t not in ctx.traders:
            continue
        path = f'studies/{t}/replicate.py'
        now = l2_snapshot(ctx, t)
        if now is None:
            out.append(Violation('L2', path, 1, 'replicate.py does not parse', 'fix the syntax', f'{t}:parse'))
            continue
        text = ctx.text(ctx.root / path)
        for name in sorted(set(now['methods']) - set(base['methods'])):
            out.append(Violation('L2', path, _line_of(text, name.split('.')[-1]), f'{t}: new method {name}',
                                 '欠账只减不增；' + PRINCIPLE, f'{t}:method:{name}'))
        if now['lines'] > base['lines']:
            out.append(Violation('L2', path, 1, f"{t}: {now['lines']} effective lines > debt {base['lines']}",
                                 '欠账只减不增（缩减或迁入公共底座）；' + PRINCIPLE, f'{t}:lines'))
        for f in sorted(set(now['py_files']) - set(base['py_files'])):
            out.append(Violation('L2', f'studies/{t}/{f}', 1, f'{t}: new private module {f}',
                                 '研究脚本放 studies/trader_replication/ 或 /root/replication-jobs/；' + PRINCIPLE,
                                 f'{t}:file:{f}'))
    return out


# ----- L3: the shared engine -----
def engine_files(ctx):
    names = list(ENGINE) + list(ctx.extra_engine)
    return [path for n in names if ctx.exists(path := ctx.engine_dir / f'{n}.py')]


def rule_L3(ctx, debt):
    """A trader id as a string literal ('martin_luk' / "martin_luk") anywhere in a shared engine module."""
    out = []
    if not ctx.traders:
        return out
    literal = re.compile(r'([\'"])(%s)\1' % '|'.join(re.escape(t) for t in ctx.traders))
    for path in engine_files(ctx):
        text = ctx.text(path) or ''
        for m in literal.finditer(text):
            out.append(Violation('L3', ctx.rel(path), text.count('\n', 0, m.start()) + 1,
                                 f'trader id {m.group(2)!r} in the shared engine', '把差异做成参数/开关；' + PRINCIPLE,
                                 f'{ctx.rel(path)}:{m.group(2)}'))
    return out


# ----- L4 - L12, L15: board configurations and profiles -----
def _cfg(ctx, t):
    spec = ctx.configs.get(t)
    return (spec or {}).get('chosen_config') or {}


def _merge_config(base, changes):
    # This standalone hook reads Git blobs without importing code from the repository it checks.
    merged = dict(base)
    for key, value in changes.items():
        merged[key] = (_merge_config(base[key], value) if isinstance(base.get(key), dict) and isinstance(value, dict)
                       else value)
    return merged


def _channel_on(cfg, mech):
    if mech.get('layer') == 'short':
        sc = cfg.get('short')
        original = (mech.get('params') or {}).get('short')
        if isinstance(original, dict) and original.get('setups'):
            return isinstance(sc, dict) and set(original['setups']) <= set(sc.get('setups') or ())
        return isinstance(sc, dict) and bool(sc) or 'short' in (cfg.get('sides') or ())
    setups = cfg.get('setups') or ()
    ep = cfg.get('ep') or {}
    return any(str(s).startswith('ep') for s in setups) or bool(isinstance(ep, dict) and ep.get('gap'))


def rule_L4(ctx, debt):
    out = []
    baseline = debt.get('signature_baseline', {})
    for t in dict.fromkeys(ctx.board):
        prof, cfg = ctx.profiles.get(t) or {}, _cfg(ctx, t)
        waived = {w.get('mechanism') for w in prof.get('waivers', []) if w.get('approved') and w.get('quote')}
        mechanisms = {m['id']: m for m in prof.get('mechanisms', [])}
        required = set(baseline.get(t, ())) | {key for key, m in mechanisms.items() if m.get('signature')}
        for key in sorted(required - waived):
            path = f'studies/{t}/notes/TRADER_PROFILE.json'
            m = mechanisms.get(key)
            if m is None:
                out.append(Violation('L4', path, 1, f'{t}: registered signature {key} is missing',
                                     '恢复档案条目，或在 waivers 记录用户批准', f'{t}:{key}:missing'))
                continue
            if m.get('status') != 'active':
                out.append(Violation('L4', path, 1, f"{t}: signature channel {m['id']} is {m.get('status')}",
                                     '恢复该通道，或在 waivers 记录用户批准（mechanism/approved/quote）', f"{t}:{m['id']}:status"))
            elif not _channel_on(cfg, m):
                out.append(Violation('L4', f'studies/{t}/reports/v5_chosen.json', 1,
                                     f"{t}: signature channel {m['id']} is off in the configuration",
                                     '不得擅自截肢招牌通道；先向用户确认并登记 waivers', f"{t}:{m['id']}:config"))
    return out


def ledger_tickers(ctx, t):
    if t not in ctx._ledgers:
        data = ctx.text(ctx.studies / t / 'notes' / 'trades.csv') or ''
        rows = list(csv.DictReader(data.splitlines(keepends=True)))
        ctx._ledgers[t] = {ticker for r in rows if (ticker := (r.get('ticker') or '').strip())}, rows
    return ctx._ledgers[t]


def _pref_path(ctx, t, pm):
    if (isinstance(pm, str) and pm and pm == pm.strip() and '\\' not in pm and '\x00' not in pm
            and not Path(pm).is_absolute() and '..' not in Path(pm).parts):
        return ctx.studies / t / 'reports' / pm
    return None


def preference_model(ctx, t):
    """The same model, byte count and rule location for inline and file configuration."""
    pm = _cfg(ctx, t).get('pref_model')
    if isinstance(pm, dict):
        size = len(json.dumps(pm, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
        return pm, size, f'studies/{t}/reports/v5_chosen.json'
    pp = _pref_path(ctx, t, pm)
    if pp is None or not ctx.exists(pp):
        return None, 0, f'studies/{t}/reports/v5_chosen.json'
    rel = ctx.rel(pp)
    size = ctx.size(rel) or 0
    return (ctx.json(pp) if size < MAX_PREF_BYTES else None), size, rel


def preference_fit(model):
    if model is None or (model.get('mode') == 'quote_intervals' and 'fit' not in model):
        return None
    fit = model.get('fit')
    return fit if isinstance(fit, dict) else {}


def rule_L5(ctx, debt):
    out = []
    for t in ctx.traders:
        tickers, _ = ledger_tickers(ctx, t)
        tickers = {x for x in tickers if len(x) >= 2}
        codes = tickers | {f'US.{x}' for x in tickers} | {f'HK.{x}' for x in tickers}
        path = ctx.studies / t / 'replicate.py'
        if codes:
            for node in ctx.nodes(path):
                if type(node) in (ast.List, ast.Tuple, ast.Set):
                    hit = [e.value for e in node.elts if type(e) is ast.Constant and e.value in codes]
                    if hit:
                        out.append(Violation('L5', ctx.rel(path), node.lineno, f'{t}: ticket list {hit[:4]}',
                                             '选股按偏好区间拟合，不点名他的票', f'{t}:code:{node.lineno}'))
    for t in ctx.board_traders():
        cfg = _cfg(ctx, t)
        cpath = f'studies/{t}/reports/v5_chosen.json'
        tickers, _ = ledger_tickers(ctx, t)
        codes = {x for x in tickers if len(x) >= 2} | {f'US.{x}' for x in tickers}
        listed = [v for v in _flatten(cfg).values() if isinstance(v, (list, tuple))
                  and any(isinstance(e, str) and e in codes for e in v)]
        if listed:
            out.append(Violation('L5', cpath, 1, f'{t}: configuration lists his tickets', '删掉个股白名单',
                                 f'{t}:config_tickers'))
        hints = cfg.get('hints') or {}
        for k in ('tickets', 'dates'):
            if hints.get(k):
                out.append(Violation('L5', cpath, 1, f'{t}: hints.{k} is on', '登记配置不得使用提示',
                                     f'{t}:hints.{k}'))
        for k in ('priority', 'rank.primary'):
            if _flatten(cfg).get(k) in SAME_SESSION_RANK:
                out.append(Violation('L5', cpath, 1, f'{t}: {k} ranks on the session\'s own data',
                                     '排序只用前一日收盘', f'{t}:{k}'))
        model, size, location = preference_model(ctx, t)
        if size >= MAX_PREF_BYTES:
            out.append(Violation('L5', location, 1, f'{t}: preference JSON {size} B >= {MAX_PREF_BYTES}',
                                 '模型须 < 50 KB', f'{t}:pref_size'))
        elif isinstance(cfg.get('pref_model'), str) and model is None:
            out.append(Violation('L5', location, 1, f'{t}: invalid preference JSON', '偏好文件须为 JSON 对象', f'{t}:pref_json'))
        fit = preference_fit(model)
        if fit is not None and fit.get('bounded') is not True:
            out.append(Violation('L5', location, 1, f'{t}: preference fit is not bounded',
                                 '前复权前硬截断拟合（fit.bounded=true）', f'{t}:pref_bounded'))
    return out


def period_problem(value):
    """None when value is a [start, end] pair of ISO dates with start <= end <= SELECTION_END; else what is wrong (a
    string such as '2026-01-01', a single date or a malformed pair never passes)."""
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return f'period {value!r} is not a [start, end] pair'
    try:
        start, end = (date.fromisoformat(v) for v in value)
    except (TypeError, ValueError):
        return f'period {value!r} is not two ISO dates'
    if list(value) != [start.isoformat(), end.isoformat()]:
        return f'period {value!r} is not two ISO dates'
    if not start <= end <= date.fromisoformat(SELECTION_END):
        return f'period {value!r} must satisfy start <= end <= {SELECTION_END}'
    return None


def _dates_of(spec):
    out = []
    sel = spec.get('selection')
    if isinstance(sel, list) and len(sel) == 2:
        out.append(('selection', sel[1]))
    fit = spec.get('fit') or {}
    if isinstance(fit, dict) and fit.get('end'):
        out.append(('fit.end', fit['end']))
    return out


def rule_L6(ctx, debt):
    out, final = [], set(debt.get('final_holdout', []))
    for t in ctx.board_traders():
        spec = ctx.configs.get(t) or {}
        items = _dates_of(spec)
        items.extend(_dates_of(_cfg(ctx, t)))
        result = (spec.get('selection_result', {}) if ctx.market == 'us'
                  else spec.get('market_selection_results', {}).get(ctx.market, {}))
        periods = [(name, source[key]) for name, source, key in (
            ('selection', spec, 'selection'), ('selection', _cfg(ctx, t), 'selection'),
            ('selection_result.period', result, 'period')) if isinstance(source, dict) and key in source]
        for name, value in periods:
            problem = period_problem(value)
            if problem and f'{t}:{name}' not in final:
                out.append(Violation('L6', f'studies/{t}/reports/v5_chosen.json', 1, f'{t}: {name}: {problem}',
                                     f'写成 [起, 止] 两个 ISO 日期，且起 ≤ 止 ≤ {SELECTION_END}（2026 为留出期）',
                                     f'{t}:{name}:period'))
        model, _, location = preference_model(ctx, t)
        fit = preference_fit(model)
        if fit is not None:
            try:
                values = [fit.get(k) for k in ('start', 'panel_last_day', 'end')]
                parsed = [date.fromisoformat(v) for v in values]
                valid = values == [d.isoformat() for d in parsed] and parsed == sorted(parsed) and values[-1] <= SELECTION_END
            except (TypeError, ValueError):
                valid = False
            if not valid:
                out.append(Violation('L6', location, 1, f'{t}: preference fit must satisfy start <= panel_last_day <= end <= {SELECTION_END}',
                                     '用选择期有界面板拟合，并记录 ISO 日期', f'{t}:pref_window'))
        for name, day in items:
            if str(day) > SELECTION_END and f'{t}:{name}' not in final:
                out.append(Violation('L6', f'studies/{t}/reports/v5_chosen.json', 1, f'{t}: {name} {day} reaches 2026',
                                     f'截止日不得晚于 {SELECTION_END}（2026 为留出期）', f'{t}:{name}'))
    return out


def l7_files(ctx):
    files = engine_files(ctx) + [ctx.engine_dir / 'runner.py', ctx.engine_dir / 'systems.py']
    files += [ctx.studies / t / 'replicate.py' for t in ctx.traders]
    return [p for p in files if ctx.exists(p)]


def rule_L7(ctx, debt):
    out = []
    fields = {**{word: ('intraday', '只用日 K') for word in INTRADAY},
              **{word: ('derivative', '不用期权/IV 字段') for word in DERIVATIVE}}
    private = re.compile('|'.join(map(re.escape, PRIVATE_PATHS)))
    prefilter = re.compile(r'\b(?:%s)\b|%s' % ('|'.join(INTRADAY + DERIVATIVE + SCHEDULERS),
                                               '|'.join(re.escape(p) for p in PRIVATE_PATHS)))
    stop_off = re.compile(r'\bentry_day_stop\s*=\s*False\b')
    for path in l7_files(ctx):
        text = ctx.text(path)
        if not text:
            continue
        for m in stop_off.finditer(text):       # the keyword form, wherever it is passed
            rel = ctx.rel(path)
            out.append(Violation('L7', rel, text.count('\n', 0, m.start()) + 1, 'entry_day_stop=False',
                                 '买入当天止损恒开', f'{rel}:entry_day_stop'))
        if not prefilter.search(text):
            continue                            # none of the words: nothing to locate
        rel = ctx.rel(path)
        seen = set()
        for node in ctx.nodes(path):
            cls = type(node)
            word = None
            if cls is ast.Name:
                word = node.id
            elif cls is ast.Attribute:
                word = node.attr
            elif cls is ast.Constant and type(node.value) is str:
                word = node.value
                low = word.lower()
                for p in private.findall(low):
                    if (rel, 'path', p) not in seen:
                        seen.add((rel, 'path', p))
                        out.append(Violation('L7', rel, node.lineno, f'private file or binary cache {p!r}',
                                             '只读 studies/trader_data 面板与官方日 K ETF', f'{rel}:path:{p}'))
            elif cls is ast.Import or cls is ast.ImportFrom:
                mods = [a.name for a in node.names] if cls is ast.Import else [node.module or '']
                for m in mods:
                    if m.split('.')[0] in SCHEDULERS:
                        out.append(Violation('L7', rel, node.lineno, f'scheduler import {m}',
                                             '未经用户同意不做后台/定时采集', f'{rel}:sched:{m}'))
            if word in fields:
                group, fix = fields[word]
                if (rel, group, word) not in seen:
                    seen.add((rel, group, word))
                    out.append(Violation('L7', rel, node.lineno, f'{group} field {word!r}', fix,
                                         f'{rel}:{group}:{word}'))
    out += rule_L10_board_run(ctx)
    return out


def hard_line_limits(ctx):
    tree = ctx.parse(ctx.engine_dir / 'contract' / 'hard_lines.py')
    consts, exceptions = {}, {}
    if tree is None:
        return consts, exceptions
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            try:
                consts[name] = ast.literal_eval(node.value)
            except (ValueError, TypeError, SyntaxError):
                if isinstance(node.value, ast.Call) and node.value.args:
                    try:
                        exceptions = ast.literal_eval(node.value.args[0])
                    except (ValueError, TypeError, SyntaxError):
                        pass
    return consts, exceptions


def daily_cap(cfg):
    """invariants.py's reading of the hard line's daily entry cap, from the configuration alone."""
    ro = cfg.get('rule_opts') or {}
    cap = ro.get('max_new_all') or 0
    if not cap and not cfg.get('short') and 'short' not in (cfg.get('sides') or ()):
        long_cap = ro.get('max_new_long') or cfg.get('max_new') or 0
        kinds = ro.get('max_new_by_kind') or {}
        if type(long_cap) is not int or not isinstance(kinds, dict) or any(type(n) is not int for n in kinds.values()):
            return None
        cap = long_cap + sum(kinds.values()) if long_cap else 0
    return cap


def rule_L8(ctx, debt):
    out = []
    consts, exceptions = hard_line_limits(ctx)
    for t in ctx.board_traders():
        cfg, ro = _cfg(ctx, t), (_cfg(ctx, t).get('rule_opts') or {})
        path = f'studies/{t}/reports/v5_chosen.json'
        checks = (
            ('max_position', type(ro.get('max_position')) in (int, float)
             and 0 < ro['max_position'] <= consts.get('MAX_POSITION', .30), f"单票 ≤ {consts.get('MAX_POSITION', .30)}"),
            ('max_open', type(ro.get('max_open')) is int and 0 < ro['max_open'] <= consts.get('MAX_OPEN', 15),
             f"0 < 同时持仓 ≤ {consts.get('MAX_OPEN', 15)}"),
            ('daily_cap', type(daily_cap(cfg)) is int and daily_cap(cfg) > 0, '显式正整数每日总开仓上限（max_new_all）'),
            ('gross_cost', ro.get('gross_cost') is True, 'gross_cost 须为 true'),
            ('strict_batch_gross', ro.get('strict_batch_gross') is True, 'strict_batch_gross 须为 true'),
            ('max_gross', type(ro.get('max_gross')) in (int, float) and 0 < ro['max_gross'] <= 2.8, '0 < max_gross ≤ 2.8'),
        )
        for name, ok, fix in checks:
            if not ok:
                out.append(Violation('L8', path, 1, f'{t}: {name} = {ro.get(name, daily_cap(cfg) if name == "daily_cap" else None)!r}',
                                     fix, f'{t}:{name}'))
        prof = ctx.profiles.get(t) or {}
        want = exceptions.get(t, consts.get('DEFAULT_WIN_RATE', .35))
        got = ((prof.get('scoring') or {}).get('hard_lines') or {}).get('win_rate_max')
        if got is not None and not _same(got, want):
            out.append(Violation('L8', f'studies/{t}/notes/TRADER_PROFILE.json', 1,
                                 f'{t}: win_rate_max {got} != contract {want}', '与 contract/hard_lines.py 对齐',
                                 f'{t}:win_rate_max'))
    return out


FIELD = re.compile(r'^    ([A-Za-z_]\w*)\s*:\s*[^=\n]+(?:=|$)', re.M)


def class_fields(text, names):
    """Annotated field names of the top-level classes `names` (a dataclass body), read line by line."""
    out, current = set(), None
    for line in (text or '').splitlines():
        if line and not line[0].isspace():
            m = re.match(r'class\s+(\w+)', line)
            current = m.group(1) if m and m.group(1) in names else None
            continue
        if current:
            m = FIELD.match(line)
            if m:
                out.add(m.group(1))
    return out


def engine_fields(ctx):
    return (class_fields(ctx.text(ctx.engine_dir / 'system.py'), ('Rules', 'WorkflowRules', 'AccountRules')),
            class_fields(ctx.text(ctx.engine_dir / 'exposure.py'), ('ExposureEnvelope',)))


def rule_L9(ctx, debt):
    out = []
    fields, exposure = engine_fields(ctx)
    for t in ctx.board_traders():
        cfg = _cfg(ctx, t)
        cpath, ppath = f'studies/{t}/reports/v5_chosen.json', f'studies/{t}/notes/TRADER_PROFILE.json'
        overrides = (ctx.configs.get(t) or {}).get('market_overrides', {})
        if not isinstance(overrides, dict) or any(m not in ('hk', 'cn') or not isinstance(v, dict)
                                                  for m, v in overrides.items()):
            out.append(Violation('L9', cpath, 1, f'{t}: invalid market_overrides',
                                 'market_overrides 仅允许港股或 A 股配置对象', f'{t}:market_overrides'))
        ro = cfg.get('rule_opts') or {}
        if fields:
            for k in sorted(set(ro) - fields):
                out.append(Violation('L9', cpath, 1, f'{t}: rule_opts.{k} is not an engine field',
                                     '改成 Rules/WorkflowRules/AccountRules 的字段名', f'{t}:field:{k}'))
        if exposure and isinstance(ro.get('exposure'), dict):
            for k in sorted(set(ro['exposure']) - exposure):
                out.append(Violation('L9', cpath, 1, f'{t}: rule_opts.exposure.{k} is not an envelope field',
                                     '改成 ExposureEnvelope 的字段名', f'{t}:exposure:{k}'))
        prof = ctx.profiles.get(t)
        if not prof:
            continue
        flat = _flatten(cfg)
        for m in prof.get('mechanisms', []):
            local = m.get('market_params', {})
            if not isinstance(local, dict) or any(k not in ('hk', 'cn') or not isinstance(v, dict)
                                                  for k, v in local.items()):
                out.append(Violation('L9', ppath, 1, f'{t}: invalid market_params for {m["id"]}',
                                     '按市场登记机制参数', f'{t}:{m["id"]}:market_params'))
                continue
            for key, want in local.get(ctx.market, m.get('params') or {}).items():
                if m.get('status') == 'active':         # a key build() derives (max_new -> max_new_long, the short
                    if key in flat and not _same(flat[key], want):   # side's maps) is the runtime twin test's
                        out.append(Violation('L9', ppath, 1, f"{t}: active {m['id']} claims {key}={want!r}, config has "
                                             f"{flat.get(key, '<missing>')!r}", '档案与配置双向一致', f"{t}:{m['id']}:{key}"))
                elif key in flat and _same(flat[key], want) and want not in OFF:
                    out.append(Violation('L9', ppath, 1, f"{t}: {m['id']} is {m.get('status')} but the config runs "
                                         f'{key}={want!r}', '启用机制须在档案标 active', f"{t}:{m['id']}:{key}:inactive"))
    return out


def rule_L10_board_run(ctx):
    out, tree = [], ctx.systems_tree
    if tree is None:
        return out
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == 'board_run':
            body = [s for s in node.body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))]
            if not (len(body) == 1 and isinstance(body[0], ast.Return) and isinstance(body[0].value, ast.Constant)
                    and body[0].value.value is None):
                out.append(Violation('L7', 'studies/trader_replication/systems.py', node.lineno,
                                     'System.board_run returns something', '看板只走 runner.run，board_run 恒为 None',
                                     'systems:board_run'))
    for name in ('runner.py', 'scan.py'):
        for path in (ctx.engine_dir / name, ctx.studies / 'trader_screens' / name):
            t = ctx.parse(path)
            for node in ast.walk(t) if t is not None else ():
                if isinstance(node, ast.Attribute) and node.attr == 'board_run':
                    out.append(Violation('L7', ctx.rel(path), node.lineno, 'dispatch on board_run (a bypass engine)',
                                         '只走共享引擎', f'{ctx.rel(path)}:board_run'))
    return out


def rule_L10(ctx, debt):
    out, tree = [], ctx.systems_tree
    if tree is None:
        return out
    for trader in ctx.board_traders():
        overrides = (ctx.configs.get(trader) or {}).get('market_overrides', {})
        for market, fields in overrides.items() if isinstance(overrides, dict) else ():
            if isinstance(fields, dict) and ('board_run' in fields or 'instrument' in fields):
                out.append(Violation('L10', f'studies/{trader}/reports/v5_chosen.json', 1,
                                     f'{trader}/{market}: registration field in strategy overrides',
                                     '看板资产类型与运行入口由公共登记确定', f'{trader}:{market}:registration'))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == 'System':
            for s in node.body:
                if isinstance(s, ast.AnnAssign) and getattr(s.target, 'id', '') == 'instrument' \
                        and not (isinstance(s.value, ast.Constant) and s.value.value == 'stock'):
                    out.append(Violation('L10', 'studies/trader_replication/systems.py', s.lineno,
                                         "System.instrument does not default to 'stock'", '主看板只做纯正股',
                                         'systems:instrument_default'))
        if isinstance(node, ast.Call) and getattr(node.func, 'id', None) == 'System' and node.args \
                and isinstance(node.args[0], ast.Constant) and node.args[0].value in ctx.board:
            for kw in node.keywords:
                if kw.arg == 'instrument' and not (isinstance(kw.value, ast.Constant) and kw.value.value == 'stock'):
                    out.append(Violation('L10', 'studies/trader_replication/systems.py', node.lineno,
                                         f'board system {node.args[0].value} is not a stock system',
                                         '主看板只做纯正股；非正股只作研究版本', f'systems:{node.args[0].value}:instrument'))
    return out


def _ledger_market(row):
    """Classify a raw ledger row without importing working-tree code during staged lint."""
    if row.get('market'):
        return row['market'].strip().lower()
    ticker = (row.get('ticker') or '').strip().upper()
    prefix, dot, _ = ticker.partition('.')
    exchanges = {'HK': 'hk', 'SH': 'cn', 'SZ': 'cn', 'BJ': 'cn', 'US': 'us'}
    if dot and prefix in exchanges:
        return exchanges[prefix]
    return {5: 'hk', 6: 'cn'}.get(len(ticker), 'us') if ticker.isdigit() else 'us'


def rule_L11(ctx, debt):
    out = []
    for t in ctx.board_traders():
        _, rows = ledger_tickers(ctx, t)
        if not any(r.get('precision') in ('exact', 'chart') and _ledger_market(r) == ctx.market
                   for r in rows):
            continue
        cfg = _cfg(ctx, t)
        path = f'studies/{t}/reports/v5_chosen.json'
        pr = cfg.get('priority')
        if pr not in ('pref', None) or not cfg.get('pref_model'):
            out.append(Violation('L11', path, 1, f'{t}: dated trades but priority {pr!r}',
                                 '主排序走拟合偏好（priority="pref"），不按单一客观指标取极值', f'{t}:priority'))
        model, _, _ = preference_model(ctx, t)
        fit_min = ((model or {}).get('fit') or {}).get('pref_min')
        for key in ('pref_min', 'score_floor'):
            value = cfg.get(key)
            if value is not None and fit_min is not None and value > fit_min + 1e-12:
                out.append(Violation('L11', path, 1, f"{t}: {key} {value} above the fit's {fit_min}",
                                     '阈值不得高于拟合时保住他真票的门槛', f'{t}:{key}'))
    return out


def rule_L12(ctx, debt):
    out = []
    for t in ctx.board_traders():
        cfg = _cfg(ctx, t)
        ro = cfg.get('rule_opts') or {}
        ex = ro.get('exposure') if isinstance(ro.get('exposure'), dict) else {}
        on = any(cfg.get(k) not in OFF for k in REGIME_KEYS if k != 'gate') or cfg.get('gate') not in OFF \
            or any(ex.get(k) not in OFF and ex.get(k) != () and ex.get(k) != [] for k in REGIME_EXPOSURE) \
            or ro.get('risk_scale') not in OFF
        prof = ctx.profiles.get(t) or {}
        waived = any(m.get('layer') == 'regime' and m.get('status') == 'waived' and (m.get('quote') or m.get('approved'))
                     for m in prof.get('mechanisms', []))
        if not on and not waived:
            out.append(Violation('L12', f'studies/{t}/reports/v5_chosen.json', 1, f'{t}: no market / sector / stage switch',
                                 '配置 filter / etf_tier / etf_stage / regime / risk_scale / exposure.index，'
                                 '或在档案登记原话豁免（layer regime, status waived, quote）', f'{t}:regime'))
    return out


def rule_L13(ctx, debt):
    out, known = [], debt.get('L13', {})
    for rel in ctx.files():
        size = ctx.size(rel)
        if size is None:
            continue
        low = rel.lower()
        data = low.endswith(DATA_SUFFIXES)
        if not data and size <= MAX_FILE_BYTES:
            continue
        m = LEDGER.match(rel)
        ledger = bool(m and m.group(1) in ctx.traders and size <= MAX_LEDGER_BYTES)
        bad = (data and not ledger) or size > MAX_FILE_BYTES
        if not bad:
            continue
        if rel in known and size <= known[rel]:
            continue
        out.append(Violation('L13', rel, 1, f'data or large file in git ({size} B)',
                             '数据走 Release（docs/DATA.md），研究产物放 /root/replication-jobs/；只有 ≤ 50 KB 的 '
                             'studies/<trader>/notes/trades*.csv 台账可入库', f'file:{rel}'))
    return out


def _stdlib():
    names = set(getattr(sys, 'stdlib_module_names', ())) | set(sys.builtin_module_names) | {'__future__'}
    return names


L14_ROOTS = ('studies', 'scripts', 'custody', 'watch')
IMPORT_RE = re.compile(r'\n[ \t]*(?:from[ \t]+(\.*[\w.]*)[ \t]+import\b|'
                       r'import[ \t]+([\w.]+(?:[ \t]*,[ \t]*[\w.]+)*))')


def import_lines(ctx):
    """Read tracked Python source directly, reusing the path list and source cache used by the other checks."""
    for rel in ctx.files():
        if rel.endswith('.py') and rel.partition('/')[0] in L14_ROOTS:
            source = '\n' + (ctx.text(ctx.root / rel) or '')
            for m in IMPORT_RE.finditer(source):
                yield rel, source, m


def rule_L14(ctx, debt):
    out, std = [], _stdlib()
    allowed = {m for mods in LOCK_IMPORTS.values() for m in mods}
    files = ctx.files()
    local = {rel.partition('/')[0] for rel in files if '/' in rel}
    local |= {rel.rsplit('/', 1)[-1][:-3] for rel in files if rel.endswith('.py')}
    siblings = {}
    for rel, source, match in import_lines(ctx):
        names = (match[1],) if match[1] is not None else (x.strip() for x in match[2].split(','))
        for name in names:
            top = name.split('.')[0]
            if not top or name.startswith('.') or top in std or top in allowed or top in local:
                continue
            folder = str(Path(rel).parent)
            if folder not in siblings:          # a module next to the file (scripts importing each other)
                prefix = '' if folder == '.' else folder + '/'
                siblings[folder] = {f[len(prefix):].partition('/')[0] for f in files
                                    if f.startswith(prefix) and '/' in f[len(prefix):]}
            if top in siblings[folder]:
                continue
            heavy = top in HEAVY
            out.append(Violation('L14', rel, source.count('\n', 0, match.start()) + 1,
                                 f"{'heavy' if heavy else 'unlisted'} import {top}",
                                 '只用标准库与 requirements.lock（studies/ 可用 numpy）', f'{rel}:{top}'))
    return out


def config_digest(ctx, t):
    path = ctx.studies / t / 'reports' / 'v5_chosen.json'
    data = ctx.read(path)
    return hashlib.sha256(data).hexdigest() if data is not None else ''


def rule_L15(ctx, debt):
    out, known = [], debt.get('L15', {})
    for t in ctx.board_traders():
        spec = ctx.configs.get(t)
        cpath = f'studies/{t}/reports/v5_chosen.json'
        if spec is None:
            out.append(Violation('L15', cpath, 1, f'{t}: no v5_chosen.json', '登记配置须存在', f'{t}:config'))
            continue
        prof = ctx.profiles.get(t)
        ppath = f'studies/{t}/notes/TRADER_PROFILE.json'
        if not prof:
            out.append(Violation('L15', ppath, 1, f'{t}: no TRADER_PROFILE.json', '每个登记配置须有档案', f'{t}:profile'))
        else:
            if not prof.get('sources'):
                out.append(Violation('L15', ppath, 1, f'{t}: profile has no sources', '补出处', f'{t}:sources'))
            for m in prof.get('mechanisms', []):
                if m.get('status') == 'active' and not m.get('evidence'):
                    out.append(Violation('L15', ppath, 1, f"{t}: active {m['id']} has no evidence", '补证据字段',
                                         f"{t}:{m['id']}:evidence"))
        pp = _pref_path(ctx, t, _cfg(ctx, t).get('pref_model'))
        if isinstance(_cfg(ctx, t).get('pref_model'), str) and (pp is None or not ctx.exists(pp)):
            out.append(Violation('L15', cpath, 1, f'{t}: pref_model missing or outside reports/', '偏好模型文件须存在',
                                 f'{t}:pref_model'))
        if spec.get('legacy') and spec['legacy'] not in ctx.system_ids:
            out.append(Violation('L15', cpath, 1, f"{t}: legacy {spec['legacy']!r} is not a registered version",
                                 '指向 systems.py 中已登记的版本', f'{t}:legacy'))
        prov = spec.get('provenance')
        if isinstance(prov, dict):
            for k in ('profile', 'prereg', 'report'):
                v = prov.get(k)
                if not isinstance(v, str) or Path(v).is_absolute() or '..' in Path(v).parts or not ctx.exists(ctx.root / v):
                    out.append(Violation('L15', cpath, 1, f'{t}: provenance.{k} {v!r} does not exist',
                                         '写入真实存在的档案 / 预登记 / 报告路径', f'{t}:provenance.{k}'))
        elif known.get(t) != config_digest(ctx, t):
            out.append(Violation('L15', cpath, 1, f'{t}: configuration changed without provenance',
                                 '加 provenance: {profile, prereg, report}（真实路径）', f'{t}:provenance'))
    return out


RULE_FUNCS = dict(L1=rule_L1, L2=rule_L2, L3=rule_L3, L4=rule_L4, L5=rule_L5, L6=rule_L6, L7=rule_L7, L8=rule_L8,
                  L9=rule_L9, L10=rule_L10, L11=rule_L11, L12=rule_L12, L13=rule_L13, L14=rule_L14, L15=rule_L15)
KEYED = ('L1', 'L3', 'L4', 'L5', 'L6', 'L7', 'L8', 'L9', 'L10', 'L11', 'L12', 'L14')


def load_debt(path=DEBT):
    try:
        data = Path(path).read_bytes()
    except FileNotFoundError:
        return {}
    return decode_debt(data)


def decode_debt(data):
    parsed = json.loads(data)
    if not isinstance(parsed, dict):
        raise ValueError(f'{DEBT_PATH}: expected an object')
    return parsed


def raw(root=ROOT, rules=RULES, debt=None, extra_engine=(), *, tracked=None, index=None, trees=None):
    """Every violation before the debt is applied (the debt still decides L1 / L2 membership, L13 sizes, L15
    digests)."""
    root = Path(root)
    debt = load_debt() if debt is None else debt
    ctx = Context(root, tracked, index, trees)
    ctx.extra_engine = tuple(extra_engine) + tuple(debt.get('engine_modules', ()))
    out = []
    for r in rules:
        out += RULE_FUNCS[r](ctx, debt)
    config_rules = [r for r in rules if r in ('L4', 'L5', 'L6', 'L8', 'L9', 'L11', 'L12')]
    if config_rules:                        # every admitted market answers for itself: a market's violation is
        for view in ctx.market_views():     # keyed by that market, never covered by the US debt of the same text
            for r in config_rules:
                for v in RULE_FUNCS[r](view, debt):
                    v.key = f'{view.market}:{v.key}'
                    v.what = f'{view.market}: {v.what}'
                    out.append(v)
    return out


def check(root=ROOT, rules=RULES, debt=None, extra_engine=(), *, tracked=None, index=None, trees=None):
    """The violations the debt does not cover."""
    if debt is None:
        path = Path(root) / DEBT_PATH
        debt = (staged_debt(root, index) if index is not None else
                check_debt(root, load_debt(path) if path.is_file() else None))
    covered = {rule: set(debt.get(rule, ())) for rule in KEYED}
    return [v for v in raw(root, rules, debt, extra_engine, tracked=tracked, index=index, trees=trees)
            if v.key not in covered.get(v.rule, ())]


def shrunk(root=ROOT, debt=None):
    """The debt with every entry that no longer applies dropped and every bound lowered to today (never raised)."""
    root, debt = Path(root), dict(load_debt() if debt is None else debt)
    ctx = Context(root)
    ctx.extra_engine = tuple(debt.get('engine_modules', ()))
    current = raw(root, RULES, debt)
    keys = {r: {v.key for v in current if v.rule == r} for r in RULES}
    out = dict(debt)
    for r in KEYED:
        if r in debt:
            out[r] = sorted(k for k in debt[r] if k in keys[r])
    l2 = {}
    for t, base in debt.get('L2', {}).items():
        now = l2_snapshot(ctx, t) if t in ctx.traders else None
        if now is None:
            continue
        l2[t] = dict(methods=sorted(set(base['methods']) & set(now['methods'])), lines=min(base['lines'], now['lines']),
                     py_files=sorted(set(base['py_files']) & set(now['py_files'])),
                     sha256=now['sha256'] if now['lines'] <= base['lines'] and not set(now['methods']) - set(base['methods'])
                     else base.get('sha256', ''))
    out['L2'] = l2
    l13 = {}
    for rel, size in debt.get('L13', {}).items():
        p = root / rel
        if p.exists() and rel in set(ctx.files()):
            now = p.stat().st_size
            low = rel.lower()
            m = LEDGER.match(rel)
            ledger = bool(m and m.group(1) in ctx.traders and now <= MAX_LEDGER_BYTES)
            if (low.endswith(DATA_SUFFIXES) and not ledger) or now > MAX_FILE_BYTES:
                l13[rel] = min(size, now)
    out['L13'] = l13
    out['L15'] = {t: d for t, d in debt.get('L15', {}).items()
                  if t in ctx.traders and not isinstance((ctx.configs.get(t) or {}).get('provenance'), dict)
                  and config_digest(ctx, t) == d}
    return out


def _refines(key, old_keys, markets):
    """A market-keyed entry ('hk:dan_zanger:regime') that only splits an existing debt ('dan_zanger:regime') out to
    a market the trader already held at HEAD: the same debt, now answered market by market, not a new one."""
    market, _, rest = key.partition(':')
    trader = rest.partition(':')[0]
    return bool(rest) and rest in old_keys and market in (markets or {}).get(trader, ())


def never_raised(old, new, markets=None):
    """True when new holds no entry, method, file, line or size that old does not (markets: trader -> the non-US
    markets HEAD registered, inside which a market-keyed split of an existing entry is not new debt)."""
    if old.get('market_scoped') and new.get('market_scoped') is not True:
        return False
    migration = new.get('market_scoped') is True and not old.get('market_scoped')
    for r in KEYED:
        old_keys = set(old.get(r, []))
        if any(not (migration and _refines(k, old_keys, markets)) for k in set(new.get(r, [])) - old_keys):
            return False
    for t, b in new.get('L2', {}).items():
        a = old.get('L2', {}).get(t)
        if a is None or set(b['methods']) - set(a['methods']) or b['lines'] > a['lines'] \
                or set(b['py_files']) - set(a['py_files']):
            return False
    for rel, size in new.get('L13', {}).items():
        if rel not in old.get('L13', {}) or size > old['L13'][rel]:
            return False
    for t, d in new.get('L15', {}).items():
        if old.get('L15', {}).get(t) != d:
            return False
    for t, ids in old.get('signature_baseline', {}).items():
        if set(ids) - set(new.get('signature_baseline', {}).get(t, ())):
            return False
    return set(new.get('final_holdout', [])) <= set(old.get('final_holdout', []))


def registered_markets(text):
    """trader -> the non-US markets of its System(...) registrations in a systems.py source (markets=(...))."""
    try:
        board, _ = Context._board(ast.parse(text))
    except (SyntaxError, ValueError):
        return {}
    return {trader: set(markets) - {'us'} for trader, markets in board.items()}


def head_markets(root):
    result = subprocess.run(['git', '-C', str(root), 'show', 'HEAD:studies/trader_replication/systems.py'],
                            capture_output=True)
    return registered_markets(result.stdout.decode('utf-8', 'replace')) if result.returncode == 0 else {}


def check_debt(root, debt):
    result = subprocess.run(['git', '-C', str(root), 'show', f'HEAD:{DEBT_PATH}'], capture_output=True)
    if result.returncode == 0 and (debt is None or not never_raised(decode_debt(result.stdout), debt,
                                                                   head_markets(root))):
        raise ValueError(f'{DEBT_PATH}: historical debt may only shrink and registered signatures must be retained')
    return debt if debt is not None else {}


def staged_debt(root, index=None):
    if index is None:
        with Index(root) as snapshot:
            return staged_debt(root, snapshot)
    data = index.read(DEBT_PATH)
    return check_debt(root, decode_debt(data) if data is not None else None)


def main(argv=None):
    p = argparse.ArgumentParser(prog='lint_trader_base', description=__doc__.split('\n\n')[0])
    p.add_argument('--json', action='store_true')
    p.add_argument('--rule', action='append', choices=RULES)
    p.add_argument('--root', default=str(ROOT))
    p.add_argument('--staged', '--check-staged-debt', action='store_true',
                   help='lint the Git index snapshot and compare its debt to HEAD')
    p.add_argument('--write-debt-shrink', action='store_true', help='drop or lower debt entries (never raise)')
    args = p.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):     # a hook may run under a non-UTF-8 locale
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='replace')
    root = Path(args.root)
    path = root / DEBT_PATH
    try:
        if args.write_debt_shrink:
            if args.staged:
                p.error('--write-debt-shrink edits the working tree')
            old = check_debt(root, load_debt(path) if path.is_file() else None)
            new = shrunk(root, old)
            if not never_raised(old, new):
                raise ValueError('refused: the debt may only shrink')
            path.write_text(json.dumps(new, ensure_ascii=False, indent=1, sort_keys=True) + '\n', encoding='utf-8')
            print('debt shrunk' if new != old else 'debt unchanged')
            return 0
        with Index(root) if args.staged else nullcontext() as index:
            debt = (staged_debt(root, index) if index is not None else
                    check_debt(root, load_debt(path) if path.is_file() else None))
            found = check(root, tuple(args.rule or RULES), debt=debt, index=index)
    except (ValueError, TypeError, OSError, subprocess.CalledProcessError) as error:
        print(error, file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps([asdict(v) for v in found], ensure_ascii=False, indent=1))
    else:
        for v in found:
            print(v.text())
        if found:
            print(f'\n{len(found)} violation(s). 原则：{PRINCIPLE}。', file=sys.stderr)
    return 1 if found else 0


if __name__ == '__main__':
    sys.exit(main())
