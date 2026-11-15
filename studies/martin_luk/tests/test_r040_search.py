"""Observable risk budget and admission checks for R040."""
from dataclasses import replace
import unittest

import numpy as np

from studies.martin_luk import wf05_engine as E
from studies.martin_luk.flow.r040_fit import DEFAULT, order, RetryGate


class R040Tests(unittest.TestCase):
    def test_long_budget_is_capped_without_changing_initial_fill_or_short_budget(self):
        days = np.array(['2024-01-02','2024-01-03','2024-01-04'])
        close = np.array([[100.,100.],[103.,99.],[102.,98.]])
        px = dict(dates=days,codes=np.array(['US.A','US.B']),open=close,
                  close=close,high=close+.2,low=close-.2)
        book = [[((0,),0,1,100.,95.,'long'),((1,),1,-1,100.,105.,'short')],[],[]]
        base = E.Rules(proof_risk=True,probe_hard_mult=1,stop_sizing_1r=True,
                       winner_target_weight=.30,proof_add_max=0,trims=(),trail='',max_gross=2.8)
        records = []
        for rules in (base,replace(base,proof_risk_cap=.002)):
            _,_,trades = E.simulate(px,{},rules,book,days[0],days[-1],audit=True)
            records.append({t['side']:t for t in trades})
        old,new = records
        self.assertEqual(old[1]['executions'][0],new[1]['executions'][0])
        self.assertLess(new[1]['risk_budget'],old[1]['risk_budget'])
        self.assertAlmostEqual(new[1]['risk_budget'],.002)
        add = next(e for e in new[1]['executions'] if e['action']=='add')
        self.assertLessEqual(add['risk_at_stop'],.002+1e-12)
        self.assertEqual(old[-1],new[-1])

    def test_filters_change_only_long_orders_and_risk_is_not_cancelled(self):
        A = dict(close=np.array([[100.],[104.]]),open=np.array([[100.],[102.]]),
                 low=np.array([[99.],[99.]]),adr=np.full((2,1),8.),e8_scale=np.array([1.,.5]))
        e = ((0,),0,1,104.,99.,'long',None,None,.3)
        theta = dict(DEFAULT,initial_mode='risk',initial_risk=.004,stop_cap=.025)
        actual = order(A,1,e,E.Rules(),theta)
        self.assertAlmostEqual((actual[3]-actual[4])/actual[3],.025)
        self.assertAlmostEqual(actual[9]*.005*.5,.004)
        self.assertIsNone(order(A,1,e,E.Rules(),dict(theta,skip_width=.03)))
        short = (*e[:2],-1,*e[3:])
        self.assertIs(order(A,1,short,E.Rules(),theta),short)

    def test_invalid_budget_rejected(self):
        for cap in (-.01,1.,float('nan')):
            with self.assertRaisesRegex(ValueError,'proof risk cap'):
                E.simulate(dict(open=None,high=None,low=None,close=None,dates=np.array(['2024-01-02'])),
                           {},E.Rules(proof_risk_cap=cap),[], '2024-01-02','2024-01-02')

    def test_retry_limit_counts_completed_fills_and_resets_after_primary_trade(self):
        days = np.array([f'2024-01-{d:02}' for d in range(2,9)])
        A = dict(days=days,codes=np.array(['US.TEST']),close=np.full((7,1),100.),
                 open=np.full((7,1),100.),high=np.full((7,1),99.),low=np.full((7,1),98.),
                 adr=np.full((7,1),5.),e9=np.full((7,1),99.),e21=np.full((7,1),98.),e8_scale=np.ones(7))
        primary = dict(code='US.TEST',side=1,kind='initial',entry=days[0],exit=days[1],why='stop')
        gate = RetryGate(A,E.Rules(),dict(DEFAULT,retry_max=1))
        self.assertEqual(len(gate(2,[],{},[primary])),1)
        self.assertEqual(len(gate(3,[],{},[primary])),1)  # An offered order consumes no retry.
        retry = dict(primary,kind='r039_retry',entry=days[2],exit=days[3])
        self.assertEqual(gate(4,[],{},[primary,retry]),[])
        newer = dict(primary,entry=days[4],exit=days[5])
        self.assertEqual(len(gate(6,[],{},[primary,retry,newer])),1)


if __name__ == '__main__':
    unittest.main()
