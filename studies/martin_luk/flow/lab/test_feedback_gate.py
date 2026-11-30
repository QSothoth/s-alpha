"""Check feedback thresholds, budget stacking and prior-session timing."""
import unittest

from .engine import GateHook, GateSession
from .feedback_gate import FeedbackGate
from .replay import account_rules


def closed(*values, day='2025-01-02'):
    return [dict(exit=day, side=1, why='stop', pnl=r, r=r) for r in values]


class FeedbackGateTests(unittest.TestCase):
    def test_rolling_r_requires_new_evidence_for_each_recovery(self):
        gate = FeedbackGate('FB-R')
        self.assertEqual(gate.update(closed(*[-.5]*12, *[0.]*7), 1.)['feedback_tier'], 0)
        self.assertEqual(gate.update(closed(0.), 1.)['feedback_tier'], 1)
        self.assertEqual(gate.update(closed(-4.5), 1.)['feedback_tier'], 2)
        self.assertEqual(gate.update(closed(2.), 1.)['feedback_tier'], 1)
        self.assertEqual(gate.update([], 1.)['feedback_tier'], 1)
        self.assertEqual(gate.update(closed(1.5, 1.5, 1.5), 1.)['feedback_tier'], 0)

    def test_drawdown_recovers_from_the_current_tier_trough(self):
        gate = FeedbackGate('FB-DD')
        self.assertEqual(gate.update([], 2.)['feedback_tier'], 0)
        self.assertEqual(gate.update([], 1.7)['feedback_tier'], 1)
        self.assertEqual(gate.update(closed(2.), 1.5)['feedback_tier'], 2)
        self.assertEqual(gate.update([], 1.76)['feedback_tier'], 1)
        self.assertEqual(gate.update([], 1.86)['feedback_tier'], 1)
        self.assertEqual(gate.update([], 1.9)['feedback_tier'], 0)

    def test_feedback_uses_prior_closes_and_preserves_index_caps(self):
        days = ['2025-01-02', '2025-01-03', '2025-01-06']
        trades = closed(*[-.3]*20)
        for mode, level, gross in (
                ('FB-R', 'L2.8', 1.8), ('FB-RK', 'L2.8', 2.8), ('FB-R', 'L1', 1.)):
            with self.subTest(mode=mode, level=level):
                gate = GateSession(GateHook(feedback_mode=mode), days, {'QQQ': [0, 1], 'IWM': [0, 1]}, None)
                rules = account_rules(level)
                live = gate.start(1, trades, rules)
                self.assertEqual((live.max_gross, live.risk, live.max_new_all), (gross, .0035, 5))
                with self.assertRaises(AssertionError):
                    gate.start(1, trades + closed(2., day=days[1]), rules)
                live = gate.start(2, trades + closed(2., day=days[1]), rules)
                self.assertEqual((live.max_gross, live.risk, live.max_new_all), (1., .005, 2))
