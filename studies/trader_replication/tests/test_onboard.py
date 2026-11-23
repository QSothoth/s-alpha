"""Tests for the batch pure-stock onboarding pipeline (onboard.py) and scoped compare.code_digest."""
import json
from pathlib import Path
import tempfile
import unittest

from studies.trader_replication import compare, onboard as OB, systems as SY
from studies.trader_replication.contract import profile


class OnboardScaffoldTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_init_scaffolds_valid_tier_a_trader_and_passes_grade(self):
        res = OB.init_trader('demo_trader', name='Demo Trader', tier='A', max_gross=1.8,
                             max_open=10, max_position=0.25, root=self.root)
        self.assertTrue(res['board_eligible'])
        self.assertIn('studies/demo_trader/notes/TRADER_PROFILE.json', res['created'])
        self.assertIn('studies/demo_trader/replicate.py', res['created'])
        p = profile.load('demo_trader', self.root / 'studies/demo_trader/notes/TRADER_PROFILE.json')
        self.assertEqual(p['replicability_tier'], 'A')
        self.assertEqual(p['instrument'], {'own': 'stock', 'replicated_as': 'stock'})
        g = OB.grade_trader('demo_trader', root=self.root)
        self.assertTrue(g['ok'], g['problems'])
        self.assertTrue(g['board_eligible'])
        # Refuses silent overwrite without force=True
        with self.assertRaises(FileExistsError):
            OB.init_trader('demo_trader', name='Demo Trader', tier='A', root=self.root)

    def test_init_enforces_hard_lines_and_blocks_tier_c_from_board_admission(self):
        with self.assertRaises(ValueError):
            OB.init_trader('too_big', name='Too Big', tier='A', max_position=0.5, root=self.root)
        with self.assertRaises(ValueError):
            OB.init_trader('too_many', name='Too Many', tier='A', max_open=25, root=self.root)
        OB.init_trader('intraday_only', name='Intraday Only', tier='C', root=self.root)
        g = OB.grade_trader('intraday_only', root=self.root)
        self.assertTrue(g['ok'])
        self.assertFalse(g['board_eligible'])
        a = OB.admit_trader('intraday_only', root=self.root)
        self.assertFalse(a['admissible'])
        self.assertFalse(a['checks']['tier_allowed'])

    def test_admit_blocks_stub_hardcoded_and_invalid_preference_models(self):
        OB.init_trader('leaky_bot', name='Leaky Bot', tier='A', root=self.root)
        base = self.root / 'studies/leaky_bot'
        (base / 'reports/V5_TWIN_CN.md').write_text('# report\n', encoding='utf-8')
        # 1) Unimplemented NotImplementedError stub + --with-invariants on unregistered candidate MUST fail.
        stub_res = OB.admit_trader('leaky_bot', root=self.root, run_invariants=True)
        self.assertFalse(stub_res['admissible'])
        self.assertFalse(stub_res['checks']['replicate_clean'])
        self.assertFalse(stub_res['checks']['invariants_checked'])

        # 2) Hardcoded ticker inside replicate.py + string bounded='false' + missing trades MUST fail.
        (base / 'replicate.py').write_text("from studies.trader_replication import study\nBAD = 'US.NVDA'\n", encoding='utf-8')
        chosen = json.loads((base / 'reports/v5_chosen.json').read_text(encoding='utf-8'))
        chosen['chosen_config']['pref_model'] = 'v5_preference.json'
        chosen['chosen_config']['skip'] = ['US.NVDA']
        (base / 'reports/v5_chosen.json').write_text(json.dumps(chosen), encoding='utf-8')
        (base / 'reports/v5_preference.json').write_text(json.dumps({
            'columns': ['adr'],
            'features': {'adr': {'cuts': [4.0], 'weights': [-0.5, 0.5]}},
            'fit': {'start': '2024-01-02', 'end': '2025-12-31', 'panel_last_day': '2025-12-31', 'bounded': 'false'},
        }), encoding='utf-8')
        a = OB.admit_trader('leaky_bot', root=self.root)
        self.assertFalse(a['admissible'])
        self.assertFalse(a['checks']['replicate_clean'])
        self.assertFalse(a['checks']['no_hardcoded_picks'])
        self.assertFalse(a['checks']['pref_model_ok'])

    def test_fit_validates_before_writing_and_ablation_rejects_unwired_pref_model(self):
        from unittest import mock
        from types import SimpleNamespace
        OB.init_trader('bad_fit', name='Bad Fit', tier='A', root=self.root)
        base = self.root / 'studies/bad_fit'
        fake_study = SimpleNamespace(
            reports=base / 'reports',
            fit=lambda write=False: {'columns': ['adr'], 'features': {'adr': {'cuts': [4.0], 'weights': [-0.5, 0.5]}},
                                     'fit': {'start': '2024-01-02', 'end': '2025-12-31', 'panel_last_day': '2025-12-31',
                                             'bounded': False, 'data': 'a' * 32, 'trades': ['T1']}},
        )
        with mock.patch.object(SY, 'load_study', return_value=fake_study):
            with self.assertRaises(ValueError):
                OB.fit_trader('bad_fit', root=self.root)
        self.assertFalse((base / 'reports/v5_preference.json').exists())
        # Unwired pref_model in chosen_config must raise instead of running identical ON/OFF replays.
        spec = json.loads((base / 'reports/v5_chosen.json').read_text(encoding='utf-8'))
        with self.assertRaisesRegex(ValueError, 'pref_model is not enabled'):
            OB._ablate_preference('bad_fit', spec)

    def test_quote_intervals_fit_path_validates_without_keyerror(self):
        from studies.trader_replication import preference as P
        OB.init_trader('quote_bot', name='Quote Bot', tier='B-rule', root=self.root)
        base = self.root / 'studies/quote_bot'
        model = P.QuotePreference(liquidity=('to20', 20.0)).build(
            [dict(name='adr', low=4.0, high=12.0, source='RULES_CN.md ①')], trader='quote_bot',
        )
        (base / 'reports/v5_preference.json').write_text(json.dumps(model), encoding='utf-8')
        spec = json.loads((base / 'reports/v5_chosen.json').read_text(encoding='utf-8'))
        spec['chosen_config']['pref_model'] = 'v5_preference.json'
        (base / 'reports/v5_chosen.json').write_text(json.dumps(spec), encoding='utf-8')
        res = OB.fit_trader('quote_bot', dry_run=True, root=self.root)
        self.assertEqual(res['mode'], 'quote_intervals')

    def test_run_stage_passes_stages_keyword_to_twin_kit_and_handles_string_legacy(self):
        from unittest import mock
        from studies.trader_replication import twin_kit as K, twin_review as R
        with mock.patch.object(K, 'final', return_value={'ok': True}) as m_final:
            OB.run_stage('mark_minervini', 'prefix')
            m_final.assert_called_once_with('mark_minervini', stages=('prefix',))
        with mock.patch.object(K, 'legacy', return_value=('st', 'cfg')) as m_leg:
            self.assertEqual(R.legacy('martin_luk', {'legacy': 'martin_luk_r74'}), ('st', 'cfg'))
            m_leg.assert_called_once()

    def test_batch_manifest_initializes_grades_and_admits_clean_b_rule_trader(self):
        manifest = self.root / 'batch.json'
        manifest.write_text(json.dumps({
            'traders': [
                {'id': 'clean_rule', 'name': 'Clean Rule', 'tier': 'B-rule', 'max_gross': 1.5},
            ],
        }), encoding='utf-8')
        res = OB.run_batch(manifest, steps=('init', 'grade'), root=self.root)
        self.assertTrue(res['ok'], res)
        base = self.root / 'studies/clean_rule'
        (base / 'replicate.py').write_text(
            "from studies.trader_replication import study\nclass Clean(study.Study):\n    id = 'clean_rule'\nSTUDY = Clean()\n",
            encoding='utf-8',
        )
        (base / 'reports/V5_TWIN_CN.md').write_text('# report\n', encoding='utf-8')
        a = OB.admit_trader('clean_rule', root=self.root)
        self.assertTrue(a['admissible'], a['problems'])
        self.assertIsNotNone(a['registration_hint'])


class RealInventoryOnboardTests(unittest.TestCase):
    def test_all_9_board_stock_traders_pass_grade_and_admit_checklist(self):
        for x in SY.board('us'):
            g = OB.grade_trader(x.id)
            self.assertTrue(g['ok'], (x.id, g['problems']))
            self.assertTrue(g['board_eligible'], x.id)
            a = OB.admit_trader(x.id)
            self.assertTrue(a['admissible'], (x.id, a['problems']))

    def test_tier_c_and_option_traders_are_refused_admission(self):
        for tid in ('sam_miesse', 'karl_domm', 'alfredo_holguin', 'emanuela_elias'):
            a = OB.admit_trader(tid)
            self.assertFalse(a['admissible'], tid)

    def test_scoped_code_digest_is_deterministic_and_tracks_preference_json(self):
        from unittest import mock
        d_all = compare.code_digest()
        d_martin = compare.code_digest('martin_luk')
        d_zanger = compare.code_digest('dan_zanger')
        self.assertEqual(len(d_all), 64)
        self.assertEqual(d_martin, compare.code_digest('martin_luk@2025-26'))
        self.assertNotEqual(d_martin, d_zanger)
        # Mutating v5_preference.json MUST change both scoped and global code_digest so runner.reference rejects stale rows.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel, txt in (('studies/trader_replication/system.py', 'x=1\n'),
                             ('studies/demo/replicate.py', 'y=1\n'),
                             ('studies/demo/reports/v5_preference.json', '{"w":[1]}\n')):
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(txt, encoding='utf-8')
            with mock.patch.object(compare, 'ROOT', root):
                before = compare.code_digest('demo')
                (root / 'studies/demo/reports/v5_preference.json').write_text('{"w":[2]}\n', encoding='utf-8')
                after = compare.code_digest('demo')
            self.assertNotEqual(before, after)


if __name__ == '__main__':
    unittest.main()
