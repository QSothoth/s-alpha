"""Fast Knob Lab (studies/trader_replication/fast_lab.py) on synthetic panels: every setting replays exactly what the
registered cold path (twin_kit.replay on a fresh panel) replays, the cached and the probed paths included; overrides
never leak into the registered configuration or the cached build; the lab cannot read past 2025-12-31, cannot switch
the entry-day stop off, and the board path does not import it."""
from __future__ import annotations

import copy
import inspect
import unittest
from collections import Counter
from pathlib import Path

import numpy as np

from studies.trader_replication import fast_lab as FL, stage as SG, system as Y, systems as SY, twin_kit as TK
from studies.trader_replication.contract import hard_lines as HL
from studies.trader_replication.tests.v5_shared import synthetic_panel

ROOT = Path(__file__).resolve().parents[3]


def official(trader, cfg, start, end):
    """The registered replay on a fresh synthetic panel (same seed)."""
    _, A = synthetic_panel(N=60)
    run = TK.replay(SY.get(trader).study, cfg, A, start, end)
    return FL.ledger_hash(run['trades']), FL.curve_hash(run['curve']), run


class LabEquivalence(unittest.TestCase):
    trader = 'clement_ang'

    @classmethod
    def setUpClass(cls):
        _, A = synthetic_panel(N=60)
        cls.days = [str(d) for d in A['days']]
        cls.start, cls.end = cls.days[200], cls.days[-1]
        cls.lab = FL.LabSession(A, start=cls.start, end=cls.end)
        cls.cfg = copy.deepcopy(SY.get(cls.trader).config)

    def same_as_official(self, override):
        how, run = self.lab.run(self.trader, override)
        want = official(self.trader, FL.merge(self.cfg, FL.expand(override)), self.start, self.end)
        self.assertEqual(FL.ledger_hash(run['trades']), want[0], (override, how['path']))
        self.assertEqual(FL.curve_hash(run['curve']), want[1], (override, how['path']))
        self.assertTrue(run['trades'], 'the synthetic panel traded nothing to compare')
        return how, run, want[2]

    def test_base_rule_upstream_and_base_again_match_the_cold_replay(self):
        how, base, _ = self.same_as_official({})
        risk = self.cfg['rule_opts']['risk']
        how1, run1, _ = self.same_as_official({'rule_opts.risk': risk * .8})
        self.assertIn(how1['path'], ('probe', 'rebuild'))
        how2, run2, _ = self.same_as_official({'rule_opts.risk': risk * .7})
        self.assertEqual(how2['path'], 'exec')                        # admitted by the probe: no rebuild
        how3, _, _ = self.same_as_official({'orders': 5})             # upstream: rebuilt
        self.assertEqual(how3['path'], 'rebuild')
        self.same_as_official({'rule_opts.winner_only_leverage': False})
        how4, again, _ = self.same_as_official({})                    # A -> B -> A
        self.assertEqual(FL.ledger_hash(again['trades']), FL.ledger_hash(base['trades']))
        self.assertTrue(np.array_equal(again['curve'], base['curve']))

    def test_overrides_do_not_touch_the_registered_config_or_the_cached_build(self):
        before = FL.sha(SY.get(self.trader).config)
        self.lab.run(self.trader, {})
        b = next(v for k, v in self.lab._builds.items() if k[0] == self.trader)
        entries = FL.sha(b.entries)
        self.lab.run(self.trader, {'rule_opts.max_open': 3, 'rule_opts.risk': .001})
        self.lab.run(self.trader, {'rule_opts': {'trims': [1.0]}})
        self.assertEqual(FL.sha(SY.get(self.trader).config), before)
        self.assertEqual(FL.sha(b.entries), entries)
        self.assertFalse(b.mask.flags.writeable)
        self.assertFalse(self.lab.A0['close'].flags.writeable)

    def test_record_hard_lines_are_the_contract(self):
        rec = self.lab.evaluate(self.trader, {}, funnel=None)
        _, run = self.lab.run(self.trader, {})
        tr = run['trades']
        closed = [t for t in tr if t['why'] != 'end']
        win = float(np.mean([t['ret'] > 0 for t in closed])) if closed else None
        want = HL.account_problems(self.trader, len(closed), win, dict(Counter(t['entry'][:4] for t in tr)),
                                   float(run['curve'][-1] - 1), years=('2024', '2025'))
        r, cfg = run['rules'], run['cfg']          # invariants.py's reading of the daily cap, written out
        cap = r.max_new_all
        if not cap and not cfg.get('short') and 'short' not in (cfg.get('sides') or ()):
            cap = r.max_new_long + sum(r.max_new_by_kind.values()) if r.max_new_long else 0
        self.assertEqual(FL.daily_cap(r, cfg), cap)
        want += HL.limits_problems(r.max_position, r.max_open, cap)
        self.assertEqual([p for p in rec['hard_lines_problems'] if p != 'realized_open'], want)
        self.assertEqual(rec['hard_lines_ok'], not rec['hard_lines_problems'])
        stopped = [t for t in tr if any(e['action'] == 'stop_day0' for e in t['executions'])]
        self.assertEqual(rec['entry_day_stops'], len(stopped))
        self.assertAlmostEqual(rec['entry_day_stop_pnl_drag'], sum(t['pnl'] for t in stopped), places=12)
        kinds = {k: v for k, v in rec['kinds'].items() if not k.startswith('_')}
        self.assertEqual(sum(v['trades'] for v in kinds.values()), len(tr))
        self.assertAlmostEqual(sum(v['pnl'] for v in kinds.values()) + rec['kinds']['_account_remainder']['pnl'],
                               rec['ret_2y'], places=9)


def safe(lab, trader, key):
    """The fast-path admissions of key for trader, over every upstream configuration."""
    return [v for (t, _, k), v in lab._safe.items() if t == trader and k == key]


def shifted_panel(N=60):
    """synthetic_panel with its sessions moved into 2024 (runner.run starts every account on 2024-01-02)."""
    _, A = synthetic_panel(N=N)
    days = np.array([str(np.datetime64('2023-12-01') + np.timedelta64(i, 'D')) for i in range(len(A['days']))])
    A['days'] = days
    A['F'].days = days
    return A


class FastPathAdmission(unittest.TestCase):
    """P1-fix 1: a fast-path setting is never one build() would have overwritten (Codex's borrow_rate case), a
    probe that does not change the cached value admits nothing, and a failed recheck returns the rebuild."""
    trader = 'clement_ang'

    def setUp(self):
        _, A = synthetic_panel(N=60)
        days = [str(d) for d in A['days']]
        self.start, self.end = days[200], days[-1]
        self.lab = FL.LabSession(A, start=self.start, end=self.end)
        self.cfg = copy.deepcopy(SY.get(self.trader).config)

    def cold(self, override):
        return official(self.trader, FL.merge(self.cfg, FL.expand(override)), self.start, self.end)

    def test_borrow_rate_set_by_the_short_side_always_rebuilds(self):
        self.assertIn('short', self.cfg)                              # shorts.LongShort sets borrow_rate
        self.lab.run(self.trader, {})
        for value in (.03, .25):                                      # .03 is the value short_rules writes
            how, run = self.lab.run(self.trader, {'rule_opts.borrow_rate': value})
            self.assertEqual(how['path'], 'rebuild')
            self.assertEqual(FL.ledger_hash(run['trades']), self.cold({'rule_opts.borrow_rate': value})[0])
            self.assertEqual(run['rules'].borrow_rate, .03)          # what the cold build runs, whatever was asked
        self.assertEqual(safe(self.lab, self.trader, 'borrow_rate'), [False])

    def test_a_probe_that_changes_nothing_admits_nothing(self):
        self.lab.run(self.trader, {})
        b = next(v for k, v in self.lab._builds.items() if k[0] == self.trader)
        same = b.rules.trim_day                                       # not in the config: the rules' own default
        how, _ = self.lab.run(self.trader, {'rule_opts.trim_day': same})
        self.assertEqual(how['path'], 'probe')
        self.assertFalse(how['probe']['changed'])
        self.assertEqual(safe(self.lab, self.trader, 'trim_day'), [])
        how, run = self.lab.run(self.trader, {'rule_opts.trim_day': same + 3})
        self.assertEqual(how['path'], 'probe')                        # still probed, now with a real change
        self.assertTrue(how['probe']['changed'])
        self.assertEqual(FL.ledger_hash(run['trades']), self.cold({'rule_opts.trim_day': same + 3})[0])

    def test_a_failed_recheck_returns_the_rebuild(self):
        risk = self.cfg['rule_opts']['risk']
        self.lab.run(self.trader, {})
        self.lab.run(self.trader, {'rule_opts.risk': risk * .8})      # probe admits risk
        self.assertEqual(safe(self.lab, self.trader, 'risk'), [True])
        broken = lambda rules, cfg, changed: rules                    # a fast path that drops the change
        original = FL.derived_rules
        FL.derived_rules = broken
        try:
            how, run = self.lab.run(self.trader, {'rule_opts.risk': risk * .6}, recheck=True)
        finally:
            FL.derived_rules = original
        self.assertFalse(how['recheck'])
        self.assertEqual(how['path'], 'recheck_failed')
        self.assertEqual(safe(self.lab, self.trader, 'risk'), [False])
        self.assertEqual(FL.ledger_hash(run['trades']), self.cold({'rule_opts.risk': risk * .6})[0])


class GuardsR2(unittest.TestCase):
    """P1-R2: an admission holds for its upstream configuration only; a setup decided at the close cannot enter
    before it; the gross caps accept True only."""

    def setUp(self):
        _, A = synthetic_panel(N=60)
        days = [str(d) for d in A['days']]
        self.start, self.end = days[200], days[-1]
        self.lab = FL.LabSession(A, start=self.start, end=self.end)
        self.risk = SY.get('clement_ang').config['rule_opts']['risk']

    def test_an_admission_does_not_cross_upstream_configurations(self):
        self.lab.run('clement_ang', {})
        self.lab.run('clement_ang', {'rule_opts.risk': self.risk * .8})
        how, _ = self.lab.run('clement_ang', {'rule_opts.risk': self.risk * .7})
        self.assertEqual(how['path'], 'exec')
        how, _ = self.lab.run('clement_ang', {'orders': 5})                      # another upstream: its own build
        self.assertEqual(how['path'], 'rebuild')
        how, run = self.lab.run('clement_ang', {'orders': 5, 'rule_opts.risk': self.risk * .7})
        self.assertEqual(how['path'], 'probe')                                   # admitted again there, not reused
        cfg = FL.merge(SY.get('clement_ang').config, FL.expand({'orders': 5, 'rule_opts.risk': self.risk * .7}))
        self.assertEqual(FL.ledger_hash(run['trades']), official('clement_ang', cfg, self.start, self.end)[0])

    def test_human_sizing_always_rebuilds(self):
        self.lab.run('clement_ang', {'human': {}})
        how, _ = self.lab.run('clement_ang', {'human': {}, 'rule_opts.risk': self.risk * .8})
        self.assertEqual(how['path'], 'rebuild')

    def test_close_decided_setups_cannot_enter_before_the_close(self):
        for ov in ({'setups': ['ep'], 'entry': 'causal_stop'}, {'setups': ['ep'], 'entry_by_kind': {'ep': 'open_pct'}},
                   {'setups': ['brkv'], 'entry': 'level'}):
            with self.assertRaises(ValueError):
                self.lab.run('clement_ang', ov)

    def test_gross_caps_take_true_only(self):
        for key in ('rule_opts.gross_cost', 'rule_opts.strict_batch_gross'):
            for value in (0, None, '', False, 1):
                with self.assertRaises(ValueError):
                    self.lab.run('evan_medeiros', {key: value})
        self.assertFalse(FL.forbidden(FL.expand({'rule_opts.gross_cost': True, 'rule_opts.strict_batch_gross': True})))


class CausalGate(unittest.TestCase):
    """P1-fix 2: no preference model fitted past the selection period or unbounded, no same-session ranking."""

    @classmethod
    def setUpClass(cls):
        _, A = synthetic_panel(N=20, T=60)
        cls.lab = FL.LabSession(A, start=str(A['days'][30]), end=str(A['days'][-1]))
        from studies.trader_replication import preference as P
        st = SY._unwrap_study(SY.get('clement_ang').study)
        import json
        cls.model = json.loads(P.resolve_pref_path(st.reports, 'v5_preference.json').read_text(encoding='utf-8'))

    def rejected(self, override):
        with self.assertRaises(ValueError) as got:
            self.lab.run('clement_ang', override)
        return str(got.exception)

    def test_inline_model_fitted_into_2026_is_rejected(self):
        late = copy.deepcopy(self.model)
        late['fit'].update(end='2026-01-30', panel_last_day='2026-01-30')
        self.assertIn('selection period', self.rejected({'pref_model': late}))

    def test_unbounded_fit_is_rejected(self):
        loose = copy.deepcopy(self.model)
        loose['fit']['bounded'] = False
        self.assertIn('bounded', self.rejected({'pref_model': loose}))

    def test_same_session_ranking_is_rejected(self):
        self.assertIn('rvol', self.rejected({'priority': 'rvol'}))

    def test_martin_ep_options_are_validated_before_build(self):
        st, cfg = self.lab.system('martin_luk')
        for key in ('buf', 'stop_adr'):
            for value in (-.15, 0.0, float('nan')):
                with self.subTest(key=key, value=value):
                    bad = dict(cfg, ep=dict(gap=.02, **{key: value}))
                    problems = FL.config_problems(st, cfg, bad, FL.LOCK_END)
                    self.assertTrue(any(f'ep.{key} must be finite and strictly positive' in p for p in problems))

    def test_registered_models_pass(self):
        for trader in FL.BOARD_US:                                    # each registered model checked in full
            st, cfg = self.lab.system(trader)
            base = {k: v for k, v in cfg.items() if k != 'pref_model'}
            self.assertEqual(FL.config_problems(st, base, cfg, FL.LOCK_END), [], trader)


class ExecutionAudit(unittest.TestCase):
    """P1-fix 3: a fill above its gross ceiling or outside the day's range fails the hard lines."""

    @classmethod
    def setUpClass(cls):
        _, A = synthetic_panel(N=60)
        days = [str(d) for d in A['days']]
        cls.lab = FL.LabSession(A, start=days[200], end=days[-1])

    def test_gross_caps_cannot_be_switched_off(self):
        for key in ('rule_opts.strict_batch_gross', 'rule_opts.gross_cost'):
            with self.assertRaises(ValueError):
                self.lab.run('evan_medeiros', {key: False})

    def test_clean_run_passes_and_every_fill_is_audited(self):
        rec = self.lab.evaluate('mark_minervini', {}, funnel=None)
        self.assertEqual(rec['trade_time_breaches'], 0)
        self.assertEqual(rec['price_violations'], 0)
        self.assertEqual(rec['execution_audit']['fills'], rec['execution_audit']['executed'])
        self.assertGreater(rec['execution_audit']['fills'], 0)

    def test_base_rule_schema_also_checks_filled_gross(self):
        _, run = self.lab.run('mark_minervini', {})
        A = run['build'].A
        track = copy.deepcopy(run['track'])
        row = track['fill_gross'][0]
        row['gross'] = row['ceiling'] + .01
        rules = Y.Rules(max_gross=run['rules'].max_gross)
        audit = FL.execution_audit(A, rules, run['trades'], track)
        self.assertEqual(audit['fills'], audit['executed'])
        self.assertEqual(audit['trade_time_breaches'], 1)

    def test_breach_at_a_fill_and_price_out_of_range_fail_the_hard_lines(self):
        how, run = self.lab.run('mark_minervini', {})
        run = dict(run, track=copy.deepcopy(run['track']), trades=copy.deepcopy(run['trades']))
        row = run['track']['fill_gross'][0]
        row['gross'] = row['ceiling'] + .01                           # 1% over the ceiling right after the fill
        rec = FL.record('mark_minervini', self.lab, run, how, funnel=None)
        self.assertFalse(rec['hard_lines_ok'])
        self.assertIn('trade_time_gross', rec['hard_lines_problems'])
        self.assertEqual(rec['trade_time_breaches'], 1)
        _, run = self.lab.run('mark_minervini', {})
        run = dict(run, track=copy.deepcopy(run['track']), trades=copy.deepcopy(run['trades']))
        ex = run['trades'][0]['executions'][0]
        ex['price'] = ex['price'] * 10                                # far above that day's high
        rec = FL.record('mark_minervini', self.lab, run, how, funnel=None)
        self.assertFalse(rec['hard_lines_ok'])
        self.assertIn('price_range', rec['hard_lines_problems'])
        self.assertEqual(rec['price_violations'], 1)


class BoardSnapshot(unittest.TestCase):
    """P1-fix 4: runner.run fed the lab build (base and fast path) gives the same board output as runner.run on a
    cold panel: account, equity history, buys / sells, wanted, holdings with exit lines, pending orders."""

    def test_runner_snapshot_of_lab_builds_equals_the_cold_one(self):
        risk = SY.get('clement_ang').config['rule_opts']['risk']
        for steps in ([{}], [{}, {'rule_opts.risk': risk * .8}, {'rule_opts.risk': risk * .9}]):
            lab = FL.LabSession(shifted_panel(), start='2024-01-02', end=str(shifted_panel()['days'][-1]))
            for ov in steps:
                how, run = lab.run('clement_ang', ov)
            cached = run['build']
            mine = FL.board_snapshot(FL.lab_system('clement_ang', cached, run['rules'], run['cfg']))
            self.assertIsNotNone(cached.A)                            # the lab's own build keeps its panel
            cold = FL.board_snapshot(FL.registered_with('clement_ang', run['cfg'], load=shifted_panel))
            self.assertEqual(mine['keys'], cold['keys'], (steps[-1], how['path']))
            self.assertGreater(mine['counts']['buys'], 0)
        self.assertEqual(how['path'], 'exec')


class OtherTraders(unittest.TestCase):
    def test_each_matches_the_cold_replay_and_caches_never_cross_traders(self):
        _, A = synthetic_panel(N=60)
        days = [str(d) for d in A['days']]
        lab = FL.LabSession(A, start=days[200], end=days[-1])
        seen = {}
        for trader in ('mark_minervini', 'qullamaggie', 'evan_medeiros', 'mark_minervini'):
            _, run = lab.run(trader, {})
            want = official(trader, SY.get(trader).config, days[200], days[-1])
            self.assertEqual(FL.ledger_hash(run['trades']), want[0], trader)
            seen.setdefault(trader, FL.ledger_hash(run['trades']))
            self.assertEqual(seen[trader], FL.ledger_hash(run['trades']))


class Locks(unittest.TestCase):
    def test_no_session_past_the_selection_period(self):
        _, A = synthetic_panel(N=20, T=60)
        with self.assertRaises(ValueError):
            FL.LabSession(A, start='2023-01-10', end='2026-01-02')
        late = dict(A, days=np.array([f'2026-01-{i + 1:02d}' for i in range(len(A['days']))]))
        with self.assertRaises(ValueError):
            FL.LabSession(late, start='2025-01-02', end='2025-12-31')

    def test_entry_day_stop_is_not_a_knob(self):
        _, A = synthetic_panel(N=20, T=60)
        lab = FL.LabSession(A, start=str(A['days'][30]), end=str(A['days'][-1]))
        for bad in ({'entry_day_stop': False}, {'rule_opts.entry_day_stop': False},
                    {'rule_opts': {'exposure': {'entry_day_stop': False}}}):
            with self.assertRaises(ValueError):
                lab.run('mark_minervini', bad)
        self.assertIs(inspect.signature(Y.simulate).parameters['entry_day_stop'].default, True)
        self.assertNotIn('entry_day_stop=', inspect.getsource(FL.LabSession._replay))

    def test_board_path_never_imports_the_lab(self):
        board = [ROOT / 'studies/trader_replication' / n for n in ('runner.py', 'systems.py', 'invariants.py',
                                                                 'replicability.py', 'compare.py', 'twin_kit.py')]
        board += sorted((ROOT / 'studies/trader_screens').glob('*.py'))
        for path in board:
            self.assertNotIn('fast_lab', path.read_text(encoding='utf-8'), path)


class Pieces(unittest.TestCase):
    def test_expand_and_merge(self):
        ov = FL.expand({'rule_opts.exposure.trial_gross': .8, 'rule_opts': {'risk': .004}, 'orders': 5})
        self.assertEqual(ov, {'rule_opts': {'exposure': {'trial_gross': .8}, 'risk': .004}, 'orders': 5})
        base = {'rule_opts': {'exposure': {'trial_gross': 1., 'max_gross': 2.8}, 'risk': .005}, 'orders': 10}
        got = FL.merge(base, ov)
        self.assertEqual(got['rule_opts']['exposure'], {'trial_gross': .8, 'max_gross': 2.8})
        self.assertEqual(base['rule_opts']['exposure']['trial_gross'], 1.)
        self.assertEqual(FL.new_keys(base, FL.expand({'rule_opts.riks': 1, 'orders': 3})), ['rule_opts.riks'])

    def test_derived_rules_keep_the_cached_type(self):
        rules = Y.rules_with(Y.Rules(), trims=(1.0, 2.0), risk=.005)
        got = FL.derived_rules(rules, {'rule_opts': {'trims': [3.0], 'risk': .004}}, ['risk', 'trims'])
        self.assertEqual(got.trims, (3.0,))
        self.assertEqual(got.risk, .004)
        self.assertIs(type(got), type(rules))

    def test_frozen_cache_and_stage_memo(self):
        cache = FL.FrozenCache(1 << 20)
        cache['x'] = np.zeros(3)
        with self.assertRaises(ValueError):
            cache['x'][0] = 1.
        p, _ = synthetic_panel(N=20, T=90)
        panel = {k: np.asarray(p[k], np.float32) for k in ('open', 'high', 'low', 'close', 'volume', 'turnover',
                                                            'raw_close')}
        panel.update(days=p['days'], codes=p['codes'])
        original, memo = SG.panel_stages, {}
        with FL.stage_memo(memo):
            a = SG.panel_stages(panel)
            b = SG.panel_stages(dict(panel))
        self.assertIs(a, b)
        self.assertIs(SG.panel_stages, original)
        fresh = original(panel)
        self.assertTrue(np.array_equal(fresh.stock, a.stock, equal_nan=True))
        self.assertTrue(np.array_equal(fresh.theme, a.theme, equal_nan=True))
        self.assertFalse(a.stock.flags.writeable)


if __name__ == '__main__':
    unittest.main()
