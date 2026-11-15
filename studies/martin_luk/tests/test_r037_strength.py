"""Causal signal and actual partial/full exit checks for R037."""
import unittest
import numpy as np

from studies.martin_luk import rflow_strength as S, rflow_evaluator as E, wf05_engine as W


class StrengthTests(unittest.TestCase):
    def test_prefix_and_record_volume(self):
        close=np.full((260,2),100.)
        close[254:,0]=130.
        volume=np.ones_like(close)
        volume[254,0]=2.
        a=dict(close=close,e9=np.full_like(close,100.),adr=np.full_like(close,5.),
               _stage_panel={'turnover':volume})
        full=S.signals(a)
        self.assertTrue(full['strength_volume'][254,0])
        self.assertTrue(full['strength_stretch'][254,0])
        self.assertFalse(full['strength_volume'][254,1])
        cut={k:v[:255] if isinstance(v,np.ndarray) else {n:x[:255] for n,x in v.items()} for k,v in a.items()}
        for key,value in S.signals(cut).items():
            np.testing.assert_array_equal(value,full[key][:255])

    def test_signals_reach_real_matching_engine(self):
        close=np.array([[100.],[110.],[115.],[120.]])
        a=dict(days=np.array(['2024-01-02','2024-01-03','2024-01-04','2024-01-05']),
            codes=np.array(['US.TEST']),open=close,high=close,low=close,close=close,
            e9=np.full_like(close,90.),e21=np.full_like(close,90.),e8_scale=np.ones(4),
            sell=np.array([[False],[True],[False],[False]]))
        book=[[((0,),0,1,100.,95.,'test')],[],[],[]]
        base=W.Rules(max_gross=1.,risk=.01,trims=(),trail='',add_r=0.,add_signal='',margin_rate=0.)
        from dataclasses import replace
        for fields,action in ((dict(exit_signal='sell'),'signal'),
                              (dict(trim_signal='sell',trim_signal_frac=.15,trim_signal_max=1),'signal_trim')):
            ac,_=E.simulate(a,book,replace(base,**fields),{},'2024-01-05')
            events=ac['trades'][0]['executions']
            sold=next(e for e in events if e['action']==action)
            self.assertEqual(sold['time'],'2024-01-03')
            self.assertEqual(sold['price'],110.)
            self.assertAlmostEqual(sold['shares']/events[0]['shares'],1. if action=='signal' else .15)


if __name__=='__main__':
    unittest.main()
