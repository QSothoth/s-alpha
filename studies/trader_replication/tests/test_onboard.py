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

        # 2) Hardcoded ticker or in-function date inside replicate.py + string bounded='false' + bad era model MUST fail.
        (base / 'replicate.py').write_text(
            "from studies.trader_replication import study\n"
            "def f(d):\n    return d == '2025-03-14'\n"
            "BAD = 'US.NVDA'\n",
            encoding='utf-8',
        )
        chosen = json.loads((base / 'reports/v5_chosen.json').read_text(encoding='utf-8'))
        chosen['chosen_config']['pref_model'] = 'v5_preference.json'
        chosen['chosen_config']['skip'] = ['US.NVDA']
        chosen['eras'] = {'alt': {'pref_model': 'era_bad.json'}}
        (base / 'reports/v5_chosen.json').write_text(json.dumps(chosen), encoding='utf-8')
        (base / 'reports/v5_preference.json').write_text(json.dumps({
            'columns': ['adr'],
            'features': {'adr': {'cuts': [4.0], 'weights': [-0.5, 0.5]}},
            'fit': {'start': '2024-01-02', 'end': '2025-12-31', 'panel_last_day': '2025-12-31', 'bounded': 'false'},
        }), encoding='utf-8')
        (base / 'reports/era_bad.json').write_text(json.dumps({
            'columns': ['adr'],
            'features': {'adr': {'cuts': [4.0], 'weights': [-0.5, 0.5]}},
            'fit': {'start': '2024-01-02', 'end': '2025-12-31', 'panel_last_day': '2025-12-31',
                    'bounded': False, 'data': 'a' * 32, 'trades': ['T1']},
        }), encoding='utf-8')
        a = OB.admit_trader('leaky_bot', root=self.root)
        self.assertFalse(a['admissible'])
        self.assertFalse(a['checks']['replicate_clean'])
        self.assertTrue(any('hardcoded date literal' in p for p in a['problems']))
        self.assertTrue(any('eras.alt' in p for p in a['problems']))
        self.assertFalse(a['checks']['no_hardcoded_picks'])
        self.assertFalse(a['checks']['pref_model_ok'])

    def test_validate_preference_blocks_bimodal_quote_and_non_numeric_liquidity(self):
        bad_bimodal = {
            'mode': 'quote_intervals', 'unimodal': False, 'columns': ['adr'],
            'features': {'adr': {'cuts': [4.0, 8.0], 'weights': [1.0, -1.0, 1.0], 'source': 'RULES'}},
            'declaration': {'fitted': False},
        }
        self.assertTrue(OB._validate_preference_model(bad_bimodal))
        bad_liq = {
            'mode': 'quote_intervals', 'unimodal': True, 'columns': ['adr', 'to20'],
            'liquidity': ['to20', '20M'],
            'features': {'adr': {'cuts': [4.0], 'weights': [-0.5, 0.5], 'source': 'RULES'}},
            'declaration': {'fitted': False},
        }
        self.assertTrue(OB._validate_preference_model(bad_liq))

    def test_dry_run_ablation_uses_fresh_in_memory_model_not_stale_disk_file(self):
        from unittest import mock
        from types import SimpleNamespace
        import numpy as np
        OB.init_trader('mem_ablate', name='Mem Ablate', tier='A', root=self.root)
        base = self.root / 'studies/mem_ablate'
        spec = json.loads((base / 'reports/v5_chosen.json').read_text(encoding='utf-8'))
        spec['chosen_config']['pref_model'] = 'v5_preference.json'
        (base / 'reports/v5_chosen.json').write_text(json.dumps(spec), encoding='utf-8')
        disk_model = {
            'columns': ['adr'], 'unimodal': True,
            'features': {'adr': {'cuts': [4.0], 'weights': [-1.0, -1.0]}},
            'fit': {'start': '2024-01-02', 'end': '2025-12-31', 'panel_last_day': '2025-12-31',
                    'bounded': True, 'data': 'a' * 32, 'trades': ['T1']},
        }
        fresh_model = json.loads(json.dumps(disk_model))
        fresh_model['features']['adr']['weights'] = [9.0, 9.0]
        (base / 'reports/v5_preference.json').write_text(json.dumps(disk_model), encoding='utf-8')
        seen_on = []
        fake_study = SimpleNamespace(reports=base / 'reports', fit=lambda write=False: fresh_model)
        with mock.patch.object(SY, 'load_study', return_value=fake_study), \
                mock.patch.object(OB, '_ablate_preference', side_effect=lambda tid, sp, *, model=None, root=None: seen_on.append(model) or {'ok': True}):
            res = OB.fit_trader('mem_ablate', ablate=True, dry_run=True, root=self.root)
        self.assertEqual(seen_on[0]['features']['adr']['weights'], [9.0, 9.0])
        self.assertEqual(json.loads((base / 'reports/v5_preference.json').read_text())['features']['adr']['weights'], [-1.0, -1.0])
        self.assertTrue(res['dry_run'])
        # Also verify SetupStudy.pref_raw and Martin.ranking really score an inline dict model without reading disk.
        minervini = SY.load_study('mark_minervini')
        cache = {}
        fake_F = SimpleNamespace(c=np.ones((2, 2)), get=lambda k, fn: cache.setdefault(k, fn()))
        A_fake = {'F': fake_F}
        with mock.patch.object(minervini, 'feature', return_value=np.array([[5.0, 2.0], [5.0, 2.0]])):
            s_disk = minervini.pref_raw(A_fake, {'pref_model': disk_model})
            s_fresh = minervini.pref_raw(A_fake, {'pref_model': fresh_model})
        self.assertTrue(np.allclose(s_disk, -1.0))
        self.assertTrue(np.allclose(s_fresh, 9.0))
        martin = SY.load_study('martin_luk')
        with mock.patch.object(martin, 'features', return_value={'adr': np.array([[5.0, 2.0], [5.0, 2.0]])}):
            r_fresh = martin.ranking({'F': SimpleNamespace(c=np.ones((2, 2)))}, {'pref_model': fresh_model})
        self.assertTrue(np.allclose(r_fresh[1:], 9.0))

    def test_admit_with_invariants_does_not_filter_shared_red_issues(self):
        from unittest import mock
        from studies.trader_replication import invariants as INV
        fake_inv = {
            'ok': False,
            'issues': [
                {'category': 'arch_red', 'subject': 'studies.trader_replication.shared_x',
                 'check': 'static_import', 'detail': 'shared red must block admission'},
            ],
        }
        with mock.patch.object(INV, 'main', side_effect=lambda argv: print(json.dumps(fake_inv))):
            res = OB.admit_trader('mark_minervini', run_invariants=True)
        self.assertFalse(res['admissible'])
        self.assertFalse(res['checks']['invariants_arch_zero'])
        self.assertFalse(res['checks']['invariants_ok'])
        self.assertTrue(any('shared_x' in p for p in res['problems']))

    def test_ablation_rejects_post_selection_fit_and_unused_pref_model(self):
        from unittest import mock
        from types import SimpleNamespace
        import numpy as np
        OB.init_trader('leak_ablate', name='Leak Ablate', tier='A', root=self.root)
        base = self.root / 'studies/leak_ablate'
        (base / 'replicate.py').write_text(
            "from studies.trader_replication import study\nclass S(study.Study):\n    id = 'leak_ablate'\nSTUDY = S()\n",
            encoding='utf-8',
        )
        (base / 'reports/V5_TWIN_CN.md').write_text('# report\n', encoding='utf-8')
        late_model = {
            'columns': ['adr'], 'unimodal': True,
            'features': {'adr': {'cuts': [4.0], 'weights': [-0.5, 0.5]}},
            'fit': {'start': '2024-01-02', 'end': '2025-01-14', 'panel_last_day': '2025-01-14',
                    'bounded': True, 'data': 'a' * 32, 'trades': ['T1']},
        }
        (base / 'reports/v5_preference.json').write_text(json.dumps(late_model), encoding='utf-8')
        spec = json.loads((base / 'reports/v5_chosen.json').read_text(encoding='utf-8'))
        spec['selection'] = ['2024-01-02', '2024-12-17']
        spec['fit'] = {'start': '2024-01-02', 'end': '2025-01-14'}
        spec['chosen_config']['pref_model'] = 'v5_preference.json'
        (base / 'reports/v5_chosen.json').write_text(json.dumps(spec), encoding='utf-8')
        # 1) fit_trader(--ablate), _ablate_preference, and admit_trader MUST all block fit.end > selection.end.
        with self.assertRaisesRegex(ValueError, 'window leak'):
            OB.fit_trader('leak_ablate', ablate=True, dry_run=True, root=self.root)
        with self.assertRaisesRegex(ValueError, 'window leak'):
            OB._ablate_preference('leak_ablate', spec, model=late_model, root=self.root)
        a = OB.admit_trader('leak_ablate', root=self.root)
        self.assertFalse(a['admissible'])
        self.assertTrue(any('extends past selection end' in p for p in a['problems']))

        # 2) Valid window, but pref_model is dead wood (preference.score called 0 times on pref_on) MUST raise
        #    AND fit_trader(..., ablate=True, dry_run=False) MUST NOT overwrite the existing disk model when ablation fails!
        ok_model = json.loads(json.dumps(late_model))
        ok_model['fit']['end'] = '2024-12-17'
        ok_model['fit']['panel_last_day'] = '2024-12-17'
        old_disk_model = json.loads(json.dumps(ok_model))
        old_disk_model['features']['adr']['weights'] = [-1.0, -1.0]
        new_mem_model = json.loads(json.dumps(ok_model))
        new_mem_model['features']['adr']['weights'] = [9.0, 9.0]
        (base / 'reports/v5_preference.json').write_text(json.dumps(old_disk_model), encoding='utf-8')
        spec_dead = json.loads(json.dumps(spec))
        spec_dead['fit']['end'] = '2024-12-17'
        spec_dead['chosen_config'] = {'pref_model': 'v5_preference.json', 'priority': 'rs'}
        (base / 'reports/v5_chosen.json').write_text(json.dumps(spec_dead), encoding='utf-8')
        fake_panel = {
            'days': np.array(['2024-01-02', '2024-01-03']), 'codes': np.array(['US.AAA']),
            'open': np.ones((2, 1)), 'high': np.ones((2, 1)), 'low': np.ones((2, 1)),
            'close': np.ones((2, 1)), 'turnover': np.full((2, 1), 1e8), 'raw_close': np.ones((2, 1)),
            'volume': np.full((2, 1), 1e6), 'digest': 'd' * 32,
        }
        from studies import trader_data as TD
        from studies.trader_replication import twin_kit as K, twin_review as R
        fake_study = SimpleNamespace(reports=base / 'reports', fit=lambda write=False: new_mem_model)
        with mock.patch.object(SY, 'load_study', return_value=fake_study), \
                mock.patch.object(TD, 'frozen', return_value=SimpleNamespace(panel=lambda: fake_panel)), \
                mock.patch.object(R, 'study', return_value=SimpleNamespace()), \
                mock.patch.object(K, 'replay', return_value={'curve': [1.0, 1.0], 'dates': ['2024-01-02', '2024-01-03'], 'trades': [], 'entries': [[], []]}), \
                mock.patch.object(K, 'metrics', return_value={'total': 0.0, 'by_year': {}, 'maxdd': 0.0, 'trades': 0, 'win': 0.0, 'payoff': 0.0}):
            with self.assertRaisesRegex(ValueError, 'called 0 times'):
                OB.fit_trader('leak_ablate', ablate=True, dry_run=False, root=self.root)
        self.assertEqual(json.loads((base / 'reports/v5_preference.json').read_text())['features']['adr']['weights'], [-1.0, -1.0])

        # 3) Post-selection model inside eras/variants MUST ALSO be rejected by admit_trader.
        (base / 'reports/late_era.json').write_text(json.dumps(late_model), encoding='utf-8')
        spec_alt = json.loads(json.dumps(spec_dead))
        spec_alt['eras'] = {'alt': {'pref_model': 'late_era.json'}}
        spec_alt['variants'] = {'v2': {'pref_model': 'late_era.json'}}
        (base / 'reports/v5_chosen.json').write_text(json.dumps(spec_alt), encoding='utf-8')
        a_alt = OB.admit_trader('leak_ablate', root=self.root)
        self.assertFalse(a_alt['admissible'])
        self.assertFalse(a_alt['checks']['pref_model_ok'])
        self.assertTrue(any('eras.alt' in p and 'extends past selection end' in p for p in a_alt['problems']))
        self.assertTrue(any('variants.v2' in p and 'extends past selection end' in p for p in a_alt['problems']))

    def test_pref_model_paths_cannot_escape_reports_dir_or_bypass_reference_digest(self):
        from unittest import mock
        from types import SimpleNamespace
        from studies.trader_replication import preference as P, runner
        OB.init_trader('escape_bot', name='Escape Bot', tier='A', root=self.root)
        base = self.root / 'studies/escape_bot'
        (base / 'replicate.py').write_text(
            "from studies.trader_replication import study\nclass S(study.Study):\n    id = 'escape_bot'\nSTUDY = S()\n",
            encoding='utf-8',
        )
        (base / 'reports/V5_TWIN_CN.md').write_text('# report\n', encoding='utf-8')
        outside = self.root / 'outside_pref.json'
        valid_model = {
            'columns': ['adr'], 'unimodal': True,
            'features': {'adr': {'cuts': [4.0], 'weights': [-0.5, 0.5]}},
            'fit': {'start': '2024-01-02', 'end': '2025-12-31', 'panel_last_day': '2025-12-31',
                    'bounded': True, 'data': 'a' * 32, 'trades': ['T1']},
        }
        outside.write_text(json.dumps(valid_model), encoding='utf-8')
        symlink = base / 'reports/link_out.json'
        symlink.symlink_to(outside)

        for bad_path in (str(outside), '../../outside_pref.json', 'link_out.json'):
            with self.assertRaises(ValueError, msg=bad_path):
                P.resolve_pref_path(base / 'reports', bad_path)
            # admit MUST reject escaping path
            spec = json.loads((base / 'reports/v5_chosen.json').read_text(encoding='utf-8'))
            spec['chosen_config']['pref_model'] = bad_path
            (base / 'reports/v5_chosen.json').write_text(json.dumps(spec), encoding='utf-8')
            a = OB.admit_trader('escape_bot', root=self.root)
            self.assertFalse(a['admissible'], bad_path)
            self.assertFalse(a['checks']['pref_model_ok'], bad_path)
            # fit MUST refuse to read or overwrite outside reports/
            fake_study = SimpleNamespace(reports=base / 'reports', fit=lambda write=False: valid_model)
            spec['fit'] = {'start': '2024-01-02', 'end': '2025-12-31'}
            (base / 'reports/v5_chosen.json').write_text(json.dumps(spec), encoding='utf-8')
            with mock.patch.object(SY, 'load_study', return_value=fake_study):
                with self.assertRaises(ValueError, msg=bad_path):
                    OB.fit_trader('escape_bot', dry_run=False, root=self.root)
            # SetupStudy.pref_model, Martin.ranking, & compare.code_digest MUST reject escaping path
            minervini = SY.load_study('mark_minervini')
            martin = SY.load_study('martin_luk')
            with mock.patch.object(minervini, 'root', base):
                with self.assertRaises(ValueError, msg=bad_path):
                    minervini.pref_model({'pref_model': bad_path})
            with mock.patch.object(martin, 'root', base):
                with self.assertRaises(ValueError, msg=bad_path):
                    martin.ranking({}, {'pref_model': bad_path})
            with mock.patch.object(compare, 'ROOT', self.root):
                with self.assertRaises(ValueError, msg=bad_path):
                    compare.code_digest('escape_bot', pref_model=bad_path)

        # Direct twin_kit.fit(write=True) and Martin.fit(write=True) MUST also refuse escaping paths/symlinks.
        from studies.trader_replication import twin_kit as K
        (base / 'reports/v5_preference.json').symlink_to(outside)
        with mock.patch.object(K, 'spec', return_value={'selection': ['2024-01-02', '2025-12-31'], 'fit': {'start': '2024-01-02', 'end': '2025-12-31'}}), \
                mock.patch.object(K, 'study_of', return_value=SimpleNamespace(reports=base / 'reports')):
            with self.assertRaises(ValueError):
                K.fit('escape_bot', write=True)
        (base / 'reports/v5_preference.json').unlink()
        martin = SY.load_study('martin_luk')
        (base / 'reports/v5_chosen.json').write_text(json.dumps({
            'selection': ['2024-01-02', '2025-12-31'],
            'chosen_config': {'pref_model': str(outside)},
        }), encoding='utf-8')
        with mock.patch.object(martin, 'root', base):
            with self.assertRaises(ValueError):
                martin.fit(write=True)
        self.assertEqual(json.loads(outside.read_text())['features']['adr']['weights'], [-0.5, 0.5])

        # runner.reference MUST return None when pref_model escapes reports/ OR when custom in-dir model (even with
        # glob characters like model[1]?.json) mutates
        alt = base / 'reports/model[1]?.json'
        alt.write_text(json.dumps(valid_model), encoding='utf-8')
        cmp_path = self.root / 'compare.json'
        with mock.patch.object(compare, 'ROOT', self.root):
            d_alt = compare.code_digest('escape_bot', pref_model='model[1]?.json')
            cfg_alt = {'pref_model': 'model[1]?.json'}
            cmp_path.write_text(json.dumps({
                'escape_bot': {'markets': {'us': {'run': {
                    'config_digest': compare.config_digest(cfg_alt),
                    'code_digest': d_alt,
                }}}}
            }), encoding='utf-8')
            sys_alt = SimpleNamespace(id='escape_bot', trader='escape_bot', config=cfg_alt, comparison=cmp_path)
            self.assertIsNotNone(runner.reference(sys_alt, 'us'))
            # Mutate custom model weights -> digest & reference MUST be invalidated
            mutated = json.loads(json.dumps(valid_model))
            mutated['features']['adr']['weights'] = [9.0, 9.0]
            alt.write_text(json.dumps(mutated), encoding='utf-8')
            self.assertNotEqual(d_alt, compare.code_digest('escape_bot', pref_model='model[1]?.json'))
            self.assertIsNone(runner.reference(sys_alt, 'us'))
            # Escaping path -> reference MUST return None
            sys_esc = SimpleNamespace(id='escape_bot', trader='escape_bot', config={'pref_model': str(outside)}, comparison=cmp_path)
            self.assertIsNone(runner.reference(sys_esc, 'us'))

    def test_symlinked_reports_dir_and_staged_replay_pref_digest_binding(self):
        import shutil
        from unittest import mock
        from types import SimpleNamespace
        from studies.trader_replication import preference as P, twin_kit as K, twin_review as R
        # 1) Whole reports/ directory symlinked outside checkout MUST be refused everywhere.
        OB.init_trader('sym_dir', name='Sym Dir', tier='A', root=self.root)
        base = self.root / 'studies/sym_dir'
        (base / 'replicate.py').write_text(
            "from studies.trader_replication import study\nclass S(study.Study):\n    id = 'sym_dir'\nSTUDY = S()\n",
            encoding='utf-8',
        )
        ext_dir = self.root / 'external_reports'
        shutil.move(str(base / 'reports'), str(ext_dir))
        (base / 'reports').symlink_to(ext_dir)
        valid_model = {
            'columns': ['adr'], 'unimodal': True,
            'features': {'adr': {'cuts': [4.0], 'weights': [-0.5, 0.5]}},
            'fit': {'start': '2024-01-02', 'end': '2025-12-31', 'panel_last_day': '2025-12-31',
                    'bounded': True, 'data': 'a' * 32, 'trades': ['T1']},
        }
        (ext_dir / 'v5_preference.json').write_text(json.dumps(valid_model), encoding='utf-8')
        (ext_dir / 'V5_TWIN_CN.md').write_text('# report\n', encoding='utf-8')
        spec = json.loads((ext_dir / 'v5_chosen.json').read_text(encoding='utf-8'))
        spec['fit'] = {'start': '2024-01-02', 'end': '2025-12-31'}
        spec['chosen_config']['pref_model'] = 'v5_preference.json'
        (ext_dir / 'v5_chosen.json').write_text(json.dumps(spec), encoding='utf-8')

        with self.assertRaises(ValueError):
            P.resolve_pref_path(base / 'reports', 'v5_preference.json')
        # Even if external v5_chosen.json is corrupted JSON, admit/grade MUST refuse symlink WITHOUT opening it!
        (ext_dir / 'v5_chosen.json').write_text('{broken-json', encoding='utf-8')
        g = OB.grade_trader('sym_dir', root=self.root)
        self.assertFalse(g['ok'])
        a = OB.admit_trader('sym_dir', root=self.root)
        self.assertFalse(a['admissible'])
        self.assertFalse(a['checks']['pref_model_ok'])
        self.assertFalse(a['checks']['reports_not_symlink'])
        (ext_dir / 'v5_chosen.json').write_text(json.dumps(spec), encoding='utf-8')
        fake_study = SimpleNamespace(reports=base / 'reports', fit=lambda write=False: valid_model)
        with mock.patch.object(SY, 'load_study', return_value=fake_study):
            with self.assertRaises(ValueError):
                OB.fit_trader('sym_dir', dry_run=False, root=self.root)
        minervini = SY.load_study('mark_minervini')
        with mock.patch.object(minervini, 'root', base):
            with self.assertRaises(ValueError):
                minervini.pref_model({'pref_model': 'v5_preference.json'})

        # 2) Legacy HOLDOUT_LEDGER rows (without 'pref' tag) MUST block duplicate looks even when pdig is supplied.
        from studies.trader_replication.contract import holdout
        leg_ledger = self.root / 'HOLDOUT_LEDGER.jsonl'
        shutil.copy2(OB.ROOT / 'studies/mark_minervini/notes/HOLDOUT_LEDGER.jsonl', leg_ledger)
        from studies.trader_replication.tests.v5_shared import historical_digest
        min_cdig = historical_digest(K.spec('mark_minervini'))
        orig_ledger = holdout.Ledger
        with mock.patch.object(holdout, 'Ledger', side_effect=lambda tid: orig_ledger(tid, leg_ledger)):
            with self.assertRaises(SystemExit):
                K.log_look('mark_minervini', {'legacy_id': 'old'}, 'v5', min_cdig,
                           '2026-01-02', '2026-10-16', 'trader-data-v1', pdig='deadbeef12345678')

        # 3) Staged replay (twin_kit.final & twin_review.final) binds to actual custom pref_model + byte digest
        #    AND every era's config digest (changing era risk 0.005 -> 0.009 MUST block live continuation!).
        OB.init_trader('stage_bot', name='Stage Bot', tier='A', root=self.root)
        sbase = self.root / 'studies/stage_bot'
        custom_path = sbase / 'reports/custom_pref.json'
        custom_model = json.loads(json.dumps(valid_model))
        custom_model['fit']['trades'] = ['T_CUSTOM']
        custom_path.write_text(json.dumps(custom_model), encoding='utf-8')
        # Note: NO v5_preference.json on disk at all!
        self.assertFalse((sbase / 'reports/v5_preference.json').exists())
        s_cfg = {'pref_model': 'custom_pref.json', 'rule_opts': {'max_gross': 1.5}}
        s_sp = {'trader': 'stage_bot', 'version': 'v5', 'registered': False, 'chosen_config': s_cfg,
                'eras': {'era1': {'pref_model': 'custom_pref.json', 'risk': 0.005}},
                'legacy_id': 'old', 'rounds': ['R1']}
        fake_st = SimpleNamespace(reports=sbase / 'reports')
        fake_sys = SimpleNamespace(id='stage_bot', version='v5', config=s_cfg, study=fake_st)
        with mock.patch.object(K, 'spec', return_value=s_sp), \
                mock.patch.object(K, 'study_of', return_value=fake_st), \
                mock.patch.object(K, 'legacy', return_value=(fake_st, {})), \
                mock.patch.object(K, 'board_replay', return_value={'last_day': '2026-10-16', 'data': 'd', 'row': {'total': 0.1}}), \
                mock.patch.object(SY, 'get', return_value=fake_sys):
            out = K.final('stage_bot', draws=0, record=False, stages=('frozen',))
            self.assertEqual(out['preference']['trades'], ['T_CUSTOM'])
            self.assertIsNotNone(out['pref_digest'])
            # Mutate custom_pref.json weights -> live continuation MUST be refused!
            mutated = json.loads(json.dumps(custom_model))
            mutated['features']['adr']['weights'] = [11.0, 11.0]
            custom_path.write_text(json.dumps(mutated), encoding='utf-8')
            with self.assertRaises(SystemExit):
                K.final('stage_bot', draws=0, record=False, stages=('live',))
            with self.assertRaises(SystemExit):
                K.audit('stage_bot')
        # Same pref_digest & era config check in twin_review.final
        custom_path.write_text(json.dumps(custom_model), encoding='utf-8')
        with mock.patch.object(K, 'spec', return_value=s_sp), \
                mock.patch.object(R, 'study', return_value=fake_st), \
                mock.patch.object(R, 'reviewed', return_value={'v5': (fake_st, s_cfg)}), \
                mock.patch.object(R, 'replay', return_value=({'last_day': '2026-10-16', 'data': 'd'}, {'total': 0.1})), \
                mock.patch.object(R, 'show'):
            out_r = R.final('stage_bot', 'frozen', record=False)
            self.assertIsNotNone(out_r['pref_digest'])
            # Change ONLY era risk (0.005 -> 0.009) while keeping preference bytes unchanged -> MUST refuse!
            s_sp_era_changed = json.loads(json.dumps(s_sp))
            s_sp_era_changed['eras']['era1']['risk'] = 0.009
            with mock.patch.object(K, 'spec', return_value=s_sp_era_changed):
                with self.assertRaises(SystemExit):
                    R.final('stage_bot', 'live', record=False)
            mutated2 = json.loads(json.dumps(custom_model))
            mutated2['features']['adr']['weights'] = [13.0, 13.0]
            custom_path.write_text(json.dumps(mutated2), encoding='utf-8')
            with self.assertRaises(SystemExit):
                R.final('stage_bot', 'live', record=False)

    def test_symlinked_studies_root_trades_csv_and_registered_admit_are_blocked_without_reading(self):
        import shutil
        from unittest import mock
        from types import SimpleNamespace
        # 1) Registered trader with symlinked reports/ + broken external v5_chosen.json:
        #    admit MUST NOT call REP.timing_problems / x.manifest() or read external JSON.
        OB.init_trader('mark_minervini', name='Minervini Copy', tier='A', root=self.root)
        mbase = self.root / 'studies/mark_minervini'
        mext = self.root / 'ext_min_reports'
        shutil.move(str(mbase / 'reports'), str(mext))
        (mbase / 'reports').symlink_to(mext)
        (mext / 'v5_chosen.json').write_text('{corrupt', encoding='utf-8')
        with mock.patch.object(OB.REP, 'timing_problems', side_effect=AssertionError('must not touch manifest')) as m_tp:
            res = OB.admit_trader('mark_minervini', root=self.root)
        self.assertFalse(res['admissible'])
        self.assertFalse(res['checks']['reports_not_symlink'])
        self.assertFalse(res['checks']['timing_clean'])
        m_tp.assert_not_called()

        # 2) Symlinked notes/trades.csv pointing outside checkout: fit_trader(--dry-run) and Study.trades() MUST refuse.
        OB.init_trader('sym_ledger', name='Sym Ledger', tier='A', root=self.root)
        lbase = self.root / 'studies/sym_ledger'
        ext_csv = self.root / 'ext_trades.csv'
        ext_csv.write_text('id,ticker,side,entry_date\nEXTERNAL_ONLY,NVDA,long,2024-06-03\n', encoding='utf-8')
        (lbase / 'notes/trades.csv').symlink_to(ext_csv)
        lspec = json.loads((lbase / 'reports/v5_chosen.json').read_text(encoding='utf-8'))
        lspec['fit'] = {'start': '2024-01-02', 'end': '2025-12-31'}
        lspec['chosen_config']['pref_model'] = 'v5_preference.json'
        (lbase / 'reports/v5_chosen.json').write_text(json.dumps(lspec), encoding='utf-8')
        with self.assertRaises(ValueError):
            OB.fit_trader('sym_ledger', dry_run=True, root=self.root)
        minervini = SY.load_study('mark_minervini')
        with mock.patch.object(minervini, 'ledger', lbase / 'notes/trades.csv'):
            with self.assertRaises(ValueError):
                minervini.trades()

        # 3) Whole studies/ directory symlinked outside checkout: zero-model B-rule MUST fail both grade and admit.
        alt_root = self.root / 'symlink_checkout'
        real_studies = self.root / 'outside_studies'
        OB.init_trader('b_zero', name='B Zero', tier='B-rule', root=self.root / 'real_holder')
        shutil.move(str(self.root / 'real_holder/studies'), str(real_studies))
        (real_studies / 'b_zero/replicate.py').write_text(
            "from studies.trader_replication import study\nclass S(study.Study):\n    id = 'b_zero'\nSTUDY = S()\n",
            encoding='utf-8',
        )
        (real_studies / 'b_zero/reports/V5_TWIN_CN.md').write_text('# report\n', encoding='utf-8')
        alt_root.mkdir()
        (alt_root / 'studies').symlink_to(real_studies)
        g_sym = OB.grade_trader('b_zero', root=alt_root)
        a_sym = OB.admit_trader('b_zero', root=alt_root)
        self.assertFalse(g_sym['ok'])
        self.assertFalse(a_sym['admissible'])
        self.assertFalse(a_sym['checks']['reports_not_symlink'])

        # 4) Nested symlinked ancestor on alternate st.ledger (notes/sub/deep/trades.csv where sub -> external)
        #    MUST be rejected by BOTH fit_trader and Study.trades().
        ext_nested = self.root / 'ext_nested_dir'
        (ext_nested / 'deep').mkdir(parents=True)
        (ext_nested / 'deep/trades.csv').write_text('id,ticker,side,entry_date\nNESTED_EXTERNAL,NVDA,long,2024-06-03\n', encoding='utf-8')
        OB.init_trader('nest_bot', name='Nest Bot', tier='A', root=self.root)
        nbase = self.root / 'studies/nest_bot'
        (nbase / 'notes/sub').symlink_to(ext_nested)
        nested_ledger = nbase / 'notes/sub/deep/trades.csv'
        nspec = json.loads((nbase / 'reports/v5_chosen.json').read_text(encoding='utf-8'))
        nspec['fit'] = {'start': '2024-01-02', 'end': '2025-12-31'}
        nspec['chosen_config']['pref_model'] = 'v5_preference.json'
        (nbase / 'reports/v5_chosen.json').write_text(json.dumps(nspec), encoding='utf-8')
        fake_nest_st = SimpleNamespace(reports=nbase / 'reports', ledger=nested_ledger,
                                       fit=lambda write=False: (_ for _ in ()).throw(AssertionError('must not fit')))
        with mock.patch.object(SY, 'load_study', return_value=fake_nest_st):
            with self.assertRaises(ValueError):
                OB.fit_trader('nest_bot', dry_run=True, root=self.root)
        with mock.patch.object(minervini, 'root', nbase), mock.patch.object(minervini, 'ledger', nested_ledger):
            with self.assertRaises(ValueError):
                minervini.trades()

        # 5) Symlinked replicate.py MUST be rejected by fit_trader and SY.load_study without importing it.
        ext_rep = self.root / 'ext_replicate.py'
        ext_rep.write_text('raise AssertionError("must not import external replicate.py")\n', encoding='utf-8')
        (nbase / 'replicate.py').unlink()
        (nbase / 'replicate.py').symlink_to(ext_rep)
        with mock.patch.object(SY, 'load_study', side_effect=AssertionError('must not load symlinked replicate.py')):
            with self.assertRaises(ValueError):
                OB.fit_trader('nest_bot', dry_run=True, root=self.root)
        with mock.patch.object(SY, 'ROOT', self.root):
            with self.assertRaises(ValueError):
                SY.load_study('nest_bot')

        # 6) run_stage refuses symlinked v5_chosen.json BEFORE parsing JSON, and admit --with-invariants skips
        #    invariants when a pref_model symlink was already rejected.
        OB.init_trader('run_sym', name='Run Sym', tier='A', root=self.root)
        rbase = self.root / 'studies/run_sym'
        ext_bad_json = self.root / 'ext_bad_chosen.json'
        ext_bad_json.write_text('{broken', encoding='utf-8')
        (rbase / 'reports/v5_chosen.json').unlink()
        (rbase / 'reports/v5_chosen.json').symlink_to(ext_bad_json)
        with mock.patch.object(OB, 'ROOT', self.root):
            with self.assertRaises(ValueError):
                OB.run_stage('run_sym', 'select')
        # Registered trader with symlinked pref_model -> admit --with-invariants MUST NOT invoke invariants.main!
        OB.init_trader('mark_minervini', name='Minervini PrefSym', tier='A', root=self.root / 'pref_sym_root')
        pbase = self.root / 'pref_sym_root/studies/mark_minervini'
        (pbase / 'replicate.py').write_text("from studies.trader_replication import study\n", encoding='utf-8')
        (pbase / 'reports/V5_TWIN_CN.md').write_text('# report\n', encoding='utf-8')
        ext_pref = self.root / 'ext_pref_sym.json'
        ext_pref.write_text('{}', encoding='utf-8')
        (pbase / 'reports/v5_preference.json').symlink_to(ext_pref)
        pspec = json.loads((pbase / 'reports/v5_chosen.json').read_text(encoding='utf-8'))
        pspec['chosen_config']['pref_model'] = 'v5_preference.json'
        (pbase / 'reports/v5_chosen.json').write_text(json.dumps(pspec), encoding='utf-8')
        from studies.trader_replication import invariants as INV
        with mock.patch.object(INV, 'main', side_effect=AssertionError('must not invoke invariants on unsafe pref')) as m_inv:
            res_p = OB.admit_trader('mark_minervini', root=self.root / 'pref_sym_root', run_invariants=True)
        self.assertFalse(res_p['admissible'])
        self.assertFalse(res_p['checks']['pref_model_ok'])
        self.assertFalse(res_p['checks']['invariants_ok'])
        m_inv.assert_not_called()

        # 7) Shadowing replicate/ package (symlinked or real dir) alongside replicate.py MUST be rejected by
        #    admit_trader, fit_trader, SY.load_study, and compare.code_digest!
        OB.init_trader('shadow_bot', name='Shadow Bot', tier='A', root=self.root)
        shbase = self.root / 'studies/shadow_bot'
        (shbase / 'replicate.py').write_text(
            "from studies.trader_replication import study\nclass S(study.Study):\n    id = 'shadow_bot'\nSTUDY = S()\n",
            encoding='utf-8',
        )
        (shbase / 'reports/V5_TWIN_CN.md').write_text('# report\n', encoding='utf-8')
        shspec = json.loads((shbase / 'reports/v5_chosen.json').read_text(encoding='utf-8'))
        shspec['fit'] = {'start': '2024-01-02', 'end': '2025-12-31'}
        (shbase / 'reports/v5_chosen.json').write_text(json.dumps(shspec), encoding='utf-8')
        (shbase / 'replicate').mkdir()
        (shbase / 'replicate/__init__.py').write_text('STUDY = None\n', encoding='utf-8')
        a_sh = OB.admit_trader('shadow_bot', root=self.root)
        self.assertFalse(a_sh['admissible'])
        self.assertFalse(a_sh['checks']['has_replicate'])
        with self.assertRaises(ValueError):
            OB.fit_trader('shadow_bot', dry_run=True, root=self.root)
        with mock.patch.object(SY, 'ROOT', self.root):
            with self.assertRaises(ValueError):
                SY.load_study('shadow_bot')
        with mock.patch.object(compare, 'ROOT', self.root):
            with self.assertRaises(ValueError):
                compare.code_digest('shadow_bot')

    def test_load_study_always_executes_disk_py_source_ignoring_stale_pyc_even_with_same_mtime_and_size(self):
        import os
        import py_compile
        import sys
        from unittest import mock
        OB.init_trader('pyc_bot', name='Pyc Bot', tier='A', root=self.root)
        pbase = self.root / 'studies/pyc_bot'
        rep = pbase / 'replicate.py'
        old_src = (
            "from studies.trader_replication import study\n"
            "class S(study.Study):\n"
            "    id = 'pyc_bot'\n"
            "    marker = 'OLD_INPUT'\n"
            "STUDY = S()\n"
        )
        new_src = old_src.replace('OLD_INPUT', 'NEW_INPUT')
        self.assertEqual(len(old_src), len(new_src))
        rep.write_text(old_src, encoding='utf-8')
        st_old = rep.stat()
        py_compile.compile(str(rep), doraise=True)
        # Overwrite replicate.py with equal-length NEW_INPUT and preserve the EXACT mtime of OLD_INPUT!
        rep.write_text(new_src, encoding='utf-8')
        os.utime(rep, ns=(st_old.st_atime_ns, st_old.st_mtime_ns))
        for k in list(sys.modules):
            if k.startswith('studies.pyc_bot'):
                sys.modules.pop(k, None)
        try:
            with mock.patch.object(SY, 'ROOT', self.root):
                loaded = SY.load_study('pyc_bot')
            self.assertEqual(loaded.marker, 'NEW_INPUT')
            # Even if __pycache__ is a symlink to an external stale pyc directory, load_study STILL runs disk .py!
            ext_cache = self.root / 'ext_pycache'
            (pbase / '__pycache__').rename(ext_cache)
            (pbase / '__pycache__').symlink_to(ext_cache)
            sys.modules.pop('studies.pyc_bot.replicate', None)
            with mock.patch.object(SY, 'ROOT', self.root):
                loaded2 = SY.load_study('pyc_bot')
            self.assertEqual(loaded2.marker, 'NEW_INPUT')

            # Case B: Parent __init__.py imports from .replicate while external symlinked __pycache__ has OLD_INPUT.
            (pbase / '__init__.py').write_text("from .replicate import VALUE as PKG_VAL\n", encoding='utf-8')
            init_old_rep = (
                "from studies.trader_replication import study\n"
                "VALUE = 'OLD_INPUT'\n"
                "class S(study.Study):\n"
                "    id = 'pyc_bot'\n"
                "    @property\n"
                "    def marker(self):\n"
                "        import studies.pyc_bot as pkg\n"
                "        return pkg.PKG_VAL\n"
                "STUDY = S()\n"
            )
            init_new_rep = init_old_rep.replace('OLD_INPUT', 'NEW_INPUT')
            (pbase / '__pycache__').unlink()
            rep.write_text(init_old_rep, encoding='utf-8')
            st_b = rep.stat()
            py_compile.compile(str(rep), doraise=True)
            ext_cache2 = self.root / 'ext_pycache2'
            (pbase / '__pycache__').rename(ext_cache2)
            (pbase / '__pycache__').symlink_to(ext_cache2)
            rep.write_text(init_new_rep, encoding='utf-8')
            os.utime(rep, ns=(st_b.st_atime_ns, st_b.st_mtime_ns))
            for k in list(sys.modules):
                if k.startswith('studies.pyc_bot'):
                    sys.modules.pop(k, None)
            with mock.patch.object(SY, 'ROOT', self.root):
                loaded3 = SY.load_study('pyc_bot')
            self.assertEqual(loaded3.marker, 'NEW_INPUT')

            # Case C: Edit ONLY __init__.py after load_study already cached STUDY -> MUST reload __init__.py!
            (pbase / '__init__.py').write_text("PKG_VAL = 'INIT_V2'\n", encoding='utf-8')
            with mock.patch.object(SY, 'ROOT', self.root):
                loaded4 = SY.load_study('pyc_bot')
            self.assertEqual(loaded4.marker, 'INIT_V2')

            # Case D: Pre-imported module (no .pyc, no _load_key) followed by editing replicate.py -> MUST reload!
            (pbase / '__pycache__').unlink()
            (pbase / '__init__.py').unlink()
            rep.write_text(old_src, encoding='utf-8')
            import importlib.util
            for k in list(sys.modules):
                if k.startswith('studies.pyc_bot'):
                    sys.modules.pop(k, None)
            spec = importlib.util.spec_from_file_location('studies.pyc_bot.replicate', str(rep))
            pre_mod = importlib.util.module_from_spec(spec)
            sys.modules['studies.pyc_bot.replicate'] = pre_mod
            spec.loader.exec_module(pre_mod)
            self.assertEqual(pre_mod.STUDY.marker, 'OLD_INPUT')
            rep.write_text(new_src, encoding='utf-8')
            with mock.patch.object(SY, 'ROOT', self.root):
                loaded5 = SY.load_study('pyc_bot')
            self.assertEqual(loaded5.marker, 'NEW_INPUT')

            # Case E: Lazy `from .signals import INPUT` INSIDE fit() with symlinked external stale .pyc AND editing
            #         signals.py MUST update BOTH fit() output and compare.code_digest()!
            sig = pbase / 'signals.py'
            sig_old = "INPUT = 'OLD_INPUT'\n"
            sig_new = "INPUT = 'NEW_INPUT'\n"
            sig.write_text(sig_old, encoding='utf-8')
            st_sig = sig.stat()
            py_compile.compile(str(sig), doraise=True)
            ext_sig_cache = self.root / 'ext_sig_pycache'
            (pbase / '__pycache__').rename(ext_sig_cache)
            (pbase / '__pycache__').symlink_to(ext_sig_cache)
            sig.write_text(sig_new, encoding='utf-8')
            os.utime(sig, ns=(st_sig.st_atime_ns, st_sig.st_mtime_ns))
            rep.write_text(
                "from pathlib import Path\n"
                "from studies.trader_replication import study\n"
                "class S(study.Study):\n"
                "    id = 'pyc_bot'\n"
                "    root = Path(__file__).resolve().parent\n"
                "    def fit(self, write=False):\n"
                "        from .signals import INPUT\n"
                "        return {\n"
                "            'columns': ['adr'], 'unimodal': True,\n"
                "            'features': {'adr': {'cuts': [4.0], 'weights': [-0.5, 0.5]}},\n"
                "            'fit': {'start': '2024-01-02', 'end': '2025-12-31', 'panel_last_day': '2025-12-31',\n"
                "                    'bounded': True, 'data': 'a' * 32, 'trades': [INPUT]},\n"
                "        }\n"
                "STUDY = S()\n",
                encoding='utf-8',
            )
            pspec = json.loads((pbase / 'reports/v5_chosen.json').read_text(encoding='utf-8'))
            pspec['fit'] = {'start': '2024-01-02', 'end': '2025-12-31'}
            pspec['chosen_config']['pref_model'] = 'v5_preference.json'
            (pbase / 'reports/v5_chosen.json').write_text(json.dumps(pspec), encoding='utf-8')
            for k in list(sys.modules):
                if k.startswith('studies.pyc_bot'):
                    sys.modules.pop(k, None)
            fit_res1 = OB.fit_trader('pyc_bot', dry_run=True, root=self.root)
            self.assertEqual(fit_res1['fit']['trades'], ['NEW_INPUT'])
            with mock.patch.object(compare, 'ROOT', self.root):
                dig_v2 = compare.code_digest('pyc_bot')
            (pbase / '__pycache__').unlink()
            sig.write_text("INPUT = 'SOURCE_V3'\n", encoding='utf-8')
            fit_res2 = OB.fit_trader('pyc_bot', dry_run=True, root=self.root)
            self.assertEqual(fit_res2['fit']['trades'], ['SOURCE_V3'])
            with mock.patch.object(compare, 'ROOT', self.root):
                dig_v3 = compare.code_digest('pyc_bot')
            self.assertNotEqual(dig_v2, dig_v3)

            # Case F: Sourceless nested .pyc (no .py on disk!) MUST raise ModuleNotFoundError under source_only_trader.
            nested_pkg = pbase / 'helpers'
            nested_pkg.mkdir()
            (nested_pkg / '__init__.py').write_text('', encoding='utf-8')
            nested_py = nested_pkg / 'secret.py'
            nested_py.write_text("INPUT = 'CACHE_ONLY'\n", encoding='utf-8')
            py_compile.compile(str(nested_py), cfile=str(nested_pkg / 'secret.pyc'), doraise=True)
            nested_py.unlink()
            rep.write_text(
                "from pathlib import Path\n"
                "from studies.trader_replication import study\n"
                "class S(study.Study):\n"
                "    id = 'pyc_bot'\n"
                "    root = Path(__file__).resolve().parent\n"
                "    def fit(self, write=False):\n"
                "        from .helpers.secret import INPUT\n"
                "        return {'columns': ['adr'], 'unimodal': True,\n"
                "                'features': {'adr': {'cuts': [4.0], 'weights': [-0.5, 0.5]}},\n"
                "                'fit': {'start': '2024-01-02', 'end': '2025-12-31', 'panel_last_day': '2025-12-31',\n"
                "                        'bounded': True, 'data': 'a' * 32, 'trades': [INPUT]}}\n"
                "STUDY = S()\n",
                encoding='utf-8',
            )
            for k in list(sys.modules):
                if k.startswith('studies.pyc_bot'):
                    sys.modules.pop(k, None)
            with self.assertRaises(ModuleNotFoundError):
                OB.fit_trader('pyc_bot', dry_run=True, root=self.root)

            # Case G: Literal importlib.import_module('studies.pyc_bot.signals') is tracked by trader_module_closure
            #         & compare.code_digest AND blocked by admit_trader.
            sig.write_text("INPUT = 'OLD_INPUT'\n", encoding='utf-8')
            rep.write_text(
                "import importlib\n"
                "from studies.trader_replication import study\n"
                "class S(study.Study):\n"
                "    id = 'pyc_bot'\n"
                "    def fit(self, write=False):\n"
                "        m = importlib.import_module('studies.pyc_bot.signals')\n"
                "        return {'trades': [m.INPUT]}\n"
                "STUDY = S()\n",
                encoding='utf-8',
            )
            with mock.patch.object(compare, 'ROOT', self.root):
                d_im1 = compare.code_digest('pyc_bot')
                sig.write_text("INPUT = 'NEW_INPUT'\n", encoding='utf-8')
                d_im2 = compare.code_digest('pyc_bot')
            self.assertNotEqual(d_im1, d_im2)
            a_im = OB.admit_trader('pyc_bot', root=self.root)
            self.assertFalse(a_im['admissible'])
            self.assertTrue(any('import_module' in p for p in a_im['problems']))

            # Case H: runner.run(), compare.one(), twin_kit.replay() (incl. st.px()), and reused SY.System all
            #         ignore external symlinked stale .pyc AND immediately pick up edits to signals.py!
            from types import SimpleNamespace
            from studies.trader_replication import runner, system as Y, twin_kit as K
            import numpy as np
            sig.write_text("PICK = 0\nPX_MULT = 1.0\n", encoding='utf-8')
            st_r = sig.stat()
            py_compile.compile(str(sig), doraise=True)
            ext_rcache = self.root / 'ext_runner_pycache'
            (pbase / '__pycache__').rename(ext_rcache)
            (pbase / '__pycache__').symlink_to(ext_rcache)
            sig.write_text("PICK = 1\nPX_MULT = 1.1\n", encoding='utf-8')
            os.utime(sig, ns=(st_r.st_atime_ns, st_r.st_mtime_ns))
            rep.write_text(
                "from pathlib import Path\n"
                "import numpy as np\n"
                "from studies.trader_replication import study, system as Y\n"
                "class S(study.Study):\n"
                "    id = 'pyc_bot'\n"
                "    name = 'Pyc Bot'\n"
                "    home = ('us',)\n"
                "    root = Path(__file__).resolve().parent\n"
                "    def build(self, A, cfg, trace=None):\n"
                "        from .signals import PICK\n"
                "        entries = [[], [(0, PICK, 1, 10.0, 9.0, 't')], []]\n"
                "        return entries, Y.Rules(max_position=0.25, max_open=5, max_gross=1.0), np.ones((3, 3), bool), np.ones((3, 3), bool)\n"
                "    def px(self, A):\n"
                "        from .signals import PX_MULT\n"
                "        c = A['close'].copy()\n"
                "        c[-1] = c[-1] * PX_MULT\n"
                "        return dict(super().px(A), close=c)\n"
                "    def ema_inputs(self, A, pool, rules):\n"
                "        return {}\n"
                "    def market_gate(self, A, cfg):\n"
                "        return np.ones(len(A['days']), bool)\n"
                "    def fit(self, write=False):\n"
                "        from .signals import PICK\n"
                "        return {'columns': ['adr'], 'unimodal': True,\n"
                "                'features': {'adr': {'cuts': [4.0], 'weights': [-0.5, 0.5]}},\n"
                "                'fit': {'start': '2024-01-02', 'end': '2025-12-31', 'panel_last_day': '2025-12-31',\n"
                "                        'bounded': True, 'data': 'a' * 32, 'trades': [f'PICK_{PICK}']}}\n"
                "STUDY = S()\n",
                encoding='utf-8',
            )
            for k in list(sys.modules):
                if k.startswith('studies.pyc_bot'):
                    sys.modules.pop(k, None)
            days3 = np.array(['2024-01-02', '2024-01-03', '2024-01-04'])
            px3 = np.full((3, 3), 10.0)
            A_tiny = dict(days=days3, codes=np.array(['US.A', 'US.B', 'US.C']), market='us',
                          open=px3, high=px3 * 1.02, low=px3 * 0.98, close=px3, raw=px3,
                          to20=np.full((3, 3), 1e8), digest='d' * 32, F=SimpleNamespace(_c={}))
            with mock.patch.object(SY, 'ROOT', self.root), \
                    mock.patch.dict(SY.STRATEGY, {'pyc_bot': ('p', 'a', 'b', 'c', 'd')}):
                sys_obj = SY.System('pyc_bot', 'v5', 'research', lambda: (SY.load_study('pyc_bot'), {}),
                                    freeze='2024-01-04', markets=('us',), wrap=False)
                out_run = runner.run(sys_obj, 'us', mode='frozen', days=3, A=A_tiny, pending=False)
                self.assertEqual([b['code'] for b in out_run['buys']], ['US.B'])
                # twin_kit.replay() must also keep source_only_trader active through st.px()!
                rep_res = K.replay(sys_obj.study, {}, A_tiny, '2024-01-02', '2024-01-04')
                self.assertGreater(rep_res['curve'][-1], 1.002)
                # compare.one() must keep source_only_trader active through st.build() & st.px()!
                with mock.patch.object(compare, 'ROOT', self.root), \
                        mock.patch.object(compare.panels, 'WINDOW', ('2024-01-02', '2024-01-04')), \
                        mock.patch.object(compare.panels, 'pinned', return_value={'tag': 't', 'markets': {'us': 'd' * 32}}), \
                        mock.patch.object(compare.G, 'check_lookahead', return_value={'ok': True}), \
                        mock.patch.object(sys_obj.study, 'arrays', return_value=A_tiny):
                    cmp_res = compare.one('pyc_bot', sys_obj.study, {}, 'us', 'test', draws=1)
                self.assertIn('US.B', cmp_res['by_code'])
                # Edit signals.py to PICK = 2 (US.C) and REUSE the exact same sys_obj -> MUST buy US.C!
                (pbase / '__pycache__').unlink()
                sig.write_text("PICK = 2\nPX_MULT = 1.2\n", encoding='utf-8')
                out_reused = runner.run(sys_obj, 'us', mode='frozen', days=3, A=A_tiny, pending=False)
                self.assertEqual([b['code'] for b in out_reused['buys']], ['US.C'])
                fit_after = OB.fit_trader('pyc_bot', dry_run=True, root=self.root)
                self.assertEqual(fit_after['fit']['trades'], ['PICK_2'])

                # Case I: Module-level `from .signals import PICK` AND function-level `from . import signals` both
                #         refresh cleanly on a REUSED SY.System after signals.py changes!
                for style_src in (
                    "from pathlib import Path\nimport numpy as np\n"
                    "from studies.trader_replication import study, system as Y\n"
                    "from .signals import PICK\n"
                    "class S(study.Study):\n"
                    "    id = 'pyc_bot'\n    name = 'Pyc Bot'\n    root = Path(__file__).resolve().parent\n"
                    "    def build(self, A, cfg, trace=None):\n"
                    "        return [[], [(0, PICK, 1, 10.0, 9.0, 't')], []], Y.Rules(max_position=0.25, max_open=5, max_gross=1.0), np.ones((3, 3), bool), np.ones((3, 3), bool)\n"
                    "    def ema_inputs(self, A, pool, rules): return {}\n"
                    "    def market_gate(self, A, cfg): return np.ones(len(A['days']), bool)\n"
                    "STUDY = S()\n",
                    "from pathlib import Path\nimport numpy as np\n"
                    "from studies.trader_replication import study, system as Y\n"
                    "class S(study.Study):\n"
                    "    id = 'pyc_bot'\n    name = 'Pyc Bot'\n    root = Path(__file__).resolve().parent\n"
                    "    def build(self, A, cfg, trace=None):\n"
                    "        from . import signals\n"
                    "        return [[], [(0, signals.PICK, 1, 10.0, 9.0, 't')], []], Y.Rules(max_position=0.25, max_open=5, max_gross=1.0), np.ones((3, 3), bool), np.ones((3, 3), bool)\n"
                    "    def ema_inputs(self, A, pool, rules): return {}\n"
                    "    def market_gate(self, A, cfg): return np.ones(len(A['days']), bool)\n"
                    "STUDY = S()\n",
                ):
                    sig.write_text("PICK = 0\n", encoding='utf-8')
                    rep.write_text(style_src, encoding='utf-8')
                    reused_sys = SY.System('pyc_bot', 'v5', 'research', lambda: (SY.load_study('pyc_bot'), {}),
                                           freeze='2024-01-04', markets=('us',), wrap=False)
                    self.assertEqual([b['code'] for b in runner.run(reused_sys, 'us', mode='frozen', days=3, A=A_tiny, pending=False)['buys']], ['US.A'])
                    sig.write_text("PICK = 1\n", encoding='utf-8')
                    self.assertEqual([b['code'] for b in runner.run(reused_sys, 'us', mode='frozen', days=3, A=A_tiny, pending=False)['buys']], ['US.B'])

                # Case J: Direct twin_kit.fit() protects lazy `from .signals import SCALE` inside st.feature()!
                sig.write_text("SCALE = 1.0\n", encoding='utf-8')
                st_j = sig.stat()
                py_compile.compile(str(sig), doraise=True)
                ext_jcache = self.root / 'ext_j_pycache'
                (pbase / '__pycache__').rename(ext_jcache)
                (pbase / '__pycache__').symlink_to(ext_jcache)
                sig.write_text("SCALE = 2.0\n", encoding='utf-8')
                os.utime(sig, ns=(st_j.st_atime_ns, st_j.st_mtime_ns))
                rep.write_text(
                    "from pathlib import Path\nimport numpy as np\n"
                    "from studies.trader_replication import study\n"
                    "class S(study.Study):\n"
                    "    id = 'pyc_bot'\n    root = Path(__file__).resolve().parent\n"
                    "    def feature(self, A, name):\n"
                    "        from .signals import SCALE\n"
                    "        return A['base_feat'] * SCALE\n"
                    "STUDY = S()\n",
                    encoding='utf-8',
                )
                for k in list(sys.modules):
                    if k.startswith('studies.pyc_bot'):
                        sys.modules.pop(k, None)
                f_days = np.array(['2024-01-02', '2024-01-03'])
                f_codes = np.array([f'US.S{i}' for i in range(10)])
                f_vals = np.tile(np.arange(1.0, 11.0), (2, 1))
                f_A = dict(days=f_days, codes=f_codes, market='us', digest='d' * 32,
                           base_feat=f_vals, F=SimpleNamespace(c=np.ones((2, 10)), rank_pool=np.ones((2, 10), bool)))
                fake_loc = [(SimpleNamespace(id='T1'), 9, 1, 1, 1)]
                with mock.patch.object(K, 'ROOT', self.root), \
                        mock.patch.object(K, 'spec', return_value={'selection': ['2024-01-02', '2024-01-03'],
                                                                   'fit': {'start': '2024-01-02', 'end': '2024-01-03',
                                                                           'features': ['adr'], 'liquidity': ['adr', 0.0]},
                                                                   'chosen_config': {}}), \
                        mock.patch.object(K, 'panel', return_value=f_A), \
                        mock.patch.object(K, 'located', return_value=fake_loc):
                    j_model = K.fit('pyc_bot', write=False)
                # SCALE=2.0 doubles values [1..10] -> [2..20], so first quantile cut > 4.0 (SCALE=1.0 gives ~2.8)
                self.assertGreater(j_model['features']['adr']['cuts'][0], 4.0)

                # Case K: Holding a stale `st = SY.load_study(...)`, editing signals.py, then calling compare.one()
                #         MUST execute the fresh code (US.B, not US.A); deleting replicate.py MUST fail reused System!
                (pbase / '__pycache__').unlink()
                rep.write_text(
                    "from pathlib import Path\nimport numpy as np\n"
                    "from studies.trader_replication import panels, study, system as Y\n"
                    "from .signals import PICK\n"
                    "class S(study.Study):\n"
                    "    id = 'pyc_bot'\n    name = 'Pyc Bot'\n    home = ('us',)\n"
                    "    root = Path(__file__).resolve().parent\n"
                    "    def arrays(self, market, upto=None, mode=None): return panels.arrays(market, upto, mode)\n"
                    "    def build(self, A, cfg, trace=None):\n"
                    "        return [[], [(0, PICK, 1, 10.0, 9.0, 't')], []], Y.Rules(max_position=0.25, max_open=5, max_gross=1.0), np.ones((3, 3), bool), np.ones((3, 3), bool)\n"
                    "    def ema_inputs(self, A, pool, rules): return {}\n"
                    "    def market_gate(self, A, cfg): return np.ones(len(A['days']), bool)\n"
                    "STUDY = S()\n",
                    encoding='utf-8',
                )
                sig.write_text("PICK = 0\n", encoding='utf-8')
                stale_st = SY.load_study('pyc_bot')
                reused_del_sys = SY.System('pyc_bot', 'v5', 'research', lambda: (SY.load_study('pyc_bot'), {}),
                                           freeze='2024-01-04', markets=('us',), wrap=False)
                self.assertEqual([b['code'] for b in runner.run(reused_del_sys, 'us', mode='frozen', days=3, A=A_tiny, pending=False)['buys']], ['US.A'])
                sig.write_text("PICK = 1\n", encoding='utf-8')
                with mock.patch.object(compare, 'ROOT', self.root), \
                        mock.patch.object(compare.panels, 'WINDOW', ('2024-01-02', '2024-01-04')), \
                        mock.patch.object(compare.panels, 'arrays', return_value=A_tiny), \
                        mock.patch.object(compare.panels, 'pinned', return_value={'tag': 't', 'markets': {'us': 'd' * 32}}), \
                        mock.patch.object(compare.G, 'check_lookahead', return_value={'ok': True}):
                    cmp_fresh = compare.one('pyc_bot', stale_st, {}, 'us', 'test', draws=1)
                self.assertIn('US.B', cmp_fresh['by_code'])
                self.assertNotIn('US.A', cmp_fresh['by_code'])
                # Delete replicate.py -> reusing reused_del_sys MUST raise FileNotFoundError (never trade stale code!)
                rep.unlink()
                with self.assertRaises(FileNotFoundError):
                    runner.run(reused_del_sys, 'us', mode='frozen', days=3, A=A_tiny, pending=False)

                # Case L: Study class defined in helper module `implementation.py` (instantiated in replicate.py)
                #         works cleanly in compare.one() / twin_kit.replay(), AND twin_kit.lookahead() catches newly
                #         introduced lookahead even when called with a stale Study object!
                impl = pbase / 'implementation.py'
                impl.write_text(
                    "from pathlib import Path\nimport numpy as np\n"
                    "from studies.trader_replication import panels, study, system as Y\n"
                    "LEAK = False\n"
                    "class Impl(study.Study):\n"
                    "    id = 'pyc_bot'\n    name = 'Pyc Bot'\n    home = ('us',)\n"
                    "    root = Path(__file__).resolve().parent\n"
                    "    def arrays(self, market, upto=None, mode=None): return panels.arrays(market, upto, mode)\n"
                    "    def build(self, A, cfg, trace=None):\n"
                    "        pick = 1 if (LEAK and len(A['days']) > 2) else 0\n"
                    "        entries = [[(0, pick, 1, 10.0, 9.0, 't')]] + [[] for _ in range(len(A['days']) - 1)]\n"
                    "        return entries, Y.Rules(max_position=0.25, max_open=5, max_gross=1.0), np.ones((len(A['days']), 3), bool), np.ones((len(A['days']), 3), bool)\n"
                    "    def ema_inputs(self, A, pool, rules): return {}\n"
                    "    def market_gate(self, A, cfg): return np.ones(len(A['days']), bool)\n",
                    encoding='utf-8',
                )
                rep.write_text("from .implementation import Impl\nSTUDY = Impl()\n", encoding='utf-8')
                for k in list(sys.modules):
                    if k.startswith('studies.pyc_bot'):
                        sys.modules.pop(k, None)
                impl_st = SY.load_study('pyc_bot')
                # Unchanged helper-class study MUST succeed in twin_kit.replay() & compare.one() without AttributeError!
                self.assertEqual(len(K.replay(impl_st, {}, A_tiny, '2024-01-02', '2024-01-04')['trades']), 1)
                with mock.patch.object(compare, 'ROOT', self.root), \
                        mock.patch.object(compare.panels, 'WINDOW', ('2024-01-02', '2024-01-04')), \
                        mock.patch.object(compare.panels, 'arrays', return_value=A_tiny), \
                        mock.patch.object(compare.panels, 'pinned', return_value={'tag': 't', 'markets': {'us': 'd' * 32}}), \
                        mock.patch.object(compare.G, 'check_lookahead', return_value={'ok': True}):
                    cmp_impl = compare.one('pyc_bot', impl_st, {}, 'us', 'test', draws=1)
                self.assertIn('US.A', cmp_impl['by_code'])
                # Introduce lookahead in implementation.py, then call twin_kit.lookahead() with STALE impl_st -> ok=False!
                impl.write_text(impl.read_text(encoding='utf-8').replace('LEAK = False', 'LEAK = True'), encoding='utf-8')
                def _cut_panel(market='us', mode='frozen', upto=None):
                    n = 2 if upto == '2024-01-03' else 3
                    return dict(days=days3[:n], codes=A_tiny['codes'], open=px3[:n], high=px3[:n] * 1.02,
                                low=px3[:n] * 0.98, close=px3[:n], F=SimpleNamespace(_c={}))
                with mock.patch.object(K, 'panel', side_effect=_cut_panel):
                    la = K.lookahead(impl_st, {}, '2024-01-03')
                self.assertFalse(la['ok'])
                self.assertTrue(any('2024-01-02' in d for d in la['diff']))

                # Case M: gate.check_lookahead() catches lookahead introduced ONLY in arrays() on a stale Study,
                #         AND load_study(..., root=root_b) preserves root_b during twin_kit.replay() even when SY.ROOT=root_a!
                from studies.trader_replication import gate as G
                impl.write_text(
                    "from pathlib import Path\nimport numpy as np\n"
                    "from studies.trader_replication import study, system as Y\n"
                    "ARR_LEAK = False\n"
                    "class Impl(study.Study):\n"
                    "    id = 'pyc_bot'\n    name = 'Pyc Bot'\n    home = ('us',)\n"
                    "    root = Path(__file__).resolve().parent\n"
                    "    def arrays(self, market, upto=None, mode=None):\n"
                    "        days = np.array(['2024-01-02', '2024-01-03', '2024-01-04'])\n"
                    "        n = 2 if upto == '2024-01-03' else 3\n"
                    "        px = np.full((n, 3), 10.0)\n"
                    "        pick = 1 if (ARR_LEAK and n > 2) else 0\n"
                    "        return dict(days=days[:n], codes=np.array(['US.A', 'US.B', 'US.C']), open=px, high=px*1.02, low=px*0.98, close=px, pick=pick)\n"
                    "    def build(self, A, cfg, trace=None):\n"
                    "        entries = [[(0, A['pick'], 1, 10.0, 9.0, 't')]] + [[] for _ in range(len(A['days']) - 1)]\n"
                    "        return entries, Y.Rules(max_position=0.25, max_open=5, max_gross=1.0), np.ones((len(A['days']), 3), bool), np.ones((len(A['days']), 3), bool)\n"
                    "    def ema_inputs(self, A, pool, rules): return {}\n",
                    encoding='utf-8',
                )
                stale_arr_st = SY.load_study('pyc_bot')
                impl.write_text(impl.read_text(encoding='utf-8').replace('ARR_LEAK = False', 'ARR_LEAK = True'), encoding='utf-8')
                cla = G.check_lookahead(stale_arr_st, {}, 'us', cuts=('2024-01-03',))
                self.assertFalse(cla['ok'])
                self.assertTrue(any('2024-01-02' in d for d in cla['cuts'][0]['diff']))

                # Explicit alternate checkout root_b must stay bound to root_b through twin_kit.replay()
                root_b = self.root / 'alt_checkout_b'
                OB.init_trader('pyc_bot', name='Pyc Bot B', tier='A', root=root_b)
                (root_b / 'studies/pyc_bot/replicate.py').write_text(
                    "from pathlib import Path\nimport numpy as np\n"
                    "from studies.trader_replication import study, system as Y\n"
                    "class SB(study.Study):\n"
                    "    id = 'pyc_bot'\n    name = 'Pyc Bot B'\n    root = Path(__file__).resolve().parent\n"
                    "    def build(self, A, cfg, trace=None):\n"
                    "        return [[], [(0, 1, 1, 10.0, 9.0, 't')], []], Y.Rules(max_position=0.25, max_open=5, max_gross=1.0), np.ones((3, 3), bool), np.ones((3, 3), bool)\n"
                    "    def ema_inputs(self, A, pool, rules): return {}\n"
                    "STUDY = SB()\n",
                    encoding='utf-8',
                )
                st_b = SY.load_study('pyc_bot', root=root_b)
                run_b = K.replay(st_b, {}, A_tiny, '2024-01-02', '2024-01-04')
                self.assertEqual([t['code'] for t in run_b['trades']], ['US.B'])

                # Case N: (1) gate.check_lookahead ignores stale pre-computed `full` BOTH on stale Study AND on an
                #             already-refreshed Study; (2) compare.code_digest ALWAYS hashes active shared engine (not
                #             an unexecuted system.py in root_b) and refuses cross-checkout records even if byte-identical!
                impl.write_text(impl.read_text(encoding='utf-8').replace('ARR_LEAK = True', 'ARR_LEAK = False'), encoding='utf-8')
                st_clean = SY.load_study('pyc_bot')
                stale_full = st_clean.arrays('us')
                impl.write_text(impl.read_text(encoding='utf-8').replace('ARR_LEAK = False', 'ARR_LEAK = True'), encoding='utf-8')
                cla_stale_full = G.check_lookahead(st_clean, {}, 'us', full=stale_full, cuts=('2024-01-03',))
                self.assertFalse(cla_stale_full['ok'])
                self.assertTrue(any('2024-01-02' in d for d in cla_stale_full['cuts'][0]['diff']))
                # Even if the caller pre-refreshes the Study BEFORE calling check_lookahead with stale_full!
                st_already_fresh = SY.load_study('pyc_bot')
                cla_fresh_stale_full = G.check_lookahead(st_already_fresh, {}, 'us', full=stale_full, cuts=('2024-01-03',))
                self.assertFalse(cla_fresh_stale_full['ok'])
                self.assertTrue(any('2024-01-02' in d for d in cla_fresh_stale_full['cuts'][0]['diff']))

                # Unexecuted system.py inside root_b MUST NOT change code_digest; byte-identical trader copy in root_b
                # MUST STILL be distinguished from default checkout by code_digest & runner.reference!
                fake_shared_b = root_b / 'studies/trader_replication/system.py'
                fake_shared_b.parent.mkdir(parents=True, exist_ok=True)
                fake_shared_b.write_text('raise RuntimeError("never executed")\n', encoding='utf-8')
                with mock.patch.object(compare, 'ROOT', self.root):
                    d_b_before = compare.code_digest('pyc_bot', root=root_b)
                    fake_shared_b.write_text('raise RuntimeError("still never executed v2")\n', encoding='utf-8')
                    d_b_after = compare.code_digest('pyc_bot', root=root_b)
                    self.assertEqual(d_b_before, d_b_after)
                    # Byte-for-byte identical trader replicate.py in root_b vs self.root MUST still differ in digest!
                    root_c = self.root / 'verbatim_copy_c'
                    OB.init_trader('pyc_bot', name='Pyc Bot', tier='A', root=root_c)
                    (root_c / 'studies/pyc_bot/replicate.py').write_text(rep.read_text(encoding='utf-8'), encoding='utf-8')
                    (root_c / 'studies/pyc_bot/implementation.py').write_text(impl.read_text(encoding='utf-8'), encoding='utf-8')
                    d_root_a = compare.code_digest('pyc_bot', root=self.root)
                    d_root_c = compare.code_digest('pyc_bot', root=root_c)
                    self.assertNotEqual(d_root_a, d_root_c)
                    # Alternate entry module `alternate.py` in same checkout
                    alt_mod = root_b / 'studies/pyc_bot/alternate.py'
                    alt_mod.write_text((root_b / 'studies/pyc_bot/replicate.py').read_text(encoding='utf-8'), encoding='utf-8')
                    d_alt1 = compare.code_digest('pyc_bot', entry_module='alternate', root=root_b)
                    alt_mod.write_text(alt_mod.read_text(encoding='utf-8').replace('(0, 1, 1', '(0, 0, 1'), encoding='utf-8')
                    d_alt2 = compare.code_digest('pyc_bot', entry_module='alternate', root=root_b)
                    self.assertNotEqual(d_alt1, d_alt2)
                    # Default checkout runner.reference MUST reject a verbatim-copy root_c compare.json row!
                    cmp_x = self.root / 'cmp_cross.json'
                    cmp_x.write_text(json.dumps({
                        'pyc_bot': {'markets': {'us': {'run': {
                            'config_digest': compare.config_digest({}),
                            'code_digest': d_root_c,
                        }}}}
                    }), encoding='utf-8')
                    sys_default = SimpleNamespace(id='pyc_bot', trader='pyc_bot', config={}, comparison=cmp_x,
                                                  study=SY.load_study('pyc_bot'))
                    self.assertIsNone(runner.reference(sys_default, 'us'))

                # Case O: (1) study_load_key(old_st) stays bound to old_st even after reload, so tagging stale_full
                #             with study_load_key(old_st) STILL catches lookahead; (2) mutating a shared engine file
                #             after import raises RuntimeError instead of emitting a mismatched digest!
                impl.write_text(impl.read_text(encoding='utf-8').replace('ARR_LEAK = True', 'ARR_LEAK = False'), encoding='utf-8')
                st_old_o = SY.load_study('pyc_bot')
                full_old_o = st_old_o.arrays('us')
                impl.write_text(impl.read_text(encoding='utf-8').replace('ARR_LEAK = False', 'ARR_LEAK = True'), encoding='utf-8')
                st_new_o = SY.load_study('pyc_bot')
                self.assertNotEqual(SY.study_load_key(st_old_o), SY.study_load_key(st_new_o))
                tagged_old = dict(full_old_o, _study_load_key=SY.study_load_key(st_old_o))
                cla_o = G.check_lookahead(st_new_o, {}, 'us', full=tagged_old, cuts=('2024-01-03',))
                self.assertFalse(cla_o['ok'])
                self.assertTrue(any('2024-01-02' in d for d in cla_o['cuts'][0]['diff']))

                # Simulate shared engine file changing on disk after process import -> code_digest MUST raise!
                fake_snap = dict(compare._LOADED_SHARED_SNAPSHOT)
                first_k = next(iter(fake_snap))
                fake_snap[first_k] = '0' * 64
                with mock.patch.object(compare, '_LOADED_SHARED_SNAPSHOT', fake_snap):
                    with self.assertRaisesRegex(RuntimeError, 'changed on disk since process import'):
                        compare.code_digest('martin_luk')
        finally:
            for k in list(sys.modules):
                if k.startswith('studies.pyc_bot'):
                    sys.modules.pop(k, None)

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
        from studies.trader_replication import shorts, twin_kit as K, twin_review as R
        with mock.patch.object(K, 'final', return_value={'ok': True}) as m_final:
            OB.run_stage('mark_minervini', 'prefix')
            m_final.assert_called_once_with('mark_minervini', stages=('prefix',))
        with mock.patch.object(K, 'legacy', return_value=('st', 'cfg')) as m_leg:
            self.assertEqual(R.legacy('martin_luk', {'legacy': 'martin_luk_r74'}), ('st', 'cfg'))
            m_leg.assert_called_once()
        # Exposure audit must preserve the LongShort wrapper for registered Tier A long-short systems.
        self.assertIsInstance(R.study('christian_flanders', K.spec('christian_flanders')), shorts.LongShort)
        self.assertNotIsInstance(R.study('evan_medeiros', K.spec('evan_medeiros')), shorts.LongShort)

    def test_init_trader_rejects_symlinked_trader_or_studies_dir(self):
        outside = self.root / 'outside_escape'
        outside.mkdir()
        studies_dir = self.root / 'studies'
        studies_dir.mkdir(parents=True, exist_ok=True)
        (studies_dir / 'sym_escape').symlink_to(outside)
        for force in (False, True):
            with self.assertRaisesRegex(ValueError, 'symlink'):
                OB.init_trader('sym_escape', name='Sym Escape', tier='B-rule', root=self.root, force=force)
        self.assertEqual(list(outside.iterdir()), [])
        # Also reject when studies/ itself is a symlink.
        alt_root = self.root / 'alt_root'
        alt_root.mkdir()
        (alt_root / 'studies').symlink_to(outside)
        with self.assertRaisesRegex(ValueError, 'symlink'):
            OB.init_trader('sym_sub', name='Sym Sub', tier='B-rule', root=alt_root)
        self.assertEqual(list(outside.iterdir()), [])

    def test_longshort_wrapped_systems_origin_load_key_and_runner_reference(self):
        from studies.trader_replication import runner, shorts
        for tid in ('mark_minervini', 'christian_flanders', 'qullamaggie', 'oliver_kell', 'clement_ang', 'marios_stamatoudis'):
            reg = SY.get(tid)
            st = reg.study
            self.assertIsInstance(st, shorts.LongShort, tid)
            orig = SY.study_origin(st)
            self.assertEqual(orig[0], tid)
            self.assertIsNotNone(SY.study_load_key(st))
            fresh = SY.ensure_fresh_study(st)
            self.assertIsInstance(fresh, shorts.LongShort)
            # runner.reference must never raise AttributeError on wrapped LongShort board systems.
            runner.reference(reg, 'us')

    def test_cold_start_stale_shared_pyc_same_len_mtime_is_rejected_by_code_digest(self):
        import os
        import py_compile
        import shutil
        import subprocess
        import sys
        # Copy the real shared tree into a temporary checkout, compile stale system.pyc,
        # then overwrite system.py with equal length & identical mtime; python -B must reject code_digest!
        repo_root = Path(__file__).resolve().parents[3]
        iso = self.root / 'iso_pyc_checkout'
        for rel in ('studies/__init__.py', 'studies/trader_replication', 'studies/trader_data',
                    'studies/trader_screens', 'studies/trend_breakout'):
            src = repo_root / rel
            dst = iso / rel
            if not src.exists():
                continue
            if src.is_dir():
                shutil.copytree(src, dst, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', 'tests', 'reports'))
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        sys_py = iso / 'studies/trader_replication/system.py'
        orig_txt = sys_py.read_text(encoding='utf-8')
        # Add a tiny marker constant of fixed length, compile to .pyc, then mutate same-length with preserved mtime.
        marker_v1 = '\n_STALE_PYC_TEST_VAL = 111111\n'
        marker_v2 = '\n_STALE_PYC_TEST_VAL = 222222\n'
        sys_py.write_text(orig_txt + marker_v1, encoding='utf-8')
        pyc_path = Path(py_compile.compile(str(sys_py), doraise=True))
        st_before = sys_py.stat()
        sys_py.write_text(orig_txt + marker_v2, encoding='utf-8')
        os.utime(sys_py, (st_before.st_atime, st_before.st_mtime))
        self.assertEqual(sys_py.stat().st_size, st_before.st_size)
        env = dict(os.environ, PYTHONPATH=str(iso), OPENBLAS_NUM_THREADS='1', PYTHONUTF8='1')
        probe = (
            "from studies.trader_replication import compare, system; "
            "assert system._STALE_PYC_TEST_VAL == 111111; "
            "compare.code_digest()"
        )
        proc = subprocess.run([sys.executable, '-B', '-c', probe], cwd=str(iso), env=env,
                              capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('RuntimeError', proc.stderr)
        self.assertIn('stale shared bytecode cache', proc.stderr)
        # Removing stale __pycache__ allows cold-start python -B to execute v2 and compute code_digest cleanly.
        pyc_path.unlink()
        probe_ok = (
            "from studies.trader_replication import compare, system; "
            "assert system._STALE_PYC_TEST_VAL == 222222; "
            "assert len(compare.code_digest()) == 64"
        )
        proc_ok = subprocess.run([sys.executable, '-B', '-c', probe_ok], cwd=str(iso), env=env,
                                 capture_output=True, text=True)
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)
        # Round-23 regression: import system.py first (no .pyc), mutate Rules.buy_cost on disk, then import compare.
        # code_digest() MUST raise RuntimeError instead of signing the new disk source for the old in-memory Rules!
        probe_dc = (
            "from pathlib import Path; "
            "from studies.trader_replication import system; "
            "assert system.Rules().buy_cost == 0.0005; "
            "p = Path('studies/trader_replication/system.py'); "
            "txt = p.read_text(encoding='utf-8'); "
            "assert 'buy_cost: float = .0005' in txt or 'buy_cost: float = 0.0005' in txt; "
            "p.write_text(txt.replace('buy_cost: float = .0005', 'buy_cost: float = .0015').replace('buy_cost: float = 0.0005', 'buy_cost: float = 0.0015'), encoding='utf-8'); "
            "from studies.trader_replication import compare; "
            "compare.code_digest()"
        )
        proc_dc = subprocess.run([sys.executable, '-B', '-c', probe_dc], cwd=str(iso), env=env,
                                 capture_output=True, text=True)
        self.assertNotEqual(proc_dc.returncode, 0, proc_dc.stdout + proc_dc.stderr)
        self.assertIn('RuntimeError', proc_dc.stderr)
        # Round-24 regressions: mutating dict (study.COSTS) or MappingProxyType (hard_lines.WIN_RATE_EXCEPTIONS)
        # on disk AFTER importing those modules and BEFORE importing compare MUST be rejected by code_digest().
        sys_py.write_text(orig_txt + marker_v2, encoding='utf-8')
        probe_costs = (
            "from pathlib import Path; "
            "from studies.trader_replication import study; "
            "p = Path('studies/trader_replication/study.py'); "
            "txt = p.read_text(encoding='utf-8'); "
            "assert '.0005' in txt; "
            "p.write_text(txt.replace('.0005', '.0015', 1), encoding='utf-8'); "
            "from studies.trader_replication import compare; "
            "compare.code_digest()"
        )
        proc_costs = subprocess.run([sys.executable, '-B', '-c', probe_costs], cwd=str(iso), env=env,
                                    capture_output=True, text=True)
        self.assertNotEqual(proc_costs.returncode, 0, proc_costs.stdout + proc_costs.stderr)
        self.assertIn('RuntimeError', proc_costs.stderr)
        # Restore study.py and test MappingProxyType in contract/hard_lines.py
        shutil.copy2(repo_root / 'studies/trader_replication/study.py', iso / 'studies/trader_replication/study.py')
        probe_hl = (
            "from pathlib import Path; "
            "from studies.trader_replication.contract import hard_lines; "
            "assert hard_lines.win_rate_limit('mark_minervini') == 0.55; "
            "p = Path('studies/trader_replication/contract/hard_lines.py'); "
            "txt = p.read_text(encoding='utf-8'); "
            "assert '.55' in txt; "
            "p.write_text(txt.replace('.55', '.35', 1), encoding='utf-8'); "
            "from studies.trader_replication import compare; "
            "compare.code_digest()"
        )
        proc_hl = subprocess.run([sys.executable, '-B', '-c', probe_hl], cwd=str(iso), env=env,
                                 capture_output=True, text=True)
        self.assertNotEqual(proc_hl.returncode, 0, proc_hl.stdout + proc_hl.stderr)
        self.assertIn('RuntimeError', proc_hl.stderr)
        # Round-25 regressions: removing a loaded shared source file (study.py or trend_breakout/panel.py) on disk
        # AFTER importing it and BEFORE importing compare MUST cause code_digest() to raise RuntimeError.
        shutil.copy2(repo_root / 'studies/trader_replication/contract/hard_lines.py',
                     iso / 'studies/trader_replication/contract/hard_lines.py')
        probe_del = (
            "from pathlib import Path; "
            "from studies.trader_replication import study; "
            "Path('studies/trader_replication/study.py').unlink(); "
            "from studies.trader_replication import compare; "
            "compare.code_digest()"
        )
        proc_del = subprocess.run([sys.executable, '-B', '-c', probe_del], cwd=str(iso), env=env,
                                  capture_output=True, text=True)
        self.assertNotEqual(proc_del.returncode, 0, proc_del.stdout + proc_del.stderr)
        self.assertIn('RuntimeError', proc_del.stderr)
        shutil.copy2(repo_root / 'studies/trader_replication/study.py', iso / 'studies/trader_replication/study.py')
        probe_del_tb = (
            "from pathlib import Path; "
            "from studies.trend_breakout import panel; "
            "Path('studies/trend_breakout/panel.py').unlink(); "
            "from studies.trader_replication import compare; "
            "compare.code_digest()"
        )
        proc_del_tb = subprocess.run([sys.executable, '-B', '-c', probe_del_tb], cwd=str(iso), env=env,
                                     capture_output=True, text=True)
        self.assertNotEqual(proc_del_tb.returncode, 0, proc_del_tb.stdout + proc_del_tb.stderr)
        self.assertIn('RuntimeError', proc_del_tb.stderr)
        shutil.copy2(repo_root / 'studies/trend_breakout/panel.py', iso / 'studies/trend_breakout/panel.py')
        probe_del_glob = (
            "from pathlib import Path; "
            "from studies.trader_replication.contract import hard_lines; "
            "Path('studies/trader_replication/contract/hard_lines.py').unlink(); "
            "from studies.trader_replication import compare; "
            "compare.code_digest()"
        )
        proc_del_glob = subprocess.run([sys.executable, '-B', '-c', probe_del_glob], cwd=str(iso), env=env,
                                       capture_output=True, text=True)
        self.assertNotEqual(proc_del_glob.returncode, 0, proc_del_glob.stdout + proc_del_glob.stderr)
        self.assertIn('RuntimeError', proc_del_glob.stderr)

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
                # Bracketed filenames like model[1].json must be hashed literally, never as glob patterns.
                bracket = root / 'studies/demo/reports/model[1].json'
                bracket.write_text('{"w":[1]}\n', encoding='utf-8')
                b1 = compare.code_digest('demo', pref_model='model[1].json')
                bracket.write_text('{"w":[2]}\n', encoding='utf-8')
                b2 = compare.code_digest('demo', pref_model='model[1].json')
            self.assertNotEqual(before, after)
            self.assertNotEqual(b1, b2)


if __name__ == '__main__':
    unittest.main()
