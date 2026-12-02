"""Signal Lab v3 Short-Term, Minute-Level & Sparse-Event Dual-Payoff Verifier.

Hardened anti-overfit, anti-leakage short-term & sparse-event verifier:
- Multi-timescale horizons starting at 3m: 3m, 5m, 10m, 15m, 30m, 45m, 60m, 90m, 120m, 180m,
  close, 1d, 2d, 3d, 5d, 7d, 10d.
- Realistic HKEX friction: 12bp explicit round-trip fees + official dated HKEX equity tick table
  (+1 tick default slippage, +2 tick stress test) + causal +1m/+2m delay execution.
- Dual payoff reporting on EVERY signal:
  1. Stock Track: best single horizon (Westfall-Young max-over-band p-value) + 4 causal
     open-first triple-barrier exits (Bonferroni-4 controlled, gap-through open pricing, exact
     float64 tolerance) + Bonferroni-2 vehicle-choice control.
  2. Option / 0DTE Burst Track: exact float64 post-entry MFE/MAE burst rates (>=2/3/5%) with
     joint-direction, source-matched, finite-label-conditioned without-replacement permutation
     p-values, PLUS transparent Black-Scholes approximate option returns using production T-1
     `vol_iv`/`vol_hv` and exact intrinsic expiry settlement (clearly tagged as model estimate).
- Three anti-overfit qualification tracks (`watch_high_freq`, `intraday_stock`, `sparse_burst`)
  with AST inline-literal parameter perturbation, contributing-trade floors, and signed-key
  protected-baseline-first clone deduplication.
"""
from __future__ import annotations

import ast
import copy
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from .intraday_features import _hk_session_slot
from .signal_spec import SignalSpec, evaluate_signal_vectorized, validate_signal_spec
from .splits import MONTH_REGIME_LABELS
from .sources import (
    DEFAULT_MAX_HORIZON_DAYS,
    DEV_END,
    SEALED_TEST_START,
    DayPanel,
    SealedTestAccessError,
    SplitLeakageError,
    guard_date_access,
    guard_label_horizon,
)

# ---------------------------------------------------------------------------
# Core Cost, Execution & Statistical Helpers (Self-Contained, Zero Legacy Deps)
# ---------------------------------------------------------------------------

COST_BP = 12.0  # HK round-trip explicit fee cost in basis points
COST_RATE = COST_BP / 10000.0
HK_SESSION_MAX_SLOT = 329  # 15:59
MAX_UNFILLABLE_RATE = 0.15
MIN_DELAY_FILL_RATE = 0.85
PARAM_PERTURB_PCT = 0.10
FLOAT_TIE_EPS = 1e-12
MIN_SANITY_TRADES = 3  # Mathematical minimum only (never a frequency gate!)
MIN_SANITY_DAYS = 2    # Mathematical minimum only (never a frequency gate!)


def _profit_factor(rets: np.ndarray) -> float:
    valid = rets[np.isfinite(rets)]
    if len(valid) == 0:
        return 0.0
    wins = float(np.sum(valid[valid > 0]))
    losses = float(-np.sum(valid[valid < 0]))
    if losses <= 1e-12:
        return 99.0 if wins > 0 else 0.0
    return wins / losses


def _leave_one_out_checks(
    trade_rets: np.ndarray,
    symbols: Sequence[str],
    dates: Sequence[str],
) -> tuple[bool, float, bool, float]:
    """Check positive mean after dropping top contributing symbol and top contributing day."""
    valid_idx = [i for i, r in enumerate(trade_rets) if math.isfinite(r)]
    if len(valid_idx) < 2:
        return False, 0.0, False, 0.0

    sym_contrib: dict[str, float] = {}
    day_contrib: dict[str, float] = {}
    for i in valid_idx:
        sym_contrib[symbols[i]] = sym_contrib.get(symbols[i], 0.0) + float(trade_rets[i])
        day_contrib[dates[i]] = day_contrib.get(dates[i], 0.0) + float(trade_rets[i])

    top_sym = max(sym_contrib.items(), key=lambda kv: kv[1])[0]
    top_day = max(day_contrib.items(), key=lambda kv: kv[1])[0]

    rem_sym = [float(trade_rets[i]) for i in valid_idx if symbols[i] != top_sym]
    rem_day = [float(trade_rets[i]) for i in valid_idx if dates[i] != top_day]

    mean_ex_sym = float(np.mean(rem_sym)) if rem_sym else -1.0
    mean_ex_day = float(np.mean(rem_day)) if rem_day else -1.0
    return (mean_ex_sym > 0.0), mean_ex_sym, (mean_ex_day > 0.0), mean_ex_day


def _draw_distinct_indices(rng: np.random.Generator, k: int, c: int, n_perm: int) -> np.ndarray:
    """Draw `c` distinct indices from 0..k-1 without replacement for each of `n_perm` draws."""
    if c <= 0 or k <= 0 or c > k:
        raise ValueError(
            f"Cannot draw c={c} distinct indices without replacement from pool size k={k}."
        )
    if c == 1:
        if k == 1:
            return np.zeros((n_perm, 1), dtype=np.int64)
        return rng.integers(0, k, size=(n_perm, 1))
    scores = rng.random((n_perm, k))
    return np.argpartition(scores, c - 1, axis=1)[:, :c]


def compute_regime_breakdown(
    tr_0m: np.ndarray,
    dates: Sequence[str],
) -> dict[str, Any]:
    """Summarize per-regime (bull/chop/bear) and per-month mean returns & trade counts."""
    by_month: dict[str, list[float]] = {}
    by_regime: dict[str, list[float]] = {"bull": [], "chop": [], "bear": []}
    for r, d in zip(tr_0m, dates):
        if not math.isfinite(float(r)):
            continue
        m = d[:7]
        by_month.setdefault(m, []).append(float(r))
        reg = MONTH_REGIME_LABELS.get(m, "chop")
        by_regime.setdefault(reg, []).append(float(r))

    reg_summary = {
        reg: {
            "n": len(vals),
            "mean_bp": round(float(np.mean(vals)) * 10000.0, 2) if vals else None,
            "win_rate": round(float(np.mean(np.array(vals) > 0.0)), 4) if vals else None,
        }
        for reg, vals in by_regime.items()
    }
    mon_summary = {
        m: {
            "regime": MONTH_REGIME_LABELS.get(m, "chop"),
            "n": len(vals),
            "mean_bp": round(float(np.mean(vals)) * 10000.0, 2),
        }
        for m, vals in sorted(by_month.items())
    }
    return {"by_regime": reg_summary, "by_month": mon_summary}


def classify_frequency_tier(
    n_trades: int,
    active_days: int,
    unique_symbols: int,
    per_sym_month: float,
) -> str:
    """Reference-only frequency tier (NEVER a qualification gate; low frequency often signals higher selectivity)."""
    if n_trades >= 200 and active_days >= 50 and unique_symbols >= 10 and per_sym_month >= 1.0:
        return "high_freq_watch"
    if n_trades >= 30 and active_days >= 15:
        return "regular"
    return "low_freq_event"

# ---------------------------------------------------------------------------
# HKEX Official Dated Equity Tick Table
# ---------------------------------------------------------------------------

HK_TICK_BANDS: tuple[tuple[float, float], ...] = (
    (0.25, 0.001),
    (0.50, 0.005),
    (10.0, 0.01),
    (20.0, 0.02),
    (100.0, 0.05),
    (200.0, 0.10),
    (500.0, 0.20),
    (1000.0, 0.50),
    (2000.0, 1.00),
    (5000.0, 2.00),
)


def hk_tick(price: float, day: str = "2026-01-01") -> float:
    """Return official HKEX minimum tick size for `price` on `day` (inclusive upper bounds)."""
    if not math.isfinite(price) or price <= 0.0:
        return math.nan
    if day >= "2026-08-03" and 0.50 < price <= 10.0:
        return 0.005
    if day >= "2025-08-04":
        if 10.0 < price <= 20.0:
            return 0.01
        if 20.0 < price <= 50.0:
            return 0.02
    for upper, tick in HK_TICK_BANDS:
        if price <= upper:
            return tick
    return 5.0


def hk_tick_cost_rate(price: float, day: str, n_ticks: float = 1.0) -> float:
    """Convert `n_ticks` of HKEX spread slippage into a return fraction `n_ticks * tick / price`."""
    t = hk_tick(price, day)
    if not math.isfinite(t) or price <= 0.0:
        return math.nan
    return float(n_ticks) * t / float(price)


# ---------------------------------------------------------------------------
# Horizons, Bands & Triple-Barrier Presets
# ---------------------------------------------------------------------------

HORIZONS_V3: tuple[str, ...] = (
    "3m", "5m", "10m", "15m", "30m", "45m", "60m", "90m", "120m", "180m", "close",
    "1d", "2d", "3d", "5d", "7d", "10d",
)
INTRADAY_HORIZON_MINS_V3: dict[str, int] = {
    "3m": 3, "5m": 5, "10m": 10, "15m": 15, "30m": 30,
    "45m": 45, "60m": 60, "90m": 90, "120m": 120, "180m": 180,
}
DAILY_HORIZON_DAYS_V3: dict[str, int] = {
    "1d": 1, "2d": 2, "3d": 3, "5d": 5, "7d": 7, "10d": 10,
}

HORIZON_BANDS_V3: dict[str, tuple[int, int]] = {
    "scalp": (0, 4),       # 3m .. 30m
    "intraday": (3, 10),   # 15m .. close
    "short": (11, 13),     # 1d .. 3d
    "swing": (13, 16),     # 3d .. 10d
    "any": (0, 16),        # 3m .. 10d
}

BARRIER_PRESETS_V3: tuple[tuple[str, float, float, int | None], ...] = (
    ("scalp_tp10_sl08_30m", 0.010, 0.008, 30),
    ("scalp_tp15_sl10_60m", 0.015, 0.010, 60),
    ("intra_tp20_sl15_eod", 0.020, 0.015, None),
    ("intra_tp30_sl15_eod", 0.030, 0.015, None),
)

DEFAULT_LEDGER_V3_PATH = Path(__file__).resolve().parent / "trial_ledger_v3.jsonl"
DEFAULT_N_PERM_V3 = 5000


def resolve_band_v3(spec: SignalSpec) -> str:
    band = str(spec.metadata.get("horizon_band", "any"))
    if band not in HORIZON_BANDS_V3:
        raise ValueError(
            f"Unknown v3 horizon_band {band!r} for signal {spec.signal_id!r}; "
            f"expected one of {sorted(HORIZON_BANDS_V3)}."
        )
    return band


def band_indices_v3(band: str) -> tuple[int, int]:
    if band not in HORIZON_BANDS_V3:
        raise ValueError(
            f"Unknown v3 horizon_band {band!r}; expected one of {sorted(HORIZON_BANDS_V3)}."
        )
    return HORIZON_BANDS_V3[band]


# ---------------------------------------------------------------------------
# Black-Scholes Option Payoff Estimator (Production T-1 IV + Exact Expiry)
# ---------------------------------------------------------------------------

def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_option_price(
    spot: float,
    strike: float,
    tau_years: float,
    sigma: float,
    is_call: bool,
    rate: float = 0.03,
) -> float:
    """Black-Scholes European option price (pure stdlib, exact intrinsic at expiry)."""
    if spot <= 0.0 or strike <= 0.0 or not (math.isfinite(spot) and math.isfinite(strike)):
        return 0.0
    intrinsic = max(0.0, spot - strike) if is_call else max(0.0, strike - spot)
    if tau_years <= 1e-7 or sigma <= 1e-6 or not math.isfinite(tau_years) or not math.isfinite(sigma):
        return intrinsic
    sqt = math.sqrt(tau_years)
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * tau_years) / (sigma * sqt)
    d2 = d1 - sigma * sqt
    disc = math.exp(-rate * tau_years)
    if is_call:
        return max(intrinsic, spot * _norm_cdf(d1) - strike * disc * _norm_cdf(d2))
    return max(intrinsic, strike * disc * _norm_cdf(-d2) - spot * _norm_cdf(-d1))


def _parse_vol_value(val: float | None) -> float | None:
    if val is None or not math.isfinite(val) or val <= 0.0:
        return None
    if 0.05 <= val <= 3.0:
        return float(val)
    if 5.0 <= val <= 300.0:
        return float(val) / 100.0
    return None


def _resolve_t1_iv(scalar_features: Mapping[str, float]) -> tuple[float, str]:
    """Resolve strictly causal T-1 annualized IV from production `vol_iv`/`vol_hv` fields."""
    for key, label in (("vol_iv", "opend_vol_iv"), ("vol_iv30", "opend_vol_iv")):
        parsed = _parse_vol_value(scalar_features.get(key))
        if parsed is not None:
            return parsed, label
    for key, label in (("vol_hv", "opend_vol_hv"), ("vol_hv20", "opend_vol_hv")):
        parsed = _parse_vol_value(scalar_features.get(key))
        if parsed is not None:
            return parsed, label
    atr = scalar_features.get("d1_atr_pct")
    if atr is not None and math.isfinite(atr) and 0.003 <= atr <= 0.25:
        return min(2.0, max(0.12, float(atr) * math.sqrt(252.0) * 0.65)), "daily_atr_proxy"
    return 0.35, "default_35pct"


def _simulate_bs_option_trade(
    *,
    s0: float,
    s1: float,
    elapsed_mins: int,
    entry_slot: int,
    session_end_slot: int,
    is_call: bool,
    sigma: float,
    dte_days: float,
    otm_pct: float,
    spread_rt: float,
    settle_at_expiry: bool = False,
) -> float:
    """Estimate single-trade option buyer net return from real 1m stock path + T-1 IV."""
    if not math.isfinite(spread_rt) or spread_rt < 0.0 or spread_rt >= 1.0:
        raise ValueError(f"Invalid option round-trip spread_rt={spread_rt!r}; expected [0.0, 1.0).")
    if s0 <= 0.0 or s1 <= 0.0 or not (math.isfinite(s0) and math.isfinite(s1)):
        return math.nan
    k = s0 * (1.0 + otm_pct) if is_call else s0 * (1.0 - otm_pct)
    rem_mins = max(1.0, float(session_end_slot - entry_slot + 1))
    if dte_days <= 0.0:
        t0 = rem_mins / (330.0 * 252.0)
    else:
        t0 = dte_days / 252.0
    if settle_at_expiry:
        t1 = 0.0
    else:
        dt = max(0.0, float(elapsed_mins)) / (330.0 * 252.0)
        t1 = max(0.0, t0 - dt)

    p0 = bs_option_price(s0, k, t0, sigma, is_call)
    if p0 <= 1e-6 * s0:
        return math.nan
    p1 = bs_option_price(s1, k, t1, sigma, is_call)
    half_sp = 0.5 * spread_rt
    entry_px = p0 * (1.0 + half_sp)
    exit_px = max(0.0, p1 * (1.0 - half_sp)) if t1 > 0.0 else max(0.0, p1)
    return max(-1.0, exit_px / entry_px - 1.0)


# ---------------------------------------------------------------------------
# Causal Open-First Triple-Barrier Pricing (Exact float64)
# ---------------------------------------------------------------------------

def _price_one_barrier(
    opens: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    slots: np.ndarray,
    j0: int,
    direction: int,
    tp: float,
    sl: float,
    max_hold_mins: int | None,
) -> tuple[float, float, int, int]:
    """Price one causal intraday triple-barrier trade starting at bar `j0` open.

    Rules:
    - Bar open is evaluated FIRST: an opening gap >= tp fills TP immediately (cannot be
      reversed by a later intrabar low); an opening gap <= -sl fills SL at the actual open.
    - When bar open sits strictly inside (-sl, +tp), intrabar highs/lows are tested with
      FLOAT_TIE_EPS tolerance, with conservative SL priority on same-bar ambiguity.
    - For timed exits (`max_hold_mins`), requires an observed bar strictly after `j0` within
      the hold window and a finite close; otherwise returns NaN cleanly.
    """
    ep = float(opens[j0])
    if ep <= 0.0 or not math.isfinite(ep):
        return math.nan, math.nan, 0, 0

    entry_slot = int(slots[j0])
    n = len(closes)
    if max_hold_mins is not None:
        cutoff_slot = min(HK_SESSION_MAX_SLOT, entry_slot + max_hold_mins - 1)
        end_idx = j0
        while end_idx + 1 < n and int(slots[end_idx + 1]) <= cutoff_slot:
            end_idx += 1
        has_window_bars = (end_idx > j0) or (max_hold_mins <= 1)
    else:
        end_idx = n - 1
        has_window_bars = True

    for idx in range(j0, end_idx + 1):
        o = float(opens[idx])
        h = float(highs[idx])
        l = float(lows[idx])
        if not (math.isfinite(o) and math.isfinite(h) and math.isfinite(l)) or min(o, h, l) <= 0.0:
            continue
        if direction > 0:
            op_r = o / ep - 1.0
            fav_r = h / ep - 1.0
            adv_r = l / ep - 1.0
        else:
            op_r = 1.0 - o / ep
            fav_r = 1.0 - l / ep
            adv_r = 1.0 - h / ep

        elapsed = max(1, int(slots[idx]) - entry_slot + 1)
        # 1. Check bar OPEN first (cannot reverse an opening gap-through!)
        if op_r >= tp - FLOAT_TIE_EPS:
            # Conservative TP fill at tp (or positive gap open? conservative tp avoids inflating limit fills)
            exit_px = ep * (1.0 + tp) if direction > 0 else ep * (1.0 - tp)
            return float(tp), float(exit_px), elapsed, 1
        if op_r <= -sl + FLOAT_TIE_EPS:
            exit_px = ep * (1.0 + op_r) if direction > 0 else ep * (1.0 - op_r)
            return float(op_r), float(exit_px), elapsed, -1

        # 2. Intrabar high/low check (conservative SL-first on same-bar ambiguity)
        hit_sl = adv_r <= -sl + FLOAT_TIE_EPS
        hit_tp = fav_r >= tp - FLOAT_TIE_EPS
        if hit_sl:
            exit_px = ep * (1.0 - sl) if direction > 0 else ep * (1.0 + sl)
            return float(-sl), float(exit_px), elapsed, -1
        if hit_tp:
            exit_px = ep * (1.0 + tp) if direction > 0 else ep * (1.0 - tp)
            return float(tp), float(exit_px), elapsed, 1

    if not has_window_bars:
        return math.nan, math.nan, 0, 0
    if max_hold_mins is not None and int(slots[end_idx]) < cutoff_slot:
        # Missing timeout bar before cutoff -> unavailable timed exit (never book an earlier bar!)
        return math.nan, math.nan, 0, 0
    end_c = float(closes[end_idx])
    if not math.isfinite(end_c) or end_c <= 0.0:
        return math.nan, math.nan, 0, 0
    eod_r = (end_c / ep - 1.0) if direction > 0 else (1.0 - end_c / ep)
    elapsed = max(1, int(slots[end_idx]) - entry_slot + 1)
    return float(eod_r), float(end_c), elapsed, 0


# ---------------------------------------------------------------------------
# AST Parameter & Inline Numeric Threshold Perturbation (Zero Bypass!)
# ---------------------------------------------------------------------------

def _is_binary_flag_compare(op: ast.cmpop, val: float) -> bool:
    """Return True for pure binary/sign flags (e.g. `>= 1`, `< 1`, `> 0`, `< 0`, `== 0/1`)."""
    if abs(val) <= 1e-12:
        return True
    if abs(abs(val) - 1.0) <= 1e-12 and isinstance(op, (ast.GtE, ast.Lt, ast.Eq, ast.NotEq, ast.LtE, ast.Gt)):
        return True
    return False


def _extract_numeric_literal(node: ast.AST) -> float | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.USub)
        and isinstance(node.operand, ast.Constant)
        and isinstance(node.operand.value, (int, float))
        and not isinstance(node.operand.value, bool)
    ):
        return -float(node.operand.value)
    return None


def _build_perturbed_specs(spec: SignalSpec) -> list[SignalSpec]:
    """Build ±10% perturbed SignalSpecs covering BOTH `spec.params` AND inline numeric literals."""
    perturbed: list[SignalSpec] = []

    # 1. Explicit spec.params entries
    for pname, pval in sorted(spec.params.items()):
        delta = abs(pval) * PARAM_PERTURB_PCT if abs(pval) > 1e-9 else 0.1
        for mult in (-1.0, 1.0):
            np_dict = dict(spec.params)
            np_dict[pname] = pval + mult * delta
            perturbed.append(spec.with_params(np_dict))

    # 2. Inline numeric comparison literals inside long_expr / short_expr (blocks param bypass!)
    for attr in ("long_expr", "short_expr"):
        expr_str = getattr(spec, attr)
        if not expr_str or not expr_str.strip():
            continue
        tree = ast.parse(expr_str, mode="eval")
        # 2. Inline numeric comparison literals inside long_expr / short_expr (handles left, right & chained compares!)
        targets: list[tuple[int, str, int, float]] = []
        comp_idx = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare):
                lv = _extract_numeric_literal(node.left)
                if lv is not None and node.ops and not _is_binary_flag_compare(node.ops[0], lv):
                    targets.append((comp_idx, "left", 0, lv))
                for oi, (op, cmp_node) in enumerate(zip(node.ops, node.comparators)):
                    rv = _extract_numeric_literal(cmp_node)
                    if rv is not None and not _is_binary_flag_compare(op, rv):
                        targets.append((comp_idx, "comp", oi, rv))
                comp_idx += 1

        for target_i, side, oi, val in targets:
            delta = abs(val) * PARAM_PERTURB_PCT
            for mult in (-1.0, 1.0):
                new_val = val + mult * delta
                t_copy = copy.deepcopy(tree)
                c_i = 0
                for node in ast.walk(t_copy):
                    if isinstance(node, ast.Compare):
                        if c_i == target_i:
                            if side == "left":
                                node.left = ast.Constant(value=round(new_val, 8))
                            else:
                                node.comparators[oi] = ast.Constant(value=round(new_val, 8))
                            break
                        c_i += 1
                new_expr = ast.unparse(t_copy.body)
                kwargs = {
                    "signal_id": spec.signal_id,
                    "name": spec.name,
                    "description": spec.description,
                    "sources": spec.sources,
                    "long_expr": new_expr if attr == "long_expr" else spec.long_expr,
                    "short_expr": new_expr if attr == "short_expr" else spec.short_expr,
                    "params": dict(spec.params),
                    "metadata": dict(spec.metadata),
                }
                perturbed.append(SignalSpec(**kwargs))

    return perturbed


# ---------------------------------------------------------------------------
# Precomputed VerifyUniverseV3 (Unconditional Sealed Lock + Full-Source Pools)
# ---------------------------------------------------------------------------

@dataclass
class PreparedPanelV3:
    panel: DayPanel
    fillable_0m: np.ndarray        # bool (N,)
    fillable_1m: np.ndarray        # bool (N,)
    fillable_2m: np.ndarray        # bool (N,)
    tick_rate_0m: np.ndarray       # float64 (N,)
    tick_rate_1m: np.ndarray       # float64 (N,)
    tick_rate_2m: np.ndarray       # float64 (N,)
    gross_ret_0m: np.ndarray       # float32 (N, 17)
    gross_ret_1m: np.ndarray       # float32 (N, 17)
    gross_ret_2m: np.ndarray       # float32 (N, 17)
    mfe_long_30m: np.ndarray       # float64 (N,)
    mfe_short_30m: np.ndarray      # float64 (N,)
    mfe_long_60m: np.ndarray       # float64 (N,)
    mfe_short_60m: np.ndarray      # float64 (N,)
    mfe_long_eod: np.ndarray       # float64 (N,)
    mfe_short_eod: np.ndarray      # float64 (N,)
    mae_long_eod: np.ndarray       # float64 (N,)
    mae_short_eod: np.ndarray      # float64 (N,)
    minute_slots: np.ndarray       # int16 (N,)
    session_end_slot: int
    slot_to_idx: dict[int, int]


class VerifyUniverseV3:
    """Memory-bounded precomputed universe with unconditional sealed locks & source-matched pools."""

    def __init__(
        self,
        panels: Sequence[DayPanel],
        eval_dates: Sequence[str],
        *,
        split: str = "dev",
        max_horizon_days: int = DEFAULT_MAX_HORIZON_DAYS,
        allow_sealed: bool = False,
    ) -> None:
        self.split = split
        self.eval_dates = sorted(set(eval_dates))
        self.max_horizon_days = max_horizon_days
        self.prepared: list[PreparedPanelV3] = []

        # Unconditionally guard EVERY eval_date regardless of split name or future_dates metadata!
        for d in self.eval_dates:
            guard_date_access(d, allow_sealed=allow_sealed)
            if split == "dev" and (d > DEV_END or d >= SEALED_TEST_START):
                raise SealedTestAccessError(f"Dev eval_date {d!r} breaches DEV_END ({DEV_END}).")

        slot_refs_acc: dict[tuple[str, int], list[tuple[int, int]]] = {}
        pool_0m_acc: dict[tuple[str, int], list[np.ndarray]] = {}
        opt_0m_acc: dict[tuple[str, int], list[np.ndarray]] = {}

        for p_idx, p in enumerate(panels):
            guard_date_access(p.date, allow_sealed=allow_sealed)
            if split == "dev" and (p.date > DEV_END or p.date >= SEALED_TEST_START):
                raise SealedTestAccessError(
                    f"Dev panel {p.symbol} {p.date!r} breaches DEV_END ({DEV_END})."
                )
            # Every forward daily close MUST carry a valid non-empty future_date strictly > p.date!
            for hd in p.future_closes:
                fdate = p.future_dates.get(hd)
                if not isinstance(fdate, str) or len(fdate) != 10 or fdate <= p.date:
                    raise SplitLeakageError(
                        f"Panel {p.symbol} {p.date} has invalid/missing future_dates[{hd}]={fdate!r}."
                    )
            for _, fdate in p.future_dates.items():
                if not isinstance(fdate, str) or len(fdate) != 10:
                    raise SplitLeakageError(f"Panel {p.symbol} {p.date} has invalid future_date {fdate!r}.")
                guard_label_horizon(
                    p.date, fdate, max_horizon_days=max_horizon_days,
                    split=split, allow_sealed=allow_sealed,
                )

            prep = self._prepare_one(p)
            self.prepared.append(prep)
            has_opt = "hkex_options" in p.available_sources

            for i in range(len(p.closes)):
                if not prep.fillable_0m[i]:
                    continue
                slot = int(prep.minute_slots[i])
                if slot < 0:
                    continue
                key = (p.date, slot)
                slot_refs_acc.setdefault(key, []).append((p_idx, i))
                pool_0m_acc.setdefault(key, []).append(prep.gross_ret_0m[i])
                if has_opt:
                    opt_0m_acc.setdefault(key, []).append(prep.gross_ret_0m[i])

        def _pack_mats(acc: dict[tuple[str, int], list[np.ndarray]]) -> tuple[dict[tuple[str, int], np.ndarray], dict[tuple[str, int], np.ndarray]]:
            mats: dict[tuple[str, int], np.ndarray] = {}
            means: dict[tuple[str, int], np.ndarray] = {}
            for k, rows in acc.items():
                mat = np.vstack(rows).astype(np.float32)
                mats[k] = mat
                with np.errstate(invalid="ignore"):
                    means[k] = np.nanmean(mat.astype(np.float64), axis=0).astype(np.float32)
            return mats, means

        self.slot_refs = slot_refs_acc
        self.pool_0m_matrix, self.pool_0m_mean = _pack_mats(pool_0m_acc)
        self.opt_pool_0m_matrix, self.opt_pool_0m_mean = _pack_mats(opt_0m_acc)

        # Lazy caches keyed by exact required source set for full-source-matched pools!
        self._source_slot_cache: dict[tuple[frozenset[str], str, int], list[tuple[int, int]]] = {}
        self._barrier_ref_cache: dict[tuple[str, int, int, int], float] = {}

    def get_pool_views(self, uses_options: bool) -> dict[str, Any]:
        """Return precomputed horizon matrix/mean for options vs all pool (strict, no fallback)."""
        if uses_options:
            return {"mat": self.opt_pool_0m_matrix, "mean": self.opt_pool_0m_mean}
        return {"mat": self.pool_0m_matrix, "mean": self.pool_0m_mean}

    def get_eligible_refs(
        self,
        req_sources: frozenset[str],
        date_str: str,
        slot: int,
    ) -> list[tuple[int, int]]:
        """Return all fillable `(panel_idx, bar_idx)` in `(date_str, slot)` satisfying `req_sources`."""
        ck = (req_sources, date_str, slot)
        cached = self._source_slot_cache.get(ck)
        if cached is not None:
            return cached
        raw_refs = self.slot_refs.get((date_str, slot), ())
        elig = [
            (p_idx, b_idx)
            for p_idx, b_idx in raw_refs
            if req_sources <= self.prepared[p_idx].panel.available_sources
        ]
        self._source_slot_cache[ck] = elig
        return elig

    def get_slot_source_mean(
        self,
        req_sources: frozenset[str],
        date_str: str,
        slot: int,
    ) -> np.ndarray | None:
        elig = self.get_eligible_refs(req_sources, date_str, slot)
        if not elig:
            return None
        mat = np.vstack([self.prepared[pi].gross_ret_0m[bi].astype(np.float64) for pi, bi in elig])
        with np.errstate(invalid="ignore"):
            return np.nanmean(mat, axis=0)

    def get_ref_barrier_net_tick1(
        self,
        barrier_name: str,
        tp: float,
        sl: float,
        max_hold_mins: int | None,
        p_idx: int,
        bar_i: int,
        direction: int,
    ) -> float:
        ck = (barrier_name, p_idx, bar_i, direction)
        cached = self._barrier_ref_cache.get(ck)
        if cached is not None:
            return cached
        prep = self.prepared[p_idx]
        p = prep.panel
        slot = int(prep.minute_slots[bar_i])
        j0 = prep.slot_to_idx.get(slot + 1)
        val = math.nan
        if j0 is not None:
            gross, _, _, _ = _price_one_barrier(
                p.opens, p.highs, p.lows, p.closes, prep.minute_slots,
                j0, direction, tp, sl, max_hold_mins,
            )
            tr = float(prep.tick_rate_0m[bar_i])
            if math.isfinite(gross) and math.isfinite(tr):
                val = gross - COST_RATE - tr
        self._barrier_ref_cache[ck] = val
        return val

    @staticmethod
    def _prepare_one(p: DayPanel) -> PreparedPanelV3:
        n = len(p.closes)
        n_h = len(HORIZONS_V3)
        fill0 = np.zeros(n, dtype=bool)
        fill1 = np.zeros(n, dtype=bool)
        fill2 = np.zeros(n, dtype=bool)
        tr0 = np.full(n, np.nan, dtype=np.float64)
        tr1 = np.full(n, np.nan, dtype=np.float64)
        tr2 = np.full(n, np.nan, dtype=np.float64)
        ret0 = np.full((n, n_h), np.nan, dtype=np.float32)
        ret1 = np.full((n, n_h), np.nan, dtype=np.float32)
        ret2 = np.full((n, n_h), np.nan, dtype=np.float32)
        mfe_l30 = np.full(n, np.nan, dtype=np.float64)
        mfe_s30 = np.full(n, np.nan, dtype=np.float64)
        mfe_l60 = np.full(n, np.nan, dtype=np.float64)
        mfe_s60 = np.full(n, np.nan, dtype=np.float64)
        mfe_leod = np.full(n, np.nan, dtype=np.float64)
        mfe_seod = np.full(n, np.nan, dtype=np.float64)
        mae_leod = np.full(n, np.nan, dtype=np.float64)
        mae_seod = np.full(n, np.nan, dtype=np.float64)

        slots = np.array(
            [_hk_session_slot(tk[11:16] if len(tk) >= 16 else tk[:5]) for tk in p.time_keys],
            dtype=np.int16,
        )
        slot_to_idx: dict[int, int] = {}
        valid_slots: list[int] = []
        for idx in range(n):
            s = int(slots[idx])
            if s >= 0:
                valid_slots.append(s)
                if s not in slot_to_idx:
                    slot_to_idx[s] = idx
        session_end_slot = max(valid_slots) if valid_slots else HK_SESSION_MAX_SLOT

        hi64 = p.highs.astype(np.float64)
        lo64 = p.lows.astype(np.float64)
        op64 = p.opens.astype(np.float64)
        cl64 = p.closes.astype(np.float64)
        hi_clean = np.where(np.isfinite(hi64), hi64, -np.inf)
        lo_clean = np.where(np.isfinite(lo64) & (lo64 > 0), lo64, np.inf)
        suf_hi = np.maximum.accumulate(hi_clean[::-1])[::-1] if n > 0 else np.array([], dtype=np.float64)
        suf_lo = np.minimum.accumulate(lo_clean[::-1])[::-1] if n > 0 else np.array([], dtype=np.float64)

        max_gap = max(0.03, 1.5 * max(0.005, p.atr_pct))
        day_close = float(cl64[-1]) if (n > 0 and math.isfinite(cl64[-1])) else 0.0

        def _find_exit_idx(entry_slot: int, k_mins: int) -> int | None:
            target = entry_slot + k_mins - 1
            if target > HK_SESSION_MAX_SLOT:
                return None
            return slot_to_idx.get(target)

        def _fill_row(dest: np.ndarray, row_i: int, entry_idx: int, entry_px: float) -> None:
            es = int(slots[entry_idx])
            for hi_i, h_name in enumerate(HORIZONS_V3):
                if h_name in INTRADAY_HORIZON_MINS_V3:
                    ex_i = _find_exit_idx(es, INTRADAY_HORIZON_MINS_V3[h_name])
                    if ex_i is not None and math.isfinite(cl64[ex_i]) and cl64[ex_i] > 0:
                        dest[row_i, hi_i] = cl64[ex_i] / entry_px - 1.0
                elif h_name == "close":
                    if day_close > 0:
                        dest[row_i, hi_i] = day_close / entry_px - 1.0
                else:
                    fc = p.future_closes.get(DAILY_HORIZON_DAYS_V3[h_name])
                    if fc is not None and math.isfinite(fc) and fc > 0:
                        dest[row_i, hi_i] = fc / entry_px - 1.0

        for i in range(n):
            s_i = int(slots[i])
            if s_i < 0:
                continue
            ref_c = float(cl64[i])
            if not math.isfinite(ref_c) or ref_c <= 0.0:
                continue

            j0 = slot_to_idx.get(s_i + 1)
            if j0 is not None:
                ep0 = float(op64[j0])
                if math.isfinite(ep0) and ep0 > 0.0 and float(p.volumes[j0]) > 0.0 and abs(ep0 / ref_c - 1.0) <= max_gap:
                    fill0[i] = True
                    tr0[i] = hk_tick_cost_rate(ep0, p.date, 1.0)
                    _fill_row(ret0, i, j0, ep0)
                    hi_eod = float(suf_hi[j0])
                    lo_eod = float(suf_lo[j0])
                    if math.isfinite(hi_eod) and math.isfinite(lo_eod):
                        mfe_leod[i] = max(0.0, hi_eod / ep0 - 1.0)
                        mfe_seod[i] = max(0.0, 1.0 - lo_eod / ep0)
                        mae_leod[i] = lo_eod / ep0 - 1.0
                        mae_seod[i] = 1.0 - hi_eod / ep0
                    s_j0 = int(slots[j0])
                    end30 = j0
                    while end30 + 1 < n and int(slots[end30 + 1]) <= min(HK_SESSION_MAX_SLOT, s_j0 + 29):
                        end30 += 1
                    end60 = end30
                    while end60 + 1 < n and int(slots[end60 + 1]) <= min(HK_SESSION_MAX_SLOT, s_j0 + 59):
                        end60 += 1
                    h30 = float(np.max(hi_clean[j0:end30 + 1]))
                    l30 = float(np.min(lo_clean[j0:end30 + 1]))
                    if math.isfinite(h30) and math.isfinite(l30):
                        mfe_l30[i] = max(0.0, h30 / ep0 - 1.0)
                        mfe_s30[i] = max(0.0, 1.0 - l30 / ep0)
                    h60 = float(np.max(hi_clean[j0:end60 + 1]))
                    l60 = float(np.min(lo_clean[j0:end60 + 1]))
                    if math.isfinite(h60) and math.isfinite(l60):
                        mfe_l60[i] = max(0.0, h60 / ep0 - 1.0)
                        mfe_s60[i] = max(0.0, 1.0 - l60 / ep0)

            j1 = slot_to_idx.get(s_i + 2)
            if j1 is not None:
                ep1 = float(op64[j1])
                if math.isfinite(ep1) and ep1 > 0.0 and float(p.volumes[j1]) > 0.0 and abs(ep1 / ref_c - 1.0) <= max_gap:
                    fill1[i] = True
                    tr1[i] = hk_tick_cost_rate(ep1, p.date, 1.0)
                    _fill_row(ret1, i, j1, ep1)

            j2 = slot_to_idx.get(s_i + 3)
            if j2 is not None:
                ep2 = float(op64[j2])
                if math.isfinite(ep2) and ep2 > 0.0 and float(p.volumes[j2]) > 0.0 and abs(ep2 / ref_c - 1.0) <= max_gap:
                    fill2[i] = True
                    tr2[i] = hk_tick_cost_rate(ep2, p.date, 1.0)
                    _fill_row(ret2, i, j2, ep2)

        return PreparedPanelV3(
            panel=p,
            fillable_0m=fill0,
            fillable_1m=fill1,
            fillable_2m=fill2,
            tick_rate_0m=tr0,
            tick_rate_1m=tr1,
            tick_rate_2m=tr2,
            gross_ret_0m=ret0,
            gross_ret_1m=ret1,
            gross_ret_2m=ret2,
            mfe_long_30m=mfe_l30,
            mfe_short_30m=mfe_s30,
            mfe_long_60m=mfe_l60,
            mfe_short_60m=mfe_s60,
            mfe_long_eod=mfe_leod,
            mfe_short_eod=mfe_seod,
            mae_long_eod=mae_leod,
            mae_short_eod=mae_seod,
            minute_slots=slots,
            session_end_slot=session_end_slot,
            slot_to_idx=slot_to_idx,
        )


# ---------------------------------------------------------------------------
# Trade Extraction
# ---------------------------------------------------------------------------

@dataclass
class ExtractedTradesV3:
    total_triggers: int
    filled_count: int
    unfillable_count: int
    req_sources: frozenset[str]
    uses_options_pool: bool
    symbols: list[str]
    dates: list[str]
    minute_slots: list[int]
    directions: np.ndarray            # int8 (M,)
    panel_indices: list[int]
    bar_indices: list[int]
    tick_rate_0m: np.ndarray          # float64 (M,)
    abs_net_0m: np.ndarray            # float64 (M, 17)
    abs_net_tick1: np.ndarray         # float64 (M, 17)
    abs_net_tick2: np.ndarray         # float64 (M, 17)
    abs_net_delay_tick1: np.ndarray   # float64 (M, 17)
    exc_net_tick1: np.ndarray         # float64 (M, 17)
    mfe_30m: np.ndarray
    mfe_60m: np.ndarray
    mfe_eod: np.ndarray
    mae_eod: np.ndarray
    barriers: dict[str, dict[str, np.ndarray]]
    opt_near_ret: np.ndarray
    opt_dte0_barrier_ret: np.ndarray
    opt_dte0_eod_ret: np.ndarray
    iv_sources: dict[str, int]

    @property
    def unfillable_rate(self) -> float:
        return self.unfillable_count / max(1, self.total_triggers)

    @property
    def trigger_sd_keys(self) -> set[tuple[str, str]]:
        return {(s, d) for s, d in zip(self.symbols, self.dates)}

    @property
    def trigger_sdd_keys(self) -> set[tuple[str, str, int]]:
        return {(s, d, int(dr)) for s, d, dr in zip(self.symbols, self.dates, self.directions)}


def extract_trades_v3(
    spec: SignalSpec,
    universe: VerifyUniverseV3,
    *,
    delay_mins: int = 2,
) -> ExtractedTradesV3:
    n_h = len(HORIZONS_V3)
    req_sources = frozenset(spec.sources)
    uses_opt = "hkex_options" in req_sources

    total_trig = 0
    unfill = 0
    syms: list[str] = []
    dates: list[str] = []
    mslots: list[int] = []
    dirs: list[int] = []
    p_idxs: list[int] = []
    b_idxs: list[int] = []
    tr_list: list[float] = []
    r0_list: list[np.ndarray] = []
    rt1_list: list[np.ndarray] = []
    rt2_list: list[np.ndarray] = []
    rdel_list: list[np.ndarray] = []
    rexc_list: list[np.ndarray] = []
    mfe30_l: list[float] = []
    mfe60_l: list[float] = []
    mfee_l: list[float] = []
    maee_l: list[float] = []

    bar_acc: dict[str, dict[str, list[float]]] = {
        name: {"tick1": [], "tick2": [], "delay_tick1": [], "outcome": []}
        for name, _, _, _ in BARRIER_PRESETS_V3
    }
    opt_near_l: list[float] = []
    opt_d0_bar_l: list[float] = []
    opt_d0_eod_l: list[float] = []
    iv_src_counts: dict[str, int] = {}

    for p_idx, prep in enumerate(universe.prepared):
        p = prep.panel
        sig_arr = evaluate_signal_vectorized(
            spec, p.features, p.available_sources, len(p.closes), scalar_features=p.scalar_features
        )
        if not np.any(sig_arr):
            continue
        seen_dir: set[int] = set()
        for idx in np.flatnonzero(sig_arr):
            d_val = int(sig_arr[idx])
            if d_val in seen_dir:
                continue
            seen_dir.add(d_val)
            total_trig += 1
            if not prep.fillable_0m[idx]:
                unfill += 1
                continue

            s_i = int(prep.minute_slots[idx])
            pm = universe.get_slot_source_mean(req_sources, p.date, s_i)
            g0 = prep.gross_ret_0m[idx].astype(np.float64)
            tr0 = float(prep.tick_rate_0m[idx])
            if delay_mins == 1:
                g_del = prep.gross_ret_1m[idx].astype(np.float64)
                tr_del = float(prep.tick_rate_1m[idx])
                j_del = prep.slot_to_idx.get(s_i + 2) if prep.fillable_1m[idx] else None
            else:
                g_del = prep.gross_ret_2m[idx].astype(np.float64)
                tr_del = float(prep.tick_rate_2m[idx])
                j_del = prep.slot_to_idx.get(s_i + 3) if prep.fillable_2m[idx] else None

            abs0 = d_val * g0 - COST_RATE
            abst1 = abs0 - tr0
            abst2 = abs0 - 2.0 * tr0
            del_t1 = (d_val * g_del - COST_RATE - tr_del) if math.isfinite(tr_del) else np.full(n_h, np.nan, dtype=np.float64)
            exc_t1 = (d_val * (g0 - pm) - COST_RATE - tr0) if pm is not None else np.full(n_h, np.nan, dtype=np.float64)

            syms.append(p.symbol)
            dates.append(p.date)
            mslots.append(s_i)
            dirs.append(d_val)
            p_idxs.append(p_idx)
            b_idxs.append(int(idx))
            tr_list.append(tr0)
            r0_list.append(abs0)
            rt1_list.append(abst1)
            rt2_list.append(abst2)
            rdel_list.append(del_t1)
            rexc_list.append(exc_t1)

            if d_val > 0:
                mfe30_l.append(float(prep.mfe_long_30m[idx]))
                mfe60_l.append(float(prep.mfe_long_60m[idx]))
                mfee_l.append(float(prep.mfe_long_eod[idx]))
                maee_l.append(float(prep.mae_long_eod[idx]))
            else:
                mfe30_l.append(float(prep.mfe_short_30m[idx]))
                mfe60_l.append(float(prep.mfe_short_60m[idx]))
                mfee_l.append(float(prep.mfe_short_eod[idx]))
                maee_l.append(float(prep.mae_short_eod[idx]))

            j0 = prep.slot_to_idx.get(s_i + 1)
            sigma, iv_src = _resolve_t1_iv(p.scalar_features)
            iv_src_counts[iv_src] = iv_src_counts.get(iv_src, 0) + 1
            is_call = d_val > 0

            opt_bar_px = math.nan
            opt_bar_elap = 1
            opt_bar_out = 0
            for bname, tp, sl, mhold in BARRIER_PRESETS_V3:
                if j0 is not None:
                    bg, bpx, belap, bout = _price_one_barrier(
                        p.opens, p.highs, p.lows, p.closes, prep.minute_slots,
                        j0, d_val, tp, sl, mhold,
                    )
                    bar_acc[bname]["tick1"].append(bg - COST_RATE - tr0 if math.isfinite(bg) else math.nan)
                    bar_acc[bname]["tick2"].append(bg - COST_RATE - 2.0 * tr0 if math.isfinite(bg) else math.nan)
                    bar_acc[bname]["outcome"].append(float(bout))
                    if bname == "intra_tp30_sl15_eod":
                        opt_bar_px = bpx
                        opt_bar_elap = belap
                        opt_bar_out = bout
                else:
                    bar_acc[bname]["tick1"].append(math.nan)
                    bar_acc[bname]["tick2"].append(math.nan)
                    bar_acc[bname]["outcome"].append(0.0)

                if j_del is not None and math.isfinite(tr_del):
                    bgd, _, _, _ = _price_one_barrier(
                        p.opens, p.highs, p.lows, p.closes, prep.minute_slots,
                        j_del, d_val, tp, sl, mhold,
                    )
                    bar_acc[bname]["delay_tick1"].append(bgd - COST_RATE - tr_del if math.isfinite(bgd) else math.nan)
                else:
                    bar_acc[bname]["delay_tick1"].append(math.nan)

            if j0 is not None:
                s0 = float(p.opens[j0])
                sj0 = int(prep.minute_slots[j0])
                eod_px = float(p.closes[-1])
                eod_elap = max(1, prep.session_end_slot - sj0 + 1)
                opt_near_l.append(_simulate_bs_option_trade(
                    s0=s0, s1=opt_bar_px, elapsed_mins=opt_bar_elap, entry_slot=sj0,
                    session_end_slot=prep.session_end_slot, is_call=is_call, sigma=sigma,
                    dte_days=15.0, otm_pct=0.0, spread_rt=0.04, settle_at_expiry=False,
                ))
                # If barrier timed out at EOD (outcome==0), 0DTE settles at exact intrinsic value!
                opt_d0_bar_l.append(_simulate_bs_option_trade(
                    s0=s0, s1=opt_bar_px, elapsed_mins=opt_bar_elap, entry_slot=sj0,
                    session_end_slot=prep.session_end_slot, is_call=is_call, sigma=sigma,
                    dte_days=0.0, otm_pct=0.01, spread_rt=0.06, settle_at_expiry=(opt_bar_out == 0),
                ))
                opt_d0_eod_l.append(_simulate_bs_option_trade(
                    s0=s0, s1=eod_px, elapsed_mins=eod_elap, entry_slot=sj0,
                    session_end_slot=prep.session_end_slot, is_call=is_call, sigma=sigma,
                    dte_days=0.0, otm_pct=0.01, spread_rt=0.06, settle_at_expiry=True,
                ))
            else:
                opt_near_l.append(math.nan)
                opt_d0_bar_l.append(math.nan)
                opt_d0_eod_l.append(math.nan)

    empty_m = np.empty((0, n_h), dtype=np.float64)
    return ExtractedTradesV3(
        total_triggers=total_trig,
        filled_count=len(syms),
        unfillable_count=unfill,
        req_sources=req_sources,
        uses_options_pool=uses_opt,
        symbols=syms,
        dates=dates,
        minute_slots=mslots,
        directions=np.array(dirs, dtype=np.int8),
        panel_indices=p_idxs,
        bar_indices=b_idxs,
        tick_rate_0m=np.array(tr_list, dtype=np.float64),
        abs_net_0m=np.vstack(r0_list) if r0_list else empty_m,
        abs_net_tick1=np.vstack(rt1_list) if rt1_list else empty_m,
        abs_net_tick2=np.vstack(rt2_list) if rt2_list else empty_m,
        abs_net_delay_tick1=np.vstack(rdel_list) if rdel_list else empty_m,
        exc_net_tick1=np.vstack(rexc_list) if rexc_list else empty_m,
        mfe_30m=np.array(mfe30_l, dtype=np.float64),
        mfe_60m=np.array(mfe60_l, dtype=np.float64),
        mfe_eod=np.array(mfee_l, dtype=np.float64),
        mae_eod=np.array(maee_l, dtype=np.float64),
        barriers={
            bname: {k: np.array(v, dtype=np.float64) for k, v in dmap.items()}
            for bname, dmap in bar_acc.items()
        },
        opt_near_ret=np.array(opt_near_l, dtype=np.float64),
        opt_dte0_barrier_ret=np.array(opt_d0_bar_l, dtype=np.float64),
        opt_dte0_eod_ret=np.array(opt_d0_eod_l, dtype=np.float64),
        iv_sources=iv_src_counts,
    )


# ---------------------------------------------------------------------------
# Joint-Direction, Finite-Label-Conditioned, Source-Matched Permutations
# ---------------------------------------------------------------------------

def _group_valid_trades_by_slot(
    trades: ExtractedTradesV3,
    valid_mask: np.ndarray,
) -> list[tuple[tuple[str, int], list[int]]]:
    groups: dict[tuple[str, int], list[int]] = {}
    for i in np.flatnonzero(valid_mask):
        groups.setdefault((trades.dates[i], trades.minute_slots[i]), []).append(int(trades.directions[i]))
    return list(groups.items())


def _perm_pvalue_horizon_v3(
    obs_mean: float,
    h_idx: int,
    band_lo: int,
    band_hi: int,
    valid_mask: np.ndarray,
    trades: ExtractedTradesV3,
    universe: VerifyUniverseV3,
    *,
    excess: bool = False,
    n_perm: int = DEFAULT_N_PERM_V3,
    seed: int = 42,
) -> tuple[float, float]:
    """Source-matched, finite-label-conditioned, joint-direction Westfall-Young permutation."""
    if not np.any(valid_mask) or n_perm <= 0 or not math.isfinite(obs_mean):
        return 1.0, 1.0
    rng = np.random.default_rng(seed)
    width = band_hi - band_lo + 1
    rel_h = h_idx - band_lo
    perm_sum = np.zeros((n_perm, width), dtype=np.float64)
    perm_cnt = np.zeros((n_perm, width), dtype=np.int32)

    for (d_str, slot), dir_list in _group_valid_trades_by_slot(trades, valid_mask):
        elig = universe.get_eligible_refs(trades.req_sources, d_str, slot)
        if not elig:
            continue
        # Keep every eligible control with a finite tick cost & at least one finite horizon in band
        # so ALL horizons in band_lo..band_hi get their own full contributing draws!
        rows = []
        trs = []
        for pi, bi in elig:
            prep = universe.prepared[pi]
            row = prep.gross_ret_0m[bi, band_lo:band_hi + 1].astype(np.float64)
            tr = float(prep.tick_rate_0m[bi])
            if math.isfinite(tr) and np.any(np.isfinite(row)):
                rows.append(row)
                trs.append(tr)
        if len(rows) < len(dir_list):
            continue
        sub = np.vstack(rows)
        if excess:
            with np.errstate(invalid="ignore"):
                sub = sub - np.nanmean(sub, axis=0, keepdims=True)
        tr_arr = np.array(trs, dtype=np.float64)
        idx_mat = _draw_distinct_indices(rng, len(rows), len(dir_list), n_perm)
        for j, d_val in enumerate(dir_list):
            drawn = d_val * sub[idx_mat[:, j]] - COST_RATE - tr_arr[idx_mat[:, j], None]
            fin = np.isfinite(drawn)
            perm_cnt += fin
            perm_sum += np.where(fin, drawn, 0.0)

    with np.errstate(divide="ignore", invalid="ignore"):
        pmeans = np.where(perm_cnt > 0, perm_sum / perm_cnt, np.nan)
    valid_fixed = np.isfinite(pmeans[:, rel_h])
    if not np.any(valid_fixed):
        return 1.0, 1.0
    n_vf = int(np.sum(valid_fixed))
    p_fixed = float((1 + int(np.sum(pmeans[valid_fixed, rel_h] >= obs_mean - FLOAT_TIE_EPS))) / (1 + n_vf))

    with np.errstate(invalid="ignore"):
        band_max = np.nanmax(pmeans, axis=1)
    valid_wy = np.isfinite(band_max)
    n_vw = int(np.sum(valid_wy))
    p_wy = float((1 + int(np.sum(band_max[valid_wy] >= obs_mean - FLOAT_TIE_EPS))) / (1 + n_vw)) if n_vw > 0 else 1.0
    return p_fixed, p_wy


def _perm_pvalue_barrier_v3(
    obs_mean: float,
    barrier_name: str,
    tp: float,
    sl: float,
    max_hold: int | None,
    valid_mask: np.ndarray,
    trades: ExtractedTradesV3,
    universe: VerifyUniverseV3,
    *,
    n_perm: int = DEFAULT_N_PERM_V3,
    seed: int = 43,
) -> tuple[float, float]:
    """Joint-direction, source-matched, finite-conditioned without-replacement barrier permutation."""
    if not np.any(valid_mask) or n_perm <= 0 or not math.isfinite(obs_mean):
        return 1.0, 0.0
    rng = np.random.default_rng(seed)
    perm_sum = np.zeros(n_perm, dtype=np.float64)
    perm_cnt = np.zeros(n_perm, dtype=np.int32)
    pool_means: list[float] = []

    for (d_str, slot), dir_list in _group_valid_trades_by_slot(trades, valid_mask):
        elig = universe.get_eligible_refs(trades.req_sources, d_str, slot)
        if not elig:
            continue
        need_l = any(d > 0 for d in dir_list)
        need_s = any(d < 0 for d in dir_list)
        l_vals: list[float] = []
        s_vals: list[float] = []
        for pi, bi in elig:
            lv = universe.get_ref_barrier_net_tick1(barrier_name, tp, sl, max_hold, pi, bi, 1) if need_l else 0.0
            sv = universe.get_ref_barrier_net_tick1(barrier_name, tp, sl, max_hold, pi, bi, -1) if need_s else 0.0
            ok = (not need_l or math.isfinite(lv)) and (not need_s or math.isfinite(sv))
            if ok:
                l_vals.append(lv)
                s_vals.append(sv)
        k = len(l_vals)
        c = len(dir_list)
        if k < c:
            continue
        l_arr = np.array(l_vals, dtype=np.float64)
        s_arr = np.array(s_vals, dtype=np.float64)
        for d_val in dir_list:
            pool_means.append(float(np.mean(l_arr if d_val > 0 else s_arr)))

        # Joint without-replacement draw across BOTH directions so no stock occupies both sides!
        idx_mat = _draw_distinct_indices(rng, k, c, n_perm)
        for j, d_val in enumerate(dir_list):
            drawn = (l_arr if d_val > 0 else s_arr)[idx_mat[:, j]]
            perm_cnt += 1
            perm_sum += drawn

    valid_draws = perm_cnt > 0
    if not np.any(valid_draws):
        return 1.0, 0.0
    pmeans = perm_sum[valid_draws] / perm_cnt[valid_draws]
    ge = int(np.sum(pmeans >= obs_mean - FLOAT_TIE_EPS))
    pool_avg = float(np.mean(pool_means)) if pool_means else 0.0
    return float((1 + ge) / (1 + len(pmeans))), round(pool_avg * 10000.0, 2)


def _perm_pvalue_mfe_burst_v3(
    obs_rates: dict[float, float],
    valid_mask: np.ndarray,
    trades: ExtractedTradesV3,
    universe: VerifyUniverseV3,
    *,
    window: str = "eod",
    n_perm: int = DEFAULT_N_PERM_V3,
    seed: int = 44,
) -> tuple[dict[float, float], dict[float, float]]:
    """Joint-direction, source-matched, finite-conditioned MFE burst permutation test."""
    thresholds = sorted(obs_rates.keys())
    if not np.any(valid_mask) or n_perm <= 0:
        return {th: 1.0 for th in thresholds}, {th: 0.0 for th in thresholds}

    rng = np.random.default_rng(seed)
    hit_sum = {th: np.zeros(n_perm, dtype=np.int32) for th in thresholds}
    tot_cnt = np.zeros(n_perm, dtype=np.int32)
    pool_rate_acc: dict[float, list[float]] = {th: [] for th in thresholds}

    for (d_str, slot), dir_list in _group_valid_trades_by_slot(trades, valid_mask):
        elig = universe.get_eligible_refs(trades.req_sources, d_str, slot)
        if not elig:
            continue
        need_l = any(d > 0 for d in dir_list)
        need_s = any(d < 0 for d in dir_list)
        l_vals: list[float] = []
        s_vals: list[float] = []
        for pi, bi in elig:
            prep = universe.prepared[pi]
            lv = float((prep.mfe_long_60m if window == "60m" else prep.mfe_long_eod)[bi]) if need_l else 0.0
            sv = float((prep.mfe_short_60m if window == "60m" else prep.mfe_short_eod)[bi]) if need_s else 0.0
            if (not need_l or math.isfinite(lv)) and (not need_s or math.isfinite(sv)):
                l_vals.append(lv)
                s_vals.append(sv)
        k = len(l_vals)
        c = len(dir_list)
        if k < c:
            continue
        l_arr = np.array(l_vals, dtype=np.float64)
        s_arr = np.array(s_vals, dtype=np.float64)
        for d_val in dir_list:
            arr = l_arr if d_val > 0 else s_arr
            for th in thresholds:
                pool_rate_acc[th].append(float(np.mean(arr >= th - FLOAT_TIE_EPS)))

        # Joint without-replacement draw across BOTH directions!
        idx_mat = _draw_distinct_indices(rng, k, c, n_perm)
        for j, d_val in enumerate(dir_list):
            drawn = (l_arr if d_val > 0 else s_arr)[idx_mat[:, j]]
            tot_cnt += 1
            for th in thresholds:
                hit_sum[th] += (drawn >= th - FLOAT_TIE_EPS)

    valid_draws = tot_cnt > 0
    n_vd = int(np.sum(valid_draws))
    pvals: dict[float, float] = {}
    pool_means: dict[float, float] = {}
    for th in thresholds:
        if n_vd > 0:
            prates = hit_sum[th][valid_draws] / tot_cnt[valid_draws]
            ge = int(np.sum(prates >= obs_rates[th] - FLOAT_TIE_EPS))
            pvals[th] = round(float((1 + ge) / (1 + n_vd)), 5)
        else:
            pvals[th] = 1.0
        pool_means[th] = round(float(np.mean(pool_rate_acc[th])) if pool_rate_acc[th] else 0.0, 4)
    return pvals, pool_means


# ---------------------------------------------------------------------------
# Diagnostics Helpers (Half-Split, Positive Day Share, AST Param Stability)
# ---------------------------------------------------------------------------

def _both_halves_check(
    trade_rets: np.ndarray,
    trade_dates: Sequence[str],
    eval_dates: Sequence[str],
) -> tuple[bool, float, float]:
    if not eval_dates or len(trade_rets) == 0:
        return False, 0.0, 0.0
    mid = eval_dates[len(eval_dates) // 2]
    h1 = [float(r) for r, d in zip(trade_rets, trade_dates) if math.isfinite(r) and d < mid]
    h2 = [float(r) for r, d in zip(trade_rets, trade_dates) if math.isfinite(r) and d >= mid]
    m1 = float(np.mean(h1)) * 10000.0 if h1 else -999.0
    m2 = float(np.mean(h2)) * 10000.0 if h2 else -999.0
    return (bool(h1) and bool(h2) and m1 > 0.0 and m2 > 0.0), round(m1, 2), round(m2, 2)


def _positive_day_share(trade_rets: np.ndarray, trade_dates: Sequence[str]) -> float:
    by_day: dict[str, list[float]] = {}
    for r, d in zip(trade_rets, trade_dates):
        if math.isfinite(r):
            by_day.setdefault(d, []).append(float(r))
    if not by_day:
        return 0.0
    pos = sum(1 for vals in by_day.values() if float(np.mean(vals)) > 0.0)
    return round(pos / len(by_day), 4)


def _param_survival_v3(
    spec: SignalSpec,
    universe: VerifyUniverseV3,
    *,
    objective_kind: str,
    objective_key: str,
    base_trades: int,
    delay_mins: int,
) -> tuple[float, int, int]:
    """Perturb ALL spec.params AND inline numeric thresholds by ±10% (zero literal bypass)."""
    neighbors = _build_perturbed_specs(spec)
    if not neighbors:
        return 1.0, 0, 0
    survived = 0
    total = len(neighbors)
    min_n = max(6, int(0.45 * base_trades))
    req_sources = frozenset(spec.sources)

    for nspec in neighbors:
        tr = extract_trades_v3(nspec, universe, delay_mins=delay_mins)
        if tr.filled_count < min_n or tr.unfillable_rate > MAX_UNFILLABLE_RATE:
            continue

        if objective_kind == "horizon":
            hi = HORIZONS_V3.index(objective_key)
            v0 = tr.abs_net_tick1[:, hi]
            vdel = tr.abs_net_delay_tick1[:, hi]
            m = np.isfinite(v0)
            if int(np.sum(m)) < min_n:
                continue
            m0 = float(np.mean(v0[m]))
            md = float(np.mean(np.where(np.isfinite(vdel[m]), vdel[m], -COST_RATE)))
            if m0 > 0.0 and md > 0.0:
                survived += 1
        elif objective_kind == "barrier":
            bmap = tr.barriers[objective_key]
            v0 = bmap["tick1"]
            vdel = bmap["delay_tick1"]
            m = np.isfinite(v0)
            if int(np.sum(m)) < min_n:
                continue
            m0 = float(np.mean(v0[m]))
            md = float(np.mean(np.where(np.isfinite(vdel[m]), vdel[m], -COST_RATE)))
            if m0 > 0.0 and md > 0.0:
                survived += 1
        else:  # burst
            th = 0.05 if "5pct" in objective_key else 0.03
            fin = np.isfinite(tr.mfe_eod) & np.isfinite(tr.mae_eod)
            if int(np.sum(fin)) < min_n:
                continue
            obs_r = float(np.mean(tr.mfe_eod[fin] >= th - FLOAT_TIE_EPS))
            m50 = float(np.percentile(tr.mfe_eod[fin], 50))
            mae50 = float(np.percentile(np.abs(tr.mae_eod[fin]), 50))
            pr = []
            for d_str, sl_i, d_v in zip(tr.dates, tr.minute_slots, tr.directions):
                elig = universe.get_eligible_refs(req_sources, d_str, sl_i)
                vals = [
                    float((universe.prepared[pi].mfe_long_eod if int(d_v) > 0 else universe.prepared[pi].mfe_short_eod)[bi])
                    for pi, bi in elig
                ]
                fvals = [x for x in vals if math.isfinite(x)]
                if fvals:
                    pr.append(sum(1 for x in fvals if x >= th - FLOAT_TIE_EPS) / len(fvals))
            pool_r = float(np.mean(pr)) if pr else 0.01
            lift = obs_r / max(1e-4, pool_r)
            if lift >= 1.35 and (m50 / max(1e-4, mae50)) >= 1.05:
                survived += 1

    return (survived / total if total > 0 else 1.0), survived, total


# ---------------------------------------------------------------------------
# Main Verify v3 Entry Point
# ---------------------------------------------------------------------------

def verify_signal_v3(
    spec: SignalSpec,
    universe: VerifyUniverseV3,
    *,
    n_perm: int = DEFAULT_N_PERM_V3,
    seed: int = 42,
    min_watch_trades: int = 200,
    min_watch_days: int = 50,
    min_watch_syms: int = 10,
    min_watch_per_stock_month: float = 1.0,
    min_sanity_trades: int = MIN_SANITY_TRADES,
    min_sanity_days: int = MIN_SANITY_DAYS,
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """Evaluate one SignalSpec under hardened Verify v3 (Dual Stock + Option/0DTE Payoff).

    Frequency is NEVER a hard gate on `intraday_stock` or `sparse_burst` (only the bare
    mathematical sanity floor `min_sanity_trades=3, min_sanity_days=2` prevents undefined
    stats on 1-2 anecdotes). Frequency is surfaced as a reference & grade dimension
    (`frequency_tier`: `low_freq_event` / `regular` / `high_freq_watch`).
    """
    validate_signal_spec(spec)
    band = resolve_band_v3(spec)
    lo_h, hi_h = band_indices_v3(band)
    delay_mins = 1 if band == "scalp" else 2
    trades = extract_trades_v3(spec, universe, delay_mins=delay_mins)
    active_days = len(set(trades.dates))
    n_eval_days = max(1, len(universe.eval_dates))

    def _contrib_counts(mask: np.ndarray) -> tuple[int, int, int, float]:
        idxs = np.flatnonzero(mask)
        if len(idxs) == 0:
            return 0, 0, 0, 0.0
        n_q = int(len(idxs))
        d_q = len({trades.dates[i] for i in idxs})
        s_q = len({trades.symbols[i] for i in idxs})
        per_sym_mo = (n_q / max(1, s_q)) / (n_eval_days / 21.0)
        return n_q, d_q, s_q, round(per_sym_mo, 2)

    # 1. Per-horizon stock curve
    h_curve: list[dict[str, Any]] = []
    best_h_idx: int | None = None
    best_h_score = -1e18

    for hi_i, h_name in enumerate(HORIZONS_V3):
        if trades.filled_count == 0:
            h_curve.append({"horizon": h_name, "n": 0, "mean_0m_bp": None, "mean_tick1_bp": None,
                            "mean_tick2_bp": None, "mean_delay_bp": None, "exc_tick1_bp": None,
                            "pf_tick1": 0.0, "win_rate_tick1": 0.0})
            continue
        c0 = trades.abs_net_0m[:, hi_i]
        ct1 = trades.abs_net_tick1[:, hi_i]
        ct2 = trades.abs_net_tick2[:, hi_i]
        cdel = trades.abs_net_delay_tick1[:, hi_i]
        cexc = trades.exc_net_tick1[:, hi_i]
        m = np.isfinite(ct1)
        cnt = int(np.sum(m))
        if cnt == 0:
            h_curve.append({"horizon": h_name, "n": 0, "mean_0m_bp": None, "mean_tick1_bp": None,
                            "mean_tick2_bp": None, "mean_delay_bp": None, "exc_tick1_bp": None,
                            "pf_tick1": 0.0, "win_rate_tick1": 0.0})
            continue
        v0 = c0[m]
        vt1 = ct1[m]
        vt2 = ct2[m]
        vdel_cons = np.where(np.isfinite(cdel[m]), cdel[m], -COST_RATE)
        vexc = cexc[m & np.isfinite(cexc)]
        m0 = float(np.mean(v0))
        mt1 = float(np.mean(vt1))
        mt2 = float(np.mean(vt2))
        mdel = float(np.mean(vdel_cons))
        mexc = float(np.mean(vexc)) if len(vexc) > 0 else math.nan
        pf = _profit_factor(vt1)
        wr = float(np.mean(vt1 > 0.0))
        h_curve.append({
            "horizon": h_name,
            "n": cnt,
            "mean_0m_bp": round(m0 * 10000.0, 2),
            "mean_tick1_bp": round(mt1 * 10000.0, 2),
            "mean_tick2_bp": round(mt2 * 10000.0, 2),
            "mean_delay_bp": round(mdel * 10000.0, 2),
            "exc_tick1_bp": round(mexc * 10000.0, 2) if math.isfinite(mexc) else None,
            "pf_tick1": round(pf, 3),
            "win_rate_tick1": round(wr, 4),
        })
        if lo_h <= hi_i <= hi_h and mt1 > 0.0 and mdel > 0.0 and math.isfinite(mexc) and mexc > 0.0:
            std_t1 = float(np.std(vt1)) if len(vt1) > 1 else 0.01
            t_proxy = mt1 / max(1e-4, std_t1 / math.sqrt(cnt))
            sc = t_proxy * min(2.0, math.sqrt(max(0.1, pf)))
            if sc > best_h_score:
                best_h_score = sc
                best_h_idx = hi_i

    best_horizon_summary: dict[str, Any] | None = None
    if best_h_idx is not None:
        h_name = HORIZONS_V3[best_h_idx]
        ct1 = trades.abs_net_tick1[:, best_h_idx]
        cdel = trades.abs_net_delay_tick1[:, best_h_idx]
        cexc = trades.exc_net_tick1[:, best_h_idx]
        m = np.isfinite(ct1)
        m_exc = m & np.isfinite(cexc)
        vt1 = ct1[m]
        vdel_cons = np.where(np.isfinite(cdel[m]), cdel[m], -COST_RATE)
        vexc = cexc[m_exc]
        n_q, d_q, s_q, psm_q = _contrib_counts(m)
        del_fill_rate = float(np.sum(m & np.isfinite(cdel)) / max(1, n_q))
        mt1 = float(np.mean(vt1))
        mdel = float(np.mean(vdel_cons))
        mexc = float(np.mean(vexc)) if len(vexc) > 0 else 0.0
        band_valid_abs = np.any(np.isfinite(trades.abs_net_tick1[:, lo_h:hi_h + 1]), axis=1)
        band_valid_exc = np.any(np.isfinite(trades.exc_net_tick1[:, lo_h:hi_h + 1]), axis=1)
        p_abs_fixed, p_abs_wy = _perm_pvalue_horizon_v3(
            mt1, best_h_idx, lo_h, hi_h, band_valid_abs, trades, universe, excess=False, n_perm=n_perm, seed=seed
        )
        p_exc_fixed, p_exc_wy = _perm_pvalue_horizon_v3(
            mexc, best_h_idx, lo_h, hi_h, band_valid_exc, trades, universe, excess=True, n_perm=n_perm, seed=seed + 1
        )
        ex_sym_ok, ex_sym_m, ex_day_ok, ex_day_m = _leave_one_out_checks(ct1, trades.symbols, trades.dates)
        halves_ok, h1_bp, h2_bp = _both_halves_check(ct1, trades.dates, universe.eval_dates)
        pday_sh = _positive_day_share(ct1, trades.dates)
        neigh = [i for i in (best_h_idx - 1, best_h_idx + 1) if lo_h <= i <= hi_h]
        neigh_pos = sum(1 for i in neigh if (h_curve[i]["mean_tick1_bp"] or -1.0) > 0.0)
        best_horizon_summary = {
            "horizon": h_name,
            "horizon_idx": best_h_idx,
            "n": n_q,
            "active_days": d_q,
            "unique_symbols": s_q,
            "per_sym_month": psm_q,
            "mean_0m_bp": h_curve[best_h_idx]["mean_0m_bp"],
            "mean_tick1_bp": round(mt1 * 10000.0, 2),
            "mean_tick2_bp": h_curve[best_h_idx]["mean_tick2_bp"],
            "mean_delay_bp": round(mdel * 10000.0, 2),
            "delay_fill_rate": round(del_fill_rate, 4),
            "delay_retention": round(mdel / mt1 if mt1 > 1e-12 else 0.0, 4),
            "exc_tick1_bp": round(mexc * 10000.0, 2),
            "pf_tick1": round(_profit_factor(vt1), 3),
            "win_rate_tick1": round(float(np.mean(vt1 > 0.0)), 4),
            "p_raw_abs": round(p_abs_fixed, 5),
            "p_raw_exc": round(p_exc_fixed, 5),
            "p_wy_abs": round(p_abs_wy, 5),
            "p_wy_exc": round(p_exc_wy, 5),
            # No min(abs, exc) cherry-picking: excess WY governs significance, abs WY also checked!
            "p_vehicle": round(max(p_exc_wy, 0.5 * p_abs_wy), 5),
            "excl_top_sym_ok": ex_sym_ok,
            "excl_top_sym_bp": round(ex_sym_m * 10000.0, 2),
            "excl_top_day_ok": ex_day_ok,
            "excl_top_day_bp": round(ex_day_m * 10000.0, 2),
            "positive_day_share": pday_sh,
            "both_halves_ok": halves_ok,
            "half1_bp": h1_bp,
            "half2_bp": h2_bp,
            "neighbor_pos_share": round(neigh_pos / max(1, len(neigh)), 2),
            "regime_breakdown": compute_regime_breakdown(ct1, trades.dates),
        }

    # 2. Triple-barrier causal exits (Bonferroni-4 across dependent barrier presets)
    barrier_summaries: dict[str, dict[str, Any]] = {}
    best_barrier_name: str | None = None
    best_barrier_score = -1e18
    for bi, (bname, tp, sl, mhold) in enumerate(BARRIER_PRESETS_V3):
        bm = trades.barriers[bname]
        vt1_all = bm["tick1"]
        vt2_all = bm["tick2"]
        vdel_all = bm["delay_tick1"]
        vout_all = bm["outcome"]
        m = np.isfinite(vt1_all)
        n_q, d_q, s_q, psm_q = _contrib_counts(m)
        if n_q == 0:
            barrier_summaries[bname] = {"n": 0, "active_days": 0, "unique_symbols": 0,
                                        "mean_tick1_bp": None, "pf_tick1": 0.0, "p_vehicle": 1.0}
            continue
        vt1 = vt1_all[m]
        vt2 = vt2_all[m]
        vdel_cons = np.where(np.isfinite(vdel_all[m]), vdel_all[m], -COST_RATE)
        del_fill = float(np.sum(m & np.isfinite(vdel_all)) / max(1, n_q))
        mt1 = float(np.mean(vt1))
        mt2 = float(np.mean(vt2))
        mdel = float(np.mean(vdel_cons))
        pf = _profit_factor(vt1)
        wr = float(np.mean(vt1 > 0.0))
        tp_rate = float(np.mean(vout_all[m] == 1.0))
        sl_rate = float(np.mean(vout_all[m] == -1.0))
        p_b_single, pool_b_bp = _perm_pvalue_barrier_v3(
            mt1, bname, tp, sl, mhold, m, trades, universe, n_perm=n_perm, seed=seed + 20 + bi
        )
        # Exact dependence-free Bonferroni across the 4 barrier presets
        p_b_bonf = min(1.0, len(BARRIER_PRESETS_V3) * p_b_single)
        exc_b_bp = round(mt1 * 10000.0 - pool_b_bp, 2)
        ex_sym_ok, ex_sym_m, ex_day_ok, ex_day_m = _leave_one_out_checks(vt1_all, trades.symbols, trades.dates)
        halves_ok, h1_bp, h2_bp = _both_halves_check(vt1_all, trades.dates, universe.eval_dates)
        pday_sh = _positive_day_share(vt1_all, trades.dates)
        bsum = {
            "barrier": bname,
            "tp_pct": round(tp * 100.0, 2),
            "sl_pct": round(sl * 100.0, 2),
            "max_hold_mins": mhold,
            "n": n_q,
            "active_days": d_q,
            "unique_symbols": s_q,
            "per_sym_month": psm_q,
            "mean_tick1_bp": round(mt1 * 10000.0, 2),
            "mean_tick2_bp": round(mt2 * 10000.0, 2),
            "mean_delay_bp": round(mdel * 10000.0, 2),
            "delay_fill_rate": round(del_fill, 4),
            "delay_retention": round(mdel / mt1 if mt1 > 1e-12 else 0.0, 4),
            "pool_tick1_bp": pool_b_bp,
            "exc_tick1_bp": exc_b_bp,
            "pf_tick1": round(pf, 3),
            "win_rate_tick1": round(wr, 4),
            "tp_hit_rate": round(tp_rate, 4),
            "sl_hit_rate": round(sl_rate, 4),
            "p_raw_single": round(p_b_single, 5),
            "p_vehicle": round(p_b_bonf, 5),
            "excl_top_sym_ok": ex_sym_ok,
            "excl_top_sym_bp": round(ex_sym_m * 10000.0, 2),
            "excl_top_day_ok": ex_day_ok,
            "excl_top_day_bp": round(ex_day_m * 10000.0, 2),
            "positive_day_share": pday_sh,
            "both_halves_ok": halves_ok,
            "half1_bp": h1_bp,
            "half2_bp": h2_bp,
        }
        barrier_summaries[bname] = bsum
        allowed_b = (band in ("any", "scalp")) or (mhold is None) or (band == "intraday")
        if allowed_b and mt1 > 0.0 and mdel > 0.0 and exc_b_bp > 0.0:
            std_b = float(np.std(vt1)) if len(vt1) > 1 else 0.01
            sc = (mt1 / max(1e-4, std_b / math.sqrt(n_q))) * min(2.0, math.sqrt(max(0.1, pf)))
            if sc > best_barrier_score:
                best_barrier_score = sc
                best_barrier_name = bname

    # 3. Option / 0DTE Burst & Convexity Diagnostics
    fin_mfe = np.isfinite(trades.mfe_eod) & np.isfinite(trades.mae_eod)
    n_mfe_q, d_mfe_q, s_mfe_q, _ = _contrib_counts(fin_mfe)
    if n_mfe_q > 0:
        mfe_e = trades.mfe_eod[fin_mfe]
        mae_e = trades.mae_eod[fin_mfe]
        fin_60 = np.isfinite(trades.mfe_60m)
        mfe_60 = trades.mfe_60m[fin_60]
        mfe_30 = trades.mfe_30m[np.isfinite(trades.mfe_30m)]
        obs_eod = {
            0.02: float(np.mean(mfe_e >= 0.02 - FLOAT_TIE_EPS)),
            0.03: float(np.mean(mfe_e >= 0.03 - FLOAT_TIE_EPS)),
            0.05: float(np.mean(mfe_e >= 0.05 - FLOAT_TIE_EPS)),
        }
        p_eod, pool_eod = _perm_pvalue_mfe_burst_v3(obs_eod, fin_mfe, trades, universe, window="eod", n_perm=n_perm, seed=seed + 50)
        obs_60 = {
            0.015: float(np.mean(mfe_60 >= 0.015 - FLOAT_TIE_EPS)) if len(mfe_60) else 0.0,
            0.02: float(np.mean(mfe_60 >= 0.02 - FLOAT_TIE_EPS)) if len(mfe_60) else 0.0,
            0.03: float(np.mean(mfe_60 >= 0.03 - FLOAT_TIE_EPS)) if len(mfe_60) else 0.0,
        }
        p_60, pool_60 = _perm_pvalue_mfe_burst_v3(obs_60, fin_60, trades, universe, window="60m", n_perm=n_perm, seed=seed + 51)
        m50 = float(np.percentile(mfe_e, 50))
        m75 = float(np.percentile(mfe_e, 75))
        m90 = float(np.percentile(mfe_e, 90))
        mae50 = float(np.percentile(np.abs(mae_e), 50))

        def _opt_sim_summary(arr: np.ndarray) -> dict[str, Any]:
            fa = arr[np.isfinite(arr)]
            if len(fa) == 0:
                return {"n": 0, "est_mean_pct": None, "est_median_pct": None, "est_pf": 0.0,
                        "est_win_rate": 0.0, "est_ge_50pct": 0.0, "est_ge_100pct": 0.0}
            return {
                "n": int(len(fa)),
                "est_mean_pct": round(float(np.mean(fa)) * 100.0, 2),
                "est_median_pct": round(float(np.median(fa)) * 100.0, 2),
                "est_pf": round(_profit_factor(fa), 3),
                "est_win_rate": round(float(np.mean(fa > 0.0)), 4),
                "est_ge_50pct": round(float(np.mean(fa >= 0.50)), 4),
                "est_ge_100pct": round(float(np.mean(fa >= 1.00)), 4),
            }

        option_burst = {
            "n_filled": n_mfe_q,
            "active_days": d_mfe_q,
            "unique_symbols": s_mfe_q,
            "eod_mfe_ge_2pct": round(obs_eod[0.02], 4),
            "eod_pool_ge_2pct": pool_eod[0.02],
            "eod_lift_2pct": round(obs_eod[0.02] / max(1e-4, pool_eod[0.02]), 2),
            "eod_p_2pct": p_eod[0.02],
            "eod_mfe_ge_3pct": round(obs_eod[0.03], 4),
            "eod_pool_ge_3pct": pool_eod[0.03],
            "eod_lift_3pct": round(obs_eod[0.03] / max(1e-4, pool_eod[0.03]), 2),
            "eod_p_3pct": p_eod[0.03],
            "eod_p_3pct_adj2": round(min(1.0, 2.0 * p_eod[0.03]), 5),
            "eod_mfe_ge_5pct": round(obs_eod[0.05], 4),
            "eod_pool_ge_5pct": pool_eod[0.05],
            "eod_lift_5pct": round(obs_eod[0.05] / max(1e-4, pool_eod[0.05]), 2),
            "eod_p_5pct": p_eod[0.05],
            "eod_p_5pct_adj2": round(min(1.0, 2.0 * p_eod[0.05]), 5),
            "m60_mfe_ge_2pct": round(obs_60[0.02], 4),
            "m60_lift_2pct": round(obs_60[0.02] / max(1e-4, pool_60[0.02]), 2),
            "m60_p_2pct": p_60[0.02],
            "m60_mfe_ge_3pct": round(obs_60[0.03], 4),
            "m60_lift_3pct": round(obs_60[0.03] / max(1e-4, pool_60[0.03]), 2),
            "m60_p_3pct": p_60[0.03],
            "m30_mfe_p50_bp": round(float(np.percentile(mfe_30, 50)) * 10000.0, 1) if len(mfe_30) else None,
            "mfe_p50_bp": round(m50 * 10000.0, 1),
            "mfe_p75_bp": round(m75 * 10000.0, 1),
            "mfe_p90_bp": round(m90 * 10000.0, 1),
            "mae_p50_bp": round(mae50 * 10000.0, 1),
            "mfe_mae_p50_ratio": round(m50 / max(1e-4, mae50), 2),
            "option_sim": {
                "disclaimer": "model_estimate_from_stock_1m_and_t1_iv_not_option_tape",
                "iv_sources": dict(trades.iv_sources),
                "near_15dte_atm_tp30_sl15": _opt_sim_summary(trades.opt_near_ret),
                "dte0_otm1pct_tp30_sl15": _opt_sim_summary(trades.opt_dte0_barrier_ret),
                "dte0_otm1pct_hold_eod": _opt_sim_summary(trades.opt_dte0_eod_ret),
            },
        }
    else:
        option_burst = {
            "n_filled": 0, "active_days": 0, "unique_symbols": 0,
            "eod_lift_2pct": 0.0, "eod_lift_3pct": 0.0, "eod_lift_5pct": 0.0,
            "eod_p_2pct": 1.0, "eod_p_3pct": 1.0, "eod_p_3pct_adj2": 1.0,
            "eod_p_5pct": 1.0, "eod_p_5pct_adj2": 1.0, "mfe_mae_p50_ratio": 0.0,
            "option_sim": {"disclaimer": "model_estimate_from_stock_1m_and_t1_iv_not_option_tape"},
        }

    # 4. Pick primary stock vehicle with Bonferroni-2 control over (horizon vs barrier) choice
    best_bar_obj = barrier_summaries[best_barrier_name] if best_barrier_name else None
    primary_stock: dict[str, Any] | None = None
    primary_stock_kind = "none"
    primary_stock_key = ""
    if best_horizon_summary and best_bar_obj:
        h_rank = (1.0 if best_horizon_summary["p_vehicle"] <= 0.005 else 0.0,
                  best_horizon_summary["pf_tick1"], best_horizon_summary["mean_tick1_bp"])
        b_rank = (1.0 if best_bar_obj["p_vehicle"] <= 0.005 else 0.0,
                  best_bar_obj["pf_tick1"], best_bar_obj["mean_tick1_bp"])
        if b_rank > h_rank:
            primary_stock, primary_stock_kind, primary_stock_key = best_bar_obj, "barrier", best_barrier_name or ""
        else:
            primary_stock, primary_stock_kind, primary_stock_key = best_horizon_summary, "horizon", best_horizon_summary["horizon"]
    elif best_horizon_summary:
        primary_stock, primary_stock_kind, primary_stock_key = best_horizon_summary, "horizon", best_horizon_summary["horizon"]
    elif best_bar_obj:
        primary_stock, primary_stock_kind, primary_stock_key = best_bar_obj, "barrier", best_barrier_name or ""

    p_stock_qual = round(min(1.0, 2.0 * primary_stock["p_vehicle"]), 5) if primary_stock is not None else 1.0

    # 5. Evaluate ALL 3 Qualification Tracks using contributing-trade counts
    tracks: dict[str, dict[str, Any]] = {}
    param_cache: dict[tuple[str, str, int], tuple[float, int, int]] = {}

    def _get_param_surv(kind: str, key: str, base_n: int) -> tuple[float, int, int]:
        ck = (kind, key, base_n)
        if ck not in param_cache:
            param_cache[ck] = _param_survival_v3(
                spec, universe, objective_kind=kind, objective_key=key,
                base_trades=base_n, delay_mins=delay_mins,
            )
        return param_cache[ck]

    # --- Track 1: watch_high_freq ---
    w_fails: list[str] = []
    if trades.unfillable_rate > MAX_UNFILLABLE_RATE:
        w_fails.append(f"unfillable>{MAX_UNFILLABLE_RATE:.0%}")
    if primary_stock is None:
        w_fails.append("no_positive_tick1_stock_edge")
    else:
        if primary_stock["n"] < min_watch_trades:
            w_fails.append(f"qual_trades<{min_watch_trades} ({primary_stock['n']})")
        if primary_stock["active_days"] < min_watch_days:
            w_fails.append(f"qual_days<{min_watch_days} ({primary_stock['active_days']})")
        if primary_stock["unique_symbols"] < min_watch_syms:
            w_fails.append(f"qual_syms<{min_watch_syms} ({primary_stock['unique_symbols']})")
        if primary_stock["per_sym_month"] < min_watch_per_stock_month:
            w_fails.append(f"per_sym_month<{min_watch_per_stock_month} ({primary_stock['per_sym_month']})")
        if primary_stock["mean_tick1_bp"] < 5.0:
            w_fails.append(f"mean_tick1<5bp ({primary_stock['mean_tick1_bp']})")
        if primary_stock["mean_delay_bp"] <= 0.0 or primary_stock["delay_retention"] < 0.50:
            w_fails.append(f"delay_ret<50% ({primary_stock['delay_retention']:.1%})")
        if primary_stock["delay_fill_rate"] < MIN_DELAY_FILL_RATE:
            w_fails.append(f"delay_fill<{MIN_DELAY_FILL_RATE:.0%}")
        if primary_stock["exc_tick1_bp"] <= 0.0:
            w_fails.append(f"exc_tick1<=0 ({primary_stock['exc_tick1_bp']})")
        if primary_stock["pf_tick1"] < 1.15:
            w_fails.append(f"pf<1.15 ({primary_stock['pf_tick1']})")
        if p_stock_qual > 0.01:
            w_fails.append(f"p_qual>0.01 ({p_stock_qual})")
        if not primary_stock["both_halves_ok"]:
            w_fails.append(f"half_split_fail ({primary_stock['half1_bp']}/{primary_stock['half2_bp']}bp)")
        if not primary_stock["excl_top_sym_ok"]:
            w_fails.append(f"excl_top_sym<=0 ({primary_stock['excl_top_sym_bp']}bp)")
        if not primary_stock["excl_top_day_ok"]:
            w_fails.append(f"excl_top_day<=0 ({primary_stock['excl_top_day_bp']}bp)")
    w_psurv, w_sn, w_st = (0.0, 0, 0)
    if not w_fails and primary_stock is not None:
        w_psurv, w_sn, w_st = _get_param_surv(primary_stock_kind, primary_stock_key, primary_stock["n"])
        if w_psurv < 0.70:
            w_fails.append(f"param_survival<70% ({w_psurv:.1%})")
    w_pass = len(w_fails) == 0
    w_strength = 0.0
    if w_pass and primary_stock is not None:
        w_strength = round(min(100.0,
            25.0 * min(1.0, (primary_stock["pf_tick1"] - 1.0) / 0.8)
            + 25.0 * min(1.0, primary_stock["mean_tick1_bp"] / 40.0)
            + 20.0 * min(1.0, primary_stock["exc_tick1_bp"] / 25.0)
            + 15.0 * min(1.0, primary_stock["delay_retention"])
            + 15.0 * w_psurv
        ), 2)
    tracks["watch_high_freq"] = {
        "passed": w_pass,
        "strength_score": w_strength,
        "vehicle": f"{primary_stock_kind}:{primary_stock_key}" if primary_stock else None,
        "p_qual": p_stock_qual,
        "param_survival": round(w_psurv, 4),
        "param_neighbors": f"{w_sn}/{w_st}" if w_st else None,
        "fail_reasons": w_fails,
    }

    # --- Track 2: intraday_stock (Frequency-Agnostic Quality Gate: low-freq events allowed!) ---
    i_fails: list[str] = []
    if trades.unfillable_rate > MAX_UNFILLABLE_RATE:
        i_fails.append(f"unfillable>{MAX_UNFILLABLE_RATE:.0%}")
    if primary_stock is None:
        i_fails.append("no_positive_tick1_stock_edge")
    else:
        if primary_stock["n"] < min_sanity_trades:
            i_fails.append(f"sanity_trades<{min_sanity_trades} ({primary_stock['n']})")
        if primary_stock["active_days"] < min_sanity_days:
            i_fails.append(f"sanity_days<{min_sanity_days} ({primary_stock['active_days']})")
        if primary_stock["mean_tick1_bp"] < 20.0:
            i_fails.append(f"mean_tick1<20bp ({primary_stock['mean_tick1_bp']})")
        if primary_stock["mean_delay_bp"] <= 0.0 or primary_stock["delay_retention"] < 0.55:
            i_fails.append(f"delay_ret<55% ({primary_stock['delay_retention']:.1%})")
        if primary_stock["delay_fill_rate"] < MIN_DELAY_FILL_RATE:
            i_fails.append(f"delay_fill<{MIN_DELAY_FILL_RATE:.0%}")
        if primary_stock["exc_tick1_bp"] <= 0.0:
            i_fails.append(f"exc_tick1<=0 ({primary_stock['exc_tick1_bp']})")
        if primary_stock["pf_tick1"] < 1.35:
            i_fails.append(f"pf<1.35 ({primary_stock['pf_tick1']})")
        if p_stock_qual > 0.01:
            i_fails.append(f"p_qual>0.01 ({p_stock_qual})")
        if not primary_stock["excl_top_sym_ok"]:
            i_fails.append(f"excl_top_sym<=0 ({primary_stock['excl_top_sym_bp']}bp)")
        if primary_stock["positive_day_share"] < 0.45:
            i_fails.append(f"pos_day_share<45% ({primary_stock['positive_day_share']:.1%})")
    i_psurv, i_sn, i_st = (0.0, 0, 0)
    if not i_fails and primary_stock is not None:
        i_psurv, i_sn, i_st = _get_param_surv(primary_stock_kind, primary_stock_key, primary_stock["n"])
        if i_psurv < 0.75:
            i_fails.append(f"param_survival<75% ({i_psurv:.1%})")
    i_pass = len(i_fails) == 0
    i_strength = 0.0
    if i_pass and primary_stock is not None:
        i_strength = round(min(100.0,
            30.0 * min(1.0, (primary_stock["pf_tick1"] - 1.0) / 1.5)
            + 25.0 * min(1.0, primary_stock["mean_tick1_bp"] / 100.0)
            + 20.0 * min(1.0, primary_stock["exc_tick1_bp"] / 60.0)
            + 10.0 * min(1.0, primary_stock["delay_retention"])
            + 15.0 * i_psurv
        ), 2)
    tracks["intraday_stock"] = {
        "passed": i_pass,
        "strength_score": i_strength,
        "vehicle": f"{primary_stock_kind}:{primary_stock_key}" if primary_stock else None,
        "p_qual": p_stock_qual,
        "param_survival": round(i_psurv, 4),
        "param_neighbors": f"{i_sn}/{i_st}" if i_st else None,
        "fail_reasons": i_fails,
    }

    # --- Track 3: sparse_burst (Frequency-Agnostic Convexity + Full-Coverage Directional Gate) ---
    s_fails: list[str] = []
    if n_mfe_q < min_sanity_trades:
        s_fails.append(f"sanity_trades<{min_sanity_trades} ({n_mfe_q})")
    if d_mfe_q < min_sanity_days:
        s_fails.append(f"sanity_days<{min_sanity_days} ({d_mfe_q})")
    if trades.unfillable_rate > MAX_UNFILLABLE_RATE:
        s_fails.append(f"unfillable>{MAX_UNFILLABLE_RATE:.0%}")

    hit3 = (option_burst.get("eod_lift_3pct", 0.0) >= 1.80 and option_burst.get("eod_p_3pct_adj2", 1.0) <= 0.02)
    hit5 = (option_burst.get("eod_lift_5pct", 0.0) >= 2.20 and option_burst.get("eod_p_5pct_adj2", 1.0) <= 0.02)
    burst_key = "eod_5pct" if hit5 else "eod_3pct"
    if not (hit3 or hit5):
        s_fails.append(
            f"burst_lift_or_p_fail (3%={option_burst.get('eod_lift_3pct')}x/p2={option_burst.get('eod_p_3pct_adj2')}, "
            f"5%={option_burst.get('eod_lift_5pct')}x/p2={option_burst.get('eod_p_5pct_adj2')})"
        )
    if option_burst.get("mfe_mae_p50_ratio", 0.0) < 1.25:
        s_fails.append(f"mfe_mae_ratio<1.25 ({option_burst.get('mfe_mae_p50_ratio')})")

    # Directional gate ONLY considers intraday vehicles covering >=85% of triggered fills AND >=85% delayed fill!
    min_cov_n = max(min_sanity_trades, int(math.ceil(0.85 * max(1, n_mfe_q))))
    full_cov_intra: list[tuple[float, float, str]] = []
    for bname, b in barrier_summaries.items():
        if (
            b.get("mean_tick1_bp") is not None
            and b.get("n", 0) >= min_cov_n
            and b.get("delay_fill_rate", 0.0) >= MIN_DELAY_FILL_RATE
        ):
            full_cov_intra.append((float(b["mean_tick1_bp"]), float(b["mean_delay_bp"]), bname))
    close_row = h_curve[HORIZONS_V3.index("close")]
    if close_row.get("mean_tick1_bp") is not None and close_row.get("n", 0) >= min_cov_n:
        c_idx = HORIZONS_V3.index("close")
        c_m = np.isfinite(trades.abs_net_tick1[:, c_idx])
        c_del_fill = float(np.sum(c_m & np.isfinite(trades.abs_net_delay_tick1[:, c_idx])) / max(1, int(np.sum(c_m))))
        if c_del_fill >= MIN_DELAY_FILL_RATE:
            full_cov_intra.append((float(close_row["mean_tick1_bp"]), float(close_row["mean_delay_bp"]), "close"))

    if not full_cov_intra:
        best_intra_t1, best_intra_del, best_intra_src = -999.0, -999.0, "none"
        s_fails.append("no_full_coverage_intraday_directional_vehicle")
    else:
        best_intra_t1, best_intra_del, best_intra_src = max(full_cov_intra, key=lambda kv: kv[0])
        if best_intra_t1 < 0.0:
            s_fails.append(f"best_fullcov_intraday_tick1<0 ({best_intra_t1}bp via {best_intra_src})")
        if best_intra_del < -5.0:
            s_fails.append(f"best_fullcov_intraday_delay<-5bp ({best_intra_del}bp via {best_intra_src})")

    s_psurv, s_sn, s_st = (0.0, 0, 0)
    if not s_fails:
        s_psurv, s_sn, s_st = _get_param_surv("burst", burst_key, n_mfe_q)
        if s_psurv < 0.70:
            s_fails.append(f"param_survival<70% ({s_psurv:.1%})")
    s_pass = len(s_fails) == 0
    s_strength = 0.0
    if s_pass:
        lift_sc = max(option_burst.get("eod_lift_3pct", 0.0) / 3.0, option_burst.get("eod_lift_5pct", 0.0) / 4.0)
        s_strength = round(min(100.0,
            35.0 * min(1.0, lift_sc)
            + 25.0 * min(1.0, (option_burst.get("mfe_mae_p50_ratio", 0.0) - 1.0) / 1.2)
            + 25.0 * min(1.0, max(0.0, best_intra_t1) / 60.0)
            + 15.0 * s_psurv
        ), 2)
    tracks["sparse_burst"] = {
        "passed": s_pass,
        "strength_score": s_strength,
        "vehicle": f"burst:{burst_key}",
        "directional_vehicle": best_intra_src,
        "best_intraday_stock_tick1_bp": round(best_intra_t1, 2) if full_cov_intra else None,
        "param_survival": round(s_psurv, 4),
        "param_neighbors": f"{s_sn}/{s_st}" if s_st else None,
        "fail_reasons": s_fails,
    }

    passed_tracks = [t for t, td in tracks.items() if td["passed"]]
    best_track = max(tracks.keys(), key=lambda t: (tracks[t]["passed"], tracks[t]["strength_score"]))
    best_strength = tracks[best_track]["strength_score"]
    if not passed_tracks:
        grade = 0
    elif best_strength >= 82.0:
        grade = 5
    elif best_strength >= 70.0:
        grade = 4
    elif best_strength >= 58.0:
        grade = 3
    elif best_strength >= 45.0:
        grade = 2
    else:
        grade = 1

    unique_syms = len(set(trades.symbols))
    per_sym_mo_all = round(
        (trades.filled_count / max(1, unique_syms)) / (n_eval_days / 21.0), 2
    ) if unique_syms > 0 else 0.0
    freq_tier = classify_frequency_tier(trades.filled_count, active_days, unique_syms, per_sym_mo_all)
    direction = "long" if (spec.long_expr and not spec.short_expr) else (
        "short" if (spec.short_expr and not spec.long_expr) else "both"
    )
    out = {
        "schema_version": "verify_v3",
        "signal_id": spec.signal_id,
        "name": spec.name,
        "direction": direction,
        "horizon_band": band,
        "family": str(spec.metadata.get("family", "unknown")),
        "sources": list(spec.sources),
        "expr_hash": spec.expr_hash(),
        "spec": spec.to_dict(),
        "split": universe.split,
        "uses_options_pool": trades.uses_options_pool,
        "delay_mins_used": delay_mins,
        "cost_model": {"explicit_rt_bp": COST_BP, "primary_tick_slippage": 1, "stress_tick_slippage": 2},
        "frequency": {
            "frequency_tier": freq_tier,
            "n_triggers": trades.total_triggers,
            "n_trades": trades.filled_count,
            "active_days": active_days,
            "active_day_pct": round(active_days / n_eval_days, 4),
            "unique_symbols": unique_syms,
            "unfillable_rate": round(trades.unfillable_rate, 4),
            "avg_trades_per_day": round(trades.filled_count / n_eval_days, 2),
            "avg_trades_per_week": round(trades.filled_count / n_eval_days * 5.0, 1),
            "avg_per_active_stock_per_month": per_sym_mo_all,
            "median_1tick_bp": round(float(np.median(trades.tick_rate_0m)) * 10000.0, 2) if trades.filled_count else None,
        },
        "passed": bool(passed_tracks),
        "passed_tracks": passed_tracks,
        "best_track": best_track if passed_tracks else None,
        "grade": grade,
        "strength_score": best_strength,
        "grade_reference": {
            "quality_grade": grade,
            "quality_score": best_strength,
            "frequency_tier": freq_tier,
            "frequency_policy": "reference_dimension_only_never_a_gate",
        },
        "tracks": tracks,
        "stock": {
            "primary_kind": primary_stock_kind,
            "primary_key": primary_stock_key,
            "primary": primary_stock,
            "p_stock_qual": p_stock_qual,
            "best_horizon": best_horizon_summary,
            "best_barrier": best_bar_obj,
            "barriers": barrier_summaries,
            "horizon_curve": h_curve,
        },
        "option_burst": option_burst,
        "trigger_sdd_keys": [[s, d, int(dr)] for s, d, dr in sorted(trades.trigger_sdd_keys)],
        "trigger_sd_keys": [[s, d] for s, d in sorted(trades.trigger_sd_keys)],
    }

    if ledger_path is not None:
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "signal_id": spec.signal_id,
            "expr_hash": spec.expr_hash(),
            "horizon_band": band,
            "family": out["family"],
            "split": universe.split,
            "n_trades": trades.filled_count,
            "active_days": active_days,
            "passed": out["passed"],
            "passed_tracks": passed_tracks,
            "grade": grade,
            "strength_score": best_strength,
        }
        with ledger_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    return out


# ---------------------------------------------------------------------------
# Strict Signed-Key, Protected-Baseline-First Clone Deduplication
# ---------------------------------------------------------------------------

def _jaccard(a: set[Any], b: set[Any]) -> float:
    if not a and not b:
        return 0.0
    u = len(a | b)
    return len(a & b) / u if u > 0 else 0.0


def _signed_keys(cand: Mapping[str, Any]) -> set[tuple[str, str, int]]:
    sdd = cand.get("trigger_sdd_keys")
    if sdd is not None:
        return {(str(x[0]), str(x[1]), int(x[2])) for x in sdd}
    d_str = cand.get("direction", "long")
    d_val = -1 if d_str == "short" else 1
    return {(str(x[0]), str(x[1]), d_val) for x in cand.get("trigger_sd_keys", [])}


def deduplicate_signals_v3(
    candidates: Sequence[Mapping[str, Any]],
    *,
    hard_same_dir_jaccard: float = 0.45,
    same_family_jaccard: float = 0.30,
    protected_ids: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Keep ONLY the single strongest signal among similar clones.

    - Uses signed `(symbol, date, direction)` trigger keys so opposite realized directions
      on `both` signals NEVER merge.
    - Resolves `protected_ids` FIRST so a passing clone of a protected baseline is ALWAYS
      caught and dropped even if the protected baseline targets a different v3 track.
    """
    prot = protected_ids or set()
    all_cands = [dict(c) for c in candidates]
    protected_first = sorted(
        [c for c in all_cands if c["signal_id"] in prot],
        key=lambda c: (float(c.get("strength_score", 0.0)), int(c.get("grade", 0))),
        reverse=True,
    )
    others = sorted(
        [c for c in all_cands if c["signal_id"] not in prot],
        key=lambda c: (
            1 if c.get("passed") else 0,
            float(c.get("strength_score", 0.0)),
            int(c.get("grade", 0)),
        ),
        reverse=True,
    )

    kept: list[dict[str, Any]] = list(protected_first)
    dropped: list[dict[str, Any]] = []

    for cand in others:
        c_fam = cand.get("family")
        c_trk = cand.get("best_track")
        c_veh = (cand.get("tracks", {}).get(c_trk, {}) or {}).get("vehicle") if c_trk else None
        c_sdd = _signed_keys(cand)
        clone_reason: dict[str, Any] | None = None

        for k in kept:
            k_sdd = _signed_keys(k)
            jac = _jaccard(c_sdd, k_sdd)
            k_trk = k.get("best_track")
            k_veh = (k.get("tracks", {}).get(k_trk, {}) or {}).get("vehicle") if k_trk else None

            if jac >= hard_same_dir_jaccard:
                clone_reason = {"clone_of": k["signal_id"], "jaccard": round(jac, 4), "reason": "high_signed_overlap"}
                break
            if k.get("family") == c_fam and k_trk == c_trk and jac >= same_family_jaccard:
                clone_reason = {"clone_of": k["signal_id"], "jaccard": round(jac, 4), "reason": "same_family_track_overlap"}
                break
            if k.get("family") == c_fam and k_veh == c_veh and jac >= 0.25:
                clone_reason = {"clone_of": k["signal_id"], "jaccard": round(jac, 4), "reason": "same_family_vehicle_overlap"}
                break

        if clone_reason is not None:
            dropped.append({
                "signal_id": cand["signal_id"],
                "family": c_fam,
                "best_track": c_trk,
                "strength_score": cand.get("strength_score"),
                **clone_reason,
            })
        else:
            kept.append(cand)

    return kept, dropped
