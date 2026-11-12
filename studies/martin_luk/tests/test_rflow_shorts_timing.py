import unittest
from unittest.mock import patch

import numpy as np

from studies.martin_luk import rflow_shorts, wf05_engine
from studies.trader_replication import shorts


class ShortExecutionTimingTests(unittest.TestCase):
    def setUp(self):
        self.days = np.array(['2024-01-02', '2024-01-03', '2024-01-04', '2024-01-05'])
        self.A = {'days': self.days, 'codes': np.array(['US.A']),
                  'open': np.array([[10.], [9.8], [9.5], [10.6]]),
                  'high': np.array([[10.1], [10.2], [9.9], [10.7]]),
                  'low': np.array([[9.9], [9.5], [9.], [10.4]]),
                  'close': np.array([[10.], [9.7], [9.2], [10.6]]),
                  'to20': np.full((4, 1), 1e8), 'adr': np.full((4, 1), 10.)}
        self.armed = np.array([[False], [True], [False], [False]])
        self.level = np.full((4, 1), 10.)
        self.rules = wf05_engine.Rules(risk=.005, max_gross=2.8, max_open=11, max_position=.3,
            trail='e9', stop_ema_only=True, stop_ema_buffer=.01, trail_strict=True,
            management_by_kind={'s_Z15': {'trail': 'e9', 'stop_ema_only': False,
                                         'stop_ema_buffer': -1., 'trail_strict': False}},
            intraday_kinds=('s_Z15',), short_trims=(), short_trim_day=1, short_trim_day_frac=.5,
            short_max_days=5, buy_cost=0., sell_cost=0., margin_rate=0., borrow_rate=0.)

    def run_book(self, A):
        book = shorts.short_entries(A, {'Z15': {'armed': self.armed, 'level': self.level}}, {'stop_w': .05})
        px = {key: A[key] for key in ('open', 'high', 'low', 'close', 'codes')}
        px['dates'] = self.days
        ema = {'e9': np.array([[10.], [9.8], [9.5], [10.]])}
        _, _, trades = wf05_engine.simulate(px, ema, self.rules, book, self.days[0], self.days[-1], audit=True)
        return trades

    def test_limit_entry_then_next_close_partial_and_gap_cover(self):
        trade = self.run_book(self.A)[0]
        executions = trade['executions']
        self.assertEqual([(x['time'], x['action']) for x in executions],
                         [('2024-01-03', 'entry'), ('2024-01-04', 'day_trim'),
                          ('2024-01-05', 'gap_stop')])
        self.assertEqual([x['price'] for x in executions], [10., 9.2, 10.6])
        self.assertAlmostEqual(executions[1]['shares'], executions[0]['shares']/2)

    def test_same_day_stop_occurs_after_limit_entry(self):
        A = dict(self.A, high=self.A['high'].copy())
        A['high'][1, 0] = 10.6
        trade = self.run_book(A)[0]
        self.assertEqual([(x['time'], x['action'], x['price']) for x in trade['executions']],
                         [('2024-01-03', 'entry', 10.), ('2024-01-03', 'stop_day0', 10.5)])

    def test_fifty_retest_waits_for_a_closed_break_and_is_consumed_on_first_touch(self):
        close = np.array([11., 9., 9., 9., 11., 9., 9.])[:, None]
        high = np.array([11., 11., 10., 10., 11., 11., 10.])[:, None]
        ready = rflow_shorts.first_ready(close, high, np.full_like(close, 10.))
        self.assertEqual(np.flatnonzero(ready[:, 0]).tolist(), [2, 6])
        selected_z, selected_f = rflow_shorts.choose_preopen(np.zeros_like(ready), ready,
                                                             np.full_like(close, 1e8))
        self.assertFalse(selected_z.any())
        self.assertEqual(np.flatnonzero(selected_f[:, 0]).tolist(), [2, 6])

    def test_short_and_long_share_the_position_limit(self):
        A = {key: value.copy() if isinstance(value, np.ndarray) else value for key, value in self.A.items()}
        for key in ('open', 'high', 'low', 'close'):
            A[key] = np.column_stack((A[key], np.full(4, 10.)))
        A['codes'] = np.array(['US.A', 'US.B'])
        book = [[], [(0, 0, -1, 10., 10.5, 's_Z15'), (1, 1, 1, 10., 9.5, 'long')], [], []]
        px = {key: A[key] for key in ('open', 'high', 'low', 'close', 'codes')}
        px['dates'] = self.days
        ema = {'e9': np.full((4, 2), 10.)}
        rules = wf05_engine.Rules(max_open=1, max_gross=2.8, trail='', intraday_kinds=('s_Z15',),
                                  buy_cost=0., sell_cost=0., margin_rate=0.)
        _, _, trades = wf05_engine.simulate(px, ema, rules, book, self.days[0], self.days[-1], audit=True)
        self.assertEqual([t['code'] for t in trades], ['US.A'])

    def test_short_configuration_preserves_long_rules(self):
        B = dict(self.A, e9=np.full((4, 1), 10.), e21=np.full((4, 1), 10.),
                 e50=np.full((4, 1), 10.), rank_pool=np.ones((4, 1), bool), pr21=np.ones((4, 1)))
        with patch.object(rflow_shorts, 'features', return_value=B), \
             patch.object(rflow_shorts.replicate, 'pool_for', return_value=np.ones((4, 1), bool)), \
             patch.object(rflow_shorts.shorts, 'gate_days', return_value=np.ones(4, bool)), \
             patch.object(rflow_shorts, 'level_z15', return_value={'armed': self.armed, 'level': self.level}):
            _, rules = rflow_shorts.build(self.A, '.', [[] for _ in self.days], self.rules, 'Z15')
            _, fifty = rflow_shorts.build(self.A, '.', [[] for _ in self.days], self.rules, 'F50')
        self.assertEqual((rules.risk, rules.max_open, rules.max_gross, rules.max_position), (.005, 11, 2.8, .3))
        self.assertTrue(rules.stop_ema_only)
        self.assertTrue(rules.trail_strict)
        self.assertFalse(rules.management_by_kind['s_Z15']['stop_ema_only'])
        self.assertEqual(rules.management_by_kind['s_Z15']['max_position'], .5)
        self.assertEqual(fifty.management_by_kind['s_Z50']['max_position'], .35)

    def test_daily_short_limit_is_applied_after_qualifying_orders(self):
        B = dict(self.A, e9=np.full((4, 1), 10.), e21=np.full((4, 1), 10.),
                 e50=np.full((4, 1), 10.), rank_pool=np.ones((4, 1), bool), pr21=np.ones((4, 1)))
        entries = [[], [(3., 0, -1, 10., 10.5, 's_Z15'), (1., 0, -1, 10., 10.5, 's_Z15'),
                         (2., 0, -1, 10., 10.5, 's_Z15')], [], []]
        with patch.object(rflow_shorts, 'features', return_value=B), \
             patch.object(rflow_shorts.replicate, 'pool_for', return_value=np.ones((4, 1), bool)), \
             patch.object(rflow_shorts.shorts, 'gate_days', return_value=np.ones(4, bool)), \
             patch.object(rflow_shorts, 'level_z15', return_value={'armed': self.armed, 'level': self.level}), \
             patch.object(rflow_shorts.shorts, 'short_entries', return_value=entries):
            one, _ = rflow_shorts.build(self.A, '.', [[] for _ in self.days], self.rules, 'Z15')
            two, _ = rflow_shorts.build(self.A, '.', [[] for _ in self.days], self.rules, 'Z15', max_daily=2)
        self.assertEqual([entry[0][1] for entry in one[1]], [1.])
        self.assertEqual([entry[0][1] for entry in two[1]], [1., 2.])

    def test_diagnostics_count_short_pnl_and_gross_exposure(self):
        trade = {'entry': self.days[0], 'exit': self.days[1], 'code': 'US.A', 'side': -1,
                 'kind': 's_Z15', 'why': 'stop', 'pnl': -.01,
                 'executions': [{'time': self.days[0], 'action': 'entry', 'price': 10., 'shares': .02},
                                {'time': self.days[1], 'action': 'stop', 'price': 10.5, 'shares': .02}]}
        account = {'trades': [trade], 'curve': {'days': self.days[:2].tolist(), 'equity': [1., .99]},
                   'attempts': []}
        result = rflow_shorts.diagnostics(self.A, {'trades': []}, account)['2024']
        self.assertEqual((result['short_entries'], result['short_closed_pnl']), (1, -.01))
        self.assertAlmostEqual(result['max_gross'], .2)
        self.assertAlmostEqual(result['max_single'], .2)


if __name__ == '__main__':
    unittest.main()
