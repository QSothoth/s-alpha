import unittest
from types import SimpleNamespace

from studies.martin_luk.flow.js1_concentration import account_costs, measure


def account(values, ending):
    return dict(curve=dict(equity=[1., ending]), trades=[dict(
        code='US.'+str(i), entry='2024-01-02', exit='2024-01-03', side=1, pnl=value)
        for i, value in enumerate(values)])


class ConcentrationSummaryTests(unittest.TestCase):
    def test_removes_largest_winner_and_retains_losing_trade(self):
        row = measure(account([.3, .4, -.2], 1.5))
        self.assertEqual(row['largest_winner']['index'], 1)
        self.assertAlmostEqual(row['without_top1']['ending_equity'], 1.1)
        self.assertAlmostEqual(row['trade_profit']['top_share']['1'], 4/7)
        self.assertAlmostEqual(row['trade_profit']['hhi'], 25/49)
        self.assertLess(row['without_top1']['error'], 1e-12)

    def test_empty_account_has_no_invented_concentration(self):
        row = measure(account([], 1.))
        self.assertIsNone(row['largest_winner'])
        self.assertIsNone(row['trade_profit']['hhi'])
        self.assertEqual(row['without_top1']['net_return'], 0.)

    def test_all_losses_do_not_remove_a_loss_as_a_winner(self):
        row = measure(account([-.1, -.2], .7))
        self.assertIsNone(row['largest_winner'])
        self.assertEqual(row['without_top1']['ending_equity'], .7)

    def test_rejects_equity_that_does_not_reconcile(self):
        with self.assertRaises(AssertionError):
            measure(account([.2], 1.3))

    def test_margin_and_synthetic_end_costs_reconcile_marked_equity(self):
        days = ['2024-01-02', '2024-01-03']
        A = dict(days=days, codes=['US.0'], close=[[10.], [12.]])
        row = account([.376], 1.399)
        row['curve']['days'] = days
        row['trades'][0]['executions'] = [
            dict(time=days[0], action='entry', shares=.2, price=10.),
            dict(time=days[1], action='end', shares=.2, price=12.)]
        costs = account_costs(A, row, SimpleNamespace(margin_rate=.252, sell_cost=.01, buy_cost=0.))
        self.assertAlmostEqual(costs['margin_paid'], .001)
        self.assertAlmostEqual(sum(costs['trade_end_fees']), .024)
        result = measure(row, **costs)
        self.assertAlmostEqual(result['without_top1']['ending_equity'], .999)
        self.assertLess(result['pnl_equity_error'], 1e-12)
