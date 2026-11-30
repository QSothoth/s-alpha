from dataclasses import replace
import unittest
from unittest.mock import patch

from studies.trader_replication import system

from . import test_timing


class HigherTargetTiming(unittest.TestCase):
    def replay(self, target, last_bar):
        policy = replace(system.DailyProof(freeze_stop=True), targets=(target, .30))
        with patch.object(system, 'DailyProof', return_value=policy):
            _, trades, track = test_timing.CapitalTiming().replay(last_bar)
        add = next(e for e in trades[0]['executions'] if e['action'] == 'add')
        return trades[0]['executions'][0], add, track['daily_proofs'][0]

    def test_target_only_changes_confirmed_next_open_sizing(self):
        normal, raised = (self.replay(t, (11.1, 12., 10.9, 11.6)) for t in (.15, .30))
        self.assertEqual(normal[0], raised[0])
        self.assertEqual((raised[1]['proof_day'], raised[1]['time'], raised[1]['price']),
                         ('2025-01-16', '2025-01-17', 11.1))
        self.assertEqual(normal[1]['stop'], raised[1]['stop'])
        self.assertGreater(raised[1]['shares'], normal[1]['shares'])
        self.assertLessEqual(raised[1]['weight_after'], .30 + 1e-12)
        self.assertLessEqual(raised[1]['risk_at_stop'], raised[1]['risk_budget'] + 1e-12)
        changed_bar = self.replay(.30, (11.1, 30., 1., 3.))
        self.assertEqual(raised, changed_bar)

    def test_higher_target_cannot_use_more_than_risk_room(self):
        _, event, proof = self.replay(.30, (13., 13.5, 12., 12.9))
        self.assertLess(event['weight_after'], .30)
        self.assertAlmostEqual(event['risk_at_stop'], event['risk_budget'])
        self.assertAlmostEqual(proof['amount'], proof['rooms']['add_risk'])


if __name__ == '__main__':
    unittest.main()
