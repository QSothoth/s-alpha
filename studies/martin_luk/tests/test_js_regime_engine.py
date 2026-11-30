"""选择期合成行情：动态规则只改变新开限制与持仓管理。"""
from dataclasses import replace
import unittest

import numpy as np
from studies.martin_luk import wf05_engine as E


class RegimeEngineTests(unittest.TestCase):
    def replay(self, callback=None):
        days = np.array(['2024-01-02', '2024-01-03', '2024-01-04', '2024-01-05'])
        close = np.full((4, 3), 100.)
        px = dict(dates=days, codes=np.array(['US.A', 'US.B', 'US.C']),
                  close=close, open=close.copy(), high=close+1, low=close-1)
        rules = E.Rules(risk=.01, max_position=.3, max_open=3, max_gross=2.8,
                        trail='', trims=(), buy_cost=0., sell_cost=0., margin_rate=0.)
        book = [[((j,), j, 1, 100., 90., 'probe', None, None, .05) for j in (0, 1)],
                [((2,), 2, 1, 100., 90., 'probe', None, None, .05)], [], []]
        return E.simulate(px, {}, rules, book, days[0], days[-1], audit=True,
                          joint_policy=None if callback is None else lambda d,j,k: callback(rules,d,j,k))

    def test_explicit_none_keeps_frozen_route(self):
        base = self.replay()
        fixed = self.replay(lambda r,d,j,k: r)
        np.testing.assert_array_equal(base[0], fixed[0])
        self.assertEqual(base[2], fixed[2])

    def test_lower_slot_limit_blocks_new_without_selling_existing(self):
        calls = []
        def policy(r,d,j,k):
            calls.append((d,j,k))
            return replace(r, max_open=1 if d else 3)
        _, _, trades = self.replay(policy)
        self.assertEqual([t['code'] for t in trades], ['US.A', 'US.B'])
        self.assertTrue(all(t['why']=='end' for t in trades))
        self.assertEqual([x for x in calls if x[1] is None], [(d,None,None) for d in range(4)])
        self.assertIn((1,0,'probe'), calls)

    def test_stock_rules_control_admitted_position_size(self):
        _, _, trades = self.replay(lambda r,d,j,k: replace(r,max_position=.02) if j==0 else r)
        a = next(t for t in trades if t['code']=='US.A')
        b = next(t for t in trades if t['code']=='US.B')
        self.assertLess(a['executions'][0]['shares'],b['executions'][0]['shares'])

    def test_stock_confirmation_uses_current_policy(self):
        days = np.array(['2024-01-02', '2024-01-03', '2024-01-04'])
        close = np.array([[100.], [104.], [108.]])
        px = dict(dates=days, codes=np.array(['US.A']), close=close,
                  open=close.copy(), high=close+.5, low=close-1)
        rules = E.Rules(joint_search=True, trial_pool_risk=.01, risk=.001,
                        max_position=.3, max_gross=2.8, proof_risk=True,
                        winner_target_weight=.3, joint_confirm_days=1,
                        trail='', trims=(), buy_cost=0., sell_cost=0., margin_rate=0.)
        book = [[((0,),0,1,100.,98.,'probe',None,None,.05)], [], []]
        def run(policy):
            return E.simulate(px, {}, rules, book, days[0], days[-1], audit=True,
                              joint_policy=policy)[2][0]
        regular = run(None)
        delayed = run(lambda d,j,k: replace(rules,joint_confirm_days=2) if j is not None else rules)
        self.assertEqual(regular['confirmed_day'], days[1])
        self.assertEqual(delayed['confirmed_day'], days[2])
