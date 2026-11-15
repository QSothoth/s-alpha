"""Winner targets and trial headroom are observable account constraints."""
from dataclasses import replace
import unittest

import numpy as np

from studies.martin_luk.tests.test_wf01_joint import panel
from studies.martin_luk.tests.test_wf05_joint import entry, policy, run


class WinnerMarginTests(unittest.TestCase):
    def test_small_profitable_probe_reaches_target_with_budget_stop_next_session(self):
        a=panel([(100.,101.,99.,100.),(105.,106.,104.,105.),(104.,106.,103.,105.)])
        book=[[entry(0,stop=95.)],[],[]]
        rules=policy(risk=.001,max_position=.3,proof_risk=True,proof_stop='fill',
            probe_hard_mult=1.,winner_target_weight=.3,buy_cost=.0005,sell_cost=.0005)
        curve,days,trades,_=run(a,book,rules)
        t=trades[0]
        add=next(e for e in t['executions'] if e['action']=='add')
        held=t['executions'][0]['shares']+add['shares']
        self.assertAlmostEqual(held*105/curve[1],.3)
        self.assertLessEqual(add['risk_at_stop'],add['risk_budget']+1e-12)
        self.assertGreater(add['stop'],100.)
        self.assertEqual(t['exit'],days[2])
        self.assertEqual(t['why'],'gap_stop')
        self.assertEqual(t['executions'][-1]['price'],104.)

    def test_confirmed_winner_does_not_consume_new_probe_allowance(self):
        a=panel([(100.,101.,99.,100.),(105.,106.,104.,105.),(106.,107.,105.,106.)],columns=4)
        book=[[entry(0,stop=95.)],[],[entry(j,fill=106.,stop=101.,multiplier=4.) for j in (1,2,3)]]
        rules=policy(risk=.005,max_position=.5,max_open=5,probe_hard_mult=1.,
            proof_risk=True,proof_stop='fill',winner_target_weight=.3,winner_margin=True)
        curve,days,trades,track=run(a,book,rules)
        entered=[t for t in trades if t['entry']==days[2]]
        self.assertEqual(len(entered),3)
        # The three unconfirmed probes share one equity unit; the confirmed winner is separate.
        trial=sum(t['executions'][0]['shares']*106. for t in entered)
        self.assertLessEqual(trial,curve[2]+1e-10)
        self.assertGreater(track['gross'][2],1.)
        self.assertLessEqual(track['gross'][2],rules.max_gross+1e-10)
        old=run(a,book,replace(rules,winner_margin=False,winner_only_leverage=True))
        self.assertLess(sum(t['executions'][0]['shares']*106. for t in old[2] if t['entry']==days[2]),trial)

    def test_trial_policy_is_exactly_inert_at_l1(self):
        a=panel([(100.,101.,99.,100.),(105.,106.,104.,105.),(106.,107.,105.,106.)],columns=3)
        book=[[entry(j,stop=95.) for j in (0,1)],[],[entry(2,fill=106.,stop=101.)]]
        base=policy(max_open=4,max_gross=1.,gross_cost=True,buy_cost=.0005,sell_cost=.0005,
            probe_hard_mult=1.,proof_risk=True,proof_stop='fill')
        left,right=run(a,book,base),run(a,book,replace(base,winner_margin=True))
        self.assertEqual(left[2],right[2])
        np.testing.assert_array_equal(left[0],right[0])


if __name__=='__main__':
    unittest.main()
