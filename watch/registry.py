"""Unified factor/signal model schema (v2) and registry bridging research and live watch."""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
import json
import math
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REGISTRY_PATH = Path(__file__).resolve().parent / "signals_registry.json"

SCHEMA_VERSION = 2
HORIZON_UNIT = "trading_mins"
HK_TRADING_MINS_PER_DAY = 330
HK_MAX_INTRADAY_HOLD_MINS = 315
HK_PM_SESSION_MINS = 180
HK_INDEX_REQUIRED_INSTRUMENTS = frozenset({"HK.HSImain", "HK.HTImain"})

VALID_KINDS = frozenset({"expr", "hk_index_rule", "builtin_mtf_radar", "builtin_legacy_1m"})
TRADING_KINDS = frozenset({"expr", "hk_index_rule"})
STRUCTURE_KINDS = frozenset({"builtin_mtf_radar", "builtin_legacy_1m"})
VALID_UNIVERSES = frozenset({"hk_stock", "hk_index", "multi_market"})
VALID_DIRECTIONS = frozenset({"long", "short", "both"})
VALID_SESSION_CAPS = frozenset({"eod", "none"})
VALID_EXIT_MODES = frozenset({"fixed_mins", "session_close"})
VALID_HORIZON_POLICIES = frozenset({"numeric_trading_mins", "non_trading_structure"})
VALID_GATES = frozenset({"approved", "unverified_radar", "legacy_unverified", "blind_failed", "dev_observation_only"})
TRADING_GATES = frozenset({"approved", "dev_observation_only"})
STRUCTURE_GATES = frozenset({"unverified_radar", "legacy_unverified", "blind_failed"})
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

_HORIZON_TOKEN_RE = re.compile(r"^(\d+)([md])$")


def _require_pos_int(value: Any, field_name: str, owner: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(
            f"{owner}: {field_name} must be a positive integer in {HORIZON_UNIT}, got {value!r}"
        )
    return value


def _require_bool(value: Any, field_name: str, owner: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{owner}: {field_name} must be a boolean, got {value!r}")
    return value


def _require_grade(value: Any, owner: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not (0 <= value <= 5):
        raise ValueError(f"{owner}: grade must be int in 0..5, got {value!r}")
    return value


def _optional_float(value: Any, field_name: str, owner: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{owner}: {field_name} must be a finite float or None, got {value!r}")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"{owner}: {field_name} must be finite, got {value!r}")
    return out


def _optional_pos_int(value: Any, field_name: str, owner: str) -> int | None:
    if value is None:
        return None
    return _require_pos_int(value, field_name, owner)


@dataclass(frozen=True)
class HorizonSpec:
    """Expected holding horizon for a factor, strictly normalized to integer trading minutes."""

    target_mins: int
    min_mins: int
    max_mins: int
    unit: str = HORIZON_UNIT
    exit_mode: str = "fixed_mins"
    session_cap: str = "eod"
    note: str = ""

    def __post_init__(self) -> None:
        if self.unit != HORIZON_UNIT:
            raise ValueError(
                f"HorizonSpec.unit must be {HORIZON_UNIT!r} (no mixed units allowed), got {self.unit!r}"
            )
        _require_pos_int(self.min_mins, "horizon.min_mins", "HorizonSpec")
        _require_pos_int(self.target_mins, "horizon.target_mins", "HorizonSpec")
        _require_pos_int(self.max_mins, "horizon.max_mins", "HorizonSpec")
        if not (self.min_mins <= self.target_mins <= self.max_mins):
            raise ValueError(
                f"HorizonSpec requires min_mins <= target_mins <= max_mins, "
                f"got ({self.min_mins}, {self.target_mins}, {self.max_mins})"
            )
        if self.exit_mode not in VALID_EXIT_MODES:
            raise ValueError(
                f"HorizonSpec.exit_mode must be one of {sorted(VALID_EXIT_MODES)}, got {self.exit_mode!r}"
            )
        if self.session_cap not in VALID_SESSION_CAPS:
            raise ValueError(
                f"HorizonSpec.session_cap must be one of {sorted(VALID_SESSION_CAPS)}, got {self.session_cap!r}"
            )
        if self.exit_mode == "session_close" and self.session_cap != "eod":
            raise ValueError("HorizonSpec with exit_mode='session_close' must set session_cap='eod'")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], owner: str = "HorizonSpec") -> "HorizonSpec":
        if not isinstance(raw, Mapping):
            raise ValueError(f"{owner}: horizon must be an object with unit={HORIZON_UNIT!r}")
        unit = raw.get("unit")
        if unit != HORIZON_UNIT:
            raise ValueError(
                f"{owner}: horizon.unit must be {HORIZON_UNIT!r}, got {unit!r}. "
                f"Convert days/hours to integer trading minutes (HK: 1d = {HK_TRADING_MINS_PER_DAY}m)."
            )
        target = _require_pos_int(raw.get("target_mins"), "horizon.target_mins", owner)
        lo = _require_pos_int(raw.get("min_mins", target), "horizon.min_mins", owner)
        hi = _require_pos_int(raw.get("max_mins", target), "horizon.max_mins", owner)
        exit_mode = str(raw.get("exit_mode") or "fixed_mins")
        cap = str(raw.get("session_cap") or ("eod" if exit_mode == "session_close" else "eod"))
        note = str(raw.get("note") or "")
        return cls(
            target_mins=target, min_mins=lo, max_mins=hi, unit=HORIZON_UNIT,
            exit_mode=exit_mode, session_cap=cap, note=note,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "unit": self.unit,
            "target_mins": self.target_mins,
            "min_mins": self.min_mins,
            "max_mins": self.max_mins,
            "exit_mode": self.exit_mode,
            "session_cap": self.session_cap,
            "note": self.note,
        }


def hk_remaining_trading_mins(trigger_time: str, *, close_hhmm: str = "16:00", half_day: bool = False) -> int:
    """Compute exact remaining HK trading minutes from trigger_time (YYYY-MM-DD HH:MM:SS) to session close."""
    hhmm = trigger_time[11:16] if len(trigger_time) >= 16 else trigger_time[:5]
    th, tm = int(hhmm[:2]), int(hhmm[3:5])
    ch, cm = int(close_hhmm[:2]), int(close_hhmm[3:5])
    t_min = th * 60 + tm
    c_min = ch * 60 + cm
    if half_day or t_min >= 780:
        return max(1, c_min - t_min)
    if t_min <= 720:
        return max(1, (720 - t_min) + max(0, c_min - 780))
    return max(1, c_min - 780)


def resolve_event_horizon(
    horizon: HorizonSpec,
    trigger_time: str,
    *,
    close_hhmm: str = "16:00",
    half_day: bool = False,
) -> HorizonSpec:
    """Resolve a factor's HorizonSpec at an actual trigger timestamp (keeps trading_mins strictly truthful)."""
    if horizon.exit_mode == "fixed_mins" and horizon.session_cap == "none":
        return horizon
    rem = hk_remaining_trading_mins(trigger_time, close_hhmm=close_hhmm, half_day=half_day)
    if horizon.exit_mode == "session_close":
        eod_only = horizon.min_mins == horizon.target_mins and horizon.min_mins >= 269
        lo = rem if eod_only else min(horizon.min_mins, rem)
        return HorizonSpec(
            target_mins=rem, min_mins=lo, max_mins=rem, unit=HORIZON_UNIT,
            exit_mode="session_close", session_cap="eod", note=horizon.note,
        )
    hi = min(horizon.max_mins, rem)
    target = min(horizon.target_mins, hi)
    lo = min(horizon.min_mins, target)
    return HorizonSpec(
        target_mins=target, min_mins=lo, max_mins=hi, unit=HORIZON_UNIT,
        exit_mode="fixed_mins", session_cap="eod", note=horizon.note,
    )


def format_horizon(horizon: HorizonSpec | Mapping[str, Any] | None) -> str:
    """Format a normalized HorizonSpec into a consistent trading-minute label."""
    if horizon is None:
        return "-"
    if isinstance(horizon, HorizonSpec):
        target, lo, hi = horizon.target_mins, horizon.min_mins, horizon.max_mins
        exit_mode, cap = horizon.exit_mode, horizon.session_cap
    else:
        target = int(horizon["target_mins"])
        lo = int(horizon.get("min_mins", target))
        hi = int(horizon.get("max_mins", target))
        exit_mode = str(horizon.get("exit_mode") or "fixed_mins")
        cap = str(horizon.get("session_cap") or "eod")
    cap_txt = "至收盘" if exit_mode == "session_close" else ("当日平" if cap == "eod" else "")
    if lo == hi == target:
        return f"{target}m ({cap_txt})" if cap_txt else f"{target}m"
    rng = f"{lo}..{hi}m"
    return f"{target}m [{rng}, {cap_txt}]" if cap_txt else f"{target}m [{rng}]"


@dataclass(frozen=True)
class InstrumentProfile:
    """Per-instrument historical stats when one factor evaluates multiple contracts."""

    grade: int
    expected_net_bp: float | None = None
    hist_win_rate: float | None = None
    in_portfolio: bool = True
    portfolio: str = ""

    def __post_init__(self) -> None:
        _require_grade(self.grade, "InstrumentProfile")
        _require_bool(self.in_portfolio, "in_portfolio", "InstrumentProfile")
        if self.expected_net_bp is not None and not math.isfinite(self.expected_net_bp):
            raise ValueError(f"InstrumentProfile.expected_net_bp must be finite, got {self.expected_net_bp!r}")
        if self.hist_win_rate is not None:
            if not math.isfinite(self.hist_win_rate) or not (0.0 <= self.hist_win_rate <= 1.0):
                raise ValueError(f"InstrumentProfile.hist_win_rate must be finite in 0..1, got {self.hist_win_rate!r}")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], owner: str) -> "InstrumentProfile":
        if not isinstance(raw, Mapping):
            raise ValueError(f"{owner}: profile must be a mapping")
        if "grade" not in raw:
            raise ValueError(f"{owner}: profile missing required field 'grade'")
        if "in_portfolio" not in raw:
            raise ValueError(f"{owner}: profile missing required field 'in_portfolio'")
        return cls(
            grade=_require_grade(raw["grade"], owner),
            expected_net_bp=_optional_float(raw.get("expected_net_bp"), "expected_net_bp", owner),
            hist_win_rate=_optional_float(raw.get("hist_win_rate"), "hist_win_rate", owner),
            in_portfolio=_require_bool(raw["in_portfolio"], "in_portfolio", owner),
            portfolio=str(raw.get("portfolio") or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "grade": self.grade,
            "expected_net_bp": self.expected_net_bp,
            "hist_win_rate": self.hist_win_rate,
            "in_portfolio": self.in_portfolio,
            "portfolio": self.portfolio,
        }


@dataclass(frozen=True)
class FactorEntry:
    """Unified model schema for every factor in watch (stock expr, HK index rules, radars)."""

    signal_id: str
    name: str
    markets: tuple[str, ...]
    kind: str
    gate_status: str
    name_cn: str = ""
    universe: str = "hk_stock"
    direction: str = "both"
    horizon_policy: str = ""
    horizon: HorizonSpec | None = None
    grade: int = 0
    expected_net_bp: float | None = None
    hist_win_rate: float | None = None
    frequency_tier: str = ""
    freq_days: int | None = None
    freq_total_days: int | None = None
    board: str = ""
    sources: tuple[str, ...] = ()
    t1_precheck_expr: str = ""
    eval_report_ref: str = ""
    profiles: Mapping[str, InstrumentProfile] = field(default_factory=dict)
    spec_dict: Mapping[str, Any] | None = None
    notes: str = ""
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        owner = f"FactorEntry({self.signal_id!r})"
        if not self.signal_id:
            raise ValueError("FactorEntry.signal_id must be non-empty")
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError(f"{owner}: schema_version must be {SCHEMA_VERSION}, got {self.schema_version!r}")
        if self.kind not in VALID_KINDS:
            raise ValueError(f"{owner}: unknown kind {self.kind!r}, expected one of {sorted(VALID_KINDS)}")
        if self.universe not in VALID_UNIVERSES:
            raise ValueError(f"{owner}: unknown universe {self.universe!r}, expected one of {sorted(VALID_UNIVERSES)}")
        if self.gate_status not in VALID_GATES:
            raise ValueError(f"{owner}: unknown gate_status {self.gate_status!r}, expected one of {sorted(VALID_GATES)}")
        if self.direction not in VALID_DIRECTIONS:
            raise ValueError(f"{owner}: unknown direction {self.direction!r}, expected one of {sorted(VALID_DIRECTIONS)}")
        policy = self.horizon_policy or ("non_trading_structure" if self.kind in STRUCTURE_KINDS else "numeric_trading_mins")
        object.__setattr__(self, "horizon_policy", policy)
        if policy not in VALID_HORIZON_POLICIES:
            raise ValueError(f"{owner}: unknown horizon_policy {policy!r}")
        _require_grade(self.grade, owner)
        if self.expected_net_bp is not None and not math.isfinite(self.expected_net_bp):
            raise ValueError(f"{owner}: expected_net_bp must be finite, got {self.expected_net_bp!r}")
        if self.hist_win_rate is not None:
            if not math.isfinite(self.hist_win_rate) or not (0.0 <= self.hist_win_rate <= 1.0):
                raise ValueError(f"{owner}: hist_win_rate must be finite in 0..1, got {self.hist_win_rate!r}")
        if self.kind in STRUCTURE_KINDS:
            if policy != "non_trading_structure" or self.horizon is not None:
                raise ValueError(f"{owner}: structural radar must use horizon_policy='non_trading_structure' and horizon=None")
            if self.gate_status not in STRUCTURE_GATES:
                raise ValueError(f"{owner}: structural radar gate_status must be in {sorted(STRUCTURE_GATES)}, got {self.gate_status!r}")
        else:
            if policy != "numeric_trading_mins":
                raise ValueError(f"{owner}: trading factor must use horizon_policy='numeric_trading_mins'")
            if self.gate_status in TRADING_GATES and self.horizon is None:
                raise ValueError(
                    f"{owner}: trading factor with gate_status={self.gate_status!r} MUST define "
                    f"horizon (HorizonSpec in {HORIZON_UNIT}). Add horizon={{unit:{HORIZON_UNIT!r}, "
                    f"target_mins:..., min_mins:..., max_mins:..., exit_mode:'fixed_mins'|'session_close', session_cap:'eod'|'none'}}."
                )
        if self.kind == "hk_index_rule":
            missing_inst = sorted(HK_INDEX_REQUIRED_INSTRUMENTS - set(self.profiles))
            if missing_inst:
                raise ValueError(f"{owner}: hk_index_rule missing required instrument profiles: {missing_inst}")
            for inst_key, prof in self.profiles.items():
                if prof.expected_net_bp is None or prof.hist_win_rate is None:
                    raise ValueError(
                        f"{owner}: hk_index_rule profile {inst_key!r} must provide finite expected_net_bp and hist_win_rate"
                    )

    def applies_to(self, market: str) -> bool:
        return market.upper() in self.markets

    def profile_for(self, instrument: str | None = None) -> InstrumentProfile:
        if instrument is not None and instrument in self.profiles:
            return self.profiles[instrument]
        if self.kind == "hk_index_rule":
            raise KeyError(f"FactorEntry({self.signal_id!r}) has no profile for index instrument {instrument!r}")
        return InstrumentProfile(
            grade=self.grade,
            expected_net_bp=self.expected_net_bp,
            hist_win_rate=self.hist_win_rate,
            in_portfolio=True,
            portfolio="",
        )

    @classmethod
    def from_dict(cls, item: Mapping[str, Any]) -> "FactorEntry":
        spec = item.get("spec")
        sid = str(item.get("signal_id") or (spec.get("signal_id") if isinstance(spec, dict) else "") or "")
        owner = f"FactorEntry({sid!r})"
        ver = item.get("schema_version")
        if ver != SCHEMA_VERSION:
            raise ValueError(
                f"{owner}: missing or unsupported schema_version={ver!r}; expected {SCHEMA_VERSION}. "
                f"Migrate entry to unified FactorModel v{SCHEMA_VERSION} schema."
            )
        kind = str(item.get("kind") or "")
        gate = str(item.get("gate_status") or "")
        raw_horizon = item.get("horizon")
        horizon = HorizonSpec.from_dict(raw_horizon, owner) if raw_horizon is not None else None
        raw_profiles = item.get("profiles") or {}
        if not isinstance(raw_profiles, Mapping):
            raise ValueError(f"{owner}: profiles must be a mapping")
        profiles = {str(k): InstrumentProfile.from_dict(v, f"{owner}.profiles[{k!r}]") for k, v in raw_profiles.items()}
        sources = tuple(str(s) for s in (item.get("sources") or (spec.get("sources") if isinstance(spec, dict) else ())))
        pre = str(item.get("t1_precheck_expr") or "")
        if not pre and kind == "expr" and isinstance(spec, dict):
            pre = extract_t1_precheck_expr(spec.get("long_expr") or "", spec.get("short_expr") or "")
        return cls(
            schema_version=SCHEMA_VERSION,
            signal_id=sid,
            name=str(item.get("name") or (spec.get("name") if isinstance(spec, dict) else "")),
            name_cn=str(item.get("name_cn") or ""),
            markets=tuple(str(m).upper() for m in (item.get("markets") or ("HK",))),
            universe=str(item.get("universe") or "hk_stock"),
            kind=kind,
            gate_status=gate,
            direction=str(item.get("direction") or "both"),
            horizon_policy=str(item.get("horizon_policy") or ""),
            horizon=horizon,
            grade=_require_grade(item.get("grade", 0), owner),
            expected_net_bp=_optional_float(item.get("expected_net_bp"), "expected_net_bp", owner),
            hist_win_rate=_optional_float(item.get("hist_win_rate"), "hist_win_rate", owner),
            frequency_tier=str(item.get("frequency_tier") or ""),
            freq_days=_optional_pos_int(item.get("freq_days"), "freq_days", owner),
            freq_total_days=_optional_pos_int(item.get("freq_total_days"), "freq_total_days", owner),
            board=str(item.get("board") or ""),
            sources=sources,
            t1_precheck_expr=pre,
            eval_report_ref=str(item.get("eval_report_ref") or ""),
            profiles=profiles,
            spec_dict=spec if isinstance(spec, dict) else None,
            notes=str(item.get("notes") or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "signal_id": self.signal_id,
            "name": self.name,
            "name_cn": self.name_cn,
            "markets": list(self.markets),
            "universe": self.universe,
            "kind": self.kind,
            "gate_status": self.gate_status,
            "direction": self.direction,
            "horizon_policy": self.horizon_policy,
            "horizon": self.horizon.to_dict() if self.horizon is not None else None,
            "grade": self.grade,
            "expected_net_bp": self.expected_net_bp,
            "hist_win_rate": self.hist_win_rate,
            "frequency_tier": self.frequency_tier,
            "freq_days": self.freq_days,
            "freq_total_days": self.freq_total_days,
            "board": self.board,
            "sources": list(self.sources),
            "t1_precheck_expr": self.t1_precheck_expr,
            "eval_report_ref": self.eval_report_ref,
            "profiles": {k: v.to_dict() for k, v in self.profiles.items()},
            "notes": self.notes,
        }
        if self.spec_dict is not None:
            out["spec"] = dict(self.spec_dict)
        return out


def extract_t1_precheck_expr(long_expr: str = "", short_expr: str = "") -> str:
    """Derive a strictly necessary T-1 prefilter from a single-sided AND white-box rule."""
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
    if isinstance(raw, dict):
        if raw.get("version") != SCHEMA_VERSION:
            raise ValueError(
                f"Registry {path} has version={raw.get('version')!r}; expected {SCHEMA_VERSION}."
            )
        if raw.get("horizon_unit") != HORIZON_UNIT:
            raise ValueError(
                f"Registry {path} has horizon_unit={raw.get('horizon_unit')!r}; expected {HORIZON_UNIT!r}."
            )
        items = raw.get("entries", [])
    else:
        raise ValueError(f"Registry {path} must be a JSON object with version={SCHEMA_VERSION} and entries list.")
    entries = [FactorEntry.from_dict(item) for item in items]
    seen: set[str] = set()
    for e in entries:
        if e.signal_id in seen:
            raise ValueError(f"Duplicate signal_id {e.signal_id!r} in registry {path}")
        seen.add(e.signal_id)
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


def load_hk_index_entries(
    path: Path = DEFAULT_REGISTRY_PATH,
    *,
    active_only: bool = True,
) -> dict[str, FactorEntry]:
    """Load HK index V5 factor definitions from the unified registry (blocking blind_failed when active_only)."""
    out: dict[str, FactorEntry] = {}
    for e in load_registry(path):
        if e.kind != "hk_index_rule" or not e.applies_to("HK"):
            continue
        if active_only and e.gate_status not in TRADING_GATES:
            continue
        out[e.signal_id] = e
    return out


def find_structure_entry(entries: Sequence[FactorEntry], kind: str, market: str) -> tuple[FactorEntry | None, dict[str, Any] | None]:
    """Resolve a built-in structural radar entry from the registry and enforce blind_failed blocks."""
    mkt = market.upper()
    matches = [e for e in entries if e.kind == kind and e.applies_to(mkt)]
    if not matches:
        return None, None
    entry = matches[0]
    if entry.gate_status == "blind_failed":
        return None, {"signal_id": entry.signal_id, "name": entry.name, "reason": "blind_failed", "missing_sources": []}
    return entry, None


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


def _token_to_trading_mins(token: str, *, pm_only: bool = False, mins_per_day: int = HK_TRADING_MINS_PER_DAY) -> int | None:
    tok = token.strip().lower()
    if tok == "close":
        return HK_PM_SESSION_MINS if pm_only else HK_MAX_INTRADAY_HOLD_MINS
    m = _HORIZON_TOKEN_RE.match(tok)
    if not m:
        return None
    val = int(m.group(1))
    return val if m.group(2) == "m" else val * mins_per_day


def _is_pm_only_spec(spec_dict: Mapping[str, Any] | None) -> bool:
    if not isinstance(spec_dict, Mapping):
        return False
    expr = f"{spec_dict.get('long_expr') or ''} {spec_dict.get('short_expr') or ''}"
    return any(tok in expr for tok in ("intra_pm_", "intra_am_high_break"))


def _derive_horizon_and_stats(
    item: Mapping[str, Any],
    owner: str,
    *,
    prev_horizon_note: str = "",
) -> tuple[HorizonSpec, float | None, float | None, int | None, int | None]:
    """Derive a validated HorizonSpec (trading_mins) whose target matches the exact payoff statistics endpoint."""
    dual = item.get("verify_v3_dual_payoff") if isinstance(item.get("verify_v3_dual_payoff"), Mapping) else {}
    stock_primary = dual.get("stock_primary") if isinstance(dual.get("stock_primary"), Mapping) else {}
    locked = item.get("method_a_locked") if isinstance(item.get("method_a_locked"), Mapping) else {}
    locked_stock = locked.get("stock") if isinstance(locked.get("stock"), Mapping) else {}
    freq = dual.get("frequency") if isinstance(dual.get("frequency"), Mapping) else {}

    note = prev_horizon_note or str(item.get("execution_note") or item.get("notes") or "")
    exp_bp = _optional_float(
        item.get("expected_net_bp", stock_primary.get("mean_tick1_bp", locked_stock.get("mean_tick1_bp"))),
        "expected_net_bp",
        owner,
    )
    win_rate = _optional_float(
        item.get("hist_win_rate", stock_primary.get("win_rate_tick1", locked_stock.get("win_rate_tick1"))),
        "hist_win_rate",
        owner,
    )
    freq_days = _optional_pos_int(item.get("freq_days", freq.get("active_days")), "freq_days", owner)
    inferred_total = None
    if freq_days and isinstance(freq.get("active_day_pct"), (int, float)) and freq["active_day_pct"] > 0:
        inferred_total = max(freq_days, int(round(freq_days / float(freq["active_day_pct"]))))
    freq_total = _optional_pos_int(item.get("freq_total_days", freq.get("total_days", inferred_total)), "freq_total_days", owner)

    if isinstance(item.get("horizon"), Mapping):
        explicit_h = HorizonSpec.from_dict(item["horizon"], owner)
        pm_only = _is_pm_only_spec(item.get("spec") if isinstance(item.get("spec"), Mapping) else None)
        primary_key = str(stock_primary.get("key") or "").strip().lower()
        primary_mins = _token_to_trading_mins(primary_key, pm_only=pm_only) if primary_key else None
        primary_matches = (
            (primary_key == "close" and explicit_h.exit_mode == "session_close")
            or (primary_mins is not None and explicit_h.exit_mode == "fixed_mins" and explicit_h.target_mins == primary_mins)
        )
        if not primary_matches and "expected_net_bp" not in item and "hist_win_rate" not in item:
            exp_bp = None
            win_rate = None
        return explicit_h, exp_bp, win_rate, freq_days, freq_total

    pm_only = _is_pm_only_spec(item.get("spec") if isinstance(item.get("spec"), Mapping) else None)
    band = str(item.get("horizon_band") or "intraday").lower()
    primary_key = str(stock_primary.get("key") or "").strip().lower()
    locked_key = str(locked_stock.get("key") or "").strip().lower()
    pw = str(item.get("plateau_window") or "").strip()
    pw_lo = pw_hi = None
    if ".." in pw:
        a, b = pw.split("..", 1)
        pw_lo = _token_to_trading_mins(a, pm_only=pm_only)
        pw_hi = _token_to_trading_mins(b, pm_only=pm_only)

    # Anchor target_mins & exit_mode directly to stock_primary.key so displayed target and payoff stats always match.
    if primary_key == "close":
        target = _token_to_trading_mins("close", pm_only=pm_only)
        assert target is not None
        locked_m = _token_to_trading_mins(locked_key, pm_only=pm_only)
        lo_cand = pw_lo or locked_m or target
        lo = min(lo_cand, target)
        return (
            HorizonSpec(target_mins=target, min_mins=lo, max_mins=target, exit_mode="session_close", session_cap="eod", note=note),
            exp_bp, win_rate, freq_days, freq_total,
        )

    target = _token_to_trading_mins(primary_key, pm_only=pm_only) or _token_to_trading_mins(locked_key, pm_only=pm_only) or pw_hi
    if target is not None:
        cap = "none" if (band == "swing" or target > HK_TRADING_MINS_PER_DAY) else "eod"
        locked_m = _token_to_trading_mins(locked_key, pm_only=pm_only)
        lo = min(v for v in (target, pw_lo, locked_m) if v is not None)
        hi = max(v for v in (target, pw_hi) if v is not None)
        return (
            HorizonSpec(target_mins=target, min_mins=lo, max_mins=hi, exit_mode="fixed_mins", session_cap=cap, note=note),
            exp_bp, win_rate, freq_days, freq_total,
        )

    raise ValueError(
        f"{owner}: cannot derive numeric horizon in {HORIZON_UNIT}. "
        f"Provide horizon={{unit:{HORIZON_UNIT!r}, target_mins:..., min_mins:..., max_mins:..., exit_mode:'fixed_mins'|'session_close', session_cap:'eod'|'none'}}."
    )


def study_item_to_factor_entry(
    item: Mapping[str, Any],
    *,
    markets: Sequence[str] = ("HK",),
    eval_report_ref: str = "",
    prev_entry: Mapping[str, Any] | None = None,
    allow_default_horizon: bool = False,
) -> FactorEntry:
    """Convert a study catalog JSON item into a validated FactorModel v2 entry."""
    from studies.signal_lab.signal_spec import SignalSpec

    spec_dict = item.get("spec")
    if not isinstance(spec_dict, dict):
        raise ValueError(f"Study item {item.get('signal_id')!r} is missing a spec dict")
    spec = SignalSpec.from_dict(spec_dict)
    outer_sid = str(item.get("signal_id") or "").strip()
    if outer_sid and outer_sid != spec.signal_id:
        raise ValueError(f"Study item signal_id {outer_sid!r} does not match spec.signal_id {spec.signal_id!r}")

    status = str(item.get("status") or item.get("gate_status") or "blind_failed")
    if status not in VALID_GATES:
        status = "blind_failed"
    prev = prev_entry or {}
    prev_h_note = str((prev.get("horizon") or {}).get("note") or "")

    horizon: HorizonSpec | None
    try:
        horizon, exp_bp, win_rate, freq_days, freq_total = _derive_horizon_and_stats(
            item, f"study({spec.signal_id!r})", prev_horizon_note=prev_h_note,
        )
    except ValueError:
        if not allow_default_horizon and status in TRADING_GATES:
            raise
        horizon = HorizonSpec(target_mins=HK_MAX_INTRADAY_HOLD_MINS, min_mins=HK_MAX_INTRADAY_HOLD_MINS, max_mins=HK_MAX_INTRADAY_HOLD_MINS, exit_mode="session_close", session_cap="eod") if status in TRADING_GATES else None
        exp_bp = win_rate = None
        freq_days = freq_total = None

    norm_mkts = tuple(m.upper() for m in markets)
    universe = "hk_stock" if norm_mkts == ("HK",) else "multi_market"
    return FactorEntry(
        schema_version=SCHEMA_VERSION,
        signal_id=spec.signal_id,
        name=spec.name,
        name_cn=str(item.get("name_cn") or prev.get("name_cn") or ""),
        markets=norm_mkts,
        universe=universe,
        kind="expr",
        gate_status=status,
        direction=str(item.get("direction") or ("long" if spec.long_expr else "short")),
        horizon_policy="numeric_trading_mins",
        horizon=horizon,
        grade=int(item.get("best_grade", item.get("grade", 0)) or 0),
        expected_net_bp=exp_bp,
        hist_win_rate=win_rate,
        frequency_tier=str(item.get("frequency_tier") or ""),
        freq_days=freq_days,
        freq_total_days=freq_total,
        board=str(item.get("best_board") or item.get("board") or ""),
        sources=tuple(spec.sources),
        t1_precheck_expr=extract_t1_precheck_expr(spec.long_expr, spec.short_expr),
        eval_report_ref=eval_report_ref or str(prev.get("eval_report_ref") or ""),
        profiles={},
        spec_dict=spec.to_dict(),
        notes="",
    )


def publish_from_study_json(
    study_catalog_path: Path,
    registry_path: Path = DEFAULT_REGISTRY_PATH,
    *,
    markets: Sequence[str] = ("HK",),
    eval_report_ref: str = "",
    allow_offline_only: bool = False,
) -> dict[str, int]:
    """Validate, upsert approved signals under unified FactorModel v2, and revoke failed expr signals."""
    norm_mkts = [m.upper() for m in markets]
    if registry_path.is_file():
        reg_raw = json.loads(registry_path.read_text(encoding="utf-8"))
        existing = {e.signal_id: e.to_dict() for e in load_registry(registry_path)}
    else:
        reg_raw = {"version": SCHEMA_VERSION, "horizon_unit": HORIZON_UNIT, "description": "", "entries": []}
        existing = {}
    study_items = json.loads(study_catalog_path.read_text(encoding="utf-8"))
    added = updated = revoked = skipped_failed = 0
    for item in study_items:
        status = str(item.get("status") or "blind_failed")
        spec_dict = item.get("spec")
        outer_sid = str(item.get("signal_id") or "").strip()
        spec_sid = str(spec_dict.get("signal_id") or "").strip() if isinstance(spec_dict, dict) else ""
        if outer_sid and spec_sid and outer_sid != spec_sid:
            raise ValueError(f"Study item signal_id {outer_sid!r} disagrees with spec.signal_id {spec_sid!r}")
        sid = outer_sid or spec_sid
        if status != "approved":
            if sid and sid in existing:
                if existing[sid].get("kind") != "expr":
                    raise ValueError(f"Cannot revoke non-expr factor {sid!r} (kind={existing[sid].get('kind')!r}) via study publish")
                if existing[sid].get("gate_status") == "approved":
                    existing[sid]["gate_status"] = status if status in VALID_GATES else "blind_failed"
                    revoked += 1
                    continue
            skipped_failed += 1
            continue
        if not isinstance(spec_dict, dict):
            continue
        if sid in existing and existing[sid].get("kind") != "expr":
            raise ValueError(
                f"Cross-kind ID collision: cannot overwrite {existing[sid].get('kind')!r} factor {sid!r} with an 'expr' study signal"
            )
        entry = study_item_to_factor_entry(
            item,
            markets=norm_mkts,
            eval_report_ref=eval_report_ref or str(study_catalog_path),
            prev_entry=existing.get(sid),
        )
        if not allow_offline_only:
            for m in norm_mkts:
                sup = LIVE_SUPPORTED_SOURCES.get(m)
                if sup is None:
                    raise ValueError(f"Live signal evaluation unsupported for market {m!r} (pass allow_offline_only=True if intentional)")
                unsup = sorted(set(entry.sources) - sup)
                if unsup:
                    raise ValueError(f"Signal {entry.signal_id} requires unsupported live sources for {m}: {unsup}")
        updated += int(entry.signal_id in existing)
        added += int(entry.signal_id not in existing)
        existing[entry.signal_id] = entry.to_dict()
    reg_raw["version"] = SCHEMA_VERSION
    reg_raw["horizon_unit"] = HORIZON_UNIT
    reg_raw["entries"] = list(existing.values())
    registry_path.write_text(json.dumps(reg_raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"added": added, "updated": updated, "revoked": revoked, "skipped_non_approved": skipped_failed}
