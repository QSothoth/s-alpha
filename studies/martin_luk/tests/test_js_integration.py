"""选择期小数组验证行情状态到实际候选订单的接线。"""
from datetime import date, timedelta
from unittest.mock import patch
import unittest

import numpy as np
from studies.martin_luk import wf05_engine as E
from studies.martin_luk.flow import js1_system as J, js_regime as R


class IntegrationTests(unittest.TestCase):
    def fixture(self,n=30,m=1):
        days=[str(date(2024,1,1)+timedelta(days=d)) for d in range(n)]
        A=dict(days=np.array(days),codes=np.array(['US.A','US.B','US.C'][:m]))
        A.update({k:np.full((n,m),v) for k,v in dict(close=105.,high=106.,low=104.,open=105.,
                 e9=104.,e21=103.,e50=100.,adr=4.).items()})
        A['high'][0]=100.
        A['_stage_panel']={'volume':np.full((n,m),10.)}
        x=dict(A=A,days=days,di={d:i for i,d in enumerate(days)},names=set(A['codes']),
            recognition={'2024':dict(scores={'likelihood':np.ones((n,m))},basic=np.ones((n,m),bool),
            ranks={'likelihood':np.tile(np.arange(m,dtype=np.uint16),(n,1))})},
            native=[{} for _ in days],highs={10:np.full((n,m),100.)},v20=np.full((n,m),10.))
        t=dict(J.DEFAULT,P=True,E=False,H=False,V=False,EP=False,I=False,N=False,supply='union')
        return A,x,t

    def test_zero_daily_state_blocks_close_and_pending_long_orders(self):
        A,x,t=self.fixture(n=100)
        cache=R.RegimeCache(market_score=np.ones(100),market_extension=np.zeros(100),relative=np.zeros(100),
            stock_score=np.ones((100,1)),stock_extension=np.zeros((100,1)),
            theme_score=np.ones((100,1)),theme_extension=np.zeros((100,1)))
        t.update(regime_states=2,regime_strength=20.,regime_shrinkage=1.,daily=2,regime_1_daily=-1.)
        regime=cache.bind(t,np.ones(100,bool))
        gate=J.Orders(x,A,E.Rules(),t,'2024',0,None,targets={1:[0]},regime=regime)
        ordinary=J.Orders(x,A,E.Rules(),t,'2024',0,None,targets={1:[0]})
        entry=((0,),0,1,105.,100.,'pending',None)
        with patch.object(J.Orders,'pending',return_value=object()),patch.object(J.U.O,'resolve',return_value=(entry,'filled')):
            self.assertTrue(ordinary.morning(1,[],{},[]))
            self.assertEqual(gate.morning(1,[],{},[]),[])
        self.assertTrue(ordinary.close(1,[],{},[]))
        self.assertEqual(gate.close(1,[],{},[]),[])

    def test_forced_short_obeys_state_gate_and_requested_risk(self):
        A,x,t=self.fixture()
        entry=((1,),0,-1,105.,110.,'s_r036_close',None)
        class Regime:
            allowed=False
            def behavior(self,d,j=None,night=False):
                return dict(t,short=self.allowed,initial_risk=t['initial_risk']*(2 if j is None else .5))
        regime=Regime();t['supply']='close'
        gate=J.Orders(x,A,E.Rules(),t,'2024',0,None,regime=regime)
        self.assertEqual(gate.morning(1,[entry],{},[]),[])
        regime.allowed=True
        admitted=gate.morning(1,[entry],{},[])
        self.assertEqual(len(admitted),1)
        # The engine multiplies this order factor by the market's daily risk.
        effective_risk=admitted[0][9]*regime.behavior(1)['initial_risk']
        self.assertAlmostEqual(effective_risk,t['short_risk']*.5)

    def test_pruned_pool_keeps_stock_and_etf_shape_candidates(self):
        A,x,t=self.fixture(m=3);x['names']={'US.C'}
        x['native'][20]={2:('native',)}
        x['highs'][10][:]=[1000.,1000.,100.]
        def append_etf(small):
            out=dict(small,codes=np.append(small['codes'],'US.TQQQ'))
            for k,v in small.items():
                if isinstance(v,np.ndarray) and v.ndim==2:
                    out[k]=np.column_stack((v,np.full(len(v),200. if k!='adr' else 4.)))
            out['_stage_panel']={'volume':np.column_stack((small['_stage_panel']['volume'],np.full(len(A['days']),10.)))}
            return out
        with patch.object(J.P,'with_etf',side_effect=append_etf):local=J.level_zero(x)
        t.update(P=False,N=True)
        gate=J.Orders(local,local['A'],E.Rules(),t,'2024',0,None)
        self.assertEqual([gate.codes[j] for j in gate.shape(20,[0,1])],['US.C'])
        t.update(N=False,V=True)
        self.assertEqual([gate.codes[j] for j in gate.shape(20,[0,1])],['US.C'])

    def test_external_iwm_changes_market_state_without_equity_etf_columns(self):
        n=60;c=np.full((n,1),100.)
        A=dict(close=c,high=c+1,low=c-1,adr=np.full_like(c,2.),codes=['US.A'])
        def index(close):return dict(close=close,high=close+1,low=close-1,adr=np.full(n,2.))
        q=index(np.full(n,100.));up=index(np.arange(n,dtype=float)+100.)
        down=index(200.-np.arange(n,dtype=float))
        p=dict(J.DEFAULT,regime_states=3,regime_threshold=.25)
        train=np.arange(n)<30
        bullish=R.prepare(A,indexes={'QQQ':q,'IWM':up}).bind(p,train)
        bearish=R.prepare(A,indexes={'QQQ':q,'IWM':down}).bind(p,train)
        self.assertEqual(bullish.market(n-1),2)
        self.assertEqual(bearish.market(n-1),0)


if __name__=='__main__':unittest.main()
