"""Signal Lab v3 Short-Term, Minute-Level & Sparse-Event Dual-Payoff Verifier.

Designed specifically for short-term stock AND option/0DTE trading on HKEX optionable stocks:
- Multi-timescale horizons starting at 3m: 3m, 5m, 10m, 15m, 30m, 45m, 60m, 90m, 120m, 180m,
  close, 1d, 2d, 3d, 5d, 7d, 10d.
- Realistic HKEX friction: 12bp explicit round-trip fees + official dated HKEX equity tick table
  (+1 tick default slippage, +2 tick stress test) + causal +1m/+2m delay execution.
- Dual payoff reporting on EVERY signal:
  1. Stock Track: best single horizon (no forced 2-horizon clock lock) + 4 causal triple-barrier
     exits (gap-through stop priced at actual bar open, float64 precision) + excess vs same-slot
     source-matched pool + without-replacement permutation p-values.
  2. Option / 0DTE Burst Track: exact float64 post-entry MFE/MAE burst rates (>=1.5/2/3/5%) and
     without-replacement Lift & permutation p-values vs same-slot pool, PLUS transparent
     Black-Scholes approximate option return estimates from real 1m stock path + T-1 IV
     (explicitly tagged as model estimate, never fabricated option tape).
- Three anti-overfit qualification tracks matching real payoff structures:
  - `watch_high_freq`: frequent single-stock intraday/minute watch signals
  - `intraday_stock`: strong short-term stock & triple-barrier signals
  - `sparse_burst`: low-frequency / expiry / fat-tail convexity snipers (NO active_days>=8,
    NO 10-block CSCV>=65%, NO excl_top_day veto, NO Sidak*122 small-sample kill)
- Strict clone deduplication (`deduplicate_signals_v3`) keeping ONLY the strongest signal among
  similar premises/overlapping triggers while preserving protected v2 baselines.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from .intraday_features import _hk_session_slot
from .signal_spec import SignalSpec, evaluate_signal_vectorized, validate_signal_spec
from .sources import (
    DEFAULT_MAX_HORIZON_DAYS,
    DEV_END,
    SEALED_TEST_START,
    DayPanel,
    guard_label_horizon,
)
from .splits import MONTH_REGIME_LABELS
from .verify import (
    COST_BP,
    COST_RATE,
    FLOAT_TIE_EPS,
    HK_SESSION_MAX_SLOT,
    MAX_UNFILLABLE_RATE,
    MIN_DELAY_FILL_RATE,
    PARAM_PERTURB_PCT,
    _draw_distinct_indices,
    _group_trades_by_slot,
    _leave_one_out_checks,
    _profit_factor,
    compute_regime_breakdown,
)

# ---------------------------------------------------------------------------
# HKEX Official Dated Equity Tick Table (matches HKEX spread reductions)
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
# Multi-Timescale Horizons, Bands & Triple-Barrier Presets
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

# Standard causal triple-barrier exit presets: (name, tp, sl, max_hold_mins_or_None_for_EOD)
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
# Closed-Form Black-Scholes Option Payoff Estimator (Stdlib math.erf only)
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
    """Black-Scholes European option price (pure stdlib, intrinsic at expiry)."""
    if spot <= 0.0 or strike <= 0.0:
        return 0.0
    intrinsic = max(0.0, spot - strike) if is_call else max(0.0, strike - spot)
    if tau_years <= 1e-7 or sigma <= 1e-6:
        return intrinsic
    sqt = math.sqrt(tau_years)
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * tau_years) / (sigma * sqt)
    d2 = d1 - sigma * sqt
    disc = math.exp(-rate * tau_years)
    if is_call:
        return max(intrinsic, spot * _norm_cdf(d1) - strike * disc * _norm_cdf(d2))
    return max(intrinsic, strike * disc * _norm_cdf(-d2) - spot * _norm_cdf(-d1))


def _resolve_t1_iv(scalar_features: Mapping[str, float]) -> tuple[float, str]:
    """Resolve strictly causal T-1 annualized IV from opend_vol or daily ATR fallback."""
    iv30 = scalar_features.get("vol_iv30")
    if iv30 is not None and math.isfinite(iv30) and 5.0 <= iv30 <= 300.0:
        return float(iv30) / 100.0, "opend_iv30"
    hv20 = scalar_features.get("vol_hv20")
    if hv20 is not None and math.isfinite(hv20) and 5.0 <= hv20 <= 300.0:
        return float(hv20) / 100.0, "opend_hv20"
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
    is_call: bool,
    sigma: float,
    dte_days: float,
    otm_pct: float,
    spread_rt: float,
) -> float:
    """Estimate single-trade option buyer net return using real 1m stock path + T-1 IV."""
    if s0 <= 0.0 or s1 <= 0.0 or not (math.isfinite(s0) and math.isfinite(s1)):
        return math.nan
    k = s0 * (1.0 + otm_pct) if is_call else s0 * (1.0 - otm_pct)
    if dte_days <= 0.0:
        # 0DTE intraday remaining trading fraction (floored at 0.35 trading day so BS stays stable)
        rem_mins = max(30.0, float(330 - entry_slot))
        t0 = max(0.35 / 252.0, rem_mins / (330.0 * 252.0))
    else:
        t0 = dte_days / 252.0
    dt = max(0.0, float(elapsed_mins)) / (330.0 * 252.0)
    t1 = max(1e-6, t0 - dt)

    p0 = bs_option_price(s0, k, t0, sigma, is_call)
    if p0 <= 1e-6 * s0:
        return math.nan
    p1 = bs_option_price(s1, k, t1, sigma, is_call)
    half_sp = 0.5 * spread_rt
    entry_px = p0 * (1.0 + half_sp)
    exit_px = max(0.0, p1 * (1.0 - half_sp))
    return max(-1.0, exit_px / entry_px - 1.0)


# ---------------------------------------------------------------------------
# Causal Triple-Barrier Pricing (Exact float64 + Gap-Through Stop)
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

    Returns `(gross_ret, exit_price, elapsed_mins, outcome)` where outcome is:
    `+1` = TP hit, `-1` = SL hit (with gap-through open pricing), `0` = timeout/EOD.
    """
    ep = float(opens[j0])
    if ep <= 0.0 or not math.isfinite(ep):
        return math.nan, math.nan, 0, 0

    entry_slot = int(slots[j0])
    if max_hold_mins is not None:
        cutoff_slot = min(HK_SESSION_MAX_SLOT, entry_slot + max_hold_mins - 1)
        end_idx = j0
        n = len(closes)
        while end_idx + 1 < n and int(slots[end_idx + 1]) <= cutoff_slot:
            end_idx += 1
    else:
        end_idx = len(closes) - 1

    op_a = opens[j0:end_idx + 1].astype(np.float64)
    hi_a = highs[j0:end_idx + 1].astype(np.float64)
    lo_a = lows[j0:end_idx + 1].astype(np.float64)
    if direction > 0:
        op_ret = op_a / ep - 1.0
        fav = hi_a / ep - 1.0
        adv = lo_a / ep - 1.0
        eod_px = float(closes[end_idx])
        eod_r = eod_px / ep - 1.0
    else:
        op_ret = 1.0 - op_a / ep
        fav = 1.0 - lo_a / ep
        adv = 1.0 - hi_a / ep
        eod_px = float(closes[end_idx])
        eod_r = 1.0 - eod_px / ep

    h_tp = np.flatnonzero(fav >= tp)
    h_sl = np.flatnonzero(adv <= -sl)
    t_tp = int(h_tp[0]) if len(h_tp) else 999999
    t_sl = int(h_sl[0]) if len(h_sl) else 999999

    if t_tp < t_sl:
        exit_bar = j0 + t_tp
        elapsed = max(1, int(slots[exit_bar]) - entry_slot + 1)
        exit_px = ep * (1.0 + tp) if direction > 0 else ep * (1.0 - tp)
        return float(tp), float(exit_px), elapsed, 1
    if t_sl <= t_tp and t_sl < 999999:
        exit_bar = j0 + t_sl
        elapsed = max(1, int(slots[exit_bar]) - entry_slot + 1)
        sl_gross = min(-sl, float(op_ret[t_sl]))
        exit_px = ep * (1.0 + sl_gross) if direction > 0 else ep * (1.0 - sl_gross)
        return float(sl_gross), float(exit_px), elapsed, -1

    elapsed = max(1, int(slots[end_idx]) - entry_slot + 1)
    return float(eod_r), float(eod_px), elapsed, 0


# ---------------------------------------------------------------------------
# Precomputed VerifyUniverseV3 (Exact Tick Costs + Multi-Window MFE Pools)
# ---------------------------------------------------------------------------

@dataclass
class PreparedPanelV3:
    panel: DayPanel
    fillable_0m: np.ndarray        # bool (N,)
    fillable_1m: np.ndarray        # bool (N,)
    fillable_2m: np.ndarray        # bool (N,)
    tick_rate_0m: np.ndarray       # float64 (N,) 1-tick/entry_price at j0
    tick_rate_1m: np.ndarray       # float64 (N,) 1-tick/entry_price at j1
    tick_rate_2m: np.ndarray       # float64 (N,) 1-tick/entry_price at j2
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
    slot_to_idx: dict[int, int]


class VerifyUniverseV3:
    """Memory-bounded precomputed universe for Verify v3 with exact HKEX tick costs & MFE pools."""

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

        # Slot pools: key = (date, minute_slot)
        pool_0m_acc: dict[tuple[str, int], list[np.ndarray]] = {}
        pool_tr_acc: dict[tuple[str, int], list[float]] = {}
        pool_mfe_l_acc: dict[tuple[str, int], list[float]] = {}
        pool_mfe_s_acc: dict[tuple[str, int], list[float]] = {}
        pool_mfe60_l_acc: dict[tuple[str, int], list[float]] = {}
        pool_mfe60_s_acc: dict[tuple[str, int], list[float]] = {}
        pool_ref_acc: dict[tuple[str, int], list[tuple[int, int]]] = {}

        opt_0m_acc: dict[tuple[str, int], list[np.ndarray]] = {}
        opt_tr_acc: dict[tuple[str, int], list[float]] = {}
        opt_mfe_l_acc: dict[tuple[str, int], list[float]] = {}
        opt_mfe_s_acc: dict[tuple[str, int], list[float]] = {}
        opt_mfe60_l_acc: dict[tuple[str, int], list[float]] = {}
        opt_mfe60_s_acc: dict[tuple[str, int], list[float]] = {}
        opt_ref_acc: dict[tuple[str, int], list[tuple[int, int]]] = {}

        for p_idx, p in enumerate(panels):
            for _, fdate in p.future_dates.items():
                guard_label_horizon(
                    p.date, fdate, max_horizon_days=max_horizon_days,
                    split=split, allow_sealed=allow_sealed,
                )
            if split == "dev" and (p.date > DEV_END or p.date >= SEALED_TEST_START):
                guard_label_horizon(p.date, p.date, split=split, allow_sealed=allow_sealed)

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
                row0 = prep.gross_ret_0m[i]
                tr0 = float(prep.tick_rate_0m[i])
                ml = float(prep.mfe_long_eod[i])
                ms = float(prep.mfe_short_eod[i])
                ml60 = float(prep.mfe_long_60m[i])
                ms60 = float(prep.mfe_short_60m[i])

                pool_0m_acc.setdefault(key, []).append(row0)
                pool_tr_acc.setdefault(key, []).append(tr0)
                pool_mfe_l_acc.setdefault(key, []).append(ml)
                pool_mfe_s_acc.setdefault(key, []).append(ms)
                pool_mfe60_l_acc.setdefault(key, []).append(ml60)
                pool_mfe60_s_acc.setdefault(key, []).append(ms60)
                pool_ref_acc.setdefault(key, []).append((p_idx, i))
                if has_opt:
                    opt_0m_acc.setdefault(key, []).append(row0)
                    opt_tr_acc.setdefault(key, []).append(tr0)
                    opt_mfe_l_acc.setdefault(key, []).append(ml)
                    opt_mfe_s_acc.setdefault(key, []).append(ms)
                    opt_mfe60_l_acc.setdefault(key, []).append(ml60)
                    opt_mfe60_s_acc.setdefault(key, []).append(ms60)
                    opt_ref_acc.setdefault(key, []).append((p_idx, i))

        def _pack_mats(acc: dict[tuple[str, int], list[np.ndarray]]) -> tuple[dict[tuple[str, int], np.ndarray], dict[tuple[str, int], np.ndarray]]:
            mats: dict[tuple[str, int], np.ndarray] = {}
            means: dict[tuple[str, int], np.ndarray] = {}
            for k, rows in acc.items():
                mat = np.vstack(rows).astype(np.float32)
                mats[k] = mat
                with np.errstate(invalid="ignore"):
                    means[k] = np.nanmean(mat.astype(np.float64), axis=0).astype(np.float32)
            return mats, means

        self.pool_0m_matrix, self.pool_0m_mean = _pack_mats(pool_0m_acc)
        self.pool_tick_rate = {k: np.array(v, dtype=np.float64) for k, v in pool_tr_acc.items()}
        self.pool_mfe_long_eod = {k: np.array(v, dtype=np.float64) for k, v in pool_mfe_l_acc.items()}
        self.pool_mfe_short_eod = {k: np.array(v, dtype=np.float64) for k, v in pool_mfe_s_acc.items()}
        self.pool_mfe_long_60m = {k: np.array(v, dtype=np.float64) for k, v in pool_mfe60_l_acc.items()}
        self.pool_mfe_short_60m = {k: np.array(v, dtype=np.float64) for k, v in pool_mfe60_s_acc.items()}
        self.pool_refs = pool_ref_acc

        self.opt_pool_0m_matrix, self.opt_pool_0m_mean = _pack_mats(opt_0m_acc)
        self.opt_pool_tick_rate = {k: np.array(v, dtype=np.float64) for k, v in opt_tr_acc.items()}
        self.opt_pool_mfe_long_eod = {k: np.array(v, dtype=np.float64) for k, v in opt_mfe_l_acc.items()}
        self.opt_pool_mfe_short_eod = {k: np.array(v, dtype=np.float64) for k, v in opt_mfe_s_acc.items()}
        self.opt_pool_mfe_long_60m = {k: np.array(v, dtype=np.float64) for k, v in opt_mfe60_l_acc.items()}
        self.opt_pool_mfe_short_60m = {k: np.array(v, dtype=np.float64) for k, v in opt_mfe60_s_acc.items()}
        self.opt_pool_refs = opt_ref_acc

        # Lazy on-demand cache for same-slot pool triple-barrier net_tick1 vectors:
        # key = (uses_options, barrier_name, date, slot, direction) -> float64 (K,)
        self._barrier_pool_cache: dict[tuple[bool, str, str, int, int], np.ndarray] = {}

    def get_pool_views(self, uses_options: bool) -> dict[str, Any]:
        """Strictly return option-eligible pool when uses_options=True (never falls back)."""
        if uses_options:
            return {
                "mat": self.opt_pool_0m_matrix,
                "mean": self.opt_pool_0m_mean,
                "tick": self.opt_pool_tick_rate,
                "mfe_l_eod": self.opt_pool_mfe_long_eod,
                "mfe_s_eod": self.opt_pool_mfe_short_eod,
                "mfe_l_60m": self.opt_pool_mfe_long_60m,
                "mfe_s_60m": self.opt_pool_mfe_short_60m,
                "refs": self.opt_pool_refs,
            }
        return {
            "mat": self.pool_0m_matrix,
            "mean": self.pool_0m_mean,
            "tick": self.pool_tick_rate,
            "mfe_l_eod": self.pool_mfe_long_eod,
            "mfe_s_eod": self.pool_mfe_short_eod,
            "mfe_l_60m": self.pool_mfe_long_60m,
            "mfe_s_60m": self.pool_mfe_short_60m,
            "refs": self.pool_refs,
        }

    def get_slot_barrier_net_tick1(
        self,
        uses_options: bool,
        barrier_name: str,
        tp: float,
        sl: float,
        max_hold_mins: int | None,
        date_str: str,
        slot: int,
        direction: int,
        n_ticks: float = 1.0,
    ) -> np.ndarray:
        """Lazily compute exact same-slot pool triple-barrier net returns (after 12bp + n_ticks)."""
        ckey = (uses_options, barrier_name, date_str, slot, direction)
        if n_ticks == 1.0 and ckey in self._barrier_pool_cache:
            return self._barrier_pool_cache[ckey]
        refs = (self.opt_pool_refs if uses_options else self.pool_refs).get((date_str, slot), ())
        vals = np.full(len(refs), np.nan, dtype=np.float64)
        for k_i, (p_idx, bar_i) in enumerate(refs):
            prep = self.prepared[p_idx]
            p = prep.panel
            j0 = prep.slot_to_idx.get(slot + 1)
            if j0 is None:
                continue
            gross, _, _, _ = _price_one_barrier(
                p.opens, p.highs, p.lows, p.closes, prep.minute_slots,
                j0, direction, tp, sl, max_hold_mins,
            )
            tr = float(prep.tick_rate_0m[bar_i])
            if math.isfinite(gross) and math.isfinite(tr):
                vals[k_i] = gross - COST_RATE - n_ticks * tr
        if n_ticks == 1.0:
            self._barrier_pool_cache[ckey] = vals
        return vals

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
        for idx in range(n):
            s = int(slots[idx])
            if s >= 0 and s not in slot_to_idx:
                slot_to_idx[s] = idx

        hi64 = p.highs.astype(np.float64)
        lo64 = p.lows.astype(np.float64)
        op64 = p.opens.astype(np.float64)
        cl64 = p.closes.astype(np.float64)
        hi_clean = np.where(np.isfinite(hi64), hi64, -np.inf)
        lo_clean = np.where(np.isfinite(lo64) & (lo64 > 0), lo64, np.inf)
        suf_hi = np.maximum.accumulate(hi_clean[::-1])[::-1] if n > 0 else np.array([], dtype=np.float64)
        suf_lo = np.minimum.accumulate(lo_clean[::-1])[::-1] if n > 0 else np.array([], dtype=np.float64)

        max_gap = max(0.03, 1.5 * max(0.005, p.atr_pct))
        day_close = float(cl64[-1]) if n > 0 else 0.0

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
                    if ex_i is not None and cl64[ex_i] > 0:
                        dest[row_i, hi_i] = cl64[ex_i] / entry_px - 1.0
                elif h_name == "close":
                    if day_close > 0:
                        dest[row_i, hi_i] = day_close / entry_px - 1.0
                else:
                    fc = p.future_closes.get(DAILY_HORIZON_DAYS_V3[h_name])
                    if fc is not None and fc > 0:
                        dest[row_i, hi_i] = fc / entry_px - 1.0

        for i in range(n):
            s_i = int(slots[i])
            if s_i < 0:
                continue
            ref_c = float(cl64[i])
            if ref_c <= 0.0:
                continue

            # Immediate entry: next continuous trading minute s_i + 1
            j0 = slot_to_idx.get(s_i + 1)
            if j0 is not None:
                ep0 = float(op64[j0])
                if ep0 > 0.0 and float(p.volumes[j0]) > 0.0 and abs(ep0 / ref_c - 1.0) <= max_gap:
                    fill0[i] = True
                    tr0[i] = hk_tick_cost_rate(ep0, p.date, 1.0)
                    _fill_row(ret0, i, j0, ep0)
                    # Exact float64 post-entry MFE/MAE across 30m, 60m, EOD
                    hi_eod = float(suf_hi[j0])
                    lo_eod = float(suf_lo[j0])
                    if math.isfinite(hi_eod) and math.isfinite(lo_eod):
                        mfe_leod[i] = max(0.0, hi_eod / ep0 - 1.0)
                        mfe_seod[i] = max(0.0, 1.0 - lo_eod / ep0)
                        mae_leod[i] = lo_eod / ep0 - 1.0
                        mae_seod[i] = 1.0 - hi_eod / ep0
                    # 30m & 60m windowed MFE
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

            # +1m delayed entry: s_i + 2
            j1 = slot_to_idx.get(s_i + 2)
            if j1 is not None:
                ep1 = float(op64[j1])
                if ep1 > 0.0 and float(p.volumes[j1]) > 0.0 and abs(ep1 / ref_c - 1.0) <= max_gap:
                    fill1[i] = True
                    tr1[i] = hk_tick_cost_rate(ep1, p.date, 1.0)
                    _fill_row(ret1, i, j1, ep1)

            # +2m delayed entry: s_i + 3
            j2 = slot_to_idx.get(s_i + 3)
            if j2 is not None:
                ep2 = float(op64[j2])
                if ep2 > 0.0 and float(p.volumes[j2]) > 0.0 and abs(ep2 / ref_c - 1.0) <= max_gap:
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
            slot_to_idx=slot_to_idx,
        )


# ---------------------------------------------------------------------------
# Trade Extraction (with Exact Tick Costs, Barriers, MFE/MAE & Option Sim)
# ---------------------------------------------------------------------------

@dataclass
class ExtractedTradesV3:
    total_triggers: int
    filled_count: int
    unfillable_count: int
    uses_options_pool: bool
    symbols: list[str]
    dates: list[str]
    minute_slots: list[int]
    directions: np.ndarray            # int8 (M,) +1 / -1
    panel_indices: list[int]          # index into universe.prepared
    bar_indices: list[int]            # bar index i inside panel
    tick_rate_0m: np.ndarray          # float64 (M,)
    # Stock returns (M, 17):
    abs_net_0m: np.ndarray            # gross - 12bp
    abs_net_tick1: np.ndarray         # gross - 12bp - 1 tick
    abs_net_tick2: np.ndarray         # gross - 12bp - 2 ticks
    abs_net_delay_tick1: np.ndarray   # delayed (+1m for scalp, +2m otherwise) - 12bp - 1 tick
    exc_net_tick1: np.ndarray         # (gross - pool_mean) - 12bp - 1 tick
    # Post-entry MFE/MAE (M,):
    mfe_30m: np.ndarray
    mfe_60m: np.ndarray
    mfe_eod: np.ndarray
    mae_eod: np.ndarray
    # Triple-barrier results keyed by preset name -> dict of arrays (M,)
    barriers: dict[str, dict[str, np.ndarray]]
    # Option BS estimate arrays
    opt_near_ret: np.ndarray          # float64 (M,)
    opt_dte0_barrier_ret: np.ndarray  # float64 (M,)
    opt_dte0_eod_ret: np.ndarray      # float64 (M,)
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
    """Extract first-per-(symbol, date, direction) triggers with full stock & option arrays."""
    n_h = len(HORIZONS_V3)
    uses_opt = "hkex_options" in spec.sources
    views = universe.get_pool_views(uses_opt)
    pool_mean = views["mean"]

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
            key = (p.date, s_i)
            pm = pool_mean.get(key)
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
            if pm is not None:
                exc_t1 = d_val * (g0 - pm.astype(np.float64)) - COST_RATE - tr0
            else:
                exc_t1 = np.full(n_h, np.nan, dtype=np.float64)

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
                eod_elap = max(1, int(prep.minute_slots[-1]) - sj0 + 1)
                opt_near_l.append(_simulate_bs_option_trade(
                    s0=s0, s1=opt_bar_px, elapsed_mins=opt_bar_elap, entry_slot=sj0,
                    is_call=is_call, sigma=sigma, dte_days=15.0, otm_pct=0.0, spread_rt=0.04,
                ))
                opt_d0_bar_l.append(_simulate_bs_option_trade(
                    s0=s0, s1=opt_bar_px, elapsed_mins=opt_bar_elap, entry_slot=sj0,
                    is_call=is_call, sigma=sigma, dte_days=0.0, otm_pct=0.01, spread_rt=0.06,
                ))
                opt_d0_eod_l.append(_simulate_bs_option_trade(
                    s0=s0, s1=eod_px, elapsed_mins=eod_elap, entry_slot=sj0,
                    is_call=is_call, sigma=sigma, dte_days=0.0, otm_pct=0.01, spread_rt=0.06,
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
# Same-Slot Without-Replacement Permutation Tests (Stock, Barrier, MFE Burst)
# ---------------------------------------------------------------------------

def _perm_pvalue_horizon_v3(
    obs_mean: float,
    h_idx: int,
    band_lo: int,
    band_hi: int,
    trades: ExtractedTradesV3,
    universe: VerifyUniverseV3,
    *,
    excess: bool = False,
    n_perm: int = DEFAULT_N_PERM_V3,
    seed: int = 42,
) -> tuple[float, float]:
    """Without-replacement same-slot permutation p-values: returns `(p_fixed, p_wy_band)`.

    `p_wy_band` applies Westfall-Young max-over-band control across `band_lo..band_hi`
    so searching multiple horizons (including `band="any"`) has ZERO selection-bias inflation!
    """
    if trades.filled_count == 0 or n_perm <= 0 or not math.isfinite(obs_mean):
        return 1.0, 1.0
    views = universe.get_pool_views(trades.uses_options_pool)
    pool_mat, pool_mean, pool_tick = views["mat"], views["mean"], views["tick"]
    rng = np.random.default_rng(seed)
    width = band_hi - band_lo + 1
    rel_h = h_idx - band_lo
    perm_sum = np.zeros((n_perm, width), dtype=np.float64)
    perm_cnt = np.zeros((n_perm, width), dtype=np.int32)

    for key, dir_list in _group_trades_by_slot(trades.dates, trades.minute_slots, trades.directions):
        mat = pool_mat.get(key)
        if mat is None or len(mat) == 0:
            continue
        k = len(mat)
        c = len(dir_list)
        sub = mat[:, band_lo:band_hi + 1].astype(np.float64)
        if excess:
            sub = sub - pool_mean[key][band_lo:band_hi + 1].astype(np.float64)[None, :]
        tr = pool_tick[key]
        idx_mat = _draw_distinct_indices(rng, k, c, n_perm)
        for j, d_val in enumerate(dir_list):
            drawn = d_val * sub[idx_mat[:, j]] - COST_RATE - tr[idx_mat[:, j], None]
            fin = np.isfinite(drawn)
            perm_cnt += fin
            perm_sum += np.where(fin, drawn, 0.0)

    with np.errstate(divide="ignore", invalid="ignore"):
        pmeans = np.where(perm_cnt > 0, perm_sum / perm_cnt, -1e18)
    fixed_col = pmeans[:, rel_h]
    max_band = np.max(pmeans, axis=1)
    p_fixed = float((1 + int(np.sum(fixed_col >= obs_mean - FLOAT_TIE_EPS))) / (1 + n_perm))
    p_wy = float((1 + int(np.sum(max_band >= obs_mean - FLOAT_TIE_EPS))) / (1 + n_perm))
    return p_fixed, p_wy


def _perm_pvalue_barrier_v3(
    obs_mean: float,
    barrier_name: str,
    tp: float,
    sl: float,
    max_hold: int | None,
    trades: ExtractedTradesV3,
    universe: VerifyUniverseV3,
    *,
    n_perm: int = DEFAULT_N_PERM_V3,
    seed: int = 43,
) -> tuple[float, float]:
    """Return `(p_raw, pool_mean_bp)` for a triple-barrier exit via exact same-slot permutation."""
    if trades.filled_count == 0 or n_perm <= 0 or not math.isfinite(obs_mean):
        return 1.0, 0.0
    rng = np.random.default_rng(seed)
    perm_sum = np.zeros(n_perm, dtype=np.float64)
    perm_cnt = np.zeros(n_perm, dtype=np.int32)
    pool_means: list[float] = []

    for (d_str, slot), dir_list in _group_trades_by_slot(trades.dates, trades.minute_slots, trades.directions):
        # Group by direction inside the slot since long/short barriers are asymmetric
        for d_val in (-1, 1):
            c = sum(1 for x in dir_list if int(x) == d_val)
            if c == 0:
                continue
            pvec = universe.get_slot_barrier_net_tick1(
                trades.uses_options_pool, barrier_name, tp, sl, max_hold, d_str, slot, d_val, n_ticks=1.0
            )
            k = len(pvec)
            if k == 0:
                continue
            fin_p = pvec[np.isfinite(pvec)]
            if len(fin_p) > 0:
                for _ in range(c):
                    pool_means.append(float(np.mean(fin_p)))
            idx_mat = _draw_distinct_indices(rng, k, c, n_perm)
            for j in range(c):
                drawn = pvec[idx_mat[:, j]]
                fin = np.isfinite(drawn)
                perm_cnt += fin
                perm_sum += np.where(fin, drawn, 0.0)

    with np.errstate(divide="ignore", invalid="ignore"):
        pmeans = np.where(perm_cnt > 0, perm_sum / perm_cnt, -1e18)
    ge = int(np.sum(pmeans >= obs_mean - FLOAT_TIE_EPS))
    pool_avg = float(np.mean(pool_means)) if pool_means else 0.0
    return float((1 + ge) / (1 + n_perm)), round(pool_avg * 10000.0, 2)


def _perm_pvalue_mfe_burst_v3(
    obs_rates: dict[float, float],
    trades: ExtractedTradesV3,
    universe: VerifyUniverseV3,
    *,
    window: str = "eod",
    n_perm: int = DEFAULT_N_PERM_V3,
    seed: int = 44,
) -> tuple[dict[float, float], dict[float, float]]:
    """Without-replacement same-slot permutation test for intraday MFE burst hit rates (>=2/3/5%)."""
    thresholds = sorted(obs_rates.keys())
    if trades.filled_count == 0 or n_perm <= 0:
        return {th: 1.0 for th in thresholds}, {th: 0.0 for th in thresholds}

    views = universe.get_pool_views(trades.uses_options_pool)
    pool_l = views["mfe_l_60m"] if window == "60m" else views["mfe_l_eod"]
    pool_s = views["mfe_s_60m"] if window == "60m" else views["mfe_s_eod"]

    rng = np.random.default_rng(seed)
    hit_sum = {th: np.zeros(n_perm, dtype=np.int32) for th in thresholds}
    tot_cnt = np.zeros(n_perm, dtype=np.int32)
    pool_rate_acc: dict[float, list[float]] = {th: [] for th in thresholds}

    for key, dir_list in _group_trades_by_slot(trades.dates, trades.minute_slots, trades.directions):
        for d_val in (-1, 1):
            c = sum(1 for x in dir_list if int(x) == d_val)
            if c == 0:
                continue
            arr = (pool_l if d_val > 0 else pool_s).get(key)
            if arr is None or len(arr) == 0:
                continue
            k = len(arr)
            fin_a = arr[np.isfinite(arr)]
            if len(fin_a) > 0:
                for th in thresholds:
                    r_slot = float(np.mean(fin_a >= th))
                    for _ in range(c):
                        pool_rate_acc[th].append(r_slot)
            idx_mat = _draw_distinct_indices(rng, k, c, n_perm)
            for j in range(c):
                drawn = arr[idx_mat[:, j]]
                fin = np.isfinite(drawn)
                tot_cnt += fin
                for th in thresholds:
                    hit_sum[th] += (fin & (drawn >= th))

    pvals: dict[float, float] = {}
    pool_means: dict[float, float] = {}
    for th in thresholds:
        with np.errstate(divide="ignore", invalid="ignore"):
            prates = np.where(tot_cnt > 0, hit_sum[th] / tot_cnt, -1.0)
        ge = int(np.sum(prates >= obs_rates[th] - FLOAT_TIE_EPS))
        pvals[th] = round(float((1 + ge) / (1 + n_perm)), 5)
        pool_means[th] = round(float(np.mean(pool_rate_acc[th])) if pool_rate_acc[th] else 0.0, 4)
    return pvals, pool_means


# ---------------------------------------------------------------------------
# Parameter ±10% Neighborhood Stability & Chronological Half Split
# ---------------------------------------------------------------------------

def _both_halves_check(
    trade_rets: np.ndarray,
    trade_dates: Sequence[str],
    eval_dates: Sequence[str],
) -> tuple[bool, float, float]:
    """Split eval_dates chronologically into two halves and compute mean bp in each half."""
    if not eval_dates or len(trade_rets) == 0:
        return False, 0.0, 0.0
    mid = eval_dates[len(eval_dates) // 2]
    h1 = [float(r) for r, d in zip(trade_rets, trade_dates) if math.isfinite(r) and d < mid]
    h2 = [float(r) for r, d in zip(trade_rets, trade_dates) if math.isfinite(r) and d >= mid]
    m1 = float(np.mean(h1)) * 10000.0 if h1 else -999.0
    m2 = float(np.mean(h2)) * 10000.0 if h2 else -999.0
    return (bool(h1) and bool(h2) and m1 > 0.0 and m2 > 0.0), round(m1, 2), round(m2, 2)


def _param_survival_v3(
    spec: SignalSpec,
    universe: VerifyUniverseV3,
    *,
    objective_kind: str,     # "horizon", "barrier", or "burst"
    objective_key: str,      # horizon name, barrier name, or "eod_3pct"/"eod_5pct"
    base_trades: int,
    delay_mins: int,
) -> tuple[float, int, int]:
    """Perturb each numeric parameter by ±10%; verify the qualifying edge stays intact."""
    if not spec.params:
        return 1.0, 0, 0
    survived = 0
    total = 0
    min_n = max(6, int(0.45 * base_trades))
    views = universe.get_pool_views("hkex_options" in spec.sources)

    for pname, pval in sorted(spec.params.items()):
        delta = abs(pval) * PARAM_PERTURB_PCT if abs(pval) > 1e-9 else 0.1
        for mult in (-1.0, 1.0):
            total += 1
            np_dict = dict(spec.params)
            np_dict[pname] = pval + mult * delta
            nspec = spec.with_params(np_dict)
            tr = extract_trades_v3(nspec, universe, delay_mins=delay_mins)
            if tr.filled_count < min_n or tr.unfillable_rate > MAX_UNFILLABLE_RATE:
                continue

            if objective_kind == "horizon":
                hi = HORIZONS_V3.index(objective_key)
                v0 = tr.abs_net_tick1[:, hi]
                vdel = tr.abs_net_delay_tick1[:, hi]
                m = np.isfinite(v0)
                if not np.any(m):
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
                if not np.any(m):
                    continue
                m0 = float(np.mean(v0[m]))
                md = float(np.mean(np.where(np.isfinite(vdel[m]), vdel[m], -COST_RATE)))
                if m0 > 0.0 and md > 0.0:
                    survived += 1
            else:  # burst
                th = 0.05 if "5pct" in objective_key else 0.03
                fin = np.isfinite(tr.mfe_eod) & np.isfinite(tr.mae_eod)
                if not np.any(fin):
                    continue
                obs_r = float(np.mean(tr.mfe_eod[fin] >= th))
                m50 = float(np.percentile(tr.mfe_eod[fin], 50))
                mae50 = float(np.percentile(np.abs(tr.mae_eod[fin]), 50))
                # Compare vs same-slot pool baseline burst rate
                pr = []
                for d_str, sl_i, d_v in zip(tr.dates, tr.minute_slots, tr.directions):
                    arr = (views["mfe_l_eod"] if int(d_v) > 0 else views["mfe_s_eod"]).get((d_str, sl_i))
                    if arr is not None and len(arr) > 0:
                        fa = arr[np.isfinite(arr)]
                        if len(fa) > 0:
                            pr.append(float(np.mean(fa >= th)))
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
    min_intraday_trades: int = 25,
    min_intraday_days: int = 10,
    min_sparse_trades: int = 12,
    min_sparse_days: int = 4,
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """Evaluate one SignalSpec under Verify v3 (Dual Stock + Option/0DTE Payoff, 3 Tracks)."""
    validate_signal_spec(spec)
    band = resolve_band_v3(spec)
    lo_h, hi_h = band_indices_v3(band)
    delay_mins = 1 if band == "scalp" else 2
    trades = extract_trades_v3(spec, universe, delay_mins=delay_mins)
    active_days = len(set(trades.dates))
    n_eval_days = max(1, len(universe.eval_dates))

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
            # Score balances net tick1 edge, excess edge, and profit factor (t-stat style)
            std_t1 = float(np.std(vt1)) if len(vt1) > 1 else 0.01
            t_proxy = mt1 / max(1e-4, std_t1 / math.sqrt(cnt))
            sc = t_proxy * min(2.0, math.sqrt(max(0.1, pf))) * (1.0 if mexc > 0 else 0.2)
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
        vt1 = ct1[m]
        vdel_cons = np.where(np.isfinite(cdel[m]), cdel[m], -COST_RATE)
        vexc = cexc[m & np.isfinite(cexc)]
        del_fill_rate = float(np.sum(m & np.isfinite(cdel)) / max(1, int(np.sum(m))))
        mt1 = float(np.mean(vt1))
        mdel = float(np.mean(vdel_cons))
        mexc = float(np.mean(vexc)) if len(vexc) > 0 else 0.0
        p_abs_fixed, p_abs_wy = _perm_pvalue_horizon_v3(
            mt1, best_h_idx, lo_h, hi_h, trades, universe, excess=False, n_perm=n_perm, seed=seed
        )
        p_exc_fixed, p_exc_wy = _perm_pvalue_horizon_v3(
            mexc, best_h_idx, lo_h, hi_h, trades, universe, excess=True, n_perm=n_perm, seed=seed + 1
        )
        ex_sym_ok, ex_sym_m, ex_day_ok, ex_day_m = _leave_one_out_checks(ct1, trades.symbols, trades.dates)
        halves_ok, h1_bp, h2_bp = _both_halves_check(ct1, trades.dates, universe.eval_dates)
        # Adjacent horizon positivity (diagnostic only, never hard veto)
        neigh = [i for i in (best_h_idx - 1, best_h_idx + 1) if lo_h <= i <= hi_h]
        neigh_pos = sum(1 for i in neigh if (h_curve[i]["mean_tick1_bp"] or -1.0) > 0.0)
        best_horizon_summary = {
            "horizon": h_name,
            "horizon_idx": best_h_idx,
            "n": int(np.sum(m)),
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
            # Selection-bias-free Westfall-Young band-adjusted p-value governs qualification!
            "p_raw": round(min(p_abs_wy, p_exc_wy), 5),
            "excl_top_sym_ok": ex_sym_ok,
            "excl_top_sym_bp": round(ex_sym_m * 10000.0, 2),
            "excl_top_day_ok": ex_day_ok,
            "excl_top_day_bp": round(ex_day_m * 10000.0, 2),
            "both_halves_ok": halves_ok,
            "half1_bp": h1_bp,
            "half2_bp": h2_bp,
            "neighbor_pos_share": round(neigh_pos / max(1, len(neigh)), 2),
            "regime_breakdown": compute_regime_breakdown(ct1, trades.dates),
        }

    # 2. Triple-barrier causal exits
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
        if not np.any(m):
            barrier_summaries[bname] = {"n": 0, "mean_tick1_bp": None, "pf_tick1": 0.0, "p_raw": 1.0}
            continue
        vt1 = vt1_all[m]
        vt2 = vt2_all[m]
        vdel_cons = np.where(np.isfinite(vdel_all[m]), vdel_all[m], -COST_RATE)
        del_fill = float(np.sum(m & np.isfinite(vdel_all)) / max(1, int(np.sum(m))))
        mt1 = float(np.mean(vt1))
        mt2 = float(np.mean(vt2))
        mdel = float(np.mean(vdel_cons))
        pf = _profit_factor(vt1)
        wr = float(np.mean(vt1 > 0.0))
        tp_rate = float(np.mean(vout_all[m] == 1.0))
        sl_rate = float(np.mean(vout_all[m] == -1.0))
        p_b, pool_b_bp = _perm_pvalue_barrier_v3(
            mt1, bname, tp, sl, mhold, trades, universe, n_perm=n_perm, seed=seed + 20 + bi
        )
        # Control within-signal selection across the 4 triple-barrier presets via exact Sidak-4
        p_b_adj = min(1.0, 1.0 - (1.0 - p_b) ** len(BARRIER_PRESETS_V3))
        exc_b_bp = round(mt1 * 10000.0 - pool_b_bp, 2)
        ex_sym_ok, ex_sym_m, ex_day_ok, ex_day_m = _leave_one_out_checks(vt1_all, trades.symbols, trades.dates)
        halves_ok, h1_bp, h2_bp = _both_halves_check(vt1_all, trades.dates, universe.eval_dates)
        bsum = {
            "barrier": bname,
            "tp_pct": round(tp * 100.0, 2),
            "sl_pct": round(sl * 100.0, 2),
            "max_hold_mins": mhold,
            "n": int(np.sum(m)),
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
            "p_raw_single": round(p_b, 5),
            "p_raw": round(p_b_adj, 5),
            "excl_top_sym_ok": ex_sym_ok,
            "excl_top_sym_bp": round(ex_sym_m * 10000.0, 2),
            "excl_top_day_ok": ex_day_ok,
            "excl_top_day_bp": round(ex_day_m * 10000.0, 2),
            "both_halves_ok": halves_ok,
            "half1_bp": h1_bp,
            "half2_bp": h2_bp,
        }
        barrier_summaries[bname] = bsum
        # Allow scalp barriers for scalp/any, intraday barriers for intraday/any/short/swing
        allowed_b = (band in ("any", "scalp")) or (mhold is None) or (band == "intraday")
        if allowed_b and mt1 > 0.0 and mdel > 0.0 and exc_b_bp > 0.0:
            std_b = float(np.std(vt1)) if len(vt1) > 1 else 0.01
            sc = (mt1 / max(1e-4, std_b / math.sqrt(len(vt1)))) * min(2.0, math.sqrt(max(0.1, pf)))
            if sc > best_barrier_score:
                best_barrier_score = sc
                best_barrier_name = bname

    # 3. Option / 0DTE Burst & Convexity Diagnostics (Exact float64 MFE + BS Estimate)
    fin_mfe = np.isfinite(trades.mfe_eod) & np.isfinite(trades.mae_eod)
    if np.any(fin_mfe):
        mfe_e = trades.mfe_eod[fin_mfe]
        mae_e = trades.mae_eod[fin_mfe]
        mfe_60 = trades.mfe_60m[np.isfinite(trades.mfe_60m)]
        mfe_30 = trades.mfe_30m[np.isfinite(trades.mfe_30m)]
        obs_eod = {0.02: float(np.mean(mfe_e >= 0.02)), 0.03: float(np.mean(mfe_e >= 0.03)), 0.05: float(np.mean(mfe_e >= 0.05))}
        p_eod, pool_eod = _perm_pvalue_mfe_burst_v3(obs_eod, trades, universe, window="eod", n_perm=n_perm, seed=seed + 50)
        obs_60 = {0.015: float(np.mean(mfe_60 >= 0.015)) if len(mfe_60) else 0.0,
                  0.02: float(np.mean(mfe_60 >= 0.02)) if len(mfe_60) else 0.0,
                  0.03: float(np.mean(mfe_60 >= 0.03)) if len(mfe_60) else 0.0}
        p_60, pool_60 = _perm_pvalue_mfe_burst_v3(obs_60, trades, universe, window="60m", n_perm=n_perm, seed=seed + 51)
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
            "n_filled": int(np.sum(fin_mfe)),
            "eod_mfe_ge_2pct": round(obs_eod[0.02], 4),
            "eod_pool_ge_2pct": pool_eod[0.02],
            "eod_lift_2pct": round(obs_eod[0.02] / max(1e-4, pool_eod[0.02]), 2),
            "eod_p_2pct": p_eod[0.02],
            "eod_mfe_ge_3pct": round(obs_eod[0.03], 4),
            "eod_pool_ge_3pct": pool_eod[0.03],
            "eod_lift_3pct": round(obs_eod[0.03] / max(1e-4, pool_eod[0.03]), 2),
            "eod_p_3pct": p_eod[0.03],
            "eod_mfe_ge_5pct": round(obs_eod[0.05], 4),
            "eod_pool_ge_5pct": pool_eod[0.05],
            "eod_lift_5pct": round(obs_eod[0.05] / max(1e-4, pool_eod[0.05]), 2),
            "eod_p_5pct": p_eod[0.05],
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
            "n_filled": 0, "eod_lift_2pct": 0.0, "eod_lift_3pct": 0.0, "eod_lift_5pct": 0.0,
            "eod_p_2pct": 1.0, "eod_p_3pct": 1.0, "eod_p_5pct": 1.0,
            "mfe_mae_p50_ratio": 0.0, "option_sim": {"disclaimer": "model_estimate_from_stock_1m_and_t1_iv_not_option_tape"},
        }

    # 4. Pick primary stock vehicle (best of best_horizon vs best_barrier)
    best_bar_obj = barrier_summaries[best_barrier_name] if best_barrier_name else None
    primary_stock: dict[str, Any] | None = None
    primary_stock_kind = "none"
    primary_stock_key = ""
    if best_horizon_summary and best_bar_obj:
        # Prefer whichever has stronger p_raw / PF / tick1 edge
        h_rank = (1.0 if best_horizon_summary["p_raw"] <= 0.01 else 0.0,
                  best_horizon_summary["pf_tick1"], best_horizon_summary["mean_tick1_bp"])
        b_rank = (1.0 if best_bar_obj["p_raw"] <= 0.01 else 0.0,
                  best_bar_obj["pf_tick1"], best_bar_obj["mean_tick1_bp"])
        if b_rank > h_rank:
            primary_stock, primary_stock_kind, primary_stock_key = best_bar_obj, "barrier", best_barrier_name or ""
        else:
            primary_stock, primary_stock_kind, primary_stock_key = best_horizon_summary, "horizon", best_horizon_summary["horizon"]
    elif best_horizon_summary:
        primary_stock, primary_stock_kind, primary_stock_key = best_horizon_summary, "horizon", best_horizon_summary["horizon"]
    elif best_bar_obj:
        primary_stock, primary_stock_kind, primary_stock_key = best_bar_obj, "barrier", best_barrier_name or ""

    # 5. Evaluate ALL 3 Qualification Tracks cleanly
    tracks: dict[str, dict[str, Any]] = {}

    # Helper to compute parameter survival lazily ONLY when floors pass
    param_cache: dict[tuple[str, str], tuple[float, int, int]] = {}

    def _get_param_surv(kind: str, key: str) -> tuple[float, int, int]:
        ck = (kind, key)
        if ck not in param_cache:
            param_cache[ck] = _param_survival_v3(
                spec, universe, objective_kind=kind, objective_key=key,
                base_trades=trades.filled_count, delay_mins=delay_mins,
            )
        return param_cache[ck]

    # --- Track 1: watch_high_freq (Single-Stock Frequent Watch) ---
    w_fails: list[str] = []
    if trades.filled_count < min_watch_trades:
        w_fails.append(f"trades<{min_watch_trades} ({trades.filled_count})")
    if active_days < min_watch_days:
        w_fails.append(f"active_days<{min_watch_days} ({active_days})")
    if trades.unfillable_rate > MAX_UNFILLABLE_RATE:
        w_fails.append(f"unfillable>{MAX_UNFILLABLE_RATE:.0%}")
    if primary_stock is None:
        w_fails.append("no_positive_tick1_stock_edge")
    else:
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
        if primary_stock["p_raw"] > 0.01:
            w_fails.append(f"p_raw>0.01 ({primary_stock['p_raw']})")
        if not primary_stock["both_halves_ok"]:
            w_fails.append(f"half_split_fail ({primary_stock['half1_bp']}/{primary_stock['half2_bp']}bp)")
        if not primary_stock["excl_top_sym_ok"]:
            w_fails.append(f"excl_top_sym<=0 ({primary_stock['excl_top_sym_bp']}bp)")
        if not primary_stock["excl_top_day_ok"]:
            w_fails.append(f"excl_top_day<=0 ({primary_stock['excl_top_day_bp']}bp)")
    w_psurv, w_sn, w_st = (0.0, 0, 0)
    if not w_fails and primary_stock is not None:
        w_psurv, w_sn, w_st = _get_param_surv(primary_stock_kind, primary_stock_key)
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
        "param_survival": round(w_psurv, 4),
        "param_neighbors": f"{w_sn}/{w_st}" if w_st else None,
        "fail_reasons": w_fails,
    }

    # --- Track 2: intraday_stock (Short-Term / Intraday Main Stock Track) ---
    i_fails: list[str] = []
    if trades.filled_count < min_intraday_trades:
        i_fails.append(f"trades<{min_intraday_trades} ({trades.filled_count})")
    if active_days < min_intraday_days:
        i_fails.append(f"active_days<{min_intraday_days} ({active_days})")
    if trades.unfillable_rate > MAX_UNFILLABLE_RATE:
        i_fails.append(f"unfillable>{MAX_UNFILLABLE_RATE:.0%}")
    if primary_stock is None:
        i_fails.append("no_positive_tick1_stock_edge")
    else:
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
        if primary_stock["p_raw"] > 0.01:
            i_fails.append(f"p_raw>0.01 ({primary_stock['p_raw']})")
        if not primary_stock["excl_top_sym_ok"]:
            i_fails.append(f"excl_top_sym<=0 ({primary_stock['excl_top_sym_bp']}bp)")
    i_psurv, i_sn, i_st = (0.0, 0, 0)
    if not i_fails and primary_stock is not None:
        i_psurv, i_sn, i_st = _get_param_surv(primary_stock_kind, primary_stock_key)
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
        "param_survival": round(i_psurv, 4),
        "param_neighbors": f"{i_sn}/{i_st}" if i_st else None,
        "fail_reasons": i_fails,
    }

    # --- Track 3: sparse_burst (Low-Frequency / Expiry / 0DTE Fat-Tail Burst Sniper) ---
    s_fails: list[str] = []
    if trades.filled_count < min_sparse_trades:
        s_fails.append(f"trades<{min_sparse_trades} ({trades.filled_count})")
    if active_days < min_sparse_days:
        s_fails.append(f"active_days<{min_sparse_days} ({active_days})")
    if len(set(trades.symbols)) < 3:
        s_fails.append(f"unique_symbols<3 ({len(set(trades.symbols))})")
    if trades.unfillable_rate > MAX_UNFILLABLE_RATE:
        s_fails.append(f"unfillable>{MAX_UNFILLABLE_RATE:.0%}")

    hit3 = (option_burst.get("eod_lift_3pct", 0.0) >= 1.80 and option_burst.get("eod_p_3pct", 1.0) <= 0.02)
    hit5 = (option_burst.get("eod_lift_5pct", 0.0) >= 2.20 and option_burst.get("eod_p_5pct", 1.0) <= 0.02)
    burst_key = "eod_5pct" if hit5 else "eod_3pct"
    if not (hit3 or hit5):
        s_fails.append(
            f"burst_lift_or_p_fail (3%={option_burst.get('eod_lift_3pct')}x/p={option_burst.get('eod_p_3pct')}, "
            f"5%={option_burst.get('eod_lift_5pct')}x/p={option_burst.get('eod_p_5pct')})"
        )
    if option_burst.get("mfe_mae_p50_ratio", 0.0) < 1.25:
        s_fails.append(f"mfe_mae_ratio<1.25 ({option_burst.get('mfe_mae_p50_ratio')})")

    # Directionality & non-losing stock guard (best intraday barrier or intraday horizon under +1 tick)
    intra_candidates = [
        (b["mean_tick1_bp"], b["mean_delay_bp"])
        for b in barrier_summaries.values()
        if b.get("mean_tick1_bp") is not None
    ] + [
        (row["mean_tick1_bp"], row["mean_delay_bp"])
        for row in h_curve[:11]  # 3m .. close only!
        if row.get("mean_tick1_bp") is not None
    ]
    best_intra_t1, best_intra_del = max(intra_candidates, key=lambda kv: kv[0]) if intra_candidates else (-999.0, -999.0)
    if best_intra_t1 < 0.0:
        s_fails.append(f"best_intraday_stock_tick1<0 ({best_intra_t1}bp)")
    if best_intra_del < -5.0:
        s_fails.append(f"best_intraday_delay<-5bp ({best_intra_del}bp)")

    s_psurv, s_sn, s_st = (0.0, 0, 0)
    if not s_fails:
        s_psurv, s_sn, s_st = _get_param_surv("burst", burst_key)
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
        "best_intraday_stock_tick1_bp": round(best_intra_t1, 2) if intra_candidates else None,
        "param_survival": round(s_psurv, 4),
        "param_neighbors": f"{s_sn}/{s_st}" if s_st else None,
        "fail_reasons": s_fails,
    }

    passed_tracks = [t for t, td in tracks.items() if td["passed"]]
    best_track = max(tracks.keys(), key=lambda t: (tracks[t]["passed"], tracks[t]["strength_score"]))
    best_strength = tracks[best_track]["strength_score"]
    # Map 0-100 strength score to 1-5 grade when passed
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

    # Per-stock frequency estimate (useful for single-stock watch planning)
    unique_syms = len(set(trades.symbols))
    avg_trades_per_day = round(trades.filled_count / n_eval_days, 2)
    avg_trades_per_week = round(trades.filled_count / n_eval_days * 5.0, 1)
    avg_per_active_stock_per_month = round(
        (trades.filled_count / max(1, unique_syms)) / (n_eval_days / 21.0), 2
    ) if unique_syms > 0 else 0.0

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
            "n_triggers": trades.total_triggers,
            "n_trades": trades.filled_count,
            "active_days": active_days,
            "active_day_pct": round(active_days / n_eval_days, 4),
            "unique_symbols": unique_syms,
            "unfillable_rate": round(trades.unfillable_rate, 4),
            "avg_trades_per_day": avg_trades_per_day,
            "avg_trades_per_week": avg_trades_per_week,
            "avg_per_active_stock_per_month": avg_per_active_stock_per_month,
            "median_1tick_bp": round(float(np.median(trades.tick_rate_0m)) * 10000.0, 2) if trades.filled_count else None,
        },
        "passed": bool(passed_tracks),
        "passed_tracks": passed_tracks,
        "best_track": best_track if passed_tracks else None,
        "grade": grade,
        "strength_score": best_strength,
        "tracks": tracks,
        "stock": {
            "primary_kind": primary_stock_kind,
            "primary_key": primary_stock_key,
            "primary": primary_stock,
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
# Strict Clone Deduplication (Undirected / Same-Dir Overlap + Marginal Check)
# ---------------------------------------------------------------------------

def _jaccard(a: set[Any], b: set[Any]) -> float:
    if not a and not b:
        return 0.0
    u = len(a | b)
    return len(a & b) / u if u > 0 else 0.0


def deduplicate_signals_v3(
    candidates: Sequence[Mapping[str, Any]],
    *,
    hard_same_dir_jaccard: float = 0.45,
    same_family_jaccard: float = 0.30,
    protected_ids: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Keep ONLY the single strongest signal among similar clones.

    Two same-direction signals A (stronger) and B (weaker) are considered clones if:
    - `(symbol, date)` Jaccard >= `hard_same_dir_jaccard` (default 0.45), OR
    - same `(family, best_track)` AND `(symbol, date)` Jaccard >= `same_family_jaccard` (default 0.30), OR
    - same `(family, primary_vehicle)` AND `jaccard >= 0.25`.

    Returns `(kept, dropped)` where each dropped entry carries `clone_of`, `jaccard`, `reason`.
    """
    prot = protected_ids or set()
    ordered = sorted(
        (dict(c) for c in candidates),
        key=lambda c: (
            1 if c.get("passed") else 0,
            1 if c["signal_id"] in prot else 0,
            float(c.get("strength_score", 0.0)),
            int(c.get("grade", 0)),
        ),
        reverse=True,
    )

    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []

    for cand in ordered:
        c_dir = cand.get("direction")
        c_fam = cand.get("family")
        c_trk = cand.get("best_track")
        c_veh = (cand.get("tracks", {}).get(c_trk, {}) or {}).get("vehicle") if c_trk else None
        c_sd = {tuple(x) for x in cand.get("trigger_sd_keys", [])}
        clone_reason: dict[str, Any] | None = None

        for k in kept:
            if k.get("direction") != c_dir:
                continue
            k_sd = {tuple(x) for x in k.get("trigger_sd_keys", [])}
            jac = _jaccard(c_sd, k_sd)
            k_trk = k.get("best_track")
            k_veh = (k.get("tracks", {}).get(k_trk, {}) or {}).get("vehicle") if k_trk else None

            if jac >= hard_same_dir_jaccard:
                clone_reason = {"clone_of": k["signal_id"], "jaccard": round(jac, 4), "reason": "high_sd_overlap"}
                break
            if k.get("family") == c_fam and k_trk == c_trk and jac >= same_family_jaccard:
                clone_reason = {"clone_of": k["signal_id"], "jaccard": round(jac, 4), "reason": "same_family_track_overlap"}
                break
            if k.get("family") == c_fam and k_veh == c_veh and jac >= 0.25:
                clone_reason = {"clone_of": k["signal_id"], "jaccard": round(jac, 4), "reason": "same_family_vehicle_overlap"}
                break

        if clone_reason is not None and cand["signal_id"] not in prot:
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
