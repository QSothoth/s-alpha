#!/usr/bin/env python3
"""Repository-wide mechanical lint guards for Verify v2 (`docs/SIGNAL_EVAL_V2_CN.md`).

Runs automatically as part of `custody/tests` to ensure:
  1. Frozen constants in `docs/SIGNAL_EVAL_V2_CN.md` match `signal_verify_v2.py` 1-to-1.
  2. No signal/optimizer code under `studies/watch_signal/code/` introduces static
     lookahead (`.shift(-k)`) or accesses `blind` splits inside training/tuning functions.
"""
from __future__ import annotations

from pathlib import Path
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
CODE_DIR = ROOT / 'studies' / 'watch_signal' / 'code'
DOC_PATH = ROOT / 'docs' / 'SIGNAL_EVAL_V2_CN.md'

if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

import signal_verify_v2 as v2  # noqa: E402


class TestVerifyV2RepoLint(unittest.TestCase):
    def test_doc_and_code_constants_match_exactly(self) -> None:
        self.assertTrue(DOC_PATH.is_file(), f'Missing frozen spec: {DOC_PATH}')
        doc_text = DOC_PATH.read_text(encoding='utf-8')

        expected_constants = {
            'VERIFY_V2_VERSION': str(v2.VERIFY_V2_VERSION),
            'MAX_DAILY_SIGNALS': str(v2.MAX_DAILY_SIGNALS),
            'BARRIER_TP_ATR_MULT': str(v2.BARRIER_TP_ATR_MULT),
            'BARRIER_SL_ATR_MULT': str(v2.BARRIER_SL_ATR_MULT),
            'BARRIER_MAX_HOLD_DAYS': str(v2.BARRIER_MAX_HOLD_DAYS),
            'MIN_STRONG_SIGNALS': str(v2.MIN_STRONG_SIGNALS),
            'MIN_STRONG_DAYS': str(v2.MIN_STRONG_DAYS),
            'WILSON_Z': str(v2.WILSON_Z),
            'MIN_WILSON_LOWER_WINRATE': str(v2.MIN_WILSON_LOWER_WINRATE),
            'MIN_DAY_WINRATE': str(v2.MIN_DAY_WINRATE),
            'MIN_PAYOFF_RATIO': str(v2.MIN_PAYOFF_RATIO),
            'MIN_NET_EXCESS_BP': str(v2.MIN_NET_EXCESS_BP),
            'HUMAN_LATENCY_MIN': str(v2.HUMAN_LATENCY_MIN),
            'MIN_HUMAN_NET_EXCESS_BP': str(v2.MIN_HUMAN_NET_EXCESS_BP),
            'INTRADAY_SESSION_END_BUFFER_MIN': str(v2.INTRADAY_SESSION_END_BUFFER_MIN),
            'MAX_ENTRY_GAP_ATR_MULT': str(v2.MAX_ENTRY_GAP_ATR_MULT),
            'MAX_UNFILLABLE_RATE': str(v2.MAX_UNFILLABLE_RATE),
            'PERMUTATION_RUNS': str(v2.PERMUTATION_RUNS),
            'MAX_PERMUTATION_PVALUE': str(v2.MAX_PERMUTATION_PVALUE),
            'SHADOW_MIN_DAYS': str(v2.SHADOW_MIN_DAYS),
            'LIVE_DECAY_WINDOW_DAYS': str(v2.LIVE_DECAY_WINDOW_DAYS),
            'LIVE_DECAY_MIN_WINRATE': str(v2.LIVE_DECAY_MIN_WINRATE),
        }

        for name, val in expected_constants.items():
            m = re.search(rf'\|\s*`{re.escape(name)}`\s*\|\s*`([^`]+)`\s*\|', doc_text)
            self.assertIsNotNone(
                m,
                f'Missing frozen constant `{name}` in `docs/SIGNAL_EVAL_V2_CN.md`. '
                f'Fix: document `{name}` = `{val}` in the frozen constants table.',
            )
            doc_val = m.group(1).strip()
            try:
                self.assertAlmostEqual(
                    float(doc_val),
                    float(val),
                    places=6,
                    msg=f'Constant drift for `{name}`: doc={doc_val!r} vs code={val!r}. Fix: sync both files.',
                )
            except ValueError:
                self.assertEqual(
                    doc_val,
                    val,
                    f'Constant drift for `{name}`: doc={doc_val!r} vs code={val!r}. Fix: sync both files.',
                )

    def test_no_static_lookahead_or_blind_leak_in_watch_signal_code(self) -> None:
        violations: list[str] = []
        for py_file in sorted(CODE_DIR.glob('*.py')):
            src = py_file.read_text(encoding='utf-8')
            violations.extend(v2.lint_source_for_leakage(src, filename=str(py_file.relative_to(ROOT))))
        self.assertEqual(
            violations,
            [],
            'Static Verify v2 leakage lint failed:\n' + '\n'.join(violations),
        )

    def test_strategy_v2_l4_catches_negative_roll_hardcoded_ticker_date_and_blind(self) -> None:
        bad_cases = [
            ('np.roll(-1)', 'import numpy as np\ndef generate_signals(x):\n    return np.roll(x, -1)\n'),
            ('hardcoded ticker', 'def generate_signals(x):\n    return x != "HK.00700"\n'),
            ('hardcoded date', 'def generate_signals(x):\n    return x >= "2026-01-15"\n'),
            ('blind ref', 'def helper():\n    return "blind"\n'),
        ]
        for label, src in bad_cases:
            viols = v2.lint_source_for_leakage(src, filename='studies/watch_signal/code/w39_strategy.py')
            self.assertTrue(
                any('[V2-L4]' in msg for msg in viols),
                f'Expected [V2-L4] violation for {label}, got {viols}',
            )


if __name__ == '__main__':
    unittest.main()
