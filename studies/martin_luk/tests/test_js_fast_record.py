"""JS1省去未消费track的重复转换，账户字段仍与普通路径一致。"""
from unittest.mock import patch
import unittest

import numpy as np
from studies.martin_luk import rflow_evaluator as E
from studies.martin_luk.tests.test_wf05_joint import fixture, policy


class FastRecordTests(unittest.TestCase):
    def replay(self,compact):
        a,book=fixture(n=3,columns=1)
        a.update(e9=np.full_like(a['close'],100.),e21=np.full_like(a['close'],99.),e8_scale=np.ones(3))
        nested={True:np.bool_(True),None:(np.float64(np.nan),float('inf'),float('-inf')),
                4:{'array':np.array([1.,np.nan,np.inf]),'tuple':(np.int64(2),np.float32(3.))}}
        raw=[]
        def engine(px,ema,rules,entries,start,end,**kwargs):
            track=kwargs['track'];raw.append(track)
            track['nested']=nested
            trade=dict(code=str(a['codes'][0]),entry=str(a['days'][0]),nested=nested)
            return np.array([1.,1.,1.]),a['days'],[trade]
        original=E.D.clean
        with patch.object(E.wf05_engine,'simulate',side_effect=engine),patch.object(E.D,'clean',wraps=original) as clean:
            record,track=E.simulate(a,book,policy(),{},str(a['days'][-1]),compact_attempts=compact)
            # clean recursively calls itself; count only direct top-level identities.
            converted_raw_track=any(call.args[0] is raw[0] for call in clean.call_args_list)
        return record,track,raw[0],converted_raw_track

    def test_compact_preserves_all_account_fields_and_raw_track_values(self):
        ordinary,_,_,_=self.replay(False)
        compact,track,raw,converted=self.replay(True)
        self.assertEqual(compact,ordinary)
        self.assertIs(track,raw)
        self.assertFalse(converted)
        self.assertIsInstance(track['nested'][4]['array'],np.ndarray)
        self.assertTrue(np.isnan(track['nested'][None][0]))
        self.assertEqual(compact['trades'][0]['nested'],
            {'True':True,'None':[None,None,None],'4':{'array':[1.,None,None],'tuple':[2,3.]}})

    def test_default_track_keeps_cleaned_serializable_contract(self):
        _,track,raw,converted=self.replay(False)
        self.assertIsNot(track,raw)
        self.assertTrue(converted)
        self.assertEqual(track['nested']['4']['array'],[1.,None,None])
