"""Synthetic close-time pullback signals on the account's own fill history."""
import unittest

import numpy as np

from studies.martin_luk import rflow_evaluator as E, rflow_focus as F, wf05_engine
from studies.martin_luk.tests.test_wf05_joint import entry, fixture, policy


class FocusTimingTests(unittest.TestCase):
    def setup_market(self, n=32):
        a, book = fixture(n=n, columns=3)
        a['adr'] = np.full_like(a['close'], 8.)
        a['e9'] = np.full_like(a['close'], 99.5)
        a['e21'] = np.linspace(96., 98., n)[:, None] * np.ones((1, 3))
        a['e50'] = np.full_like(a['close'], 90.)
        a['e8_scale'] = np.ones(n)
        a['close'][8, :2] = 102.
        a['high'][8, :2] = 103.
        book[1] = [entry(0, stop=95.), entry(1, stop=95.)]
        return a, book

    def replay(self, a, book, **changes):
        rules = policy(focus_pullback=True, max_open=3, **changes)
        record, _ = E.simulate(a, book, rules, {}, str(a['days'][-1]))
        return record

    def test_close_fill_causal_stop_and_held_same_code(self):
        a, book = self.setup_market()
        first = self.replay(a, book)
        attempts = [x for x in first['attempts'] if x['kind'] == F.K1]
        self.assertEqual(len(attempts), 2)
        self.assertEqual({x['reason'] for x in attempts}, {'same_code'})
        a['close'][9:] = 500.
        a['low'][9:] = 1.
        second = self.replay(a, book)
        self.assertEqual(first['attempts'][:4], second['attempts'][:4])
        self.assertFalse(any(x['kind'] == F.K1 and x['code'] == a['codes'][2]
                             for x in second['attempts']))

    def test_stopped_or_rotated_name_can_buy_again_at_close(self):
        for reason in ('stop', 'rotate'):
            with self.subTest(reason=reason):
                a, book = self.setup_market()
                a['low'][8, :2] = 90.
                if reason == 'stop':
                    a['low'][3, :2] = 94.
                    changes = {}
                else:
                    book[4] = [entry(2)]
                    changes = dict(max_gross=.12, rotate_rmax_r=3., rotate_min_days=3)
                record = self.replay(a, book, **changes)
                old = next(t for t in record['trades'] if t['code'] == a['codes'][0])
                self.assertEqual(old['why'], reason)
                new = next(t for t in record['trades'] if t['code'] == a['codes'][0] and t['kind'] == F.K1)
                self.assertEqual((new['entry'], new['fill']), (a['days'][8], 102.))
                self.assertAlmostEqual(new['stop'], 102. * .96)
                self.assertEqual(new['executions'][0]['price'], 102.)
                self.assertNotEqual(new['why'], 'stop_day0')

    def test_no_fill_no_signal_and_twenty_session_boundary(self):
        a, book = self.setup_market()
        orders = F.build(a, book, {}, policy(focus_pullback=True))[8]
        self.assertEqual(F.resolve(orders, 8, {}), [])
        self.assertEqual(len(F.resolve(orders, 28, {0: 8})), 1)
        self.assertEqual(F.resolve(orders, 29, {0: 8}), [])
        self.assertEqual(F.resolve(orders, 8, {0: 8}), [])

    def test_original_dedup_and_fill_recency_priority(self):
        a, book = self.setup_market()
        book[8] = [entry(0, fill=102.), entry(2)]
        orders = F.build(a, book, {}, policy(focus_pullback=True))[8]
        resolved = F.resolve(orders, 8, {0: 1, 1: 7})
        self.assertEqual([e[1] for e in sorted(resolved)], [1, 0, 2])
        self.assertEqual(sum(e[1] == 0 for e in resolved), 1)
        self.assertEqual(next(e for e in resolved if e[1] == 0)[5], 'close')
        both = F.build(a, [row if d != 8 else [] for d, row in enumerate(book)], {},
                       policy(focus_pullback=True))[8]
        self.assertEqual([e[1] for e in sorted(F.resolve(both, 8, {0: 2, 1: 7}))], [1, 0])

    def test_leader_pullback_and_breakout_are_required(self):
        for key, index, value in (('e9', 8, 95.), ('e50', 8, 100.),
                                  ('e21', 3, 200.), ('low', slice(5, 8), 100.),
                                  ('close', 7, 95.), ('close', 8, 101.)):
            with self.subTest(key=key, index=index):
                a, book = self.setup_market()
                a[key][index, 0] = value
                orders = F.build(a, book, {}, policy(focus_pullback=True))[8]
                self.assertFalse(any(e[1] == 0 for e in F.resolve(orders, 8, {0: 1})))

    def test_nominated_uses_only_prior_twenty_days_and_falls_behind_original(self):
        a, book = self.setup_market()
        book[8] = [entry(2)]
        picks = {str(a['days'][1]): list(a['codes'][:2])}
        rules = policy(focus_pullback=True, nominated_pullback=True)
        orders = F.build(a, book, picks, rules)[8]
        chosen = sorted(F.resolve(orders, 8, {0: 2}))
        self.assertEqual([(e[1], e[5]) for e in chosen], [(0, F.K1), (2, 'close'), (1, F.K1B)])
        self.assertFalse(any(e[5] == F.K1B for e in F.build(a, book, {str(a['days'][8]):
                             [a['codes'][0]]}, rules)[8]))

    def test_ema50_is_causal_and_configuration_leaves_default_off(self):
        from studies.trader_screens import screens
        a, _ = self.setup_market()
        np.testing.assert_array_equal(screens.ema(a['close'][:9], 50), screens.ema(a['close'], 50)[:9])
        base = wf05_engine.Rules()
        self.assertFalse(base.focus_pullback or base.nominated_pullback)
        self.assertTrue(E.validate_plan({'line': 'joint', 'candidates': {'F3': {'trade': {
            'focus_pullback': True, 'nominated_pullback': True, 'probe_stop_1r': True}}}},
            {'selection_years': ['2024', '2025']}))

    def test_net_increment_removal_pairs_trades_and_keeps_financing_residual(self):
        from studies.martin_luk import rflow_credibility as C
        def account(end, pnls):
            return {'curve': {'equity': [1., end]}, 'trades': [dict(code=code, entry='2025-01-02',
                side=1, pnl=pnl) for code, pnl in pnls]}
        base = account(2., [('A', .6), ('B', .5)])
        trial = account(2.2, [('A', 1.), ('C', .3)])
        self.assertEqual([r['code'] for r in C.increments(trial, base)], ['A', 'C', 'B'])
        self.assertAlmostEqual(C.without_top(trial, base), -.2)
        self.assertAlmostEqual(C.without_top(trial, base, 3), -.5)

    def test_stop_exactly_matches_unchanged_e6c_entry_book(self):
        from studies.martin_luk import ie47_e1 as IE
        for low, adr in ((101.8, 8.), (99., 8.), (90., 8.), (90., 16.), (90., 1.)):
            with self.subTest(low=low, adr=adr):
                a, _ = self.setup_market()
                a['low'][8, 0], a['adr'][7, 0] = low, adr
                original = IE.entry_book(a, {str(a['days'][7]): [a['codes'][0]]}, **IE.E6['E6c'])[0][8]
                expected = original[0][4] if original else None
                self.assertEqual(F.close_stop(102., low, adr), expected)


if __name__ == '__main__':
    unittest.main()
