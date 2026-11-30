#!/usr/bin/env python3
"""Verify v2.1: Mechanically Enforced Verification Base for Sparse High-Win-Rate Signals.

Supports both:
  1. EOD Daily Track (`DailyBarV2` -> next-day open Triple-Barrier).
  2. Intraday Minute Track (`MinuteBarV2` -> true 1m path Triple-Barrier with session
     boundary checks, zero-volume/gap unfillability, +2m human reaction latency audit,
     same-symbol de-overlapping, day-clustered win rate, and independent LONG/SHORT verdicts).

All frozen constants here MUST match `docs/SIGNAL_EVAL_V2_CN.md` 1-to-1
(enforced by `custody/tests/test_signal_verify_v2_lint.py`).
"""
from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import random
import re
import statistics
from typing import Callable, Iterable, Sequence

# ---------------------------------------------------------------------------
# Frozen Constants (MUST match docs/SIGNAL_EVAL_V2_CN.md 1-to-1)
# ---------------------------------------------------------------------------
VERIFY_V2_VERSION = 'verify-v2.1'
MAX_DAILY_SIGNALS = 3
BARRIER_TP_ATR_MULT = 1.5
BARRIER_SL_ATR_MULT = 1.5
BARRIER_MAX_HOLD_DAYS = 3
MIN_STRONG_SIGNALS = 30
MIN_STRONG_DAYS = 15
WILSON_Z = 1.645
MIN_WILSON_LOWER_WINRATE = 0.52
MIN_DAY_WINRATE = 0.52
MIN_PAYOFF_RATIO = 0.75
MIN_NET_EXCESS_BP = 15.0
HUMAN_LATENCY_MIN = 2
MIN_HUMAN_NET_EXCESS_BP = 10.0
INTRADAY_SESSION_END_BUFFER_MIN = 15
MAX_ENTRY_GAP_ATR_MULT = 0.5
MAX_UNFILLABLE_RATE = 0.15
PERMUTATION_RUNS = 1000
MAX_PERMUTATION_PVALUE = 0.05
SHADOW_MIN_DAYS = 20
LIVE_DECAY_WINDOW_DAYS = 60
LIVE_DECAY_MIN_WINRATE = 0.50

MARKET_COST_BP_V2: dict[str, float] = {
    'US': 7.0,   # 5.0 base + 2.0 open slippage
    'HK': 12.0,  # 10.0 base + 2.0 open slippage
    'CN': 17.0,  # 15.0 base + 2.0 open slippage
}

# Trading sessions in HH:MM (start inclusive, end inclusive) per market
MARKET_SESSIONS: dict[str, tuple[tuple[int, int], ...]] = {
    'HK': ((9 * 60 + 30, 12 * 60), (13 * 60, 16 * 60)),
    'CN': ((9 * 60 + 30, 11 * 60 + 30), (13 * 60, 15 * 60)),
    'US': ((9 * 60 + 30, 16 * 60),),
}


class SplitLeakageError(RuntimeError):
    """Raised when training/validation code accesses Blind Holdout dates or re-runs Blind."""


class CausalityViolationError(RuntimeError):
    """Raised when data availability or prefix-truncation causality audit detects future leakage."""


# ---------------------------------------------------------------------------
# Data Contracts
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class DailyBarV2:
    day: str
    open: float
    high: float
    low: float
    close: float
    atr14_prev: float  # Strictly T-1 ATR14 (QFQ adjusted)
    volume: float = 1.0


@dataclass(frozen=True)
class MinuteBarV2:
    time_key: str      # 'YYYY-MM-DD HH:MM:SS' (bar end timestamp, QFQ adjusted)
    open: float
    high: float
    low: float
    close: float
    volume: float
    atr14_prev: float  # Strictly T-1 daily ATR14 (day < time_key[:10])

    @property
    def day(self) -> str:
        return self.time_key[:10]

    @property
    def minute_of_day(self) -> int:
        hh = int(self.time_key[11:13])
        mm = int(self.time_key[14:16])
        return hh * 60 + mm


@dataclass(frozen=True)
class SignalEventV2:
    day: str                # Signal emission trading day (YYYY-MM-DD)
    symbol: str
    side: int               # +1 = LONG, -1 = SHORT
    score: float            # Ranking strength (>0) used for Daily Top-K selection
    tier: str = 'STRONG'    # Only 'STRONG' enters primary V2 verification
    reason: str = ''
    time_key: str = ''      # Optional intraday emission timestamp 'YYYY-MM-DD HH:MM:SS'
    signal_close: float = 0.0  # Price at signal bar close (for gap check)
    data_ready_ts: str = '' # Earliest timestamp when underlying daily/option data was actually published
    is_expiry_eve: bool = False
    is_high_iv: bool = False
    regime: str = ''        # Optional market regime tag: 'UP' | 'DOWN' | 'RANGE'


@dataclass(frozen=True)
class BarrierOutcome:
    event: SignalEventV2
    entry_day: str
    entry_ts: str
    entry_price: float
    exit_day: str
    exit_ts: str
    exit_price: float
    hit: str                # 'TP' | 'SL' | 'TIME' | 'UNFILLABLE'
    gross_ret: float
    net_ret: float
    max_adverse_ret: float  # Worst adverse excursion during hold (<= 0.0)
    human_net_ret: float | None = None  # Net return if entered after HUMAN_LATENCY_MIN delay
    unfillable_reason: str = ''


@dataclass(frozen=True)
class SplitSpec:
    train_start: str
    train_end: str
    val_start: str
    val_end: str
    blind_start: str
    blind_end: str

    def __post_init__(self) -> None:
        if not (
            self.train_start <= self.train_end
            < self.val_start <= self.val_end
            < self.blind_start <= self.blind_end
        ):
            raise SplitLeakageError(
                f'Overlapping or unordered splits: train={self.train_start}..{self.train_end}, '
                f'val={self.val_start}..{self.val_end}, blind={self.blind_start}..{self.blind_end}'
            )

    def split_hash(self) -> str:
        payload = (
            f'{self.train_start}|{self.train_end}|'
            f'{self.val_start}|{self.val_end}|'
            f'{self.blind_start}|{self.blind_end}'
        )
        return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]

    def assert_no_blind_access(self, stage: str, dates: Iterable[str]) -> None:
        """Mechanically block ANY non-blind stage from touching Blind Holdout dates."""
        st = stage.lower().strip()
        if st not in ('blind', 'blind-once', 'blind_holdout'):
            leaked = [d for d in dates if d >= self.blind_start]
            if leaked:
                raise SplitLeakageError(
                    f'Stage {stage!r} attempted to access {len(leaked)} Blind Holdout date(s) '
                    f'(earliest={min(leaked)}, blind_start={self.blind_start}). '
                    'Fix: only `blind` / `blind-once` may read dates >= blind_start.'
                )


# Frozen HK Three-Regime Split (UP + DOWN + RANGE in both Train and Blind)
HK_V21_SPLIT = SplitSpec(
    train_start='2025-11-25',
    train_end='2026-04-30',
    val_start='2026-05-01',
    val_end='2026-05-29',
    blind_start='2026-06-01',
    blind_end='2026-09-23',
)


# ---------------------------------------------------------------------------
# V2-G3: Append-Only Trial Ledger & Multiple-Testing Penalty
# ---------------------------------------------------------------------------
def multiple_testing_z_penalty(n_trials: int) -> float:
    n = max(1, int(n_trials))
    if n == 1:
        return 0.0
    return math.sqrt(2.0 * math.log(float(n)))


def adjusted_wilson_z(n_trials: int) -> float:
    return WILSON_Z + 0.25 * multiple_testing_z_penalty(n_trials)


def record_trial(
    ledger_path: Path,
    *,
    run_id: str,
    stage: str,
    split_hash: str,
    n_candidates_tested: int,
    description: str,
) -> int:
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    prev_total = 0
    if ledger_path.is_file():
        for line in ledger_path.read_text(encoding='utf-8').splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get('split_hash') == split_hash:
                prev_total += int(row.get('n_candidates_tested', 0))
    new_total = prev_total + max(1, int(n_candidates_tested))
    entry = {
        'run_id': run_id,
        'stage': stage,
        'split_hash': split_hash,
        'n_candidates_tested': max(1, int(n_candidates_tested)),
        'cumulative_trials': new_total,
        'description': description,
    }
    with ledger_path.open('a', encoding='utf-8') as f:
        f.write(json.dumps(entry, ensure_ascii=False) + '\n')
    return new_total


def assert_blind_one_shot(blind_lock_path: Path, split_hash: str) -> None:
    if blind_lock_path.is_file():
        existing = json.loads(blind_lock_path.read_text(encoding='utf-8'))
        if existing.get('split_hash') == split_hash:
            raise SplitLeakageError(
                f'Blind Holdout already consumed for split_hash={split_hash} at {blind_lock_path}. '
                'Fix: do not re-tune on Blind; advance to a new pre-registered out-of-sample window.'
            )


def write_blind_lock(blind_lock_path: Path, split_hash: str, summary: dict) -> None:
    assert_blind_one_shot(blind_lock_path, split_hash)
    blind_lock_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {'split_hash': split_hash, 'version': VERIFY_V2_VERSION, 'summary': summary}
    blind_lock_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding='utf-8')


# ---------------------------------------------------------------------------
# V2-G1: Data Availability Lag, Prefix Causality Audit & Static AST Lint
# ---------------------------------------------------------------------------
def assert_data_availability(events: Sequence[SignalEventV2]) -> None:
    """Ensure no signal uses daily/option data before its real publication timestamp."""
    for ev in events:
        if ev.data_ready_ts:
            sig_ts = ev.time_key if ev.time_key else f'{ev.day} 16:00:00'
            if ev.data_ready_ts > sig_ts:
                raise CausalityViolationError(
                    f'Data availability violation on {ev.symbol} at {sig_ts}: '
                    f'data_ready_ts={ev.data_ready_ts} > signal_ts={sig_ts}. '
                    'Fix: EOD HKEX option data published on evening of D can only be used on D+1 >= 09:30.'
                )


def audit_prefix_causality(
    signal_fn: Callable[[str], Sequence[SignalEventV2]],
    full_events: Sequence[SignalEventV2],
    cut_days: Sequence[str],
) -> dict:
    if not cut_days:
        return {'status': 'SKIPPED', 'detail': 'No cut_days provided'}
    comparisons = 0
    for cut in cut_days:
        pref_events = list(signal_fn(cut))
        full_prefix = [e for e in full_events if e.day <= cut]
        pref_keys = [(e.day, e.time_key, e.symbol, e.side, round(e.score, 6), e.tier) for e in pref_events]
        full_keys = [(e.day, e.time_key, e.symbol, e.side, round(e.score, 6), e.tier) for e in full_prefix]
        comparisons += max(len(pref_keys), len(full_keys), 1)
        if pref_keys != full_keys:
            return {
                'status': 'FAIL',
                'detail': f'Prefix mismatch at cut={cut}: prefix={len(pref_keys)} vs full={len(full_keys)}',
            }
    return {
        'status': 'PASS',
        'detail': f'Prefix invariance verified across {len(cut_days)} cut_days ({comparisons} checks)',
    }


def lint_source_for_leakage(source_code: str, filename: str = '<memory>') -> list[str]:
    """Static AST lint catching lookahead / blind-leakage mistakes in signal code."""
    violations: list[str] = []
    tree = ast.parse(source_code, filename=filename)

    for node in ast.walk(tree):
        # Rule V2-L1: forbid .shift(-k) and .shift(periods=-k)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == 'shift':
                shift_args = list(node.args[:1]) + [
                    kw.value for kw in node.keywords if kw.arg == 'periods'
                ]
                for arg in shift_args:
                    if isinstance(arg, ast.UnaryOp) and isinstance(arg.op, ast.USub):
                        if isinstance(arg.operand, ast.Constant) and isinstance(arg.operand.value, (int, float)):
                            violations.append(
                                f'{filename}:{node.lineno} [V2-L1] Forbidden negative .shift(-{arg.operand.value}) '
                                '(future lookahead). Fix: use strictly causal past lags .shift(+k).'
                            )

        # Rule V2-L2: forbid referencing blind split inside any training/tuning/search function
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            lname = node.name.lower()
            if any(
                lname.startswith(p)
                for p in ('train', 'fit', 'optimize', 'tune', 'select', 'search', 'grid', 'sweep', 'cv_')
            ):
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                        if sub.value.lower() in ('blind', 'blind_start', 'blind_end', 'holdout'):
                            violations.append(
                                f'{filename}:{sub.lineno} [V2-L2] Training/tuning function `{node.name}` '
                                f'references `{sub.value}`. Fix: keep Blind Holdout strictly isolated in one-shot blind evaluator.'
                            )
                    elif isinstance(sub, ast.Attribute) and sub.attr.lower() in ('blind_start', 'blind_end'):
                        violations.append(
                            f'{filename}:{sub.lineno} [V2-L2] Training/tuning function `{node.name}` '
                            f'accesses `.{sub.attr}`. Fix: use only `train_*` and `val_*` boundaries during tuning.'
                        )
            # Rule V2-L3: forbid forward bar indexing `bars[i + 1]` or `bars[1 + i]` inside feature builders
            if any(lname.startswith(p) for p in ('compute_feature', 'build_feature', 'extract_feature')):
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Subscript) and isinstance(sub.slice, ast.BinOp) and isinstance(sub.slice.op, ast.Add):
                        for side_node in (sub.slice.left, sub.slice.right):
                            if isinstance(side_node, ast.Constant) and isinstance(side_node.value, int) and side_node.value > 0:
                                violations.append(
                                    f'{filename}:{sub.lineno} [V2-L3] Feature function `{node.name}` uses positive forward offset '
                                    f'`[+ {side_node.value}]`. Fix: only reference causal indices `<= i`.'
                                )
                                break

    # Rule V2-L4: strict whole-file guards for any `*_strategy.py` policy file
    if Path(filename).name.endswith('_strategy.py'):
        _ticker_re = re.compile(r'\b(?:HK\.\d{5}|SH\.\d{6}|SZ\.\d{6})\b')
        _date_re = re.compile(r'\b202\d-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])\b')
        for node in ast.walk(tree):
            # V2-L4a: forbid blind/holdout references anywhere in strategy file
            if isinstance(node, ast.Attribute) and node.attr.lower() in ('blind_start', 'blind_end'):
                violations.append(
                    f'{filename}:{node.lineno} [V2-L4] Strategy file accesses `.{node.attr}`. '
                    'Fix: remove all Blind Holdout references from strategy code.'
                )
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                low = node.value.lower()
                if low in ('blind', 'blind_start', 'blind_end', 'holdout'):
                    violations.append(
                        f'{filename}:{node.lineno} [V2-L4] Strategy file references `{node.value}`. '
                        'Fix: keep Blind Holdout strictly isolated outside strategy code.'
                    )
            # V2-L4b: forbid negative np.roll(..., -k) lookahead
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'roll':
                roll_args = list(node.args[1:2]) + [kw.value for kw in node.keywords if kw.arg == 'shift']
                for arg in roll_args:
                    if isinstance(arg, ast.UnaryOp) and isinstance(arg.op, ast.USub):
                        if isinstance(arg.operand, ast.Constant) and isinstance(arg.operand.value, (int, float)):
                            violations.append(
                                f'{filename}:{node.lineno} [V2-L4] Forbidden negative np.roll(-{arg.operand.value}) '
                                '(future lookahead). Fix: only shift backward with positive lags or causal rolling windows.'
                            )
            # V2-L4c: forbid hardcoded tickers or calendar dates inside strategy functions
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                doc_node = (
                    node.body[0].value
                    if (node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant))
                    else None
                )
                for sub in ast.walk(node):
                    if sub is doc_node:
                        continue
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                        if _ticker_re.search(sub.value):
                            violations.append(
                                f'{filename}:{sub.lineno} [V2-L4] Hardcoded ticker `{sub.value}` in `{node.name}`. '
                                'Fix: use general cross-sectional/feature rules instead of cherry-picking symbols.'
                            )
                        if _date_re.search(sub.value):
                            violations.append(
                                f'{filename}:{sub.lineno} [V2-L4] Hardcoded date `{sub.value}` in `{node.name}`. '
                                'Fix: do not hardcode calendar dates or exclude specific historical windows.'
                            )
    return violations


# ---------------------------------------------------------------------------
# Session Helpers & Daily Top-K Selection
# ---------------------------------------------------------------------------
def _session_index(minute_of_day: int, market: str) -> int | None:
    sessions = MARKET_SESSIONS.get(market.upper(), MARKET_SESSIONS['HK'])
    for idx, (s_start, s_end) in enumerate(sessions):
        if s_start <= minute_of_day <= s_end:
            return idx
    return None


def _minutes_until_session_end(minute_of_day: int, market: str) -> int:
    sessions = MARKET_SESSIONS.get(market.upper(), MARKET_SESSIONS['HK'])
    for s_start, s_end in sessions:
        if s_start <= minute_of_day <= s_end:
            return s_end - minute_of_day
    return -1


def select_daily_top_k(
    events: Sequence[SignalEventV2],
    *,
    max_daily: int = MAX_DAILY_SIGNALS,
    only_strong: bool = True,
) -> list[SignalEventV2]:
    """Keep at most `max_daily` highest-score STRONG signals per trading day (0-signal days allowed)."""
    by_day: dict[str, list[SignalEventV2]] = defaultdict(list)
    for ev in events:
        if only_strong and ev.tier != 'STRONG':
            continue
        if ev.side not in (-1, 1):
            continue
        by_day[ev.day].append(ev)

    kept: list[SignalEventV2] = []
    for day in sorted(by_day):
        best_by_sym: dict[str, SignalEventV2] = {}
        for ev in by_day[day]:
            cur = best_by_sym.get(ev.symbol)
            if cur is None or abs(ev.score) > abs(cur.score):
                best_by_sym[ev.symbol] = ev
        ranked = sorted(best_by_sym.values(), key=lambda e: (-abs(e.score), e.symbol))
        kept.extend(ranked[:max_daily])
    return kept


# ---------------------------------------------------------------------------
# V2-G5 / V2-G8: Daily & Intraday 1m Triple-Barrier Evaluators
# ---------------------------------------------------------------------------
def evaluate_triple_barrier(
    event: SignalEventV2,
    bars_by_day: Sequence[DailyBarV2],
    *,
    cost_bp: float,
    tp_mult: float = BARRIER_TP_ATR_MULT,
    sl_mult: float = BARRIER_SL_ATR_MULT,
    max_hold_days: int = BARRIER_MAX_HOLD_DAYS,
) -> BarrierOutcome | None:
    """Honest next-day-open Triple-Barrier evaluation for EOD daily signals."""
    idx = None
    for i, b in enumerate(bars_by_day):
        if b.day == event.day:
            idx = i
            break
    if idx is None or idx + 1 >= len(bars_by_day):
        return None

    sig_bar = bars_by_day[idx]
    entry_bar = bars_by_day[idx + 1]
    entry_px = entry_bar.open
    atr = entry_bar.atr14_prev
    if entry_px <= 0.0 or atr <= 0.0:
        return None

    if entry_bar.volume <= 0.0:
        return BarrierOutcome(
            event=event, entry_day=entry_bar.day, entry_ts=f'{entry_bar.day} 09:30:00',
            entry_price=entry_px, exit_day=entry_bar.day, exit_ts=f'{entry_bar.day} 09:30:00',
            exit_price=entry_px, hit='UNFILLABLE', gross_ret=0.0, net_ret=0.0,
            max_adverse_ret=0.0, unfillable_reason='zero_volume_or_halted',
        )

    ref_close = event.signal_close if event.signal_close > 0 else sig_bar.close
    if ref_close > 0 and event.side * (entry_px - ref_close) > MAX_ENTRY_GAP_ATR_MULT * atr * 2.0:
        # For overnight EOD signals allow up to 1.0 ATR overnight gap; beyond that mark unfillable
        return BarrierOutcome(
            event=event, entry_day=entry_bar.day, entry_ts=f'{entry_bar.day} 09:30:00',
            entry_price=entry_px, exit_day=entry_bar.day, exit_ts=f'{entry_bar.day} 09:30:00',
            exit_price=entry_px, hit='UNFILLABLE', gross_ret=0.0, net_ret=0.0,
            max_adverse_ret=0.0, unfillable_reason='excessive_overnight_gap',
        )

    tp_px = entry_px + event.side * tp_mult * atr
    sl_px = entry_px - event.side * sl_mult * atr

    hit = 'TIME'
    exit_px = entry_bar.close
    exit_day = entry_bar.day
    worst_adverse = 0.0

    end_idx = min(len(bars_by_day) - 1, idx + max_hold_days)
    for j in range(idx + 1, end_idx + 1):
        b = bars_by_day[j]
        exit_day = b.day
        exit_px = b.close
        if event.side > 0:
            worst_adverse = min(worst_adverse, (b.low / entry_px) - 1.0)
            if b.open <= sl_px:
                hit, exit_px = 'SL', b.open
                break
            if b.open >= tp_px:
                hit, exit_px = 'TP', b.open
                break
            if b.low <= sl_px:
                hit, exit_px = 'SL', sl_px
                break
            if b.high >= tp_px:
                hit, exit_px = 'TP', tp_px
                break
        else:
            worst_adverse = min(worst_adverse, 1.0 - (b.high / entry_px))
            if b.open >= sl_px:
                hit, exit_px = 'SL', b.open
                break
            if b.open <= tp_px:
                hit, exit_px = 'TP', b.open
                break
            if b.high >= sl_px:
                hit, exit_px = 'SL', sl_px
                break
            if b.low <= tp_px:
                hit, exit_px = 'TP', tp_px
                break

    gross_ret = event.side * (exit_px / entry_px - 1.0)
    net_ret = gross_ret - (cost_bp / 10000.0)
    return BarrierOutcome(
        event=event,
        entry_day=entry_bar.day,
        entry_ts=f'{entry_bar.day} 09:30:00',
        entry_price=entry_px,
        exit_day=exit_day,
        exit_ts=f'{exit_day} 16:00:00',
        exit_price=exit_px,
        hit=hit,
        gross_ret=gross_ret,
        net_ret=net_ret,
        max_adverse_ret=worst_adverse,
        human_net_ret=net_ret,
    )


def _walk_intraday_barrier(
    event: SignalEventV2,
    minute_bars: Sequence[MinuteBarV2],
    entry_idx: int,
    *,
    cost_bp: float,
    tp_mult: float,
    sl_mult: float,
    max_hold_days: int,
) -> tuple[str, str, str, float, float, float, float]:
    """Walk strictly forward along 1m bars starting at `entry_idx`."""
    entry_bar = minute_bars[entry_idx]
    entry_px = entry_bar.open
    atr = entry_bar.atr14_prev
    tp_px = entry_px + event.side * tp_mult * atr
    sl_px = entry_px - event.side * sl_mult * atr

    hit = 'TIME'
    exit_px = entry_bar.close
    exit_day = entry_bar.day
    exit_ts = entry_bar.time_key
    worst_adverse = 0.0
    seen_days = [entry_bar.day]

    for j in range(entry_idx, len(minute_bars)):
        b = minute_bars[j]
        if b.day != seen_days[-1]:
            if len(seen_days) >= max_hold_days:
                break
            seen_days.append(b.day)
        exit_day = b.day
        exit_ts = b.time_key
        exit_px = b.close
        if event.side > 0:
            worst_adverse = min(worst_adverse, (b.low / entry_px) - 1.0)
            if b.open <= sl_px:
                hit, exit_px = 'SL', b.open
                break
            if b.open >= tp_px:
                hit, exit_px = 'TP', b.open
                break
            if b.low <= sl_px:
                hit, exit_px = 'SL', sl_px
                break
            if b.high >= tp_px:
                hit, exit_px = 'TP', tp_px
                break
        else:
            worst_adverse = min(worst_adverse, 1.0 - (b.high / entry_px))
            if b.open >= sl_px:
                hit, exit_px = 'SL', b.open
                break
            if b.open <= tp_px:
                hit, exit_px = 'TP', b.open
                break
            if b.high >= sl_px:
                hit, exit_px = 'SL', sl_px
                break
            if b.low <= tp_px:
                hit, exit_px = 'TP', tp_px
                break

    gross_ret = event.side * (exit_px / entry_px - 1.0)
    net_ret = gross_ret - (cost_bp / 10000.0)
    return hit, exit_day, exit_ts, exit_px, gross_ret, net_ret, worst_adverse


def evaluate_intraday_triple_barrier(
    event: SignalEventV2,
    minute_bars: Sequence[MinuteBarV2],
    *,
    market: str,
    cost_bp: float,
    tp_mult: float = BARRIER_TP_ATR_MULT,
    sl_mult: float = BARRIER_SL_ATR_MULT,
    max_hold_days: int = BARRIER_MAX_HOLD_DAYS,
    human_latency_min: int = HUMAN_LATENCY_MIN,
) -> BarrierOutcome | None:
    """Honest intraday 1m-path Triple-Barrier with session, fillability & human-latency audit."""
    if not event.time_key:
        return None
    sig_ts = event.time_key
    sig_day = sig_ts[:10]
    sig_min = int(sig_ts[11:13]) * 60 + int(sig_ts[14:16])
    sig_sess = _session_index(sig_min, market)
    rem_min = _minutes_until_session_end(sig_min, market)

    if sig_sess is None or rem_min < INTRADAY_SESSION_END_BUFFER_MIN:
        return BarrierOutcome(
            event=event, entry_day=sig_day, entry_ts=sig_ts, entry_price=0.0,
            exit_day=sig_day, exit_ts=sig_ts, exit_price=0.0,
            hit='UNFILLABLE', gross_ret=0.0, net_ret=0.0, max_adverse_ret=0.0,
            unfillable_reason='session_end_buffer_or_closed',
        )

    # Find first 1m bar strictly after sig_ts on the same day & same session (within <= 2m, else halted!)
    entry_idx = None
    for i, b in enumerate(minute_bars):
        if b.time_key > sig_ts:
            if (
                b.day == sig_day
                and _session_index(b.minute_of_day, market) == sig_sess
                and (b.minute_of_day - sig_min) <= 2
            ):
                entry_idx = i
            break

    if entry_idx is None:
        return BarrierOutcome(
            event=event, entry_day=sig_day, entry_ts=sig_ts, entry_price=0.0,
            exit_day=sig_day, exit_ts=sig_ts, exit_price=0.0,
            hit='UNFILLABLE', gross_ret=0.0, net_ret=0.0, max_adverse_ret=0.0,
            unfillable_reason='no_immediate_next_bar_or_halted',
        )

    eb = minute_bars[entry_idx]
    if eb.volume <= 0.0 or eb.open <= 0.0 or eb.atr14_prev <= 0.0:
        return BarrierOutcome(
            event=event, entry_day=eb.day, entry_ts=eb.time_key, entry_price=eb.open,
            exit_day=eb.day, exit_ts=eb.time_key, exit_price=eb.open,
            hit='UNFILLABLE', gross_ret=0.0, net_ret=0.0, max_adverse_ret=0.0,
            unfillable_reason='zero_volume_or_halted',
        )

    if event.signal_close > 0.0 and event.side * (eb.open - event.signal_close) > MAX_ENTRY_GAP_ATR_MULT * eb.atr14_prev:
        return BarrierOutcome(
            event=event, entry_day=eb.day, entry_ts=eb.time_key, entry_price=eb.open,
            exit_day=eb.day, exit_ts=eb.time_key, exit_price=eb.open,
            hit='UNFILLABLE', gross_ret=0.0, net_ret=0.0, max_adverse_ret=0.0,
            unfillable_reason='excessive_intraday_gap',
        )

    hit, exit_day, exit_ts, exit_px, gross_ret, net_ret, mae = _walk_intraday_barrier(
        event, minute_bars, entry_idx,
        cost_bp=cost_bp, tp_mult=tp_mult, sl_mult=sl_mult, max_hold_days=max_hold_days,
    )

    # Human-latency (+2m) track: strictly anchored to entry_bar.minute_of_day + human_latency_min
    human_net = None
    target_min = eb.minute_of_day + human_latency_min
    for hi_idx in range(entry_idx + 1, len(minute_bars)):
        hb = minute_bars[hi_idx]
        if hb.day != sig_day or _session_index(hb.minute_of_day, market) != sig_sess:
            break
        if hb.minute_of_day >= target_min:
            if hb.volume > 0.0 and hb.open > 0.0 and (hb.minute_of_day - target_min) <= 2:
                _, _, _, _, _, h_net, _ = _walk_intraday_barrier(
                    event, minute_bars, hi_idx,
                    cost_bp=cost_bp, tp_mult=tp_mult, sl_mult=sl_mult, max_hold_days=max_hold_days,
                )
                human_net = h_net
            break

    return BarrierOutcome(
        event=event,
        entry_day=eb.day,
        entry_ts=eb.time_key,
        entry_price=eb.open,
        exit_day=exit_day,
        exit_ts=exit_ts,
        exit_price=exit_px,
        hit=hit,
        gross_ret=gross_ret,
        net_ret=net_ret,
        max_adverse_ret=mae,
        human_net_ret=human_net,
    )


def wilson_lower_bound(wins: int, n: int, z: float = WILSON_Z) -> float:
    if n <= 0:
        return 0.0
    p = wins / n
    denom = 1.0 + (z * z) / n
    center = p + (z * z) / (2.0 * n)
    margin = z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * n)) / n)
    return max(0.0, (center - margin) / denom)


# ---------------------------------------------------------------------------
# Full Verify v2.1 Scorecard & Verdict (Daily OR Intraday 1m)
# ---------------------------------------------------------------------------
def _deoverlap_outcomes(raw_outcomes: Sequence[BarrierOutcome]) -> list[BarrierOutcome]:
    """Suppress overlapping same-symbol, same-side signals while prior trade is still open."""
    ordered = sorted(raw_outcomes, key=lambda o: (o.entry_ts, o.event.symbol))
    last_exit_ts: dict[tuple[str, int], str] = {}
    kept: list[BarrierOutcome] = []
    for o in ordered:
        if o.hit == 'UNFILLABLE':
            kept.append(o)
            continue
        key = (o.event.symbol, o.event.side)
        prev_exit = last_exit_ts.get(key)
        if prev_exit is not None and o.entry_ts <= prev_exit:
            continue
        last_exit_ts[key] = o.exit_ts
        kept.append(o)
    return kept


def _score_subset(
    filled: Sequence[BarrierOutcome],
    *,
    n_trials: int,
    unfillable_count: int = 0,
) -> dict:
    n = len(filled)
    tot_attempted = n + unfillable_count
    unfill_rate = (unfillable_count / tot_attempted) if tot_attempted > 0 else 0.0
    if n == 0:
        return {
            'n': 0, 'days': 0, 'win_rate': 0.0, 'wilson_lb': 0.0,
            'day_win_rate': 0.0, 'payoff_ratio': 0.0, 'mean_net_bp': 0.0,
            'median_mae_pct': 0.0, 'human_win_rate': 0.0, 'human_net_bp': 0.0,
            'unfillable_rate': round(unfill_rate, 4),
        }
    wins = sum(1 for o in filled if o.net_ret > 0.0)
    eff_z = adjusted_wilson_z(n_trials)
    w_lb = wilson_lower_bound(wins, n, z=eff_z)

    # Day-clustered win rate (collapse same-day signals into 1 daily observation)
    by_day: dict[str, list[float]] = defaultdict(list)
    for o in filled:
        by_day[o.event.day].append(o.net_ret)
    day_means = [statistics.mean(v) for v in by_day.values()]
    day_wr = sum(1 for m in day_means if m > 0.0) / len(day_means)

    pos = [o.net_ret for o in filled if o.net_ret > 0.0]
    neg = [-o.net_ret for o in filled if o.net_ret < 0.0]
    avg_w = statistics.mean(pos) if pos else 0.0
    avg_l = statistics.mean(neg) if neg else 0.0
    payoff = (avg_w / avg_l) if avg_l > 1e-12 else (99.0 if avg_w > 0 else 0.0)
    mean_bp = statistics.mean(o.net_ret for o in filled) * 10000.0
    med_mae = statistics.median(o.max_adverse_ret for o in filled) * 100.0

    h_vals = [o.human_net_ret for o in filled if o.human_net_ret is not None]
    h_missing = n - len(h_vals)
    h_unfill_rate = (unfillable_count + h_missing) / tot_attempted if tot_attempted > 0 else 0.0
    h_wr = (sum(1 for x in h_vals if x > 0.0) / len(h_vals)) if h_vals else 0.0
    h_bp = (statistics.mean(h_vals) * 10000.0) if h_vals else 0.0

    return {
        'n': n,
        'days': len(by_day),
        'win_rate': round(wins / n, 4),
        'wilson_lb': round(w_lb, 4),
        'effective_z': round(eff_z, 3),
        'day_win_rate': round(day_wr, 4),
        'payoff_ratio': round(payoff, 3),
        'mean_net_bp': round(mean_bp, 1),
        'median_mae_pct': round(med_mae, 2),
        'human_win_rate': round(h_wr, 4),
        'human_net_bp': round(h_bp, 1),
        'human_unfillable_rate': round(h_unfill_rate, 4),
        'unfillable_rate': round(unfill_rate, 4),
    }


def evaluate_verify_v2(
    events: Sequence[SignalEventV2],
    bars_by_symbol: dict[str, Sequence[DailyBarV2]],
    *,
    minute_bars_by_symbol: dict[str, Sequence[MinuteBarV2]] | None = None,
    market: str = 'HK',
    n_trials: int = 1,
    causality_audit: dict | None = None,
    is_oos: bool = False,
    permutation_runs: int = PERMUTATION_RUNS,
    seed: int = 20261127,
) -> dict:
    """Run full V2-G1..V2-G8 verification on candidate signals (daily or intraday 1m)."""
    assert_data_availability(events)
    cost_bp = MARKET_COST_BP_V2.get(market.upper(), 12.0)

    # Strictly causal chronological selection + de-overlapping (NO intraday lookahead,
    # NO overlap starvation of daily Top-K quota):
    # - Intraday events (`time_key != ''`): chronological first-come-first-served (within the
    #   same `time_key`, ranked by `-abs(score)`).
    # - EOD events (`time_key == ''`): simultaneous at EOD, ranked by `-abs(score)`.
    strong_events = [e for e in events if e.tier == 'STRONG' and e.side in (-1, 1)]
    ordered_events = sorted(
        strong_events,
        key=lambda e: (e.day, e.time_key, -abs(e.score), e.symbol),
    )

    last_exit_ts: dict[tuple[str, int], str] = {}
    daily_emitted_count: dict[str, int] = defaultdict(int)
    daily_seen_sym: set[tuple[str, str]] = set()
    selected: list[SignalEventV2] = []
    unfillable: list[BarrierOutcome] = []
    outcomes: list[BarrierOutcome] = []

    for ev in ordered_events:
        if daily_emitted_count[ev.day] >= MAX_DAILY_SIGNALS:
            continue
        if (ev.day, ev.symbol) in daily_seen_sym:
            continue
        sig_ts = ev.time_key if ev.time_key else f'{ev.day} 16:00:00'
        prev_exit = last_exit_ts.get((ev.symbol, ev.side))
        if prev_exit is not None and sig_ts <= prev_exit:
            continue

        if minute_bars_by_symbol is not None and ev.time_key:
            mb = minute_bars_by_symbol.get(ev.symbol)
            if not mb:
                res: BarrierOutcome | None = BarrierOutcome(
                    event=ev,
                    entry_day=ev.day,
                    entry_ts=sig_ts,
                    entry_price=0.0,
                    exit_day=ev.day,
                    exit_ts=sig_ts,
                    exit_price=0.0,
                    hit='UNFILLABLE',
                    gross_ret=0.0,
                    net_ret=0.0,
                    max_adverse_ret=0.0,
                    unfillable_reason='missing_bars',
                )
            else:
                res = evaluate_intraday_triple_barrier(ev, mb, market=market, cost_bp=cost_bp)
        else:
            sb = bars_by_symbol.get(ev.symbol)
            if not sb:
                res = BarrierOutcome(
                    event=ev,
                    entry_day=ev.day,
                    entry_ts=sig_ts,
                    entry_price=0.0,
                    exit_day=ev.day,
                    exit_ts=sig_ts,
                    exit_price=0.0,
                    hit='UNFILLABLE',
                    gross_ret=0.0,
                    net_ret=0.0,
                    max_adverse_ret=0.0,
                    unfillable_reason='missing_bars',
                )
            else:
                res = evaluate_triple_barrier(ev, sb, cost_bp=cost_bp)
        if res is None:
            continue

        daily_seen_sym.add((ev.day, ev.symbol))
        daily_emitted_count[ev.day] += 1
        selected.append(ev)
        if res.hit == 'UNFILLABLE':
            unfillable.append(res)
        else:
            last_exit_ts[(ev.symbol, ev.side)] = res.exit_ts
            outcomes.append(res)

    sc_all = _score_subset(outcomes, n_trials=n_trials, unfillable_count=len(unfillable))
    n = sc_all['n']
    n_days = sc_all['days']
    active_days = sorted({o.event.day for o in outcomes})

    # V2-G6: Matched-Resolution Same-Timestamp, Same-Pool, Same-Count Permutation Test
    # Intraday signals MUST be permuted against intraday outcomes at the exact same `(time_key, side)`!
    pool_rets_by_key: dict[tuple[str, str, int], list[float]] = defaultdict(list)
    counts_by_key: dict[tuple[str, str, int], int] = defaultdict(int)
    for o in outcomes:
        tk = o.event.time_key if (minute_bars_by_symbol is not None and o.event.time_key) else ''
        counts_by_key[(o.event.day, tk, o.event.side)] += 1

    for (day, tk, side) in counts_by_key:
        if tk and minute_bars_by_symbol is not None:
            for sym, mb in minute_bars_by_symbol.items():
                dummy = SignalEventV2(day=day, time_key=tk, symbol=sym, side=side, score=1.0, tier='STRONG')
                bo = evaluate_intraday_triple_barrier(dummy, mb, market=market, cost_bp=cost_bp)
                if bo is not None and bo.hit != 'UNFILLABLE':
                    pool_rets_by_key[(day, tk, side)].append(bo.net_ret)
        else:
            for sym, sb in bars_by_symbol.items():
                dummy = SignalEventV2(day=day, symbol=sym, side=side, score=1.0, tier='STRONG')
                bo = evaluate_triple_barrier(dummy, sb, cost_bp=cost_bp)
                if bo is not None and bo.hit != 'UNFILLABLE':
                    pool_rets_by_key[(day, tk, side)].append(bo.net_ret)

    rng = random.Random(seed)
    perm_beats = 0
    valid_perm_runs = 0
    # Require non-empty matched pools covering at least half of scored signals
    pool_coverage = sum(k for key, k in counts_by_key.items() if len(pool_rets_by_key.get(key, [])) >= max(2, k))
    if n > 0 and permutation_runs > 0 and pool_coverage >= max(1, int(0.8 * n)):
        obs_mean = sc_all['mean_net_bp'] / 10000.0
        for _ in range(permutation_runs):
            tot = 0.0
            cnt = 0
            for key, k in counts_by_key.items():
                pool = pool_rets_by_key.get(key, [])
                if not pool:
                    continue
                sample = pool if k >= len(pool) else rng.sample(pool, k)
                tot += sum(sample)
                cnt += len(sample)
            if cnt > 0:
                valid_perm_runs += 1
                if (tot / cnt) >= obs_mean:
                    perm_beats += 1
        perm_p = (perm_beats + 1.0) / (valid_perm_runs + 1.0) if valid_perm_runs > 0 else 1.0
    else:
        perm_p = 1.0

    # V2-G7: Half-split + leave-best-symbol-out + confounder & regime stratification
    if n_days >= 2:
        mid_day = active_days[n_days // 2]
        h1 = [o.net_ret for o in outcomes if o.event.day < mid_day]
        h2 = [o.net_ret for o in outcomes if o.event.day >= mid_day]
        h1_bp = statistics.mean(h1) * 10000.0 if h1 else 0.0
        h2_bp = statistics.mean(h2) * 10000.0 if h2 else 0.0
        half_ok = bool(h1 and h2 and h1_bp > 0.0 and h2_bp > 0.0)
    else:
        h1_bp, h2_bp, half_ok = 0.0, 0.0, False

    sym_contrib: dict[str, float] = defaultdict(float)
    for o in outcomes:
        sym_contrib[o.event.symbol] += o.net_ret
    if len(sym_contrib) >= 2:
        best_sym = max(sym_contrib, key=lambda s: sym_contrib[s])
        rem = [o.net_ret for o in outcomes if o.event.symbol != best_sym]
        lbs_bp = statistics.mean(rem) * 10000.0 if rem else 0.0
        lbs_ok = bool(rem and lbs_bp > 0.0)
    else:
        best_sym, lbs_bp, lbs_ok = '', 0.0, False

    def _slice_stats(sub: list[BarrierOutcome]) -> dict:
        if not sub:
            return {'n': 0, 'win_rate': 0.0, 'net_bp': 0.0}
        sw = sum(1 for x in sub if x.net_ret > 0.0)
        return {
            'n': len(sub),
            'win_rate': round(sw / len(sub), 4),
            'net_bp': round(statistics.mean(x.net_ret for x in sub) * 10000.0, 1),
        }

    # Independent LONG & SHORT verdicts (no cross-side masking)
    side_verdicts: dict[str, dict] = {}
    for s_lbl, s_val in (('LONG', 1), ('SHORT', -1)):
        sub = [o for o in outcomes if o.event.side == s_val]
        unfill_s = sum(1 for o in unfillable if o.event.side == s_val)
        ss = _score_subset(sub, n_trials=n_trials, unfillable_count=unfill_s)
        s_pass = (
            ss['n'] >= MIN_STRONG_SIGNALS // 2
            and ss['wilson_lb'] >= MIN_WILSON_LOWER_WINRATE
            and ss['day_win_rate'] >= MIN_DAY_WINRATE
            and ss['payoff_ratio'] >= MIN_PAYOFF_RATIO
            and ss['mean_net_bp'] >= MIN_NET_EXCESS_BP
            and ss['unfillable_rate'] <= MAX_UNFILLABLE_RATE
            and ss['human_net_bp'] >= MIN_HUMAN_NET_EXCESS_BP
        )
        side_verdicts[s_lbl] = {**ss, 'status': 'PASS' if s_pass else 'FAIL'}

    strata = {
        'expiry_eve': _slice_stats([o for o in outcomes if o.event.is_expiry_eve]),
        'non_expiry_eve': _slice_stats([o for o in outcomes if not o.event.is_expiry_eve]),
        'high_iv': _slice_stats([o for o in outcomes if o.event.is_high_iv]),
        'normal_iv': _slice_stats([o for o in outcomes if not o.event.is_high_iv]),
        'regime_UP': _slice_stats([o for o in outcomes if o.event.regime == 'UP']),
        'regime_DOWN': _slice_stats([o for o in outcomes if o.event.regime == 'DOWN']),
        'regime_RANGE': _slice_stats([o for o in outcomes if o.event.regime == 'RANGE']),
        'long': _slice_stats([o for o in outcomes if o.event.side > 0]),
        'short': _slice_stats([o for o in outcomes if o.event.side < 0]),
    }

    g1 = causality_audit if causality_audit is not None else {'status': 'SKIPPED', 'detail': 'Causality audit not run'}
    g4_pass = (n >= MIN_STRONG_SIGNALS and n_days >= MIN_STRONG_DAYS)
    g5_pass = (
        sc_all['wilson_lb'] >= MIN_WILSON_LOWER_WINRATE
        and sc_all['day_win_rate'] >= MIN_DAY_WINRATE
        and sc_all['payoff_ratio'] >= MIN_PAYOFF_RATIO
        and sc_all['mean_net_bp'] >= MIN_NET_EXCESS_BP
    )
    g6_pass = (perm_p <= MAX_PERMUTATION_PVALUE)
    # No cross-side masking: every active side (n > 0) must be net positive & >= 50% win rate
    active_sides_ok = all(
        sv['mean_net_bp'] > 0.0 and sv['win_rate'] >= 0.50
        for sv in side_verdicts.values()
        if sv['n'] > 0
    )
    g7_pass = (half_ok and lbs_ok and active_sides_ok)
    g8_pass = (
        sc_all['unfillable_rate'] <= MAX_UNFILLABLE_RATE
        and sc_all.get('human_unfillable_rate', 1.0) <= MAX_UNFILLABLE_RATE
        and sc_all['human_net_bp'] >= MIN_HUMAN_NET_EXCESS_BP
        and sc_all['human_win_rate'] >= 0.50
    )

    gates = {
        'V2-G1_causality': g1,
        'V2-G4_sufficiency': {
            'status': 'PASS' if g4_pass else 'FAIL',
            'detail': f'n={n} (req>={MIN_STRONG_SIGNALS}), days={n_days} (req>={MIN_STRONG_DAYS}), cap={MAX_DAILY_SIGNALS}/day',
        },
        'V2-G5_triple_barrier': {
            'status': 'PASS' if g5_pass else 'FAIL',
            'detail': (
                f'win={sc_all["win_rate"]:.3f}, wilson_lb={sc_all["wilson_lb"]:.3f} (req>={MIN_WILSON_LOWER_WINRATE}), '
                f'day_wr={sc_all["day_win_rate"]:.3f} (req>={MIN_DAY_WINRATE}), '
                f'payoff={sc_all["payoff_ratio"]:.2f} (req>={MIN_PAYOFF_RATIO}), '
                f'net_bp={sc_all["mean_net_bp"]:+.1f} (req>={MIN_NET_EXCESS_BP})'
            ),
        },
        'V2-G6_permutation': {
            'status': 'PASS' if g6_pass else 'FAIL',
            'detail': f'perm_p={perm_p:.4f} (req<={MAX_PERMUTATION_PVALUE}, runs={permutation_runs})',
        },
        'V2-G7_robustness': {
            'status': 'PASS' if g7_pass else 'FAIL',
            'detail': f'H1={h1_bp:+.1f}bp, H2={h2_bp:+.1f}bp, leave_best({best_sym})={lbs_bp:+.1f}bp',
        },
        'V2-G8_execution': {
            'status': 'PASS' if g8_pass else 'FAIL',
            'detail': (
                f'unfillable={sc_all["unfillable_rate"]:.3f} (req<={MAX_UNFILLABLE_RATE}), '
                f'human(+{HUMAN_LATENCY_MIN}m)_wr={sc_all["human_win_rate"]:.3f}, '
                f'human_bp={sc_all["human_net_bp"]:+.1f} (req>={MIN_HUMAN_NET_EXCESS_BP})'
            ),
        },
    }

    if g1.get('status') != 'PASS':
        verdict = 'INVALID'
    elif g4_pass and g5_pass and g6_pass and g7_pass and g8_pass and is_oos:
        verdict = 'ACCEPT'
    elif g5_pass and g6_pass and g7_pass and g8_pass and not (g4_pass and is_oos):
        verdict = 'PROVISIONAL'
    elif g5_pass and g6_pass and g8_pass:
        verdict = 'WATCH_ONLY'
    else:
        verdict = 'REJECT'

    return {
        'version': VERIFY_V2_VERSION,
        'verdict': verdict,
        'is_oos': is_oos,
        'n_trials': n_trials,
        'scorecard': {
            'n_raw_events': len(events),
            'n_selected_top_k': len(selected),
            'n_deoverlapped_filled': n,
            'n_unfillable': len(unfillable),
            'active_days': n_days,
            **{k: v for k, v in sc_all.items() if k not in ('n', 'days')},
            'perm_pvalue': round(perm_p, 4),
            'tp_hits': sum(1 for o in outcomes if o.hit == 'TP'),
            'sl_hits': sum(1 for o in outcomes if o.hit == 'SL'),
            'time_exits': sum(1 for o in outcomes if o.hit == 'TIME'),
        },
        'side_verdicts': side_verdicts,
        'strata': strata,
        'gates': gates,
    }


# ---------------------------------------------------------------------------
# Shadow Snapshot Lock & Rolling 60-Day Live Decay Monitor
# ---------------------------------------------------------------------------
def write_shadow_snapshot(snapshot_dir: Path, day: str, events: Sequence[SignalEventV2]) -> Path:
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    path = snapshot_dir / f'shadow_{day}.json'
    if path.exists():
        raise SplitLeakageError(
            f'Shadow snapshot already exists for {day} ({path}); '
            'refusing overwrite to prevent retroactive signal rewriting.'
        )
    selected = select_daily_top_k(events, max_daily=MAX_DAILY_SIGNALS, only_strong=True)
    body = [
        {
            'day': e.day, 'time_key': e.time_key, 'symbol': e.symbol, 'side': e.side,
            'score': round(e.score, 6), 'tier': e.tier, 'reason': e.reason,
        }
        for e in selected
    ]
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode('utf-8')).hexdigest()
    payload = {'day': day, 'version': VERIFY_V2_VERSION, 'sha256': digest, 'signals': body}
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding='utf-8')
    return path


def check_live_decay(outcomes: Sequence[BarrierOutcome]) -> dict:
    filled = [o for o in outcomes if o.hit != 'UNFILLABLE']
    if not filled:
        return {'status': 'INSUFFICIENT', 'action': 'KEEP_SHADOW', 'notify_user': False}
    days = sorted({o.event.day for o in filled})
    recent_days = set(days[-LIVE_DECAY_WINDOW_DAYS:])
    win_outcomes = [o for o in filled if o.event.day in recent_days]
    n = len(win_outcomes)
    if len(days) < SHADOW_MIN_DAYS or n == 0:
        return {
            'status': 'SHADOW_WARMUP',
            'days': len(days),
            'n': n,
            'action': 'KEEP_SHADOW',
            'notify_user': False,
        }
    wr = sum(1 for o in win_outcomes if o.net_ret > 0.0) / n
    net_bp = statistics.mean(o.net_ret for o in win_outcomes) * 10000.0
    if wr < LIVE_DECAY_MIN_WINRATE or net_bp <= 0.0:
        return {
            'status': 'DECAYED',
            'days': len(recent_days),
            'n': n,
            'win_rate': round(wr, 4),
            'net_bp': round(net_bp, 1),
            'action': 'DOWNGRADE_WATCH_ONLY',
            'notify_user': True,
        }
    return {
        'status': 'HEALTHY',
        'days': len(recent_days),
        'n': n,
        'win_rate': round(wr, 4),
        'net_bp': round(net_bp, 1),
        'action': 'KEEP_ACTIVE',
        'notify_user': False,
    }


# ---------------------------------------------------------------------------
# Low-Memory Two-Pass Streaming Intraday Verify v2.1 Evaluator (< 150 MB VPS)
# ---------------------------------------------------------------------------
def _eval_intraday_indexed(
    event: SignalEventV2,
    minute_bars: Sequence[MinuteBarV2],
    time_keys: Sequence[str] | None,
    *,
    market: str,
    cost_bp: float,
) -> BarrierOutcome | None:
    """Fast O(log N) wrapper around `evaluate_intraday_triple_barrier` for sorted 1m bars."""
    if time_keys is not None and event.time_key:
        from bisect import bisect_right
        pos = bisect_right(time_keys, event.time_key)
        # Bound slice to at most 2,500 bars (~6+ full trading days, strictly > BARRIER_MAX_HOLD_DAYS=3)
        end_pos = min(len(minute_bars), pos + 2500)
        return evaluate_intraday_triple_barrier(
            event, minute_bars[pos:end_pos], market=market, cost_bp=cost_bp,
        )
    return evaluate_intraday_triple_barrier(
        event, minute_bars, market=market, cost_bp=cost_bp,
    )


def evaluate_verify_v2_streaming(
    events: Sequence[SignalEventV2],
    symbol_1m_loader: Callable[[str], Sequence[MinuteBarV2]],
    universe_symbols: Sequence[str],
    *,
    market: str = 'HK',
    n_trials: int = 1,
    causality_audit: dict | None = None,
    is_oos: bool = False,
    permutation_runs: int = PERMUTATION_RUNS,
    seed: int = 20261127,
) -> dict:
    """Two-pass streaming intraday V2-G1..V2-G8 evaluator (100% parity with `evaluate_verify_v2`).

    Pass 1 loads 1m bars one symbol at a time for symbols with candidate STRONG events to
    compute their 1m Triple-Barrier and +2m human-latency outcomes, then applies the exact
    chronological Top-K and de-overlapping selection.
    Pass 2 loads 1m bars one symbol at a time across `universe_symbols` to populate the
    matched-timestamp V2-G6 permutation pool in exact `universe_symbols` order, then frees
    each symbol's 1m memory immediately.
    """
    assert_data_availability(events)
    cost_bp = MARKET_COST_BP_V2.get(market.upper(), 12.0)

    strong_events = [e for e in events if e.tier == 'STRONG' and e.side in (-1, 1)]
    ordered_events = sorted(
        strong_events,
        key=lambda e: (e.day, e.time_key, -abs(e.score), e.symbol),
    )

    # Pass 1: Precompute per-event intraday outcomes symbol-by-symbol (low memory)
    idx_by_sym: dict[str, list[int]] = defaultdict(list)
    for idx, ev in enumerate(ordered_events):
        if ev.time_key:
            idx_by_sym[ev.symbol].append(idx)

    precomputed: dict[int, BarrierOutcome] = {}
    for sym, idxs in idx_by_sym.items():
        mb = symbol_1m_loader(sym)
        if not mb:
            continue
        tks = [b.time_key for b in mb]
        is_sorted = all(tks[i] <= tks[i + 1] for i in range(len(tks) - 1))
        tk_index = tks if is_sorted else None
        for idx in idxs:
            res = _eval_intraday_indexed(
                ordered_events[idx], mb, tk_index, market=market, cost_bp=cost_bp,
            )
            if res is not None:
                precomputed[idx] = res

    # Exact chronological selection + daily Top-K + same-symbol same-side de-overlapping
    last_exit_ts: dict[tuple[str, int], str] = {}
    daily_emitted_count: dict[str, int] = defaultdict(int)
    daily_seen_sym: set[tuple[str, str]] = set()
    selected: list[SignalEventV2] = []
    unfillable: list[BarrierOutcome] = []
    outcomes: list[BarrierOutcome] = []

    for idx, ev in enumerate(ordered_events):
        if daily_emitted_count[ev.day] >= MAX_DAILY_SIGNALS:
            continue
        if (ev.day, ev.symbol) in daily_seen_sym:
            continue
        sig_ts = ev.time_key if ev.time_key else f'{ev.day} 16:00:00'
        prev_exit = last_exit_ts.get((ev.symbol, ev.side))
        if prev_exit is not None and sig_ts <= prev_exit:
            continue

        if not ev.time_key:
            continue
        res = precomputed.get(idx)
        if res is None:
            res = BarrierOutcome(
                event=ev,
                entry_day=ev.day,
                entry_ts=sig_ts,
                entry_price=0.0,
                exit_day=ev.day,
                exit_ts=sig_ts,
                exit_price=0.0,
                hit='UNFILLABLE',
                gross_ret=0.0,
                net_ret=0.0,
                max_adverse_ret=0.0,
                unfillable_reason='missing_bars',
            )

        daily_seen_sym.add((ev.day, ev.symbol))
        daily_emitted_count[ev.day] += 1
        selected.append(ev)
        if res.hit == 'UNFILLABLE':
            unfillable.append(res)
        else:
            last_exit_ts[(ev.symbol, ev.side)] = res.exit_ts
            outcomes.append(res)

    sc_all = _score_subset(outcomes, n_trials=n_trials, unfillable_count=len(unfillable))
    n = sc_all['n']
    n_days = sc_all['days']
    active_days = sorted({o.event.day for o in outcomes})

    # Pass 2: Matched-resolution same-timestamp permutation pool, streamed symbol-by-symbol
    pool_rets_by_key: dict[tuple[str, str, int], list[float]] = defaultdict(list)
    counts_by_key: dict[tuple[str, str, int], int] = defaultdict(int)
    for o in outcomes:
        tk = o.event.time_key if o.event.time_key else ''
        counts_by_key[(o.event.day, tk, o.event.side)] += 1

    if counts_by_key and permutation_runs > 0:
        active_keys = list(counts_by_key.keys())
        for sym in universe_symbols:
            mb = symbol_1m_loader(sym)
            if not mb:
                continue
            tks = [b.time_key for b in mb]
            is_sorted = all(tks[i] <= tks[i + 1] for i in range(len(tks) - 1))
            tk_index = tks if is_sorted else None
            for (day, tk, side) in active_keys:
                if not tk:
                    continue
                dummy = SignalEventV2(day=day, time_key=tk, symbol=sym, side=side, score=1.0, tier='STRONG')
                bo = _eval_intraday_indexed(dummy, mb, tk_index, market=market, cost_bp=cost_bp)
                if bo is not None and bo.hit != 'UNFILLABLE':
                    pool_rets_by_key[(day, tk, side)].append(bo.net_ret)

    rng = random.Random(seed)
    perm_beats = 0
    valid_perm_runs = 0
    pool_coverage = sum(k for key, k in counts_by_key.items() if len(pool_rets_by_key.get(key, [])) >= max(2, k))
    if n > 0 and permutation_runs > 0 and pool_coverage >= max(1, int(0.8 * n)):
        obs_mean = sc_all['mean_net_bp'] / 10000.0
        for _ in range(permutation_runs):
            tot = 0.0
            cnt = 0
            for key, k in counts_by_key.items():
                pool = pool_rets_by_key.get(key, [])
                if not pool:
                    continue
                sample = pool if k >= len(pool) else rng.sample(pool, k)
                tot += sum(sample)
                cnt += len(sample)
            if cnt > 0:
                valid_perm_runs += 1
                if (tot / cnt) >= obs_mean:
                    perm_beats += 1
        perm_p = (perm_beats + 1.0) / (valid_perm_runs + 1.0) if valid_perm_runs > 0 else 1.0
    else:
        perm_p = 1.0

    # V2-G7: Half-split + leave-best-symbol-out + confounder & regime stratification
    if n_days >= 2:
        mid_day = active_days[n_days // 2]
        h1 = [o.net_ret for o in outcomes if o.event.day < mid_day]
        h2 = [o.net_ret for o in outcomes if o.event.day >= mid_day]
        h1_bp = statistics.mean(h1) * 10000.0 if h1 else 0.0
        h2_bp = statistics.mean(h2) * 10000.0 if h2 else 0.0
        half_ok = bool(h1 and h2 and h1_bp > 0.0 and h2_bp > 0.0)
    else:
        h1_bp, h2_bp, half_ok = 0.0, 0.0, False

    sym_contrib: dict[str, float] = defaultdict(float)
    for o in outcomes:
        sym_contrib[o.event.symbol] += o.net_ret
    if len(sym_contrib) >= 2:
        best_sym = max(sym_contrib, key=lambda s: sym_contrib[s])
        rem = [o.net_ret for o in outcomes if o.event.symbol != best_sym]
        lbs_bp = statistics.mean(rem) * 10000.0 if rem else 0.0
        lbs_ok = bool(rem and lbs_bp > 0.0)
    else:
        best_sym, lbs_bp, lbs_ok = '', 0.0, False

    def _slice_stats(sub: list[BarrierOutcome]) -> dict:
        if not sub:
            return {'n': 0, 'win_rate': 0.0, 'net_bp': 0.0}
        sw = sum(1 for x in sub if x.net_ret > 0.0)
        return {
            'n': len(sub),
            'win_rate': round(sw / len(sub), 4),
            'net_bp': round(statistics.mean(x.net_ret for x in sub) * 10000.0, 1),
        }

    side_verdicts: dict[str, dict] = {}
    for s_lbl, s_val in (('LONG', 1), ('SHORT', -1)):
        sub = [o for o in outcomes if o.event.side == s_val]
        unfill_s = sum(1 for o in unfillable if o.event.side == s_val)
        ss = _score_subset(sub, n_trials=n_trials, unfillable_count=unfill_s)
        s_pass = (
            ss['n'] >= MIN_STRONG_SIGNALS // 2
            and ss['wilson_lb'] >= MIN_WILSON_LOWER_WINRATE
            and ss['day_win_rate'] >= MIN_DAY_WINRATE
            and ss['payoff_ratio'] >= MIN_PAYOFF_RATIO
            and ss['mean_net_bp'] >= MIN_NET_EXCESS_BP
            and ss['unfillable_rate'] <= MAX_UNFILLABLE_RATE
            and ss['human_net_bp'] >= MIN_HUMAN_NET_EXCESS_BP
        )
        side_verdicts[s_lbl] = {**ss, 'status': 'PASS' if s_pass else 'FAIL'}

    strata = {
        'expiry_eve': _slice_stats([o for o in outcomes if o.event.is_expiry_eve]),
        'non_expiry_eve': _slice_stats([o for o in outcomes if not o.event.is_expiry_eve]),
        'high_iv': _slice_stats([o for o in outcomes if o.event.is_high_iv]),
        'normal_iv': _slice_stats([o for o in outcomes if not o.event.is_high_iv]),
        'regime_UP': _slice_stats([o for o in outcomes if o.event.regime == 'UP']),
        'regime_DOWN': _slice_stats([o for o in outcomes if o.event.regime == 'DOWN']),
        'regime_RANGE': _slice_stats([o for o in outcomes if o.event.regime == 'RANGE']),
        'long': _slice_stats([o for o in outcomes if o.event.side > 0]),
        'short': _slice_stats([o for o in outcomes if o.event.side < 0]),
    }

    g1 = causality_audit if causality_audit is not None else {'status': 'SKIPPED', 'detail': 'Causality audit not run'}
    g4_pass = (n >= MIN_STRONG_SIGNALS and n_days >= MIN_STRONG_DAYS)
    g5_pass = (
        sc_all['wilson_lb'] >= MIN_WILSON_LOWER_WINRATE
        and sc_all['day_win_rate'] >= MIN_DAY_WINRATE
        and sc_all['payoff_ratio'] >= MIN_PAYOFF_RATIO
        and sc_all['mean_net_bp'] >= MIN_NET_EXCESS_BP
    )
    g6_pass = (perm_p <= MAX_PERMUTATION_PVALUE)
    active_sides_ok = all(
        sv['mean_net_bp'] > 0.0 and sv['win_rate'] >= 0.50
        for sv in side_verdicts.values()
        if sv['n'] > 0
    )
    g7_pass = (half_ok and lbs_ok and active_sides_ok)
    g8_pass = (
        sc_all['unfillable_rate'] <= MAX_UNFILLABLE_RATE
        and sc_all.get('human_unfillable_rate', 1.0) <= MAX_UNFILLABLE_RATE
        and sc_all['human_net_bp'] >= MIN_HUMAN_NET_EXCESS_BP
        and sc_all['human_win_rate'] >= 0.50
    )

    gates = {
        'V2-G1_causality': g1,
        'V2-G4_sufficiency': {
            'status': 'PASS' if g4_pass else 'FAIL',
            'detail': f'n={n} (req>={MIN_STRONG_SIGNALS}), days={n_days} (req>={MIN_STRONG_DAYS}), cap={MAX_DAILY_SIGNALS}/day',
        },
        'V2-G5_triple_barrier': {
            'status': 'PASS' if g5_pass else 'FAIL',
            'detail': (
                f'win={sc_all["win_rate"]:.3f}, wilson_lb={sc_all["wilson_lb"]:.3f} (req>={MIN_WILSON_LOWER_WINRATE}), '
                f'day_wr={sc_all["day_win_rate"]:.3f} (req>={MIN_DAY_WINRATE}), '
                f'payoff={sc_all["payoff_ratio"]:.2f} (req>={MIN_PAYOFF_RATIO}), '
                f'net_bp={sc_all["mean_net_bp"]:+.1f} (req>={MIN_NET_EXCESS_BP})'
            ),
        },
        'V2-G6_permutation': {
            'status': 'PASS' if g6_pass else 'FAIL',
            'detail': f'perm_p={perm_p:.4f} (req<={MAX_PERMUTATION_PVALUE}, runs={permutation_runs})',
        },
        'V2-G7_robustness': {
            'status': 'PASS' if g7_pass else 'FAIL',
            'detail': f'H1={h1_bp:+.1f}bp, H2={h2_bp:+.1f}bp, leave_best({best_sym})={lbs_bp:+.1f}bp',
        },
        'V2-G8_execution': {
            'status': 'PASS' if g8_pass else 'FAIL',
            'detail': (
                f'unfillable={sc_all["unfillable_rate"]:.3f} (req<={MAX_UNFILLABLE_RATE}), '
                f'human(+{HUMAN_LATENCY_MIN}m)_wr={sc_all["human_win_rate"]:.3f}, '
                f'human_bp={sc_all["human_net_bp"]:+.1f} (req>={MIN_HUMAN_NET_EXCESS_BP})'
            ),
        },
    }

    if g1.get('status') != 'PASS':
        verdict = 'INVALID'
    elif g4_pass and g5_pass and g6_pass and g7_pass and g8_pass and is_oos:
        verdict = 'ACCEPT'
    elif g5_pass and g6_pass and g7_pass and g8_pass and not (g4_pass and is_oos):
        verdict = 'PROVISIONAL'
    elif g5_pass and g6_pass and g8_pass:
        verdict = 'WATCH_ONLY'
    else:
        verdict = 'REJECT'

    return {
        'version': VERIFY_V2_VERSION,
        'verdict': verdict,
        'is_oos': is_oos,
        'n_trials': n_trials,
        'scorecard': {
            'n_raw_events': len(events),
            'n_selected_top_k': len(selected),
            'n_deoverlapped_filled': n,
            'n_unfillable': len(unfillable),
            'active_days': n_days,
            **{k: v for k, v in sc_all.items() if k not in ('n', 'days')},
            'perm_pvalue': round(perm_p, 4),
            'tp_hits': sum(1 for o in outcomes if o.hit == 'TP'),
            'sl_hits': sum(1 for o in outcomes if o.hit == 'SL'),
            'time_exits': sum(1 for o in outcomes if o.hit == 'TIME'),
        },
        'side_verdicts': side_verdicts,
        'strata': strata,
        'gates': gates,
    }
