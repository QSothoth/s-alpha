import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from studies.martin_luk import rflow_adapter
from studies.trader_replication.rflow import profile, rounds


class MartinReferenceTests(unittest.TestCase):
    def test_native_new_code_keeps_independent_g1(self):
        steps = rflow_adapter.g1_steps(Path('/tmp/flow'), 'S1', Path('/tmp/g1'),
                                       {'needs_code': True})
        self.assertTrue(any(step[0] == 'studies.martin_luk.rflow_g1' for step in steps))
        with self.assertRaisesRegex(ValueError, 'custom evaluator'):
            rflow_adapter.g1_steps(Path('/tmp/flow'), 'S1', Path('/tmp/g1'),
                                   {'needs_code': True, 'worker': 'other.py'})

    def test_trading_candidate_g1_checks_the_complete_account(self):
        from studies.martin_luk import rflow_g1

        days = ['2024-01-02', '2024-01-03']
        state = {'components': {'selection': {'version': 'IE47'}}}
        plan = {'line': 'trading', 'needs_code': False,
                'candidates': {'risk': {'trade': {'risk': .005}}}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root/'reports/e1_work/selection.npz'
            source.parent.mkdir(parents=True)
            np.savez(source, row_t=np.array([0]))
            cfg = {'datasets': {'artifacts': [{'path': str(source.relative_to(root)),
                                               'sha256': hashlib.sha256(source.read_bytes()).hexdigest()}]}}
            (root/'selection-2024-01-03.json').write_text(json.dumps(
                {'days': days, 'picks': {days[0]: ['US.A']}, 'counts': [1, 0]}))
            selection = {'inputs.json': {'calendar': days, 'source_picks': {'0': ['US.A']}}}
            with patch.object(rflow_g1.rounds, 'active', return_value=(state, {})), \
                 patch.object(rflow_g1.rounds, 'guard'), \
                 patch.object(rflow_g1.rounds, 'plan_bytes', return_value=json.dumps(plan).encode()), \
                 patch.object(rflow_g1.profile, 'load', return_value=cfg), \
                 patch.object(rflow_g1.D, 'ROOT', root), patch.object(rflow_g1.D, 'REPORTS', root/'reports'), \
                 patch.object(rflow_adapter, 'frozen', return_value=selection), \
                 patch.object(rflow_adapter, 'frozen_input', return_value={'inputs.json': {}, 'account.json': {'rules': {'risk': .0025}}}) as cache, \
                 patch.object(rflow_g1.g1_martin, 'execution') as replay:
                rflow_g1.execution(root, 'risk', root, days[-1])
            self.assertEqual(cache.call_args.args[-1], 'merge')
            self.assertIsNone(replay.call_args.kwargs.get('bench_inputs'))
            self.assertEqual(replay.call_args.kwargs['base_rules']['risk'], .0025)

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

    def test_new_frozen_component_survives_threshold_changes_and_detects_tampering(self):
        state = {'components': {'trading': {'version': 'base'}}}
        component = {'version': 'candidate'}
        reference = {'annual': {'2024': {'peak_held': 1}, '2025': {'peak_held': 1}},
                     'selection': {'behaviour_within': 0, 'his_mean_r': 1, 'control_pnl': 2}}
        stats = {year: {'win': .1} for year in ('2024', '2025')}
        details = {'reference': reference, 'rules': {'risk': .005}, 'behaviour_stats': stats}
        identity = rflow_adapter.data_identity(self.cfg)
        base = {'account.json': {'rules': {'risk': .0025}}, 'inputs.json': {'selection_version': 'S'}}
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(rflow_adapter.F, 'identity', return_value=({}, identity)), \
             patch.object(rflow_adapter.F, 'load', return_value=base), \
             patch.object(rflow_adapter, 'cache_code_identity', return_value={'engine': 'fixed'}):
            folder = Path(tmp)
            component['cache'] = rflow_adapter.save_cache(folder, state, self.cfg, 'trading', component, details)
            state['components']['trading'] = component
            self.assertEqual(rflow_adapter.reference(state, self.cfg, 'trading', directory=folder), reference)
            self.assertEqual(rflow_adapter.frozen_input(folder, state, self.cfg, 'trading')['account.json']['rules'],
                             {'risk': .005})
            # A later, separately pinned evaluator may change; the recorded cache remains
            # authenticated by its own event-pinned SHA and retains its original provenance.
            with patch.object(rflow_adapter, 'cache_code_identity', return_value={'engine': 'later'}):
                self.assertEqual(rflow_adapter.frozen_input(folder, state, self.cfg, 'trading')['account.json']['rules'],
                                 {'risk': .005})
            self.cfg['hard_lines']['max_log_return_gap'] = .2
            self.cfg['hard_lines']['behaviour_tolerance'] = .6
            updated = rflow_adapter.reference(state, self.cfg, 'trading', directory=folder)
            self.assertEqual(updated['selection']['behaviour_within'], 2)
            self.assertEqual(updated['annual'], reference['annual'])
            (folder/component['cache']['path']).write_text('{}')
            with self.assertRaisesRegex(ValueError, 'SHA mismatch'):
                rflow_adapter.reference(state, self.cfg, 'trading', directory=folder)

    def test_flow_copy_has_same_fingerprint_and_registered_adapter(self):
        source = rounds.ROOT/'studies/martin_luk/flow'
        cfg = profile.load(source)
        expected = rounds.fingerprint(source, cfg)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)/'flow'
            folder.mkdir()
            for name in ('profile.json', 'datasets.lock.json', 'score_evidence.json', 'selection_evidence.json'):
                shutil.copyfile(source/name, folder/name)
            shutil.copytree(source/'behaviour', folder/'behaviour')
            self.assertEqual(profile.adapter(folder).__name__, 'studies.martin_luk.rflow_adapter')
            self.assertEqual(rounds.fingerprint(folder, profile.load(folder)), expected)
            (folder/'score_evidence.json').write_text('{}')
            self.assertNotEqual(rounds.fingerprint(folder, profile.load(folder)), expected)

    def test_selection_snapshot_removes_holdout_rows_until_holdout(self):
        from studies.trader_data import supplemental

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reports, data, work = root/'reports', root/'data', root/'inputs'
            panel, source = reports/'u1_work/panel', reports/'e1_work/selection.npz'
            bench = reports/'p3_work/market'
            panel.mkdir(parents=True)
            bench.mkdir(parents=True)
            source.parent.mkdir(parents=True)
            data.mkdir()
            work.mkdir()
            days = ['2024-01-02', '2025-12-31', '2026-01-02']
            for key in ('days', 'codes', 'open', 'high', 'low', 'close'):
                array = np.asarray(days if key == 'days' else ['US.A'] if key == 'codes' else [[1.], [2.], [3.]])
                np.save(panel/f'{key}.npy', array)
            for key in ('open', 'high', 'low', 'close', 'adr', 'e9', 'e21'):
                np.save(bench/f'{key}.npy', np.array([[1.123456789], [2.], [3.]], dtype=np.float64))
            np.savez(source, row_t=np.array([0, 1, 2]))
            (data/'US.QQQ.csv').write_text('time_key,close\n2024-01-02,1\n2025-12-31,2\n2026-01-02,3\n')
            legs = root/'legs.json'
            legs.write_text(json.dumps({'legs': [{'first': 0, 'peak': 1}, {'first': 1, 'peak': 3},
                                                 {'first': 2, 'peak': 3}]}))
            sha = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
            artifacts = [{'path': str(path.relative_to(root)), 'sha256': sha(path)}
                         for path in [source, *(panel/f'{key}.npy' for key in
                                                ('days', 'codes', 'open', 'high', 'low', 'close')),
                                      *(bench/f'{key}.npy' for key in
                                        ('open', 'high', 'low', 'close', 'adr', 'e9', 'e21'))]]
            cfg = {'selection_years': ['2024', '2025'], 'holdout': {'year': '2026'},
                   'datasets': {'items': [{'path': 'data'}], 'artifacts': artifacts},
                   'legs': {'path': 'legs.json', 'sha256': sha(legs)}}
            state = {'components': {name: {'version': 'v'} for name in ('selection', 'regime', 'trading', 'merge')}}
            numbered = {str(i): ['US.A'] for i in range(3)}
            frozen = {'selection': {'inputs.json': {'calendar': days, 'source_picks': numbered,
                                                     'upstream_order': numbered}},
                      'regime': {'states.json': {'calendar': days, 'label': ['up']*3}},
                      'trading': {'inputs.json': {'calendar': days, 'combined': numbered},
                                  'account.json': {'rules': {}}, 'prices.json': {'open': {}, 'close': {}}},
                      'merge': {'account.json': {'rules': {}}}}
            with patch.object(rflow_adapter.D, 'ROOT', root), patch.object(rflow_adapter.D, 'REPORTS', reports), \
                 patch.object(supplemental, 'BENCHMARKS', data), \
                 patch.object(rflow_adapter, 'frozen', side_effect=lambda cfg, line, version: frozen[line]):
                selected = json.loads(rflow_adapter.prepare(state, cfg, work, 'selection').read_text())
                self.assertEqual(selected['calendar'], days[:2])
                self.assertEqual(selected['counts'], [1, 1])
                self.assertEqual(selected['qqq'], [1., 2.])
                self.assertEqual(len(selected['legs']), 1)
                self.assertEqual(selected['pending_legs']['2025']['up'], 1)
                self.assertEqual(np.load(Path(selected['panel'])/'close.npy').tolist(), [[1.], [2.]])
                self.assertEqual(np.load(Path(selected['bench_panel'])/'close.npy').tolist(), [[1.123456789], [2.]])
                held = json.loads(rflow_adapter.prepare(state, cfg, work, 'holdout').read_text())
                self.assertEqual(held['calendar'], days)
                self.assertEqual(np.load(Path(held['panel'])/'close.npy').tolist(), [[1.], [2.], [3.]])


if __name__ == '__main__':
    unittest.main()
