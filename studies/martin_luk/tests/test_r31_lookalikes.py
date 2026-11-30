"""Frozen preference scores, hard gates and causal same-close lists."""
import unittest

import numpy as np

from studies.martin_luk import rflow_lookalikes as K, rflow_evaluator as E


class LookalikeTests(unittest.TestCase):
    def selection_inputs(self):
        cube = np.zeros((3, 6, len(K.L.FIELDS)))
        cube[:, :, K.L.FI['basic']] = 1
        cube[0, 5, K.L.FI['drawdown20_adr']] = 1
        cube[1, 4, K.L.FI['close_pos']] = 1
        preferences = {y: {key: dict(name=name, offset=offset, edges=[.5], ratio=[.5, 2.])
            for key, name, offset in (('depth', 'drawdown20_adr', -1), ('close', 'close_pos', 0))}
            for y in ('2024', '2025')}
        fitted = {'crossfit': {'2024': {'10': dict(dimensions=[])}}}
        days = ['2023-12-29', '2024-01-02', '2024-01-03']
        codes = ['US.' + c for c in 'ABCDEF']
        return cube, days, codes, fitted, preferences

    def test_new_preference_scores_and_gate_use_frozen_curves(self):
        cube, days, codes, fitted, prefs = self.selection_inputs()
        def select(mode):
            return K.select(cube, days, codes, fitted, mode, preferences=prefs)['1']
        self.assertEqual(select('D1'), ['US.F', 'US.A', 'US.B', 'US.C', 'US.D'])
        self.assertEqual(select('D2'), ['US.F'])
        self.assertEqual(select('C1')[0], 'US.E')
        self.assertEqual(select('DC')[:2], ['US.E', 'US.F'])
        original = {m: select(m) for m in K.MODES}
        cube[2:] = np.nan
        self.assertEqual({m: select(m) for m in K.MODES}, original)
        cube[0, 5, K.L.FI['drawdown20_adr']] = np.nan
        self.assertEqual(select('D2'), [])

    def test_existing_likelihood_lists_are_unchanged(self):
        cube, days, codes, fitted, prefs = self.selection_inputs()
        for mode in ('L1', 'L3', 'L4'):
            self.assertEqual(K.select(cube, days, codes, fitted, mode),
                             K.L.select(cube, days, codes, fitted, mode))

    def test_evaluator_rejects_missing_fold_or_invalid_curve_before_replay(self):
        from copy import deepcopy
        *_, prefs = self.selection_inputs()
        plan = dict(line='joint', selection_only=True, preference_likelihood={},
                    lookalike_preferences=prefs, candidates={'D1': {'selection': {'likelihood': 'D1'}}})
        cfg = dict(selection_years=['2024', '2025'])
        self.assertTrue(E.validate_plan(plan, cfg))
        for change in ('missing_year', 'negative_ratio', 'unsorted_edges'):
            bad = deepcopy(plan)
            if change == 'missing_year':
                del bad['lookalike_preferences']['2025']
            elif change == 'negative_ratio':
                bad['lookalike_preferences']['2024']['depth']['ratio'][0] = -1
            else:
                bad['lookalike_preferences']['2024']['depth'].update(edges=[1., .5], ratio=[1., 2., 3.])
            with self.subTest(change=change), self.assertRaises(ValueError):
                E.validate_plan(bad, cfg)


if __name__ == '__main__':
    unittest.main()
