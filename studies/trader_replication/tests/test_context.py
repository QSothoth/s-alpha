import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from studies.trader_replication.rflow import context, profile, rounds, runner


class ContextTests(unittest.TestCase):
    def factors(self):
        return {name: {'decision': '证据不足', 'basis': '公开资料缺失'} for name in context.factor_ids()}

    def test_profile_and_checklist_are_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            with self.assertRaisesRegex(ValueError, 'profile is missing'):
                context.validate_profile(directory, {})
            report = directory/'STAGE_PROFILE_CN.md'
            report.write_text('画像', encoding='utf-8')
            section = {'quotes': [{'text': '原话', 'source': '出处'}], 'distribution': {'n': 2},
                       'mapping': {'object': 'price', 'basis': '原话'}, 'factors': self.factors(), 'report': report.name,
                       'sha256': hashlib.sha256(report.read_bytes()).hexdigest()}
            self.assertEqual(context.validate_profile(directory, {'stage': section}), report)
            section['quotes'] = [{'text': '原话'}]
            with self.assertRaisesRegex(ValueError, 'sourced quotes'):
                context.validate_profile(directory, {'stage': section})
            section['quotes'] = {'status': '证据不足', 'basis': '未找到相关原话'}
            context.validate_profile(directory, {'stage': section})
            report.write_text('改变', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'changed'):
                context.validate_profile(directory, {'stage': section})
            checklist = directory/'factors.md'
            checklist.write_text('| F0 | test |\n| F9 | new |\n', encoding='utf-8')
            with patch.object(context, 'CHECKLIST', checklist):
                with self.assertRaisesRegex(ValueError, 'F9'):
                    context.validate_factors({'F0': {'decision': '不使用', 'basis': '无证据'}})

    def test_profile_tracks_current_components_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            report, summary = directory/'report.md', directory/'summary.json'
            report.write_text('画像', encoding='utf-8')
            summary.write_text('{}', encoding='utf-8')
            current = {'current_version': 'v4', 'components': {'trading': {'version': 'R003_S1'}}}
            section = {'quotes': [{'text': '原话', 'source': '出处'}],
                       'distribution': {'summary': summary.name, 'sha256': hashlib.sha256(summary.read_bytes()).hexdigest()},
                       'mapping': {'object': 'stock', 'basis': '原话'}, 'factors': self.factors(),
                       'reference': context.reference(current), 'report': report.name,
                       'sha256': hashlib.sha256(report.read_bytes()).hexdigest()}
            context.validate_profile(directory, {'stage': section}, current)
            section['identity'] = {'data': 'one', 'code': 'one'}
            with patch.object(profile, 'adapter', return_value=SimpleNamespace(
                    context_identity=lambda *_: {'data': 'one', 'code': 'one'})):
                context.validate_profile(directory, {'stage': section}, current)
            with patch.object(profile, 'adapter', return_value=SimpleNamespace(
                    context_identity=lambda *_: {'data': 'changed', 'code': 'one'})):
                with self.assertRaisesRegex(ValueError, 'data or code changed'):
                    context.validate_profile(directory, {'stage': section}, current)
            section.pop('identity')
            changed = {'current_version': 'v4', 'components': {'trading': {'version': 'R006_T1'}}}
            with self.assertRaisesRegex(ValueError, 'current version and components'):
                context.validate_profile(directory, {'stage': section}, changed)
            summary.write_text('{"changed": true}', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'summary changed'):
                context.validate_profile(directory, {'stage': section}, current)

    def test_open_and_review_reject_missing_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            with patch.object(rounds.profile, 'load', return_value={}), \
                 patch.object(rounds, 'state', return_value={'rounds': {}}), \
                 patch.object(rounds.overview, 'require_current'), \
                 patch.object(rounds.events, 'append') as append:
                with self.assertRaisesRegex(ValueError, 'profile is missing'):
                    rounds.open_round(folder, 'joint')
                append.assert_not_called()
            why = folder/'rounds/R001/WHY_CN.md'
            why.parent.mkdir(parents=True)
            why.write_text('理由', encoding='utf-8')
            current = {'id': 'R001', 'plan_path': 'rounds/R001/plan.json'}
            with patch.object(rounds, 'active', return_value=({}, current)), \
                 patch.object(rounds.profile, 'load', return_value={}), \
                 patch.object(rounds, 'guard'), patch.object(rounds, 'plan_bytes', return_value=b'{}'), \
                 patch.object(rounds.events, 'append') as append:
                with self.assertRaisesRegex(ValueError, 'context_factors'):
                    rounds.review(folder, True)
                append.assert_not_called()

    def test_round_report_requires_each_candidate_and_factor(self):
        plan = {'compare': 'v4', 'candidates': {'A': {}, 'B': {}}}
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp)/'REPORT_CN.md'
            header = '| 因素 | 当前 v4 | A | B |\n'
            rows = ''.join(f'| {name} | 1 | 2 | 缺失 |\n' for name in context.factor_ids())
            report.write_text(header+rows, encoding='utf-8')
            context.validate_report(report, plan)
            report.write_text(header.replace('当前 v4', '当前 v40')+rows, encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'factor table'):
                context.validate_report(report, plan)
            report.write_text(header+rows.replace('| F1 | 1 | 2 | 缺失 |\n', ''), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'F1'):
                context.validate_report(report, plan)
            with report.open('a', encoding='utf-8') as stream:
                stream.write('\n| 另一张表 | 当前 v4 | A | B |\n| F1 | 1 | 2 | 3 |\n')
            with self.assertRaisesRegex(ValueError, 'F1'):
                context.validate_report(report, plan)

    def test_context_guard_blocks_unapproved_market_and_research_caches(self):
        source = '''
from studies.martin_luk.stage_profile import install_market_guard, ROOT
install_market_guard()
for path in (ROOT/'data'/('trader-'+'options-v1')/'us'/'earnings.csv',
             ROOT/'studies/martin_luk/flow/selection_support/options.npy'):
    try:
        path.open('rb')
    except PermissionError:
        continue
    raise AssertionError('context guard permitted '+str(path))
'''
        subprocess.run([sys.executable, '-c', source], check=True)

    def test_context_module_has_no_specialty_imports_or_paths(self):
        from studies.martin_luk import stage_holdout, stage_profile, stage_refresh
        from studies.trader_replication import stage
        prohibited = ('trader-'+'options', 'load_'+'hourly', 'earnings'+'.csv')
        for module in (stage, stage_profile, stage_holdout, stage_refresh):
            content = Path(module.__file__).read_text(encoding='utf-8')
            for token in prohibited:
                self.assertNotIn(token, content)

    def test_interval_is_not_treated_as_an_entry_day(self):
        from studies.martin_luk.stage_profile import usable_day
        self.assertFalse(usable_day({'precision': 'window'}))
        self.assertTrue(usable_day({'precision': 'chart'}))

    def test_selection_worker_profile_excludes_evaluation_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory/'profile.json').write_text(json.dumps({'stage': {'private': 'ledger'},
                'selection_years': ['2024'], 'behaviour_card_files': {'2024': '2024.json'}}))
            (directory/'2024.json').write_text(json.dumps({'annual': {}, 'by_state': None}))
            (directory/'datasets.lock.json').write_text('{}')
            self.assertNotIn('stage', profile.load(directory, selection_only=True))
            self.assertIn('stage', profile.load(directory))

    def test_diagnostic_candidate_cannot_be_selected(self):
        candidate = {'record': {}, 'reference': {}}
        plan = {'line': 'trading', 'selection_rule': 'max_score_then_first',
                'diagnostic_candidates': ['D1']}
        with patch('studies.trader_replication.rflow.scoring.accept_by_score',
                   return_value={'status': 'eligible', 'candidate': {'score': 100}}):
            self.assertIsNone(runner.choose(plan, {'D1': candidate}, {}, require_g1=False))

    def test_evaluation_only_data_is_not_strategy_data(self):
        from copy import deepcopy
        from studies.martin_luk.rflow_adapter import data_identity
        base = {'datasets': {'items': [{'name': 'daily', 'path': 'data/daily'}], 'change_log': []}}
        extended = deepcopy(base)
        extended['datasets']['items'].append({'name': 'etf', 'path': 'data/etf', 'scope': 'evaluation_only'})
        extended['datasets']['change_log'].append({'change': 'etf', 'scope': 'evaluation_only'})
        self.assertEqual(data_identity(base), data_identity(extended))
        extended['datasets']['items'][0]['path'] = 'data/changed'
        self.assertNotEqual(data_identity(base), data_identity(extended))
        script = '''
from pathlib import Path
import sys
from studies.trader_replication.rflow import worker
root=Path(sys.argv[1]); worker.ROOT=root
cfg={'datasets':{'items':[{'path':'data/daily'}, {'path':'data/etf','scope':'evaluation_only'}]}}
worker.install_guard(cfg,root/'work','holdout',root/'flow')
(root/'data/daily/bar').read_text()
try:
    (root/'data/etf/bar').read_text()
except PermissionError:
    pass
else:
    raise AssertionError('strategy could read evaluation-only data')
'''
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('daily', 'etf'):
                (root/'data'/name).mkdir(parents=True)
                (root/'data'/name/'bar').write_text('daily')
            (root/'work').mkdir()
            (root/'flow').mkdir()
            subprocess.run([sys.executable, '-c', script, str(root)], check=True)


if __name__ == '__main__':
    unittest.main()
