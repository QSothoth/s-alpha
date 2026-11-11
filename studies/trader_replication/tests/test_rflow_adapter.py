import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from studies.martin_luk import rflow_adapter
from studies.trader_replication.rflow import profile, rounds


class MartinReferenceTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {'selection_years': ['2024', '2025'], 'datasets': {'items': []},
                    'hard_lines': {'behaviour_tolerance': .2, 'max_log_return_gap': .3},
                    'accept': {'merge': {'min_extra_legs': 3}},
                    'behaviour_card': {year: {'win': .2, 'sources': {'win': 'source'}}
                                       for year in ('2024', '2025')}}
        self.state = {'components': {'merge': {'version': 'frozen'}}}
        self.measured = {'annual': {year: {'account': {'return': .1, 'win': .1}}
                                    for year in ('2024', '2025')},
            'per_leg': [
                {'year': '2024', 'coverage': {'peak_eve': '2024-04-01', 'peak_held': True, 'peak_weight': .1}},
                {'year': '2025', 'coverage': {'peak_eve': '2025-04-01', 'peak_held': True, 'peak_weight': .2}},
                {'year': '2025', 'coverage': {'peak_eve': '2026-02-01', 'peak_held': True, 'peak_weight': .9}},
                {'year': '2026', 'coverage': {'peak_eve': '2026-03-01', 'peak_held': True, 'peak_weight': .9}}]}

    def test_reference_uses_cutoff_and_only_relevant_profile_values(self):
        with patch.object(rflow_adapter, 'frozen', return_value={'funnel.json': self.measured}):
            before = rflow_adapter.reference(self.state, self.cfg, 'merge')
            self.assertEqual([before['annual'][y]['peak_held'] for y in ('2024', '2025')], [1, 1])
            self.assertAlmostEqual(before['selection']['peak_weight_median'], .15)
            self.assertEqual(before['selection']['behaviour_within'], 0)
            self.cfg['accept']['merge']['min_extra_legs'] = 4
            self.cfg['hard_lines']['max_log_return_gap'] = .2
            self.assertEqual(rflow_adapter.reference(self.state, self.cfg, 'merge'), before)
            self.cfg['hard_lines']['behaviour_tolerance'] = .6
            after = rflow_adapter.reference(self.state, self.cfg, 'merge')
            self.assertEqual(after['selection']['behaviour_within'], 2)
            self.assertEqual(after['annual'], before['annual'])

    def test_frozen_identity_ignores_approval_date_but_not_data(self):
        encoded = json.dumps(self.cfg['datasets'], ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
        pin = hashlib.sha256(encoded).hexdigest()
        with patch.object(rflow_adapter.F, 'identity', return_value=({}, pin)), \
             patch.object(rflow_adapter.F, 'load', return_value={'funnel.json': self.measured}):
            self.cfg['datasets']['approved_by_user'] = '2026-01-01'
            self.assertEqual(rflow_adapter.frozen(self.cfg, 'merge', 'frozen')['funnel.json'], self.measured)
            self.cfg['datasets']['items'].append({'path': 'different'})
            with self.assertRaisesRegex(ValueError, 'dataset lock'):
                rflow_adapter.frozen(self.cfg, 'merge', 'frozen')

    def test_flow_copy_has_same_fingerprint_and_registered_adapter(self):
        source = rounds.ROOT/'studies/martin_luk/flow'
        cfg = profile.load(source)
        expected = rounds.fingerprint(source, cfg)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)/'flow'
            folder.mkdir()
            for name in ('profile.json', 'datasets.lock.json'):
                shutil.copyfile(source/name, folder/name)
            shutil.copytree(source/'behaviour', folder/'behaviour')
            self.assertEqual(profile.adapter(folder).__name__, 'studies.martin_luk.rflow_adapter')
            self.assertEqual(rounds.fingerprint(folder, profile.load(folder)), expected)


if __name__ == '__main__':
    unittest.main()
