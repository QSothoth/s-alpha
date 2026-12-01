"""Single source of truth for Signal Lab v2 physical train/test splits & sealed locks.

Balanced 1-year HK split (2025-12-01 .. 2026-11-27):
- DEV  (Train): 2025-12-01 .. 2026-06-15 (130 trading days; bull Jan/Apr + chop Dec/May + bear Feb/Mar/Jun)
- EMBARGO GAP : 2026-06-16 .. 2026-06-30 (10 trading days; daily closes used ONLY for <=2026-06-15 10d labels)
- SEALED TEST : 2026-07-01 .. 2026-11-27 (105 trading days; bull Jul +13.1% + chop Aug/Nov + bear Sep/Oct; HSI net -0.8%)

Physical isolation invariant:
- Dev-truncated trees & Colab dev bundles contain ZERO bytes of any date >= SEALED_TEST_START (2026-07-01).
- Reading any date >= SEALED_TEST_START raises SealedTestAccessError unless BOTH `allow_sealed=True`
  AND environment variable `SIGNAL_LAB_SEALED_UNLOCK == ALLOW_SEALED_V2_FINAL_BLIND` are set.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Sequence

DEV_START = "2025-12-01"
DEV_END = "2026-06-15"
SEALED_TEST_START = "2026-07-01"
SEALED_TEST_END = "2026-11-27"
DEFAULT_MAX_HORIZON_DAYS = 10

SEALED_UNLOCK_ENV = "SIGNAL_LAB_SEALED_UNLOCK"
SEALED_UNLOCK_TOKEN = "ALLOW_SEALED_V2_FINAL_BLIND"

DEFAULT_DATA_ROOT = Path("/opt/opend-us-options/data/hk-options-universe-v1")
DEFAULT_CACHE_DIR = Path(__file__).resolve().parents[2] / ".cache" / "signal_lab"
DEV_DATA_SUBDIR = "dev_data_v2"
DEV_TRUNCATED_MARKER = ".dev_truncated_v2.json"
DEV_DQE_FILENAME = "hkex_dqe_dev_v2.json.gz"

# Descriptive monthly market regimes for post-hoc regime balance reporting (never used as features!)
MONTH_REGIME_LABELS: dict[str, str] = {
    "2025-12": "chop",
    "2026-01": "bull",
    "2026-02": "bear",
    "2026-03": "bear",
    "2026-04": "bull",
    "2026-05": "chop",
    "2026-06": "bear",
    "2026-07": "bull",
    "2026-08": "chop",
    "2026-09": "bear",
    "2026-10": "bear",
    "2026-11": "chop",
}


class SealedTestAccessError(RuntimeError):
    """Raised when research code attempts to read sealed holdout dates (>= SEALED_TEST_START)."""


class SplitLeakageError(RuntimeError):
    """Raised when a label or feature crosses the dynamic embargo into the sealed holdout."""


def is_sealed_unlocked(*, allow_sealed: bool) -> bool:
    return bool(allow_sealed and os.environ.get(SEALED_UNLOCK_ENV) == SEALED_UNLOCK_TOKEN)


def guard_date_access(date_str: str, *, allow_sealed: bool = False) -> None:
    """Block any read of dates >= SEALED_TEST_START unless explicitly unlocked."""
    if not date_str:
        return
    if date_str >= SEALED_TEST_START:
        if is_sealed_unlocked(allow_sealed=allow_sealed):
            return
        raise SealedTestAccessError(
            f"Sealed holdout date {date_str!r} (>= {SEALED_TEST_START}) is physically locked."
        )


def guard_label_horizon(
    entry_date: str,
    exit_date: str | None,
    *,
    max_horizon_days: int = DEFAULT_MAX_HORIZON_DAYS,
    trading_days: Sequence[str] | None = None,
    split: str = "dev",
    allow_sealed: bool = False,
) -> None:
    """Enforce dynamic embargo so no dev-split entry or forward label touches >= SEALED_TEST_START."""
    if split == "dev":
        if entry_date < DEV_START or entry_date > DEV_END:
            raise SplitLeakageError(
                f"Entry date {entry_date!r} outside dev range [{DEV_START}, {DEV_END}]."
            )
        if exit_date is not None and exit_date >= SEALED_TEST_START:
            raise SplitLeakageError(
                f"Forward label exit_date {exit_date!r} for entry {entry_date!r} "
                f"crosses dynamic embargo into sealed holdout (>= {SEALED_TEST_START})."
            )
        if trading_days is not None and max_horizon_days > 0:
            try:
                idx = trading_days.index(entry_date)
            except ValueError:
                idx = -1
            if idx >= 0:
                end_idx = idx + max_horizon_days
                if end_idx < len(trading_days) and trading_days[end_idx] >= SEALED_TEST_START:
                    raise SplitLeakageError(
                        f"Dynamic embargo violation: entry {entry_date!r} + {max_horizon_days}d "
                        f"= {trading_days[end_idx]!r} >= {SEALED_TEST_START}."
                    )
    else:
        guard_date_access(entry_date, allow_sealed=allow_sealed)
        if exit_date is not None:
            guard_date_access(exit_date, allow_sealed=allow_sealed)
