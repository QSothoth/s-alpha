"""Pure 1-to-1 white-box binary signal contract with AST source/complexity enforcement."""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
from functools import lru_cache
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping

import numpy as np

from .sources import FIELD_TO_SOURCE, SOURCE_REGISTRY

MAX_AST_NODES = 120
MAX_CLAUSES = 12
MAX_PARAMS = 10

ALLOWED_FUNCS = frozenset({"abs", "min", "max"})

_ALLOWED_BINOPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod)
_ALLOWED_UNARYOPS = (ast.Not, ast.USub, ast.UAdd)
_ALLOWED_BOOLOPS = (ast.And, ast.Or)
_ALLOWED_CMPOPS = (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)


class SourceContractError(ValueError):
    """Raised when a signal references undeclared sources, unknown fields, or forbidden syntax."""


class SignalComplexityError(ValueError):
    """Raised when a signal exceeds white-box complexity limits."""


@dataclass(frozen=True)
class SignalSpec:
    """One pure binary signal: outputs +1 (long), -1 (short), or 0 (no trigger)."""
    signal_id: str
    name: str
    description: str
    sources: tuple[str, ...]
    long_expr: str = ""
    short_expr: str = ""
    params: dict[str, float] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def expr_hash(self) -> str:
        payload = json.dumps(
            {
                "sources": sorted(self.sources),
                "long_expr": self.long_expr.strip(),
                "short_expr": self.short_expr.strip(),
                "params": {k: round(float(v), 8) for k, v in sorted(self.params.items())},
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def with_params(self, new_params: Mapping[str, float], suffix: str = "") -> SignalSpec:
        return SignalSpec(
            signal_id=f"{self.signal_id}{suffix}" if suffix else self.signal_id,
            name=self.name,
            description=self.description,
            sources=self.sources,
            long_expr=self.long_expr,
            short_expr=self.short_expr,
            params={k: float(v) for k, v in new_params.items()},
            metadata=dict(self.metadata),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "signal_id": self.signal_id,
            "name": self.name,
            "description": self.description,
            "sources": list(self.sources),
            "long_expr": self.long_expr,
            "short_expr": self.short_expr,
            "params": {k: float(v) for k, v in sorted(self.params.items())},
            "metadata": dict(self.metadata),
            "expr_hash": self.expr_hash(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SignalSpec:
        spec = cls(
            signal_id=str(data["signal_id"]),
            name=str(data.get("name", data["signal_id"])),
            description=str(data.get("description", "")),
            sources=tuple(str(s) for s in data["sources"]),
            long_expr=str(data.get("long_expr", "") or ""),
            short_expr=str(data.get("short_expr", "") or ""),
            params={str(k): float(v) for k, v in (data.get("params") or {}).items()},
            metadata=dict(data.get("metadata") or {}),
        )
        validate_signal_spec(spec)
        return spec


@lru_cache(maxsize=4096)
def _validate_ast_expr(
    expr: str,
    declared_sources: frozenset[str],
    param_names: frozenset[str],
) -> tuple[ast.Expression, frozenset[str]]:
    """Parse and statically verify one boolean expression against whitelisted AST & sources."""
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        raise SourceContractError(f"Invalid expression syntax {expr!r}: {exc}") from exc

    node_count = 0
    clause_count = 0
    used_fields: set[str] = set()

    for node in ast.walk(tree):
        node_count += 1
        if isinstance(node, ast.Expression):
            continue
        if isinstance(node, ast.BoolOp):
            if not isinstance(node.op, _ALLOWED_BOOLOPS):
                raise SourceContractError(f"Forbidden boolean operator: {type(node.op).__name__}")
            continue
        if isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, _ALLOWED_UNARYOPS):
                raise SourceContractError(f"Forbidden unary operator: {type(node.op).__name__}")
            continue
        if isinstance(node, ast.BinOp):
            if not isinstance(node.op, _ALLOWED_BINOPS):
                raise SourceContractError(f"Forbidden binary operator: {type(node.op).__name__}")
            continue
        if isinstance(node, ast.Compare):
            for op in node.ops:
                if not isinstance(op, _ALLOWED_CMPOPS):
                    raise SourceContractError(f"Forbidden comparison operator: {type(op).__name__}")
            clause_count += len(node.ops)
            continue
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in ALLOWED_FUNCS:
                fn_name = getattr(node.func, "id", type(node.func).__name__)
                raise SourceContractError(f"Forbidden function call {fn_name!r}; allowed: {sorted(ALLOWED_FUNCS)}")
            if node.keywords:
                raise SourceContractError("Keyword arguments are not allowed in signal expressions.")
            continue
        if isinstance(node, ast.Name):
            ident = node.id
            if ident in ALLOWED_FUNCS:
                continue
            if ident in param_names:
                continue
            owner = FIELD_TO_SOURCE.get(ident)
            if owner is None:
                raise SourceContractError(
                    f"Unknown field or identifier {ident!r}. Must be a declared param or whitelisted source field."
                )
            if owner not in declared_sources:
                raise SourceContractError(
                    f"Field {ident!r} belongs to source {owner!r}, which is not declared in sources={sorted(declared_sources)}."
                )
            used_fields.add(ident)
            continue
        if isinstance(node, ast.Constant):
            # Ban string/bytes/None constants structurally (prevents hardcoded tickers/dates!)
            if isinstance(node.value, (int, float, bool)):
                continue
            raise SourceContractError(
                f"Forbidden constant type {type(node.value).__name__} ({node.value!r}); only numeric/bool literals allowed."
            )
        if isinstance(node, (ast.Load, ast.And, ast.Or, ast.Not, ast.USub, ast.UAdd,
                             ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod,
                             ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
            continue
        raise SourceContractError(f"Forbidden AST construct: {type(node).__name__}")

    if node_count > MAX_AST_NODES:
        raise SignalComplexityError(
            f"Expression AST has {node_count} nodes (max {MAX_AST_NODES}). Simplify to white-box rules."
        )
    if clause_count > MAX_CLAUSES:
        raise SignalComplexityError(
            f"Expression has {clause_count} comparison clauses (max {MAX_CLAUSES})."
        )
    return tree, frozenset(used_fields)


@lru_cache(maxsize=4096)
def _parse_expr_cached(expr: str) -> ast.Expression:
    return ast.parse(expr, mode="eval")


@lru_cache(maxsize=4096)
def _expr_and_clauses_with_names(expr: str) -> tuple[tuple[ast.AST, frozenset[str]], ...]:
    """Return top-level AND clauses and the identifier names referenced by each clause."""
    tree = _parse_expr_cached(expr)
    body = tree.body
    clauses = body.values if (isinstance(body, ast.BoolOp) and isinstance(body.op, ast.And)) else [body]
    out: list[tuple[ast.AST, frozenset[str]]] = []
    for cl in clauses:
        names = frozenset(
            n.id for n in ast.walk(cl) if isinstance(n, ast.Name) and n.id not in ALLOWED_FUNCS
        )
        out.append((cl, names))
    return tuple(out)


def _scalar_prefilter_pass(
    expr: str,
    features: Mapping[str, np.ndarray],
    scalars: Mapping[str, float],
    params: Mapping[str, float],
) -> bool:
    """Fast exact short-circuit: evaluate top-level AND clauses using only scalar_features & params."""
    for cl, names in _expr_and_clauses_with_names(expr):
        if all((nm not in features and (nm in scalars or nm in params)) for nm in names):
            if not bool(_eval_node_scalar(cl, scalars, params)):
                return False
    return True


def validate_signal_spec(spec: SignalSpec) -> set[str]:
    """Validate a SignalSpec and return the set of referenced feature fields."""
    if not spec.signal_id or not spec.signal_id.strip():
        raise SourceContractError("signal_id must be non-empty.")
    if not spec.sources:
        raise SourceContractError("SignalSpec must explicitly declare at least one whitelisted source.")
    unknown_src = [s for s in spec.sources if s not in SOURCE_REGISTRY]
    if unknown_src:
        raise SourceContractError(f"Undeclared/non-whitelisted sources: {unknown_src}")
    if len(spec.params) > MAX_PARAMS:
        raise SignalComplexityError(f"Signal has {len(spec.params)} params (max {MAX_PARAMS}).")
    for k, v in spec.params.items():
        if k in FIELD_TO_SOURCE or k in ALLOWED_FUNCS:
            raise SourceContractError(f"Param name {k!r} collides with a whitelisted field or function.")
        if not np.isfinite(float(v)):
            raise SourceContractError(f"Param {k!r} must be finite, got {v!r}.")

    long_s = spec.long_expr.strip()
    short_s = spec.short_expr.strip()
    if not long_s and not short_s:
        raise SourceContractError("At least one of long_expr or short_expr must be non-empty.")

    declared = frozenset(spec.sources)
    param_names = frozenset(spec.params.keys())
    used_fields: set[str] = set()
    if long_s:
        _, f_l = _validate_ast_expr(long_s, declared, param_names)
        used_fields |= f_l
    if short_s:
        _, f_s = _validate_ast_expr(short_s, declared, param_names)
        used_fields |= f_s
    return used_fields


# ---------------------------------------------------------------------------
# Fast vectorized numpy evaluator (with lazy scalar lookup) & pure-Python scalar evaluator
# ---------------------------------------------------------------------------

def _eval_node_vec(
    node: ast.AST,
    env: Mapping[str, np.ndarray],
    scalars: Mapping[str, float],
    params: Mapping[str, float],
    n: int,
) -> np.ndarray:
    if isinstance(node, ast.Expression):
        return _eval_node_vec(node.body, env, scalars, params, n)
    if isinstance(node, ast.Constant):
        return np.full(n, node.value, dtype=bool if isinstance(node.value, bool) else np.float64)
    if isinstance(node, ast.Name):
        if node.id in params:
            return np.full(n, float(params[node.id]), dtype=np.float64)
        if node.id in env:
            return env[node.id]
        if node.id in scalars:
            return np.full(n, float(scalars[node.id]), dtype=np.float64)
        return np.full(n, np.nan, dtype=np.float64)
    if isinstance(node, ast.UnaryOp):
        v = _eval_node_vec(node.operand, env, scalars, params, n)
        if isinstance(node.op, ast.Not):
            return ~v.astype(bool)
        if isinstance(node.op, ast.USub):
            return -v
        return +v
    if isinstance(node, ast.BoolOp):
        acc = _eval_node_vec(node.values[0], env, scalars, params, n).astype(bool)
        if isinstance(node.op, ast.And):
            for child in node.values[1:]:
                if not np.any(acc):
                    return acc
                acc = acc & _eval_node_vec(child, env, scalars, params, n).astype(bool)
        else:
            for child in node.values[1:]:
                acc = acc | _eval_node_vec(child, env, scalars, params, n).astype(bool)
        return acc
    if isinstance(node, ast.BinOp):
        lv = _eval_node_vec(node.left, env, scalars, params, n).astype(np.float64)
        rv = _eval_node_vec(node.right, env, scalars, params, n).astype(np.float64)
        if isinstance(node.op, ast.Add):
            return lv + rv
        if isinstance(node.op, ast.Sub):
            return lv - rv
        if isinstance(node.op, ast.Mult):
            return lv * rv
        if isinstance(node.op, ast.Div):
            return np.where(np.abs(rv) > 1e-12, lv / np.where(np.abs(rv) > 1e-12, rv, 1.0), 0.0)
        if isinstance(node.op, ast.Mod):
            return np.where(np.abs(rv) > 1e-12, np.mod(lv, np.where(np.abs(rv) > 1e-12, rv, 1.0)), 0.0)
    if isinstance(node, ast.Compare):
        left = _eval_node_vec(node.left, env, scalars, params, n)
        acc = np.ones(n, dtype=bool)
        for op, comp in zip(node.ops, node.comparators):
            right = _eval_node_vec(comp, env, scalars, params, n)
            if isinstance(op, ast.Eq):
                c = left == right
            elif isinstance(op, ast.NotEq):
                c = left != right
            elif isinstance(op, ast.Lt):
                c = left < right
            elif isinstance(op, ast.LtE):
                c = left <= right
            elif isinstance(op, ast.Gt):
                c = left > right
            else:
                c = left >= right
            acc = acc & c
            left = right
        return acc
    if isinstance(node, ast.Call):
        fn = node.func.id  # type: ignore[union-attr]
        args = [_eval_node_vec(a, env, scalars, params, n).astype(np.float64) for a in node.args]
        if fn == "abs":
            return np.abs(args[0])
        if fn == "min":
            res = args[0]
            for a in args[1:]:
                res = np.minimum(res, a)
            return res
        if fn == "max":
            res = args[0]
            for a in args[1:]:
                res = np.maximum(res, a)
            return res
    raise SourceContractError(f"Unsupported AST node at runtime: {type(node).__name__}")


def evaluate_signal_vectorized(
    spec: SignalSpec,
    features: Mapping[str, np.ndarray],
    available_sources: frozenset[str],
    n_rows: int,
    scalar_features: Mapping[str, float] | None = None,
) -> np.ndarray:
    """Evaluate validated SignalSpec over a DayPanel; returns int8 array of {-1, 0, +1}.

    If any declared source is missing or any referenced field is NaN/Inf at row t, returns 0 at row t
    (100% consistent with scalar Live evaluation).
    """
    used_fields = validate_signal_spec(spec)
    if not set(spec.sources).issubset(available_sources) or n_rows == 0:
        return np.zeros(n_rows, dtype=np.int8)

    sc = scalar_features or {}
    # 1. Preserve array-first precedence (matching _eval_node_vec): check scalar-only & missing fields O(1)
    array_fields: list[str] = []
    for f in used_fields:
        if f in features:
            array_fields.append(f)
        elif f in sc:
            if not np.isfinite(float(sc[f])):
                return np.zeros(n_rows, dtype=np.int8)
        else:
            return np.zeros(n_rows, dtype=np.int8)

    # 2. Exact scalar short-circuit on top-level AND clauses (skips 90%+ panels with zero array ops)
    long_s = spec.long_expr.strip()
    short_s = spec.short_expr.strip()
    eval_long = bool(long_s) and _scalar_prefilter_pass(long_s, features, sc, spec.params)
    eval_short = bool(short_s) and _scalar_prefilter_pass(short_s, features, sc, spec.params)
    if not eval_long and not eval_short:
        return np.zeros(n_rows, dtype=np.int8)

    # 3. Enforce finite mask across array fields only when at least one side survived scalar prefilter
    finite_mask = np.ones(n_rows, dtype=bool)
    for f in array_fields:
        finite_mask &= np.isfinite(features[f])

    long_hit = np.zeros(n_rows, dtype=bool)
    short_hit = np.zeros(n_rows, dtype=bool)
    if eval_long:
        tree_l = _parse_expr_cached(long_s)
        long_hit = _eval_node_vec(tree_l, features, sc, spec.params, n_rows).astype(bool) & finite_mask
    if eval_short:
        tree_s = _parse_expr_cached(short_s)
        short_hit = _eval_node_vec(tree_s, features, sc, spec.params, n_rows).astype(bool) & finite_mask

    out = np.zeros(n_rows, dtype=np.int8)
    out[long_hit & ~short_hit] = 1
    out[short_hit & ~long_hit] = -1
    return out


def _eval_node_scalar(node: ast.AST, env: Mapping[str, float], params: Mapping[str, float]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_node_scalar(node.body, env, params)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in params:
            return float(params[node.id])
        return float(env[node.id])
    if isinstance(node, ast.UnaryOp):
        v = _eval_node_scalar(node.operand, env, params)
        if isinstance(node.op, ast.Not):
            return not bool(v)
        if isinstance(node.op, ast.USub):
            return -v
        return +v
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            return all(bool(_eval_node_scalar(c, env, params)) for c in node.values)
        return any(bool(_eval_node_scalar(c, env, params)) for c in node.values)
    if isinstance(node, ast.BinOp):
        lv = float(_eval_node_scalar(node.left, env, params))
        rv = float(_eval_node_scalar(node.right, env, params))
        if isinstance(node.op, ast.Add):
            return lv + rv
        if isinstance(node.op, ast.Sub):
            return lv - rv
        if isinstance(node.op, ast.Mult):
            return lv * rv
        if isinstance(node.op, ast.Div):
            return lv / rv if abs(rv) > 1e-12 else 0.0
        if isinstance(node.op, ast.Mod):
            return lv % rv if abs(rv) > 1e-12 else 0.0
    if isinstance(node, ast.Compare):
        left = _eval_node_scalar(node.left, env, params)
        for op, comp in zip(node.ops, node.comparators):
            right = _eval_node_scalar(comp, env, params)
            if isinstance(op, ast.Eq) and not (left == right):
                return False
            if isinstance(op, ast.NotEq) and not (left != right):
                return False
            if isinstance(op, ast.Lt) and not (left < right):
                return False
            if isinstance(op, ast.LtE) and not (left <= right):
                return False
            if isinstance(op, ast.Gt) and not (left > right):
                return False
            if isinstance(op, ast.GtE) and not (left >= right):
                return False
            left = right
        return True
    if isinstance(node, ast.Call):
        fn = node.func.id  # type: ignore[union-attr]
        args = [float(_eval_node_scalar(a, env, params)) for a in node.args]
        if fn == "abs":
            return abs(args[0])
        if fn == "min":
            return min(args)
        if fn == "max":
            return max(args)
    raise SourceContractError(f"Unsupported scalar AST node: {type(node).__name__}")


def evaluate_signal_scalar(
    spec: SignalSpec,
    features: Mapping[str, float],
    available_sources: frozenset[str],
) -> tuple[int, dict[str, float]]:
    """Pure-Python scalar evaluation for live watch; returns (direction in {-1,0,+1}, used_field_values)."""
    used_fields = validate_signal_spec(spec)
    if not set(spec.sources).issubset(available_sources):
        return 0, {}
    for f in used_fields:
        if f not in features or not np.isfinite(float(features[f])):
            return 0, {}

    long_hit = False
    short_hit = False
    if spec.long_expr.strip():
        long_hit = bool(_eval_node_scalar(_parse_expr_cached(spec.long_expr.strip()), features, spec.params))
    if spec.short_expr.strip():
        short_hit = bool(_eval_node_scalar(_parse_expr_cached(spec.short_expr.strip()), features, spec.params))

    direction = 1 if (long_hit and not short_hit) else (-1 if (short_hit and not long_hit) else 0)
    snapshot = {f: round(float(features[f]), 6) for f in sorted(used_fields)}
    return direction, snapshot


def save_signals_json(path: Path, signals: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(signals, indent=2, ensure_ascii=False), encoding="utf-8")


def load_signals_json(path: Path) -> list[tuple[SignalSpec, dict[str, Any]]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    out: list[tuple[SignalSpec, dict[str, Any]]] = []
    for item in raw:
        spec = SignalSpec.from_dict(item["spec"] if "spec" in item else item)
        out.append((spec, item))
    return out
