"""Independent shared signal examiner (Verify v2 · 15-horizon plateau · Dual 1-5 Grade Boards).

Upgrades over v1:
- Point-in-time source-matched pools: signals using `hkex_options` benchmark and permute strictly
  against stocks with active `hkex_options` on that exact date (zero future-listing pool pollution).
- True full-interval purged CSCV: purges BOTH IS and OOS trades whose holding interval [eb..xb]
  overlaps ANY opposite-fold block (using exact 10-bit block interval bitmasks).
- Without-replacement same-(date, minute) permutation: concurrent triggers in the same slot draw
  distinct stocks without replacement.
- Pre-registered horizon bands (`all`, `intraday`, `short`, `swing`) via `spec.metadata["horizon_band"]`
  so intraday/short/swing signals are graded honestly on their intended window while exposing the
  complete 15-horizon curve.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import itertools
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from .signal_spec import SignalSpec, evaluate_signal_vectorized, validate_signal_spec
from .splits import (
    DEFAULT_MAX_HORIZON_DAYS,
    DEV_END,
    MONTH_REGIME_LABELS,
    SEALED_TEST_START,
    guard_label_horizon,
)
from .sources import DayPanel, _hk_session_slot

# ---------------------------------------------------------------------------
# Frozen Verify Constants
# ---------------------------------------------------------------------------

HORIZONS: tuple[str, ...] = (
    "15m", "30m", "45m", "60m", "90m", "120m", "180m",
    "close",
    "1d", "2d", "3d", "4d", "5d", "7d", "10d",
)
INTRADAY_HORIZON_MINS: dict[str, int] = {
    "15m": 15, "30m": 30, "45m": 45, "60m": 60, "90m": 90, "120m": 120, "180m": 180,
}
DAILY_HORIZON_DAYS: dict[str, int] = {
    "1d": 1, "2d": 2, "3d": 3, "4d": 4, "5d": 5, "7d": 7, "10d": 10,
}
HORIZON_BANDS: dict[str, tuple[int, int]] = {
    "all": (0, 14),       # 15m .. 10d
    "intraday": (0, 7),   # 15m .. close
    "short": (3, 10),     # 60m .. 3d
    "swing": (9, 14),     # 2d .. 10d
}

COST_BP = 12.0  # HK round-trip cost in basis points
COST_RATE = COST_BP / 10000.0
HUMAN_DELAY_MIN = 2
HK_SESSION_MAX_SLOT = 329  # 15:59

MIN_TRADES = 15
MIN_ACTIVE_DAYS = 8
MAX_UNFILLABLE_RATE = 0.15
MIN_DELAY_FILL_RATE = 0.85
MIN_PLATEAU_LEN = 2
PARAM_PERTURB_PCT = 0.10
CSCV_BLOCKS = 10
DEFAULT_N_PERM = 10000
FLOAT_TIE_EPS = 1e-12

# Precomputed contiguous spans per horizon band
def spans_for_band(band: str = "all") -> tuple[tuple[int, int], ...]:
    if band not in HORIZON_BANDS:
        raise ValueError(f"Unknown horizon_band {band!r}; expected one of {sorted(HORIZON_BANDS)}.")
    lo, hi = HORIZON_BANDS[band]
    return tuple(
        (a, b)
        for a in range(lo, hi + 1)
        for b in range(a + MIN_PLATEAU_LEN - 1, hi + 1)
    )


ALL_PLATEAU_SPANS: tuple[tuple[int, int], ...] = spans_for_band("all")

# 1-5 barrel grade table: (grade, min_pf, min_cscv, min_param_surv, max_p_adj, min_delay_ret)
GRADE_TABLE: tuple[tuple[int, float, float, float, float, float], ...] = (
    (5, 2.20, 0.90, 0.90, 0.005, 0.85),
    (4, 1.80, 0.85, 0.85, 0.010, 0.80),
    (3, 1.50, 0.75, 0.80, 0.050, 0.70),
    (2, 1.30, 0.70, 0.75, 0.050, 0.60),
    (1, 1.15, 0.65, 0.70, 0.100, 0.50),
)

DEFAULT_LEDGER_PATH = Path(__file__).resolve().parent / "trial_ledger_v2.jsonl"


def resolve_horizon_band(spec: SignalSpec) -> str:
    band = str(spec.metadata.get("horizon_band", "all"))
    if band not in HORIZON_BANDS:
        raise ValueError(
            f"Unknown horizon_band {band!r} for signal {spec.signal_id!r}; "
            f"expected one of {sorted(HORIZON_BANDS)}."
        )
    return band


# ---------------------------------------------------------------------------
# Precomputed universe forward-return matrix (source-matched point-in-time pools)
# ---------------------------------------------------------------------------


@dataclass
class PreparedPanel:
    """Precomputed fillable flags & forward gross returns (immediate & +2m) for one DayPanel."""
    panel: DayPanel
    fillable_0m: np.ndarray        # bool (N,)
    fillable_2m: np.ndarray        # bool (N,)
    gross_ret_0m: np.ndarray       # float32 (N, 15) NaN when unfillable/post-close/missing
    gross_ret_2m: np.ndarray       # float32 (N, 15) NaN when unfillable/post-close/missing
    minute_slots: np.ndarray       # int16 (N,) HK session slot 0..329 (-1 outside regular session)


class VerifyUniverse:
    """Holds precomputed panels & exact point-in-time same-(date, minute) fillable pools."""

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
        self.prepared: list[PreparedPanel] = []

        pool_0m_acc: dict[tuple[str, int], list[np.ndarray]] = {}
        pool_2m_acc: dict[tuple[str, int], list[np.ndarray]] = {}
        opt_0m_acc: dict[tuple[str, int], list[np.ndarray]] = {}
        opt_2m_acc: dict[tuple[str, int], list[np.ndarray]] = {}

        for p in panels:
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
                slot = int(prep.minute_slots[i])
                if slot < 0:
                    continue
                key = (p.date, slot)
                if prep.fillable_0m[i]:
                    row0 = prep.gross_ret_0m[i]
                    pool_0m_acc.setdefault(key, []).append(row0)
                    if has_opt:
                        opt_0m_acc.setdefault(key, []).append(row0)
                if prep.fillable_2m[i]:
                    row2 = prep.gross_ret_2m[i]
                    pool_2m_acc.setdefault(key, []).append(row2)
                    if has_opt:
                        opt_2m_acc.setdefault(key, []).append(row2)

        def _pack(acc: dict[tuple[str, int], list[np.ndarray]]) -> tuple[dict[tuple[str, int], np.ndarray], dict[tuple[str, int], np.ndarray]]:
            mats: dict[tuple[str, int], np.ndarray] = {}
            means: dict[tuple[str, int], np.ndarray] = {}
            for key, rows in acc.items():
                mat = np.vstack(rows).astype(np.float32)
                mats[key] = mat
                with np.errstate(invalid="ignore"):
                    means[key] = np.nanmean(mat.astype(np.float64), axis=0).astype(np.float32)
            return mats, means

        self.pool_0m_matrix, self.pool_0m_mean = _pack(pool_0m_acc)
        _, self.pool_2m_mean = _pack(pool_2m_acc)
        self.opt_pool_0m_matrix, self.opt_pool_0m_mean = _pack(opt_0m_acc)
        _, self.opt_pool_2m_mean = _pack(opt_2m_acc)

        n_days = len(self.eval_dates)
        self.date_to_block: dict[str, int] = {}
        if n_days > 0:
            for idx, d in enumerate(self.eval_dates):
                blk = min(CSCV_BLOCKS - 1, (idx * CSCV_BLOCKS) // max(1, n_days))
                self.date_to_block[d] = blk

    def get_pool_views(self, uses_options: bool) -> tuple[
        dict[tuple[str, int], np.ndarray],
        dict[tuple[str, int], np.ndarray],
        dict[tuple[str, int], np.ndarray],
    ]:
        """Return (pool_0m_matrix, pool_0m_mean, pool_2m_mean) matched to point-in-time options eligibility."""
        if uses_options:
            return self.opt_pool_0m_matrix, self.opt_pool_0m_mean, self.opt_pool_2m_mean
        return self.pool_0m_matrix, self.pool_0m_mean, self.pool_2m_mean

    @staticmethod
    def _prepare_one(p: DayPanel) -> PreparedPanel:
        n = len(p.closes)
        n_h = len(HORIZONS)
        fill0 = np.zeros(n, dtype=bool)
        fill2 = np.zeros(n, dtype=bool)
        ret0 = np.full((n, n_h), np.nan, dtype=np.float32)
        ret2 = np.full((n, n_h), np.nan, dtype=np.float32)
        slots = np.array(
            [_hk_session_slot(tk[11:16] if len(tk) >= 16 else tk[:5]) for tk in p.time_keys],
            dtype=np.int16,
        )

        slot_to_idx: dict[int, int] = {}
        for idx in range(n):
            s = int(slots[idx])
            if s >= 0 and s not in slot_to_idx:
                slot_to_idx[s] = idx

        max_gap = max(0.03, 1.5 * max(0.005, p.atr_pct))
        day_close = float(p.closes[-1]) if n > 0 else 0.0

        def _find_exit_idx(entry_slot: int, k_mins: int) -> int | None:
            target = entry_slot + k_mins - 1
            if target > HK_SESSION_MAX_SLOT:
                return None
            return slot_to_idx.get(target)

        for i in range(n):
            s_i = int(slots[i])
            if s_i < 0:
                continue
            sig_c = float(p.closes[i])
            if sig_c <= 0.0:
                continue

            j0 = slot_to_idx.get(s_i + 1)
            if j0 is not None and p.opens[j0] > 0 and p.volumes[j0] > 0:
                gap0 = abs(float(p.opens[j0]) - sig_c) / sig_c
                if gap0 <= max_gap:
                    fill0[i] = True
                    ep0 = float(p.opens[j0])
                    s_entry0 = s_i + 1
                    for hi, h_name in enumerate(HORIZONS):
                        if h_name in INTRADAY_HORIZON_MINS:
                            ex_idx = _find_exit_idx(s_entry0, INTRADAY_HORIZON_MINS[h_name])
                            if ex_idx is not None:
                                ret0[i, hi] = np.float32(float(p.closes[ex_idx]) / ep0 - 1.0)
                        elif h_name == "close":
                            ret0[i, hi] = np.float32(day_close / ep0 - 1.0)
                        else:
                            hd = DAILY_HORIZON_DAYS[h_name]
                            fc = p.future_closes.get(hd)
                            if fc is not None and fc > 0:
                                ret0[i, hi] = np.float32(fc / ep0 - 1.0)

            j2 = slot_to_idx.get(s_i + 1 + HUMAN_DELAY_MIN)
            if j2 is not None and p.opens[j2] > 0 and p.volumes[j2] > 0:
                gap2 = abs(float(p.opens[j2]) - sig_c) / sig_c
                if gap2 <= max_gap * 1.5:
                    fill2[i] = True
                    ep2 = float(p.opens[j2])
                    s_entry2 = s_i + 1 + HUMAN_DELAY_MIN
                    for hi, h_name in enumerate(HORIZONS):
                        if h_name in INTRADAY_HORIZON_MINS:
                            ex_idx = _find_exit_idx(s_entry2, INTRADAY_HORIZON_MINS[h_name])
                            if ex_idx is not None:
                                ret2[i, hi] = np.float32(float(p.closes[ex_idx]) / ep2 - 1.0)
                        elif h_name == "close":
                            ret2[i, hi] = np.float32(day_close / ep2 - 1.0)
                        else:
                            hd = DAILY_HORIZON_DAYS[h_name]
                            fc = p.future_closes.get(hd)
                            if fc is not None and fc > 0:
                                ret2[i, hi] = np.float32(fc / ep2 - 1.0)

        return PreparedPanel(
            panel=p,
            fillable_0m=fill0,
            fillable_2m=fill2,
            gross_ret_0m=ret0,
            gross_ret_2m=ret2,
            minute_slots=slots,
        )


# ---------------------------------------------------------------------------
# Trade extraction, plateau selection, full-interval purged CSCV, permutation
# ---------------------------------------------------------------------------


@dataclass
class ExtractedTrades:
    total_triggers: int
    filled_count: int
    unfillable_rate: float
    uses_options_pool: bool
    symbols: list[str]
    dates: list[str]
    minute_slots: list[int]
    directions: np.ndarray     # (M,) int8 in {-1, +1}
    abs_net_0m: np.ndarray     # (M, 15) float64
    abs_net_2m: np.ndarray     # (M, 15) float64
    exc_net_0m: np.ndarray     # (M, 15) float64
    exc_net_2m: np.ndarray     # (M, 15) float64


def extract_trades(spec: SignalSpec, universe: VerifyUniverse) -> ExtractedTrades:
    """Run SignalSpec across universe with per-(symbol, date, direction) first-trigger dedup."""
    uses_opt = "hkex_options" in spec.sources
    _, pool_mean0, pool_mean2 = universe.get_pool_views(uses_opt)

    total_triggers = 0
    symbols: list[str] = []
    dates: list[str] = []
    slots: list[int] = []
    dirs: list[int] = []
    abs0_rows: list[np.ndarray] = []
    abs2_rows: list[np.ndarray] = []
    exc0_rows: list[np.ndarray] = []
    exc2_rows: list[np.ndarray] = []
    zero_fallback = np.zeros(len(HORIZONS), dtype=np.float32)

    for prep in universe.prepared:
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
            total_triggers += 1

            if not prep.fillable_0m[idx]:
                continue

            slot = int(prep.minute_slots[idx])
            key = (p.date, slot)
            g0 = prep.gross_ret_0m[idx].astype(np.float64)
            g2 = (
                prep.gross_ret_2m[idx].astype(np.float64)
                if prep.fillable_2m[idx]
                else np.full(len(HORIZONS), np.nan, dtype=np.float64)
            )
            pm0 = pool_mean0.get(key, zero_fallback).astype(np.float64)
            pm2 = pool_mean2.get(key, zero_fallback).astype(np.float64)

            symbols.append(p.symbol)
            dates.append(p.date)
            slots.append(slot)
            dirs.append(d_val)
            abs0_rows.append(d_val * g0 - COST_RATE)
            abs2_rows.append(d_val * g2 - COST_RATE)
            exc0_rows.append(d_val * (g0 - pm0) - COST_RATE)
            exc2_rows.append(d_val * (g2 - pm2) - COST_RATE)

    m = len(dirs)
    unfill = (total_triggers - m) / total_triggers if total_triggers > 0 else 0.0
    empty = np.zeros((0, len(HORIZONS)), dtype=np.float64)
    return ExtractedTrades(
        total_triggers=total_triggers,
        filled_count=m,
        unfillable_rate=unfill,
        uses_options_pool=uses_opt,
        symbols=symbols,
        dates=dates,
        minute_slots=slots,
        directions=np.array(dirs, dtype=np.int8),
        abs_net_0m=np.vstack(abs0_rows) if m > 0 else empty,
        abs_net_2m=np.vstack(abs2_rows) if m > 0 else empty,
        exc_net_0m=np.vstack(exc0_rows) if m > 0 else empty,
        exc_net_2m=np.vstack(exc2_rows) if m > 0 else empty,
    )


def _plateau_score(mean0_span: np.ndarray, mean2_span: np.ndarray | None = None) -> float:
    m0 = float(np.mean(mean0_span))
    base = min(m0, float(np.mean(mean2_span))) if mean2_span is not None else m0
    return base * (1.0 + 0.35 * math.log(len(mean0_span)))


def _select_plateau_from_means(
    mean0: np.ndarray,
    mean2: np.ndarray | None = None,
    counts0: np.ndarray | None = None,
    min_horizon_count: int = 1,
    band: str = "all",
) -> tuple[tuple[int, int] | None, float]:
    """Select best contiguous plateau (len >= 2) inside `band` where every horizon is positive."""
    lo, hi = HORIZON_BANDS.get(band, (0, len(HORIZONS) - 1))
    best_span: tuple[int, int] | None = None
    best_score = -1e18

    def _ok(h: int) -> bool:
        if counts0 is not None and counts0[h] < min_horizon_count:
            return False
        if not math.isfinite(mean0[h]) or mean0[h] <= 0.0:
            return False
        if mean2 is not None and (not math.isfinite(mean2[h]) or mean2[h] <= 0.0):
            return False
        return True

    i = lo
    while i <= hi:
        if _ok(i):
            j = i
            while j + 1 <= hi and _ok(j + 1):
                j += 1
            if j - i + 1 >= MIN_PLATEAU_LEN:
                for a in range(i, j + 1):
                    for b in range(a + MIN_PLATEAU_LEN - 1, j + 1):
                        sc = _plateau_score(mean0[a:b + 1], mean2[a:b + 1] if mean2 is not None else None)
                        if sc > best_score:
                            best_score = sc
                            best_span = (a, b)
            i = j + 1
        else:
            i += 1
    return best_span, (best_score if best_span is not None else -1e18)


def find_best_plateau(
    net_0m: np.ndarray,
    net_2m: np.ndarray,
    *,
    band: str = "all",
) -> tuple[tuple[int, int] | None, list[dict[str, Any]], float, np.ndarray]:
    """Find best contiguous plateau (len >= 2) inside `band` while reporting full 15-horizon curve."""
    n_h = len(HORIZONS)
    curve: list[dict[str, Any]] = []
    mean0 = np.full(n_h, np.nan, dtype=np.float64)
    mean2 = np.full(n_h, np.nan, dtype=np.float64)
    counts0 = np.zeros(n_h, dtype=np.int64)
    min_req = max(1, min(MIN_TRADES, int(math.ceil(0.5 * len(net_0m))))) if len(net_0m) > 0 else 1

    for hi, h_name in enumerate(HORIZONS):
        col0 = net_0m[:, hi] if len(net_0m) > 0 else np.array([])
        col2 = net_2m[:, hi] if len(net_2m) > 0 else np.array([])
        mask0 = np.isfinite(col0)
        v0 = col0[mask0]
        counts0[hi] = len(v0)
        if len(v0) > 0:
            c2_paired = np.where(np.isfinite(col2[mask0]), col2[mask0], -COST_RATE)
            m0 = float(np.mean(v0))
            m2 = float(np.mean(c2_paired))
        else:
            m0 = float("nan")
            m2 = float("nan")
        mean0[hi] = m0
        mean2[hi] = m2
        curve.append({
            "horizon": h_name,
            "n_0m": int(len(v0)),
            "mean_0m_bp": round(m0 * 10000.0, 2) if math.isfinite(m0) else None,
            "mean_2m_bp": round(m2 * 10000.0, 2) if math.isfinite(m2) else None,
            "win_rate": round(float(np.mean(v0 > 0)), 4) if len(v0) > 0 else None,
        })

    span, score = _select_plateau_from_means(mean0, mean2, counts0=counts0, min_horizon_count=min_req, band=band)
    return span, curve, score, mean0


def _profit_factor(rets: np.ndarray) -> float:
    valid = rets[np.isfinite(rets)]
    if len(valid) == 0:
        return 0.0
    wins = float(np.sum(valid[valid > 0]))
    losses = float(-np.sum(valid[valid < 0]))
    if losses <= 1e-12:
        return 99.0 if wins > 0 else 0.0
    return wins / losses


# Precompute 10x10 holding-interval bitmasks: mask[eb, xb] has bits eb..xb set (inclusive)
_INTERVAL_MASK = np.zeros((CSCV_BLOCKS, CSCV_BLOCKS), dtype=np.int32)
for _eb in range(CSCV_BLOCKS):
    for _xb in range(_eb, CSCV_BLOCKS):
        _INTERVAL_MASK[_eb, _xb] = ((1 << (_xb - _eb + 1)) - 1) << _eb


def _compute_cscv_positive_share_leak_free(
    net_0m: np.ndarray,
    net_2m: np.ndarray,
    trade_dates: Sequence[str],
    date_to_block: Mapping[str, int],
    eval_dates: Sequence[str] | None = None,
    *,
    band: str = "all",
) -> float:
    """True full-interval purged C(10, 5) = 252 CSCV (zero cross-fold holding overlap):
    - IS retains ONLY trades whose entire holding interval [entry_block..exit_block] lies inside IS.
    - OOS retains ONLY trades whose entire holding interval [entry_block..exit_block] lies inside OOS.
    """
    n_h = len(HORIZONS)
    if len(net_0m) == 0:
        return 0.0

    date_to_idx = {d: idx for idx, d in enumerate(eval_dates or ())}
    n_eval = len(eval_dates or ())
    trade_blks = np.array([date_to_block.get(d, 0) for d in trade_dates], dtype=np.int32)
    exit_blks = np.repeat(trade_blks[:, None], n_h, axis=1)
    if eval_dates:
        for i, d in enumerate(trade_dates):
            di = date_to_idx.get(d, -1)
            if di < 0:
                continue
            for hi, h_name in enumerate(HORIZONS):
                hd = DAILY_HORIZON_DAYS.get(h_name, 0)
                if hd > 0:
                    if di + hd < n_eval:
                        exit_blks[i, hi] = max(
                            trade_blks[i],
                            date_to_block.get(eval_dates[di + hd], CSCV_BLOCKS - 1),
                        )
                    else:
                        # Exit reaches beyond eval_dates tail -> interval spans through the final block.
                        exit_blks[i, hi] = CSCV_BLOCKS - 1

    pair_sum0 = np.zeros((CSCV_BLOCKS, CSCV_BLOCKS, n_h), dtype=np.float64)
    pair_sum2 = np.zeros((CSCV_BLOCKS, CSCV_BLOCKS, n_h), dtype=np.float64)
    pair_cnt = np.zeros((CSCV_BLOCKS, CSCV_BLOCKS, n_h), dtype=np.int64)
    for i in range(len(trade_dates)):
        eb = int(trade_blks[i])
        row0 = net_0m[i]
        row2 = net_2m[i]
        for hi in range(n_h):
            if math.isfinite(row0[hi]):
                xb = max(eb, int(exit_blks[i, hi]))
                pair_cnt[eb, xb, hi] += 1
                pair_sum0[eb, xb, hi] += row0[hi]
                pair_sum2[eb, xb, hi] += (row2[hi] if math.isfinite(row2[hi]) else -COST_RATE)

    all_mask = (1 << CSCV_BLOCKS) - 1
    half = CSCV_BLOCKS // 2
    pos = 0
    total = 0

    for is_comb in itertools.combinations(range(CSCV_BLOCKS), half):
        total += 1
        is_mask = 0
        for b in is_comb:
            is_mask |= (1 << b)
        oos_mask = all_mask ^ is_mask

        # True full-interval purge: interval [eb..xb] must have ZERO overlap with opposite fold!
        is_valid = (_INTERVAL_MASK > 0) & ((_INTERVAL_MASK & oos_mask) == 0)
        oos_valid = (_INTERVAL_MASK > 0) & ((_INTERVAL_MASK & is_mask) == 0)

        is_cnt = pair_cnt[is_valid].sum(axis=0)
        is_s0 = pair_sum0[is_valid].sum(axis=0)
        is_s2 = pair_sum2[is_valid].sum(axis=0)
        with np.errstate(divide="ignore", invalid="ignore"):
            is_m0 = np.where(is_cnt > 0, is_s0 / is_cnt, np.nan)
            is_m2 = np.where(is_cnt > 0, is_s2 / is_cnt, np.nan)

        is_span, _ = _select_plateau_from_means(is_m0, is_m2, counts0=is_cnt, min_horizon_count=1, band=band)
        if is_span is None:
            continue
        a, b = is_span
        oos_cnt = pair_cnt[oos_valid][:, a:b + 1].sum()
        if oos_cnt <= 0:
            continue
        oos_mean = float(pair_sum0[oos_valid][:, a:b + 1].sum() / oos_cnt)
        if oos_mean > 0.0:
            pos += 1

    return pos / max(1, total)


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
    """Draw `c` distinct indices from 0..k-1 without replacement for each of `n_perm` draws.
    Returns int64 array of shape (n_perm, c). Raises ValueError if c > k (strict without-replacement).
    """
    if c <= 0 or k <= 0 or c > k:
        raise ValueError(
            f"Cannot draw c={c} distinct indices without replacement from pool size k={k}."
        )
    if c == 1:
        if k == 1:
            return np.zeros((n_perm, 1), dtype=np.int64)
        return rng.integers(0, k, size=(n_perm, 1))
    # Vectorized without-replacement sampling via random priority keys
    scores = rng.random((n_perm, k))
    return np.argpartition(scores, c - 1, axis=1)[:, :c]


def _group_trades_by_slot(
    dates: Sequence[str],
    minute_slots: Sequence[int],
    directions: np.ndarray,
) -> list[tuple[tuple[str, int], list[float]]]:
    groups: dict[tuple[str, int], list[float]] = {}
    for i in range(len(dates)):
        groups.setdefault((dates[i], minute_slots[i]), []).append(float(directions[i]))
    return list(groups.items())


def _same_slot_max_plateau_permutation_pvalue(
    obs_0m_curve: np.ndarray,
    dates: Sequence[str],
    minute_slots: Sequence[int],
    directions: np.ndarray,
    obs_span: tuple[int, int],
    universe: VerifyUniverse,
    board: str,
    *,
    uses_options_pool: bool = False,
    band: str = "all",
    n_perm: int = DEFAULT_N_PERM,
    seed: int = 42,
) -> float:
    """Selection-bias-free Westfall-Young max-plateau permutation test (without replacement per slot)."""
    n_h = len(HORIZONS)
    a, b = obs_span
    obs_stat = _plateau_score(obs_0m_curve[a:b + 1], None)
    rng = np.random.default_rng(seed)
    if len(dates) == 0 or n_perm <= 0:
        return 1.0

    pool_mat, pool_mean0, _ = universe.get_pool_views(uses_options_pool)
    perm_sum = np.zeros((n_perm, n_h), dtype=np.float64)
    perm_cnt = np.zeros((n_perm, n_h), dtype=np.int32)

    for key, dir_list in _group_trades_by_slot(dates, minute_slots, directions):
        mat = pool_mat.get(key)
        if mat is None or len(mat) == 0:
            continue
        k = len(mat)
        c = len(dir_list)
        base = mat.astype(np.float64)
        if board == "excess":
            base = base - pool_mean0[key].astype(np.float64)[None, :]
        idx_mat = _draw_distinct_indices(rng, k, c, n_perm)  # (n_perm, c)
        for j, d_val in enumerate(dir_list):
            drawn = d_val * base[idx_mat[:, j]] - COST_RATE  # (n_perm, 15)
            fin = np.isfinite(drawn)
            perm_cnt += fin
            perm_sum += np.where(fin, drawn, 0.0)

    with np.errstate(divide="ignore", invalid="ignore"):
        perm_means = np.where(perm_cnt > 0, perm_sum / perm_cnt, np.nan)

    max_perm_stat = np.full(n_perm, -1e18, dtype=np.float64)
    pos_mask = np.isfinite(perm_means) & (perm_means > 0.0)
    for sa, sb in spans_for_band(band):
        span_len = sb - sa + 1
        all_pos = np.all(pos_mask[:, sa:sb + 1], axis=1)
        if not np.any(all_pos):
            continue
        span_mean = np.mean(perm_means[all_pos, sa:sb + 1], axis=1)
        sc = span_mean * (1.0 + 0.35 * math.log(span_len))
        max_perm_stat[all_pos] = np.maximum(max_perm_stat[all_pos], sc)

    obs_span_means = np.nanmean(perm_means[:, a:b + 1], axis=1) * (1.0 + 0.35 * math.log(b - a + 1))
    obs_span_means = np.where(np.isfinite(obs_span_means), obs_span_means, -1e18)
    effective_perm = np.maximum(max_perm_stat, obs_span_means)

    ge_count = int(np.sum(effective_perm >= obs_stat - FLOAT_TIE_EPS))
    return float((1 + ge_count) / (1 + n_perm))


def locked_window_permutation_pvalue(
    obs_mean: float,
    dates: Sequence[str],
    minute_slots: Sequence[int],
    directions: np.ndarray,
    span: tuple[int, int],
    universe: VerifyUniverse,
    board: str,
    *,
    uses_options_pool: bool = False,
    n_perm: int = DEFAULT_N_PERM,
    seed: int = 42,
) -> float:
    """Zero-window-selection-bias without-replacement permutation p-value on ONE pre-locked span."""
    a, b = span
    if len(dates) == 0 or n_perm <= 0 or not math.isfinite(obs_mean):
        return 1.0

    pool_mat, pool_mean0, _ = universe.get_pool_views(uses_options_pool)
    rng = np.random.default_rng(seed)
    perm_sum = np.zeros(n_perm, dtype=np.float64)
    perm_cnt = np.zeros(n_perm, dtype=np.int32)

    for key, dir_list in _group_trades_by_slot(dates, minute_slots, directions):
        mat = pool_mat.get(key)
        if mat is None or len(mat) == 0:
            continue
        k = len(mat)
        c = len(dir_list)
        sub = mat[:, a:b + 1].astype(np.float64)
        if board == "excess":
            sub = sub - pool_mean0[key][a:b + 1].astype(np.float64)[None, :]
        idx_mat = _draw_distinct_indices(rng, k, c, n_perm)
        for j, d_val in enumerate(dir_list):
            signed = d_val * sub - COST_RATE
            with np.errstate(invalid="ignore"):
                stock_span_mean = np.nanmean(signed, axis=1)
            drawn = stock_span_mean[idx_mat[:, j]]
            fin = np.isfinite(drawn)
            perm_cnt += fin
            perm_sum += np.where(fin, drawn, 0.0)

    with np.errstate(divide="ignore", invalid="ignore"):
        perm_means = np.where(perm_cnt > 0, perm_sum / perm_cnt, -1e18)

    ge_count = int(np.sum(perm_means >= obs_mean - FLOAT_TIE_EPS))
    return float((1 + ge_count) / (1 + n_perm))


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


def _param_neighborhood_survival(
    spec: SignalSpec,
    universe: VerifyUniverse,
    span: tuple[int, int],
    board: str,
    base_trades: int,
) -> tuple[float, int, int]:
    """Perturb each parameter by ±10%; require EVERY individual horizon in plateau > 0 at 0m & +2m."""
    if not spec.params:
        return 1.0, 0, 0
    a, b = span
    survived = 0
    total = 0
    min_neighbor_trades = max(10, int(0.5 * base_trades))

    for pname, pval in sorted(spec.params.items()):
        delta = abs(pval) * PARAM_PERTURB_PCT if abs(pval) > 1e-9 else 0.1
        for mult in (-1.0, 1.0):
            total += 1
            np_dict = dict(spec.params)
            np_dict[pname] = pval + mult * delta
            nspec = spec.with_params(np_dict)
            tr = extract_trades(nspec, universe)
            if tr.filled_count < min_neighbor_trades or tr.unfillable_rate > MAX_UNFILLABLE_RATE:
                continue
            m0 = tr.abs_net_0m[:, a:b + 1] if board == "absolute" else tr.exc_net_0m[:, a:b + 1]
            m2 = tr.abs_net_2m[:, a:b + 1] if board == "absolute" else tr.exc_net_2m[:, a:b + 1]
            all_h_ok = True
            for col_idx in range(b - a + 1):
                c0 = m0[:, col_idx]
                c2 = m2[:, col_idx]
                mask0 = np.isfinite(c0)
                if not np.any(mask0):
                    all_h_ok = False
                    break
                mean0_h = float(np.mean(c0[mask0]))
                c2_cons = np.where(np.isfinite(c2[mask0]), c2[mask0], -COST_RATE)
                mean2_h = float(np.mean(c2_cons))
                if mean0_h <= 0.0 or mean2_h <= 0.0:
                    all_h_ok = False
                    break
            if all_h_ok:
                survived += 1
    return (survived / total if total > 0 else 1.0), survived, total


def _barrel_grade_and_score(
    *,
    floors_ok: bool,
    pf: float,
    cscv: float,
    param_surv: float,
    p_adj: float,
    delay_ret: float,
) -> tuple[int, float]:
    """Assign 1-5 barrel grade (all 5 metrics must clear tier) and 0-100 within-tier rank score."""
    if not floors_ok:
        return 0, 0.0
    grade = 0
    for g, min_pf, min_cscv, min_param, max_p, min_ret in GRADE_TABLE:
        if (
            pf >= min_pf
            and cscv >= min_cscv
            and param_surv >= min_param
            and p_adj <= max_p
            and delay_ret >= min_ret
        ):
            grade = g
            break
    if grade == 0:
        return 0, 0.0

    s_pf = min(1.0, max(0.0, (pf - 1.0) / 1.5))
    s_cscv = min(1.0, max(0.0, (cscv - 0.5) / 0.5))
    s_param = min(1.0, max(0.0, (param_surv - 0.5) / 0.5))
    s_p = min(1.0, max(0.0, -math.log10(max(1e-5, p_adj)) / 4.0))
    s_ret = min(1.0, max(0.0, delay_ret))
    rank_score = round(100.0 * (0.28 * s_pf + 0.22 * s_cscv + 0.18 * s_param + 0.18 * s_p + 0.14 * s_ret), 2)
    return grade, rank_score


def evaluate_locked_window_board(
    board: str,
    trades: ExtractedTrades,
    span: tuple[int, int],
    universe: VerifyUniverse,
    *,
    n_perm: int,
    n_eff: int,
    seed: int,
) -> dict[str, Any]:
    """Method A: zero-window-selection-bias evaluation strictly on ONE pre-locked span [a, b]."""
    a, b = span
    window_label = f"{HORIZONS[a]}..{HORIZONS[b]}"
    net_0m = trades.abs_net_0m if board == "absolute" else trades.exc_net_0m
    net_2m = trades.abs_net_2m if board == "absolute" else trades.exc_net_2m
    active_days = len(set(trades.dates))

    per_horizon: list[dict[str, Any]] = []
    for hi in range(a, b + 1):
        col0 = net_0m[:, hi] if len(net_0m) > 0 else np.array([])
        col2 = net_2m[:, hi] if len(net_2m) > 0 else np.array([])
        m0_mask = np.isfinite(col0)
        v0_h = col0[m0_mask]
        if len(v0_h) > 0:
            c2_cons = np.where(np.isfinite(col2[m0_mask]), col2[m0_mask], -COST_RATE)
            per_horizon.append({
                "horizon": HORIZONS[hi],
                "n_0m": int(len(v0_h)),
                "mean_0m_bp": round(float(np.mean(v0_h)) * 10000.0, 2),
                "mean_2m_bp": round(float(np.mean(c2_cons)) * 10000.0, 2),
                "win_rate": round(float(np.mean(v0_h > 0.0)), 4),
            })
        else:
            per_horizon.append({
                "horizon": HORIZONS[hi],
                "n_0m": 0, "mean_0m_bp": None, "mean_2m_bp": None, "win_rate": None,
            })

    if trades.filled_count == 0:
        return {
            "board": board, "locked_window": window_label, "locked_span_idx": [a, b],
            "n_triggers": trades.total_triggers, "n_trades": 0, "n_trades_with_label": 0,
            "active_days": 0, "unfillable_rate": round(trades.unfillable_rate, 4),
            "delay_fill_rate": 0.0, "mean_0m_bp": None, "mean_2m_bp": None,
            "delay_retention": 0.0, "profit_factor": 0.0, "win_rate": 0.0,
            "excl_top_sym_ok": False, "excl_top_sym_bp": None,
            "excl_top_day_ok": False, "excl_top_day_bp": None,
            "p_raw": 1.0, "p_adj": 1.0, "regime_breakdown": compute_regime_breakdown(np.array([]), []),
            "per_horizon": per_horizon,
        }

    sub0 = net_0m[:, a:b + 1]
    sub2 = net_2m[:, a:b + 1]
    fin0 = np.isfinite(sub0)
    sub2_cons = np.where(np.isfinite(sub2), sub2, -COST_RATE)
    sub2_cons = np.where(fin0, sub2_cons, np.nan)
    with np.errstate(invalid="ignore"):
        tr_0m = np.nanmean(sub0, axis=1)
        tr_2m_cons = np.nanmean(sub2_cons, axis=1)

    mask0 = np.isfinite(tr_0m)
    v0 = tr_0m[mask0]
    v2_cons = tr_2m_cons[mask0]
    n_cells_0 = int(np.sum(fin0))
    n_cells_2 = int(np.sum(fin0 & np.isfinite(sub2)))
    delay_fill_rate = float(n_cells_2 / max(1, n_cells_0))

    if len(v0) == 0:
        return {
            "board": board, "locked_window": window_label, "locked_span_idx": [a, b],
            "n_triggers": trades.total_triggers, "n_trades": trades.filled_count, "n_trades_with_label": 0,
            "active_days": active_days, "unfillable_rate": round(trades.unfillable_rate, 4),
            "delay_fill_rate": round(delay_fill_rate, 4), "mean_0m_bp": None, "mean_2m_bp": None,
            "delay_retention": 0.0, "profit_factor": 0.0, "win_rate": 0.0,
            "excl_top_sym_ok": False, "excl_top_sym_bp": None,
            "excl_top_day_ok": False, "excl_top_day_bp": None,
            "p_raw": 1.0, "p_adj": 1.0, "regime_breakdown": compute_regime_breakdown(tr_0m, trades.dates),
            "per_horizon": per_horizon,
        }

    mean0 = float(np.mean(v0))
    mean2 = float(np.mean(v2_cons))
    delay_ret = (mean2 / mean0) if mean0 > 1e-12 else 0.0
    pf = _profit_factor(v0)
    win_rate = float(np.mean(v0 > 0.0))
    ex_sym_ok, mean_ex_sym, ex_day_ok, mean_ex_day = _leave_one_out_checks(
        tr_0m, trades.symbols, trades.dates
    )
    p_raw = locked_window_permutation_pvalue(
        mean0, trades.dates, trades.minute_slots, trades.directions, span, universe, board,
        uses_options_pool=trades.uses_options_pool, n_perm=n_perm, seed=seed,
    )
    p_adj = min(1.0, 1.0 - (1.0 - p_raw) ** max(1, n_eff))

    return {
        "board": board,
        "locked_window": window_label,
        "locked_span_idx": [a, b],
        "n_triggers": trades.total_triggers,
        "n_trades": trades.filled_count,
        "n_trades_with_label": int(len(v0)),
        "active_days": active_days,
        "unfillable_rate": round(trades.unfillable_rate, 4),
        "delay_fill_rate": round(delay_fill_rate, 4),
        "mean_0m_bp": round(mean0 * 10000.0, 2),
        "mean_2m_bp": round(mean2 * 10000.0, 2),
        "delay_retention": round(delay_ret, 4),
        "profit_factor": round(pf, 3),
        "win_rate": round(win_rate, 4),
        "excl_top_sym_ok": ex_sym_ok,
        "excl_top_sym_bp": round(mean_ex_sym * 10000.0, 2),
        "excl_top_day_ok": ex_day_ok,
        "excl_top_day_bp": round(mean_ex_day * 10000.0, 2),
        "p_raw": round(p_raw, 5),
        "p_adj": round(p_adj, 5),
        "regime_breakdown": compute_regime_breakdown(tr_0m, trades.dates),
        "per_horizon": per_horizon,
    }


def _evaluate_one_board(
    board: str,
    spec: SignalSpec,
    trades: ExtractedTrades,
    universe: VerifyUniverse,
    *,
    band: str,
    n_perm: int,
    n_trials_correction: int,
    seed: int,
) -> dict[str, Any]:
    net_0m = trades.abs_net_0m if board == "absolute" else trades.exc_net_0m
    net_2m = trades.abs_net_2m if board == "absolute" else trades.exc_net_2m

    active_days = len(set(trades.dates))
    span, curve, _, exact_mean0 = find_best_plateau(net_0m, net_2m, band=band)
    fail_reasons: list[str] = []

    if trades.filled_count < MIN_TRADES:
        fail_reasons.append(f"trades<{MIN_TRADES} ({trades.filled_count})")
    if active_days < MIN_ACTIVE_DAYS:
        fail_reasons.append(f"active_days<{MIN_ACTIVE_DAYS} ({active_days})")
    if trades.unfillable_rate > MAX_UNFILLABLE_RATE:
        fail_reasons.append(f"unfillable>{MAX_UNFILLABLE_RATE:.0%} ({trades.unfillable_rate:.1%})")
    if span is None:
        fail_reasons.append(f"no_contiguous_positive_plateau_len>=2(band={band})")

    if span is None or trades.filled_count == 0:
        return {
            "board": board,
            "horizon_band": band,
            "grade_label": "dev_grade" if universe.split == "dev" else "sealed_grade",
            "grade": 0,
            "rank_score": 0.0,
            "n_triggers": trades.total_triggers,
            "n_trades": trades.filled_count,
            "active_days": active_days,
            "unfillable_rate": round(trades.unfillable_rate, 4),
            "delay_fill_rate": 0.0,
            "plateau_window": None,
            "plateau_span_idx": None,
            "mean_0m_bp": None,
            "mean_2m_bp": None,
            "delay_retention": 0.0,
            "profit_factor": 0.0,
            "win_rate": 0.0,
            "cscv_pos_share": 0.0,
            "param_survival": 0.0,
            "p_raw": 1.0,
            "p_adj": 1.0,
            "excl_top_sym_ok": False,
            "excl_top_day_ok": False,
            "regime_breakdown": compute_regime_breakdown(np.array([]), []),
            "fail_reasons": fail_reasons,
            "horizon_curve": curve,
        }

    a, b = span
    sub0 = net_0m[:, a:b + 1]
    sub2 = net_2m[:, a:b + 1]
    fin0 = np.isfinite(sub0)
    sub2_cons = np.where(np.isfinite(sub2), sub2, -COST_RATE)
    sub2_cons = np.where(fin0, sub2_cons, np.nan)
    with np.errstate(invalid="ignore"):
        tr_0m = np.nanmean(sub0, axis=1)
        tr_2m_cons = np.nanmean(sub2_cons, axis=1)
    mask0 = np.isfinite(tr_0m)
    v0 = tr_0m[mask0]
    v2_cons = tr_2m_cons[mask0]
    n_cells_0 = int(np.sum(fin0))
    n_cells_2 = int(np.sum(fin0 & np.isfinite(sub2)))
    delay_fill_rate = float(n_cells_2 / max(1, n_cells_0))

    mean0 = float(np.mean(v0)) if len(v0) > 0 else 0.0
    mean2 = float(np.mean(v2_cons)) if len(v2_cons) > 0 else 0.0
    delay_ret = (mean2 / mean0) if mean0 > 1e-12 else 0.0
    pf = _profit_factor(v0)
    win_rate = float(np.mean(v0 > 0.0)) if len(v0) > 0 else 0.0

    ex_sym_ok, mean_ex_sym, ex_day_ok, mean_ex_day = _leave_one_out_checks(
        tr_0m, trades.symbols, trades.dates
    )
    if mean0 <= 0.0:
        fail_reasons.append("mean_0m<=0")
    if mean2 <= 0.0:
        fail_reasons.append("mean_2m<=0")
    if delay_fill_rate < MIN_DELAY_FILL_RATE:
        fail_reasons.append(f"delay_fill_rate<{MIN_DELAY_FILL_RATE:.0%} ({delay_fill_rate:.1%})")
    if not ex_sym_ok:
        fail_reasons.append(f"excl_top_sym<=0 ({mean_ex_sym*10000:.1f}bp)")
    if not ex_day_ok:
        fail_reasons.append(f"excl_top_day<=0 ({mean_ex_day*10000:.1f}bp)")

    cscv_share = _compute_cscv_positive_share_leak_free(
        net_0m, net_2m, trades.dates, universe.date_to_block, eval_dates=universe.eval_dates, band=band
    )
    if cscv_share < 0.65:
        fail_reasons.append(f"cscv<65% ({cscv_share:.1%})")

    param_surv, surv_n, surv_tot = _param_neighborhood_survival(
        spec, universe, span, board, trades.filled_count
    )
    if param_surv < 0.70:
        fail_reasons.append(f"param_survival<70% ({param_surv:.1%})")

    p_raw = _same_slot_max_plateau_permutation_pvalue(
        exact_mean0, trades.dates, trades.minute_slots, trades.directions,
        span, universe, board, uses_options_pool=trades.uses_options_pool,
        band=band, n_perm=n_perm, seed=seed,
    )
    n_eff = max(1, int(n_trials_correction))
    p_adj = min(1.0, 1.0 - (1.0 - p_raw) ** n_eff)
    if p_adj > 0.10:
        fail_reasons.append(f"p_adj>0.10 ({p_adj:.4f}, raw={p_raw:.4f}, n_eff={n_eff})")
    if pf < 1.15:
        fail_reasons.append(f"pf<1.15 ({pf:.2f})")
    if delay_ret < 0.50:
        fail_reasons.append(f"delay_retention<50% ({delay_ret:.1%})")

    floors_ok = (len(fail_reasons) == 0)
    grade, rank_score = _barrel_grade_and_score(
        floors_ok=floors_ok, pf=pf, cscv=cscv_share, param_surv=param_surv,
        p_adj=p_adj, delay_ret=delay_ret,
    )

    return {
        "board": board,
        "horizon_band": band,
        "grade_label": "dev_grade" if universe.split == "dev" else "sealed_grade",
        "grade": grade,
        "rank_score": rank_score,
        "n_triggers": trades.total_triggers,
        "n_trades": trades.filled_count,
        "active_days": active_days,
        "unfillable_rate": round(trades.unfillable_rate, 4),
        "delay_fill_rate": round(delay_fill_rate, 4),
        "plateau_window": f"{HORIZONS[a]}..{HORIZONS[b]}",
        "plateau_span_idx": [a, b],
        "mean_0m_bp": round(mean0 * 10000.0, 2),
        "mean_2m_bp": round(mean2 * 10000.0, 2),
        "delay_retention": round(delay_ret, 4),
        "profit_factor": round(pf, 3),
        "win_rate": round(win_rate, 4),
        "cscv_pos_share": round(cscv_share, 4),
        "param_survival": round(param_surv, 4),
        "param_neighbors": f"{surv_n}/{surv_tot}",
        "p_raw": round(p_raw, 5),
        "p_adj": round(p_adj, 5),
        "n_trials_correction": n_eff,
        "excl_top_sym_ok": ex_sym_ok,
        "excl_top_sym_bp": round(mean_ex_sym * 10000.0, 2),
        "excl_top_day_ok": ex_day_ok,
        "excl_top_day_bp": round(mean_ex_day * 10000.0, 2),
        "regime_breakdown": compute_regime_breakdown(tr_0m, trades.dates),
        "fail_reasons": fail_reasons,
        "horizon_curve": curve,
    }


def _record_ledger(
    ledger_path: Path | None,
    spec: SignalSpec,
    split: str,
    abs_res: Mapping[str, Any],
    exc_res: Mapping[str, Any],
) -> int:
    if ledger_path is None:
        return 1
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    seen_keys: set[tuple[str, str]] = set()
    if ledger_path.is_file():
        for ln in ledger_path.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            try:
                rec = json.loads(ln)
                if rec.get("expr_hash"):
                    seen_keys.add((str(rec["expr_hash"]), str(rec.get("horizon_band", "all"))))
            except json.JSONDecodeError:
                continue

    eh = spec.expr_hash()
    band = resolve_horizon_band(spec)
    seen_keys.add((eh, band))
    entry = {
        "ts_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "signal_id": spec.signal_id,
        "expr_hash": eh,
        "sources": list(spec.sources),
        "horizon_band": band,
        "split": split,
        "n_trades": abs_res["n_trades"],
        "abs_grade": abs_res["grade"],
        "abs_p_raw": abs_res["p_raw"],
        "exc_grade": exc_res["grade"],
        "exc_p_raw": exc_res["p_raw"],
    }
    with ledger_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return len(seen_keys)


def count_ledger_hypotheses(ledger_path: Path | None) -> int:
    if ledger_path is None or not ledger_path.is_file():
        return 0
    seen: set[tuple[str, str]] = set()
    for ln in ledger_path.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        try:
            rec = json.loads(ln)
            if rec.get("expr_hash"):
                seen.add((str(rec["expr_hash"]), str(rec.get("horizon_band", "all"))))
        except json.JSONDecodeError:
            continue
    return len(seen)


def verify_signal(
    spec: SignalSpec,
    universe: VerifyUniverse,
    *,
    n_perm: int = DEFAULT_N_PERM,
    ledger_path: Path | None = DEFAULT_LEDGER_PATH,
    trial_count_override: int | None = None,
    seed: int = 42,
) -> dict[str, Any]:
    """Verify one SignalSpec on both absolute and excess boards within its pre-registered horizon band."""
    validate_signal_spec(spec)
    band = resolve_horizon_band(spec)
    trades = extract_trades(spec, universe)

    if trial_count_override is not None:
        n_eff = max(1, int(trial_count_override))
    else:
        prior = count_ledger_hypotheses(ledger_path)
        n_eff = max(1, prior + 1)

    abs_res = _evaluate_one_board(
        "absolute", spec, trades, universe,
        band=band, n_perm=n_perm, n_trials_correction=n_eff, seed=seed,
    )
    exc_res = _evaluate_one_board(
        "excess", spec, trades, universe,
        band=band, n_perm=n_perm, n_trials_correction=n_eff, seed=seed + 1,
    )
    _record_ledger(ledger_path, spec, universe.split, abs_res, exc_res)

    best_board = "absolute" if (
        (abs_res["grade"], abs_res["rank_score"]) >= (exc_res["grade"], exc_res["rank_score"])
    ) else "excess"
    best = abs_res if best_board == "absolute" else exc_res

    return {
        "signal_id": spec.signal_id,
        "name": spec.name,
        "sources": list(spec.sources),
        "horizon_band": band,
        "uses_options_pool": trades.uses_options_pool,
        "expr_hash": spec.expr_hash(),
        "split": universe.split,
        "grade_label": best["grade_label"],
        "best_board": best_board,
        "best_grade": best["grade"],
        "best_rank_score": best["rank_score"],
        "absolute": abs_res,
        "excess": exc_res,
        "spec": spec.to_dict(),
    }
