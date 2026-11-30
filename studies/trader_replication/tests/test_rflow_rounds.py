from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import json
import os
import shutil
import subprocess
import sys

from studies.trader_replication.rflow import context, events, machine, planlint, rounds, runner


class PlanTests(unittest.TestCase):
    def r003_fixture(self, folder, include_recorded):
        source = rounds.ROOT/'studies/martin_luk/flow'
        journal = events.read(source/'events.jsonl')
        index = next(i for i, row in enumerate(journal)
                     if row['type'] == 'recorded' and row['data'].get('round') == 'R003')
        prefix = journal[:index+int(include_recorded)]
        events.append(folder, [{'type': row['type'], 'data': row.get('data', {})} for row in prefix])
        for name in ('plan.json', 'WHY_CN.md', 'result.json', 'work/selection-S1.json', 'work/holdout-S1.json',
                     'g1/S1/g1.json'):
            target = folder/'rounds/R003'/name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source/'rounds/R003'/name, target)
        return rounds.profile.load(source)

    def setUp(self):
        # These tests exercise the existing round machinery; overview gates have their own tests.
        for name in ('require_current', 'validate_plan', 'validate_sources', 'refresh'):
            mock = patch.object(rounds.overview, name, return_value=set() if name == 'require_current' else None)
            mock.start()
            self.addCleanup(mock.stop)
        self.state = {'current_version': 'v2', 'components': {'regime': {'version': 'B4', 'status': 'frozen'},
                      'trading': {'version': 'T'}, 'selection': {'version': 'S'}}, 'history': []}
        self.cfg = {'capital': {'acceptance_profile': 'L2.8', 'profiles': {'L2.8': {
            'initial': 2.8, 'maintenance': .3, 'margin_rate': .07}}, 'deleverage_methods': ['weakest_first']},
            'regime': {'max_overrides_per_line_state': 2}, 'datasets': {'items': []},
            'hard_lines': {'annual_return_min': 0},
            'selection_years': ['2024', '2025'], 'holdout': {'year': '2026'},
            'user': {'matching': {'weights': {'return': 30, 'coverage': 30, 'payoff': 15, 'win': 15, 'short': 10},
                     'min_side_sample': 30, 'min_gain': 2, 'success_score': 80, 'success_return_score': 80,
                     'hard_lines': {'annual_return': 0, 'win_rate': .35, 'entries': 52}}},
            'behaviour_card': {y: {'return': 2., 'win': .2, 'payoff': 5.,
                                   'sources': {'return': 's', 'win': 's', 'payoff': 's'}}
                               for y in ('2024', '2025')}}
        self.plan = {'line': 'trading', 'scope': 'common', 'kind': 'strategy', 'mechanism': ['close_stop'],
                     'quotes': ['RULES: close stop'], 'profile_items': ['capital'], 'compare': 'v2',
                     'upper_bound': {'value': 4, 'how': 'eligible segments'},
                     'candidates': {'T1': {'trade': {'stop': 'close'}}}, 'needs_code': False,
                     'selection_rule': 'max_score_then_first'}
        self.plan['context_factors'] = {name: {'decision': '证据不足', 'basis': '测试数据缺失'}
                                        for name in context.factor_ids()}

    def write_context_report(self, folder, plan):
        header = ['因素', '当前 '+plan['compare'], *plan['candidates']]
        rows = [header] + [[name]+['证据不足']*(len(header)-1) for name in context.factor_ids()]
        (folder/'rounds/R001/REPORT_CN.md').write_text(
            '\n'.join('| '+' | '.join(row)+' |' for row in rows), encoding='utf-8')

    def test_valid_plan_and_candidate_count(self):
        self.assertTrue(planlint.validate(self.plan, '理由', self.state, self.cfg)['ok'])
        self.plan['candidates'] = {str(i): {'trade': {}} for i in range(6)}
        with self.assertRaises(ValueError):
            planlint.validate(self.plan, '理由', self.state, self.cfg)

    def test_rejects_bar_cross_line_and_capital_changes(self):
        for change in ({'compare': 'v0'}, {'candidates': {'T': {'allocate': {'max_open': 9}}}},
                       {'candidates': {'T': {'trade': {'rule_opts': {'max_gross': 99}}}}}):
            plan = dict(self.plan, **change)
            with self.assertRaises(ValueError):
                planlint.validate(plan, '理由', self.state, self.cfg)

    def test_state_overrides_need_frozen_regime_and_profile_limit(self):
        plan = deepcopy(self.plan)
        plan['scope'] = 'up'
        self.state['components']['regime']['status'] = 'candidate'
        with self.assertRaises(ValueError):
            planlint.validate(plan, '理由', self.state, self.cfg)
        self.state['components']['regime']['status'] = 'frozen'
        plan['candidates']['T1']['trade'] = {'a': 1, 'b': 2, 'c': 3}
        with self.assertRaises(ValueError):
            planlint.validate(plan, '理由', self.state, self.cfg)

    def test_failed_mechanism_needs_an_explanation(self):
        self.state['history'] = [{'line': 'trading', 'verdict': 'branch', 'mechanism': 'close_stop'}]
        with self.assertRaises(ValueError):
            planlint.validate(self.plan, '理由', self.state, self.cfg)
        self.assertTrue(planlint.validate(self.plan, '差别：调整执行', self.state, self.cfg)['ok'])

    def test_code_requires_timing_test_and_rejects_hourly_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root/'studies/martin_luk'
            folder.mkdir(parents=True)
            code, timing = folder/'candidate.py', folder/'test_execution.py'
            code.write_text('def run(): pass\n')
            timing.write_text('def test_timing(): assert True\n')
            plan = dict(self.plan, needs_code=True, code_paths=['studies/martin_luk/candidate.py'],
                        timing_tests=['studies/martin_luk/test_execution.py'])
            self.assertTrue(planlint.validate(plan, '理由', self.state, self.cfg, root)['ok'])
            code.write_text('load_hourly()\n')
            with self.assertRaises(ValueError):
                planlint.validate(plan, '理由', self.state, self.cfg, root)
            code.write_text("open('data/not-approved/prices.csv')\n")
            with self.assertRaises(ValueError):
                planlint.validate(plan, '理由', self.state, self.cfg, root)

    def test_plan_can_register_the_workflow_scanner_itself(self):
        from studies.trader_replication import datasets

        plan = dict(self.plan, needs_code=True,
                    code_paths=['studies/trader_replication/rflow/planlint.py',
                                'studies/trader_replication/rflow/rounds.py'],
                    timing_tests=['studies/martin_luk/tests/test_rflow_shorts_timing.py'])
        with patch.object(datasets, 'scan', return_value={'ok': True}):
            self.assertTrue(planlint.validate(plan, '理由', self.state, self.cfg)['ok'])

    def test_workflow_fingerprint_includes_the_plan_scanner(self):
        folder = rounds.ROOT/'studies/martin_luk/flow'
        selection_only = bool(os.environ.get('RFLOW_SELECTION_ONLY'))
        cfg = rounds.profile.load(folder, selection_only=selection_only)
        original = rounds.digest
        excluded = {(folder/'behaviour/2026.json').resolve(), (folder/'score_evidence.json').resolve(),
                    (rounds.ROOT/cfg['legs']['path']).resolve()} if selection_only else set()
        def digest(path):
            return 'f'*64 if Path(path).resolve() in excluded else original(path)
        with patch.object(rounds, 'digest', side_effect=digest):
            before = rounds.fingerprint(folder, cfg)
        for scanner in (rounds.ROOT/'studies/trader_replication/rflow/planlint.py',
                        rounds.ROOT/'studies/trader_replication/rflow/overview.py',
                        rounds.ROOT/'studies/martin_luk/rflow_overview.py'):
            with patch.object(rounds, 'digest', side_effect=lambda path: '0'*64 if Path(path) == scanner else digest(path)):
                self.assertNotEqual(before, rounds.fingerprint(folder, cfg))

    def test_registered_plan_change_is_rejected_before_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            events.append(folder, [{'type': 'adopted', 'data': dict(self.state, lifecycle='READY')},
                {'type': 'round_opened', 'data': {'id': 'R001', 'line': 'trading', 'scope': 'common',
                 'kind': 'strategy', 'fingerprint': 'fixed', 'review_limit': 2}}])
            source, why = folder/'draft.json', folder/'WHY_CN.md'
            source.write_text(json.dumps(dict(self.plan, worker='studies/trader_replication/rflow/worker.py')))
            why.write_text('理由', encoding='utf-8')
            with patch.object(rounds.profile, 'load', return_value=self.cfg), \
                 patch.object(rounds, 'fingerprint', return_value='fixed'):
                rounds.plan(folder, source, why)
                rounds.review(folder, True)
                rounds.prereg(folder)
                target = folder/'rounds/R001/plan.json'
                target.write_text('{}')
                with self.assertRaisesRegex(ValueError, 'plan changed'):
                    runner.run(folder)
                self.assertEqual(rounds.active(folder)[1]['step'], 'PREREGISTERED')
                rounds.abort(folder, 'plan changed')
                state = rounds.state(folder)
                self.assertIsNone(state['active_round'])
                self.assertEqual(state['history'][-1]['verdict'], 'aborted')

    def test_native_evaluator_with_new_code_uses_timing_tests_and_frozen_inputs(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from studies.trader_replication import datasets

        self.state['versions'] = [{'version': 'v2', 'components': {'regime': 'B4', 'selection': 'S', 'trading': 'T'}}]
        plan = dict(self.plan, needs_code=True, g1_all=True,
                    code_paths=['studies/trader_replication/rflow/worker.py'],
                    timing_tests=['studies/trader_replication/tests/test_rflow.py'])
        def prepare_inputs(state, cfg, inputs, phase):
            (inputs/f'{phase}-inputs.json').write_text('{"safe": true}')
        adapter = SimpleNamespace(validate_plan=Mock(), prepare=Mock(side_effect=prepare_inputs))
        evaluator = 'studies/martin_luk/rflow_evaluator.py'
        ref = {'frozen': True}
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            events.append(folder, [{'type': 'adopted', 'data': dict(self.state, lifecycle='READY')},
                {'type': 'round_opened', 'data': {'id': 'R001', 'line': 'trading', 'scope': 'common',
                 'kind': 'strategy', 'fingerprint': 'fixed', 'review_limit': 2}}])
            source, why = folder/'draft.json', folder/'WHY_CN.md'
            source.write_text(json.dumps(plan))
            why.write_text('理由', encoding='utf-8')

            def fake_worker(directory, current, expanded, settings, name, phase):
                self.assertEqual(expanded['_rflow']['reference'], ref)
                value = {'record': {}, 'reference': ref}
                work = directory/'rounds'/current['id']/'work'
                (work/f'{phase}-{name}.json').write_text(json.dumps(value))
                return value

            def fake_g1(directory, current, plan, name, settings):
                destination = directory/'rounds'/current['id']/'g1'/name
                destination.mkdir(parents=True)
                path = destination/'g1.json'
                path.write_text('{"candidate": {}}')
                return {'sha256': rounds.digest(path), 'passed': False}

            with patch.object(rounds.profile, 'load', return_value=self.cfg), \
                 patch.object(rounds.profile, 'adapter', return_value=adapter), \
                 patch.object(rounds.profile, 'evaluator', return_value=evaluator), \
                 patch.object(rounds, 'fingerprint', return_value='fixed'), \
                 patch.object(rounds, 'reference', return_value=ref), \
                 patch.object(datasets, 'scan', return_value={'ok': True}), \
                 patch.object(runner, 'run_timing_tests') as timing, \
                 patch.object(runner, 'independent_g1', side_effect=fake_g1) as g1, \
                 patch.object(runner, 'run_worker', side_effect=fake_worker):
                rounds.plan(folder, source, why)
                rounds.review(folder, True)
                rounds.prereg(folder)
                self.assertEqual(rounds.active(folder)[1]['worker_path'], evaluator)
                self.assertIsNone(runner.run(folder)['selected'])
                snapshot = folder/'rounds/R001/inputs/selection-inputs.json'
                snapshot.write_text('{}')
                with self.assertRaisesRegex(ValueError, 'frozen inputs changed'):
                    rounds.verify(folder)
                snapshot.write_text('{"safe": true}')
                rounds.verify(folder)
            adapter.validate_plan.assert_called_once()
            adapter.prepare.assert_called_once()
            timing.assert_called_once()
            g1.assert_called_once()

    def test_selection_only_winner_never_reads_holdout_or_promotes(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from studies.trader_replication import datasets
        self.state['versions'] = [{'version': 'v2', 'components': {}}]
        plan = dict(self.plan, selection_only=True)
        phases = []
        def prepare(state, cfg, inputs, phase):
            phases.append(phase)
            (inputs/f'{phase}-inputs.json').write_text('{}')
        adapter = SimpleNamespace(validate_plan=Mock(), prepare=prepare)
        def choose(plan, candidates, cfg, **kwargs):
            for row in candidates.values():
                row['decision'] = {'status': 'accepted'}
            return 'T1'
        def worker(directory, current, expanded, cfg, name, phase):
            phases.append(phase)
            value = {'record': {}, 'reference': {}}
            (directory/'rounds/R001/work'/f'{phase}-{name}.json').write_text(json.dumps(value))
            return value
        def g1(directory, current, plan, name, cfg):
            path = directory/'rounds/R001/g1'/name/'g1.json'
            path.parent.mkdir(parents=True)
            path.write_text('{"candidate": {}}')
            return {'passed': True, 'sha256': rounds.digest(path)}
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            events.append(folder, [{'type': 'adopted', 'data': dict(self.state, lifecycle='READY')},
                {'type': 'round_opened', 'data': dict(id='R001', line='trading', scope='common',
                    kind='strategy', fingerprint='fixed', review_limit=2)}])
            source, why = folder/'draft.json', folder/'WHY_CN.md'
            source.write_text(json.dumps(plan)); why.write_text('理由')
            with patch.object(rounds.profile, 'load', return_value=self.cfg), \
                 patch.object(rounds.profile, 'adapter', return_value=adapter), \
                 patch.object(rounds.profile, 'evaluator', return_value='studies/martin_luk/rflow_evaluator.py'), \
                 patch.object(rounds, 'fingerprint', return_value='fixed'), \
                 patch.object(rounds, 'reference', return_value={}), \
                 patch.object(datasets, 'scan', return_value={'ok': True}), \
                 patch.object(runner, 'guarded_choose', side_effect=choose), \
                 patch.object(runner, 'independent_g1', side_effect=g1), \
                 patch.object(runner, 'run_worker', side_effect=worker):
                rounds.plan(folder, source, why); rounds.review(folder, True); rounds.prereg(folder)
                self.assertEqual(runner.run(folder)['selected'], 'T1')
                path = folder/'rounds/R001/result.json'
                events.append(folder, [{'type': 'verified', 'data': dict(round='R001', result_sha256=rounds.digest(path))}])
                self.write_context_report(folder, plan)
                with patch.object(rounds, 'guard'), \
                     patch.object(rounds.scoring, 'accept_by_score', return_value={'status': 'accepted'}), \
                     patch.object(runner, 'g1_passed', return_value=True), \
                     patch.object(rounds.versions, 'render'), \
                     patch.object(rounds, 'checkpoint'):
                    self.assertEqual(rounds.record(folder), 'branch')
            state = rounds.state(folder)
            self.assertEqual(state['current_version'], 'v2')
            self.assertTrue(state['history'][-1]['promotion_deferred'])
            self.assertFalse(state['rounds']['R001']['holdout_used'])
            self.assertNotIn('holdout', phases)
        with self.assertRaisesRegex(ValueError, 'forbids'):
            runner.run_worker(None, None, {'selection_only': True}, None, 'T1', 'holdout')

    def test_journal_rejects_a_second_holdout_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            events.append(folder, [{'type': 'adopted', 'data': dict(self.state, lifecycle='READY')},
                {'type': 'round_opened', 'data': {'id': 'R001', 'kind': 'strategy'}},
                {'type': 'plan_registered', 'data': {'round': 'R001'}},
                {'type': 'review_passed', 'data': {'round': 'R001'}},
                {'type': 'preregistered', 'data': {'round': 'R001', 'plan_sha256': 'a'}},
                {'type': 'run_started', 'data': {'round': 'R001', 'plan_sha256': 'a'}},
                {'type': 'holdout_used', 'data': {'round': 'R001'}}])
            before = (folder/'events.jsonl').read_bytes()
            with self.assertRaises(ValueError):
                events.append(folder, [{'type': 'holdout_used', 'data': {'round': 'R001'}}])
            self.assertEqual(before, (folder/'events.jsonl').read_bytes())

    def test_manual_checkpoint_can_resume_with_nonblocking_decisions(self):
        from studies.trader_replication import pipeline

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            events.append(folder, [{'type': 'adopted', 'data': dict(self.state, lifecycle='ITERATING',
                required_decisions=['fidelity thresholds', 'return gap threshold'])}])
            with patch.object(rounds.profile, 'load', return_value=self.cfg), \
                 patch.object(pipeline, 'checkpoint', return_value={'stop': False, 'reasons': []}):
                rounds.checkpoint(folder, manual=True)
            self.assertEqual(rounds.state(folder)['lifecycle'], 'CHECKPOINT')
            events.append(folder, [{'type': 'resumed'}])
            self.assertEqual(rounds.state(folder)['lifecycle'], 'ITERATING')

    def test_checkpoint_progress_means_accepted_and_holdout_uses_current_floor(self):
        cfg = deepcopy(self.cfg)
        cfg['hard_lines']['annual_return_min'] = -1
        cfg['checkpoint'] = {'default_rounds': 3, 'no_progress_rounds': 2, 'review_failures': 2}
        history = [{'line': 'trading', 'cell': 'trading:common', 'status': 'branch', 'progress': True},
                   {'line': 'trading', 'cell': 'trading:common', 'status': 'branch', 'progress': True,
                    'holdout_return': -.01}]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            events.append(folder, [{'type': 'adopted', 'data': dict(self.state, lifecycle='ITERATING',
                                                                    run_history=history)}])
            with patch.object(rounds.profile, 'load', return_value=cfg):
                result = rounds.checkpoint(folder)
            reasons = {reason['rule'] for reason in result['reasons']}
            self.assertIn('same_cell_no_progress', reasons)
            self.assertIn('holdout_loss', reasons)

    def test_one_branch_does_not_trigger_two_round_checkpoint(self):
        cfg = deepcopy(self.cfg)
        cfg['checkpoint'] = {'default_rounds': 3, 'no_progress_rounds': 2, 'review_failures': 2}
        history = [{'id': 'R001', 'line': 'joint', 'cell': 'joint:common', 'status': 'branch'}]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            events.append(folder, [{'type': 'adopted', 'data': dict(self.state, lifecycle='ITERATING',
                                                                    run_history=history)}])
            with patch.object(rounds.profile, 'load', return_value=cfg):
                result = rounds.checkpoint(folder)
            self.assertFalse(result['stop'], result['reasons'])
            self.assertEqual(rounds.state(folder)['lifecycle'], 'ITERATING')

    def test_resume_after_false_automatic_checkpoint_preserves_streak(self):
        cfg = deepcopy(self.cfg)
        cfg['checkpoint'] = {'default_rounds': 3, 'no_progress_rounds': 2, 'review_failures': 2}
        first = {'id': 'R001', 'line': 'joint', 'cell': 'joint:common', 'status': 'branch'}
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            events.append(folder, [{'type': 'adopted', 'data': dict(self.state, lifecycle='CHECKPOINT',
                checkpoint={'manual': False, 'reasons': [{'rule': 'same_cell_no_progress'}]},
                run_history=[first])}])
            with patch.object(rounds.profile, 'load', return_value=cfg):
                rounds.resume(folder, '\n'.join(f'{key}：已核对。' for key in rounds.overview.NAMES))
                restored = rounds.state(folder)
                self.assertEqual(restored['lifecycle'], 'ITERATING')
                self.assertEqual(restored['run_history'], [first])
                events.append(folder, [{'type': 'checkpoint', 'data': {'manual': False}}])
                events.append(folder, [{'type': 'resumed'}])
                self.assertEqual(rounds.state(folder)['run_history'], [])

    def test_resume_after_genuine_automatic_checkpoint_starts_new_run(self):
        cfg = deepcopy(self.cfg)
        cfg['checkpoint'] = {'default_rounds': 3, 'no_progress_rounds': 2, 'review_failures': 2}
        history = [{'id': f'R{i:03d}', 'line': 'joint', 'cell': 'joint:common', 'status': 'branch'}
                   for i in (1, 2)]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            events.append(folder, [{'type': 'adopted', 'data': dict(self.state, lifecycle='CHECKPOINT',
                checkpoint={'manual': False, 'reasons': [{'rule': 'same_cell_no_progress'}]},
                run_history=history)}])
            with patch.object(rounds.profile, 'load', return_value=cfg):
                rounds.resume(folder, '\n'.join(f'{key}：已核对。' for key in rounds.overview.NAMES))
            restored = rounds.state(folder)
            self.assertEqual(restored['lifecycle'], 'ITERATING')
            self.assertEqual(restored['run_history'], [])

    def test_failed_timing_test_prevents_preregistration(self):
        from studies.trader_replication import datasets

        plan = dict(self.plan, needs_code=True,
                    code_paths=['studies/trader_replication/rflow/worker.py'],
                    timing_tests=['studies/trader_replication/tests/test_rflow.py'])
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            events.append(folder, [{'type': 'adopted', 'data': dict(self.state, lifecycle='READY')},
                {'type': 'round_opened', 'data': {'id': 'R001', 'line': 'trading', 'scope': 'common',
                 'kind': 'strategy', 'fingerprint': 'fixed', 'review_limit': 2}}])
            source, why = folder/'draft.json', folder/'WHY_CN.md'
            source.write_text(json.dumps(plan))
            why.write_text('理由', encoding='utf-8')
            with patch.object(rounds.profile, 'load', return_value=self.cfg), \
                 patch.object(rounds.profile, 'adapter') as adapter, \
                 patch.object(rounds.profile, 'evaluator', return_value='studies/martin_luk/rflow_evaluator.py'), \
                 patch.object(rounds, 'fingerprint', return_value='fixed'), \
                 patch.object(datasets, 'scan', return_value={'ok': True}), \
                 patch.object(runner, 'run_timing_tests', side_effect=subprocess.CalledProcessError(1, 'test')):
                adapter.return_value.validate_plan.return_value = True
                rounds.plan(folder, source, why)
                rounds.review(folder, True)
                with self.assertRaises(subprocess.CalledProcessError):
                    rounds.prereg(folder)
                self.assertEqual(rounds.active(folder)[1]['step'], 'REVIEWED')

    def test_g1_requires_upstream_and_checked_win(self):
        cuts = [{'cut': d, 'ok': True} for d in ('2024-09-30', '2025-09-30')]
        g1 = {'data': {'ok': True}, 'fills': {'ok': True, 'executions': 1, 'n_bad': 0},
              'win_rate': {'ok': True, 'status': 'checked', 'win': .2, 'trades': 30},
              'lookahead': {'ok': True, 'upstream': {'ok': True, 'cuts': cuts},
                            'downstream': {'ok': True, 'cuts': cuts}}}
        self.assertTrue(runner.g1_passed(g1))
        g1['lookahead'].pop('upstream')
        self.assertFalse(runner.g1_passed(g1))
        g1['lookahead']['upstream'] = {'ok': True, 'cuts': cuts}
        g1['win_rate']['status'] = 'unchecked'
        self.assertFalse(runner.g1_passed(g1))

    @unittest.skipIf(os.environ.get('RFLOW_SELECTION_ONLY'), 'fixture copies recorded holdout evidence')
    def test_record_freezes_native_components_when_new_code_was_registered(self):
        from functools import partial
        from types import SimpleNamespace
        from unittest.mock import Mock

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cfg = self.r003_fixture(folder, False)
            cache = Mock(side_effect=lambda directory, state, cfg, line, component, details:
                         {'path': f"frozen/{line}/{component['version']}.json", 'sha256': 'a'*64})
            with patch.object(rounds, 'guard'), patch.object(rounds.profile, 'load', return_value=cfg), \
                 patch.object(rounds.profile, 'adapter', return_value=SimpleNamespace(save_cache=cache)), \
                 patch.object(rounds.scoring, 'accept_by_score',
                              side_effect=partial(rounds.scoring.accept_by_score, standard='v1')), \
                 patch.object(rounds.profile, 'write'), patch.object(rounds.versions, 'render'), \
                 patch.object(rounds, 'checkpoint'):
                self.assertEqual(rounds.record(folder), 'accepted')
                rounds.overview.refresh.assert_called_once_with(folder)
            state = rounds.state(folder)
            self.assertEqual(state['current_version'], 'v4')
            self.assertEqual(cache.call_count, 2)
            self.assertTrue(all(state['components'][line].get('cache') for line in ('trading', 'merge')))

    @unittest.skipIf(os.environ.get('RFLOW_SELECTION_ONLY'), 'fixture copies recorded holdout evidence')
    def test_recorded_native_cache_can_be_repaired_without_rerunning(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cfg = self.r003_fixture(folder, True)
            before = rounds.state(folder)
            self.assertIsNone(before['components']['merge'].get('cache'))
            with self.assertRaisesRegex(ValueError, 'current recorded components'):
                machine.transition(before, {'type': 'component_caches_repaired', 'data': {
                    'round': 'R003', 'version': 'v3', 'result_sha256': before['rounds']['R003']['result_sha256'],
                    'components': before['rounds']['R003']['components']}})
            def save(directory, state, cfg, line, component, details):
                self.assertEqual(state['components']['merge']['version'], 'R002_T1')
                path = directory/'frozen'/line/(component['version']+'.json')
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(details, sort_keys=True))
                return {'path': str(path.relative_to(directory)), 'sha256': rounds.digest(path)}
            def load(directory, cfg, line, component):
                pin = component['cache']
                self.assertEqual(rounds.digest(directory/pin['path']), pin['sha256'])
                return {'verified': True}
            adapter = SimpleNamespace(save_cache=save, local_cache=load)
            result = folder/'rounds/R003/result.json'
            original = result.read_text()
            result.write_text('{}')
            original_digest = rounds.digest
            framework = {**before['rounds']['R003']['code_sha256'],
                         **json.loads((folder/'rounds/R003/plan.json').read_text())['framework_sha256']}
            def historical_digest(path):
                for name, sha in framework.items():
                    if Path(path).resolve() == (rounds.ROOT/name).resolve():
                        return sha
                return original_digest(path)
            with patch.object(rounds.profile, 'load', return_value=cfg), \
                 patch.object(rounds.profile, 'adapter', return_value=adapter), \
                 patch.object(rounds, 'digest', side_effect=historical_digest), \
                 patch.object(rounds, 'input_fingerprints', return_value=before['rounds']['R003']['input_sha256']):
                with self.assertRaisesRegex(ValueError, 'result'):
                    rounds.repair_cache(folder, 'R003')
                result.write_text(original)
                rounds.repair_cache(folder, 'R003')
                after = rounds.state(folder)
                self.assertEqual(after['current_version'], 'v4')
                self.assertEqual(after['rounds']['R003']['step'], 'RECORDED')
                self.assertEqual(after['history'], before['history'])
                self.assertTrue(all(after['components'][line].get('cache') for line in ('trading', 'merge')))
                count = len(events.read(folder/'events.jsonl'))
                rounds.repair_cache(folder, 'R003')
                self.assertEqual(len(events.read(folder/'events.jsonl')), count)

    def test_joint_round_runs_and_verifies_each_generated_ablation(self):
        plan = dict(self.plan, line='joint', worker='studies/trader_replication/rflow/worker.py',
                    selection_rule='max_score_then_first', candidates={
                        'J1': {'trade': {'stop': 'close', 'trail': 3}, 'allocate': {'slots': 9}}})
        controls = planlint.ablations(plan)
        self.assertEqual(len(controls), 3)
        self.assertEqual(controls['J1__ablation_1']['candidate'],
                         {'trade': {'trail': 3}, 'allocate': {'slots': 9}})
        calls, ref = [], {'frozen': True}
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            events.append(folder, [{'type': 'adopted', 'data': dict(self.state, lifecycle='READY')},
                {'type': 'round_opened', 'data': {'id': 'R001', 'line': 'joint', 'scope': 'common',
                 'kind': 'strategy', 'fingerprint': 'fixed', 'review_limit': 2}}])
            source, why = folder/'draft.json', folder/'WHY_CN.md'
            source.write_text(json.dumps(plan))
            why.write_text('理由', encoding='utf-8')

            def fake_worker(directory, current, expanded, settings, name, phase):
                calls.append((name, phase, expanded['candidates'][name]))
                value = {'record': {'name': name}, 'reference': ref}
                work = directory/'rounds'/current['id']/'work'
                (work/f'{phase}-{name}.json').write_text(json.dumps(value))
                return value

            with patch.object(rounds.profile, 'load', return_value=self.cfg), \
                 patch.object(rounds, 'fingerprint', return_value='fixed'), \
                 patch.object(rounds, 'reference', return_value=ref), \
                 patch.object(runner, 'run_worker', side_effect=fake_worker):
                rounds.plan(folder, source, why)
                rounds.review(folder, True)
                rounds.prereg(folder)
                runner.run(folder)
                expanded = folder/'rounds/R001/work/plan-expanded.json'
                before = expanded.read_text()
                expanded.write_text('{}')
                with self.assertRaisesRegex(ValueError, 'ablation plan differs'):
                    rounds.verify(folder)
                expanded.write_text(before)
                rounds.verify(folder)
            self.assertEqual([name for name, _, _ in calls], ['J1', *controls])
            self.assertTrue(all(phase == 'selection' for _, phase, _ in calls))
            self.assertEqual(rounds.active(folder)[1]['step'], 'VERIFIED')

    def test_empty_martin_ablation_matches_recorded_reference(self):
        folder = rounds.ROOT/'studies/martin_luk/flow'
        if os.environ.get('RFLOW_SELECTION_ONLY'):
            self.assertFalse(rounds.state(folder)['rounds']['R006']['holdout_used'])
        result = json.loads((folder/'rounds/R006/result.json').read_text())
        actual = result['ablations']['M2__ablation_1']['result']
        self.assertEqual(actual['record']['annual'], actual['reference']['annual'])
        cfg = rounds.profile.load(folder, selection_only=bool(os.environ.get('RFLOW_SELECTION_ONLY')))
        from studies.trader_replication.rflow import scoring
        self.assertEqual(scoring.accept_by_score(actual['record'], actual['reference'], cfg),
                         scoring.accept_by_score(actual['reference'], actual['reference'], cfg))
        plan = {'line': 'joint', 'candidates': {'M2': {'trade': {'market_decline_risk': 'half'}}}}
        control = planlint.ablations(plan)['M2__ablation_1']
        self.assertTrue(runner.baseline_ablation(folder, plan, control, actual['reference']))
        self.assertFalse(runner.baseline_ablation(folder, dict(plan, worker='custom.py'), control,
                                                  actual['reference']))
        control['candidate'] = {'trade': {'entry_priority': 'near'}}
        self.assertFalse(runner.baseline_ablation(folder, plan, control, actual['reference']))

    def test_worker_blocks_unapproved_data_and_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('data/allowed', 'data/denied', 'work', 'flow/behaviour'):
                (root/name).mkdir(parents=True)
            (root/'data/allowed/price.csv').write_text('allowed')
            (root/'data/denied/price.csv').write_text('denied')
            script = '''
import sys
from pathlib import Path
from studies.trader_replication.rflow import worker
root = Path(sys.argv[1])
worker.ROOT = root
cfg = {'datasets': {'items': [{'path': 'data/allowed'}]}, 'holdout': {'year': '2026'}}
worker.install_guard(cfg, root/'work', 'selection', root/'flow')
assert (root/'data/allowed/price.csv').read_text() == 'allowed'
for action in (lambda: (root/'data/denied/price.csv').read_text(),
               lambda: (root/'outside.txt').write_text('bad'),
               lambda: (root/'flow/behaviour/2026.json').read_text()):
    try:
        action()
    except PermissionError:
        continue
    raise AssertionError('guard did not reject the operation')
'''
            subprocess.run([sys.executable, '-c', script, str(root)], check=True)

    def test_worker_cannot_read_raw_panel_or_modify_prepared_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('data/allowed', 'raw-panel', 'inputs', 'work', 'flow/behaviour'):
                (root/name).mkdir(parents=True)
            (root/'raw-panel/prices.csv').write_text('2025,1\n2026,2\n')
            (root/'inputs/prices.csv').write_text('2025,1\n')
            script = '''
import sys
from pathlib import Path
from studies.trader_replication.rflow import worker
root = Path(sys.argv[1])
worker.ROOT = root
cfg = {'datasets': {'items': [{'path': 'data/allowed'}]}, 'holdout': {'year': '2026'}}
worker.install_guard(cfg, root/'work', 'selection', root/'flow', [root/'raw-panel'])
assert (root/'inputs/prices.csv').read_text() == '2025,1\\n'
for action in (lambda: (root/'raw-panel/prices.csv').read_text(),
               lambda: (root/'inputs/prices.csv').write_text('modified'),
               lambda: (root/'inputs/prices.csv').rename(root/'work/moved.csv')):
    try:
        action()
    except PermissionError:
        continue
    raise AssertionError('guard did not reject access')
'''
            subprocess.run([sys.executable, '-c', script, str(root)], check=True)

    def test_selection_guard_only_allows_its_selection_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs = root/'flow/rounds/R2/inputs'
            work = root/'flow/rounds/R2/work'
            old = root/'flow/rounds/R1/inputs'
            for folder in (inputs/'selection-panel', work, old):
                folder.mkdir(parents=True)
            (inputs/'selection-inputs.json').write_text('selection')
            (inputs/'selection-panel/close.npy').write_text('selection')
            (inputs/'holdout-inputs.json').write_text('holdout')
            (old/'holdout-inputs.json').write_text('holdout')
            (root/'flow/other-evidence.json').write_text('holdout')
            script = '''
import sys
from pathlib import Path
from studies.trader_replication.rflow import worker
root = Path(sys.argv[1]); flow = root/'flow'; inputs = flow/'rounds/R2/inputs'
cfg = {'datasets': {'items': []}, 'holdout': {'year': '2026'}}
worker.install_guard(cfg, flow/'rounds/R2/work', 'selection', flow,
                     selection_reads=[inputs/'selection-inputs.json', inputs/'selection-panel'])
assert (inputs/'selection-inputs.json').read_text() == 'selection'
assert (inputs/'selection-panel/close.npy').read_text() == 'selection'
for path in (inputs/'holdout-inputs.json', flow/'rounds/R1/inputs/holdout-inputs.json',
             flow/'other-evidence.json'):
    try:
        path.read_text()
    except PermissionError:
        continue
    raise AssertionError('selection guard read a holdout file')
'''
            subprocess.run([sys.executable, '-c', script, str(root)], check=True)

    def test_forged_worker_g1_cannot_trigger_holdout_or_acceptance(self):
        cfg = dict(self.cfg, selection_years=['2024'])
        plan = dict(self.plan, worker='studies/trader_replication/rflow/worker.py',
                    selection_rule='max_score_then_first')
        ref = {'annual': {'2024': {'return': 2., 'peak_held': 1, 'segments': 4, 'win': .2,
                                    'payoff': 5., 'trades': 60, 'closed': 60,
                                    'segment_ids': ['a', 'b', 'c', 'd'], 'peak_pending': 0}}}
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            events.append(folder, [{'type': 'adopted', 'data': dict(self.state, lifecycle='READY')},
                {'type': 'round_opened', 'data': {'id': 'R001', 'line': 'trading', 'scope': 'common',
                 'kind': 'strategy', 'fingerprint': 'fixed', 'review_limit': 2}}])
            source, why = folder/'draft.json', folder/'WHY_CN.md'
            source.write_text(json.dumps(plan))
            why.write_text('理由', encoding='utf-8')

            def fake_worker(directory, current, saved_plan, settings, name, phase):
                calls.append(phase)
                value = {'record': {'annual': {'2024': {**ref['annual']['2024'], 'peak_held': 4}}},
                         'reference': ref, 'g1': {'ok': True}}
                (directory/'rounds'/current['id']/'work'/f'{phase}-{name}.json').write_text(json.dumps(value))
                return value

            def failed_g1(directory, current, saved_plan, name, settings):
                target = directory/'rounds'/current['id']/'g1'/name/'g1.json'
                target.parent.mkdir(parents=True)
                target.write_text(json.dumps({'candidate': {'data': {'ok': False}}}))
                return {'sha256': rounds.digest(target), 'passed': False}

            with patch.object(rounds.profile, 'load', return_value=cfg), \
                 patch.object(rounds, 'fingerprint', return_value='fixed'), \
                 patch.object(rounds, 'reference', return_value=ref), \
                 patch.object(runner, 'run_worker', side_effect=fake_worker), \
                 patch.object(runner, 'independent_g1', side_effect=failed_g1), \
                 patch.object(rounds.versions, 'render'), patch.object(rounds, 'checkpoint'):
                rounds.plan(folder, source, why)
                rounds.review(folder, True)
                rounds.prereg(folder)
                self.assertIsNone(runner.run(folder)['selected'])
                rounds.verify(folder)
                self.write_context_report(folder, plan)
                self.assertEqual(rounds.record(folder), 'branch')
            self.assertEqual(calls, ['selection'])
            self.assertFalse(rounds.state(folder)['rounds']['R001']['holdout_used'])

    def test_synthetic_round_runs_once_and_records_frozen_line(self):
        cfg = deepcopy(self.cfg)
        cfg.update(selection_years=['2024', '2025'], hard_lines={'behaviour_tolerance': .2, 'annual_return_min': 0},
                   accept={'trading': {'min_extra_legs': 3}},
                   checkpoint={'default_rounds': 3, 'no_progress_rounds': 2, 'review_failures': 2})
        self.state['components']['conversion'] = {'version': 'C'}
        version = {'version': 'v2', 'components': {'regime': 'B4', 'selection': 'S', 'trading': 'T', 'conversion': 'C'}}
        self.state['versions'] = [version]
        plan = dict(self.plan, worker='studies/trader_replication/rflow/worker.py',
                    selection_rule='max_score_then_first')
        base = {'return': 2., 'peak_held': 1, 'segments': 4, 'win': .2, 'payoff': 5.,
                'trades': 60, 'closed': 60, 'short_share': 0., 'max_gross': 1.,
                'segment_ids': ['a', 'b', 'c', 'd'], 'peak_pending': 0,
                'effective_coverage': .25, 'payoff_invested': 5.}
        ref = {'annual': {year: dict(base) for year in ('2024', '2025')}}
        candidate = {'annual': {year: dict(base, peak_held=3, effective_coverage=.75) for year in ('2024', '2025')}}
        ref['annual']['2025']['peak_pending'] = candidate['annual']['2025']['peak_pending'] = 3
        cuts = [{'cut': d, 'ok': True} for d in ('2024-09-30', '2025-09-30')]
        g1 = {'data': {'ok': True}, 'fills': {'ok': True, 'executions': 1, 'n_bad': 0},
              'win_rate': {'ok': True, 'status': 'checked', 'win': .2, 'trades': 30},
              'lookahead': {'ok': True, 'upstream': {'ok': True, 'cuts': cuts},
                            'downstream': {'ok': True, 'cuts': cuts}}}
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            events.append(folder, [{'type': 'adopted', 'data': dict(self.state, lifecycle='READY')},
                {'type': 'round_opened', 'data': {'id': 'R001', 'line': 'trading', 'scope': 'common',
                 'kind': 'strategy', 'fingerprint': 'fixed', 'review_limit': 2}}])
            source, why = folder/'draft.json', folder/'WHY_CN.md'
            source.write_text(json.dumps(plan))
            why.write_text('理由', encoding='utf-8')

            def fake_worker(directory, current, saved_plan, settings, name, phase):
                calls.append((name, phase))
                full = deepcopy(candidate['annual'])
                full['2025'].update(segments=7, peak_held=4)
                version_entry = {'version': 'v3', 'components': {'regime': 'B4', 'selection': 'S',
                                 'trading': 'T2', 'conversion': 'C'}, 'scorecard': {
                    leverage: {**deepcopy(full), '2026': dict(base, **{'return': .1})}
                    for leverage in ('L1', 'L2', 'L2.8')}}
                value = ({'record': candidate, 'reference': ref, 'g1': {'data': {'ok': True}},
                          'components': {'trading': {'version': 'T2', 'status': 'frozen_component'},
                                         'merge': {'version': 'T2', 'status': 'frozen_component'}}}
                         if phase == 'selection' else {'return': .1, 'version_entry': version_entry})
                work = directory/'rounds'/current['id']/'work'
                work.mkdir(parents=True, exist_ok=True)
                (work/f'{phase}-{name}.json').write_text(json.dumps(value))
                return deepcopy(value)

            def fake_independent_g1(directory, current, saved_plan, name, settings):
                target = directory/'rounds'/current['id']/'g1'/name/'g1.json'
                target.parent.mkdir(parents=True)
                target.write_text(json.dumps({'candidate': g1}))
                return {'sha256': rounds.digest(target), 'passed': True}

            with patch.object(rounds.profile, 'load', return_value=cfg), \
                 patch.object(rounds, 'fingerprint', return_value='fixed'), \
                 patch.object(rounds, 'reference', return_value=ref), \
                 patch.object(runner, 'run_worker', side_effect=fake_worker), \
                 patch.object(runner, 'independent_g1', side_effect=fake_independent_g1), \
                 patch.object(rounds.versions, 'render'):
                rounds.plan(folder, source, why)
                rounds.review(folder, True)
                rounds.prereg(folder)
                self.assertEqual(runner.run(folder)['selected'], 'T1')
                evidence = folder/'rounds/R001/g1/T1/g1.json'
                original = evidence.read_text()
                evidence.write_text('{}')
                with self.assertRaisesRegex(ValueError, 'G1 evidence changed'):
                    rounds.verify(folder)
                evidence.write_text(original)
                rounds.verify(folder)
                self.write_context_report(folder, plan)
                self.assertEqual(rounds.record(folder), 'accepted')
            final = rounds.state(folder)
            self.assertEqual(calls, [('T1', 'selection'), ('T1', 'holdout')])
            self.assertIsNone(final['active_round'])
            self.assertTrue(final['rounds']['R001']['holdout_used'])
            self.assertEqual(final['current_version'], 'v3')
            saved_version = final['versions'][-1]
            self.assertEqual(saved_version['selection_annual']['2025']['segments'], 4)
            self.assertEqual(saved_version['scorecard']['L2.8']['2025']['segments'], 7)
            self.assertEqual(rounds.versions.selection_account(saved_version, cfg, folder)['annual'],
                             candidate['annual'])
            self.assertFalse(machine.pending_merge(final))
if __name__ == '__main__':
    unittest.main()
