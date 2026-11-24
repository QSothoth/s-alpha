import unittest
from types import SimpleNamespace

import numpy as np

from studies.trader_replication import allocation, fast_lab as FL, invariants as I, study as ST, system as Y, twin_kit as TK
from studies.trader_replication.execution import RestingOrder, reserve_funded_prefix
from studies.trader_replication.tests.test_p3a_setups import CFG, FixedPivot
from studies.trader_replication.tests.test_shared_base import DAYS, bar, book, market


class PreferencePivot(FixedPivot):
    def pref_raw(self, A, cfg):
        return A['close'] / 100.


def position_rules(**options):
    return Y.rules_with(Y.Rules(), **dict(dict(trail='', trims=(), risk=.02, max_position=.30, max_open=3,
        max_new_all=3, max_gross=1.1, gross_cost=True, strict_batch_gross=True, margin_rate=0.), **options))


class AllocationTests(unittest.TestCase):
    def test_open_gap_replacement_ignores_the_sold_stocks_close(self):
        # The opening gap leaves little uncommitted room at the 1.01x cap.
        # Risk-only margin binds when a half sale funds the replacement.
        for action, max_open in (('half', 4), ('full', 3)):
            release_settings = {'trial_gross': 1., 'haircut': .5}
            for margin, release in ((True, {}), (False, release_settings), (True, release_settings),
                                    (False, dict(release_settings, r=0.))):
                with self.subTest(action=action, margin=margin, release=bool(release)):
                    rules = position_rules(intraday_kinds=('early',), max_open=max_open, max_gross=1.01,
                        max_position=.30, risk=.05, winner_margin=margin, release=release,
                        rotate={'mode': 'open_gap', 'action': action})

                    def opening(close):
                        px = market(days=6, names=4)
                        for j in range(3):
                            bar(px, 2, j, 400., 410., 390., 400.)
                        bar(px, 2, 0, 400., 410., 190., close)
                        rows = book(px, *((1, (j, j, 1, 100., 95., 'early')) for j in range(3)),
                                    (2, (0, 3, 1, 100., 92., 'early')))
                        run = I.replay(px, {}, rules, rows)
                        I.audit_capital(px, rules, *run)
                        trades, track = run[2], run[4]
                        sold = next(t for t in trades if t['code'] == 'US.A')
                        self.assertEqual(sold['executions'][1]['action'], 'rotate')
                        self.assertEqual(sold['executions'][1]['price'], 400.)
                        self.assertEqual(sold['executions'][1]['shares'], sold['executions'][0]['shares'] * (
                            .5 if action == 'half' else 1.))
                        new = next(t for t in trades if t['code'] == 'US.D')
                        fill = next(r for r in track['fill_gross'] if r['code'] == 'US.D')
                        self.assertEqual(fill['at'], 'open')
                        if release.get('r') == 0.:
                            self.assertGreater(fill['safe_gross'], 0.)
                        return new['executions'][0], fill

                    self.assertEqual(opening(200.), opening(400.))

    def test_reservation_overbooks_only_the_nightly_budget(self):
        orders = [RestingOrder(j, j, 1, 100., 95., 'rest') for j in range(3)]
        settings = dict(equity=1., gross=0., gross_cap=.25, max_open=2, max_new=1, weight=.15, risk=.02,
                        position_cap=.30, buy_cost=0., sell_cost=0.)
        normal = reserve_funded_prefix(orders, {}, **settings)
        wide = reserve_funded_prefix(orders, {}, overbook=2., **settings)
        self.assertEqual([o.j for o, _ in normal], [0])
        self.assertEqual([o.j for o, _ in wide], [0, 1])
        self.assertEqual(reserve_funded_prefix(orders, {}, top_k=1, overbook=2., **settings), normal)
        self.assertFalse(reserve_funded_prefix(orders, {}, extra_room=.06, overbook=2., **settings))

        px = market()
        px['resting_orders'] = [[], [tuple(vars(o).values()) for o in orders], [], [], [], []]
        rules = position_rules(resting='overbook', overbook=2., top_k=2, max_new_all=1, max_gross=.32)
        track = FL.LabSession.track()
        curve, _, trades = Y.simulate(px, {}, rules, book(px), DAYS[0], DAYS[5], audit=True, track=track)
        self.assertEqual([(t['code'], t['entry']) for t in trades], [('US.A', DAYS[1])])
        self.assertTrue(curve[-1] < 1.)
        self.assertEqual(track['entry_attempts'][1]['reason'], 'daily_all')
        self.assertEqual(track['allocation_orders'][2][3], 'top_k')
        self.assertTrue(any(row[-1] for row in track['allocation_orders']))
        self.assertLessEqual(track['fill_gross'][0]['gross'], rules.max_gross)

    def test_winner_release_and_independent_capital_audit(self):
        px = market(days=7, names=4)
        for d in range(2, 7):
            bar(px, d, 0, 116., 117., 115., 116.)
        rows = book(px, (1, (0, 0, 1, 100., 95., 'early')), (3, (0, 1, 1, 100., 95., 'early')),
                    (4, (0, 2, 1, 100., 95., 'early')), (5, (0, 3, -1, 100., 105., 'early')))
        rules = position_rules(intraday_kinds=('early',), max_open=4, winner_only_leverage=True,
                               release={'trial_gross': .4, 'haircut': .25, 'line': 'line'})
        ema = {'line': np.full_like(px['close'], 110.)}
        result = I.replay(px, ema, rules, rows)
        curve, dates, trades, audit, track = result
        I.audit_capital(px, rules, *result, ema=ema)
        self.assertEqual(len(trades), 3)
        last = track['fill_gross'][-1]
        self.assertGreater(last['safe_gross'], 0.)
        self.assertGreater(last['gross'], .4)
        last['risky_gross'] = 0.
        with self.assertRaisesRegex(I.Violation, 'reported risky/safe gross disagrees'):
            I.audit_capital(px, rules, curve, dates, trades, audit, track, ema=ema)
        tighter = position_rules(release={'trial_gross': .35, 'haircut': .25, 'line': 'line'})
        with self.assertRaisesRegex(I.Violation, 'weighted trial gross'):
            I.audit_capital(px, tighter, *result, ema=ema)

    def test_invalid_allocator_options_are_rejected_before_exploration(self):
        st = FixedPivot()
        for options, message in (({'overbook': True}, 'overbook'), ({'overbook': float('inf')}, 'overbook'),
                                 ({'top_k': -1}, 'top_k'), ({'release': {'haircut': 1.1}}, 'release.haircut'),
                                 ({'rotate': {'mode': 'touch'}}, 'rotate.mode'),
                                 ({'rotate': {'daily_max': False}}, 'rotate.daily_max')):
            with self.subTest(options=options):
                cfg = dict(CFG, rule_opts={**CFG['rule_opts'], **options})
                self.assertRegex('\n'.join(FL.config_problems(st, CFG, cfg, FL.LOCK_END)), message)
        with self.assertRaisesRegex(ValueError, 'score_floor'):
            st.build(I.array_view(I.board_panel(), 'us'), dict(CFG, score_floor=float('nan')))

    def test_setup_study_floor_and_resting_book_hot_and_cold_match(self):
        panel = I.board_panel()
        st = PreferencePivot()
        base = dict(CFG, pref_model='fixture.json')
        change = dict(score_floor=.24, rule_opts={'overbook': 1.5, 'top_k': 3, 'risk': .02,
                                                  'rotate': {'mode': 'open_gap', 'gain_max': .02}})
        cfg = FL.merge(base, change)
        A = I.array_view(panel, 'us')
        entries, rules, _, _ = st.build(A, cfg)
        self.assertFalse(any(entries))
        rests = A['resting_orders']
        flat = [(d, e[1]) for d, row in enumerate(rests) for e in row]
        self.assertTrue(flat)
        self.assertTrue(all(A['close'][d - 1, j] >= 24. for d, j in flat))
        self.assertEqual(rules.resting, 'overbook')
        a = 270
        prefix = I.array_view(I.prefix(panel, panel['days'][a - 1]), 'us')
        orders, _ = st.next_orders(ST.with_next_session(prefix), cfg, engine=True)
        self.assertEqual(orders, rests[a])

        lab = FL.LabSession(I.array_view(panel, 'us'), systems={'fixture': (st, base)})
        lab.run('fixture')
        how, hot = lab.run('fixture', change)
        cold = TK.replay(st, cfg, I.array_view(panel, 'us'), *FL.SELECTION)
        self.assertEqual(how['path'], 'rebuild')
        self.assertTrue(cold['trades'])
        self.assertEqual(FL.ledger_hash(hot['trades']), FL.ledger_hash(cold['trades']))
        self.assertEqual(FL.curve_hash(hot['curve']), FL.curve_hash(cold['curve']))

    def test_rotation_modes_through_prefix_and_same_day_checks(self):
        panel = I.board_panel()
        d = len(panel['days']) - 5
        for field in ('open', 'high', 'low', 'close', 'raw_close'):
            panel[field][:, :2] = {'high': 101., 'low': 99.}.get(field, 100.)

        class RotationStudy:
            def __init__(self, mode):
                self.mode = mode

            def build(self, A, cfg, trace):
                rows = book(dict(dates=A['days']), (d - 3, (0, 0, 1, 100., 95., 'go')))
                options = dict(max_open=1, intraday_kinds=('go',), rotate={'mode': self.mode, 'gain_max': .01})
                if self.mode == 'next_open':
                    options['resting'] = 'funded_prefix'
                    A['resting_orders'] = [[] for _ in rows]
                    if d < len(rows):
                        A['resting_orders'][d] = [(0, 1, 1, 100., 95., 'rest')]
                elif d < len(rows):
                    price = A['close' if self.mode == 'close' else 'open'][d, 1]
                    rows[d] = [(0, 1, 1, price, 85., 'close' if self.mode == 'close' else 'go')]
                mask = np.zeros_like(A['close'], dtype=bool)
                return rows, position_rules(**options), mask, ~mask

            def px(self, A):
                return dict(A, dates=A['days'])

            def ema_inputs(self, A, pool, rules):
                return {}

        for mode in ('close', 'next_open', 'open_gap'):
            with self.subTest(mode=mode):
                st = RotationStudy(mode)

                def build(bars, end):
                    return I.strategy_replay(st, {}, bars, 'us', end)

                base = build(panel, None)
                I.compare_prefix(build, panel, [panel['days'][d - 1], panel['days'][d]], base)
                I.same_day(build, panel, base)
                old, new = base['trades']
                self.assertEqual(old['why'], 'rotate')
                self.assertEqual(old['exit'], new['entry'])
                phase = 'close' if mode == 'close' else 'open'
                self.assertEqual([e[2] for e in base['events'][d]], [phase, phase])

    def test_rotation_markouts_and_censoring(self):
        A = I.board_panel()
        d, h = 260, 5
        c, other = map(str, A['codes'][:2])
        day = str(A['days'][d])
        sale = dict(day=day, code=c, price=100., incoming=other, incoming_kind='rest')
        A['close'][d + h, 0] = 102.
        run = FL.rotation_attribution(A, [dict(entry=day, code=other, kind='rest', side=1, why='stop',
            ret_invested=.05, r=1.5)], {'rotations': [sale]}, str(A['days'][d + h]))
        self.assertTrue(run['rows'][0]['filled'])
        self.assertEqual(run['rows'][0]['new_r'], 1.5)
        self.assertAlmostEqual(run['summary']['5']['median'], .03)
        self.assertEqual(run['summary']['5']['positive'], 1.)
        self.assertIsNone(run['summary']['10']['mean'])

    def test_rotation_needs_an_admissible_replacement_and_respects_cooldown(self):
        px = market()
        rules = position_rules(max_open=1, intraday_kinds=('early',), rotate={'mode': 'open_gap', 'cooldown': 1})
        track = FL.LabSession.track()
        rows = book(px, (1, (0, 0, 1, 100., 95., 'early')), (2, (0, 1, 1, 100., 101., 'early')),
                    (3, (0, 1, 1, 100., 95., 'early')), (4, (0, 0, 1, 100., 95., 'early')))
        _, _, trades = Y.simulate(px, {}, rules, rows, DAYS[0], DAYS[5], audit=True, track=track)
        self.assertEqual([(t['code'], t['entry'], t['why']) for t in trades],
                         [('US.A', DAYS[1], 'rotate'), ('US.B', DAYS[3], 'end')])
        self.assertEqual([x['reason'] for x in track['entry_attempts']],
                         ['filled', 'invalid_stop', 'filled', 'rotation_cooldown'])
        self.assertEqual(len(track['rotations']), 1)

    def test_half_rotation_frees_capital_without_freeing_a_slot(self):
        px = market()
        rows = book(px, (1, (0, 0, 1, 100., 95., 'early')), (2, (0, 1, 1, 100., 95., 'early')))
        for slots, expected in ((1, 1), (2, 2)):
            rules = position_rules(max_open=slots, max_gross=.32, intraday_kinds=('early',),
                                   rotate={'mode': 'open_gap', 'action': 'half'})
            track = FL.LabSession.track()
            _, _, trades = Y.simulate(px, {}, rules, rows, DAYS[0], DAYS[5], audit=True, track=track)
            self.assertEqual(len(trades), expected)
            self.assertEqual(len(track.get('rotations', ())), expected - 1)
            if slots == 2:
                sold = next(t for t in trades if t['code'] == 'US.A')['executions']
                self.assertEqual([x['action'] for x in sold], ['entry', 'rotate', 'end'])
                self.assertAlmostEqual(sold[1]['shares'], sold[0]['shares'] / 2)

    def test_rotation_filters_and_winner_confirmation_only_read_through_cut(self):
        close = np.array([[100., 100.], [102., 104.], [99., 107.], [120., 110.]])
        q = SimpleNamespace(side=1, size=1., j=0, d0=0, fill=100., stop0=95., confirmed=False, adds=0, sig_adds=0)
        opts = allocation.rotate_options(dict(mode='open_gap', min_days=2, unconfirmed_only=True,
            no_adds_only=True, rmax_r=1., gain_max=.01, below_line='line', score='pref', score_gap=5.))
        session = np.arange(4)
        line = np.full_like(close, 101.)
        args = (opts, [q], 2, close, session, ['OLD', 'NEW'], 3, line, close, 1)
        self.assertIs(allocation.rotation_victim_of(*args), q)
        q.adds = 1
        self.assertIsNone(allocation.rotation_victim_of(*args))
        close[1, 0] = 107.
        for mode, expected in (('r_ge', False), ('confirmed', True)):
            self.assertEqual(allocation.safe_long(100., 95., 0, close[:, 0], line[:, 0], 2,
                allocation.release_options({'safe': mode})), expected)
