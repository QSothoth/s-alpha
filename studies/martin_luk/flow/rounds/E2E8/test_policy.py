import unittest

from studies.martin_luk.flow.rounds.E2E5.signals import Drawdown

from .measure import qualified, states


class ScaledDrawdownTest(unittest.TestCase):
    def test_scaled_drawdown_uses_the_prior_close_for_trailing_return(self):
        curve = dict(days=['2024-01-02', '2024-04-02', '2024-04-03', '2024-04-04'],
                     equity=[1., 1.2, 1.13, 1.2])
        self.assertEqual(states(curve, 'L1'), ['2024-04-03'])
        self.assertEqual(states(curve, 'L2.8'), [])

    def test_original_leverage_replays_fixed_threshold(self):
        days = ['2024-01-02', '2024-04-02', '2024-04-03', '2024-04-04']
        equity = [1., 1.6, 1.35, 1.50]
        fixed = Drawdown(days)
        expected = [day for i, day in enumerate(days, 1) if fixed.close(equity[:i])[0]]
        self.assertEqual(expected, ['2024-04-03'])
        self.assertEqual(states(dict(days=days, equity=equity), 'L2.8'), expected)

    def test_peak_only_extension_does_not_pass_the_gate(self):
        clean = {'D': {'after': 1}, 'E': {'before': 12, 'peak': 1, 'after': 0}}
        totals = {'C1': {'L1': clean}, 'R-idx': {'L1': {'D': {'after': 1}}}}
        self.assertEqual(qualified(totals), ['E8-a', 'E8-c'])
        clean['E']['after'] = 1
        self.assertEqual(qualified(totals), ['E8-a', 'E8-b', 'E8-c'])


if __name__ == '__main__':
    unittest.main()
