"""Cash reconciliation across added lots, close-managed hard stops and gaps."""
import unittest

from studies.martin_luk.flow import r032_loss as R


class LossAttributionTests(unittest.TestCase):
    def test_gap_after_add_splits_delay_and_gap_without_overlap(self):
        executions = [dict(time='2024-01-02', action='entry', shares=1., price=100.),
            dict(time='2024-01-03', action='add', shares=1., price=101., stop=100., risk_at_stop=1.),
            dict(time='2024-01-04', action='gap_stop', shares=2., price=98.)]
        trade = dict(code='US.A', entry='2024-01-02', exit='2024-01-04', why='gap_stop',
            fill=100., stop=99., r=-5., pnl=-5., executions=executions)
        stops = [dict(day='2024-01-04', action='gap_stop', shares=2., price=98.,
            stop=100., hard=99., confirmed=True)]
        got = R.decompose(trade, stops, dict(buy_cost=0., sell_cost=0.))
        self.assertEqual(got['components'], dict(initial_stop=0., added_stop=-1., close_delay=-2., gap=-2., other=0.))
        self.assertEqual(got['add_count'], 1)

    def test_close_stop_and_fees_reconcile_initial_one_r(self):
        executions = [dict(time='2024-01-02', action='entry', shares=1., price=100.),
            dict(time='2024-01-03', action='close_stop', shares=1., price=98.5)]
        trade = dict(code='US.A', entry='2024-01-02', exit='2024-01-03', why='close_stop',
            fill=100., stop=99., r=-1.6985, pnl=-1.6985, executions=executions)
        stops = [dict(day='2024-01-03', action='close_stop', shares=1., price=98.5,
            stop=99., hard=98., confirmed=False)]
        got = R.decompose(trade, stops, dict(buy_cost=.001, sell_cost=.001))
        self.assertAlmostEqual(got['components']['initial_stop'], -1.)
        self.assertAlmostEqual(got['components']['close_delay'], -.5)
        self.assertAlmostEqual(got['components']['other'], -.1985)
        self.assertEqual(got['components']['gap'], 0.)


if __name__ == '__main__':
    unittest.main()
