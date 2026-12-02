"""Unified factor/signal registry bridging offline research and live watching."""
from __future__ import annotations

import ast
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REGISTRY_PATH = Path(__file__).resolve().parent / "signals_registry.json"

VALID_KINDS = frozenset({"expr", "builtin_mtf_radar", "builtin_legacy_1m"})
VALID_GATES = frozenset({"approved", "unverified_radar", "legacy_unverified", "blind_failed", "dev_observation_only"})
GATE_LABELS_CN = {
    "approved": "盲测通过",
    "unverified_radar": "未过收益门禁·结构雷达",
    "legacy_unverified": "未过门禁·1m结构",
    "blind_failed": "盲测淘汰",
    "dev_observation_only": "观察期",
}
LIVE_SUPPORTED_SOURCES = {
    "HK": frozenset({"daily_bars", "intraday_bars", "hkex_options"}),
}


@dataclass(frozen=True)
class FactorEntry:
    signal_id: str
    name: str
    markets: tuple[str, ...]
    kind: str
    gate_status: str
    direction: str = "both"
    horizon_band: str = "intraday"
    grade: int = 0
    board: str = ""
    plateau_window: str = ""
    frequency_tier: str = ""
    sources: tuple[str, ...] = ()
    t1_precheck_expr: str = ""
    eval_report_ref: str = ""
    spec_dict: Mapping[str, Any] | None = None
    notes: str = ""

    def applies_to(self, market: str) -> bool:
        return market.upper() in self.markets


def extract_t1_precheck_expr(long_expr: str = "", short_expr: str = "") -> str:
    """Derive a strictly necessary T-1 prefilter from a single-sided AND white-box rule.

    Uses authoritative FIELD_TO_SOURCE (never fragile name prefixes) and returns ''
    for two-sided rules or OR-branches so valid triggers are never dropped.
    """
    l_src, s_src = (long_expr or "").strip(), (short_expr or "").strip()
    if (l_src and s_src) or not (l_src or s_src):
        return ""
    src = l_src or s_src
    from studies.signal_lab.sources import FIELD_TO_SOURCE
    tree = ast.parse(src, mode="eval").body
    clauses: list[ast.AST] = []

    def _collect(node: ast.AST) -> bool:
        if isinstance(node, ast.BoolOp):
            return isinstance(node.op, ast.And) and all(_collect(v) for v in node.values)
        clauses.append(node)
        return True

    if not _collect(tree):
        return ""
    t1_parts: list[str] = []
    for cl in clauses:
        names = {n.id for n in ast.walk(cl) if isinstance(n, ast.Name)}
        if any(FIELD_TO_SOURCE.get(nm) == "intraday_bars" for nm in names):
            continue
        if any(nm in FIELD_TO_SOURCE for nm in names):
            t1_parts.append(ast.unparse(cl))
    return " and ".join(t1_parts)


def load_registry(path: Path = DEFAULT_REGISTRY_PATH) -> list[FactorEntry]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    items = raw.get("entries", raw) if isinstance(raw, dict) else raw
    entries: list[FactorEntry] = []
    for item in items:
        kind = str(item.get("kind") or ("expr" if item.get("spec") else "builtin_mtf_radar"))
        gate = str(item.get("gate_status") or item.get("status") or "blind_failed")
        if kind not in VALID_KINDS:
            raise ValueError(f"Unknown factor kind {kind!r} in {item.get('signal_id')}")
        if gate not in VALID_GATES:
            raise ValueError(f"Unknown gate_status {gate!r} in {item.get('signal_id')}")
        spec = item.get("spec")
        sources = tuple(str(s) for s in (item.get("sources") or (spec.get("sources") if isinstance(spec, dict) else ())))
        pre = str(item.get("t1_precheck_expr") or "")
        if not pre and kind == "expr" and isinstance(spec, dict):
            pre = extract_t1_precheck_expr(spec.get("long_expr") or "", spec.get("short_expr") or "")
        entries.append(FactorEntry(
            signal_id=str(item.get("signal_id") or (spec.get("signal_id") if isinstance(spec, dict) else "")),
            name=str(item.get("name") or (spec.get("name") if isinstance(spec, dict) else "")),
            markets=tuple(str(m).upper() for m in (item.get("markets") or ("HK",))),
            kind=kind,
            gate_status=gate,
            direction=str(item.get("direction") or "both"),
            horizon_band=str(item.get("horizon_band") or "intraday"),
            grade=int(item.get("grade", item.get("best_grade", 0)) or 0),
            board=str(item.get("board", item.get("best_board", "")) or ""),
            plateau_window=str(item.get("plateau_window") or ""),
            frequency_tier=str(item.get("frequency_tier") or ""),
            sources=sources,
            t1_precheck_expr=pre,
            eval_report_ref=str(item.get("eval_report_ref") or ""),
            spec_dict=spec if isinstance(spec, dict) else None,
            notes=str(item.get("notes") or item.get("execution_note") or ""),
        ))
    return entries


def filter_active_expr_entries(
    entries: Sequence[FactorEntry],
    market: str,
    *,
    min_grade: int = 1,
    include_observation: bool = False,
) -> tuple[list[FactorEntry], list[dict[str, Any]]]:
    """Split expression signals for `market` into active vs skipped (hard-blocking blind_failed)."""
    active: list[FactorEntry] = []
    skipped: list[dict[str, Any]] = []
    mkt = market.upper()
    for e in entries:
        if e.kind != "expr" or not e.applies_to(mkt):
            continue
        if e.gate_status == "dev_observation_only":
            if not include_observation:
                skipped.append({"signal_id": e.signal_id, "name": e.name, "reason": "dev_observation_only", "missing_sources": []})
                continue
        elif e.gate_status != "approved":
            skipped.append({"signal_id": e.signal_id, "name": e.name, "reason": e.gate_status, "missing_sources": []})
            continue
        if e.grade < min_grade:
            skipped.append({"signal_id": e.signal_id, "name": e.name, "reason": f"grade<{min_grade} ({e.grade})", "missing_sources": []})
            continue
        active.append(e)
    return active, skipped


def evaluate_t1_precheck(entry: FactorEntry, features: Mapping[str, float], avail_t1_sources: frozenset[str] | None = None) -> bool:
    """Return True if an expression signal satisfies T-1 source & expression prerequisites."""
    if entry.kind != "expr" or not entry.spec_dict:
        return True
    t1_sources = tuple(s for s in entry.sources if s != "intraday_bars")
    avail = frozenset(t1_sources) if avail_t1_sources is None else (avail_t1_sources - {"intraday_bars"})
    if t1_sources and not set(t1_sources).issubset(avail):
        return False
    if not entry.t1_precheck_expr or not t1_sources:
        return True
    from studies.signal_lab.signal_spec import SignalSpec, SourceContractError, evaluate_signal_scalar
    params = {str(k): float(v) for k, v in (entry.spec_dict.get("params") or {}).items()}
    try:
        probe = SignalSpec(
            signal_id=f"{entry.signal_id}__t1", name=entry.name, description="t1_precheck",
            sources=t1_sources, long_expr=entry.t1_precheck_expr, params=params,
        )
        val, _ = evaluate_signal_scalar(probe, features, avail)
        return val != 0
    except SourceContractError:
        return True


def publish_from_study_json(
    study_catalog_path: Path,
    registry_path: Path = DEFAULT_REGISTRY_PATH,
    *,
    markets: Sequence[str] = ("HK",),
    eval_report_ref: str = "",
    allow_offline_only: bool = False,
) -> dict[str, int]:
    """Validate, upsert approved signals, and revoke any previously approved signal now failed."""
    from studies.signal_lab.signal_spec import SignalSpec
    norm_mkts = [m.upper() for m in markets]
    reg_raw = json.loads(registry_path.read_text(encoding="utf-8")) if registry_path.is_file() else {"version": 1, "entries": []}
    existing = {e["signal_id"]: e for e in reg_raw.get("entries", [])}
    study_items = json.loads(study_catalog_path.read_text(encoding="utf-8"))
    added = updated = revoked = skipped_failed = 0
    for item in study_items:
        status = str(item.get("status") or "blind_failed")
        spec_dict = item.get("spec")
        sid = str(item.get("signal_id") or (spec_dict.get("signal_id") if isinstance(spec_dict, dict) else "") or "")
        if status != "approved":
            if sid and sid in existing and existing[sid].get("gate_status") == "approved":
                existing[sid]["gate_status"] = status if status in VALID_GATES else "blind_failed"
                revoked += 1
            else:
                skipped_failed += 1
            continue
        if not isinstance(spec_dict, dict):
            continue
        spec = SignalSpec.from_dict(spec_dict)
        if not allow_offline_only:
            for m in norm_mkts:
                sup = LIVE_SUPPORTED_SOURCES.get(m)
                if sup is None:
                    raise ValueError(f"Live signal evaluation unsupported for market {m!r} (pass allow_offline_only=True if intentional)")
                unsup = sorted(set(spec.sources) - sup)
                if unsup:
                    raise ValueError(f"Signal {spec.signal_id} requires unsupported live sources for {m}: {unsup}")
        rec = {
            "signal_id": spec.signal_id, "name": spec.name, "markets": norm_mkts,
            "kind": "expr", "gate_status": "approved",
            "direction": str(item.get("direction") or ("long" if spec.long_expr else "short")),
            "horizon_band": str(item.get("horizon_band") or "intraday"),
            "grade": int(item.get("best_grade", item.get("grade", 0)) or 0),
            "board": str(item.get("best_board") or ""),
            "plateau_window": str(item.get("plateau_window") or ""),
            "frequency_tier": str(item.get("frequency_tier") or ""),
            "sources": list(spec.sources),
            "t1_precheck_expr": extract_t1_precheck_expr(spec.long_expr, spec.short_expr),
            "eval_report_ref": eval_report_ref or str(study_catalog_path),
            "notes": str(item.get("execution_note") or ""),
            "spec": spec.to_dict(),
        }
        updated += int(spec.signal_id in existing)
        added += int(spec.signal_id not in existing)
        existing[spec.signal_id] = rec
    reg_raw["entries"] = list(existing.values())
    registry_path.write_text(json.dumps(reg_raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"added": added, "updated": updated, "revoked": revoked, "skipped_non_approved": skipped_failed}
