"""Small synthetic cache/config checks; never read frozen market or ledger data."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow import js_harness as H, js_regime as G


class HarnessTests(unittest.TestCase):
    def test_config_types_and_regime(self):
        defaults=dict(G.DEFAULTS, test_bool=False, test_int=1, test_float=1.,
                      test_string='x', test_tuple=(1, 2))
        with patch.object(G, 'DEFAULTS', defaults):
            theta=H.config({'theta': {'regime_states': 5, 'test_tuple': [2, 3]}})
            self.assertEqual(theta['regime_states'], 5)
            self.assertEqual(theta['test_tuple'], (2, 3))
            for raw in ([], {'theta': []}, {'unknown': 1}, {'test_int': True},
                        {'test_float': float('nan')}, {'test_tuple': [True]},
                        {'test_string': 1}, {'test_bool': 1}, {'open': 16}):
                with self.subTest(raw=raw), self.assertRaises(ValueError):H.config(raw)
            self.assertFalse(H.config({'enabled': False})['enabled'])

    def test_cache_signature_is_the_same_for_module_entrypoint(self):
        from studies.martin_luk.flow import js1_search as S
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=root/'data/martin-luk-benchmarks-v1';source.mkdir(parents=True)
            for code in ('QQQ','IWM'):(source/('US.'+code+'.csv')).write_text('synthetic')
            with patch.object(S,'input_paths',return_value=[]), \
                 patch.object(H.J.Q.INPUT,'inputs',return_value=(root,{})), \
                 patch.object(H.J.R.P,'ROOT',root):
                expected=H.signatures()
                with patch.object(H.build_cache,'__module__','__main__'):
                    self.assertEqual(H.signatures(),expected)

    def test_cache_roundtrip_and_corruption(self):
        with tempfile.TemporaryDirectory() as temp:
            directory=Path(temp); cache=directory/'cache'
            raw=np.lib.format.open_memmap(directory/'raw.npy', mode='w+', dtype='>f4', shape=(3, 2))
            raw[:]=np.arange(6).reshape(3, 2);raw.flush()
            derived=np.arange(3, dtype='f4')
            regime=G.RegimeCache(*([derived]*7))
            context=dict(snap={'end':'2025-12-31'}, days=['2024-01-02','2025-12-31'],
                         pins={}, ledger_sha='synthetic', raw=raw, again=raw, sliced=raw[1:],
                         derived=derived, regime=regime)
            with patch.object(H,'CACHE',cache), patch.object(H,'CONTEXT',None), \
                 patch.object(H,'signatures',return_value={}), \
                 patch.object(H.J,'setup',return_value=context), \
                 patch.object(H.J,'resources',return_value={}), \
                 patch.object(H.J.Q,'guard'), \
                 patch.object(H.J.Q.INPUT,'inputs',return_value=(directory,context['snap'])), \
                 patch.object(H.J.Q,'OUT',directory):
                H.build_cache()
                self.assertTrue(H.cache_valid())
                restored=H.load_context()
                np.testing.assert_array_equal(restored['raw'],raw)
                self.assertIs(restored['raw'],restored['again'])
                for name,expected in (('raw',raw),('sliced',raw[1:])):
                    view=restored[name]
                    self.assertIs(type(view),np.ndarray)
                    self.assertIsInstance(view.base,np.memmap)
                    self.assertTrue(np.shares_memory(view,view.base))
                    self.assertEqual(view.__array_interface__['data'][0],
                                     view.base.__array_interface__['data'][0])
                    self.assertEqual(Path(view.base.filename),directory/'raw.npy')
                    self.assertEqual(view.base.offset,expected.offset+
                                     expected.__array_interface__['data'][0]-raw.__array_interface__['data'][0])
                    self.assertEqual(view.dtype,expected.dtype)
                    self.assertEqual(view.dtype.str,expected.dtype.str)
                    self.assertFalse(view.flags.writeable)
                    np.testing.assert_array_equal(view,expected)
                self.assertIs(restored['derived'],restored['regime'].stock_score)
                self.assertFalse(restored['derived'].flags.writeable)
                self.assertFalse(restored['raw'].flags.writeable)
                # Hash verification must happen before unpickling corrupt bytes.
                H.CONTEXT=None
                (cache/'context.pickle').write_bytes(b'broken')
                with self.assertRaisesRegex(ValueError,'integrity'):H.load_context()
                manifest=json.loads((cache/'manifest.json').read_text())
                manifest['files']={}
                (cache/'manifest.json').write_text(json.dumps(manifest))
                self.assertFalse(H.cache_valid())
                (cache/'manifest.json').write_text('{')
                self.assertFalse(H.cache_valid())


if __name__=='__main__':unittest.main()
