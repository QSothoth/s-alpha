"""Offline stock-board acceptance gate. Run with python -m studies.trader_replication.invariants."""
from __future__ import annotations

import argparse
import ast
import builtins
import csv
from collections import Counter, defaultdict, deque
from contextlib import ExitStack, contextmanager, redirect_stdout
from dataclasses import asdict, dataclass
from datetime import datetime
from functools import lru_cache
import gc
import hashlib
import importlib
import io
from itertools import groupby, islice
import json
import math
import os
from pathlib import Path
import resource
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

from . import allocation
from .contract import hard_lines

ROOT = Path(__file__).resolve().parents[2]
PREFIX = "studies.trader_replication."
SHARED = frozenset({PREFIX.rstrip(".")}) | frozenset(PREFIX + name for name in """
    allocation bars common compare config execution exposure features fidelity gate human ledger
    mainleg negations panels pipeline preference preopen regime runner shorts stage
    study success system systems twin_kit twin_review watch_study
    contract contract.hard_lines contract.holdout contract.manifest contract.profile contract.timing
""".split())
BOARD = frozenset({"studies.trader_screens"}) | frozenset("studies.trader_screens." + name for name in """
    aggregation board confidence context data focus intraday martin_candidates replay scan screens
""".split())
DATA = frozenset("studies.trader_data" + suffix for suffix in (
    "", ".benchmarks", ".dataset", ".hourly", ".live", ".panel", ".providers", ".symbols",
))
PANEL_IMPORTS = frozenset(("studies.trend_breakout.panel", "studies.trend_breakout.sources"))
ASSEMBLY = PREFIX + "systems"
LEGACY_ADAPTER = PREFIX + "martin"
EPS = 1e-9
SELECTION_END = "2025-12-31"
FILE_MUTATIONS = frozenset(("os.remove", "os.rename", "os.link", "os.symlink", "os.truncate", "os.mkdir", "os.rmdir",
                            "os.chmod", "os.chown", "os.utime", "os.setxattr", "os.removexattr"))


@dataclass(frozen=True)
class Issue:
    category: str
    subject: str
    check: str
    detail: str


class Violation(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise Violation(message)


def module_path(root, module):
    path = root.joinpath(*module.split("."))
    file = path.with_suffix(".py")
    return file if file.is_file() else path / "__init__.py"


def imports(tree, package, has_module, *, nodes=None):
    """Resolve Python import statements and literal dynamic imports to repository modules."""
    for node in ast.walk(tree) if nodes is None else nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            name = node.module or ""
            base = importlib.util.resolve_name("." * node.level + name, package) if node.level else name
            children = [base + "." + alias.name for alias in node.names]
            resolved = [child for child in children if has_module(child)]
            for target in resolved or [base]:
                yield node.lineno, target
        elif isinstance(node, ast.Call) and node.args:
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name in ("import_module", "__import__"):
                target = node.args[0]
                yield node.lineno, target.value if isinstance(target, ast.Constant) else None


def owner(module):
    return module.split(".")[1] if module.startswith("studies.") and "." in module else ""


def local_import_allowed(source, target, private):
    if target is None:
        return source == ASSEMBLY
    if not target.startswith("studies."):
        return True
    if target in SHARED | BOARD | DATA or target.startswith(PREFIX + "contract."):
        return True
    if target == PREFIX + "contract":
        return True
    if target in PANEL_IMPORTS:
        return source in DATA
    if source == ASSEMBLY:
        return target == LEGACY_ADAPTER or (
            target == "studies." + owner(target) + ".replicate" and owner(target) in private)
    return owner(source) in private and owner(source) == owner(target)


def static_issues(root, private, *, trees=None):
    modules = SHARED | BOARD | DATA | PANEL_IMPORTS
    for trader in private:
        directory = root / "studies" / trader
        if directory.is_dir():
            modules |= {f"studies.{trader}.{name}" for name in (
                "replicate", "swing", "board", "twin_v5") if (directory / (name + ".py")).is_file()}
    remaining = sorted(modules)
    visited = set()
    while remaining:
        source = remaining.pop()
        if source in visited:
            continue
        visited.add(source)
        path = module_path(root, source)
        if not path.is_file():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        nodes = tuple(ast.walk(tree))
        if trees is not None:
            trees[path] = tree, nodes
        package = source if path.name == "__init__.py" else source.rpartition(".")[0]
        for line, target in imports(tree, package, lambda name: module_path(root, name).is_file(), nodes=nodes):
            if target == "studies":  # package namespace has no trader module by itself
                continue
            if not local_import_allowed(source, target, private):
                yield Issue("arch_red", source, "import", f"{line}: {target or 'unresolved dynamic import'}")
            elif target and owner(target) in private:
                remaining.append(target)
        if source in BOARD or source in SHARED or owner(source) in private:
            for node in nodes:
                value = node.value if isinstance(node, ast.Constant) else getattr(node, "attr", "")
                if isinstance(value, str) and value.lower().endswith((".npz", ".npy")):
                    yield Issue("arch_red", source, "private_asset", f"{node.lineno}: {value}")
                if isinstance(value, str) and value.lower() in (
                    "iv", "option_volume", "call_volume", "put_volume", "option_open_interest",
                ):
                    yield Issue("arch_red", source, "derivative_field", f"{node.lineno}: {value}")


def trader_base_issues(root=None, rules=None, *, tracked=None, trees=None):
    """Run the same L1-L15 rules as the commit hook, CLI and unit tests."""
    from scripts import lint_trader_base as lint

    try:
        violations = lint.check(root or ROOT, rules or lint.RULES, tracked=tracked, trees=trees)
    except (OSError, ValueError) as error:
        yield Issue("arch_red", lint.DEBT_PATH, "trader_base_lint:debt", str(error))
        return
    for v in violations:
        yield Issue("arch_red", v.path, f"trader_base_lint:{v.rule}", f"{v.line}: {v.what} — {v.fix}")


def forbidden_path(path, *, official_benchmark=False):
    parts = tuple(part.lower() for part in path.parts)
    name = path.name.lower()
    return (path.suffix.lower() in (".npz", ".npy", ".pkl")
            or (not official_benchmark and any("benchmark" in part for part in parts))
            or any(any(word in part for word in ("martin-luk-", "option_volume", "trader_options", "-etf-",
                                                  "replication-jobs", "-v5-model", "implied_volatility"))
                   for part in parts)
            or name in ("iv", "iv.csv", "ledger.csv", "trades.csv", "trades.json", "holdout_ledger.jsonl")
            or name.startswith(("trades_", "ledger_", "mainleg_")))


_boundary = None


def _audit(event, args):
    if _boundary is not None:
        _boundary.event(event, args)


@contextmanager
def audited(boundary):
    global _boundary
    old, _boundary = _boundary, boundary
    bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    original = importlib.import_module
    builtin_import = builtins.__import__

    def checked_import(name, package=None):
        boundary.event("import", (name,))
        return original(name, package)

    def checked_builtin(name, globals=None, locals=None, fromlist=(), level=0):
        module = importlib.util.resolve_name("." * level + name, globals["__package__"]) if level else name
        boundary.event("import", (module,))
        for child in fromlist or ():
            boundary.event("import", (module + "." + child,))
        return builtin_import(name, globals, locals, fromlist, level)

    try:
        with patch.object(importlib, "import_module", checked_import), patch.object(builtins, "__import__", checked_builtin):
            yield
    finally:
        _boundary = old
        sys.dont_write_bytecode = bytecode


sys.addaudithook(_audit)


class RuntimeBoundary:
    """Record every denied attempt, including those caught by board fallbacks."""

    def __init__(self, root, tracked, *, live_benchmarks=False):
        self.root = root
        self.tracked = tracked
        self.violations = set()
        data = root.absolute() / "data"
        storage = data.resolve()  # the worktree may share the checkout's data directory
        packs = ("trader-benchmarks-v1", "trader-benchmarks-live") if live_benchmarks else ("trader-benchmarks-v1",)
        self.benchmark_dirs = {base / pack: storage / pack for base in (data, storage) for pack in packs}

    def event(self, event, args):
        name = args[0] if args else None
        if event in FILE_MUTATIONS or event in ("socket.connect", "socket.getaddrinfo", "subprocess.Popen", "os.system"):
            self.deny(event)
        if event == "import" and isinstance(name, str):
            if name.startswith(("studies.trader_options", "futu")):
                self.deny(name)
        if event not in ("open", "os.listdir", "os.scandir") or not isinstance(name, (str, bytes, Path)):
            return
        requested = Path(os.fsdecode(name)).absolute()
        path = requested.resolve()
        benchmark_dir = self.benchmark_dirs.get(requested.parent)
        official_benchmark = (event == "open" and requested.suffix == ".csv" and benchmark_dir is not None
                              and path == benchmark_dir / requested.name)
        is_source = path.suffix in (".py", ".pyc")
        if not is_source and (forbidden_path(path, official_benchmark=official_benchmark)
                              or (requested != path and forbidden_path(requested, official_benchmark=official_benchmark))):
            self.deny(str(path))
        if event != "open":
            return
        flags = args[2]
        if flags & (os.O_ACCMODE | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            self.deny(str(path))
        if official_benchmark:
            return
        if path.is_relative_to(self.root):
            rel = str(path.relative_to(self.root))
            if "__pycache__" in path.parts and path.suffix == ".pyc":
                rel = str(Path(importlib.util.source_from_cache(str(path))).relative_to(self.root))
            if rel not in self.tracked:
                self.deny(rel)
            if path.suffix in (".md", ".json") and path.stat().st_size > 1 << 20:
                self.deny(rel)
            if path.suffix not in (".py", ".pyc", ".json", ".md"):
                self.deny(rel)
        elif not any(path.is_relative_to(p) for p in (
            Path(sys.base_prefix).resolve(), Path(sys.prefix).resolve(), Path("/usr/share/zoneinfo"),
        )) and path not in (Path("/etc/localtime"), Path("/dev/null")):
            self.deny(str(path))

    def deny(self, name):
        self.violations.add(name)
        raise Violation(f"forbidden stock-board access: {name}")


def board_panel(market="us", *, benchmarks=False):
    import numpy as np

    sessions = np.busday_offset("2024-01-02", np.arange(285))
    d = np.arange(len(sessions))[:, None]
    j = np.arange(12)[None, :]
    close = 20 + j + d * (.035 + j * .006) + np.sin(d / 6 + j) + (d % 13 == 0) * (1 + j / 4)
    op = close + np.sin(d + j) * .45
    low = np.minimum(op, close) - 1.
    high = np.maximum(op, close) + 1.
    volume = np.broadcast_to(15_000_000 * (1 + d % 11 / 10), close.shape).copy()
    panel = dict(days=sessions.astype(str), codes=np.array([f"{market.upper()}.{i+1:04d}" for i in range(len(j[0]))]),
                 open=op, high=high, low=low, close=close, raw_close=close.copy(), volume=volume,
                 turnover=volume * close, digest="synthetic-stock-invariants", dataset="synthetic")
    if market == "us" and benchmarks:
        from studies.trader_data import BENCHMARK_SYMBOLS

        benchmark_bars = {}
        days = d[:, 0]
        for i, symbol in enumerate(BENCHMARK_SYMBOLS):
            price = 240 + 20 * i + (.36 + .03 * i) * days + 5 * np.sin(days / 23 + i / 2)
            benchmark_bars[symbol] = dict(open=.998 * price, high=1.01 * price, low=.99 * price, close=price)
        panel.update(benchmarks=benchmark_bars, benchmarks_digest=evidence_sha256(benchmark_bars))
    return panel


class MemoryDataset:
    id = "synthetic-stock-invariants"

    def __init__(self, panel):
        self.bars = panel

    def panel(self, upto=None):
        return prefix(self.bars, upto) if upto else prefix(self.bars, self.bars["days"][-1])

    def digest(self):
        return self.bars["digest"]

    def names(self):
        return {str(code): str(code) for code in self.bars["codes"]}

    def actions(self):
        return {}

    def rows(self):
        for j, code in enumerate(self.bars["codes"]):
            for d, day in enumerate(self.bars["days"]):
                yield code, day, [float(self.bars[key][d, j]) for key in
                                  ("open", "high", "low", "raw_close", "volume", "turnover")]

    def update(self):
        last = str(self.bars["days"][-1])
        return dict(last_before=last, missing=[], method="", rows=0, actions=0, expected_last_day=last)


def frozen_sample(market, *, size=16, history_size=305):
    """Take bounded code groups with enough observed history from the frozen selection period."""
    from studies import trader_data
    from studies.trader_data.dataset import FolderDataset
    from studies.trader_data.panel import assemble

    frozen = trader_data.frozen(market)
    ds = FolderDataset(frozen.root, market, end=SELECTION_END)
    stocks = {stock["code"]: stock for stock in ds.stocks()}
    retained = {}
    for code, rows in islice(groupby(ds.rows(), key=lambda row: row[0]), 256):
        if code in stocks:
            history = deque(rows, maxlen=history_size)
            if len(history) == history_size:
                retained[code] = history
        if len(retained) == size:
            break
    require(bool(retained), f"{market}: frozen price sample is empty")
    selected = [stocks[code] for code in retained]
    from studies.trend_breakout.panel import csv_rows_through
    from studies.trader_data.dataset import ACTION_COLUMNS

    actions = defaultdict(list)
    for code, day, a, b in csv_rows_through(ds.sub / "actions.csv.gz", ACTION_COLUMNS, SELECTION_END):
        if code in retained:
            actions[code].append((day, float(a), float(b)))
    actions = {code: sorted(set(rows)) for code, rows in actions.items()}
    sample = SimpleNamespace(stocks=lambda: selected,
                             rows=lambda: (row for rows in retained.values() for row in rows),
                             actions=lambda: {code: actions.get(code, []) for code in retained})
    panel = assemble(sample)
    panel = prefix(panel, SELECTION_END)  # the provider is hard-cut before adjustment too
    panel["digest"] = evidence_sha256((market, panel["days"], panel["codes"], panel["raw_close"]))
    panel["dataset"] = ds.id
    require(len(panel["days"]) > 272, f"{market}: frozen price sample lacks warmup")
    return panel


def copy_benchmarks(benchmarks, index=slice(None)):
    return {symbol: {field: values[index].copy() for field, values in bars.items()}
            for symbol, bars in benchmarks.items()}


def benchmark_sample_loader():
    """Reuse fixed benchmark inputs for stock-only perturbations, keyed by the exact cutoff."""
    from studies import trader_data

    read_benchmarks = trader_data.load_benchmarks

    @lru_cache(maxsize=8)
    def read(days, symbols, mode, end):
        return read_benchmarks(days, symbols, mode, end=end)

    def load(days, symbols=trader_data.BENCHMARK_SYMBOLS, mode="frozen", *, end=None):
        bars, digest = read(tuple(map(str, days)), tuple(symbols), mode, end)
        return copy_benchmarks(bars), digest

    return load


def prefix(panel, cut):
    import numpy as np

    mask = panel["days"] <= cut
    out = {k: v[mask] if isinstance(v, np.ndarray) and v.ndim and k != "codes" else v
           for k, v in panel.items()}
    if "benchmarks" in panel:
        out["benchmarks"] = copy_benchmarks(panel["benchmarks"], mask)
        out["benchmarks_digest"] = evidence_sha256(out["benchmarks"])
    return out


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      default=lambda obj: obj.tolist())


def same_arrays(left, right):
    """Exact equality for replay arrays, retaining the signed zeros and NaNs of the JSON comparison."""
    import numpy as np

    if isinstance(left, dict):
        return isinstance(right, dict) and left.keys() == right.keys() and all(
            same_arrays(values, right[name]) for name, values in left.items())
    a, b = np.asarray(left), np.asarray(right)
    if a.dtype != b.dtype or not np.array_equal(a, b, equal_nan=True):
        return False
    if np.issubdtype(a.dtype, np.floating):
        zero = a == 0
        return np.array_equal(np.signbit(a[zero]), np.signbit(b[zero]))
    return True


def evidence_sha256(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def fills_of(trades):
    for trade in trades:
        require(trade.get("executions"), f"{trade['code']} {trade['entry']}: missing executions")
        for fill in trade["executions"]:
            if fill["action"] != "end":
                yield trade, fill


def executions_in_range(px, trades):
    codes = {str(c): j for j, c in enumerate(px["codes"])}
    days = {str(d): i for i, d in enumerate(px["dates"])}
    for trade, fill in fills_of(trades):
        day, code = fill["time"][:10], trade["code"]
        d, j = days[day], codes[code]
        lo, hi, price, qty = px["low"][d, j], px["high"][d, j], fill["price"], fill["shares"]
        require(all(map(math.isfinite, (lo, hi, price, qty))) and lo <= price <= hi and price > 0 and qty > 0,
                f"{day} {code} {fill['action']}: {qty} shares at {price}, range [{lo}, {hi}]")


def trade_events(px, trades, decisions):
    waiting = defaultdict(deque)
    for trade, fill in sorted(fills_of(trades), key=lambda row: (row[0]["entry"], row[0]["exit"])):
        action = fill["action"]
        role = "open" if action == "entry" else "add" if action == "add" else (
            "exit" if fill is trade["executions"][-1] and trade["why"] != "end" else "reduce")
        waiting[(fill["time"][:10], trade["code"], role)].append((trade, fill))
    for decision in decisions:
        d, phase = decision.fill.session, decision.fill.phase
        queue = waiting[(str(px["dates"][d]), decision.code, decision.action)]
        if queue:
            yield d, phase, *queue.popleft()
    require(not any(waiting.values()), "actual fill missing its execution phase")


def phased_trade_events(px, trades, phases):
    """Match the engine's ordered phase timestamps to the independent fill ledger."""
    waiting = defaultdict(deque)
    for trade, fill in fills_of(trades):
        waiting[(trade['code'], trade['entry'], fill['time'][:10], fill['action'])].append((trade, fill))
    rows = {str(day): d for d, day in enumerate(px['dates'])}
    for row in phases:
        code, entry, day, action = (row[k] for k in ('code', 'entry', 'day', 'action'))
        queue = waiting[code, entry, day, action]
        require(bool(queue), f'{day} {code} {action}: unmatched phase')
        trade, fill = queue.popleft()
        require(fill['price'] == row['price'] and fill['shares'] == row['shares'],
                f'{day} {code} {action}: phase disagrees with the execution ledger')
        yield rows[day], row['phase'], trade, fill
    require(not any(waiting.values()), 'actual fill missing its execution phase')


def audit_capital(px, rules, curve, dates, trades, audit, track, ceiling=None, *, ema=None):
    """Rebuild cash, marked equity and gross from stock executions and quotes."""
    events = defaultdict(list)
    ordered = (trade_events(px, trades, audit.decisions) if audit is not None
               else phased_trade_events(px, trades, track['phases']))
    for d, phase, trade, fill in ordered:
        events[d].append((phase, trade, fill))
    reports = deque(track["fill_gross"])
    by_date = {str(day): i for i, day in enumerate(px["dates"])}
    cols = {str(code): j for j, code in enumerate(px["codes"])}
    holdings = {}
    release = allocation.release_options(getattr(rules, 'release', None))
    open_lots = {}
    release_line = (ema or {}).get(release['line']) if release and release['line'] else None
    if release and release['line']:
        require(release_line is not None, f"missing independent release input {release['line']!r}")
    cash = 1.
    traces = []

    def mark(j, d, field):
        price = float(px[field][d, j])
        if math.isfinite(price):
            return price
        for i in range(d - 1, -1, -1):
            price = float(px["close"][i, j])
            if math.isfinite(price):
                return price
        raise Violation(f"{px['dates'][d]} {px['codes'][j]}: no observed mark")

    equity = 1.
    max_weight = 0.
    peak_positions = 0
    for day, observed in zip(dates, curve, strict=True):
        d = by_date[str(day)]
        early_marks = {}
        if holdings:
            longs = sum(q * mark(j, d - 1, "close") for j, q in holdings.items() if q > 0)
            shorts = sum(-q * mark(j, d - 1, "close") for j, q in holdings.items() if q < 0)
            cash -= rules.margin_rate / 252 * max(0., longs - equity) + rules.borrow_rate / 252 * shorts
        for phase, trade, fill in events[d]:
            code, side, action = trade["code"], trade["side"], fill["action"]
            j, price, shares = cols[code], fill["price"], fill["shares"]
            increases = action in ("entry", "add")
            signed = side * shares * (1 if increases else -1)
            rate = rules.buy_cost if signed > 0 else rules.sell_cost
            flow = -signed * price - abs(signed * price) * rate
            cash += flow
            holdings[j] = holdings.get(j, 0.) + signed
            if release and action == 'entry':
                open_lots[j] = d, price, trade['stop']
            if trade["why"] != "end" and fill is trade["executions"][-1]:
                holdings.pop(j)
                open_lots.pop(j, None)
            if phase in ("open", "intraday") and action == "entry":
                early_marks[j] = price
            if not increases:
                continue
            early = phase in ("open", "intraday")
            marked = {i: q * (price if i == j else early_marks.get(i, mark(i, d, "open")) if early
                              else mark(i, d, "close")) for i, q in holdings.items()}
            nav, gross = cash + sum(marked.values()), sum(map(abs, marked.values()))
            require(nav > 0 and reports, f"{day} {code} {action}: no post-fill equity/trace")
            row = reports.popleft()
            require((row["day"], row["code"], row["action"], row["at"]) == (str(day), code, action, phase),
                    f"{day} {code} {action}: phase or sequence disagrees with fill trace")
            limit = rules.max_gross if ceiling is None else ceiling(d, phase, trade, fill)
            if ceiling is None and getattr(rules, "winner_only_leverage", False) and action == "entry" and not release:
                limit = min(1., limit)
            require(math.isfinite(row["ceiling"]) and row["ceiling"] <= limit + EPS,
                    f"{day} {code} {action}: reported ceiling {row['ceiling']} exceeds {limit}")
            require(gross / nav <= min(limit, row["ceiling"]) + EPS and abs(gross / nav - row["gross"]) <= EPS,
                    f"{day} {code} {action}: post-fee gross {gross/nav:.12g}, cap {min(limit, row['ceiling']):.12g}")
            if release:
                safe = 0.
                for i, value in marked.items():
                    opened, entry, stop = open_lots[i]
                    if value <= 0 or d <= opened or entry <= stop:
                        continue
                    first = opened if release['safe'] == 'confirmed' else d - 1
                    threshold = release['r'] - 1e-12
                    for k in range(first, d):
                        close = px['close'][k, i]
                        if math.isfinite(close) and (close - entry) / (entry - stop) >= threshold and (
                                release_line is None or (math.isfinite(release_line[k, i]) and close > release_line[k, i])):
                            safe += value
                            break
                risky = gross - safe
                require(gross / nav <= rules.max_gross + EPS,
                        f'{day} {code} {action}: total gross exceeds max_gross')
                weighted = (risky + release['haircut'] * safe) / nav
                require(weighted <= release['trial_gross'] + EPS,
                        f"{day} {code} {action}: weighted trial gross {weighted:.12g} exceeds {release['trial_gross']}")
                require(all(math.isclose(row.get(k, math.inf), v, rel_tol=EPS, abs_tol=EPS)
                            for k, v in (('risky_gross', risky), ('safe_gross', safe))),
                        f'{day} {code} {action}: reported risky/safe gross disagrees with ledger')
            max_weight = max(max_weight, abs(marked[j]) / nav)
            peak_positions = max(peak_positions, len(holdings))
        equity = cash + sum(q * mark(j, d, "close") for j, q in holdings.items())
        require(math.isclose(equity, float(observed), rel_tol=EPS, abs_tol=EPS),
                f"{day}: cash + holdings {equity:.12g} differs from equity {observed:.12g}")
        traces.append((cash, tuple(sorted(holdings.items()))))
    require(not reports, "unmatched post-fill traces")
    return traces, peak_positions, max_weight


def replay(px, ema, rules, book, end=None, *, engine=None, timing=None, **options):
    from . import system, systems
    from .execution import ExecutionAudit
    from .contract import Timing

    engine = engine or system.simulate
    audit = ExecutionAudit(timing or Timing(paths=(systems.EP_OPEN, systems.RESTING, systems.CLOSE)))
    track = {"fill_gross": []}
    curve, dates, trades = engine(px, ema, rules, book, str(px["dates"][0]), end or str(px["dates"][-1]),
                                  audit=True, track=track, execution_audit=audit, **options)
    return curve, dates, trades, audit, track


def micro_panel():
    import numpy as np

    shape = (4, 3)
    return dict(dates=np.array(["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]),
                codes=np.array(["US.A", "US.B", "US.C"]), open=np.full(shape, 100.),
                high=np.full(shape, 104.), low=np.full(shape, 99.), close=np.full(shape, 103.))


def micro_rules(**overrides):
    from .system import Rules

    return Rules(**dict({"trail": "", "trims": (), "max_open": 3, "max_new_all": 3,
                         "gross_cost": True, "strict_batch_gross": True,
                         "intraday_kinds": ("open", "rest"), "buy_cost": .002, "sell_cost": .002}, **overrides))


def verify_entry_stop(engine=None):
    for kind, price, low, expected in (
        ("open", 100., 96., True), ("open", 100., 99., False),
        ("rest", 102., 96., True), ("close", 103., 96., False),
    ):
        px = micro_panel()
        px["low"][0, 0] = low
        # A touched stop must be handled by the engine even if the adapter supplied only the order.
        book = [[(0, 0, 1, price, 98., kind, None)], [], [], []]
        trade_rows = replay(px, {}, micro_rules(), book, engine=engine)
        trades, audit = trade_rows[2:4]
        require(len(trades) == 1, f"{kind} {low}: fixture must actually enter")
        events = trades[0]["executions"]
        if expected:
            require(len(events) == 2 and events[1]["action"] in ("stop", "stop_day0")
                    and events[1]["time"] == events[0]["time"] and events[1]["price"] == 98.,
                    f"{kind} low={low}: entry-day stop 98 missing, executions={events}")
            if kind == "rest":
                require(audit.path_unknown == [("US.A", 0)], "resting entry and stop must mark path_unknown")
        else:
            require(trades[0]["why"] == "end", f"{kind} low={low}: position stopped retroactively")


def competition_orders(px, side, open_first=True):
    """One open fill at equality, a duplicate path and a later touch on a different name."""
    from .shorts import OPEN_FIRST

    early = -OPEN_FIRST if open_first else 0
    touch = 102. if side > 0 else 98.
    book = [(early, 0, side, 100., 95. if side > 0 else 105., "open", None)]
    for j in (0, 1):
        extreme = px["high" if side > 0 else "low"][0, j]
        if (extreme - touch) * side >= 0:
            book.append((-1, j, side, touch, 95. if side > 0 else 105., "rest", None))
    return [book, [], [], []]


def verify_open_first(order_builder=competition_orders):
    for side in (1, -1):
        a = micro_panel()
        a["high"][0, 0] = a["close"][0, 0] = a["open"][0, 0]
        a["low"][0, :2] = 99.
        a["high"][0, 1] = a["close"][0, 1] = 101.
        b = {k: v.copy() for k, v in a.items()}
        key = "high" if side > 0 else "low"
        b[key][0, 1] = 103. if side > 0 else 97.
        rules = micro_rules(max_open=1, max_new_all=1)
        expected = None
        for px in (a, b):
            curve, dates, trades, audit, track = replay(px, {}, rules, order_builder(px, side))
            actual = [(phase, t["code"], e["price"], e["shares"])
                      for _, phase, t, e in trade_events(px, trades, audit.decisions) if e["action"] == "entry"]
            require(len(actual) == 1 and actual[0][:3] == ("open", "US.A", 100.),
                    f"side {side}: later touch displaced the opening fill: {actual}")
            require(expected is None or expected == actual, f"side {side}: opening quantities changed")
            expected = actual
            executions_in_range(px, trades)
            audit_capital(px, rules, curve, dates, trades, audit, track)
        # Another valid touching route for the same symbol may not create a second position.
        a[key][0, 0] = 103. if side > 0 else 97.
        outcome = replay(a, {}, micro_rules(), order_builder(a, side))
        entries = [fill for trade, fill in fills_of(outcome[2]) if trade["code"] == "US.A" and fill["action"] == "entry"]
        require(len(entries) == 1 and entries[0]["price"] == 100., f"side {side}: duplicate path changed opening entry")


def verify_exposure(engine=None):
    px = micro_panel()
    rules = micro_rules(risk=.2, max_position=.8, max_gross=1., add_frac=5., add_r=.1)
    book = [[(0, 0, 1, 100., 95., "open", None),
             (1, 1, -1, 98., 105., "rest", None)], [], [], []]
    px["low"][0, 1] = 97.
    px["close"][1, 0] = px["high"][1, 0] = 120.
    px["open"][1, 0] = 105.
    px["close"][1:, 1] = px["high"][1:, 1] = 104.5
    result = replay(px, {}, rules, book, engine=engine)
    executions_in_range(px, result[2])
    audit_capital(px, rules, *result)
    require(len(result[4]["fill_gross"]) >= 2, "exposure fixture must fill both sides of the batch")
    require(result[4]["gross"][1] > rules.max_gross, "exposure fixture must drift beyond the ceiling")
    require(not any(fill["action"] == "add" for _, fill in fills_of(result[2])),
            "an add was admitted after passive drift exceeded the cap")
    room = micro_rules(risk=.005, max_position=.3, max_gross=1.5, add_frac=.5, add_r=.1)
    add_result = replay(px, {}, room, book, engine=engine)
    audit_capital(px, room, *add_result)
    require(any(fill["action"] == "add" for _, fill in fills_of(add_result[2])),
            "exposure fixture must also exercise an add with available room")


def compare_prefix(build, panel, cuts, full=None):
    """Compare replay observables and a full-input run ending at each cut (pending orders included)."""
    full = build(panel, None) if full is None else full
    for cut in cuts:
        short = build(prefix(panel, cut), cut)
        cut_full = build(panel, cut)
        n = len(short["curve"])
        for key in ("entries", "pools", "signals", "arrays", "rules", "trades", "pending", "fees", "curve"):
            a, b = cut_full[key], short[key]
            same = same_arrays(a, b) if key in ("pools", "signals", "arrays", "curve") else canonical(a) == canonical(b)
            require(same, f"{cut}: prefix {key} differs")
        require(same_arrays(full["curve"][:n], short["curve"]), f"{cut}: equity prefix differs")
        require(canonical(full["events"][:n]) == canonical(short["events"]), f"{cut}: executions prefix differs")
        require(canonical(full["cash"][:n]) == canonical(short["cash"]), f"{cut}: cash or holdings prefix differs")


def adjusted_prefix():
    """Exercise the shared assembler with an ex-date and a listing beyond the cutoff."""
    from studies.trader_data.panel import assemble
    import numpy as np

    p = board_panel()
    d = -2
    cutoff = p["days"][d]
    old = MemoryDataset(prefix(p, cutoff))
    new = MemoryDataset(p)
    code = str(p["codes"][0])
    ipo = "US.FUTURE"
    future = str(p["days"][-1])
    new.actions = lambda: {code: [(future, .5, 0.)]}
    old.stocks = lambda: [{"code": c} for c in old.names()]
    new.stocks = lambda: old.stocks() + [{"code": ipo}]
    original = new.rows
    new.rows = lambda: (*original(), (ipo, future, (20., 21., 19., 20., 1e6, 2e7)))
    before, after = assemble(old), prefix(assemble(new), cutoff)
    require(np.all(np.isnan(after["raw_close"][:, -1])), "future listing has historical bars")
    require(np.array_equal(before["raw_close"], after["raw_close"][:, :-1], equal_nan=True),
            "future action or listing changed raw history")
    for field in ("open", "high", "low", "close", "volume"):
        require(np.array_equal(before[field], after[field][:, :-1], equal_nan=True),
                f"{cutoff}: future split already changes {field} at the shared panel boundary")


def bounded_data_prefix():
    """Exercise the bounded panel loader with an ex-date and a listing beyond the cutoff."""
    import gzip
    from tempfile import TemporaryDirectory

    import numpy as np
    from studies import trader_data
    from . import panels

    cutoff, future = "2025-01-30", "2025-01-31"
    with TemporaryDirectory() as directory:
        root = Path(directory)
        folder = root / "data" / trader_data.DEFAULT_TAG / "us"
        folder.mkdir(parents=True)
        universe = folder / "universe.json"
        universe.write_text('{"stocks":[{"code":"US.A"}]}', encoding="utf-8")
        bars = folder / "bars_raw.csv.gz"
        bars.write_bytes(gzip.compress(
            b"code,date,open,high,low,close,volume,turnover\nUS.A,2025-01-30,20,21,19,20,1000000,20000000\n"))
        actions = folder / "actions.csv.gz"
        actions.write_bytes(gzip.compress(b"code,ex_date,factor_a,factor_b\n"))
        with patch.object(trader_data, "ROOT", root), patch.dict(os.environ, {"TRADER_DATA_TAG": trader_data.DEFAULT_TAG}):
            before = panels.load("us", cutoff, "frozen", bounded=True)
            universe.write_text('{"stocks":[{"code":"US.A"},{"code":"US.FUTURE"}]}', encoding="utf-8")
            with gzip.open(bars, "at", encoding="utf-8") as stream:
                stream.write(f"US.A,{future},10,11,9,10,2000000,20000000\n"
                             f"US.FUTURE,{future},20,21,19,20,1000000,20000000\n")
            with gzip.open(actions, "at", encoding="utf-8") as stream:
                stream.write(f"US.A,{future},0.5,0\n")
            after = panels.load("us", cutoff, "frozen", bounded=True)
            from studies.trader_data.panel import assemble
            unbounded = assemble(trader_data.frozen("us"))
            require(before["open"][0, 0] != unbounded["open"][0, 0], "fixture split did not adjust the unbounded panel")
    require(np.array_equal(before["days"], after["days"]), "post-cutoff session in the bounded panel")
    require(np.all(np.isnan(after["raw_close"][:, -1])), "future listing has historical bars")
    require(np.array_equal(before["raw_close"], after["raw_close"][:, :-1], equal_nan=True),
            "future action or listing changed raw history")
    for field in ("open", "high", "low", "close", "volume"):
        require(np.array_equal(before[field], after[field][:, :-1], equal_nan=True),
                f"{cutoff}: future split already changes {field} at the shared panel boundary")


def array_view(panel, market):
    import numpy as np
    from studies.trader_screens.screens import Feat

    p = {k: v.copy() if isinstance(v, np.ndarray) else v for k, v in panel.items()}
    f = Feat(p, market)
    out = dict(days=p["days"], codes=p["codes"], market=market, F=f,
               open=f.o, high=f.h, low=f.l, close=f.c, turnover=f.turnover, raw=f.raw,
               volume=f.v, to20=f.to20, adr=f.adr, has=np.isfinite(f.c), digest=p["digest"])
    if "benchmarks" in p:
        out.update(benchmarks=copy_benchmarks(p["benchmarks"]), benchmarks_digest=p["benchmarks_digest"])
    return out


def strategy_inputs(study, config, a):
    trace = {}
    book, rules, mask, pool = study.build(a, config, trace)
    ema = study.ema_inputs(a, pool, rules)
    return a, book, rules, mask, pool, ema, study.px(a)


def strategy_replay(study, config, panel, market, end=None, *, timing=None, arrays=None, prepare=None):
    import numpy as np

    if prepare is None:
        prepared = strategy_inputs(study, config, array_view(panel, market) if arrays is None else arrays(panel))
    else:
        prepared = prepare(panel)
    a, book, rules, mask, pool, ema, px = prepared
    end = end or str(a["days"][-1])
    n = int(np.searchsorted(a["days"], end, side="right"))
    result = replay(px, ema, rules, book, end, timing=timing)
    curve, dates, trades, audit, track = result
    executions_in_range(px, trades)
    capital, peak, weight = audit_capital(px, rules, *result, ema=ema)
    events = [[] for _ in range(n)]
    for d, phase, trade, fill in trade_events(px, trades, audit.decisions):
        events[d].append((trade["code"], trade["side"], phase, fill))
    return dict(curve=curve, events=events, cash=capital, entries=book[:n],
                pools={"eligible": pool[:n], **{k: v[:n] for k, v in (a.get("kind_pools") or {}).items()}},
                signals=mask[:n], arrays={k: v[:n] for k, v in ema.items()}, rules=asdict(rules),
                trades=trades, pending=[(t["code"], t["state"]) for t in trades if t["why"] == "end"],
                fees=track["margin"], capital_rules=rules, peak=peak, weight=weight)


def perturb(panel, day, field):
    p = {key: value.copy() if hasattr(value, "shape") else value for key, value in panel.items()}
    if field.startswith("benchmark:"):
        symbol = field.removeprefix("benchmark:")
        p["benchmarks"] = copy_benchmarks(panel["benchmarks"])
        for values in p["benchmarks"][symbol].values():
            values[day] *= .55
        p["benchmarks_digest"] = evidence_sha256(p["benchmarks"])
        return p
    if field == "high":
        p[field][day] *= 1.12
    elif field == "low":
        p[field][day] *= .94
    elif field == "close":
        p[field][day] = p["low"][day] * .75 + p["high"][day] * .25
        p["raw_close"][day] = p[field][day]
    else:
        p[field][day, ::2] *= 3
        p[field][day, 1::2] *= .25
    p["digest"] = evidence_sha256((p["digest"], str(p["days"][day]), field))
    return p


def same_day(build, panel, base):
    def phase_orders(events, phases):
        return [(c, s, phase, fill) for c, s, phase, fill in events if phase in phases]

    for d in (len(panel["days"]) - 5, len(panel["days"]) - 1):
        cut = str(panel["days"][d])
        for field in ("high", "low", "close", "volume", "turnover"):
            changed = build(perturb(panel, d, field), cut)
            phases = ("open",) if field in ("low", "high") else ("open", "intraday")
            require(canonical(changed["events"][:d]) == canonical(base["events"][:d]),
                    f"{cut}: {field} changed prior executions")
            require(canonical(phase_orders(changed["events"][d], phases)) ==
                    canonical(phase_orders(base["events"][d], phases)),
                    f"{cut}: {field} changed {phases} executions")
            if field in ("volume", "turnover"):
                def close_priority(book):
                    rows = sorted(book[d], key=lambda e: e[0])
                    return [(e[1], e[2], e[5]) for e in rows]

                a, b = close_priority(base["entries"]), close_priority(changed["entries"])
                shared = set(a) & set(b)
                require([r for r in a if r in shared] == [r for r in b if r in shared],
                        f"{cut}: {field} reordered common candidates")
                require(same_arrays(changed["pools"], {k: v[:d+1] for k, v in base["pools"].items()}),
                        f"{cut}: {field} changed eligibility known before today's session")


def verify_benchmark_causality(study, cfg):
    import numpy as np

    panel = board_panel(benchmarks=True)
    d = len(panel["days"]) - 5
    cut = str(panel["days"][d])
    shocked = perturb(panel, d, "benchmark:US.QQQ")
    iwm_shock = perturb(panel, d, "benchmark:US.IWM")
    relative = "rs5_vs_qqq_pct"

    def outputs(bars):
        a = array_view(bars, "us")
        return {"benchmark_index_tier": study.index_tier(a, cfg),
                relative: study.features(a, columns=(relative,), cfg=cfg)[relative]}

    base, short, changed = (outputs(bars) for bars in (panel, prefix(panel, cut), shocked))
    for field, values in base.items():
        require(np.array_equal(values[:d+1], short[field], equal_nan=True), f"{cut}: {field} differs on prefix")
        require(np.array_equal(values[:d], changed[field][:d], equal_nan=True),
                f"{cut}: {field} reads a future benchmark bar")
        require(not np.array_equal(values[d], changed[field][d], equal_nan=True),
                f"{cut}: {field} did not respond to the benchmark shock")
    tier = "benchmark_index_tier"
    iwm = outputs(iwm_shock)
    require(np.array_equal(base[tier][:d], iwm[tier][:d]), f"{cut}: {tier} reads a future IWM bar")
    require(base[tier][d] + 1 == changed[tier][d] == iwm[tier][d], f"{cut}: {tier} did not count each ETF once")
    require(np.array_equal(base[relative], iwm[relative], equal_nan=True), f"{cut}: {relative} depends on IWM")

    before, after = (strategy_replay(study, cfg, bars, "us", cut) for bars in (panel, shocked))
    for field in ("events", "cash", "curve"):
        require(canonical(before[field]) == canonical(after[field]),
                f"{cut}: benchmark close changed {field} before it was available for execution")


def flatten(config, parent=""):
    for field, value in config.items():
        path = f"{parent}{field}"
        if isinstance(value, dict) and field != "short" and value:
            yield from flatten(value, path + ".")
        else:
            yield path, value


_MISSING = object()


def runtime_leaf(rules, field):
    """The running rules' value at a dotted field ('release.haircut', 'exposure.trial_gross'); _MISSING if absent."""
    value = rules
    for part in field.split("."):
        if not isinstance(value, dict) or part not in value:
            return _MISSING
        value = value[part]
    return value


def active_problems(profile, config, rules, defaults, *, market="us"):
    effective = dict(flatten(config))
    claimed = {}
    for mechanism in profile["mechanisms"]:
        params = mechanism.get("market_params", {}).get(market, mechanism.get("params", {}))
        for path, expected in params.items():
            field = path.removeprefix("rule_opts.")
            if field in rules and (path == field or path.startswith("rule_opts.")):
                actual = rules[field]
            elif path.startswith("rule_opts.") and "." in field:
                leaf = runtime_leaf(rules, field)     # a nested running rule (release, exposure): its own leaf
                actual = None if leaf is _MISSING else leaf
            else:
                actual = effective.get(path)
            same = actual is not None and canonical(expected) == canonical(actual)
            if mechanism["status"] == "active":
                if path in claimed and canonical(claimed[path]) != canonical(expected):
                    yield f"{path}: conflicting active values"
                claimed[path] = expected
                if not same:
                    yield f"{mechanism['id']} {path}: expected {expected!r}, effective {actual!r}"
            elif same and actual not in (False, None, "", (), [], {}):
                yield f"{mechanism['id']} {path}: {mechanism['status']} parameter still effective"
    for path, value in effective.items():
        if path not in claimed and path.removeprefix("rule_opts.") not in claimed and value not in (
            False, None, "", (), [], {},
        ):
            yield f"{path}: enabled configuration has no active mechanism"
    for field, value in rules.items():
        if field in ("buy_cost", "sell_cost", "margin_rate", "borrow_rate"):
            continue
        if canonical(value) != canonical(defaults.get(field)) and value not in (False, None, "", (), [], {}):
            if isinstance(value, dict) and all(
                path in claimed for path, _ in flatten({field: value}, "rule_opts.")
            ):
                continue
            if field not in claimed and "rule_opts." + field not in claimed and not any(
                path.startswith(("trade.", "short.")) and path.endswith("." + field) for path in claimed
            ):
                if field not in ("intraday_kinds", "short_max_days") or not any(
                    m["status"] == "active" and m["layer"] in ("entry", "execution", "short")
                    for m in profile["mechanisms"]
                ):
                    yield f"Rules.{field}: effective override has no active mechanism"


def fit_problems(model, hints, *, size_bytes=None):
    if hints != {"tickets": False, "dates": False}:
        yield "hindsight ticket/date hints"
    if model is None:
        return
    if not isinstance(model, dict):
        yield "preference JSON must be an object"
        return
    if model.get("mode") in ("quote_intervals", "rank_logistic", "unimodal_nb") or "features" in model:
        from .onboard import _validate_preference_model

        try:
            yield from _validate_preference_model(model, size_bytes=size_bytes)
        except (TypeError, ValueError, OverflowError) as error:
            yield f"invalid preference model: {error}"
        return
    fit = model.get("fit", {})
    if not isinstance(fit, dict):
        yield "empirical preference requires fit metadata object"
        return
    start, end, last = (fit.get(k) for k in ("start", "end", "panel_last_day"))
    try:
        from datetime import date
        start, end, last = [date.fromisoformat(value) for value in (start, end, last)]
        if not start <= last <= end <= date.fromisoformat(SELECTION_END):
            yield "fit panel reaches beyond the frozen fit.end or the selection window"
    except (TypeError, ValueError):
        yield "missing or invalid fit dates"
    if not fit.get("data") or not fit.get("trades"):
        yield "missing fit data or fit trade identity"


def verify_fit_boundary():
    """Exercise the normal fitting entry point with a later bar and label on offer."""
    from . import twin_kit

    panel = board_panel()
    days = panel["days"]
    cutoff = str(days[-2])
    spec = {"fit": {"start": str(days[30]), "end": cutoff, "features": ["close"],
                    "liquidity": ["close", 1.]}}
    known_day, later_day = str(days[-5]), str(days[-1])
    labels = [SimpleNamespace(id=name, ticker="0001", side="long", dated=True, precision="exact",
                              entry_date=day, window_lo=day, window_hi=day)
              for name, day in (("known", known_day), ("future", later_day))]
    study = SimpleNamespace(feature=lambda a, name: a[name], trades=lambda: labels)

    def load(market, mode, upto=None):
        require(upto == cutoff and mode == "frozen", "fitter failed to request the frozen selection prefix")
        return array_view(prefix(panel, upto), market)

    with patch.object(twin_kit, "spec", return_value=spec), patch.object(twin_kit, "study_of", return_value=study):
        with patch.object(twin_kit, "panel", side_effect=load):
            model = twin_kit.fit("fixture", write=False)
        require(model["fit"]["trades"] == ["known"], "selection fit incorporated a future label")
        with patch.object(twin_kit, "panel", return_value=array_view(panel, "us")):
            try:
                twin_kit.fit("fixture", write=False)
            except AssertionError as error:
                require("fit.end" in str(error), str(error))
            else:
                raise Violation("fitter accepted a panel extending past fit.end")


def verify_bounded_fit(fit):
    """Refit through the real folder loader before and after adding a post-cutoff split."""
    import csv
    import gzip
    from tempfile import TemporaryDirectory

    import numpy as np

    from studies import trader_data
    from studies.trader_data.dataset import COLUMNS
    from . import ledger

    panel = board_panel(benchmarks=True)
    panel["days"] = np.busday_offset(SELECTION_END, np.arange(3 - len(panel["days"]), 3)).astype(str)
    code = str(panel["codes"][0])
    day = str(panel["days"][-4])
    label = SimpleNamespace(id="known", ticker=code.removeprefix("US."), side="long", dated=True,
                            precision="exact", entry_date=day, window_lo=day, window_hi=day)
    with TemporaryDirectory() as directory:
        root = Path(directory)
        folder = root / "data" / trader_data.DEFAULT_TAG / "us"
        folder.mkdir(parents=True)
        (folder / "universe.json").write_text(json.dumps({"stocks": [{"code": c} for c in panel["codes"]]}),
                                              encoding="utf-8")
        with gzip.open(folder / "bars_raw.csv.gz", "wt", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(COLUMNS)
            writer.writerows((code, day, *values) for code, day, values in MemoryDataset(panel).rows())
        actions = folder / "actions.csv.gz"
        actions.write_bytes(gzip.compress(b"code,ex_date,factor_a,factor_b\n"))
        benchmark_folder = root / "data" / trader_data.benchmarks.DEFAULT_TAG
        benchmark_folder.mkdir()
        for symbol, bars in panel["benchmarks"].items():
            with (benchmark_folder / f"{symbol}.csv").open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(("time_key", "open", "high", "low", "close"))
                writer.writerows(zip(panel["days"], bars["open"], bars["high"], bars["low"], bars["close"]))
        benchmark_actions = benchmark_folder / "actions.csv"
        benchmark_actions.write_text("code,ex_date,factor_a,factor_b\n", encoding="utf-8")

        with patch.object(trader_data, "ROOT", root), patch.dict(os.environ, {"TRADER_DATA_TAG": trader_data.DEFAULT_TAG}), \
                patch.object(trader_data.panel, "CACHE", root / "cache"), \
                patch.object(trader_data.benchmarks, "BENCHMARKS", benchmark_folder), \
                patch.object(trader_data.LiveDataset, "update", side_effect=Violation("fit attempted a live update")), \
                patch.object(ledger, "load", return_value=[label]):
            before = fit(write=False)
            with gzip.open(actions, "at", encoding="utf-8") as stream:
                stream.write(f"{code},{panel['days'][-1]},0.3333333333333333,0\n")
            with benchmark_actions.open("a", encoding="utf-8") as stream:
                stream.write(f"US.QQQ,{panel['days'][-1]},0.5,-1.0\n")
            after = fit(write=False)
            digest = trader_data.frozen("us", end=SELECTION_END).digest()

    require(canonical(before) == canonical(after), "future corporate action changed the fitted model")
    require(before["fit"]["data"] == digest, "fit did not use the bounded dataset digest")
    require(before["fit"]["trades"] == [label.id] and before["positives"] > 0,
            "bounded fit fixture did not train on the known label")


def verify_twin_bounded_fit():
    """Check twin_kit against a post-cutoff split through its normal frozen-data loader."""
    from . import ledger, twin_kit

    spec = {"fit": {"start": "2024-01-02", "end": SELECTION_END, "features": ["close"],
                    "liquidity": ["close", 1.]}}
    study = SimpleNamespace(feature=lambda a, name: a[name], trades=lambda: ledger.load(None))
    with patch.object(twin_kit, "spec", return_value=spec), patch.object(twin_kit, "study_of", return_value=study):
        verify_bounded_fit(lambda *, write: twin_kit.fit("fixture", write=write))


def funnel_problems(report, expected_keys):
    from .funnel import LAYERS

    legs = report["per_leg"]
    actual = Counter(row["key"] for row in legs)
    if actual != Counter(expected_keys) or len(actual) != len(legs):
        yield "true-ticket denominator or unique leg keys changed"
    for rows, counts in [(legs, report["total"]), *(
        ([row for row in legs if row["year"] == year], group) for year, group in report["annual"].items()
    )]:
        layers = Counter(row["layer"] for row in rows)
        if counts["n"] != len(rows) or dict(counts["layers"]) != {k: layers[k] for k in LAYERS} or set(layers) - set(LAYERS):
            yield "funnel first-failure layers do not conserve the denominator"
        if counts["early_peak_held"] != layers["L6"] or counts["early_peak_held"] > counts["peak_held"]:
            yield "early/peak coverage contradicts first-failure layers"
    if sum(row["n"] for row in report["annual"].values()) != len(legs):
        yield "annual funnel partitions do not conserve the denominator"


def dated_ledger_in(path, market, start="2024-01-02", end=SELECTION_END):
    """Whether a trade ledger holds a dated (exact or chart) trade of this market entered in the selection period: the
    rows' own market (ledger.market: '09992' HK, '600000' A-shares), not the study's home markets."""
    from .ledger import market as ledger_market

    if not path or not Path(path).is_file():
        return False
    with Path(path).open(encoding="utf-8", newline="") as fh:
        return any(row["precision"] in ("exact", "chart") and start <= row["entry_date"] <= end
                   and ledger_market(row["ticker"]) == market
                   for row in csv.DictReader(fh))


def evidence_problems(trader, receipt, identity, *, has_ledger):
    if not isinstance(receipt, dict) or receipt.get("identity") != identity:
        yield "missing or stale selection-period replay evidence"
        return
    account = receipt["account"]
    yield from hard_lines.account_problems(trader, account["closed"], account["win_rate"],
                                          account["opened_by_year"], account["return"], years=("2024", "2025"))
    yield from hard_lines.limits_problems(account["max_position"], account["max_open"], account["daily_cap"])
    if has_ledger:
        if not receipt.get("expected_legs") or not receipt.get("funnel"):
            yield "dated ledger lacks a measured funnel"
            return
        yield from funnel_problems(receipt["funnel"], receipt["expected_legs"])
        floor = receipt.get("min_early_peak_held")
        if type(floor) is not int or floor < 0 or receipt["funnel"]["total"]["early_peak_held"] < floor:
            yield "early peak-held count below its preregistered floor"


def main_source_digest(tracked):
    h = hashlib.sha256()
    for file in sorted(tracked):
        if (file.startswith(("studies/trader_", "studies/trend_breakout/"))
                or "/replicate.py" in file or file.endswith("/TRADER_PROFILE.json")) and file.endswith((".py", ".json")):
            if "/reports/" in file or "/tests/" in file:
                continue
            p = ROOT / file
            if p.is_file():
                h.update(file.encode() + b"\0" + hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()


def runtime_checks(tracked, names=None, markets=("us", "hk", "cn")):
    import numpy as np
    from studies import trader_data
    from studies.trader_data import panel as stock_panel
    from studies.trader_screens import board, data, intraday, scan
    from . import runner, system, systems

    fixtures = {m: MemoryDataset(board_panel(m)) for m in markets}

    def dataset(market, mode=None):
        return fixtures[market]

    def load(market, mode=None, upto=None, **kwargs):
        return dataset(market, mode).panel(upto)

    def provisional(market, only):
        p = fixtures[market].bars
        last = str(p["days"][-1])
        day = str(np.busday_offset(last, 1))
        tz = intraday.ZoneInfo(intraday.ZONE[market])
        hour = {"us": "15:45", "hk": "15:45", "cn": "14:45"}[market]
        now = datetime.fromisoformat(day + "T" + hour).replace(tzinfo=tz)
        snaps = {code: dict({k: float(p[k][-1, j]) for k in (
            "open", "high", "low", "close", "volume", "turnover")}, prev_close=float(p["raw_close"][-1, j]),
            time=now.isoformat(), trading=True) for j, code in enumerate(p["codes"])}
        return intraday.run(market, now=now, provider=SimpleNamespace(snapshot=lambda codes: snaps),
                            calendar=lambda start, end: {last: "WHOLE", day: "WHOLE"},
                            board=scan.with_confidence, only=only, log=lambda _: None)

    def verify_board(result, expected):
        actual = [row["id"] for row in result["traders"]]
        require(sorted(actual) == sorted(expected),
                f"expected board systems {expected}, received {actual}, diagnostics={result['unavailable']}")
        board.render([result])

    calls = []
    simulate = system.simulate

    def observed(*args, **options):
        calls.append(1)
        return simulate(*args, **options)

    def check(subject, function, *, live_benchmarks=False):
        boundary = RuntimeBoundary(ROOT, tracked, live_benchmarks=live_benchmarks)
        try:
            with audited(boundary), redirect_stdout(io.StringIO()), np.errstate(all="ignore"):
                function()
        except Exception as error:
            yield Issue("arch_red", subject, "runtime", f"{type(error).__name__}: {error}")
        for access in sorted(boundary.violations):
            yield Issue("arch_red", subject, "runtime_access", access)

    with ExitStack() as stack:
        # the fixtures below are patched into this process: the board replays here, not in replay.py children
        stack.enter_context(patch.object(scan, "isolated", lambda panel: False))
        stack.enter_context(patch.object(trader_data, "dataset", dataset))
        stack.enter_context(patch.object(trader_data, "load", load))
        stack.enter_context(patch.object(trader_data, "load_benchmarks", benchmark_sample_loader()))
        stack.enter_context(patch.object(stock_panel, "build", lambda ds, **kw: ds.panel()))
        stack.enter_context(patch.object(data, "industries", return_value={}))
        stack.enter_context(patch.object(system, "simulate", observed))
        # The real CLI refresh branch is used, with only its stock provider replaced.
        if "us" in fixtures:
            yield from check("scan refresh/us", lambda: scan.main(["refresh", "us"]))
        for market in fixtures:
            roster = systems.board(market)
            default = [s for s in roster if names is None or s.id in names]
            if roster and not default:
                continue
            ids = [s.id for s in default]
            yield from check("scan " + market, lambda: verify_board(scan.run(market, only=ids), ids),
                             live_benchmarks=True)
            provisional_ids = [s.id for s in default if not getattr(s, "skip_provisional", False)]
            yield from check("provisional " + market, lambda: verify_board(provisional(market, ids), provisional_ids),
                             live_benchmarks=True)
        for registered in systems.board(versions=True):
            if names is not None and registered.id not in names:
                continue
            for market in (m for m in registered.markets if m in fixtures):
                def run_one():
                    calls.clear()
                    result = scan.run(market, mode="frozen", only={registered.id})
                    verify_board(result, (registered.id,))
                    require(len(calls) == 1,
                            f"{registered.id}: board did not call shared system.simulate")
                yield from check(registered.id + "/" + market, run_one)


def registration_issues(registered):
    from . import systems
    from .contract import Timing

    if registered.board_run is not None:
        yield Issue("arch_red", registered.id, "board_run", "private dispatch is reachable from the board")
    if registered.instrument != "stock":
        yield Issue("arch_red", registered.id, "instrument", f"{registered.instrument!r}, expected 'stock'")
    for market in registered.markets:
        declaration = registered.timing or systems.REGISTERED_TIMING.get(registered.id, {})
        timing = Timing(**(declaration(market) if callable(declaration) else declaration))
        for problem in timing.problems():
            yield Issue("causal_red", registered.id + "/" + market, "timing", problem)


def check_registered(registered, market, receipts, code_digest, data_digest, samples, tracked, placebo_ranks,
                     *, load_benchmarks=None, expand_sample=None, fixture_coverage=None):
    from studies import trader_data
    from . import panels, preference, systems
    from .contract import profile

    subject = f"{registered.id}/{market}"
    trader = registered.trader or registered.id
    try:
        p = registered.profile
        require(p is not None, "missing TRADER_PROFILE.json")
    except Exception as exc:
        yield Issue("behavior_red", subject, "profile", str(exc))
        p = None
    if p:
        want = hard_lines.win_rate_limit(trader)
        got = p["scoring"].get("hard_lines", {}).get("win_rate_max", want)
        if got != want:
            yield Issue("behavior_red", subject, "win_rate_ceiling", f"profile {got}, central stock limit {want}")
        for mechanism in profile.active(p):
            params = mechanism.get("market_params", {}).get(market, mechanism.get("params", {}))
            if not registered.trader and params.get("entry_day_stop") is False:
                yield Issue("causal_red", subject, "entry_day_stop_off", mechanism["id"])

    if registered.board_run is not None or registered.instrument != "stock":
        return
    boundary = RuntimeBoundary(ROOT, tracked)
    try:
        with audited(boundary):
            st, cfg = registered.load()
            if getattr(registered, "config_for", None):
                cfg = systems.effective_config(registered, market)
        if market not in samples:
            return  # the unavailable market sample already emitted one gate failure
        panel = samples[market]

        def arrays(bars):
            ds = MemoryDataset(bars)
            with patch.object(panels, "load", side_effect=lambda _m, upto=None, mode=None: ds.panel(upto)), \
                    patch.object(trader_data, "load_benchmarks", load_benchmarks or trader_data.load_benchmarks):
                return st.arrays(market, mode="frozen")

        full_bars = full_inputs = None

        def prepare(bars):
            nonlocal full_bars, full_inputs
            if bars is not panel:
                return strategy_inputs(st, cfg, arrays(bars))
            # The same full panel feeds several end dates. Rebuild truncated and perturbed inputs separately.
            if bars is not full_bars:
                full_bars, full_inputs = bars, strategy_inputs(st, cfg, arrays(bars))
            return full_inputs

        def build(bars, end):
            with audited(boundary), patch.object(trader_data, "dataset", return_value=MemoryDataset(bars)):
                result = strategy_replay(st, cfg, bars, market, end, prepare=prepare)
            require(not boundary.violations, "registered study suppressed a forbidden access")
            return result

        def check_causality(bars, replay):
            for action, check in (
                ("prefix", lambda: compare_prefix(build, bars, [bars["days"][i] for i in (255, 272)], replay)),
                ("same_day", lambda: same_day(build, bars, replay)),
            ):
                try:
                    check()
                except Exception as error:
                    yield Issue("causal_red", subject, action, f"{type(error).__name__}: {error}")

        base = build(panel, None)
        yield from check_causality(panel, base)
        expanded = not any(base["events"]) and expand_sample is not None
        if expanded:
            for panel in expand_sample(market):
                base = build(panel, None)
                yield from check_causality(panel, base)
                if any(base["events"]):
                    break
    except Exception as error:
        for access in sorted(boundary.violations):
            yield Issue("arch_red", subject, "runtime_access", access)
        yield Issue("causal_red", subject, "replay", f"{type(error).__name__}: {error}")
        return

    if registered.id == "martin_luk" and market == "us":
        try:
            with audited(boundary):
                verify_benchmark_causality(st, cfg)
        except Exception as error:
            yield Issue("causal_red", subject, "benchmark_causality", f"{type(error).__name__}: {error}")

    for access in sorted(boundary.violations):
        yield Issue("arch_red", subject, "runtime_access", access)
    executed = sum(map(len, base["events"]))
    if fixture_coverage is not None:
        fixture_coverage[subject] = dict(sessions=len(panel["days"]), symbols=len(panel["codes"]),
                                         executions=executed, expanded=expanded)
    if not executed:
        yield Issue("causal_red", subject, "fixture_coverage", "bounded real-price replay emitted no executions")
    rules = base["capital_rules"]
    cap = rules.max_new_all
    if not cap and not cfg.get("short") and not (isinstance(cfg.get("sides"), (list, tuple)) and "short" in cfg["sides"]):
        cap = rules.max_new_long + sum(rules.max_new_by_kind.values()) if rules.max_new_long else 0
    for problem in hard_lines.limits_problems(rules.max_position, rules.max_open, cap):
        yield Issue("behavior_red", subject, problem,
                    f"max_position={rules.max_position}, max_open={rules.max_open}, daily_cap={cap}")
    if base["peak"] > hard_lines.MAX_OPEN or base["weight"] > hard_lines.MAX_POSITION + EPS:
        yield Issue("behavior_red", subject, "realized_concentration", f"{base['peak']} positions, max {base['weight']:.8f}")

    if p:
        for problem in active_problems(p, cfg, base["rules"], asdict(type(rules)()), market=market):
            yield Issue("behavior_red", subject, "active_config", problem)
    model = cfg.get("pref_model")
    size_bytes = None
    if isinstance(model, str):
        try:
            model_path = preference.resolve_pref_path(st.reports, model)
        except (OSError, ValueError) as error:
            yield Issue("arch_red", subject, "pref_model_path", str(error))
            model = None
        else:
            try:
                payload = model_path.read_bytes()
                size_bytes = len(payload)
                model = json.loads(payload.decode("utf-8"))
                if model is None:
                    raise ValueError("preference JSON must be an object")
            except (OSError, ValueError) as error:
                yield Issue("causal_red", subject, "fit", f"invalid preference JSON: {error}")
                model = None
    for problem in fit_problems(model, cfg.get("hints", {"tickets": False, "dates": False}), size_bytes=size_bytes):
        yield Issue("causal_red", subject, "fit", problem)
    if registered.id == "martin_luk":
        try:
            verify_bounded_fit(st.fit)
        except Exception as error:
            yield Issue("causal_red", subject, "bounded_fit", f"{type(error).__name__}: {error}")

    identity = dict(code=code_digest, config=evidence_sha256(cfg), data=data_digest,
                    hard_lines=hard_lines.digest(), period=["2024-01-02", SELECTION_END])
    has_ledger = dated_ledger_in(getattr(st, "ledger", None), market)
    receipt = receipts.get(subject)
    try:
        if isinstance(receipt, dict) and receipt.get("identity") == identity:
            rank = receipt.get("placebo_rank")
            if type(rank) in (float, int) and 0 <= rank <= 1:
                placebo_ranks[subject] = rank
        for problem in evidence_problems(trader, receipt, identity, has_ledger=has_ledger):
            yield Issue("behavior_red", subject, "real_evidence", problem)
    except (KeyError, TypeError, ValueError) as error:
        yield Issue("behavior_red", subject, "real_evidence", f"invalid evidence: {error}")


def main(argv=None):
    from . import systems

    started = time.monotonic()
    for variable in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ[variable] = "1"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict-behavior", action="store_true")
    parser.add_argument("--traders", nargs="+", help="check these registered IDs or comma-separated IDs (default is the current board)")
    parser.add_argument("--markets", nargs="+", choices=("us", "hk", "cn"),
                        help="check registered replays in these markets (default is all)")
    parser.add_argument("--evidence", type=Path, help="independent selection-period replay evidence JSON")
    args = parser.parse_args(argv)
    explicit = systems.board(versions=True)
    default = systems.board()
    registered = {r.id: r for r in explicit}
    if not default or len(registered) != len(explicit) or len({r.id for r in default}) != len(default):
        registry = [Issue("arch_red", "board", "registry", "empty default registry or duplicate system ID")]
    elif not {r.id for r in default} <= registered.keys():
        registry = [Issue("arch_red", "board", "registry", "default systems missing from explicit registry")]
    else:
        registry = []
    names = {name for group in args.traders for name in group.split(",")} if args.traders else None
    if names is not None and names - registered.keys():
        parser.error("unknown IDs: " + ", ".join(sorted(names - registered.keys())))
    chosen = default if names is None else [r for r in registered.values() if r.id in names]
    markets = tuple(dict.fromkeys(args.markets or ("us", "hk", "cn")))
    if names and args.markets and not any(m in r.markets for r in chosen for m in markets):
        parser.error("no selected systems trade in the selected markets")
    private = {r.trader or r.id for r in registered.values()}
    tracked = set(subprocess.check_output(("git", "ls-files", "-z"), cwd=ROOT, text=True).split("\0"))
    pins = json.loads((ROOT / "studies/trader_replication/DATA_PIN.json").read_text(encoding="utf-8"))
    pins = pins.get("trader-data-v1", {})
    receipts = json.loads(args.evidence.read_text(encoding="utf-8")) if args.evidence else {}
    code = main_source_digest(tracked)
    trees = {}
    auto_gc = gc.isenabled()
    gc.disable()  # The shared ASTs are acyclic and are dropped before bounded replay starts.
    try:
        issues = registry + list(static_issues(ROOT, private, trees=trees))
        issues.extend(trader_base_issues(tracked=tracked, trees=trees))
    finally:
        trees.clear()
        if auto_gc:
            gc.enable()
    for check, verify in (("entry_day_stop", verify_entry_stop), ("open_first", verify_open_first),
                          ("capital", verify_exposure), ("data_prefix", adjusted_prefix),
                          ("bounded_data_prefix", bounded_data_prefix), ("fit_boundary", verify_fit_boundary),
                          ("bounded_twin_fit", verify_twin_bounded_fit)):
        try:
            verify()
        except Exception as error:
            issues.append(Issue("causal_red", "shared", check, f"{type(error).__name__}: {error}"))
    issues.extend(runtime_checks(tracked, {r.id for r in chosen}, markets))
    samples = {}
    for m in (m for m in markets if any(m in r.markets for r in chosen)):
        try:
            samples[m] = frozen_sample(m)
        except Exception as error:
            issues.append(Issue("causal_red", m, "real_sample", f"{type(error).__name__}: {error}"))
    placebo_ranks = {}
    fixture_coverage = {}
    load_benchmarks = benchmark_sample_loader()

    @lru_cache(maxsize=6)
    def wider_sample(market, size, history_size):
        return frozen_sample(market, size=size, history_size=history_size)

    def expanded_samples(market):
        # A thin strategy may have no executions in 16 names. Repeat the same causal checks on a broader,
        # deterministic sample of the same bounded source so the comparisons have an execution witness.
        for size, history_size in ((40, 350), (48, 475), (96, 550)):
            yield wider_sample(market, size, history_size)

    for r in chosen:
        issues.extend(registration_issues(r))
        for m in (m for m in r.markets if m in markets):
            issues.extend(check_registered(r, m, receipts, code, pins.get(m), samples, tracked, placebo_ranks,
                                           load_benchmarks=load_benchmarks, expand_sample=expanded_samples,
                                           fixture_coverage=fixture_coverage))

    frozen = {r.id for r in chosen if r.status in ("frozen", "promoted")}
    for issue in tuple(issues):
        if issue.category == "behavior_red" and issue.subject.split("/")[0] in frozen:
            issues.append(Issue("behavior_red", issue.subject, "promotion_blocked", issue.check))
    issues = sorted(set(issues), key=lambda i: (i.category, i.subject, i.check, i.detail))
    elapsed = time.monotonic() - started
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    if elapsed > 60. or rss >= 500.:
        issues.append(Issue("arch_red", "gate", "resource_budget", f"{elapsed:.3f} s, {rss:.2f} MiB"))
    failed = any(i.category != "behavior_red" or args.strict_behavior or i.check == "promotion_blocked" for i in issues)
    report = dict(ok=not failed, categories=dict(Counter(i.category for i in issues)),
                  elapsed_s=round(elapsed, 3), rss_mib=round(rss, 2), hard_lines=hard_lines.digest(),
                  code=code, systems=[r.id for r in chosen], markets=markets, issues=[asdict(i) for i in issues],
                  diagnostics={"placebo_rank": placebo_ranks, "fixture_coverage": fixture_coverage})
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for i in issues:
            print(f"{i.category} {i.subject} {i.check} {i.detail}")
        for subject, rank in sorted(placebo_ranks.items()):
            print(f"diagnostic {subject} placebo_rank {rank}")
        print(f"{'REJECT' if failed else 'PASS'} {report['categories']} ({elapsed:.3f} s, {rss:.2f} MiB)")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
