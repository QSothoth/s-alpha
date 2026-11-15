"""JS1 observable probe budgets, staged adds and temporal contracts."""
from dataclasses import replace
import unittest
from unittest.mock import patch

import numpy as np

from studies.martin_luk import wf05_engine as E
from studies.martin_luk.flow import js1_system as J


class JointTests(unittest.TestCase):
    def replay(self, steps=3, pool=.001, confirm_days=1, end=5):
        days=np.array([f'2024-01-{d:02}' for d in range(2,8)])
        close=np.array([[100.,100.],[104.,100.],[108.,100.],[112.,100.],[116.,100.],[120.,100.]])
        px=dict(dates=days,codes=np.array(['US.A','US.B']),close=close,
                open=close.copy(),high=close+.5,low=close-1)
        rules=E.Rules(joint_search=True,trial_pool_risk=pool,risk=.02,max_position=.3,
            max_gross=2.8,proof_risk=True,winner_target_weight=.3,proof_add_max=2,
            joint_confirm_days=confirm_days,joint_add_steps=steps,joint_budget_mult=2.,
            joint_confirm_r=1.,joint_confirm_position=.5,joint_add_spacing_r=1.,
            trail='',trims=(),buy_cost=0.,sell_cost=0.,margin_rate=0.)
        book=[[] for _ in days]
        for d in (0,2):
            book[d]=[((0,),j,1,100.,98.,'probe',None,None,.05) for j in (0,1)]
        track={}
        curve,dates,trades=E.simulate(px,{},rules,book,str(days[0]),str(days[end]),audit=True,track=track)
        return curve,dates,trades,track

    def test_trial_budget_released_by_confirmation_and_three_actual_steps(self):
        _,_,trades,_=self.replay()
        a=next(t for t in trades if t['code']=='US.A')
        b=next(t for t in trades if t['code']=='US.B')
        self.assertEqual(b['entry'],'2024-01-04')
        adds=[e for e in a['executions'] if e['action']=='add']
        self.assertEqual(len(adds),3)
        self.assertEqual([e['time'] for e in adds],['2024-01-03','2024-01-04','2024-01-05'])
        self.assertAlmostEqual(a['risk_budget'],.002)
        self.assertTrue(all(e['risk_at_stop']<=a['risk_budget']+1e-12 for e in adds))

    def test_confirmation_delay_and_true_execution_prefix(self):
        full=self.replay(confirm_days=3)
        a=next(t for t in full[2] if t['code']=='US.A')
        self.assertEqual(a['confirmed_day'],'2024-01-05')
        short=self.replay(confirm_days=3,end=3)
        np.testing.assert_allclose(full[0][:4],short[0],rtol=0,atol=1e-12)
        actual=[e for e in a['executions'] if e['time']<='2024-01-05' and e['action']!='end']
        expected=[e for e in short[2][0]['executions'] if e['action']!='end']
        self.assertEqual(actual,expected)

    def test_explicit_disable_keeps_RU_route(self):
        expected=({},None,[],0.)
        with patch.object(J,'resources'),patch.object(J.F,'run_account',return_value=expected) as run:
            self.assertEqual(J.run(dict(A={}),J.DEFAULT)[:4],expected)
            run.assert_called_once_with(dict(A={}),lev='L2.8',level=2,window=None)

    def test_primary_signals_cannot_bypass_retry_cooldown_or_limit(self):
        days=[f'2024-01-{d:02}' for d in range(1,6)]
        A=dict(days=np.array(days),codes=np.array(['US.A']))
        A.update({k:np.full((5,1),v) for k,v in dict(close=105.,high=104.,low=103.,open=104.,e9=104.,e21=100.,adr=8.).items()})
        scores=dict(likelihood=np.ones((5,1)))
        x=dict(days=days,di={d:i for i,d in enumerate(days)},recognition={'2024':dict(scores=scores,
            basic=np.ones((5,1),bool),ranks={'likelihood':np.zeros((5,1),np.uint16)})})
        t=dict(J.DEFAULT,P=True,E=False,H=False,V=False,EP=False,I=False,N=False,cooldown=1,retry_max=1)
        gate=J.Orders(x,A,E.Rules(),t,'2024',2,None)
        trades=[dict(code='US.A',side=1,kind='js1_close',entry=days[0],exit=days[1],why='stop')]
        self.assertEqual(gate.close(1,[],{},trades),[])
        self.assertTrue(gate.close(2,[],{},trades)[0][5].endswith('_retry'))
        trades.append(dict(code='US.A',side=1,kind='js1_close_retry',entry=days[2],exit=days[2],why='stop'))
        self.assertEqual(gate.close(3,[],{},trades),[])

    def test_losing_confirmed_position_reoccupies_probe_pool(self):
        days=np.array(['2024-01-02','2024-01-03','2024-01-04'])
        close=np.array([[100.,100.],[104.,100.],[103.,100.]])
        px=dict(dates=days,codes=np.array(['US.A','US.B']),close=close,
                open=close.copy(),high=close+.1,low=close-.1)
        rules=E.Rules(joint_search=True,trial_pool_risk=.001,risk=.02,max_position=.3,
            max_gross=2.8,proof_risk=True,winner_target_weight=.3,proof_add_max=2,
            joint_add_steps=1,joint_budget_mult=2.,trail='',trims=(),buy_cost=0.,sell_cost=0.,margin_rate=0.)
        book=[[((0,),0,1,100.,98.,'probe',None,None,.05)],[],
              [((0,),1,1,100.,98.,'probe',None,None,.05)]]
        _,_,trades=E.simulate(px,{},rules,book,days[0],days[-1],audit=True)
        self.assertEqual([t['code'] for t in trades],['US.A'])
        self.assertTrue(trades[0]['confirmed'])
        self.assertLess(trades[0]['pnl'],0.)

    def test_harness_rejects_forbidden_years_or_capital_config(self):
        from studies.martin_luk.flow.js_harness import config
        for raw in ({'open':16},{'position_trim':True},{'scorer':'unknown'},{'initial_risk':float('nan')}):
            with self.assertRaises(ValueError):config(raw)


if __name__=='__main__':
    unittest.main()
