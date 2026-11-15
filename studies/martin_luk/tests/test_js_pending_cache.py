"""选择期合成订单验证：快速计划与原计划产生相同OHLC成交结果。"""
from dataclasses import replace
from unittest.mock import patch
import unittest

import numpy as np
from studies.martin_luk import wf05_engine as E
from studies.martin_luk.flow import js1_system as J

O=J.U.O


class PendingCacheTests(unittest.TestCase):
    def market(self):
        n=45
        c=np.arange(n,dtype=float)[:,None]*.1+100.
        return dict(close=c,open=c.copy(),high=c+1,low=c-5,adr=np.full_like(c,4.),
                    e9=c-.5,e21=c-1,e8_scale=np.ones(n),codes=np.array(['US.A']),
                    _stage_panel={'volume':np.full_like(c,100.)})

    def fast(self,A,d,policy):
        gate=J.Orders.__new__(J.Orders);gate.A=A
        return gate.pending(d,0,policy)

    def equivalent(self,A,policy,d=30):
        fast=self.fast(A,d,policy);original=O.pending(A,d,0,policy)
        if original is None:
            self.assertIsNone(fast)
            return None
        self.assertEqual(replace(fast,volume_ok=False),replace(original,volume_ok=False))
        expected=O.resolve(A,d,original,policy,E.Rules(),rank=3)
        self.assertEqual(O.resolve(A,d,fast,policy,E.Rules(),rank=3),expected)
        return expected

    def policies(self):
        for n in (1,2,5,10,20):
            for eps in (0.,.005):yield O.OrderPolicy(enabled=True,n=n,epsilon=eps)
        for kind in ('ema9','ema21'):
            for delta in (-.01,0.,.01):yield O.OrderPolicy(enabled=True,kind=kind,delta=delta)

    def test_all_breakout_windows_and_ema_levels_match_resolved_orders(self):
        for policy in self.policies():
            with self.subTest(policy=policy):
                A=self.market();plan=O.pending(A,30,0,policy)
                A['open'][30,0]=plan.level
                A['high'][30,0]=plan.level+1
                A['low'][30,0]=plan.level-.1
                self.assertEqual(self.equivalent(A,policy)[1],'triggered')

    def test_gap_untriggered_and_same_day_stop_match(self):
        for policy in self.policies():
            for scenario in ('gap','untriggered','stop'):
                with self.subTest(policy=policy,scenario=scenario):
                    A=self.market();plan=O.pending(A,30,0,policy);level=plan.level
                    A['open'][30,0]=level
                    A['high'][30,0]=level+1
                    A['low'][30,0]=level-.1
                    if scenario=='gap':
                        A['open'][30,0]=level+2*plan.adr
                        A['high'][30,0]=A['open'][30,0]+1
                        A['low'][30,0]=A['open'][30,0]-.1
                    elif scenario=='untriggered':
                        if policy.kind=='breakout':
                            A['open'][30,0]=level-2;A['high'][30,0]=level-1;A['low'][30,0]=level-3
                        else:
                            A['open'][30,0]=level+2;A['high'][30,0]=level+3;A['low'][30,0]=level+1
                    else:A['low'][30,0]=level-10
                    result=self.equivalent(A,policy)
                    if scenario=='stop':self.assertIsNotNone(result[0][6])
                    elif scenario=='untriggered':self.assertEqual(result,(None,'untriggered'))
                    elif policy.kind=='breakout':self.assertEqual(result,(None,'gap_limit'))

    def test_missing_nonpositive_history_and_session_prices_match(self):
        for policy in self.policies():
            for field in ('close','low','adr','high' if policy.kind=='breakout' else 'e9' if policy.kind=='ema9' else 'e21'):
                for bad in (np.nan,0.,-1.):
                    with self.subTest(policy=policy,field=field,bad=bad):
                        A=self.market();A[field][29,0]=bad
                        self.assertIsNone(self.equivalent(A,policy))
            for field in ('open','high','low'):
                A=self.market();A[field][30,0]=np.nan
                self.assertEqual(self.equivalent(A,policy),(None,'missing_ohlc'))
            self.assertIsNone(self.fast(self.market(),20,policy))
        self.assertIsNone(self.fast(self.market(),30,O.OrderPolicy(enabled=False)))

    def test_plan_ignores_current_future_rows_and_matches_truncated_input(self):
        for policy in self.policies():
            A=self.market();expected=self.fast(A,30,policy)
            truncated={k:({name:v[:30] for name,v in value.items()} if isinstance(value,dict)
                         else value[:30] if isinstance(value,np.ndarray) and k!='codes' else value)
                       for k,value in A.items()}
            self.assertEqual(self.fast(truncated,30,policy),expected)
            for key,value in A.items():
                if isinstance(value,np.ndarray) and key!='codes':value[30:]=-999.
            A['_stage_panel']['volume'][30:]=np.nan
            self.assertEqual(self.fast(A,30,policy),expected)

    def test_ep_keeps_original_volume_aware_planner(self):
        A=self.market();policy=O.OrderPolicy(enabled=True,kind='ep',gap=.02)
        expected=O.pending(A,30,0,policy)
        with patch.object(O,'pending',wraps=O.pending) as original:
            actual=self.fast(A,30,policy)
            self.assertEqual(actual,expected)
            original.assert_called_once_with(A,30,0,policy)
        A['open'][30,0]=expected.level+1;A['high'][30,0]=expected.level+2
        self.assertEqual(O.resolve(A,30,actual,policy,E.Rules()),
                         O.resolve(A,30,expected,policy,E.Rules()))


if __name__=='__main__':unittest.main()
