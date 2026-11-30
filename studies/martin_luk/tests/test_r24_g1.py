"""Synthetic G1 checks for the ADR consumed by R024 admission."""
from contextlib import redirect_stdout
from dataclasses import asdict
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from studies.martin_luk import rflow_evaluator, wf02_joint, wf05_engine
from studies.martin_luk.tests.test_wf05_joint import entry, fixture, policy
from studies.martin_luk.workflow import capital
from studies.trader_replication import gate, panels
from studies.trader_replication.rflow import g1_martin


class AdmissionG1Tests(unittest.TestCase):
    def test_execution_receives_and_saves_admission_adr(self):
        a, book = fixture(n=18)
        a.update(e9=np.full_like(a['close'], 100.), e21=np.full_like(a['close'], 100.),
                 adr=np.full_like(a['close'], 5.), e8_scale=np.ones(18))
        book[12] = [entry(0)]
        base = policy()
        cut = '2025-12-31'
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
            root = Path(tmp)
            (root/f'selection-{cut}.json').write_text(json.dumps(dict(days=a['days'].tolist(),
                picks={}, counts=[0]*18, qqq=[], digest='synthetic')))
            with patch.object(rflow_evaluator, 'market', return_value=a), \
                 patch.object(wf02_joint, 'build', return_value=(book, None, base, {})), \
                 patch.object(capital, 'candidate_rules', return_value=base), \
                 patch.object(panels, 'pinned', return_value={'tag':'synthetic', 'markets':{'us':{}}}), \
                 patch.object(gate, 'check_data', return_value={'ok':True}):
                g1_martin.execution(cut, root, candidate={'trade':{'fresh_ignition_order':True}},
                    base_rules=asdict(base), cfg={'capital':{'acceptance_profile':'L2.8'}}, panel_dir=root)
            snapshot = root/f'execution-{cut}'
            np.testing.assert_array_equal(np.load(snapshot/'adr.npy'), a['adr'])
            checks = json.loads((snapshot/'checks.json').read_text())['candidate']
            self.assertTrue(checks['fills']['ok'])
            self.assertEqual(checks['trades'], 1)

    def test_adr_truncation_difference_is_not_ignored(self):
        cuts = ['2024-09-30', '2025-09-30', '2025-12-31']
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
            root = Path(tmp)
            for name in ('selection-comparison', 'data-check'):
                (root/f'{name}.json').write_text('{"ok": true}')
            for i, cut in enumerate(cuts, 1):
                folder = root/f'execution-{cut}'
                folder.mkdir()
                (folder/'inputs.json').write_text(json.dumps(dict(days=cuts[:i], rules={
                    'candidate':asdict(wf05_engine.Rules(fresh_ignition_order=True))}, short_trace=[])))
                (folder/'book.json').write_text(json.dumps([[] for _ in range(i)]))
                (root/f'selection-{cut}.json').write_text(json.dumps(dict(picks={}, counts=[0]*i)))
                for name in ('e9', 'e21', 'e8_scale'):
                    np.save(folder/f'{name}.npy', np.ones((i, 1)))
                np.save(folder/'adr.npy', np.full((i, 1), 6. if i==1 else 5.))
            (root/'execution-2025-12-31/checks.json').write_text(json.dumps({'candidate':{
                name:{'ok':True} for name in ('data','fills','win_rate')}}))
            g1_martin.compare_execution(root)
            checks = json.loads((root/'g1.json').read_text())['candidate']['lookahead']
            self.assertFalse(checks['ok'])
            self.assertIn('array adr differs', checks['downstream']['cuts'][0]['diff'])
