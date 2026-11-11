from dataclasses import asdict
import unittest
from unittest.mock import patch

import numpy as np

from studies.martin_luk import rflow_evaluator, wf03_engine, wf05_engine, wf05_joint


class ConfigurationEvaluatorTests(unittest.TestCase):
    def setUp(self):
        self.base = wf03_engine.Rules(max_position=.5)
        self.base5 = wf05_engine.Rules(**asdict(self.base))
        self.cfg = {'selection_years': ['2024', '2025']}

    def test_wf05_switch_combinations_match_existing_engine_rules(self):
        candidates = [
            ({'trade': {'q2': True}, 'allocate': {'c2': True}}, {'q2': True, 'c2': True}),
            ({'trade': {'q2': True}, 'allocate': {'m3': True}}, {'q2': True, 'm3': True}),
            ({'trade': {'q2': True}, 'allocate': {'m3': True, 'p30': True}},
             {'q2': True, 'm3': True, 'p30': True}),
        ]
        for change, options in candidates:
            with self.subTest(change=change):
                actual = rflow_evaluator.configured_rules(self.base5, change)
                self.assertEqual(asdict(actual), asdict(wf05_joint.rules(self.base, **options)))

    def test_configuration_parameters_preserve_other_frozen_rules(self):
        frozen = rflow_evaluator.configured_rules(self.base5, {'trade': {'q2': True},
                                                               'allocate': {'m3': True}})
        changed = rflow_evaluator.configured_rules(frozen, {'allocate': {'max_open': 9}})
        self.assertEqual(changed.max_open, 9)
        self.assertTrue(changed.confirmed_close_stop)
        self.assertEqual(changed.rotate_rmax_r, 3.)
        self.assertEqual(changed.rotate_min_days, 3)

    def test_unknown_or_invalid_configuration_is_rejected_before_running(self):
        plan = {'line': 'joint', 'candidates': {'J1': {'trade': {'q2': True}, 'allocate': {'max_open': 9}}}}
        self.assertTrue(rflow_evaluator.validate_plan(plan, self.cfg))
        for change in ({'trade': {'q2': 'yes'}}, {'allocate': {'max_open': float('nan')}},
                       {'trade': {'unknown': 1}}, {'selection': {'new': True}}):
            plan['candidates']['J1'] = change
            with self.subTest(change=change), self.assertRaises(ValueError):
                rflow_evaluator.validate_plan(plan, self.cfg)

    def test_unfinished_segments_remain_unknown_in_full_year_score(self):
        cfg = {'selection_years': ['2025'], 'behaviour_card': {},
               'hard_lines': {'behaviour_tolerance': .2}}
        market = {'days': np.array(['2025-01-02', '2025-12-31']), 'codes': np.array(['US.X'])}
        snapshot = {'upstream_order': {}, 'states': ['up', 'up'], 'pending_legs': {'2025': {'up': 3}}}
        measured = {'per_leg': [{'year': '2025', 'coverage': {'peak_held': True, 'peak_weight': .1}}],
                    'annual': {'2025': {'account': {'return': 1., 'win': .2, 'payoff': 5., 'n': 1,
                                                    'closed': 1},
                                        'behaviour_gap': {'within': 0}}}}
        record = {'trades': [{'entry': '2025-01-02', 'side': 1}]}
        with patch.object(rflow_evaluator.funnel, 'measure', return_value=measured):
            result, _ = rflow_evaluator.measured_record(market, snapshot, {}, None, {}, record,
                                                         [{'first': 0}], cfg)
        year = result['annual']['2025']
        self.assertEqual(year['segments'], 4)
        self.assertEqual(year['peak_held_known'], 1)
        self.assertEqual(year['peak_pending'], 3)
        self.assertIsNone(year['peak_held'])
        self.assertEqual(year['short_share'], 0)


if __name__ == '__main__':
    unittest.main()
