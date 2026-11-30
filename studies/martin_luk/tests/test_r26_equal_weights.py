"""The R026 distance formula must ignore the old IE47 score weights."""
import unittest
import numpy as np
from studies.martin_luk import rflow_bands as B


class EqualWeightTests(unittest.TestCase):
    def test_ie47_factor_distance_is_equal_weighted(self):
        row=np.zeros((2,len(B.FIELDS)))
        row[:,B.FI['basic']]=1
        row[:,B.FI['ie_scope']]=1
        row[0,B.FI['low252_distance_pct']]=3
        row[1,B.FI['perf5_pct']]=1
        model=dict(names=['low252_distance_pct','perf5_pct'],centre=[0,0],scale=[1,1])
        gates=dict(names=list(B.GATE_FIELDS),centre=[0]*4,scale=[1]*4,low=[-1]*4,high=[1]*4)
        tables={'shared':[dict(name='low252_distance_pct',weight=1),dict(name='perf5_pct',weight=100)]}
        chosen=B.rank_night(row,['US.A','US.B'],model,'ie47_bands',{},k=1,
                            gate_model=gates,profile=dict(tables=tables),regime=2)
        self.assertEqual(chosen,[1])


if __name__=='__main__':unittest.main()
