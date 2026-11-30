from types import SimpleNamespace
import unittest

import numpy as np

from .engine import RankerHook
from .regime_sizing import RegimeSizing, continuation, market_state
from .replay import account_rules


class RegimeSizingTests(unittest.TestCase):
    def test_waits_for_follow_through_and_excludes_rank_eleven(self):
        shape = (15, 11)
        panel = dict(high=np.full(shape, 10.), close=np.full(shape, 8.))
        panel['high'][1] = 11.
        panel['close'][2, :3] = 9.
        cloc = np.zeros(shape)
        cloc[1, 3:5] = .6
        cloc[1, 10] = 1.
        scores = np.broadcast_to(np.arange(11, 0, -1), shape)
        pending = {day: list(range(11)) for day in range(1, 14)}
        got = continuation(panel, cloc, pending, scores, list(map(str, range(11))), RankerHook(), range(1, 15))
        self.assertEqual(got[1], (.4, 0))
        self.assertEqual(got[2], (.4, 2))
        self.assertEqual(got[3], (.5, 10))
        self.assertEqual(got[11], (.5, 10))
        self.assertEqual(got[12], (.5, 0))

    def test_fast_unlock_uses_previous_held_probe_and_consumes_once(self):
        signals = {day: dict(ps1_raw=state) for day, state in enumerate((4, 4, 4, 4, 1), 1)}
        regime = RegimeSizing('RS-b', 'L2.8', signals)
        rules = account_rules('L2.8')
        live, _ = regime.start(1, rules, {}, [10.])
        self.assertEqual((live.max_gross, live.risk, live.max_new_all, live.max_open), (.25, .0015, 1, 4))
        probe = {0: SimpleNamespace(d0=1, side=1, fill=10., stop0=8.)}
        _, weak = regime.start(2, rules, probe, [11.9])
        _, stronger = regime.start(3, rules, probe, [12.])
        _, consumed = regime.start(4, rules, probe, [13.])
        _, recovery = regime.start(5, rules, probe, [13.])
        self.assertEqual([r['ps1_state'] for r in (weak, stronger, consumed, recovery)], [4, 3, 4, 1])
        self.assertTrue(stronger['ps1_unlocked'])
        l1, merged = RegimeSizing('RS-c', 'L1', signals).start(5, account_rules('L1'), {}, [12.])
        self.assertEqual((merged['ps1_state'], l1.max_gross, l1.risk, l1.max_new_all, l1.max_open),
                         (2, 1., .004, 4, 12))

    def test_exact_boundaries(self):
        self.assertEqual([market_state(*row) for row in ((2, 0, .5), (1, 0, .3), (0, 2, .3), (0, 2, .29))],
                         [1, 2, 3, 4])

    def test_rs_d_restores_full_budget_after_a_confirmed_headwind_probe(self):
        signals = {day: dict(ps1_raw=state) for day, state in enumerate((1, 2, 3, 3, 4), 1)}
        regime = RegimeSizing('RS-d', 'L2.8', signals)
        rules = account_rules('L2.8')
        probe = {0: SimpleNamespace(d0=3, side=1, fill=10., stop0=8.)}
        states, budgets = [], []
        for day in signals:
            live, trace = regime.start(day, rules, probe if day == 4 else {}, [12.])
            states.append(trace['ps1_state'])
            budgets.append((live.max_gross, live.risk, live.max_new_all, live.max_open))
        self.assertEqual(states, [1, 2, 3, 2, 4])
        full, reduced = (2.8, .005, 5, 15), (.25, .0015, 1, 4)
        self.assertEqual(budgets, [full, full, reduced, full, reduced])
