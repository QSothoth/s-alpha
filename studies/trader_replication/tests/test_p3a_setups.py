"""Shared setup knobs through the same entry, execution and pending-order paths as the board."""
import unittest

import numpy as np

from studies.trader_replication import fast_lab as FL, invariants as I, study as ST, twin_kit as TK


class FixedPivot(ST.SetupStudy):
    causal_kinds = (*ST.SetupStudy.causal_kinds, 'fixture_c')

    def causal_pattern(self, A, cfg, kind):
        F = A['F']
        return np.isfinite(F.c), ST.lag(F.h)


CFG = dict(setups=['fixture_c'], entry='causal_stop', priority='turnover',
           pool=dict(turnover=1e6, adr=0., above50=False), max_new=2, max_stop=.30,
           rule_opts=dict(max_new_all=2, max_open=8, gross_cost=True, strict_batch_gross=True, trail=''))


def close_panel():
    panel = I.board_panel(benchmarks=True)
    for d in (260, len(panel['days']) - 5, len(panel['days']) - 1):
        p = panel['close'][d-1, :3]
        panel['open'][d, :3] = p * 1.10
        panel['close'][d, :3] = panel['raw_close'][d, :3] = p * 1.15
        panel['low'][d, :3] = p * 1.07
        panel['high'][d, :3] = p * 1.16
        panel['volume'][d, :3] *= 4
        panel['turnover'][d, :3] = panel['volume'][d, :3] * panel['close'][d, :3]
    return panel


class SetupKnobs(unittest.TestCase):
    def test_buffer_matches_resting_book_and_respects_cap(self):
        panel = I.board_panel()
        st = FixedPivot()
        base = st.build(I.array_view(panel, 'us'), CFG)[0]
        zero = st.build(I.array_view(panel, 'us'), dict(CFG, stop_buffer_adr=0.))[0]
        self.assertEqual(base, zero)
        buffered = dict(CFG, stop_buffer_adr=.1, stop_buffer_adr_by_kind={'fixture_c': .25})
        A = I.array_view(panel, 'us')
        orders, _ = st.next_orders(ST.with_next_session(A), buffered)
        self.assertTrue(orders)
        j = list(A['codes']).index(orders[0]['code'])
        opening = A['high'][-1, j]
        stop = A['low'][-1, j] - .25 * A['adr'][-1, j] / 100 * A['close'][-1, j]
        self.assertEqual(orders[0]['stop'], ST.bounded_stop(opening, stop, .30, .01))
        capped, _ = st.next_orders(ST.with_next_session(A), dict(buffered, max_stop=.02))
        self.assertAlmostEqual(capped[0]['stop'], opening * .98)
        entries = st.build(A, buffered)[0]
        pairs = [(a, b) for x, y in zip(base, entries) for a, b in zip(x, y)]
        self.assertTrue(any(b[4] < a[4] for a, b in pairs))
        self.assertTrue(all(a[:4] == b[:4] for a, b in pairs))

        def build(p, end):
            return I.strategy_replay(st, buffered, p, 'us', end)

        replay = build(panel, None)
        I.compare_prefix(build, panel, [panel['days'][i] for i in (255, 265)], replay)
        I.same_day(build, panel, replay)

    def test_close_ep_prefix_rank_and_fill(self):
        panel = close_panel()
        st = FixedPivot()
        cfg = dict(CFG, setups=['ep_c'], entry_by_kind={'ep_c': 'close_causal'},
                   ep_pool=dict(price=5., turnover=1e6), ep_c=dict(gap=.08, green=True, cloc_min=.6, vol_mult=2.))
        A = I.array_view(panel, 'us')
        entries, rules, _, _ = st.build(A, cfg)
        self.assertNotIn('ep_c', rules.intraday_kinds)
        self.assertEqual(st.next_orders(ST.with_next_session(A), cfg), ([], [{'setup': 'ep_c', 'at': 'close'}]))
        self.assertEqual(len(entries[260]), 3)
        for e in entries[260]:
            self.assertEqual(e[3], panel['close'][260, e[1]])
            self.assertIsNone(e[6])
            self.assertLess(e[4], e[3])

        def build(p, end):
            return I.strategy_replay(st, cfg, p, 'us', end)

        base = build(panel, None)
        self.assertTrue(any(e[2] == 'close' for row in base['events'] for e in row))
        I.compare_prefix(build, panel, [panel['days'][i] for i in (255, 265)], base)
        I.same_day(build, panel, base)
        variant = I.perturb(panel, 260, 'volume')
        after = build(variant, None)
        both = {e[1] for e in entries[260]} & {e[1] for e in after['entries'][260]}
        self.assertTrue(both)
        self.assertEqual([(e[1], e[0]) for e in entries[260] if e[1] in both],
                         [(e[1], e[0]) for e in after['entries'][260] if e[1] in both])

        lab = FL.LabSession(I.array_view(panel, 'us'), systems={'fixture': (st, CFG)})
        change = dict(setups=cfg['setups'], entry_by_kind=cfg['entry_by_kind'], ep_pool=cfg['ep_pool'], ep_c=cfg['ep_c'])
        lab.run('fixture')
        how, hot = lab.run('fixture', change)
        cold = TK.replay(st, cfg, I.array_view(panel, 'us'), *FL.SELECTION)
        self.assertEqual(how['path'], 'rebuild')
        self.assertTrue(cold['trades'])
        self.assertEqual(FL.ledger_hash(hot['trades']), FL.ledger_hash(cold['trades']))
        self.assertEqual(FL.curve_hash(hot['curve']), FL.curve_hash(cold['curve']))

    def test_validator_rejects_close_inputs_for_open_or_invalid_buffer(self):
        st = FixedPivot()
        for value in (-.1, float('nan'), float('inf')):
            for change in (dict(stop_buffer_adr=value), dict(stop_buffer_adr_by_kind={'fixture_c': value})):
                cfg = dict(CFG, **change)
                self.assertTrue(FL.config_problems(st, CFG, cfg, FL.LOCK_END))
                with self.assertRaisesRegex(ValueError, 'stop_buffer_adr'):
                    st.build(I.array_view(I.board_panel(), 'us'), cfg)
        cfg = dict(CFG, setups=['ep_c'], entry_by_kind={'ep_c': 'open_causal'}, ep_c={'rvol': 2.})
        self.assertTrue(FL.config_problems(st, CFG, cfg, FL.LOCK_END))
        with self.assertRaisesRegex(ValueError, 'cannot read'):
            st.build(I.array_view(I.board_panel(), 'us'), cfg)
        with self.assertRaisesRegex(ValueError, 'map setup names'):
            st.stop_buffers(dict(CFG, stop_buffer_adr_by_kind=None))

    def test_close_entries_cannot_be_declared_intraday(self):
        st = FixedPivot()
        panel = close_panel()
        for mode, entry in (
            ('close_causal', {'entry_by_kind': {'ep_c': 'close_causal'}}),
            ('close', {'entry': 'close'}),
        ):
            with self.subTest(mode=mode):
                cfg = dict(CFG, setups=['ep_c'], rule_opts={**CFG['rule_opts'], 'intraday_kinds': ['ep_c']},
                           **entry)
                message = rf'ep_c.*\b{mode}\b.*rule_opts\.intraday_kinds'
                with self.assertRaisesRegex(ValueError, message):
                    st.build(I.array_view(panel, 'us'), cfg)
                self.assertRegex('\n'.join(FL.config_problems(st, CFG, cfg, FL.LOCK_END)), message)

    def test_close_breakout_requires_a_close_above_the_resting_pivot(self):
        panel = I.board_panel()
        d = 260
        pivot = panel['high'][d-1, :2].copy()
        panel['open'][d, :2], panel['low'][d, :2], panel['high'][d, :2] = pivot * .98, pivot * .97, pivot * 1.02
        panel['close'][d, :2] = panel['raw_close'][d, :2] = pivot * np.array([.99, 1.01])
        st = FixedPivot()
        cfg = dict(CFG, entry_by_kind={'fixture_c': 'close_causal'})
        entries, rules, _, _ = st.build(I.array_view(panel, 'us'), cfg)
        expected = [(1, panel['close'][d, 1], 'fixture_c', None)]
        self.assertEqual([(e[1], e[3], *e[5:7]) for e in entries[d] if e[1] < 2], expected)
        self.assertNotIn('fixture_c', rules.intraday_kinds)

    def test_inside_pivot_uses_only_the_completed_inside_day(self):
        from studies.marios_stamatoudis.replicate import Marios

        panel = I.board_panel()
        d, j = 260, 0
        panel['high'][d-2, j], panel['low'][d-2, j] = 120., 90.
        panel['high'][d-1, j], panel['low'][d-1, j] = 110., 95.
        panel['close'][d-1, j] = panel['raw_close'][d-1, j] = 109.
        A = I.array_view(panel, 'us')
        st = Marios()
        _, default = st.causal_pattern(A, {}, 'flag_c')
        cfg = {'flag_c': {'pivot': 'inside_high'}}
        _, inside = st.causal_pattern(A, cfg, 'flag_c')
        self.assertGreaterEqual(default[d, j], 120.)
        self.assertEqual(inside[d, j], 110.)
        changed = I.array_view(I.perturb(panel, d, 'high'), 'us')
        _, after = st.causal_pattern(changed, cfg, 'flag_c')
        np.testing.assert_array_equal(inside[:d+1], after[:d+1])

    def test_etf_gates_are_prior_close_and_fall_back_on_non_us(self):
        st = FixedPivot()
        panel = close_panel()
        cfg = dict(etf_tier=0, etf_stage=0.)
        for market in ('us', 'hk', 'cn'):
            d = len(panel['days']) - 5
            A = I.array_view(panel, market)
            before = st.market_ok(A, cfg)
            self.assertEqual(before.shape, A['days'].shape)
            self.assertEqual(st.market_ok(ST.with_next_session(A), cfg)[:-1].tolist(), before.tolist())
            changed = I.perturb(panel, d, 'benchmark:US.QQQ')
            after = st.market_ok(I.array_view(changed, market), cfg)
            np.testing.assert_array_equal(before[:d+1], after[:d+1])
        A = I.array_view(panel, 'us')
        burst = ST.BurstStudy()
        np.testing.assert_array_equal(burst.market_ok(A, dict(cfg, filter='light')),
                                      burst.market_ok(A, {'filter': 'light'}) & st.market_ok(A, cfg))
