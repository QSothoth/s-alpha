import tempfile
import unittest
import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from studies.trader_replication.rflow import __main__ as cli
from studies.trader_replication.rflow import brief, events, g1_martin, machine, profile, runner, versions


class StateMachineTests(unittest.TestCase):
    def setUp(self):
        self.state = machine.transition(machine.initial(), {'type': 'adopted', 'data': {
            'lifecycle': 'READY', 'versions': [{'version': 'v1', 'components': {'selection': 'IE47'}}],
            'current_version': 'v1', 'components': {'selection': {'version': 'IE47'}}}})

    def apply(self, event_type, **data):
        self.state = machine.transition(self.state, {'type': event_type, 'data': data})

    def test_guards_and_replay(self):
        self.assertFalse(machine.pending_merge(self.state))
        with self.assertRaises(ValueError):
            self.apply('run_started', round='R001')
        self.apply('round_opened', id='R001', kind='strategy')
        with self.assertRaises(ValueError):
            self.apply('round_opened', id='R002', kind='strategy')
        self.apply('plan_registered', round='R001')
        self.apply('review_passed', round='R001')
        self.apply('preregistered', round='R001', plan_sha256='original')
        with self.assertRaises(ValueError):
            self.apply('run_started', round='R001', plan_sha256='modified')
        self.apply('run_started', round='R001', plan_sha256='original')
        self.apply('holdout_used', round='R001')
        with self.assertRaises(ValueError):
            self.apply('holdout_used', round='R001')
        self.apply('run_finished', round='R001')
        self.apply('verified', round='R001')
        self.apply('recorded', round='R001')
        self.assertIsNone(self.state['active_round'])

    def test_append_rejects_entire_invalid_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            batch = [{'type': 'adopted', 'data': {'lifecycle': 'READY'}}]
            events.append(tmp, batch)
            before = Path(tmp, 'events.jsonl').read_bytes()
            with self.assertRaises(ValueError):
                events.append(tmp, [{'type': 'round_opened', 'data': {'id': 'R1', 'kind': 'strategy'}},
                                    {'type': 'verified', 'data': {'round': 'R1'}}])
            self.assertEqual(before, Path(tmp, 'events.jsonl').read_bytes())
            self.assertEqual(machine.replay(events.read(Path(tmp, 'events.jsonl')))['lifecycle'], 'READY')
            self.assertEqual(events.rebuild(tmp)['lifecycle'], 'READY')

    def test_unchecked_g1_cannot_open_strategy(self):
        self.state['g1'] = {'v1': 'pending'}
        with self.assertRaises(ValueError):
            self.apply('round_opened', id='R001', kind='strategy')
        self.apply('g1_checked', version='v1', status='failed')
        with self.assertRaises(ValueError):
            self.apply('round_opened', id='R001', kind='strategy')
        self.apply('g1_checked', version='v1', status='passed')
        self.apply('round_opened', id='R001', kind='strategy')
        self.assertEqual(self.state['active_round'], 'R001')

    def test_approvals_cannot_be_delegated(self):
        state = machine.transition(machine.initial(), {'type': 'drafted'})
        with self.assertRaises(ValueError):
            machine.transition(state, {'type': 'approved', 'data': {'item': 'profile', 'by': 'leader'}})
        for item in ('profile', 'datasets'):
            state = machine.transition(state, {'type': 'approved', 'data': {'item': item, 'by': 'user'}})
        self.assertEqual(state['lifecycle'], 'APPROVED')
        state = machine.transition(state, {'type': 'bootstrap_completed'})
        self.assertEqual(state['lifecycle'], 'READY')

    def test_only_blocking_decisions_prevent_resume(self):
        self.state['required_decisions'] = ['fidelity thresholds', 'return gap threshold',
                                            'long/short behaviour', 'forward shadow recording',
                                            {'item': 'data scope', 'blocking': True}]
        self.apply('checkpoint')
        with self.assertRaisesRegex(ValueError, 'blocking'):
            self.apply('resumed')
        with self.assertRaisesRegex(ValueError, 'only the user'):
            self.apply('decision_recorded', item='data scope', value='no change', by='leader')
        self.apply('decision_recorded', item='data scope', value='no change', by='user')
        self.apply('resumed')
        self.assertEqual(self.state['lifecycle'], 'ITERATING')
        self.assertEqual(len(machine.pending_decisions(self.state)), 4)
        self.assertTrue(all(not row['blocking'] for row in machine.pending_decisions(self.state)))
        self.assertEqual(self.state['decisions']['data scope']['by'], 'user')

    def test_fidelity_needs_user_approval_of_current_values(self):
        cfg = {'accept': {'merge': {'fidelity_min_log_gap_gain': .1,
                                    'fidelity_max_year_gap_loss': .1}}, 'selection_years': ['2024']}
        self.state['required_decisions'] = ['fidelity thresholds']
        plan = {'line': 'joint', 'selection_rule': 'max_primary_then_first'}
        candidates = {'J': {'record': {'annual': {'2024': {'peak_held': 4}}}, 'reference': {}, 'g1': {}}}
        decision = {'status': 'accepted', 'mode': 'fidelity'}
        with patch('studies.trader_replication.pipeline.accept', return_value=decision), \
             patch.object(runner, 'g1_passed', return_value=True):
            self.assertIsNone(runner.choose(plan, candidates, cfg, machine.fidelity_approved(self.state, cfg)))
            with self.assertRaisesRegex(ValueError, 'only the user'):
                self.apply('approved', item='fidelity thresholds', by='leader', values=machine.fidelity_values(cfg))
            self.apply('approved', item='fidelity thresholds', by='user', values=machine.fidelity_values(cfg))
            self.assertEqual(runner.choose(plan, candidates, cfg, machine.fidelity_approved(self.state, cfg)), 'J')
            cfg['accept']['merge']['fidelity_min_log_gap_gain'] = .2
            self.assertIsNone(runner.choose(plan, candidates, cfg, machine.fidelity_approved(self.state, cfg)))
            self.apply('approved', item='fidelity thresholds', by='user', values=machine.fidelity_values(cfg))
            self.assertEqual(runner.choose(plan, candidates, cfg, machine.fidelity_approved(self.state, cfg)), 'J')

    def test_decision_cli_requires_user_and_persists_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            events.append(folder, [{'type': 'adopted', 'data': {
                'lifecycle': 'CHECKPOINT', 'required_decisions': [{'item': 'data scope', 'blocking': True}]}}])
            with patch.object(cli.adopt, 'trader_paths', return_value=(folder, folder)), \
                 patch('sys.argv', ['flow', 'decision', 'data scope', '--value', 'no change', '--by', 'leader']), \
                 redirect_stdout(StringIO()):
                with self.assertRaises(SystemExit):
                    cli.main()
            self.assertEqual(len(events.read(folder/'events.jsonl')), 1)
            with patch.object(cli.adopt, 'trader_paths', return_value=(folder, folder)), \
                 patch('sys.argv', ['flow', 'decision', 'data scope', '--value', 'no change', '--by', 'user']), \
                 redirect_stdout(StringIO()):
                cli.main()
            journal = events.read(folder/'events.jsonl')
            self.assertEqual(journal[-1]['data'], {'item': 'data scope', 'value': 'no change', 'by': 'user'})
            self.assertFalse(machine.pending_decisions(machine.replay(journal)))

    def test_approval_cli_records_current_thresholds(self):
        cfg = {'accept': {'merge': {'fidelity_min_log_gap_gain': .1,
                                    'fidelity_max_year_gap_loss': .1}}}
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            events.append(folder, [{'type': 'adopted', 'data': {
                'lifecycle': 'CHECKPOINT', 'required_decisions': ['fidelity thresholds']}}])
            with patch.object(cli.adopt, 'trader_paths', return_value=(folder, folder)), \
                 patch.object(cli.profile, 'load', return_value=cfg), \
                 patch('sys.argv', ['flow', 'approve', 'fidelity thresholds', '--by', 'user']), \
                 redirect_stdout(StringIO()):
                cli.main()
            journal = events.read(folder/'events.jsonl')
            self.assertEqual(journal[-1]['data']['by'], 'user')
            self.assertTrue(machine.fidelity_approved(machine.replay(journal), cfg))

    def test_upstream_cut_compares_factor_evidence_and_picks(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for cut in ('2024-09-30', '2025-09-30', '2025-12-31'):
                data = {'digest': 'fixed', 'daily': {'2024-09-30': 'factors'},
                        'picks': {'2024-09-30': ['US.A']}, 'historical_pick_mismatches': []}
                (folder/f'selection-{cut}.json').write_text(json.dumps(data))
            with redirect_stdout(StringIO()):
                g1_martin.compare_selection(folder)
            result = json.loads((folder/'selection-comparison.json').read_text())
            self.assertTrue(result['ok'])
            short = folder/'selection-2024-09-30.json'
            data = json.loads(short.read_text())
            data['daily']['2024-09-30'] = 'future-dependent'
            short.write_text(json.dumps(data))
            with redirect_stdout(StringIO()):
                g1_martin.compare_selection(folder)
            result = json.loads((folder/'selection-comparison.json').read_text())
            self.assertFalse(result['ok'])
            self.assertEqual(result['cuts'][0]['differing_days'], ['2024-09-30'])

    def test_table_keeps_unchecked_version_unverified(self):
        row = {'return': .1, 'max_gross': 1., 'peak_held': 1, 'segments': 2}
        scorecard = {p: {'2024': row} for p in ('L1', 'L2', 'L2.8')}
        state = {'versions': [{'version': 'v1', 'scorecard': scorecard}], 'g1': {'v1': 'pending'}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'versions.md'
            with patch.object(versions.profile, 'load', return_value={}):
                versions.render(state, path)
            table = path.read_text(encoding='utf-8')
            self.assertIn('| v1 | 2024 | L2.8 | +10.0% | 1.00 | 1/2 |', table)
            self.assertIn('| v1 | 待核对 | 待核对 | 待核对 | 待核对 | 未验证 |', table)

    def test_level_uses_only_sourced_behaviour_and_does_not_decide_acceptance(self):
        cfg = {'selection_years': ['2024'], 'capital': {'acceptance_profile': 'L2.8'},
               'hard_lines': {'annual_return_min': 0, 'min_entries_per_year': 52, 'max_win': .35,
                              'behaviour_tolerance': .2, 'max_log_return_gap': .3},
               'behaviour_card': {'2024': {'win': .2, 'payoff': 5., 'days': None, 'return': 2.,
                                           'sources': {'win': 'source', 'payoff': 'source', 'return': 'source'}}}}
        row = {'return': 2., 'peak_held': 2, 'segments': 4, 'trades': 60, 'win': .2, 'payoff': 5.}
        version = {'scorecard': {'L2.8': {'2024': row}}}
        self.assertEqual(versions.level(version, cfg, {'status': 'passed'}), 'L4')
        row['payoff'] = 7.
        self.assertEqual(versions.level(version, cfg, {'status': 'passed'}), 'L2')
        self.assertEqual(versions.level(version, cfg, 'pending'), 'L2（G1 未验证）')
        self.assertEqual(versions.level(version, cfg, None), 'L2（G1 未迁入）')
        row['peak_held'] = 1
        self.assertEqual(versions.level(version, cfg, {'status': 'passed'}), 'L1')

    def test_profile_split_round_trips_without_obsolete_components(self):
        source = {'hard_lines': {'max_log_return_gap': .3}, 'accept': {'merge': {'fidelity': .1}},
                  'datasets': {'approved_by_user': '2026-01-01', 'items': []},
                  'components': {'selection': 'old'},
                  'behaviour_card': {'2024': {'win': .2}, '2025': {'win': .1},
                                     'by_state': {'2024': {'up': 1}, '2025': {'weak': 2}}}}
        with tempfile.TemporaryDirectory() as tmp:
            source_path = Path(tmp)/'old.json'
            source_path.write_text(json.dumps(source))
            directory = Path(tmp)/'flow'
            profile.split(source_path, directory)
            expected = {k: v for k, v in source.items() if k != 'components'}
            self.assertEqual(profile.load(directory), expected)
            self.assertEqual(len((directory/'datasets.lock.json').read_text().splitlines()), 1)
            with self.assertRaises(ValueError):
                profile.split(source_path, directory)

    def test_ledger_filters_line_and_mechanism(self):
        state = {'history': [
            {'id': 'R1', 'line': 'trading', 'mechanism': 'close stop', 'verdict': 'branch',
             'holdout': 'private holdout result'},
            {'id': 'R2', 'line': 'joint', 'mechanism': 'close stop', 'verdict': 'branch'},
            {'id': 'R3', 'line': 'trading', 'mechanism': 'retry', 'verdict': 'branch'},
        ]}
        result = brief.ledger(state, line='trading', mechanism='CLOSE')
        self.assertIn('R1', result)
        self.assertNotIn('R2', result)
        self.assertNotIn('R3', result)
        self.assertNotIn('private holdout result', result)

    def test_brief_omits_holdout_funnel(self):
        with tempfile.TemporaryDirectory() as tmp:
            old, directory = Path(tmp)/'old', Path(tmp)/'flow'
            directory.mkdir()
            profile.write(directory/'profile.json', {'selection_years': ['2024'],
                           'capital': {'acceptance_profile': 'L2.8'}})
            folder = old/'frozen/merge/frozen'
            folder.mkdir(parents=True)
            profile.write(folder/'funnel.json', {
                'per_leg': [{'year': '2024', 'code': 'US.A', 'key': 'US.A:2024-01-01:2024-02-01', 'layer': 'L0'},
                            {'year': '2026', 'code': 'US.HOLDOUT', 'key': 'US.HOLDOUT:2026-01-01:2026-02-01', 'layer': 'L1'}],
                'annual': {'2024': {'n': 1, 'peak_held': 0, 'behaviour_gap': {'items': {}}}}})
            state = {'current_version': 'v2', 'components': {'merge': {'version': 'frozen'}},
                     'versions': [{'version': 'v2', 'scorecard': {'L2.8': {'2024': {'return': .1}}}}],
                     'history': []}
            with patch.object(brief, 'state_for', return_value=(old, directory, state)):
                result = brief.render('martin_luk')
            self.assertIn('US.A', result)
            self.assertNotIn('US.HOLDOUT', result)

    def test_design_sources_include_trader_quotes(self):
        paths = brief.design_sources()
        self.assertTrue(all(path.is_file() for path in paths))
        self.assertTrue(any(path.as_posix().endswith('/martin_luk/notes/RULES_CN.md') for path in paths))


if __name__ == '__main__':
    unittest.main()
