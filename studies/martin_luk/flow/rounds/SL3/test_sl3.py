"""Check the selection guard and paired reporting with small test inputs."""
import unittest

from studies.martin_luk.flow.rounds.CP1.run import check_period
from studies.martin_luk.flow.rounds.PFH1.regression import MARTIN

from .report import delta


class SealTests(unittest.TestCase):
    def test_holdout_file_access_is_blocked_by_suite_guard(self):
        with self.assertRaisesRegex(unittest.SkipTest, 'selection-only guard'):
            (MARTIN / 'flow/holdout/sl3-probe.json').open('rb')

    def test_curve_valid_but_late_proof_is_rejected(self):
        tape = {'curve': {'days': ['2024-01-02', '2025-12-31']}, 'trades': [{
            'entry': '2025-12-29', 'signal_day': '2025-12-29', 'exit': '2025-12-31',
            'executions': [{'time': '2025-12-31', 'proof_day': '2026-01-02'}],
        }]}
        with self.assertRaisesRegex(ValueError, 'outside the frozen selection period'):
            check_period(tape)

    def test_pair_difference_uses_matched_values_and_strict_positivity(self):
        paired = [{'metrics': {'r': {'reference': i, 'candidate': i + (.11 if i == 0 else 0)}}}
                  for i in range(11)]
        self.assertEqual(delta(paired, 'r', '.2%'), '+1.00 ± 1.00 个百分点（1/11）')
