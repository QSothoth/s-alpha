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
