"""Likelihood informs causal triggers without creating same-close nominations."""
from dataclasses import replace
import math
import unittest
from unittest.mock import patch

import numpy as np

from studies.martin_luk import rflow_coverage as C
from studies.martin_luk.tests.test_wf01_joint import panel
from studies.martin_luk.tests.test_wf05_joint import entry, policy, run


def fixture(n=14):
    a=panel([(100.,101.,99.,100.)]*n,columns=3)
    cube=np.zeros((n,3,len(C.L.FIELDS)))
    cube[:,:,C.L.FI['basic']]=1
    cube[:,1,C.L.FI['option_volume']]=10
    model=dict(dimensions=[dict(name='option_volume',offset=0,edges=[5.],ratio=[1.,4.])])
    fitted=dict(crossfit={y:{'10':model} for y in ('2024','2025')},entry_p50={'2024':math.log(4),'2025':math.log(4)})
    return a,cube,fitted


class EntryInformationTests(unittest.TestCase):
    def test_sort_preserves_native_trigger_stop_and_metadata(self):
        a,cube,fitted=fixture()
        native=[[] for _ in a['days']]
        native[1]=[entry(0,stop=95.),entry(1,stop=94.)]
        meta={('SYN_01',str(a['days'][1])):dict(observed='2025-01-01',attempt=2)}
        chosen=C.select(cube,a,fitted,'R35S',native)
        self.assertEqual(chosen['1'],['SYN_01','SYN_00'])
        picks={str(a['days'][int(d)]):v for d,v in chosen.items()}
        book,saved=C.information_book(a,picks,native,meta,cube,fitted,'R35S')
        self.assertEqual([e[1] for e in book[1]],[1,0])
        self.assertEqual(book[1][0][3:9],native[1][1][3:9])
        self.assertEqual(saved['SYN_01',str(a['days'][1])],meta['SYN_01',str(a['days'][1])])
        self.assertFalse(any(book[d] for d in range(2,len(book))))

    def test_memory_excludes_today_requires_breakout_and_expires(self):
        a,cube,fitted=fixture()
        a['close'][:,2]=103
        a['high'][:,2]=104
        # It first breaks the prior high on day 2, then again on day 11/12.
        a['high'][1,2]=101
        a['high'][10:12,2]=101
        native=[[] for _ in a['days']]
        with patch.object(C.L,'select',return_value={'1':['SYN_02']}):
            whole=C.select(cube,a,fitted,'R35M',native)
            self.assertEqual(whole['1'],[])
            self.assertEqual(whole['2'],['SYN_02'])
            self.assertEqual(whole['11'],['SYN_02'])
            self.assertEqual(whole['12'],[])
            short={k:v[:3] for k,v in a.items() if k!='codes'}
            short['codes']=a['codes']
            self.assertEqual(C.select(cube[:3],short,fitted,'R35M',native[:3]),
                             {k:v for k,v in whole.items() if int(k)<3})

    def test_high_score_doubles_only_native_first_risk_in_real_execution(self):
        a,cube,fitted=fixture(3)
        native=[[],[entry(0,stop=95.),entry(1,stop=95.)],[]]
        picks={str(a['days'][1]):['SYN_00','SYN_01','SYN_02']}
        book,_=C.information_book(a,picks,native,{},cube,fitted,'R35R')
        # SYN_02 is a memory entry in the joint mode; it must not receive a native boost.
        self.assertEqual(book[1][1][9],2.)
        self.assertEqual(book[1][0][9],None)
        base=policy(max_open=4,max_position=.3)
        baseline=run(a,native,base)[2]
        boosted=run(a,book,base)[2]
        old={t['code']:t for t in baseline}
        new={t['code']:t for t in boosted}
        self.assertAlmostEqual(new['SYN_01']['executions'][0]['shares'],2*old['SYN_01']['executions'][0]['shares'])
        self.assertAlmostEqual(new['SYN_00']['executions'][0]['shares'],old['SYN_00']['executions'][0]['shares'])


if __name__=='__main__':
    unittest.main()
