"""Year-end attribution must not borrow a later exit or synthetic end fee."""
from copy import deepcopy
import unittest

import numpy as np

from studies.martin_luk.flow.r030_scale import annual_trades, identity


class ScaleAttributionTests(unittest.TestCase):
    def test_year_end_marks_cross_year_trade_without_reading_its_future_exit(self):
        market = dict(days=np.array(['2024-12-30', '2024-12-31', '2025-01-02']),
                      codes=np.array(['US.TEST']), close=np.array([[10.], [12.], [11.]]))
        trade = dict(code='US.TEST', entry='2024-12-30', exit='2025-01-02', side=1,
                     executions=[dict(time='2024-12-30', action='entry', shares=1., price=10.),
                                 dict(time='2025-01-02', action='trail', shares=1., price=11.)])
        rules = dict(buy_cost=.001, sell_cost=.001, borrow_rate=0.)
        result = annual_trades(market, {'trades': [trade]}, rules, '2024')[identity(trade)]
        self.assertAlmostEqual(result['pnl'], 1.99)
        changed = deepcopy(trade)
        changed['executions'][-1]['price'] = 100.
        self.assertEqual(result, annual_trades(market, {'trades': [changed]}, rules, '2024')[identity(trade)])
        changed['exit'] = '2024-12-31'
        changed['executions'][-1].update(time='2024-12-31', action='end', price=12.)
        self.assertAlmostEqual(annual_trades(market, {'trades': [changed]}, rules, '2024')[identity(changed)]['pnl'], 1.99)


if __name__ == '__main__':
    unittest.main()
