import tempfile
import unittest
import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from studies.trader_replication.rflow import events, g1_martin, machine, versions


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
            versions.render(state, path)
            table = path.read_text(encoding='utf-8')
            self.assertIn('| v1 | 2024 | L2.8 | +10.0% | 1.00 | 1/2 |', table)
            self.assertIn('| v1 | 待核对 | 待核对 | 待核对 | 待核对 | 未验证 |', table)


if __name__ == '__main__':
    unittest.main()
