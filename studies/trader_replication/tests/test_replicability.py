"""The replicability gate: the real inventory passes, and each rule of it can fail."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from studies.trader_replication import replicability as G, systems as SY
from studies.trader_replication.contract import Timing, profile

WAVE_A = {'martin_luk', 'mark_minervini', 'christian_flanders', 'qullamaggie', 'oliver_kell', 'clement_ang',
          'marios_stamatoudis'}


class Inventory(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = G.collect('frozen')                # frozen: the pinned digest, no bar is read

    def test_the_real_inventory_passes(self):
        self.assertEqual(self.result['problems'], [])
        self.assertTrue(self.result['ok'])
        self.assertEqual(len(self.result['traders']), 16)
        self.assertEqual(self.result['profiles'], dict(found=15, loaded=15))
        self.assertEqual(sum(self.result['tiers'].values()), 16)
        self.assertEqual({r['id'] for r in self.result['traders'] if r['wave'] == 'A'}, WAVE_A)

    def test_every_profile_has_a_tier_and_iso_eras(self):
        for path in G.profile_paths():
            p = profile.load(path.parent.parent.name)
            self.assertIn(p['replicability_tier'], profile.TIERS, path)
            self.assertTrue(p['eras'], path)
            for era in p['eras']:
                self.assertEqual(profile.period_problems(era['id'], era['period']), [])

    def test_tier_c_is_the_negative_control_and_is_never_registered(self):
        tier_c = {r['id'] for r in self.result['traders'] if r['tier'] == 'C'}
        self.assertEqual(tier_c, {'sam_miesse', 'karl_domm', 'david_trullas'})
        self.assertFalse(tier_c & {x.trader or x.id for x in SY.board(versions=True)})

    def test_every_us_board_system_is_causal(self):
        rows = self.result['board']['rows']
        self.assertEqual([r['id'] for r in rows], [x.id for x in SY.board('us')])
        self.assertEqual([r['id'] for r in rows if r['timing_problems']], [])

    def test_live_manifests_are_causal(self):
        from studies import trader_data as TD

        # The manifest only needs a dataset identity. This check stays offline.
        with patch.object(TD, 'dataset', return_value=NS(digest=lambda: 'fixture')):
            for x in SY.board('us'):
                self.assertEqual(G.timing_problems(x, 'live'), [], x.id)

    def test_cli_prints_markdown_and_json(self):
        for fmt in ('md', 'json'):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(G.main(['--format', fmt, '--mode', 'frozen']), 0)
            if fmt == 'json':
                self.assertTrue(json.loads(out.getvalue())['ok'])
            else:
                self.assertIn('16-Trader Replicability & Master Gap Matrix', out.getvalue())


class Rules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for doc in G.DOCS:
            (self.root / doc).parent.mkdir(parents=True, exist_ok=True)
            (self.root / doc).write_text('`someone`', encoding='utf-8')

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, tier='B-rule', report=True, eras=True, **changes):
        p = dict(trader='someone', version='P1', updated='2026-11-22', instrument=dict(own='stock', replicated_as='stock'),
                 sources={}, versions={}, scoring={}, targets={}, mechanisms=[], replicability_tier=tier, **changes)
        if eras:
            p['eras'] = [dict(id='e', period=['2024-01-01', '2025-12-31'], summary='s',
                              evidence=[dict(kind='quote', ref='RULES')])]
        base = self.root / 'studies' / 'someone'
        (base / 'notes').mkdir(parents=True, exist_ok=True)
        (base / 'notes' / 'TRADER_PROFILE.json').write_text(json.dumps(p), encoding='utf-8')
        if report:
            (base / 'reports').mkdir(exist_ok=True)
            (base / 'reports' / 'V5_TWIN_CN.md').write_text('report', encoding='utf-8')

    def system(self, tier='B-rule', timing=None, config=None, id_='someone'):
        timing = timing or Timing('prior_close', 'prior_close', 'open')
        return NS(id=id_, trader='', version='v', status='research', instrument='stock', replicability_tier=tier,
                  era='', config=config or {}, manifest=lambda *a, **k: NS(timing=timing))

    def check(self, board=(), registered=None, wave='B'):
        inventory = (G.Trader('someone', wave, 'm', 'g'),)
        return G.collect('frozen', self.root, inventory, list(board),
                         list(board if registered is None else registered))['problems']

    def test_a_clean_case_passes(self):
        self.add()
        self.assertEqual(self.check([self.system()]), [])

    def test_portable_system_checks_the_effective_market_configuration(self):
        self.add()
        x = self.system()
        x.markets = ('us', 'hk')
        x.config_for = lambda market: {'pool': {'skip': ['HK.00700']}} if market == 'hk' else x.config
        self.assertTrue(any('someone/hk: configuration' in p and 'HK.00700' in p
                            for p in self.check([x])))

    def test_nested_market_overrides_preserve_siblings_and_us_config(self):
        config = {'rule_opts': {'max_open': 10, 'exposure': {'index': 'ema', 'levels': [1, 2]}}}
        overrides = {'hk': {'rule_opts': {'exposure': {'levels': [3]}}}}
        system = SY.System('', 'test', 'research', lambda: (object(), config, overrides), wrap=False)
        local = system.config_for('hk')
        self.assertEqual(local['rule_opts'], {'max_open': 10, 'exposure': {'index': 'ema', 'levels': [3]}})
        local['rule_opts']['exposure']['levels'].append(4)
        self.assertEqual(system.config_for('us')['rule_opts']['exposure']['levels'], [1, 2])
        self.assertEqual(system.config_for('hk')['rule_opts']['exposure']['levels'], [3])

    def test_tier_c_on_the_board_or_in_versions_fails(self):
        self.add('C')
        x = self.system('C')
        self.assertTrue(any('Tier C trader is registered' in p for p in self.check([x])))
        self.assertTrue(any('Tier C trader is registered' in p for p in self.check([], [x])))

    def test_timing_tier_doc_and_hindsight_failures_are_seen(self):
        self.add()
        for system, words in ((self.system(timing=Timing('close', 'close', 'close', 'preclose')), 'ranking read'),
                              (self.system('A'), 'registered as tier'),
                              (self.system(config=dict(his_roll=180)), 'his own list'),
                              (self.system(config=dict(pool=dict(skip=['US.TSLA']))), "'US.TSLA'"),
                              (self.system(config=dict(skip_day='2026-11-24')), "'2026-11-24'"),
                              (self.system(config=dict(skip_dates={'2026-11-24': True})), "key '2026-11-24'"),
                              (self.system(config=dict(pool=dict(skip=['TSLA']))), "'TSLA'"),
                              (self.system(id_='stranger'), 'not in the inventory')):
            self.assertTrue(any(words in p for p in self.check([system])), words)

    def test_a_date_or_a_ticker_as_a_key_is_seen(self):
        for cfg in ({'skip_dates': {'2026-11-24': True}}, {'size': {'US.TSLA': .5}}, {'2026-11-24': 0},
                    {'pool': {'skip': {'TSLA': True}}}):
            self.assertEqual(len(G.hardcoded(cfg)), 1, cfg)

    def test_a_bare_ticker_is_seen_under_every_key_that_picks_names(self):
        for key in ('skip', 'exclude', 'only', 'whitelist', 'blacklist', 'symbols', 'tickers', 'skip_symbols',
                    'pool.exclude', 'Only'):
            for value in (['TSLA'], ('BRK.B',), {'F'}, 'GOOGL', ['00700'], [['NVDA']]):
                self.assertEqual(len(G.hardcoded({'pool': {key: value}})), 1, (key, value))

    def test_what_is_not_a_name_passes(self):
        for cfg in (dict(sides=['long', 'short'], priority='hv'), dict(only=['long']), dict(skip=[2, 3], exclude=False),
                    dict(setups=['EP', 'VCP']), dict(commonly='A', max_new_long=3), dict(start=SY.START)):
            self.assertEqual(G.hardcoded(cfg), [], cfg)

    def test_an_active_profile_mechanism_cannot_hide_one(self):
        self.add()
        path = self.root / 'studies' / 'someone' / 'notes' / 'TRADER_PROFILE.json'
        p = json.loads(path.read_text(encoding='utf-8'))
        m = dict(id='m', layer='pool', rule='r', status='active', evidence=[dict(kind='quote', ref='RULES')],
                 params={'pool.skip': ['TSLA']})
        path.write_text(json.dumps(dict(p, mechanisms=[m])), encoding='utf-8')
        self.assertTrue(any("'TSLA'" in x for x in self.check()), self.check())

    def test_profile_and_report_coverage(self):
        self.assertTrue(any('no valid TRADER_PROFILE' in p for p in self.check()))
        self.add(report=False, eras=False)
        got = self.check()
        self.assertTrue(any('no dated eras' in p for p in got))
        self.assertTrue(any('V5_TWIN_CN' in p for p in got))
        self.add(tier='Z')
        self.assertTrue(any('does not load' in p for p in self.check()))

    def test_active_selection_report_must_be_a_real_file_under_root(self):
        self.add()
        relative = 'studies/someone/reports/P2.md'
        report = self.root / relative
        legacy = report.with_name('V5_TWIN_CN.md')
        link = report.with_name('linked.md')
        link.symlink_to(legacy)
        chosen = report.with_name('v5_chosen.json')
        inventory = (G.Trader('someone', 'B', 'm', 'g'),)

        def collect(path):
            selection = dict(report=path, scorecard={'win': .20})
            chosen.write_text(json.dumps(dict(selection_result=selection)), encoding='utf-8')
            return G.collect('frozen', self.root, inventory, [], [])

        for path in (relative, link.relative_to(self.root).as_posix(), str(legacy), '../outside.md'):
            with self.subTest(path=path):
                failed = collect(path)
                self.assertFalse(failed['ok'])
                self.assertIn('invalid active report', failed['problems'][0])
                self.assertIsNone(failed['traders'][0]['report'])

        report.write_text('P2 report', encoding='utf-8')
        legacy.unlink()
        passed = collect(relative)
        self.assertTrue(passed['ok'])
        self.assertEqual(passed['traders'][0]['report'], relative)

    def test_wave_c_must_be_tier_c(self):
        self.add('B-rule')
        self.assertTrue(any('control group' in p for p in self.check(wave='C')))


if __name__ == '__main__':
    unittest.main()
