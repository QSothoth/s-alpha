"""The lot split must preserve cash P&L and classify adds before purchasing."""
import unittest

import numpy as np

from studies.martin_luk.flow.r033_diagnose import lot_attribution


class CapitalAttributionTests(unittest.TestCase):
    def test_losing_add_winning_add_and_partial_reconcile(self):
        A = dict(days=np.array(['2024-01-02', '2024-01-03', '2024-01-04']),
                 codes=np.array(['X']), close=np.array([[10.], [9.], [12.]]))
        events = [dict(time='2024-01-02', action='entry', price=10., shares=1.),
                  dict(time='2024-01-03', action='add', price=9., shares=1.),
                  dict(time='2024-01-04', action='trim', price=12., shares=.5),
                  dict(time='2024-01-04', action='add', price=12., shares=1.),
                  dict(time='2024-01-04', action='trail', price=12., shares=2.5)]
        t = dict(code='X', side=1, fill=10., stop=9., entry='2024-01-02',
                 exit='2024-01-04', executions=events, pnl=5.)
        daily, rows = lot_attribution(A, t, dict(buy_cost=0., sell_cost=0.))
        self.assertEqual([r['category'] for r in rows], ['entry', 'unprofitable_add', 'profitable_add'])
        self.assertEqual(sum(r['pnl'] for r in rows), 5.)
        self.assertEqual(sum(r['net_r'] for r in rows), 5.)
        self.assertEqual(daily['2024-01-03']['unprofitable_add'], 9.)

    def test_virtual_end_keeps_close_exposure_and_accounts_fee(self):
        A = dict(days=np.array(['2024-01-02']), codes=np.array(['X']), close=np.array([[10.]]))
        t = dict(code='X', side=1, fill=10., stop=9., entry='2024-01-02', exit='2024-01-02',
                 pnl=-.02, executions=[dict(time='2024-01-02', action=a, price=10., shares=1.)
                                       for a in ('entry', 'end')])
        daily, rows = lot_attribution(A, t, dict(buy_cost=.001, sell_cost=.001))
        self.assertAlmostEqual(rows[0]['pnl'], -.02)
        self.assertEqual(daily['2024-01-02']['entry'], 10.)


if __name__ == '__main__':
    unittest.main()
