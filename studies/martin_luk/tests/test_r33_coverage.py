"""Finite nomination memory, shared signal order and winner-only margin capacity."""
from dataclasses import replace
import unittest

import numpy as np

from studies.martin_luk import rflow_coverage as C
from studies.martin_luk.tests.test_wf01_joint import panel
from studies.martin_luk.tests.test_wf05_joint import entry, policy, run


class CoverageTests(unittest.TestCase):
    def test_union_deduplicates_and_memory_expires_without_today_or_future(self):
        A = panel([(100., 101., 99., 100.)]*14, columns=3)
        A['close'][:, 2] = 103.
        A['e9'] = np.full((14, 3), 98.)
        A['e21'] = np.full((14, 3), 99.)
        selected = {str(d): ['SYN_00'] for d in range(1, 14)}
        selected['1'] = ['SYN_02', 'SYN_00']
        book = [[] for _ in range(14)]
        book[2] = [entry(0), entry(1)]
        whole = C.augment(A, selected, book, 'R33UM')
        self.assertEqual(whole['2'], ['SYN_00', 'SYN_01', 'SYN_02'])
        self.assertIn('SYN_02', whole['11'])
        self.assertNotIn('SYN_02', whole['12'])
        before = whole['2']
        selected['13'] = ['SYN_01']
        A['close'][3:] = 1e9
        self.assertEqual(C.augment(A, selected, book, 'R33UM')['2'], before)

    def test_new_positions_match_l1_capacity_and_profit_adds_can_borrow(self):
        A = panel([(100., 101., 99., 100.), (110., 112., 109., 110.),
                   (111., 113., 110., 112.)], columns=3)
        book = [[entry(j, stop=99.) for j in range(3)], [], []]
        base = policy(max_open=5, proof_risk=True, proof_stop='fill', proof_target_mult=4.,
                      stop_sizing_1r=True, probe_hard_mult=1., max_position=.9)
        flag = replace(base, winner_only_leverage=True)
        constrained = run(A, book, flag)
        l1 = run(A, book, replace(base, max_gross=1., gross_cost=True))
        def entries(result):
            return [(t['code'], t['executions'][0]) for t in result[2]]
        self.assertEqual(entries(constrained), entries(l1))
        self.assertGreater(max(constrained[3]['gross']), 1.)
        self.assertLessEqual(max(l1[3]['gross']), 1.2)
        # At L1 the new option is exactly inert, including fees and all fills.
        low = replace(base, max_gross=1., gross_cost=True, buy_cost=.0005, sell_cost=.0005)
        left, right = run(A, book, low), run(A, book, replace(low, winner_only_leverage=True))
        self.assertEqual(left[2], right[2])
        np.testing.assert_array_equal(left[0], right[0])

    def test_losing_signal_add_cannot_use_margin(self):
        A = panel([(100., 101., 99., 100.), (99., 100., 98., 99.), (100., 101., 99., 100.)], columns=3)
        book = [[entry(j, stop=90.) for j in range(3)], [], []]
        base = policy(risk=.04, max_position=.9, max_open=5, add_signal='always',
                      add_signal_max=1, add_signal_profit=False, add_signal_frac=4.)
        after = run(A, book, replace(base, winner_only_leverage=True))
        for trade in after[2]:
            self.assertFalse(any(e['action'] == 'add' and e['time'] == A['days'][1] for e in trade['executions']))


if __name__ == '__main__':
    unittest.main()
