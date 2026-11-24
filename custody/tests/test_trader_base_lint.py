"""scripts/lint_trader_base.py: the real repository has no violation outside its debt, every rule L1-L15 catches its
own counterexample on a small synthetic repository and passes the compliant one, and the debt only shrinks."""
import copy
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts import lint_trader_base as L
from scripts.install_secret_guard import configure_hooks

ROOT = Path(__file__).resolve().parents[2]

REPLICATE = '''"""Demo: declarative."""
from __future__ import annotations

import sys
from pathlib import Path

from studies.trader_replication import study

ROOT = Path(__file__).resolve().parents[2]


class Demo(study.SetupStudy):
    id, name = 'demo', 'Demo'
    root = ROOT / 'studies' / 'demo'
    ledger = root / 'notes' / 'trades.csv'
    home = ('us',)


STUDY = Demo()

if __name__ == '__main__':
    study.main(STUDY, sys.argv)
'''
SYSTEMS = '''from dataclasses import dataclass


@dataclass
class System:
    id: str
    instrument: str = 'stock'

    @property
    def board_run(self):
        """Every system runs on the shared engine."""
        return None


def primary_us():
    return [System('demo')]


def all_(versions=False):
    result = []
    if versions:
        result.append(System('demo_old'))
    return result
'''
SYSTEM = '''from dataclasses import dataclass


@dataclass(frozen=True)
class Rules:
    risk: float = 0.0
    max_position: float = 0.3
    max_open: int = 0
    max_gross: float = 1.0
    gross_cost: bool = False
    strict_batch_gross: bool = False


class WorkflowRules(Rules):
    max_new_all: int | None = None
'''
EXPOSURE = '''class ExposureEnvelope:
    trial_gross: float = 1.
'''
HARD = '''from types import MappingProxyType
MAX_POSITION = .30
MAX_OPEN = 15
DEFAULT_WIN_RATE = .35
WIN_RATE_EXCEPTIONS = MappingProxyType({
    "slow_trader": .55,
})
'''
CONFIG = {
    'selection': ['2024-01-02', '2025-12-31'], 'fit': {'end': '2025-12-31'},
    'provenance': {'profile': 'studies/demo/notes/TRADER_PROFILE.json', 'prereg': 'studies/demo/notes/PREREG.md',
                   'report': 'studies/demo/reports/REPORT.md'},
    'chosen_config': {
        'priority': 'pref', 'pref_model': 'v5_preference.json', 'filter': 'IDX50', 'setups': ['ep_c', 'brk_c'],
        'short': {'setups': ['fb']},
        'rule_opts': {'risk': .005, 'max_position': .25, 'max_open': 10, 'max_new_all': 5, 'gross_cost': True,
                      'strict_batch_gross': True, 'max_gross': 1.5}}}
PROFILE = {
    'sources': ['video@00:01:00'],
    'scoring': {'hard_lines': {'win_rate_max': .35}},
    'mechanisms': [
        {'id': 'ep_open', 'layer': 'entry', 'status': 'active', 'evidence': ['quote'], 'signature': True,
         'params': {'rule_opts.risk': .005}},
        {'id': 'short_fb', 'layer': 'short', 'status': 'active', 'evidence': ['quote'], 'signature': True},
        {'id': 'old_idea', 'layer': 'exit', 'status': 'retired', 'evidence': ['quote'], 'params': {'stale': 3}}]}
PREF = {'fit': {'bounded': True, 'start': '2024-01-02', 'end': '2025-12-31', 'panel_last_day': '2025-12-31',
                'pref_min': 0.0}}
LEDGER = 'id,ticker,side,entry_date,window_lo,window_hi,precision\nI01,ABCD,long,2024-03-01,,,exact\n'


class Repo:
    """A compliant synthetic repository (no git: the lint walks the files)."""

    def __init__(self, base):
        self.root = Path(base)
        self.write('studies/demo/replicate.py', REPLICATE)
        self.json('studies/demo/reports/v5_chosen.json', CONFIG)
        self.json('studies/demo/notes/TRADER_PROFILE.json', PROFILE)
        self.json('studies/demo/reports/v5_preference.json', PREF)
        self.write('studies/demo/notes/trades.csv', LEDGER)
        self.write('studies/demo/notes/PREREG.md', '# prereg\n')
        self.write('studies/demo/reports/REPORT.md', '# report\n')
        self.write('studies/trader_replication/systems.py', SYSTEMS)
        self.write('studies/trader_replication/system.py', SYSTEM)
        self.write('studies/trader_replication/exposure.py', EXPOSURE)
        self.write('studies/trader_replication/study.py', 'class SetupStudy:\n    pass\n')
        self.write('studies/trader_replication/runner.py', 'def run(system):\n    return system\n')
        self.write('studies/trader_replication/contract/hard_lines.py', HARD)

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding='utf-8')
        return p

    def json(self, rel, value):
        return self.write(rel, json.dumps(value, indent=1))

    def edit(self, rel, change):
        value = json.loads((self.root / rel).read_text(encoding='utf-8'))
        change(value)
        self.json(rel, value)

    def config(self, change):
        self.edit('studies/demo/reports/v5_chosen.json', change)

    def profile(self, change):
        self.edit('studies/demo/notes/TRADER_PROFILE.json', change)

    def check(self, rule, debt=None):
        return [v for v in L.check(self.root, (rule,), {} if debt is None else debt)]


class LintRules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Repo(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def assertCaught(self, rule, debt=None):
        found = self.repo.check(rule, debt)
        self.assertTrue(found, f'{rule} missed the counterexample')
        self.assertTrue(all(v.rule == rule and v.fix for v in found))
        return found

    def assertClean(self, rule, debt=None):
        self.assertEqual(self.repo.check(rule, debt), [])

    def test_compliant_repository_passes_every_rule(self):
        self.assertEqual(L.check(self.repo.root, L.RULES, {}), [])

    def test_market_overrides_are_linted_after_merging_nested_rules(self):
        self.repo.config(lambda c: c.update(market_overrides={'hk': {
            'priority': 'rs', 'pref_model': None, 'rule_opts': {'risk': .004}}}))
        self.repo.profile(lambda p: p['mechanisms'][0].update(market_params={'hk': {'rule_opts.risk': .004}}))
        self.assertEqual(L.check(self.repo.root, L.RULES, {}), [])
        self.repo.config(lambda c: c['market_overrides']['hk'].update(
            setups=[], filter='', rule_opts={'risk': .006, 'max_open': 16, 'typo': True},
            pref_model=dict(PREF, fit=dict(PREF['fit'], end='2026-01-01'))))
        found = L.check(self.repo.root, L.RULES, {})
        self.assertEqual({v.rule for v in found}, {'L4', 'L6', 'L8', 'L9', 'L12'})
        self.assertTrue(all(v.key.startswith('hk:') for v in found))
        self.repo.write('studies/demo/notes/trades.csv', LEDGER.replace('ABCD', 'HK.00700'))
        self.assertCaught('L11')
        self.repo.config(lambda c: c['market_overrides']['hk'].update(instrument='option'))
        self.assertCaught('L10')
        self.repo.config(lambda c: c.update(market_overrides={'us': {'priority': 'rs'}}))
        self.assertCaught('L9')

    def test_local_dated_ledger_requires_preference_even_without_overrides(self):
        self.repo.write('studies/demo/notes/trades.csv', LEDGER.replace('ABCD', 'HK.00700'))
        self.repo.config(lambda c: c['chosen_config'].update(priority='rs', pref_model=None))
        found = L.check(self.repo.root, ('L11',), {})
        self.assertEqual([v.key for v in found], ['hk:demo:priority'])

    def test_L1_new_trader_is_declarative(self):
        self.assertClean('L1')
        self.repo.write('studies/demo/tests/test_demo.py', 'def test():\n    pass\n')
        self.assertClean('L1')
        self.repo.write('studies/demo/replicate.py', REPLICATE.replace(
            "    home = ('us',)\n", "    home = ('us',)\n\n    def setups(self, A, cfg):\n        return {}\n"))
        found = self.assertCaught('L1')
        self.assertIn('先向用户确认', found[0].fix)
        self.repo.write('studies/demo/replicate.py', REPLICATE)
        self.repo.write('studies/demo/helper.py', 'X = 1\n')
        self.assertCaught('L1')

    def test_L2_debt_only_shrinks(self):
        rep = self.repo.write('studies/demo/replicate.py', REPLICATE.replace(
            "STUDY = Demo()", "def helper():\n    return 1\n\n\nSTUDY = Demo()"))
        ctx = L.Context(self.repo.root)
        snap = L.l2_snapshot(ctx, 'demo')
        debt = {'L2': {'demo': snap}}
        self.assertClean('L2', debt)
        self.assertClean('L1', debt)                    # a debt trader is not held to L1
        rep.write_text(rep.read_text() + '\n\ndef another():\n    return 2\n', encoding='utf-8')
        found = self.assertCaught('L2', debt)
        self.assertTrue(any('another' in v.what for v in found))
        rep.write_text(REPLICATE.replace("STUDY = Demo()", "def helper():\n    return 1 + 2 + 3 + \\\n        4\n\n\nSTUDY = Demo()"),
                       encoding='utf-8')
        self.assertTrue(any(v.key == 'demo:lines' for v in self.repo.check('L2', debt)))
        self.repo.write('studies/demo/extra.py', 'X = 1\n')
        self.assertTrue(any('extra.py' in v.what for v in self.repo.check('L2', debt)))

    def test_L2_shrink_never_raises(self):
        rep = self.repo.write('studies/demo/replicate.py', REPLICATE.replace(
            "STUDY = Demo()", "def helper():\n    return 1\n\n\nSTUDY = Demo()"))
        debt = {'L2': {'demo': L.l2_snapshot(L.Context(self.repo.root), 'demo')}}
        rep.write_text(REPLICATE, encoding='utf-8')     # the method goes: the debt may drop it
        new = L.shrunk(self.repo.root, debt)
        self.assertNotIn('helper', new['L2']['demo']['methods'])
        self.assertLess(new['L2']['demo']['lines'], debt['L2']['demo']['lines'])
        self.assertTrue(L.never_raised(debt, new))
        raised = copy.deepcopy(debt)
        raised['L2']['demo']['lines'] += 1
        self.assertFalse(L.never_raised(debt, raised))
        self.assertFalse(L.never_raised({'L13': {}}, {'L13': {'big.bin': 1}}))
        self.assertFalse(L.never_raised({'L8': []}, {'L8': ['demo:max_position']}))

    def test_L2_recomputes_ast_even_when_the_debt_hash_matches(self):
        rep = self.repo.write('studies/demo/replicate.py', REPLICATE)
        original = {'L2': {'demo': L.l2_snapshot(L.Context(self.repo.root), 'demo')}}
        self.repo.json(L.DEBT_PATH, original)
        git_fixture(self.repo.root)
        rep.write_text(REPLICATE.replace("    home = ('us',)\n", "    home = ('us',)\n\n    def private(self):\n        return 1\n"),
                       encoding='utf-8')
        edited = L.l2_snapshot(L.Context(self.repo.root), 'demo')
        same_limits = {'L2': {'demo': dict(original['L2']['demo'], sha256=edited['sha256'])}}
        self.repo.json(L.DEBT_PATH, same_limits)
        for staged in (False, True):
            if staged:
                git(self.repo.root, 'add', str(rep), L.DEBT_PATH)
            self.assertIn('new method Demo.private', lint_cli(self.repo.root, staged=staged).stdout)
        self.repo.json(L.DEBT_PATH, {'L2': {'demo': edited}})
        git(self.repo.root, 'add', L.DEBT_PATH)
        for staged in (False, True):
            result = lint_cli(self.repo.root, staged=staged)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('may only shrink', result.stderr)

    def test_L3_no_trader_id_in_the_engine(self):
        self.assertClean('L3')
        self.repo.write('studies/trader_replication/study.py',
                        "class SetupStudy:\n    def f(self, trader):\n        return trader == 'demo'\n")
        found = self.assertCaught('L3')
        self.assertEqual(found[0].line, 3)

    def test_L4_signature_channels_stay_on(self):
        self.assertClean('L4')
        self.repo.config(lambda c: c['chosen_config'].pop('short'))
        self.assertCaught('L4')
        self.repo.config(lambda c: c['chosen_config'].update(short={'setups': ['fb']}, setups=['brk_c']))
        self.assertCaught('L4')
        self.repo.config(lambda c: c['chosen_config'].update(setups=['ep_c']))
        self.repo.profile(lambda p: p['mechanisms'][0].update(status='exploration'))
        self.assertCaught('L4')
        self.repo.profile(lambda p: p.update(waivers=[{'mechanism': 'ep_open', 'approved': '2026-11-24',
                                                       'quote': 'user: drop EP for now'}]))
        self.assertClean('L4')

    def test_L4_frozen_signature_survives_deleting_profile_and_setup(self):
        debt = {'signature_baseline': {'demo': ['ep_open', 'short_fb']}}
        self.repo.config(lambda c: c['chosen_config'].update(short=None, setups=['brk_c']))
        self.repo.profile(lambda p: p.update(mechanisms=[m for m in p['mechanisms'] if not m.get('signature')]))
        keys = {v.key for v in self.assertCaught('L4', debt)}
        self.assertEqual(keys, {prefix + 'demo:' + channel + ':missing' for prefix in ('', 'hk:', 'cn:')
                                for channel in ('ep_open', 'short_fb')})
        self.assertFalse(L.never_raised(debt, {'signature_baseline': {'demo': ['ep_open']}}))
        self.repo.profile(lambda p: p.update(waivers=[dict(mechanism=m, approved='2026-11-24', quote='user approval')
                                                   for m in ('ep_open', 'short_fb')]))
        self.assertClean('L4', debt)

    def test_L5_no_tickets_hints_or_same_session_ranking(self):
        self.assertClean('L5')
        self.repo.write('studies/demo/replicate.py', REPLICATE + "\nWATCH = ['ABCD', 'XYZ']\n")
        self.assertCaught('L5')
        self.repo.write('studies/demo/replicate.py', REPLICATE)
        for change in (lambda c: c['chosen_config'].update(hints={'tickets': True}),
                       lambda c: c['chosen_config'].update(priority='rvol'),
                       lambda c: c['chosen_config'].update(skip=['US.ABCD'])):
            self.repo.config(change)
            self.assertCaught('L5')
            self.repo.json('studies/demo/reports/v5_chosen.json', CONFIG)
        self.repo.json('studies/demo/reports/v5_preference.json', dict(PREF, fit=dict(PREF['fit'], bounded=False)))
        self.assertCaught('L5')
        self.repo.json('studies/demo/reports/v5_preference.json', dict(PREF, pad='x' * 50_000))
        self.assertCaught('L5')

    def test_L6_no_fit_into_2026(self):
        self.assertClean('L6')
        self.repo.config(lambda c: c.update(selection=['2024-01-02', '2026-01-30']))
        self.assertCaught('L6')
        self.assertClean('L6', {'final_holdout': ['demo:selection']})
        self.repo.json('studies/demo/reports/v5_chosen.json', CONFIG)
        self.repo.json('studies/demo/reports/v5_preference.json', dict(PREF, fit=dict(PREF['fit'], end='2026-02-01')))
        self.assertCaught('L6')

    def test_inline_and_file_preferences_share_size_and_fit_validation(self):
        for inline in (False, True):
            for model, failed in ((PREF, ()), ({'mode': 'quote_intervals'}, ()),
                    (dict(PREF, fit=dict(PREF['fit'], end='2026-01-02')), ('L6',)),
                    (dict(PREF, fit=dict(PREF['fit'], panel_last_day='2026-01-02')), ('L6',)),
                    (dict(PREF, fit=dict(PREF['fit'], start='2025-01-02', panel_last_day='2024-08-01')), ('L6',)),
                    (dict(PREF, fit=dict(PREF['fit'], bounded=False)), ('L5',)),
                    (dict(PREF, padding='中' * 17_000), ('L5',))):
                with self.subTest(inline=inline, failed=failed):
                    self.repo.config(lambda c: c['chosen_config'].update(pref_model=model if inline else 'v5_preference.json'))
                    if not inline:
                        self.repo.json('studies/demo/reports/v5_preference.json', model)
                    for rule in ('L5', 'L6'):
                        (self.assertCaught if rule in failed else self.assertClean)(rule)

    def test_L7_daily_bars_only_no_bypass(self):
        self.assertClean('L7')
        cases = [('studies/demo/replicate.py', REPLICATE + '\nX = load_hourly\n'),
                 ('studies/trader_replication/study.py', 'def f(sim):\n    return sim(entry_day_stop=False)\n'),
                 ('studies/trader_replication/study.py', "CACHE = 'refs.npz'\n"),
                 ('studies/trader_replication/study.py', 'import sched\n'),
                 ('studies/trader_replication/study.py', "def f(row):\n    return row['option_volume']\n"),
                 ('studies/trader_replication/systems.py', SYSTEMS.replace('return None', 'return object()'))]
        for rel, text in cases:
            original = (self.repo.root / rel).read_text(encoding='utf-8')
            self.repo.write(rel, text)
            self.assertCaught('L7')
            self.repo.write(rel, original)
        self.assertClean('L7')

    def test_L8_hard_lines(self):
        self.assertClean('L8')
        for change in (lambda r: r.update(max_position=.4), lambda r: r.update(max_open=20),
                       lambda r: r.update(gross_cost=False), lambda r: r.pop('strict_batch_gross'),
                       lambda r: r.update(max_gross=3.0), lambda r: r.pop('max_new_all')):
            self.repo.config(lambda c: change(c['chosen_config']['rule_opts']))
            self.assertCaught('L8')
            self.repo.json('studies/demo/reports/v5_chosen.json', CONFIG)
        self.repo.profile(lambda p: p['scoring']['hard_lines'].update(win_rate_max=.5))
        self.assertCaught('L8')

    def test_L9_engine_fields_and_profile_agree(self):
        self.assertClean('L9')
        self.repo.config(lambda c: c['chosen_config']['rule_opts'].update(riks=.004))
        self.assertCaught('L9')
        self.repo.json('studies/demo/reports/v5_chosen.json', CONFIG)
        self.repo.config(lambda c: c['chosen_config']['rule_opts'].update(risk=.004))
        self.assertCaught('L9')                         # the active mechanism claims .005
        self.repo.json('studies/demo/reports/v5_chosen.json', CONFIG)
        self.repo.config(lambda c: c['chosen_config'].update(stale=3))
        self.assertCaught('L9')                         # a retired mechanism's value runs

    def test_L10_board_is_stock_only(self):
        self.assertClean('L10')
        self.repo.write('studies/trader_replication/systems.py',
                        SYSTEMS.replace("System('demo')", "System('demo', instrument='option')"))
        self.assertCaught('L10')
        self.repo.write('studies/trader_replication/systems.py',
                        SYSTEMS.replace("instrument: str = 'stock'", "instrument: str = 'option'"))
        self.assertCaught('L10')
        self.repo.write('studies/trader_replication/systems.py',
                        SYSTEMS.replace("System('demo_old')", "System('demo_old', instrument='option')"))
        self.assertClean('L10')                         # a version outside the board may be anything

    def test_L11_dated_trades_rank_by_preference(self):
        self.assertClean('L11')
        self.repo.config(lambda c: c['chosen_config'].update(priority='rs'))
        self.assertCaught('L11')
        self.repo.config(lambda c: c['chosen_config'].update(priority='pref', pref_min=.5))
        self.assertCaught('L11')
        self.repo.write('studies/demo/notes/trades.csv', LEDGER.replace('exact', 'window'))
        self.assertClean('L11')                         # no dated trade: no fit to hold to

    def test_L12_market_switch_or_waiver(self):
        self.assertClean('L12')
        self.repo.config(lambda c: c['chosen_config'].update(filter=''))
        self.assertCaught('L12')
        self.repo.profile(lambda p: p['mechanisms'].append(
            {'id': 'no_regime', 'layer': 'regime', 'status': 'waived', 'evidence': ['q'], 'quote': 'trades every tape'}))
        self.assertClean('L12')

    def test_L13_no_data_in_git(self):
        self.assertClean('L13')
        cases = [('studies/demo/data.parquet', 10), ('studies/demo/notes/prices.csv', 10),
                 ('studies/demo/notes/trades_extra.csv', 51 * 1024), ('reports/blob.json', 501 * 1024)]
        for rel, size in cases:
            p = self.repo.write(rel, 'x' * size)
            found = self.assertCaught('L13')
            self.assertIn('trades', found[0].fix)
            self.assertClean('L13', {'L13': {rel: size}})
            p.unlink()
        self.repo.write('studies/demo/notes/trades_2025.csv', 'x' * (50 * 1024))
        self.assertClean('L13')
        self.repo.write('reports/blob.json', 'x' * (501 * 1024))
        self.assertCaught('L13', {'L13': {'reports/blob.json': 500 * 1024}})   # grew past its debt

    def test_L14_no_heavy_imports(self):
        self.assertClean('L14')
        self.repo.write('studies/demo/tools.py', 'import numpy as np\nfrom pathlib import Path\n')
        self.assertClean('L14')
        self.repo.write('studies/demo/tools.py', 'import torch\n')
        found = self.assertCaught('L14')
        self.assertIn('heavy', found[0].what)
        self.repo.write('studies/demo/tools.py', 'from sklearn.linear_model import Ridge\n')
        self.assertCaught('L14')

    def test_L15_provenance_and_evidence(self):
        self.assertClean('L15')
        self.repo.config(lambda c: c['provenance'].update(report='studies/demo/reports/MISSING.md'))
        self.assertCaught('L15')
        self.repo.config(lambda c: c.pop('provenance'))
        self.assertCaught('L15')
        digest = L.config_digest(L.Context(self.repo.root), 'demo')
        self.assertClean('L15', {'L15': {'demo': digest}})
        self.repo.config(lambda c: c['chosen_config']['rule_opts'].update(risk=.004))
        self.assertCaught('L15', {'L15': {'demo': digest}})   # changed since the debt: needs provenance now
        self.repo.json('studies/demo/reports/v5_chosen.json', CONFIG)
        self.repo.profile(lambda p: p['mechanisms'][0].update(evidence=[]))
        self.assertCaught('L15')

    def test_repository_without_studies_passes(self):
        with tempfile.TemporaryDirectory() as empty:
            self.assertEqual(L.check(Path(empty), L.RULES, {}), [])

    def test_cli_reports_location_and_principle(self):
        self.repo.write('studies/trader_replication/study.py', "X = 'demo'\n")
        result = subprocess.run([sys.executable, str(ROOT / 'scripts/lint_trader_base.py'), '--root',
                                 str(self.repo.root), '--rule', 'L3'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn('studies/trader_replication/study.py:1 [L3]', result.stdout)
        self.assertIn('先向用户确认', result.stdout + result.stderr)


US_SYSTEMS = SYSTEMS.replace("System('demo')", "System('demo', markets=('us',))")
HK_SYSTEMS = SYSTEMS.replace("System('demo')", "System('demo', markets=('us', 'hk'))")


class ReviewP3B2A(unittest.TestCase):
    """P3B-2a R1: local ledgers by their own market, a new market never inheriting US debt, strict periods."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Repo(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_ledger_rows_keep_their_own_market(self):
        from studies.trader_replication.ledger import market as market_of
        for ticker, market in (('09992', 'hk'), ('600000', 'cn'), ('AAPL', 'us'), ('HK.00700', 'hk')):
            self.assertEqual(market_of(ticker), market, ticker)
            self.assertEqual(L._ledger_market({'ticker': ticker, 'market': 'conflicting'}), market, ticker)

    def test_L11_hk_admission_with_a_dated_hk_trade_ranks_by_preference(self):
        self.repo.write('studies/trader_replication/systems.py', HK_SYSTEMS)
        self.repo.config(lambda c: c.update(market_overrides={'hk': {'priority': 'rs'}}))
        self.assertEqual(self.repo.check('L11'), [])             # no dated HK trade: nothing to hold the HK view to
        self.repo.write('studies/demo/notes/trades.csv', LEDGER + 'I02,09992,long,2025-03-14,,,chart\n')
        found = self.repo.check('L11')
        self.assertTrue(any(v.key == 'hk:demo:priority' for v in found), [v.key for v in found])

    def test_L8_a_new_market_does_not_inherit_the_us_debt(self):
        self.repo.config(lambda c: c['chosen_config']['rule_opts'].update(max_position=.4))
        us_debt = {'L8': ['demo:max_position']}
        self.repo.write('studies/trader_replication/systems.py', US_SYSTEMS)
        self.assertEqual(self.repo.check('L8', us_debt), [])
        self.repo.write('studies/trader_replication/systems.py', HK_SYSTEMS)
        found = self.repo.check('L8', us_debt)
        self.assertEqual([v.key for v in found], ['hk:demo:max_position'])
        refined = {'market_scoped': True, 'L8': ['demo:max_position', 'hk:demo:max_position']}
        self.assertEqual(self.repo.check('L8', refined), [])
        self.assertFalse(L.never_raised(us_debt, refined))      # strict shrink: no new key
        self.assertFalse(L.never_raised(us_debt, refined, {}))  # HK was not the trader's at HEAD: new debt
        self.assertTrue(L.never_raised(us_debt, refined, {'demo': {'hk'}}))     # a split of the same debt
        self.assertFalse(L.never_raised(us_debt, {'L8': ['demo:max_position', 'hk:demo:max_open']},
                                        {'demo': {'hk'}}))
        self.assertFalse(L.never_raised(dict(us_debt, market_scoped=True), refined, {'demo': {'hk'}}))
        self.assertFalse(L.never_raised(refined, us_debt))
        self.assertEqual(L.registered_markets(HK_SYSTEMS), {'demo': {'hk'}})

    def test_L6_period_is_a_pair_of_iso_dates_inside_the_selection(self):
        for bad in ('2026-01-01', '2025-12-31', ['2024-01-02'], ['2024-01-02', '2026-01-30'],
                    ['2025-12-31', '2024-01-02'], ['2024-1-2', '2025-12-31'], ['x', 'y']):
            with self.subTest(period=bad):
                self.assertIsNotNone(L.period_problem(bad))
                self.repo.config(lambda c: c.update(selection_result={'period': bad}))
                self.assertTrue(any(v.key == 'demo:selection_result.period:period' for v in self.repo.check('L6')))
        self.repo.config(lambda c: c.update(selection_result={'period': ['2024-01-02', '2025-12-31']}))
        self.assertEqual(self.repo.check('L6'), [])
        self.repo.config(lambda c: c.update(selection='2026-01-01'))
        self.assertTrue(any(v.key == 'demo:selection:period' for v in self.repo.check('L6')))


class RealRepository(unittest.TestCase):
    def test_kell_hk_admission_must_clear_each_us_guard(self):
        ctx = L.Context(ROOT)
        debt = L.load_debt()
        self.assertEqual(ctx.board_markets['oliver_kell'], ('us',))
        ctx.board_markets['oliver_kell'] += ('hk',)
        hk = next(view for view in ctx.market_views() if view.market == 'hk')
        problems = {'hk:' + v.key for v in L.rule_L8(hk, debt) if v.key.startswith('oliver_kell:')}
        self.assertEqual(problems, {'hk:oliver_kell:' + guard for guard in
                                    ('daily_cap', 'gross_cost', 'strict_batch_gross')})
        self.assertTrue(problems.isdisjoint(debt['L8']))

    def test_no_violation_outside_the_debt(self):
        found = L.check(ROOT)
        self.assertEqual([v.text() for v in found], [])

    def test_debt_cannot_grow_and_has_no_stale_entries(self):
        debt = L.load_debt()
        self.assertTrue(L.never_raised(debt, L.shrunk(ROOT, debt)))
        self.assertEqual(L.shrunk(ROOT, debt), debt, 'run scripts/lint_trader_base.py --write-debt-shrink')

    def test_gate_and_hook_wire_the_lint(self):
        hook = (ROOT / '.githooks/pre-commit').read_text(encoding='utf-8')
        self.assertLess(hook.index('lint_trader_base.py'), hook.index('secret_guard.py'))
        self.assertIn('--staged', hook)
        self.assertIn('trader_base_issues(tracked=tracked, trees=trees)', (ROOT / 'studies/trader_replication/invariants.py')
                      .read_text(encoding='utf-8'))

    def test_commit_guard_rejects_a_staged_debt_increase(self):
        with tempfile.TemporaryDirectory() as tmp:
            def git(*args):
                subprocess.run(['git', *args], cwd=tmp, check=True, capture_output=True)

            git('init', '-q')
            path = Path(tmp) / 'scripts/trader_base_debt.json'
            path.parent.mkdir()
            path.write_text('{}', encoding='utf-8')
            git('add', str(path))
            git('-c', 'user.name=Lint Test', '-c', 'user.email=lint@example.invalid',
                '-c', 'core.hooksPath=/dev/null', 'commit', '-qm', 'Initial debt')
            path.write_text('{"L4":["example:signature:config"]}', encoding='utf-8')
            git('add', str(path))
            path.write_text('{}', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'may only shrink'):
                L.staged_debt(tmp)


def git(root, *args, check=True):
    return subprocess.run(['git', *args], cwd=root, capture_output=True, text=True, check=check)


def git_fixture(root):
    git(root, 'init', '-q')
    git(root, 'config', 'user.name', 'Lint Test')
    git(root, 'config', 'user.email', 'lint@example.invalid')
    git(root, 'add', '.')
    git(root, '-c', 'core.hooksPath=/dev/null', 'commit', '-qm', 'Seed lint fixture')


def lint_cli(root, *, staged=False):
    return subprocess.run([sys.executable, str(ROOT / 'scripts/lint_trader_base.py'), '--root', str(root),
                           *(['--staged'] if staged else [])], capture_output=True, text=True)


class StagedCommit(unittest.TestCase):
    def test_real_worktree_hook_lints_the_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            primary = Path(tmp) / 'primary'
            Repo(primary)
            shutil.copytree(ROOT / '.githooks', primary / '.githooks')
            (primary / 'scripts').mkdir()
            shutil.copyfile(ROOT / 'scripts/lint_trader_base.py', primary / 'scripts/lint_trader_base.py')
            shutil.copyfile(ROOT / 'studies/trader_replication/ledger.py', primary / 'studies/trader_replication/ledger.py')
            git_fixture(primary)
            git(primary, 'config', 'core.hooksPath', str(primary / '.githooks'))
            linked = Path(tmp) / 'linked'
            git(primary, 'worktree', 'add', '-q', '--detach', str(linked))
            configure_hooks(linked)
            self.assertEqual(git(linked, 'config', 'core.hooksPath').stdout.strip(), '.githooks')
            # A stale absolute path would execute the primary checkout's hook.
            (primary / '.githooks/pre-commit').write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
            original = git(linked, 'rev-parse', 'HEAD').stdout
            binary = linked / 'daily.npz'
            binary.write_bytes(b'fixture')
            git(linked, 'add', binary.name)
            binary.unlink()
            result = git(linked, 'commit', '-qm', 'Staged binary', check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('daily.npz:1 [L13]', result.stdout + result.stderr)
            git(linked, 'restore', '--staged', binary.name)

            rel = 'studies/trader_replication/study.py'
            path = linked / rel
            clean = path.read_text(encoding='utf-8')
            path.write_text(clean + "\nIDENTITY = 'demo'\n", encoding='utf-8')
            git(linked, 'add', rel)
            path.write_text(clean, encoding='utf-8')
            result = git(linked, 'commit', '-qm', 'Partially staged source', check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(f'{rel}:4 [L3]', result.stdout + result.stderr)
            self.assertEqual(git(linked, 'rev-parse', 'HEAD').stdout, original)
            git(linked, 'restore', '--staged', rel)

            rel = 'studies/demo/reports/v5_chosen.json'
            config = copy.deepcopy(CONFIG)
            config['chosen_config']['pref_model'] = dict(PREF, fit=dict(PREF['fit'], end='2026-01-02'))
            (linked / rel).write_text(json.dumps(config), encoding='utf-8')
            git(linked, 'add', rel)
            (linked / rel).write_text(json.dumps(CONFIG), encoding='utf-8')
            result = git(linked, 'commit', '-qm', 'Partially staged JSON', check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(f'{rel}:1 [L6]', result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
