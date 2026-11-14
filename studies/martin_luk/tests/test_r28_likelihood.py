"""Likelihood curves, fold isolation and same-close causal execution."""
import unittest
import numpy as np
from studies.martin_luk import rflow_likelihood as L


class LikelihoodTests(unittest.TestCase):
    def test_neutral_market_and_middle_preference(self):
        x=np.arange(100.)
        neutral=L.curve(x,x,10)
        np.testing.assert_allclose(neutral['ratio'],1.)
        middle=L.curve(x,np.arange(40.,60.),10)
        self.assertEqual(middle['preference'],'中段')
        self.assertLess(middle['ratio'][-1],max(middle['ratio']))
        np.testing.assert_allclose(np.dot(np.asarray(middle['market'])/100,middle['ratio']),1)
        self.assertEqual(L.curve(np.zeros(100),np.zeros(12),10)['ratio'],[1.])
        self.assertEqual(len(L.curve(np.r_[np.zeros(90),np.ones(10)],np.ones(12),10)['ratio']),2)

    def test_feature_and_orders_use_today_and_never_tomorrow(self):
        from studies.martin_luk.tests.test_r26_bands_timing import BandTimingTests
        p=BandTimingTests().panel(); q=np.arange(95)+100.
        whole=L.stock_features(p,0,q)
        cut={k:v if k=='codes' else v[:75] for k,v in p.items()}
        prefix=L.stock_features(cut,0,q[:75])
        for n in L.FIELDS:
            if n not in ('option_volume','h4_history'):
                np.testing.assert_allclose(prefix[n],whole[n][:75],equal_nan=True)
        # Today's selected name buys at this close even below yesterday's high.
        A=dict(p,adr=np.full((95,1),8.))
        picks={str(p['days'][74]):['US.TEST']}
        book,_=L.entry_book(A,picks)
        self.assertEqual(book[74][0][3],float(p['close'][74,0]))
        shorter,_=L.entry_book(dict(cut,adr=A['adr'][:75]),picks)
        self.assertEqual(book[:75],shorter)
        A['close'][75:]=1e9
        self.assertEqual(book[:75],L.entry_book(A,picks)[0][:75])

    def test_today_changes_list_future_does_not_and_same_quantity_deduplicates(self):
        cube=np.zeros((4,2,len(L.FIELDS)));cube[:,:,L.FI['basic']]=1
        curve=dict(name='perf1_pct',offset=0,edges=[0.5],ratio=[.1,2.])
        model=dict(dimensions=[curve]);fitted={'crossfit':{'2024':{'10':model}}}
        days=['2023-12-29','2024-01-02','2024-01-03','2024-01-04']
        cube[1,1,L.FI['perf1_pct']]=1
        # K3 cannot distinguish 2 names, but their order must use today's feature.
        picks=L.select(cube,days,['US.A','US.B'],fitted,'L1')
        self.assertEqual(picks['1'],['US.B','US.A'])
        cube[2:]=np.nan
        self.assertEqual(picks['1'],L.select(cube,days,['US.A','US.B'],fitted,'L1')['1'])
        market=np.tile(np.arange(100.)[:,None],(1,len(L.VIEWS)))
        fitted_model=L.fit(market,market[-10:],10)
        self.assertEqual(len(fitted_model['dimensions']),1)
        self.assertTrue(fitted_model['rejected'])


if __name__=='__main__': unittest.main()
