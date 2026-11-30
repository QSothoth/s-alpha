"""Causal scan clocks and exact saved-ledger reconciliation."""
import unittest

from studies.martin_luk.flow.measure_20261113 import common as C
from studies.martin_luk.flow.measure_20261113 import p1_r004_watch as P1
from studies.martin_luk.flow.measure_20261113 import p2_scans as P2
import numpy as np


class PreworkTests(unittest.TestCase):
    def panel(self):
        close = np.full((40, 6), 100.)
        p = dict(days=np.busday_offset('2024-01-02', np.arange(40)).astype(str),
                 codes=np.array([f'US.T{j}' for j in range(6)]), close=close,
                 open=close.copy(), high=close*1.02, low=close*.97,
                 turnover=np.full_like(close, 2e8))
        f = C.features(p)
        f['adr'][:] = .08
        f['to20'][:] = 2e8
        return p, f

    def scan(self, p, f, name):
        return P2.scan_signals(p, f)[name]

    def test_potent_ranks_previous_close_in_previous_nights_pool(self):
        p, f = self.panel()
        p['close'][20] = [106, 105, 104, 103, 102, 101]
        p['close'][21] = [120, 119, 118, 117, 116, 115]
        f['adr'][:20] = .01
        f['adr'][20, 0] = .04
        f['to20'][20, 1] = 9e7
        rows = [r for r in self.scan(p, f, 'P1') if r['d'] == 21]
        self.assertEqual({r['j'] for r in rows}, {2, 3, 4, 5})
        self.assertTrue(all(r['nominated'] == 20 for r in rows))
        self.assertEqual(rows, [r for r in self.scan(p, f, 'P5') if r['d'] == 21])
        p['close'][21, 5] = 1000
        f['adr'][21] = .001
        self.assertEqual(rows, [r for r in self.scan(p, f, 'P1') if r['d'] == 21])
        self.assertEqual(rows, [r for r in self.scan(p, f, 'P5') if r['d'] == 21])

    def test_p5_first_trigger_and_fifth_day_inclusive(self):
        p, f = self.panel()
        f['adr'][:] = .01
        f['adr'][20] = .08
        p['close'][20] = [106, 105, 104, 103, 102, 101]
        p['close'][22, 0] = 110
        p['close'][24, 0] = 111
        p['close'][25, 1] = 110
        p['close'][26, 2] = 110
        rows = self.scan(p, f, 'P5')
        self.assertEqual([(r['d'], r['j']) for r in rows], [(22, 0), (25, 1)])
        self.assertEqual(self.scan(p, f, 'P1'), [])

    def test_gap_thresholds_volume_and_green_close(self):
        p, f = self.panel()
        p['open'][21] = [111, 106, 106, 106, 104, 111]
        p['close'][21] = [112, 107, 107, 105, 120, 110]
        p['turnover'][21] = [3e8, 4e8, 3.99e8, 5e8, 5e8, 5e8]
        self.assertEqual([r['j'] for r in self.scan(p, f, 'G10') if r['d'] == 21], [0])
        self.assertEqual([r['j'] for r in self.scan(p, f, 'G5V') if r['d'] == 21], [1])
        f['adr'][20, 0] = .01
        self.assertEqual([r for r in self.scan(p, f, 'G10') if r['d'] == 21], [])

    def test_future_prices_do_not_change_any_past_scan(self):
        p, f = self.panel()
        p['close'][20] = [106, 105, 104, 103, 102, 101]
        p['open'][21] = 112
        p['close'][21] = 115
        p['turnover'][21] = 5e8
        original = P2.scan_signals(p, f)
        changed = {k: v.copy() for k, v in p.items()}
        for k in ('open', 'close', 'high', 'low', 'turnover'):
            changed[k][22:] *= 10
        later = C.features(changed)
        later['adr'][:22] = f['adr'][:22]
        later['to20'][:22] = f['to20'][:22]
        for name, rows in original.items():
            self.assertEqual([r for r in rows if r['d'] <= 21],
                             [r for r in P2.scan_signals(changed, later)[name] if r['d'] <= 21])

    def trade(self, code, pnl=1., shares=1., side=1):
        return dict(code=code, entry='2024-01-02', exit='2024-01-03', side=side,
                    pnl=pnl, r=pnl, ret=pnl, why='stop', fill=100., stop=95.,
                    executions=[dict(time='2024-01-02', action='entry', price=100., shares=shares)])

    def test_four_pair_classes_and_side_is_part_of_key(self):
        base = [self.trade(c) for c in ('US.SAME', 'US.CHANGED', 'US.OLD', 'US.SIDE')]
        candidate = [self.trade('US.SAME'), self.trade('US.CHANGED', shares=2.),
                     self.trade('US.NEW'), self.trade('US.SIDE', side=-1)]
        paired = P1.reconcile(base, candidate)
        self.assertEqual({k: len(v) for k, v in paired.items()},
                         dict(same=1, changed=1, v4_only=2, watch_only=2))
        self.assertEqual(paired['changed'][0][0]['code'], 'US.CHANGED')

    def test_annual_marks_split_cross_year_profit(self):
        p, _ = self.panel()
        p['days'] = np.array(['2024-12-30', '2024-12-31', '2025-01-02'])
        p['close'] = np.array([[100.], [150.], [120.]])
        p['codes'] = np.array(['US.TEST'])
        t = dict(code='US.TEST', entry='2024-12-30', exit='2025-01-02', side=1, pnl=20.,
                 executions=[dict(time='2024-12-30', action='entry', price=100., shares=1.),
                             dict(time='2025-01-02', action='trail', price=120., shares=1.)])
        self.assertEqual(P1.annual_marks(p, t, dict(buy_cost=0., sell_cost=0.)),
                         {'2024': 50., '2025': -30.})

    def test_terminal_valuation_has_no_curve_exit_fee(self):
        p, _ = self.panel()
        p['days'] = np.array(['2024-12-30', '2024-12-31'])
        p['close'] = np.array([[100.], [120.]])
        p['codes'] = np.array(['US.TEST'])
        t = dict(code='US.TEST', entry='2024-12-30', exit='2024-12-31', side=1, pnl=18.8,
                 executions=[dict(time='2024-12-30', action='entry', price=100., shares=1.),
                             dict(time='2024-12-31', action='end', price=120., shares=1.)])
        self.assertEqual(P1.annual_marks(p, t, dict(buy_cost=0., sell_cost=.01)),
                         {'2024': 20., '2025': 0.})

    def test_short_borrow_is_charged_before_exit(self):
        p, _ = self.panel()
        p['days'] = np.array(['2024-12-30', '2024-12-31'])
        p['close'] = np.array([[100.], [90.]])
        p['codes'] = np.array(['US.TEST'])
        t = dict(code='US.TEST', entry='2024-12-30', exit='2024-12-31', side=-1, pnl=9.,
                 executions=[dict(time='2024-12-30', action='entry', price=100., shares=1.),
                             dict(time='2024-12-31', action='stop', price=90., shares=1.)])
        self.assertEqual(P1.annual_marks(p, t, dict(buy_cost=0., sell_cost=0., borrow_rate=2.52)),
                         {'2024': 9., '2025': 0.})


if __name__ == '__main__':
    unittest.main()
