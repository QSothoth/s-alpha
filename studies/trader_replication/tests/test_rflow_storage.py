import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from studies.trader_replication.rflow import auto, clean, rounds, runner


class StorageTests(unittest.TestCase):
    def test_clean_excludes_references_and_proof(self):
        with tempfile.TemporaryDirectory() as tmp:
            flow = Path(tmp)
            execution = flow/'rounds/R001/g1/P1/execution-2025-12-31'
            execution.mkdir(parents=True)
            (execution/'checks.json').write_text('{}')
            (execution/'referenced.npy').write_bytes(b'abc')
            (execution/'discard.npy').write_bytes(b'abcd')
            (flow/'profile.json').write_text(json.dumps({'path': str(execution/'referenced.npy'),
                                                         'other': 'selection-panel/discard.npy'}))
            state = {'active_round': None, 'rounds': {'R001': {'step': 'RECORDED'}}}
            with patch.object(clean.rounds, 'state', return_value=state):
                proposed = clean.candidates(flow, state)
                safe = proposed-clean.referenced_files(flow, proposed)
            self.assertEqual(safe, {(execution/'discard.npy').resolve()})
            groups = clean.grouped(flow, safe)
            self.assertEqual(groups, [((execution/'discard.npy').resolve(), 4, 1)])

    def test_clean_preserves_tracked_and_current_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            flow = Path(tmp)
            work = flow/'rounds/R001/work'
            work.mkdir(parents=True)
            (work/'frozen.json').write_text('{}')
            (work/'tracked.json').write_text('{}')
            (work/'result.json').write_text('{}')
            (work/'REPORT_CN.md').write_text('report')
            (flow/'profile.json').write_text(json.dumps({'cache': 'rounds/R001/work/frozen.json'}))
            state = {'active_round': None, 'rounds': {'R001': {'step': 'ABORTED'}}}
            with patch.object(clean, 'tracked_files', return_value={(work/'tracked.json').resolve()}):
                proposed = clean.candidates(flow, state)
                self.assertEqual(proposed-clean.referenced_files(flow, proposed), set())

    def test_clean_follows_references_from_a_kept_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            flow = Path(tmp)
            work = flow/'rounds/R001/work'
            work.mkdir(parents=True)
            target = work/'needed.npy'
            target.write_bytes(b'data')
            manifest = work/'manifest.json'
            manifest.write_text(json.dumps({'path': str(target)}))
            (flow/'profile.json').write_text(json.dumps({'path': str(manifest)}))
            state = {'active_round': None, 'rounds': {'R001': {'step': 'ABORTED'}}}
            proposed = clean.candidates(flow, state)
            self.assertEqual(proposed-clean.referenced_files(flow, proposed), set())

    def test_clean_protects_paths_referenced_by_other_project_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            flow = root/'flow'
            work = flow/'rounds/R001/work'
            work.mkdir(parents=True)
            target = work/'needed.npy'
            target.write_bytes(b'data')
            external = root/'reference.md'
            external.write_text('flow/rounds/R001/work/needed.npy')
            state = {'active_round': None, 'rounds': {'R001': {'step': 'ABORTED'}}}
            with patch.object(clean, 'external_sources', return_value=[external]):
                proposed = clean.candidates(flow, state)
                self.assertEqual(proposed-clean.referenced_files(flow, proposed), set())

    def test_cache_reference_is_confined_and_legacy_paths_still_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            flow = Path(tmp)
            self.assertEqual(rounds.input_path(flow, {'id': 'R1'}), flow/'rounds/R1/inputs')
            self.assertEqual(rounds.input_path(flow, {'id': 'R1', 'input_path': 'cache/inputs/abc'}),
                             flow/'cache/inputs/abc')
            with self.assertRaisesRegex(ValueError, 'outside'):
                rounds.input_path(flow, {'id': 'R1', 'input_path': '../outside'})

    def test_reclaimable_space_excludes_files_with_kept_hardlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp)/'first'
            second = Path(tmp)/'second'
            first.write_bytes(b'a'*4096)
            os.link(first, second)
            self.assertEqual(clean.reclaimable({first}), 0)
            self.assertEqual(clean.reclaimable({first, second}), first.stat().st_blocks*512)

    def test_auto_rejects_code_and_requires_explicit_checkpoint_rationale(self):
        with tempfile.TemporaryDirectory() as tmp:
            flow = Path(tmp)
            plan, why = flow/'plan.json', flow/'why.md'
            plan.write_text('{"needs_code": true}')
            why.write_text('理由')
            with self.assertRaisesRegex(ValueError, 'needs_code=false'):
                auto.run(flow, plan, why)
            plan.write_text('{"needs_code": false}')
            with patch.object(rounds, 'state', return_value={'active_round': None, 'lifecycle': 'CHECKPOINT'}), \
                 patch.object(rounds, 'resume') as resume:
                with self.assertRaisesRegex(ValueError, '--resume-why'):
                    auto.run(flow, plan, why)
                resume.assert_not_called()

    def test_summary_keeps_missing_scores_visible(self):
        annual = {'2025': {'score': None, 'parts': {'return': {'actual': None},
                  'coverage': {'actual': None, 'target': 4}}}}
        result = {'candidates': {'P1': {'decision': {'candidate': {'score': None, 'annual': annual},
                   'checks': [{'rule': 'entries', 'year': '2025', 'ok': False}], 'status': 'branch'}}}}
        rendered = auto.summary(result)
        self.assertIn('缺失', rendered)
        self.assertIn('entries 2025', rendered)

    def test_g1_failure_keeps_only_the_new_scratch_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            flow = Path(tmp)
            with patch.object(runner, '_independent_g1', side_effect=ValueError('broken')):
                with self.assertRaisesRegex(ValueError, 'broken'):
                    runner.independent_g1(flow, {'id': 'R001'}, {}, 'P1', {})
            self.assertEqual(len(list((flow/'tmp/g1/R001/P1').glob('run-*'))), 1)

    def test_g1_success_keeps_proof_and_removes_only_its_own_scratch(self):
        with tempfile.TemporaryDirectory() as tmp:
            flow = Path(tmp)
            old = flow/'tmp/g1/R001/P1/old-run'
            old.mkdir(parents=True)
            (old/'keep').write_text('existing')
            current = {'id': 'R001'}
            state = {'components': {'selection': {'version': 'IE47'}}}
            cfg = {'datasets': {'items': [{'name': 'trader-data-v1'}]}}
            def stage(*args, **kwargs):
                scratch = Path(args[0][-1])
                (scratch/'g1.json').write_text('{"candidate": {}}')
                checks = scratch/'execution-2025-12-31/checks.json'
                checks.parent.mkdir()
                checks.write_text('{"ok": true}')
            adapter = SimpleNamespace(g1_steps=lambda *args: [])
            with patch.object(rounds, 'active', return_value=(state, current)), \
                 patch.object(rounds, 'guard'), patch.object(rounds, 'plan_bytes', return_value=b'{}'), \
                 patch.object(runner.profile, 'adapter', return_value=adapter), \
                 patch.object(runner.subprocess, 'run', side_effect=stage), \
                 patch.object(runner, 'g1_passed', return_value=True):
                proof = runner.independent_g1(flow, current, {}, 'P1', cfg)
            self.assertTrue(proof['passed'])
            self.assertEqual((flow/'rounds/R001/g1/P1/execution-2025-12-31/checks.json').read_text(),
                             '{"ok": true}')
            self.assertEqual(list((flow/'tmp/g1/R001/P1').iterdir()), [old])

    def test_indicators_are_reused_and_corruption_is_rejected(self):
        import numpy as np
        from studies.martin_luk import stage_profile

        with tempfile.TemporaryDirectory() as tmp:
            calls = []
            def calculate():
                calls.append(True)
                return {name: np.array([1., 2.]) for name in stage_profile.NAMES}
            first = stage_profile.cached_indicators(tmp, 'data-code-params', 'US.A', calculate)
            second = stage_profile.cached_indicators(tmp, 'data-code-params', 'US.A', calculate)
            self.assertEqual(len(calls), 1)
            for name in stage_profile.NAMES:
                np.testing.assert_array_equal(first[name], second[name])
            path = next(Path(tmp).rglob('*.npz'))
            path.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'changed'):
                stage_profile.cached_indicators(tmp, 'data-code-params', 'US.A', calculate)

    def test_indicator_identity_changes_with_data_reader_code(self):
        from studies.martin_luk import stage_profile

        with patch.object(stage_profile, 'sha', side_effect=lambda path: str(path)):
            before = stage_profile.indicator_identity('/tmp/flow')
        with patch.object(stage_profile, 'sha', side_effect=lambda path:
                          str(path)+('changed' if path.name == 'dataset.py' else '')):
            after = stage_profile.indicator_identity('/tmp/flow')
        self.assertNotEqual(before, after)

    def test_holdout_does_not_change_the_shared_selection_cache(self):
        from studies.trader_replication.rflow import profile

        with tempfile.TemporaryDirectory() as tmp:
            flow = Path(tmp)
            inputs = flow/'cache/inputs/key'
            inputs.mkdir(parents=True)
            (inputs/'selection-inputs.json').write_text('{"selection": true}')
            before = rounds.input_fingerprints(inputs)
            plan = {'line': 'trading', 'kind': 'strategy', 'selection_rule': 'max_score_then_first',
                    'candidates': {'P1': {'trade': {'risk': 1}}}}
            worker_path = 'studies/martin_luk/rflow_evaluator.py'
            current = {'id': 'R001', 'line': 'trading', 'kind': 'strategy', 'step': 'PREREGISTERED',
                       'worker_path': worker_path, 'worker_sha256': rounds.digest(rounds.ROOT/worker_path),
                       'plan_sha256': 'registered'}
            state = {'versions': [{'version': 'v2'}], 'components': {}}
            comparison = {'annual': {}}
            cfg = {'datasets': {'items': [{'name': 'trader-data-v1'}]}, 'holdout': {'year': '2026'}}
            def prepare(state, cfg, folder, phase):
                self.assertEqual(phase, 'holdout')
                (folder/'holdout-inputs.json').write_text('{"holdout": true}')
            adapter = SimpleNamespace(selection_cache=lambda *args: inputs, prepare=prepare)
            def evaluate(directory, current, expanded, cfg, name, phase):
                if phase == 'holdout':
                    actual = profile.read(directory/current['plan_path'])['_rflow']['inputs']
                    self.assertEqual(Path(actual), flow/'rounds/R001/holdout-inputs')
                    return {'return': .1}
                return {'record': {}, 'reference': comparison}
            with patch.object(rounds, 'active', return_value=(state, current)), \
                 patch.object(rounds, 'guard'), patch.object(rounds, 'plan_bytes', return_value=json.dumps(plan).encode()), \
                 patch.object(rounds, 'reference', return_value=comparison), \
                 patch.object(profile, 'load', return_value=cfg), patch.object(profile, 'adapter', return_value=adapter), \
                 patch.object(runner, 'run_worker', side_effect=evaluate), \
                 patch.object(runner, 'independent_g1', return_value={'passed': True, 'sha256': 'proof'}), \
                 patch.object(runner, 'guarded_choose', return_value='P1'), \
                 patch.object(runner.events, 'append') as append:
                runner.run(flow)
            self.assertEqual(rounds.input_fingerprints(inputs), before)
            finished = append.call_args_list[-1].args[1][0]['data']
            self.assertIn('holdout_input_sha256', finished)
