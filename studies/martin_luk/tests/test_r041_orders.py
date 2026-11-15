"""Daily order contracts, including adversarial unknown intraday ordering."""
from dataclasses import replace
import unittest
from unittest.mock import patch

import numpy as np

from studies.martin_luk import wf05_engine as E
from studies.martin_luk.flow import r041_orders as O, r041_run as U
from studies.martin_luk.flow import r041_search as S


class R041Tests(unittest.TestCase):
    def market(self):
        days = np.array([f'2024-01-{i:02}' for i in range(1,26)])
        A = dict(days=days,dates=days,codes=np.array(['US.A']),e8_scale=np.ones(25))
        A.update({k:np.full((25,1),v) for k,v in
                  dict(open=100.,high=102.,low=99.,close=101.,adr=8.,e9=100.,e21=99.).items()})
        A['_stage_panel'] = dict(volume=np.full((25,1),100.))
        return A

    def test_plans_and_lists_ignore_every_current_and_future_price(self):
        A = self.market()
        context = dict(A=A,sources={'v5':(None,None,None,{str(A['days'][21]):['US.A']})},
                       ranked={str(A['days'][21]):['US.B','US.A']})
        names = U.shortlist(context,22,U.DEFAULT)
        expected = [O.pending(A,22,0,O.OrderPolicy(enabled=True,kind=k))
                    for k in ('breakout','ema9','ema21','ep')]
        B = {k:v[:22] if isinstance(v,np.ndarray) and len(v)==25 else v for k,v in A.items()}
        B['_stage_panel'] = dict(volume=A['_stage_panel']['volume'][:22])
        self.assertEqual(names,U.shortlist(dict(context,A=B),22,U.DEFAULT))
        self.assertEqual(expected,[O.pending(B,22,0,O.OrderPolicy(enabled=True,kind=k))
                                   for k in ('breakout','ema9','ema21','ep')])
        for k in ('open','high','low','close','e9','e21','adr'):
            A[k][22:] = np.nan
        self.assertEqual(expected,[O.pending(A,22,0,O.OrderPolicy(enabled=True,kind=k))
                                   for k in ('breakout','ema9','ema21','ep')])

    def test_breakout_gap_cap_limit_open_improvement_and_prior_volume(self):
        A = self.market()
        policy = O.OrderPolicy(enabled=True)
        plan = O.pending(A,22,0,policy)
        A['open'][22,0],A['high'][22,0],A['low'][22,0] = 103.,104.,102.
        e,_ = O.resolve(A,22,plan,policy,E.Rules())
        self.assertEqual(e[3],103.)
        self.assertIsNone(O.resolve(A,22,plan,replace(policy,gap_adr=.01),E.Rules())[0])
        policy = replace(policy,kind='ema9')
        plan = O.pending(A,22,0,policy)
        A['open'][22,0],A['low'][22,0] = 99.5,99.
        self.assertEqual(O.resolve(A,22,plan,policy,E.Rules())[0][3],99.5)
        policy = replace(policy,kind='ep',gap=.02)
        plan = O.pending(A,22,0,policy)
        A['_stage_panel']['volume'][22,0] = 1e9
        self.assertEqual(plan,O.pending(A,22,0,policy))

    def test_same_day_both_orders_stop_and_next_day_gap_is_worse(self):
        A = self.market()
        policy = O.OrderPolicy(enabled=True)
        A['high'][22,0],A['low'][22,0] = 110.,98.
        order,_ = O.resolve(A,22,O.pending(A,22,0,policy),policy,E.Rules())
        book = [[] for _ in A['days']]
        book[22] = [order]
        rules = E.Rules(intraday_kinds=O.INTRADAY,trail='',trims=())
        _,_,trades = E.simulate(A,{},rules,book,str(A['days'][22]),str(A['days'][24]),audit=True)
        self.assertEqual(trades[0]['why'],'stop_day0')
        self.assertEqual(trades[0]['executions'][-1]['price'],order[4])
        A['low'][22,0] = 101.
        book[22] = [O.resolve(A,22,O.pending(A,22,0,policy),policy,rules)[0]]
        A['open'][23,0] = 90.
        _,_,trades = E.simulate(A,{},rules,book,str(A['days'][22]),str(A['days'][24]),audit=True)
        self.assertEqual(trades[0]['executions'][-1]['price'],90.)

    def test_reclaim_is_close_batch_and_conservative_stop_is_explicit(self):
        A = self.market()
        policy = O.OrderPolicy(enabled=True,kind='ema9',reclaim=True)
        A['low'][22,0],A['close'][22,0] = 98.,105.
        e,_ = O.resolve(A,22,O.pending(A,22,0,policy),policy,E.Rules())
        self.assertEqual(e[3],105.)
        self.assertNotIn(e[5],O.INTRADAY)
        book = [[] for _ in A['days']]
        book[22] = [e]
        args = (A,{},E.Rules(trail='',trims=()),book,str(A['days'][22]),str(A['days'][22]))
        with self.assertRaisesRegex(ValueError,'same-day stop'):
            E.simulate(*args)
        _,_,trades = E.simulate(*args,audit=True,conservative_close_day0=True)
        self.assertEqual(trades[0]['why'],'stop_day0')

    def test_disabled_default_never_creates_a_pending_order(self):
        self.assertIsNone(O.pending(self.market(),22,0,O.OrderPolicy()))

    def test_explicit_disabled_switch_routes_to_unchanged_RU(self):
        expected = ({},None,[],0.)
        context = dict(A={})
        with patch.object(U.F,'run_account',return_value=expected) as run:
            self.assertEqual(U.run_account(context,dict(U.DEFAULT,enabled=False))[:4],expected)
            run.assert_called_once_with(context,lev='L2.8',level=2,window=None)

    def test_search_capture_keeps_values_above_one(self):
        A = dict(days=np.array(['2024-01-02','2024-01-03','2024-01-04','2024-01-05']),
                 codes=np.array(['US.A']),close=np.array([[100.],[80.],[150.],[200.]]))
        ac = dict(curve=dict(days=list(A['days']),equity=[1.]*4),trades=[dict(side=1,code='US.A',
             executions=[dict(time='2024-01-03',action='entry',shares=.01,price=50.)])])
        legs = [dict(key='a',code='US.A',first=1,peak=3)]
        self.assertAlmostEqual(S.raw_captures(A,ac,legs)['a'],2.)

    def test_cluster_behavior_merges_both_windows(self):
        b = dict(entries=2,closed=2,long_entries=2,single_peak=.3,gross_peak=2.,concurrent_peak=2,
                 gross_mean=1.,concurrent_mean=1.,win_rate=.5,mean_win=.1,mean_loss=-.02,
                 holding_win=5.,holding_loss=1.,attempts={'filled':2},stop_width_mean=.02,
                 stop_width_median=.02,loss_groups={'other':dict(n=1,loss_sum=-.02,mean_loss=-.02)})
        other = dict(b,entries=4,closed=4,long_entries=4,attempts={'filled':4},
                     loss_groups={'other':dict(n=2,loss_sum=-.04,mean_loss=-.02)})
        actual = S.combine([(b,10),(other,20)])
        self.assertEqual(actual['attempts']['filled'],6)
        self.assertEqual(actual['loss_groups']['other']['n'],3)
        self.assertAlmostEqual(actual['loss_groups']['other']['loss_sum'],-.06)
        self.assertIsNone(actual['stop_width_median'])


if __name__ == '__main__':
    unittest.main()
