from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import asdict
import hashlib
import gzip
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from studies.martin_luk import rflow_adapter
from studies.trader_replication.rflow import events, profile, rounds


class MartinReferenceTests(unittest.TestCase):
    def test_g1_rebuilds_original_breadth_for_daily_replacement(self):
        from types import SimpleNamespace
        from studies import trader_data
        from studies.martin_luk import ie47_e1, rflow_daily
        from studies.trader_replication.rflow import g1_martin, profile as flow_profile, worker

        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
            root = Path(tmp)
            flow, dest = root/'flow', root/'g1'
            inputs, panel, work = flow/'rounds/R1/inputs', root/'panel', flow/'rounds/R1/work'
            inputs.mkdir(parents=True); panel.mkdir(); work.mkdir(); dest.mkdir(); (dest/'support').mkdir()
            change = {'selection': {'gate': 'turnover20', 'breadth': 'v4'}}
            (dest/'manifest.json').write_text(json.dumps({'round': 'R1', 'candidate': 'D3',
                'plan': {'candidates': {'D3': change}}}))
            (dest/'support/manifest.json').write_text('{"dataset_digest": "pin"}')
            np.save(dest/'support/options.npy', np.array([[7.], [8.]], dtype=np.float32))
            days = ['2024-09-30', '2025-12-31']
            for key in ('days', 'codes', 'open', 'high', 'low', 'close', 'volume', 'raw_close', 'turnover'):
                values = days if key == 'days' else ['US.A'] if key == 'codes' else [[1.], [2.]]
                np.save(panel/f'{key}.npy', np.asarray(values))
            (inputs/'selection-inputs.json').write_text(json.dumps({'calendar': days, 'panel': str(panel),
                'picks': {}, 'qqq': [111., 222.],
                'qqq_ohlcv': {key: [111., 222.] for key in ('o', 'h', 'l', 'c', 'v', 't')}}))
            (work/'selection-picks-D3.json').write_text(json.dumps({'picks': {'0': ['US.A']}}))
            settings = root/'profile.json'; settings.write_text('{}')
            cfg = {'datasets': {'artifacts': [{'path': 'data/martin-luk-benchmarks-v1/US.QQQ.csv',
                                               'sha256': 'pinned'}], 'items': []}}
            ds = SimpleNamespace(id='test')
            calls = []
            def select(p, *args, **kwargs):
                values, _ = ie47_e1.SP.option_volume(p['codes'], p['days'], 'frozen')
                original = bool(np.isfinite(values[0, 0]))
                calls.append(original)
                kept = np.array([], dtype=int) if original else np.array([0])
                return {'night_indices': [0], 'scopes': [np.array([0])], 'kept': [kept],
                        'raw': [np.array([[1., 2., 3., 4.]])], 'row_t': np.array([] if original else [0], int),
                        'picks': {days[0]: [] if original else ['US.A']}, 'qqq': np.array([111.]),
                        'scores': np.zeros(len(kept)), 'values': {}, 'regime': np.array([0])}
            with patch.object(flow_profile, 'load', return_value=cfg), patch.object(worker, 'install_guard'), \
                 patch.object(trader_data, 'FolderDataset', return_value=ds), \
                 patch.object(rflow_daily, 'cut_support', side_effect=lambda src, dst, cut: dst.mkdir()), \
                 patch.object(ie47_e1, 'PROFILE', settings), patch.object(ie47_e1, 'selection', side_effect=select):
                g1_martin.selection(days[0], dest, flow)
            saved = json.loads((dest/'selection-2024-09-30.json').read_text())
            self.assertEqual(calls, [False, True])
            self.assertEqual((saved['counts'], saved['risk_counts']), ([1], [0]))
            self.assertIn(days[0], saved['risk_daily'])

    def test_g1_selection_uses_only_the_prepared_period_panel(self):
        from types import SimpleNamespace
        from studies import trader_data
        from studies.martin_luk import ie47_e1
        from studies.trader_replication.rflow import g1_martin, profile as flow_profile, worker

        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
            root = Path(tmp)
            flow, dest = root/'flow', root/'g1'
            inputs, panel = flow/'rounds/R1/inputs', root/'selection-panel'
            inputs.mkdir(parents=True)
            panel.mkdir()
            dest.mkdir()
            (dest/'support').mkdir()
            (dest/'manifest.json').write_text('{"round": "R1"}')
            (dest/'support/manifest.json').write_text('{"dataset_digest": "pin"}')
            np.save(dest/'support/options.npy', np.array([[1.], [999.]], dtype=np.float32))
            days = ['2024-09-30', '2025-12-31']
            for key in ('days', 'codes', 'open', 'high', 'low', 'close', 'volume', 'raw_close', 'turnover'):
                values = days if key == 'days' else ['US.A'] if key == 'codes' else [[1.], [2.]]
                np.save(panel/f'{key}.npy', np.array(values))
            (inputs/'selection-inputs.json').write_text(json.dumps(
                {'calendar': days, 'panel': str(panel), 'picks': {}, 'qqq': [111., 222.],
                 'qqq_ohlcv': {key: [111., 222.] for key in ('o', 'h', 'l', 'c', 'v', 't')}}))
            settings = root/'profile.json'
            settings.write_text('{}')
            cfg = {'datasets': {'artifacts': [{'path': 'data/martin-luk-benchmarks-v1/US.QQQ.csv',
                                                'sha256': 'pinned'}], 'items': []}}
            ds = SimpleNamespace(digest=lambda: 'pin', id='test')
            def select(p, *args, **kwargs):
                self.assertEqual(p['days'].tolist(), days[:1])
                values, _ = ie47_e1.SP.benchmark('US.QQQ', p['days'], 'frozen')
                self.assertEqual(values.tolist(), [111.])
                options, _ = ie47_e1.SP.option_volume(p['codes'], p['days'], 'frozen')
                self.assertEqual(options.tolist(), [[1.]])
                return {'night_indices': [], 'scopes': [], 'kept': [], 'raw': [],
                        'row_t': np.array([], dtype=int), 'picks': {}, 'qqq': np.array([1.])}
            with patch.object(flow_profile, 'load', return_value=cfg), \
                 patch.object(worker, 'install_guard'), patch.object(trader_data, 'FolderDataset', return_value=ds), \
                 patch.object(trader_data.panel, 'build', side_effect=AssertionError('full cache requested')), \
                 patch.object(ie47_e1, 'PROFILE', settings), patch.object(ie47_e1, 'selection', side_effect=select):
                g1_martin.selection(days[0], dest, flow)
            self.assertEqual(np.load(dest/'panel-2024-09-30/close.npy').shape, (1, 1))

    def test_g1_support_contains_only_selection_rows(self):
        from studies.martin_luk import rflow_g1_support as support

        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
            root = Path(tmp)
            daily, options = root/'daily', root/'options'
            (daily/'us').mkdir(parents=True)
            (options/'us/stat').mkdir(parents=True)
            for name, text in {
                'bars_raw.csv.gz': 'code,date,open,high,low,close,volume,turnover\n'
                    'US.A,2024-01-02,1,1,1,1,1,1\nUS.A,2025-01-02,9,9,9,9,9,9\n',
                'actions.csv.gz': 'code,ex_date,factor_a,factor_b\n'
                    'US.A,2024-01-02,1,0\nUS.A,2025-01-02,9,9\n',
            }.items():
                with gzip.open(daily/'us'/name, 'wt') as stream:
                    stream.write(text)
            (options/'us/stat/US.A.csv').write_text(
                'time,option_volume\n2024-01-02,1\n2025-01-02,9\n')
            for folder in (daily, options):
                files = sorted(p for p in folder.rglob('*') if p.is_file())
                (folder/'CHECKSUMS.sha256').write_text(''.join(
                    f'{support.sha(path)}  {path.relative_to(folder)}\n' for path in files))
            cfg = {'selection_years': ['2024'], 'datasets': {'items': [
                {'name': 'trader-data-v1', 'path': 'daily', 'checksums_sha256': support.sha(daily/'CHECKSUMS.sha256')},
                {'name': 'trader-options-v1', 'path': 'options', 'checksums_sha256': support.sha(options/'CHECKSUMS.sha256')}]}}
            inputs, panel = root/'inputs', root/'panel'
            inputs.mkdir(); panel.mkdir()
            np.save(panel/'days.npy', np.array(['2024-01-02']))
            np.save(panel/'codes.npy', np.array(['US.A']))
            (inputs/'selection-inputs.json').write_text(json.dumps({'end': '2024-12-31',
                'calendar': ['2024-01-02'], 'panel': str(panel)}))
            with patch.object(support, 'ROOT', root), patch.object(support.profile, 'load', return_value=cfg), \
                 patch.object(support.panels, 'pinned', return_value={'markets': {'us': 'pin'}}):
                support.build(root, inputs, root/'support')
                support.build(root, inputs, root/'support-copy')
            for name in ('bars_raw.csv.gz', 'actions.csv.gz'):
                with gzip.open(root/'support/us'/name, 'rt') as stream:
                    self.assertNotIn('2025-', stream.read())
            self.assertEqual(np.load(root/'support/options.npy').tolist(), [[1.]])
            self.assertEqual(profile.read(root/'support/manifest.json'), profile.read(root/'support-copy/manifest.json'))

    def test_g1_checks_selection_period_raw_prices_and_turnover(self):
        from studies.trader_replication.rflow.g1_martin import compare_benchmark, compare_source

        market = {'days': np.array(['2025-12-31']), 'codes': np.array(['US.A']),
                  'close': np.array([[10.]]), 'raw_close': np.array([[10.]]),
                  'turnover': np.array([[100.]])}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'bars.csv.gz'
            with gzip.open(path, 'wt') as stream:
                stream.write('code,date,open,high,low,close,volume,turnover\n'
                             'US.A,2025-12-31,10,11,9,10,10,100\n'
                             'US.A,2026-01-02,20,21,19,20,10,200\n')
            self.assertTrue(compare_source(market, path, False)['ok'])
            market['turnover'][0, 0] = 101.
            result = compare_source(market, path, False)
            self.assertFalse(result['ok'])
            self.assertEqual(result['mismatches']['turnover'], 1)
            market.update(open=np.array([[5.]]), high=np.array([[5.5]]), low=np.array([[4.5]]),
                          close=np.array([[5.]]), volume=np.array([[20.]]), turnover=np.array([[100.]]))
            self.assertTrue(compare_source(market, path, True, {})['ok'])
            market['high'][0, 0] = 6.
            self.assertFalse(compare_source(market, path, True, {})['ok'])
            benchmark = Path(tmp)/'qqq.csv'
            benchmark.write_text('time_key,close\n2025-12-31,100\n2026-01-02,200\n')
            self.assertTrue(compare_benchmark(['2025-12-31'], [100.], benchmark)['ok'])
            self.assertFalse(compare_benchmark(['2025-12-31'], [101.], benchmark)['ok'])

    def test_g1_compares_short_upstream_even_if_no_order_fills(self):
        from studies.martin_luk import wf05_engine
        from studies.trader_replication.rflow import g1_martin

        days = ['2024-09-30', '2025-09-30', '2025-12-31']
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
            root = Path(tmp)
            (root/'selection-comparison.json').write_text('{"ok": true}')
            (root/'data-check.json').write_text('{"ok": true}')
            for i, cut in enumerate(days, 1):
                folder = root/f'execution-{cut}'
                folder.mkdir()
                (folder/'inputs.json').write_text(json.dumps({'days': days[:i], 'rules': {
                    'candidate': asdict(wf05_engine.Rules())}, 'short_trace': ['armed']}))
                (folder/'book.json').write_text(json.dumps([[] for _ in range(i)]))
                (root/f'selection-{cut}.json').write_text(json.dumps({'picks': {}, 'counts': [0]*i}))
                for name in ('e9', 'e21', 'e8_scale'):
                    np.save(folder/f'{name}.npy', np.zeros((i, 1)))
                armed = np.zeros((i, 1), bool)
                if i == 1:
                    armed[0, 0] = True
                np.save(folder/'short-armed.npy', armed)
                np.save(folder/'market-state.npy', np.array([1 if i == 1 else 0] + [0]*(i-1)))
                extension = np.zeros((i, 1))
                if i == 1:
                    extension[0, 0] = 1.
                np.save(folder/'entry-extension.npy', extension)
            (root/'execution-2025-12-31/checks.json').write_text(json.dumps({'candidate': {
                'data': {'ok': True}, 'fills': {'ok': True}, 'win_rate': {'ok': True}}}))
            g1_martin.compare_execution(root)
            result = json.loads((root/'g1.json').read_text())['candidate']['lookahead']
            self.assertFalse(result['ok'])
            self.assertIn('array short-armed differs', result['downstream']['cuts'][0]['diff'])
            self.assertIn('array market-state differs', result['downstream']['cuts'][0]['diff'])
            self.assertIn('array entry-extension differs', result['downstream']['cuts'][0]['diff'])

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
        plan = {'line': 'trading', 'needs_code': True,
                'candidates': {'risk': {'trade': {'risk': .005, 'watch_retry': 'trend30',
                                                   'short_daily_limit': 2}}}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = {'datasets': {'artifacts': [], 'items': []}}
            (root/'selection-2024-01-03.json').write_text(json.dumps(
                {'days': days, 'picks': {days[0]: ['US.A']}, 'counts': [1, 0]}))
            (root/'manifest.json').write_text(json.dumps({'round': 'R1', 'plan': plan,
                                                          'selection_version': 'IE47'}))
            inputs = root/'rounds/R1/inputs'
            inputs.mkdir(parents=True)
            (inputs/'selection-inputs.json').write_text(json.dumps(
                {'calendar': days, 'picks': {'0': ['US.A']}, 'counts': [1, 0],
                 'merge_rules': {'risk': .0025}}))
            real_open = Path.open
            def guarded(path, *args, **kwargs):
                if path.name in ('IE9_order.json', 'inside.json'):
                    raise PermissionError('blocked')
                return real_open(path, *args, **kwargs)
            with patch.object(rflow_g1.profile, 'load', return_value=cfg), \
                 patch.object(rflow_g1.D, 'ROOT', root), patch.object(rflow_g1.D, 'REPORTS', root/'reports'), \
                 patch.object(rflow_g1.worker, 'install_guard') as guard, patch.object(Path, 'open', guarded), \
                 patch.object(rflow_g1.g1_martin, 'execution') as replay:
                rflow_g1.execution(root, 'risk', root, days[-1])
            guard.assert_called_once()
            self.assertIsNone(replay.call_args.kwargs.get('bench_inputs'))
            self.assertEqual(replay.call_args.kwargs['base_rules']['risk'], .0025)
            self.assertEqual(replay.call_args.kwargs['candidate']['trade']['watch_retry'], 'trend30')
            self.assertEqual(replay.call_args.kwargs['candidate']['trade']['short_daily_limit'], 2)
            self.assertEqual(replay.call_args.kwargs['blocked'], {'IE9_order': True, 'inside': True})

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
        details = {'reference': reference, 'rules': {'risk': .005}, 'behaviour_stats': stats, 'short_mode': 'Z15',
                   'watch_retry': 'trend30', 'short_daily_limit': 2}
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
            self.assertEqual(rflow_adapter.frozen_input(folder, state, self.cfg, 'trading')['short_mode'], 'Z15')
            self.assertEqual(rflow_adapter.frozen_input(folder, state, self.cfg, 'trading')['watch_retry'], 'trend30')
            self.assertEqual(rflow_adapter.frozen_input(folder, state, self.cfg, 'trading')['short_daily_limit'], 2)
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

    @unittest.skipIf(os.environ.get('RFLOW_SELECTION_ONLY'), 'copies the full behaviour-card directory')
    def test_flow_copy_has_same_fingerprint_and_registered_adapter(self):
        source = rounds.ROOT/'studies/martin_luk/flow'
        cfg = profile.load(source)
        expected = rounds.fingerprint(source, cfg)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)/'flow'
            folder.mkdir()
            stage = profile.read(source/'profile.json')['stage']
            for name in ('profile.json', 'datasets.lock.json', 'score_evidence.json', 'selection_evidence.json',
                         'matching-v4.json', stage['report'], stage['distribution']['summary']):
                (folder/name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source/name, folder/name)
            shutil.copytree(source/'behaviour', folder/'behaviour')
            (folder/'selection_support').mkdir()
            shutil.copyfile(source/'selection_support/manifest.json', folder/'selection_support/manifest.json')
            self.assertEqual(profile.adapter(folder).__name__, 'studies.martin_luk.rflow_adapter')
            self.assertEqual(rounds.fingerprint(folder, profile.load(folder)), expected)
            (folder/stage['distribution']['summary']).write_text('{}')
            self.assertNotEqual(rounds.fingerprint(folder, profile.load(folder)), expected)
            shutil.copyfile(source/stage['distribution']['summary'], folder/stage['distribution']['summary'])
            (folder/'score_evidence.json').write_text('{}')
            self.assertNotEqual(rounds.fingerprint(folder, profile.load(folder)), expected)

    def test_selection_preparation_uses_guarded_pinned_selection_only(self):
        from studies.martin_luk.rflow_selection_seed import BENCH, PANEL

        with tempfile.TemporaryDirectory() as tmp:
            flow = Path(tmp)/'flow'
            source = flow/'rounds/R001/inputs'
            work = flow/'rounds/R002/inputs'
            (source/'selection-panel').mkdir(parents=True)
            (source/'selection-bench').mkdir()
            work.mkdir(parents=True)
            (flow/'profile.json').write_text(json.dumps({'selection_years': ['2024', '2025'],
                'holdout': {'year': '2026'}, 'behaviour_card_files': {}}))
            source_name = 'studies/martin_luk/reports/e1_work/selection.npz'
            (flow/'datasets.lock.json').write_text(json.dumps({'items': [], 'derived_caches': [],
                'artifacts': [{'path': source_name, 'sha256': '7'*64}]}))
            days = ['2024-01-02', '2025-12-31']
            for name in PANEL:
                value = days if name == 'days' else ['US.A'] if name == 'codes' else [[1.], [2.]]
                np.save(source/'selection-panel'/(name+'.npy'), np.array(value))
            for name in BENCH:
                np.save(source/'selection-bench'/(name+'.npy'), np.array([[1.], [2.]]))
            snapshot = {'end': '2025-12-31', 'calendar': days, 'counts': [1, 1], 'qqq': [1., 2.],
                        'states': ['up', 'weak'], 'picks': {'0': ['US.A']}, 'upstream_order': {'0': ['US.A']},
                        'combined': {'0': ['US.A']}, 'bench_prices': {'open': {}, 'close': {}},
                        'trading_rules': {'risk': .005}, 'merge_rules': {'risk': .005}, 'short_mode': None,
                        'source_sha256': '7'*64}
            (source/'selection-inputs.json').write_text(json.dumps(snapshot))
            pins = rounds.input_fingerprints(source)
            (source/'holdout-inputs.json').write_text('{"2026": "must not be read"}')
            components = {line: {'version': line} for line in ('regime', 'selection', 'trading', 'merge')}
            cfg = profile.load(flow)
            support = flow/'selection_support'
            (support/'us').mkdir(parents=True)
            for name in ('bars_raw.csv.gz', 'actions.csv.gz'):
                (support/'us'/name).write_bytes(b'fixture')
            (support/'manifest.json').write_text(json.dumps({
                'selection_end': '2025-12-31', 'data_identity': rflow_adapter.data_identity(cfg),
                'files': {f'us/{name}': rounds.digest(support/'us'/name)
                          for name in ('bars_raw.csv.gz', 'actions.csv.gz')}}))
            for line in ('trading', 'merge'):
                path = flow/'frozen'/line/(line+'.json')
                path.parent.mkdir(parents=True)
                path.write_text(json.dumps({'line': line, 'version': line, 'input_version': line,
                    'data_identity': rflow_adapter.data_identity(cfg), 'code_identity': {'fixture': 'fixed'},
                    'rules': {'risk': .005}, 'watch_retry': 'trend30', 'short_daily_limit': 2,
                    'entry_overlay': {'entry_priority': 'ema21_adr'} if line == 'merge' else {}}))
                components[line]['cache'] = {'path': str(path.relative_to(flow)), 'sha256': rounds.digest(path)}
            events.append(flow, [
                {'type': 'adopted', 'data': {'lifecycle': 'READY', 'components': components}},
                {'type': 'round_opened', 'data': {'id': 'R001', 'line': 'trading', 'scope': 'common',
                                                  'kind': 'strategy', 'fingerprint': 'fixed'}},
                {'type': 'plan_registered', 'data': {'round': 'R001', 'plan_sha256': 'fixed'}},
                {'type': 'review_passed', 'data': {'round': 'R001'}},
                {'type': 'preregistered', 'data': {'round': 'R001', 'plan_sha256': 'fixed'}},
                {'type': 'run_started', 'data': {'round': 'R001', 'plan_sha256': 'fixed', 'input_sha256': pins}},
                {'type': 'run_finished', 'data': {'round': 'R001'}},
                {'type': 'verified', 'data': {'round': 'R001'}},
                {'type': 'recorded', 'data': {'round': 'R001'}},
            ])
            state = rounds.state(flow)
            benchmark = {key: [1., 2.] for key in ('o', 'h', 'l', 'c', 'v', 't')}
            with patch.object(rflow_adapter, 'benchmark_ohlcv', return_value=benchmark), \
                 patch.object(rflow_adapter, 'frozen', side_effect=AssertionError('full cache was read')):
                selected = json.loads(rflow_adapter.prepare(state, cfg, work, 'selection').read_text())
            self.assertEqual(selected['calendar'], days)
            self.assertEqual((selected['trading_watch_retry'], selected['merge_watch_retry'],
                              selected['short_daily_limit']), ('trend30', 'trend30', 2))
            self.assertEqual(selected['merge_entry_overlay'], {'entry_priority': 'ema21_adr'})
            self.assertEqual(np.load(Path(selected['panel'])/'close.npy').tolist(), [[1.], [2.]])
            blocked = profile.read(work/'selection-isolation.json')['blocked']
            self.assertEqual(set(blocked), {'IE9_order', 'inside', 'frozen', 'holdout', 'other_round_holdout'})
            self.assertTrue(all(blocked.values()))
            selection_cache = flow/'frozen/selection/S2.json'
            selection_cache.parent.mkdir(parents=True)
            replacement = {'counts': [2, 3], 'picks': {'0': ['US.A']}, 'upstream_order': {'0': ['US.A']}}
            selection_data = flow/'rounds/R001/work/selection-picks-S2.json'
            selection_data.parent.mkdir(parents=True)
            selection_data.write_text(json.dumps(replacement))
            selection_cache.write_text(json.dumps({'line': 'selection', 'version': 'S2', 'input_version': 'selection',
                'data_identity': rflow_adapter.data_identity(cfg), 'code_identity': {'fixture': 'fixed'},
                'selection_gate': 'turnover20_60', 'selection_data': {
                    'path': str(selection_data.relative_to(flow)), 'sha256': rounds.digest(selection_data)}}))
            promoted = deepcopy(state)
            promoted['components']['selection'] = {'version': 'S2', 'cache': {
                'path': str(selection_cache.relative_to(flow)), 'sha256': rounds.digest(selection_cache)}}
            again = flow/'rounds/R002b/inputs'
            again.mkdir(parents=True)
            with patch.object(rflow_adapter, 'benchmark_ohlcv', return_value=benchmark):
                restored = json.loads(rflow_adapter.prepare(promoted, cfg, again, 'selection').read_text())
            self.assertEqual(restored['selection_gate'], 'turnover20_60')
            self.assertEqual(restored['counts'], replacement['counts'])
            np.save(source/'selection-panel/close.npy', np.array([[8.], [9.]]))
            retry = flow/'rounds/R003/inputs'
            retry.mkdir(parents=True)
            run = subprocess.run
            with patch.object(rflow_adapter, 'benchmark_ohlcv', return_value=benchmark), \
                 patch.object(rflow_adapter.subprocess, 'run', side_effect=lambda *a, **kw:
                              run(*a, **kw, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)):
                with self.assertRaises(subprocess.CalledProcessError):
                    rflow_adapter.prepare(state, cfg, retry, 'selection')
            self.assertEqual(list(retry.iterdir()), [])

    def test_holdout_snapshot_can_include_holdout_rows(self):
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
            for key in ('days', 'codes', 'open', 'high', 'low', 'close', 'volume', 'raw_close', 'turnover'):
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
                                                ('days', 'codes', 'open', 'high', 'low', 'close', 'volume', 'raw_close', 'turnover')),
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
                 patch.object(rflow_adapter, 'benchmark_ohlcv', return_value={
                     key: [1., 2., 3.] for key in ('o', 'h', 'l', 'c', 'v', 't')}), \
                 patch.object(rflow_adapter, 'frozen', side_effect=lambda cfg, line, version: frozen[line]):
                held = json.loads(rflow_adapter.prepare(state, cfg, work, 'holdout').read_text())
                self.assertEqual(held['calendar'], days)
                self.assertEqual(np.load(Path(held['panel'])/'close.npy').tolist(), [[1.], [2.], [3.]])


if __name__ == '__main__':
    unittest.main()
