import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from studies.trader_replication.rflow import adopt, events, overview, rounds
from studies.trader_replication.rflow import __main__ as cli


class OverviewTests(unittest.TestCase):
    def setUp(self):
        self.current = {'current_version': 'v4', 'components': {'trading': {'version': 'T1'}},
                        'history': [], 'decisions': {}, 'approvals': {}}
        self.plan = {'candidates': {'C1': {'trade': {'entry': 'close', 'stop': 'low'}}},
                     'overview_targets': {'C1': {'issue': 'A-gap-2025', 'metric': 'A:峰前持有',
                                                 'expected': '10/19 改为 12/19'}},
                     'rule_sources': {'C1': {'trade.entry': {'quote_line': 1},
                                             'trade.stop': {'common_practice': '按近期低点设保护止损'}}}}

    def test_missing_evidence_does_not_omit_any_section(self):
        text = overview.render(self.current)
        for key in overview.NAMES:
            part = text.split(f'## {key} ', 1)[1].split('\n## ', 1)[0]
            self.assertIn('未量', part)

    def test_selection_cli_refuses_commands_before_resolving_trader(self):
        with patch.dict(os.environ, {'RFLOW_SELECTION_ONLY': '1'}), \
             patch.object(adopt, 'trader_paths', side_effect=AssertionError('unexpected trader lookup')), \
             patch('sys.stderr') as stderr:
            for command in ('overview', 'status', 'next'):
                with self.subTest(command=command), patch.object(sys, 'argv', ['rflow', command]), \
                     self.assertRaises(SystemExit) as error:
                    cli.main()
                self.assertEqual(error.exception.code, 1)
                self.assertIn(f'选择期禁用 {command}', stderr.write.call_args.args[0])

    def test_registered_traders_use_their_own_flow_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            flow = root/'studies/another_trader/flow'
            flow.mkdir(parents=True)
            (flow/'profile.json').write_text('{}')
            with patch.object(adopt, 'ROOT', root):
                self.assertEqual(adopt.trader_paths('another_trader')[1], flow)
                with self.assertRaisesRegex(ValueError, 'invalid trader'):
                    adopt.trader_paths('../outside')
                with self.assertRaisesRegex(ValueError, 'no registered'):
                    adopt.trader_paths('unknown')

    def test_staleness_tracks_history_version_and_diagnosis_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder/'diagnosis.json').write_text('old')
            evidence = {'diagnosis_version': 'v4', 'diagnosis_evidence': {
                'path': 'diagnosis.json', 'sha256': hashlib.sha256(b'old').hexdigest()},
                'issues': [{'id': 'A-gap-2025', 'text': '覆盖差距', 'impact': 2}]}
            (folder/'OVERVIEW_CN.md').write_text(overview.render(self.current, evidence))
            self.assertTrue(overview.inspect(folder, self.current)[0])
            changed = dict(self.current, history=[{'id': 'R002', 'verdict': 'branch'}])
            self.assertFalse(overview.inspect(folder, changed)[0])
            self.assertFalse(overview.inspect(folder, dict(self.current, current_version='v5'))[0])
            page = folder/'OVERVIEW_CN.md'
            original = page.read_text()
            page.write_text(original.replace('覆盖差距', '不同的覆盖差距'))
            self.assertFalse(overview.inspect(folder, self.current)[0])
            page.write_text(original)
            (folder/'diagnosis.json').write_text('new')
            self.assertFalse(overview.inspect(folder, self.current)[0])

    def test_open_rejects_missing_or_stale_overview_before_creating_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            with patch.object(rounds.profile, 'load', return_value={}), \
                 patch.object(rounds, 'state', return_value=self.current):
                with self.assertRaisesRegex(ValueError, '全景页未生成'):
                    rounds.open_round(folder, 'trading')
            self.assertFalse((folder/'rounds').exists())
            self.assertFalse((folder/'events.jsonl').exists())

    def test_every_candidate_requires_existing_selection_issue_and_numeric_target(self):
        overview.validate_plan(self.plan, {'A-gap-2025'})
        plan = json.loads(json.dumps(self.plan))
        plan['overview_targets']['C1']['issue'] = 'A-unknown'
        with self.assertRaisesRegex(ValueError, 'issue does not exist'):
            overview.validate_plan(plan, {'A-gap-2025'})
        plan['overview_targets']['C1']['issue'] = 'A-holdout-2026'
        with self.assertRaisesRegex(ValueError, 'holdout'):
            overview.validate_plan(plan, {'A-holdout-2026'})
        plan['overview_targets']['C1'].update(issue='A-gap-2025', metric='A:2026 覆盖')
        with self.assertRaisesRegex(ValueError, 'holdout'):
            overview.validate_plan(plan, {'A-gap-2025': '选择年覆盖'}, holdout_year='2026')
        plan['overview_targets']['C1'].update(issue='A-gap-2025', metric='A:峰前持有', expected='提高')
        with self.assertRaisesRegex(ValueError, 'numeric'):
            overview.validate_plan(plan, {'A-gap-2025'})
        plan['overview_targets'] = {}
        with self.assertRaisesRegex(ValueError, 'every candidate'):
            overview.validate_plan(plan, {'A-gap-2025'})

    def test_sources_are_required_for_each_nondiagnostic_component(self):
        with tempfile.TemporaryDirectory() as tmp:
            rules = Path(tmp)/'RULES_CN.md'
            rules.write_text('| 入场 | 突破前高入场 | 某访谈 |\n')
            overview.validate_sources(self.plan, rules)
            plan = json.loads(json.dumps(self.plan))
            del plan['rule_sources']['C1']['trade.stop']
            with self.assertRaisesRegex(ValueError, 'trade.stop 无出处'):
                overview.validate_sources(plan, rules)
            plan['rule_sources']['C1']['trade.stop'] = {'common_practice': '超限后按比例再平衡到三成'}
            with self.assertRaisesRegex(ValueError, '无出处'):
                overview.validate_sources(plan, rules)
            plan['rule_sources']['C1']['trade.stop'] = {'common_practice': '市值超过30%就卖回30%'}
            with self.assertRaisesRegex(ValueError, '无出处'):
                overview.validate_sources(plan, rules)
            plan['diagnostic_candidates'] = ['C1']
            overview.validate_sources(plan, rules)

    def test_round_commands_enforce_links_then_sources(self):
        from studies.trader_replication import datasets, profile as profile_check

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)/'trader'
            folder = home/'flow'
            folder.mkdir(parents=True)
            (home/'notes').mkdir()
            (home/'notes/RULES_CN.md').write_text('| 入场 | 突破前高入场 | 某访谈 |\n')
            current = dict(self.current, lifecycle='READY', versions=[], rounds={}, active_round=None,
                           g1={'v4': {'status': 'passed'}}, run_history=[])
            events.append(folder, [{'type': 'adopted', 'data': current}])
            current = rounds.state(folder)
            (folder/'diagnosis.json').write_text('source')
            evidence = {'diagnosis_version': 'v4', 'diagnosis_evidence': {
                'path': 'diagnosis.json', 'sha256': hashlib.sha256(b'source').hexdigest()},
                'issues': [{'id': 'A-gap-2025', 'text': '覆盖差距', 'impact': 2}]}
            (folder/'OVERVIEW_CN.md').write_text(overview.render(current, evidence))
            plan = dict(self.plan, line='trading', scope='common', kind='strategy', worker='test')
            plan.update(current_max_loss_layer='点名', layer_targets={'C1': {'layer': '点名'}})
            plan['rule_sources'] = {}
            source, why = folder/'draft.json', folder/'why.md'
            source.write_text(json.dumps(plan))
            why.write_text('选择期问题与预期变化')
            cfg = {'checkpoint': {'review_failures': 2}}
            with patch.object(rounds.profile, 'load', return_value=cfg), \
                 patch.object(rounds.context, 'validate_profile'), \
                 patch.object(rounds, 'fingerprint', return_value='fixed'), \
                 patch.object(rounds, 'current_layers', return_value={'largest_loss_layer': '点名'}), \
                 patch.object(profile_check, 'inspect', return_value=({}, [])), \
                 patch.object(datasets, 'check', return_value={'can_start_round': True}), \
                 patch.object(rounds.planlint, 'validate', return_value={'ok': True}):
                rounds.open_round(folder, 'trading')
                bad = json.loads(source.read_text())
                bad['overview_targets']['C1']['issue'] = 'missing'
                source.write_text(json.dumps(bad))
                with self.assertRaisesRegex(ValueError, 'issue does not exist'):
                    rounds.plan(folder, source, why)
                source.write_text(json.dumps(plan))
                rounds.plan(folder, source, why)
                with self.assertRaisesRegex(ValueError, '无出处'):
                    rounds.review(folder, True)
                self.assertEqual(rounds.active(folder)[1]['step'], 'PLANNED')

    def test_new_diagnosis_requires_frozen_source_and_current_components(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source = folder/'evidence.json'
            source.write_text('evidence')
            row = {'description': '先知情景，不是可交易保证', 'score': 70,
                   'coverage': {'2024': {'held': 4, 'segments': 9},
                                '2025': {'held': 10, 'segments': 19}}}
            payload = {'version': 'v4', 'components': {'trading': 'T1'}, 'cutoff': '2025-12-31',
                       'source': {'path': 'evidence.json', 'sha256': hashlib.sha256(b'evidence').hexdigest()},
                       'layers': {key: row for key in ('sorting', 'capacity', 'timing', 'selection')}}
            (folder/'overview-diagnosis.json').write_text(json.dumps(payload))
            result = {'issues': [], 'sections': {}}
            overview.apply_diagnosis(folder, self.current, {'selection_years': ['2024', '2025']}, result)
            self.assertEqual(result['diagnosis_version'], 'v4')
            payload['components']['trading'] = 'T2'
            (folder/'overview-diagnosis.json').write_text(json.dumps(payload))
            overview.apply_diagnosis(folder, self.current, {'selection_years': ['2024', '2025']}, result)
            self.assertIsNone(result['diagnosis_version'])
            self.assertIn('已过期', '\n'.join(result['sections']['E']))
            source.write_text('changed')
            overview.apply_diagnosis(folder, self.current, {'selection_years': ['2024', '2025']}, result)
            self.assertIn('未量', '\n'.join(result['sections']['E']))

    def test_v4_diagnosis_requires_v4_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source = folder/'evidence.json'
            source.write_text('evidence')
            row = {'description': '选择期情景', 'score': 50,
                   'coverage': {'2024': {'held': 2, 'segments': 9},
                                '2025': {'held': 3, 'segments': 19}}}
            data = {'version': 'v4', 'components': {'trading': 'T1'}, 'cutoff': '2025-12-31',
                    'source': {'path': 'evidence.json', 'sha256': hashlib.sha256(b'evidence').hexdigest()},
                    'layers': {key: row for key in ('sorting', 'capacity', 'timing', 'selection')}}
            path = folder/'overview-diagnosis.json'
            cfg = {'selection_years': ['2024', '2025'], 'user': {'matching': {'coverage_min_weight': .1}}}
            path.write_text(json.dumps(data))
            evidence = {'issues': [], 'sections': {}}
            overview.apply_diagnosis(folder, self.current, cfg, evidence)
            self.assertIsNone(evidence['diagnosis_version'])
            data['standard'] = 'v4'
            for part in row['coverage'].values():
                part.update(effective_coverage=.25, capture_full_count=1)
            path.write_text(json.dumps(data))
            evidence = {'issues': [], 'sections': {}}
            overview.apply_diagnosis(folder, self.current, cfg, evidence)
            self.assertEqual(evidence['diagnosis_version'], 'v4')
            self.assertIn('25.0%', '\n'.join(evidence['sections']['E']))

    def test_profile_payoff_uses_invested_returns(self):
        from studies.martin_luk import rflow_overview

        cfg = {'selection_years': ['2024'], 'capital': {'acceptance_profile': 'L2.8'},
               'behaviour_card': {'2024': {'payoff': 5.}}}
        version = {'scorecard': {'L2.8': {'2024': {'payoff': 99., 'trades': 2, 'win': .5}}}}
        trades = [{'entry': '2024-01-02', 'why': 'stop', 'pnl': pnl, 'ret_invested': ret,
                   'r': 1., 'days': 1, 'executions': []} for pnl, ret in ((1., .2), (-1., -.05))]
        account = {'curve': {'days': ['2024-01-02'], 'equity': [1.]}, 'trades': trades}
        lines = rflow_overview.profile_section(cfg, version, account, None, [])
        self.assertIn('| 2024 | 盈亏比 / 投入 | 5.00 | 4.00 |', '\n'.join(lines))

    def test_checkpoint_requires_a_real_answer_for_each_section(self):
        answers = '\n'.join(f'{key}：证据已核对，下一方向已说明。' for key in overview.NAMES)
        overview.validate_checkpoint(answers)
        with self.assertRaisesRegex(ValueError, 'D 尚未作答'):
            overview.validate_checkpoint(answers.replace('D：证据已核对，下一方向已说明。', 'D：待填写'))
        with self.assertRaisesRegex(ValueError, 'A 尚未作答'):
            overview.validate_checkpoint(answers.replace('A：证据已核对，下一方向已说明。', 'A：'))

    def test_rechecking_a_checkpoint_preserves_existing_answers(self):
        from studies.trader_replication import pipeline

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            events.append(folder, [{'type': 'adopted', 'data': dict(self.current, lifecycle='CHECKPOINT',
                rounds={}, active_round=None, versions=[], run_history=[], required_decisions=[])}])
            target = folder/'CHECKPOINT_CN.md'
            answers = '\n'.join(f'{key}：原有判断。' for key in overview.NAMES)
            target.write_text(answers)
            with patch.object(rounds.profile, 'load', return_value={}), \
                 patch.object(pipeline, 'checkpoint', return_value={'stop': False, 'reasons': []}):
                rounds.checkpoint(folder, manual=True)
                self.assertEqual(target.read_text(), answers)
                target.write_text('旧检查点记录。\n')
                rounds.checkpoint(folder, manual=True)
            self.assertTrue(target.read_text().startswith('旧检查点记录。\n'))
            self.assertIn('A：待填写', target.read_text())

    def test_saved_executions_split_new_and_carried_daily_pnl(self):
        import numpy as np
        from studies.martin_luk import rflow_overview

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            panel = folder/'rounds/R004/inputs/selection-panel'
            panel.mkdir(parents=True)
            np.save(panel/'days.npy', np.array(['2024-01-02', '2024-01-03', '2024-01-04']))
            np.save(panel/'codes.npy', np.array(['US.X']))
            np.save(panel/'close.npy', np.array([[10.], [12.], [9.]]))
            trades = [{'code': 'US.X', 'side': 1, 'entry': '2024-01-02', 'exit': '2024-01-04',
                       'executions': [{'time': '2024-01-02', 'action': 'entry', 'price': 10., 'shares': .05},
                                      {'time': '2024-01-04', 'action': 'stop', 'price': 9., 'shares': .05}]}]
            account = {'curve': {'days': ['2024-01-02', '2024-01-03', '2024-01-04'],
                                 'equity': [.99975, 1.09975, .949525]}, 'trades': trades}
            path = folder/'rounds/R004_DIAGNOSE/work/original-account.json'
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({'candidate': account}))
            digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
            rules = folder/'frozen/merge/T1.json'
            rules.parent.mkdir(parents=True)
            rules.write_text(json.dumps({'rules': {'buy_cost': .0005, 'sell_cost': .0005}}))
            evidence = {'source_sha256': {'studies/martin_luk/flow/rounds/R004_DIAGNOSE/work/original-account.json': digest(path)}}
            pins = {f'selection-panel/{name}.npy': digest(panel/f'{name}.npy') for name in ('days', 'codes', 'close')}
            current = {'rounds': {'R004': {'input_sha256': pins}},
                       'components': {'merge': {'cache': {'path': 'frozen/merge/T1.json', 'sha256': digest(rules)}}}}
            rows = rflow_overview.account_detail(folder, evidence, current)['daily']
            self.assertAlmostEqual(rows[0]['new'], -.00025)
            self.assertAlmostEqual(rows[1]['carried'], .1/.99975)
            self.assertAlmostEqual(rows[2]['loss_fraction'], -.150225/1.09975)
            self.assertEqual(rows[2]['loss_code'], 'US.X')
            self.assertAlmostEqual(rows[2]['loss_prior_pnl'], .09975)
            self.assertAlmostEqual(rows[2]['residual'], 0.)
            (panel/'close.npy').write_bytes(b'changed')
            self.assertIsNone(rflow_overview.account_detail(folder, evidence, current))

    def test_account_summary_rejects_stale_version_components_and_cache(self):
        from studies.martin_luk.rflow_overview import summary_matches

        summary = {'version': 'v5', 'components': {'merge': 'M2'},
                   'cutoff': '2025-12-31', 'merge_sha256': 'abc'}
        args = ('v5', {'merge': 'M2'}, ['2024', '2025'], True, 'abc')
        self.assertTrue(summary_matches(summary, *args))
        for changed in [('v6', *args[1:]), (args[0], {'merge': 'M3'}, *args[2:]),
                        (*args[:3], False, args[4]), (*args[:4], 'changed')]:
            self.assertFalse(summary_matches(summary, *changed))

    def test_start_day_pool_uses_the_previous_night(self):
        from studies.martin_luk import rflow_overview

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            path = folder/'rounds/R004_DIAGNOSE/work/upstream-funnel.json'
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({'daily_sha_matches_r003': True, 'daily': {
                '2024-01-04': {'filtered': []}, '2024-01-05': {'filtered': ['US.X']}}}))
            key = 'US.X:2024-01-05:2024-01-10'
            evidence = {'segments': [{'key': key}], 'source_sha256': {
                'studies/martin_luk/flow/rounds/R004_DIAGNOSE/work/upstream-funnel.json':
                    hashlib.sha256(path.read_bytes()).hexdigest()}}
            self.assertIs(rflow_overview.start_pool(folder, evidence)[key], False)


if __name__ == '__main__':
    unittest.main()
