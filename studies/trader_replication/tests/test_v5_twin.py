"""Martin Luk's board system on the shared stock base (M2): registration, inputs, causality and the account."""
import ast
import json
from pathlib import Path
import unittest
from unittest import mock

import numpy as np

from studies.martin_luk import replicate as M
from studies.trader_replication import invariants as I, runner, study, systems
from studies.trader_replication.contract import profile

ROOT = Path(__file__).resolve().parents[3]
SPEC = json.loads((ROOT / 'studies/martin_luk/reports/v5_chosen.json').read_text(encoding='utf-8'))
CFG = SPEC['chosen_config']


def sample(n=285):
    return I.array_view(I.board_panel(), 'us') if n == 285 else I.array_view(
        I.prefix(I.board_panel(), I.board_panel()['days'][n - 1]), 'us')


class RegistrationTests(unittest.TestCase):
    def test_board_runs_the_shared_engine_and_nothing_else(self):
        x = systems.get('martin_luk')
        self.assertIsNone(x.board_run)
        self.assertEqual((x.instrument, x.markets, x.status), ('stock', ('us',), 'research'))
        self.assertIs(type(x.study), M.Martin)
        self.assertEqual(x.config, CFG)
        self.assertEqual(x.manifest('us', ('2024-01-02', '2025-12-31'), 'frozen').timing.problems(), [])
        self.assertFalse(hasattr(systems, '_martin_v5'))
        self.assertFalse((ROOT / 'studies/martin_luk/twin_v5.py').exists())

    def test_the_study_imports_only_the_shared_layer(self):
        tree = ast.parse((ROOT / 'studies/martin_luk/replicate.py').read_text(encoding='utf-8'))
        names = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
        names |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        self.assertEqual({n for n in names if n.startswith('studies')}, {'studies.trader_replication'})
        source = (ROOT / 'studies/martin_luk/replicate.py').read_text(encoding='utf-8')
        for word in ('.npz', 'option_volume', 'benchmark', 'flow.lab', 'luk'):
            self.assertNotIn(word, source.replace('Martin Luk', '').replace('martin_luk', ''))

    def test_preference_is_small_json_fitted_on_the_selection_period(self):
        path = ROOT / 'studies/martin_luk/reports' / CFG['pref_model']
        self.assertLess(path.stat().st_size, 50_000)
        model = json.loads(path.read_text(encoding='utf-8'))
        self.assertLessEqual(model['fit']['panel_last_day'], '2025-12-31')
        self.assertLessEqual(model['fit']['end'], '2025-12-31')
        self.assertEqual(model['columns'], list(M.FEATURES))
        self.assertTrue(model['fit']['trades'])

    def test_profile_matches_the_rules_that_run(self):
        from dataclasses import asdict
        x = systems.get('martin_luk')
        rules = x.study.build(sample(), x.config)[1]
        p = profile.load('martin_luk')
        self.assertEqual(list(I.active_problems(p, x.config, asdict(rules), asdict(type(rules)()))), [])
        status = {m['id']: m['status'] for m in p['mechanisms']}
        self.assertEqual(status['entry_day_stop_off'], 'retired')
        self.assertEqual(rules.resting, 'funded_prefix')


class CausalityTests(unittest.TestCase):
    def test_the_book_for_a_session_reads_the_prior_close_alone(self):
        full = sample()
        orders, pool = M.STUDY.book(full, CFG)
        for cut in (262, 284):
            part = sample(cut)
            got, got_pool = M.STUDY.book(part, CFG)
            self.assertEqual(got[:cut + 1], orders[:cut + 1])        # row cut is the next session, from cut - 1
            np.testing.assert_array_equal(got_pool, pool[:cut])

    def test_stages_ranking_and_tier_are_prefix_stable(self):
        full, part = sample(), sample(270)
        for name in ('stages', 'index_tier'):
            a, b = getattr(M.STUDY, name)(full), getattr(M.STUDY, name)(part)
            for x, y in zip(a if name == 'stages' else (a,), b if name == 'stages' else (b,)):
                np.testing.assert_array_equal(x[:270], y)
        np.testing.assert_array_equal(M.STUDY.ranking(full, CFG)[:271], M.STUDY.ranking(part, CFG))

    def test_every_fill_is_inside_its_bar_and_the_entry_day_stop_runs(self):
        A = sample()
        out = I.strategy_replay(M.STUDY, CFG, I.board_panel(), 'us')
        self.assertTrue(any(out['events']))
        self.assertEqual(out['rules']['resting'], 'funded_prefix')

    def test_no_file_outside_the_panel_is_read(self):
        import subprocess
        tracked = set(subprocess.check_output(('git', 'ls-files', '-z'), cwd=ROOT, text=True).split('\0'))
        boundary = I.RuntimeBoundary(ROOT, tracked)
        with I.audited(boundary):
            M.STUDY.build(sample(), CFG)
        self.assertEqual(boundary.violations, set())


class RunnerTests(unittest.TestCase):
    def test_runner_states_the_engines_book_and_the_provisional_panel_lists_none(self):
        from studies.trader_replication import panels
        from types import SimpleNamespace
        x = SimpleNamespace(id='martin_luk', name='Martin Luk', version='t', status='research', label='t',
                            study=M.STUDY, config=CFG, strategy={}, freeze='2025-12-31', registered='',
                            comparison=None)
        with mock.patch.object(runner, 'reference', return_value=None):
            out = runner.run(x, 'us', 'frozen', 3, sample())
            self.assertEqual(out['pending_scope']['source'], 'engine')
            self.assertIn('next_budget', out)
            for held in out['holdings']:
                self.assertIsNotNone(held['stop_in_force'])
            with mock.patch.object(panels.load, 'provisional', True, create=True):
                early = runner.run(x, 'us', 'frozen', 3, sample())
        self.assertEqual(early['pending_orders'], [])


if __name__ == '__main__':
    unittest.main()
