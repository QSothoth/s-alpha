import unittest

from studies.martin_luk.flow.rounds.EX3 import test_timing as ex3


class ProofRiskTiming(unittest.TestCase):
    def setUp(self):
        ex3.ProofAddTiming.setUp(self)

    def replay(self, risk, gross=2.):
        return ex3.ProofAddTiming.replay(self, targets=(.30,), risk=risk, count=17, gross=gross)

    def test_relaxing_risk_preserves_prior_close_protection_at_next_open(self):
        self.bars[16] = (20., 21., 19., 20.)
        booked = []
        for cap in (.01, .02, .03):
            trade, adds, _ = self.replay(cap)
            first, = adds
            self.assertAlmostEqual(first['risk_at_stop'], cap * first['equity_after'])
            booked.append(first)
        trade, adds, _ = self.replay(None)
        uncapped, = adds
        booked.append(uncapped)
        self.assertEqual([a['shares'] for a in booked], sorted({a['shares'] for a in booked}))
        self.assertEqual({(a['proof_day'], a['time'], a['price']) for a in booked},
                         {('2025-01-16', '2025-01-17', 20.)})
        self.assertEqual(len({a['stop'] for a in booked}), 1)
        self.assertIsNone(uncapped['risk_budget'])
        self.assertAlmostEqual(uncapped['weight_after'], .30)

        self.bars[16] = (20., 99., 2., 3.)
        self.ema[16] = 60.
        self.assertEqual(self.replay(None)[1], [uncapped])

    def test_uncapped_still_respects_gross_and_gap_gate(self):
        self.bars[16] = (20., 21., 19., 20.)
        limited, = self.replay(None, gross=.12)[1]
        self.assertAlmostEqual(limited['gross_after'], .12)
        self.assertAlmostEqual(limited['weight_after'], .12)
        self.bars[16] = (10.1, 12.4, 9.6, 12.1)
        self.assertEqual(self.replay(None)[1], [])
