from pathlib import Path
import os
import tempfile
import unittest
from copy import deepcopy

from studies.martin_luk import rflow_rehearsal
from studies.trader_replication.rflow import events, machine, planlint


class RehearsalTests(unittest.TestCase):
    @unittest.skipIf(os.environ.get('RFLOW_SELECTION_ONLY'), 'rebuild reads full-period source accounts')
    def test_promotion_evidence_reproduces_from_pinned_accounts(self):
        from studies.martin_luk import rflow_selection_evidence
        from studies.trader_replication.rflow import profile

        if not (rflow_selection_evidence.ROOT / 'studies/martin_luk/reports/p4_work/a1/master/trades.json').is_file():
            self.skipTest('local gitignored p4_work artifacts absent in clean checkout')
        self.assertEqual(rflow_selection_evidence.build(), profile.read(
            rflow_selection_evidence.FLOW/'selection_evidence.json'))

    def test_copy_rewinds_v1_without_mutating_the_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, destination = Path(tmp)/'real', Path(tmp)/'copy'
            components = {'regime': {'version': 'B4', 'status': 'frozen'},
                          'selection': {'version': 'IE47'}, 'trading': {'version': 'WF05_J3'},
                          'conversion': {'version': 'WF05_J3'}, 'merge': {'version': 'WF05_J3'}}
            v1 = {'version': 'v1', 'components': {'regime': 'B4', 'selection': 'IE47',
                                                   'trading': 'C062', 'conversion': 'C062'}}
            v2 = {'version': 'v2', 'components': {'regime': 'B4', 'selection': 'IE47',
                                                   'trading': 'WF05_J3', 'conversion': 'WF05_J3'}}
            events.append(source, [{'type': 'adopted', 'data': {'lifecycle': 'ITERATING',
                'components': components, 'versions': [v1, v2], 'current_version': 'v2',
                'g1': {'v1': 'pending', 'v2': 'pending'}, 'required_decisions': ['fidelity thresholds']}},
                {'type': 'g1_checked', 'data': {'version': 'v1', 'status': 'passed'}},
                {'type': 'g1_checked', 'data': {'version': 'v2', 'status': 'passed'}}])
            before = (source/'events.jsonl').read_bytes()
            state = rflow_rehearsal.make_copy(source, destination)
            self.assertEqual((source/'events.jsonl').read_bytes(), before)
            self.assertEqual(state['current_version'], 'v1')
            self.assertEqual(state['components']['trading']['version'], 'C062')
            self.assertEqual(state['components']['merge']['version'], 'C062')
            self.assertNotIn('v2', [row['version'] for row in state['versions']])
            self.assertNotIn('v2', state['g1'])
            self.assertEqual(state['g1']['v1']['status'], 'passed')
            self.assertFalse(machine.pending_merge(state))

    def test_rehearsal_candidates_generate_the_expected_controls(self):
        plan = rflow_rehearsal.rehearsal_plan()
        controls = planlint.ablations(plan)
        self.assertFalse(plan['needs_code'])
        self.assertEqual(set(plan['candidates']), {'J1', 'J2', 'J3'})
        self.assertEqual(len(controls), 7)
        self.assertEqual(controls['J3__ablation_3']['candidate'], plan['candidates']['J2'])

    def test_scorecard_mismatch_stops_rehearsal(self):
        saved = {level: {year: {'return': .1} for year in ('2024', '2025', '2026')}
                 for level in ('L1', 'L2', 'L2.8')}
        actual = deepcopy(saved)
        rflow_rehearsal.compare_scorecards(actual, saved)
        actual['L2.8']['2025']['return'] = .2
        with self.assertRaisesRegex(rflow_rehearsal.HistoricalMismatch, 'L2.8 2025'):
            rflow_rehearsal.compare_scorecards(actual, saved)


if __name__ == '__main__':
    unittest.main()
