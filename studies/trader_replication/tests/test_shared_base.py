"""The shared stock base: entry-day stops, phases, reservation, exposure, winner management, intents and stages."""
from dataclasses import asdict
import inspect
from itertools import product
import json
from types import SimpleNamespace
import unittest
from unittest import mock

import numpy as np

from studies.trader_replication import exposure as XP, features, invariants as I, runner, stage, study, system as Y
from studies.trader_replication.contract import Timing
from studies.trader_replication.execution import ExecutionAudit, RestingOrder, reserve_funded_prefix

DAYS = np.busday_offset('2024-01-02', np.arange(9)).astype(str)
ALL_PHASES = Timing(paths=(Timing('prior_close', 'prior_close', 'open'),
                           Timing('prior_close', 'prior_close', 'intraday'),
                           Timing('close', 'prior_close', 'close', proxy='preclose')))


def market(days=6, names=3):
    shape = (days, names)
    return dict(dates=DAYS[:days], codes=np.array([f'US.{c}' for c in 'ABCDEFGH'[:names]]),
                open=np.full(shape, 100.), high=np.full(shape, 101.), low=np.full(shape, 99.),
                close=np.full(shape, 100.))


def bar(px, d, j, o, h, l, c):
    for key, value in zip(('open', 'high', 'low', 'close'), (o, h, l, c)):
        px[key][d, j] = value


def book(px, *orders):
    rows = [[] for _ in px['dates']]
    for d, e in orders:
        rows[d].append(e)
    return rows


def free(**options):
    """AccountRules without costs, trims or the default trail."""
    return Y.AccountRules(**dict(dict(trail='', trims=(), buy_cost=0., sell_cost=0., margin_rate=0., risk=.01,
                                      max_position=1., max_gross=3., intraday_kinds=('go',)), **options))


def replay(px, rules, rows=None, ema=None, end=None, track=None, **options):
    audit = ExecutionAudit(ALL_PHASES)
    track = {} if track is None else track
    result = Y.simulate(px, ema or {}, rules, rows or book(px), px['dates'][0], end or px['dates'][-1], audit=True,
                        track=track, execution_audit=audit, **options)
    return SimpleNamespace(curve=result[0], trades=result[2], audit=audit, track=track)


def fills(trade):
    return [(e['action'], str(e['time']), e['price']) for e in trade['executions'] if e['action'] != 'end']


class EntryDayStopTests(unittest.TestCase):
    def setUp(self):
        self.px = market()
        self.rules = Y.Rules(trail='', trims=(), intraday_kinds=('go',))

    def one(self, fill, low, kind='go', stop=98., day_exit=None, side=1, high=104., close=103., **options):
        bar(self.px, 1, 0, 100., high, low, close)
        rows = book(self.px, (1, (0, 0, side, fill, stop, kind, day_exit)))
        return replay(self.px, self.rules, rows, **options)

    def test_open_fill_stops_at_98_and_99_stays(self):
        self.assertEqual(fills(self.one(100., 96.).trades[0])[1], ('stop_day0', DAYS[1], 98.))
        self.assertEqual(self.one(100., 99.).trades[0]['why'], 'end')

    def test_the_stop_level_itself_is_a_touch(self):
        self.assertEqual(self.one(100., 98.).trades[0]['why'], 'stop_day0')

    def test_intraday_fill_is_conservative_and_path_unknown(self):
        run = self.one(102., 96.)
        self.assertEqual(run.trades[0]['why'], 'stop_day0')
        self.assertEqual(run.audit.path_unknown, [('US.A', 1)])

    def test_short_stops_on_the_high(self):
        run = self.one(100., 99., side=-1, stop=103., high=104.)
        self.assertEqual(fills(run.trades[0])[1], ('stop_day0', DAYS[1], 103.))

    def test_close_entry_never_reads_its_own_low(self):
        self.assertEqual(self.one(103., 90., kind='at_close').trades[0]['why'], 'end')

    def test_supplied_day_exit_takes_precedence(self):
        self.assertEqual(fills(self.one(100., 96., day_exit=97.).trades[0])[1][2], 97.)

    def test_no_configuration_can_switch_it_off(self):
        self.assertNotIn('entry_day_stop', asdict(Y.AccountRules()))
        with self.assertRaises(TypeError):
            Y.rules_with(Y.Rules(), entry_day_stop=False)
        self.assertIs(inspect.signature(Y.simulate).parameters['entry_day_stop'].default, True)
        self.assertNotIn('entry_day_stop', inspect.getsource(runner))
        self.assertEqual(self.one(100., 96., entry_day_stop=False).trades[0]['why'], 'end')      # reproduction only

    def test_account_rules_keep_it_and_the_invariant(self):
        self.rules = free(confirm_r=1., proof_targets=(.3,), trial_weight=.1)
        self.assertEqual(self.one(100., 96., ema={'e9': np.zeros((6, 3))}).trades[0]['why'], 'stop_day0')
        I.verify_entry_stop()


class SchemaTests(unittest.TestCase):
    def test_narrowest_schema(self):
        self.assertIs(type(Y.rules_with(Y.Rules(), risk=.01)), Y.Rules)
        self.assertIs(type(Y.rules_with(Y.Rules(), winner_only_leverage=True)), Y.WorkflowRules)
        self.assertIs(type(Y.rules_with(Y.Rules(), stale_days=5)), Y.AccountRules)

    def test_legacy_module_reexports_the_same_objects(self):
        from studies.martin_luk import rflow_focus, rflow_lifecycle, wf05_engine
        self.assertIs(wf05_engine.Rules, Y.WorkflowRules)
        self.assertIs(wf05_engine.simulate, Y.simulate)
        self.assertIs(rflow_focus.resolve, Y.resolve_focus)
        self.assertIs(rflow_lifecycle.resolve, Y.resolve_lifecycle)

    def test_json_round_trip(self):
        rules = free(exposure=XP.MW_B | dict(index='tier'), gross_cost=True, strict_batch_gross=True,
                     next_open_actions=('trim', 'exit'), confirm_r=1., proof_targets=(.3,), phase_by_kind={'go': 'open'})
        values = json.loads(json.dumps(asdict(rules)))
        again = Y.AccountRules(**values)
        self.assertEqual(again.proof_targets, (.3,))
        self.assertEqual(again.next_open_actions, ('trim', 'exit'))
        self.assertEqual(XP.ExposureEnvelope.from_options(again.exposure).open_slots, (5, 7, 8))

    def test_study_configurations_reach_the_account_mechanisms(self):
        values = study.Study().trade({'trade': {'rule_opts': {'stale_days': 5, 'trail': ''}}})
        self.assertIsInstance(values, Y.AccountRules)
        self.assertEqual(values.stale_days, 5)

    def test_bad_settings_are_rejected(self):
        for bad in (dict(confirmed_stop='entry_low'), dict(proof_targets=(.3,)), dict(next_open_actions=('buy',)),
                    dict(resting='every'), dict(exposure=XP.MW_B), dict(close_trail='e9', trail='e9'),
                    dict(phase_by_kind={'go': 'noon'})):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                free(**bad)
        with self.assertRaisesRegex(ValueError, 'missing named inputs'):
            replay(market(), free(close_trail='e9'))
        with self.assertRaisesRegex(ValueError, 'do not combine'):
            replay(market(), free(), next_open=True)


class PhaseTests(unittest.TestCase):
    def race(self, high, **options):
        px = market()
        bar(px, 1, 0, 100., 100., 99., 100.)
        bar(px, 1, 1, 100., high, 99., 100.)
        orders = [(1, (5., 0, 1, 100., 95., 'gap', None))]          # the worse priority, and at the open
        if high >= 102.:
            orders.append((1, (1., 1, 1, 102., 95., 'touch', None)))
        rules = free(max_new_all=1, max_open=1, phase_by_kind={'gap': 'open', 'touch': 'intraday'}, **options)
        return replay(px, rules, book(px, *orders)).trades

    def test_open_settles_first_without_a_priority_prefix(self):
        quiet, touched = self.race(101.), self.race(103.)
        self.assertEqual([t['code'] for t in touched], ['US.A'])
        self.assertEqual([fills(t) for t in quiet], [fills(t) for t in touched])

    def test_invariant_holds_natively(self):
        phases = {'open': 'open', 'rest': 'intraday'}

        def orders(px, side):
            return I.competition_orders(px, side, open_first=False)

        with mock.patch.object(I, 'micro_rules', lambda **o: free(
                **dict(dict(max_open=3, max_new_all=3, gross_cost=True, strict_batch_gross=True, max_gross=2.,
                            max_position=.3, risk=.005, phase_by_kind=phases, intraday_kinds=('open', 'rest')), **o))):
            I.verify_open_first(orders)

    def test_phase_is_declared_not_inferred_from_the_close(self):
        px = market()
        bar(px, 1, 0, 100., 104., 96., 102.)                        # the touch fills at what becomes the close
        rows = book(px, (1, (0, 0, 1, 102., 98., 'touch', None)))
        run = replay(px, free(intraday_kinds=(), phase_by_kind={'touch': 'intraday'}), rows)
        self.assertEqual(run.trades[0]['why'], 'stop_day0')
        self.assertEqual(run.audit.decisions[0].fill.phase, 'intraday')

    def test_wrong_or_missing_phase_is_an_error(self):
        px = market()
        rows = book(px, (1, (0, 0, 1, 100.5, 98., 'touch', None)))
        with self.assertRaisesRegex(ValueError, 'not a open fill'):
            replay(px, free(phase_by_kind={'touch': 'open'}), rows)
        with self.assertRaisesRegex(ValueError, 'no phase declared'):
            replay(px, free(phase_by_kind={'other': 'open'}), rows)

    def test_an_open_fills_stop_frees_nothing_for_a_later_touch(self):
        px = market()
        bar(px, 1, 0, 100., 101., 90., 95.)
        bar(px, 1, 1, 100., 103., 99., 100.)
        rows = book(px, (1, (0, 0, 1, 100., 95., 'gap', None)), (1, (1, 1, 1, 102., 98., 'touch', None)))
        run = replay(px, free(max_open=1, phase_by_kind={'gap': 'open', 'touch': 'intraday'}), rows)
        self.assertEqual([(t['code'], t['why']) for t in run.trades], [('US.A', 'stop_day0')])

    def test_next_open_by_action(self):
        px = market()
        bar(px, 3, 0, 104., 105., 103., 104.)
        out = np.zeros((6, 3), bool)
        out[2, 0] = True
        rows = book(px, (1, (0, 0, 1, 100., 95., 'at_close', None)))
        for actions, expected in (((), (DAYS[2], 100.)), (('exit',), (DAYS[3], 104.)), (('trim',), (DAYS[2], 100.))):
            with self.subTest(actions=actions):
                run = replay(px, free(exit_signal='out', next_open_actions=actions), rows, {'out': out})
                self.assertEqual(fills(run.trades[0])[-1][1:], expected)

    def test_next_open_entry_and_trim(self):
        px = market()
        bar(px, 2, 0, 101., 102., 100., 101.)
        bar(px, 4, 0, 103., 104., 102., 103.)
        trim = np.zeros((6, 3), bool)
        trim[3, 0] = True
        rows = book(px, (1, (0, 0, 1, 100., 95., 'at_close', None)))
        rules = free(trim_signal='trim', trim_signal_frac=.5, next_open_actions=('entry', 'trim'))
        self.assertEqual(fills(replay(px, rules, rows, {'trim': trim}).trades[0]),
                         [('entry', DAYS[2], 101.), ('signal_trim', DAYS[4], 103.)])


class ReservationTests(unittest.TestCase):
    ACCOUNT = dict(equity=1., gross=0., gross_cap=.2, max_open=0, max_new=None, weight=.15, risk=.005,
                   position_cap=.3, buy_cost=0., sell_cost=0.)

    def orders(self, *widths):
        return [RestingOrder(float(i), i, 1, 100., 100. - w, 'rest') for i, w in enumerate(widths)]

    def test_prefix_stops_at_the_first_order_the_room_cannot_fund(self):
        got = reserve_funded_prefix(self.orders(2., 2., 10.), (), **self.ACCOUNT)
        self.assertEqual([o.j for o, _ in got], [0])            # the third would fit; it is behind an unfunded one
        self.assertAlmostEqual(got[0][1], .15)

    def test_slots_and_daily_count_apply_before_funding(self):
        account = dict(self.ACCOUNT, gross_cap=3.)
        orders = self.orders(10., 10., 10.)
        self.assertEqual(len(reserve_funded_prefix(orders, (), **dict(account, max_new=2))), 2)
        self.assertEqual([o.j for o, _ in reserve_funded_prefix(orders, (0,), **dict(account, max_open=2))], [1])
        self.assertEqual(reserve_funded_prefix(orders, (), **dict(account, max_new=0)), [])

    def engine(self, highs, orders, **options):
        px = market()
        for j, high in enumerate(highs):
            bar(px, 1, j, 100., high, 99.5, 100.)
        px['resting_orders'] = [[], orders, [], [], [], [], []]
        rules = free(**dict(dict(resting='funded_prefix', trial_weight=.15, risk=.005, max_gross=1.), **options))
        return replay(px, rules)

    def test_untriggered_money_goes_to_no_one(self):
        orders = [(0., 0, 1, 103., 99., 'rest'), (1., 1, 1, 102., 99., 'rest')]
        run = self.engine((101., 104., 101.), orders, max_gross=.2)     # the first never triggers
        self.assertEqual(run.trades, [])
        self.assertEqual([t['code'] for t in self.engine((104., 104., 101.), orders, max_gross=.2).trades], ['US.A'])

    def test_fill_at_the_open_or_the_trigger_never_above_the_reservation(self):
        order = RestingOrder(0., 0, 1, 102., 98., 'rest')
        self.assertEqual(order.fill(103., 105., 101.), 103.)
        self.assertEqual(order.fill(100., 102., 99.), 102.)
        self.assertIsNone(order.fill(100., 101.9, 99.))
        self.assertEqual(order.fill(97., 103., 96.), 102.)
        run = self.engine((103., 101., 101.), [(0., 0, 1, 102., 99., 'rest')], trial_weight=.05)
        entry = run.trades[0]['executions'][0]
        self.assertLessEqual(entry['shares'] * entry['price'], .05 + 1e-12)

    def test_open_fill_beats_a_better_ranked_touch(self):
        orders = [(0., 0, 1, 102., 99., 'rest'), (1., 1, 1, 100., 98., 'rest')]
        run = self.engine((103., 101., 101.), orders, max_open=0, max_new_all=2, max_gross=1.)
        self.assertEqual([x.code for x in run.audit.decisions if x.action == 'open'], ['US.B', 'US.A'])

    def test_resting_fill_gets_the_entry_day_stop(self):
        run = self.engine((103., 101., 101.), [(0., 0, 1, 102., 99.6, 'rest')])
        self.assertEqual(run.trades[0]['why'], 'stop_day0')
        self.assertEqual(run.audit.path_unknown, [('US.A', 1)])

    def test_next_session_book_is_reported_and_prefix_stable(self):
        px = market()
        px['resting_orders'] = [[], [], [], [(0., 2, 1, 105., 101., 'rest')], [], [], [(0., 1, 1, 106., 102., 'rest')]]
        rules = free(resting='funded_prefix', trial_weight=.1)
        short = replay(px, rules, end=DAYS[2], track=dict(pending_orders=[]))
        self.assertEqual([(o['code'], o['price']) for o in short.track['pending_orders']], [('US.C', 105.)])
        last = replay(px, rules, track=dict(pending_orders=[]))
        self.assertEqual([o['code'] for o in last.track['pending_orders']], ['US.B'])
        self.assertAlmostEqual(last.track['pending_orders'][0]['weight_max'], .1)

    def test_risk_is_not_clamped_at_half_a_percent(self):
        px = market()
        rows = book(px, (1, (0, 0, 1, 100., 90., 'go', None)))
        bought = replay(px, free(trial_weight=.5, risk=.02), rows).trades[0]['executions'][0]
        self.assertAlmostEqual(bought['shares'] * 100., .2)         # 2% at a 10% stop, not 0.5%
        bought = replay(px, free(trial_weight=.05, risk=.02), rows).trades[0]['executions'][0]
        self.assertAlmostEqual(bought['shares'] * 100., .05)


class ExposureTests(unittest.TestCase):
    def test_one_winner_in_ten_netting_a_gain_is_1x(self):
        pnls = [10.] + [-1.] * 9
        self.assertGreater(sum(pnls), 0)
        self.assertEqual(XP.feedback_status(pnls), 'negative')
        budget = XP.ExposureEnvelope().budget(gate_open=True, confirmed=1, feedback=XP.feedback_status(pnls))
        self.assertEqual(budget.entry_gross, 1.)

    def test_feedback_matches_the_lab_labels(self):
        from studies.martin_luk.flow.rounds.E2E2.diagnose import feedback
        for wins in range(11):
            for size in (.2, 1., 12.):
                pnls = [size] * wins + [-1.] * (10 - wins)
                ours = XP.feedback_status(pnls)
                self.assertEqual('normal' if ours == 'positive' else ours, XP.mw_b_feedback(feedback(pnls)[0]), pnls)

    def test_mw_b_equals_the_lab_budget(self):
        from studies.martin_luk.flow.lab import ar4
        envelope = XP.ExposureEnvelope.from_options(XP.MW_B)
        for held, label, tier in product(range(4), ('未满十笔', '正常', '两项弱', '仅胜率弱', '仅损益弱'), range(3)):
            gate = ar4.Exposure('MW-b', np.zeros((2, 3)))
            gate.observe_gate({'feedback': label}, 0, 0)
            base = Y.Rules(max_gross=(2.8, 1.8, 1.)[tier], max_new_all=(5, 5, 2)[tier], max_new_long=5, max_open=15)
            positions = {j: SimpleNamespace(side=1, fill=100., stop0=98.) for j in range(held)}
            lab, _ = gate.start(1, base, positions, np.full(3, 103.))
            got = envelope.budget(gate_open=True, confirmed=held, feedback=XP.mw_b_feedback(label), index_tier=tier)
            want = (lab.entry.max_gross, lab.entry.max_open, lab.entry.max_new_all)
            self.assertEqual((got.entry_gross, got.max_open, got.max_new_all), want, (held, label, tier))
            if held:
                self.assertEqual(got.add_gross, lab.proof.max_gross, (held, label, tier))

    def account(self, tier_at, **options):
        px = market(names=5)
        tiers = np.zeros(6, np.int8)
        tiers[tier_at] = 2
        rows = book(px, *[(2, (j, j, 1, 100., 98., 'go', None)) for j in range(5)])
        rules = free(exposure=dict(XP.MW_B, index='tier', fast='e9'), gross_cost=True, strict_batch_gross=True,
                     max_position=.2, **options)
        return replay(px, rules, rows, {'tier': tiers, 'e9': np.zeros((6, 5))}, track=dict(budgets=[]))

    def test_budget_reads_the_prior_close_alone(self):
        self.assertEqual(len(self.account(1).trades), 2)            # two a day under the weakest tier of d - 1
        self.assertEqual(len(self.account(2).trades), 3)            # the entry day's own tier is not read

    def test_first_session_and_shut_gate_take_nothing(self):
        px = market()
        rows = book(px, (0, (0, 0, 1, 100., 98., 'go', None)), (2, (0, 1, 1, 100., 98., 'go', None)))
        rules = free(exposure=dict(gate='on'), gross_cost=True, strict_batch_gross=True)
        ema = {'on': np.zeros(6, bool), 'e9': np.zeros((6, 3))}
        self.assertEqual(replay(px, rules, rows, ema).trades, [])

    def test_post_fee_gross_stays_inside_the_budget(self):
        px = market(names=5)
        rows = book(px, *[(2, (j, j, 1, 100., 99.5, 'go', None)) for j in range(5)])
        px['low'][2] = 99.8
        rules = free(exposure=dict(max_gross=2.8), gross_cost=True, strict_batch_gross=True, buy_cost=.002,
                     max_position=.6, risk=.05)
        run = replay(px, rules, rows, {'e9': np.zeros((6, 5))}, track=dict(fill_gross=[]))
        self.assertTrue(run.track['fill_gross'])
        self.assertLessEqual(max(x['gross'] for x in run.track['fill_gross']), 1. + 1e-9)

    def test_next_budget_is_reported(self):
        budgets = self.account(5).track['budgets']
        self.assertEqual(budgets[-1]['day'], '')
        self.assertEqual(budgets[-1]['max_new_all'], 2)

    def test_drawdown_defence(self):
        days = ['2024-01-02', '2024-02-01', '2024-03-01', '2024-04-02', '2024-05-01']
        guard = XP.DrawdownDefence()
        self.assertTrue(guard.active(days, [1., 1.1, 1.5, 1.8, 1.7], 1.5, 1.8))
        self.assertFalse(guard.active(days, [1., 1.1, 1.5, 1.8, 1.7], 1.54, 1.8))         # under 15% from the peak
        self.assertFalse(guard.active(days, [1.5, 1.6, 1.6, 1.8, 1.7], 1.5, 1.8))         # no 50% run before it
        self.assertFalse(guard.active([], [], .5, 1.))

    def test_drawdown_defence_matches_the_lab(self):
        from studies.martin_luk.flow.rounds.E2E5.signals import Drawdown
        days = [str(d) for d in np.busday_offset('2024-01-02', np.arange(260))]
        rng = np.random.default_rng(4)
        active = 0
        for _ in range(20):
            path = np.cumprod(1 + rng.normal(np.where(np.arange(260) < 160, .009, -.008), .03))
            lab, guard, peak, curve = Drawdown(days), XP.DrawdownDefence(), 1., []
            for value in path:
                peak = max(peak, value)
                ours = guard.active(days[:len(curve)], curve, value, peak)
                curve.append(float(value))
                self.assertEqual(ours, lab.close(curve)[0], len(curve))
                active += ours
        self.assertGreater(active, 0)


class WinnerTests(unittest.TestCase):
    def setUp(self):
        self.px = market(days=9, names=1)
        self.rows = book(self.px, (1, (0, 0, 1, 100., 95., 'go', None)))
        bar(self.px, 1, 0, 100., 103., 98., 102.)
        self.lines = {'e9': np.full((9, 1), 90.), 'e21': np.full((9, 1), 85.)}

    def flat(self, first, price):
        for d in range(first, 9):
            bar(self.px, d, 0, price, price + 1, price - 1, price)

    def run_rules(self, track=None, **options):
        return replay(self.px, free(**dict(dict(next_open_actions=('trim', 'exit')), **options)), self.rows,
                      self.lines, track=track)

    def test_stop_rises_to_the_entry_low_the_session_after_proof(self):
        self.flat(2, 106.)
        bar(self.px, 2, 0, 102., 107., 97.5, 106.)                  # under the entry low before it is proven
        bar(self.px, 4, 0, 104., 105., 97.9, 100.)
        run = self.run_rules(confirm_r=1., confirmed_stop='entry_low')
        self.assertEqual(fills(run.trades[0])[-1], ('stop', DAYS[4], 98.))

    def test_unproven_stop_stays_planned(self):
        self.flat(2, 102.)
        bar(self.px, 4, 0, 101., 102., 96., 101.)
        self.assertEqual(self.run_rules(confirm_r=1., confirmed_stop='entry_low').trades[0]['why'], 'end')

    def test_proof_adds_at_the_next_open_and_keeps_the_intraday_stop(self):
        self.flat(2, 106.)
        bar(self.px, 3, 0, 108., 109., 107., 108.)
        bar(self.px, 5, 0, 100., 101., 94., 99.)
        run = self.run_rules(confirm_r=1., proof_targets=(.5,), trial_weight=.15)
        self.assertEqual([x[:2] for x in fills(run.trades[0])],
                         [('entry', DAYS[1]), ('add', DAYS[3]), ('stop', DAYS[5])])
        added = run.trades[0]['executions'][1]
        self.assertEqual(added['price'], 108.)
        self.assertEqual(added['proof_day'], DAYS[2])
        decision = next(x for x in run.audit.decisions if x.action == 'add')
        self.assertEqual((decision.known.session, decision.known.phase, decision.fill.phase), (2, 'close', 'open'))
        self.assertEqual(fills(run.trades[0])[-1][2], 95.)

    def test_no_proof_on_the_entry_session(self):
        bar(self.px, 1, 0, 100., 111., 98., 110.)
        self.flat(2, 102.)
        run = self.run_rules(confirm_r=1., proof_targets=(.5,), trial_weight=.15)
        self.assertNotIn('add', [x[0] for x in fills(run.trades[0])])

    def test_proof_add_respects_gross_and_margin(self):
        self.flat(2, 106.)
        run = self.run_rules(confirm_r=1., proof_targets=(.5,), trial_weight=.15, max_gross=.15)
        self.assertNotIn('add', [x[0] for x in fills(run.trades[0])])

    def test_stale_is_persistent_not_one_day(self):
        self.flat(2, 100.)
        bar(self.px, 6, 0, 100., 103., 99., 102.)                   # day five in profit: kept
        bar(self.px, 8, 0, 99.5, 101., 99., 100.)
        self.assertEqual(fills(self.run_rules(stale_days=5, confirm_r=1.).trades[0])[-1], ('stale', DAYS[8], 99.5))

    def test_proven_position_is_never_stale(self):
        self.flat(2, 106.)
        for d in range(4, 9):
            bar(self.px, d, 0, 99., 100., 98.5, 99.)
        self.assertEqual(self.run_rules(stale_days=3, confirm_r=1.).trades[0]['why'], 'end')

    def test_trail_switches_to_the_slow_line_after_2r(self):
        self.flat(2, 111.)
        self.lines['e9'][3:] = 115.                                 # under the 9 EMA from day 3: ignored once wide
        self.lines['e21'][5:] = 112.
        run = self.run_rules(close_trail='e9', close_trail_wide='e21', close_trail_wide_r=2.)
        self.assertEqual(fills(run.trades[0])[-1], ('trail_wide', DAYS[6], 111.))

    def test_before_2r_the_fast_line_holds_and_needs_no_arming(self):
        self.flat(2, 102.)
        self.lines['e9'][2:] = 103.
        run = self.run_rules(close_trail='e9', close_trail_wide='e21')
        self.assertEqual(fills(run.trades[0])[-1], ('trail', DAYS[3], 102.))

    def test_each_winner_trim_once_and_one_a_day(self):
        self.flat(2, 116.)
        self.lines.update(climax=np.ones((9, 1), bool), extended=np.ones((9, 1), bool))
        run = self.run_rules(winner_trims=('climax', 'extended'), winner_trim_frac=.2)
        entry, first, second = run.trades[0]['executions'][:3]
        self.assertEqual([(first['action'], first['time']), (second['action'], second['time'])],
                         [('winner_trim', DAYS[3]), ('winner_trim', DAYS[4])])
        self.assertAlmostEqual(first['shares'], .2 * entry['shares'])
        self.assertAlmostEqual(second['shares'], .2 * .8 * entry['shares'])     # of the shares held
        self.assertEqual(sum(x[0] == 'winner_trim' for x in fills(run.trades[0])), 2)

    def test_trims_wait_for_3r(self):
        self.flat(2, 114.)
        self.lines['climax'] = np.ones((9, 1), bool)
        run = self.run_rules(winner_trims=('climax',))
        self.assertNotIn('winner_trim', [x[0] for x in fills(run.trades[0])])

    def test_defence_exits_on_the_fast_line_and_blocks_adds(self):
        self.flat(2, 106.)
        self.lines['e9'][:] = 90.
        with mock.patch.object(XP.DrawdownDefence, 'active', return_value=True):
            held = self.run_rules(defence_line='e9', confirm_r=1., proof_targets=(.5,))
            self.assertEqual([x[0] for x in fills(held.trades[0])], ['entry'])
            self.lines['e9'][4:] = 107.
            out = self.run_rules(defence_line='e9', confirm_r=1., proof_targets=(.5,))
        self.assertEqual(fills(out.trades[0])[-1][:2], ('defence', DAYS[5]))

    def test_open_position_reports_what_waits_for_the_next_open(self):
        self.flat(2, 106.)
        self.lines['e9'][8] = 110.
        run = self.run_rules(track=dict(positions=[]), close_trail='e9', confirm_r=1., confirmed_stop='entry_low')
        held, = run.track['positions']
        self.assertEqual(held['stop_in_force'], 98.)
        self.assertEqual(held['exit_pending'], [dict(why='trail', fraction=1., at='next_open')])
        self.assertEqual(run.trades[0]['why'], 'end')


class StageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rng = np.random.default_rng(11)
        n, m = 260, 18
        shared = rng.normal(0, .02, (n, 1))
        moves = np.where(np.arange(m) < 8, shared + rng.normal(0, .006, (n, m)), rng.normal(0, .03, (n, m)))
        close = 20 * np.cumprod(1 + moves, axis=0)
        opening = close * (1 + rng.normal(0, .004, close.shape))
        high = np.maximum(close, opening) * (1 + rng.uniform(.001, .03, close.shape))
        low = np.minimum(close, opening) * (1 - rng.uniform(.001, .03, close.shape))
        for value in (close, opening, high, low):
            value[:30, 3] = np.nan                                  # a listing
            value[100:104, 5] = np.nan                              # a halt
        volume = np.full(close.shape, 2e6)
        cls.panel = dict(days=np.busday_offset('2024-01-02', np.arange(n)).astype(str),
                         codes=np.array([f'US.{j:03d}' for j in range(m)]),
                         **{k: v.astype(np.float32) for k, v in dict(
                             open=opening, high=high, low=low, close=close, raw_close=close, volume=volume,
                             turnover=volume * np.nan_to_num(close, nan=20.)).items()})
        cls.scores = stage.panel_stages(cls.panel)

    def test_chan_points_match_the_reference(self):
        from studies.trend_breakout.chan import chan_stock
        for j in range(18):
            h, l = (self.panel[k][:, j].astype(float) for k in ('high', 'low'))
            buy3, _, buy2, _, cap, support = chan_stock(h, l, lookback=52, min_gap=4)
            for ours, theirs in zip(features.chan_points(h, l), (buy3, buy2, cap, support)):
                np.testing.assert_array_equal(ours, theirs)

    def test_stock_and_theme_equal_the_lab_implementation(self):
        """The lab twin (studies/martin_luk/twin_v5.py build_regime, removed in M2) gave exactly these scores on this
        panel: the comparison ran at ce6a2003 / bacd5ab9, where the lab still existed; on the frozen release the
        two agree cell for cell (m1c/stages_parity.py)."""
        import hashlib
        digest = hashlib.sha256(np.ascontiguousarray(self.scores.stock).tobytes()
                                + np.ascontiguousarray(self.scores.theme).tobytes()).hexdigest()
        self.assertEqual(digest, '8f378a09c1767af3b41e0d4de774d72ac5f7a308354222562500b4b4f78a9a08')
        self.assertTrue(np.any(self.scores.theme != self.scores.stock))

    def test_no_future_bar_reaches_a_score(self):
        for cut in (120, 259):
            part = stage.panel_stages({k: v if k == 'codes' else v[:cut] for k, v in self.panel.items()})
            for name in ('market', 'index_tier', 'theme', 'stock'):
                np.testing.assert_array_equal(getattr(part, name), getattr(self.scores, name)[:cut], name)

    def test_market_is_the_panels_own_index(self):
        self.assertTrue(np.isfinite(self.scores.market[80:]).all())
        self.assertLessEqual(int(self.scores.index_tier.max()), 1)
        falling = dict(self.panel)
        for key in ('open', 'high', 'low', 'close'):
            falling[key] = self.panel[key].copy()
            falling[key][-30:] *= np.linspace(1., .5, 30, dtype=np.float32)[:, None]
        self.assertEqual(int(stage.panel_stages(falling).index_tier[-1]), 1)

    def test_winner_trim_signals_read_bars_through_the_day(self):
        from studies.trader_screens.screens import Feat
        full = features.winner_trim_signals(Feat(self.panel, 'us'))
        cut = features.winner_trim_signals(
            Feat({k: v if k == 'codes' else v[:150] for k, v in self.panel.items()}, 'us'))
        for a, b in zip(full, cut):
            np.testing.assert_array_equal(a[:150], b)


class FullStackTests(unittest.TestCase):
    """Every mechanism at once on random bars, checked by the gate's own independent bookkeeping."""

    @classmethod
    def setUpClass(cls):
        rng = np.random.default_rng(23)
        n, m = 170, 24
        close = 50 * np.cumprod(1 + rng.normal(.004, .035, (n, m)), axis=0)
        opening = np.vstack([close[:1], close[:-1] * (1 + rng.normal(0, .01, (n - 1, m)))])
        high = np.maximum(opening, close) * (1 + rng.uniform(0, .03, (n, m)))
        low = np.minimum(opening, close) * (1 - rng.uniform(0, .03, (n, m)))
        cls.score = rng.random((n + 1, m))
        cls.volume = rng.uniform(1e6, 9e6, (n, m))
        cls.px = dict(dates=np.busday_offset('2024-01-02', np.arange(n)).astype(str),
                      codes=np.array([f'US.{j:02d}' for j in range(m)]), open=opening, high=high, low=low, close=close)
        cls.rules = free(trial_weight=.15, risk=.005, resting='funded_prefix', max_gross=2.8, max_position=.3,
                         max_open=15, max_new_all=5, gross_cost=True, strict_batch_gross=True, buy_cost=.0005,
                         sell_cost=.0005, margin_rate=.07, confirm_r=1., confirmed_stop='entry_low', proof_targets=(.3,),
                         stale_days=5, close_trail='e9', close_trail_wide='e21', winner_trim_r=3.,
                         winner_trims=('climax', 'extended'), defence_line='e9', next_open_actions=('trim', 'exit'),
                         exposure=dict(XP.MW_B, index='tier'))

    def run_to(self, n=None, change=None):
        px = {k: v.copy() if k == 'codes' else v[:n].copy() for k, v in self.px.items()}
        volume = self.volume[:n].copy()
        if change:
            change(px, volume)
        o, h, l, c = (px[k] for k in ('open', 'high', 'low', 'close'))
        rests = [[]]
        for p in range(len(c)):                                     # the book of p + 1 reads bars through p
            names = np.argsort(self.score[p + 1])[:7]
            rests.append([(float(self.score[p + 1, j]), int(j), 1, float(h[p, j]), float(l[p, j]), 'rest')
                          for j in names if l[p, j] < h[p, j]])
        px['resting_orders'] = rests
        e9, e21 = features.ema_rows(c, 9), features.ema_rows(c, 21)
        index = c.mean(axis=1)
        lines = dict(e9=e9, e21=e21, climax=volume > 7e6, extended=c > e9 * 1.06,
                     tier=(index < features.ema_rows(index[:, None], 20)[:, 0]).astype(np.int8))
        audit = ExecutionAudit(ALL_PHASES)
        track = dict(fill_gross=[], phases=[], pending_orders=[], positions=[], budgets=[])
        curve, dates, trades = Y.simulate(px, lines, self.rules, book(px), px['dates'][0], px['dates'][-1],
                                          audit=True, track=track, execution_audit=audit)
        return SimpleNamespace(px=px, curve=curve, dates=dates, trades=trades, audit=audit, track=track)

    def events(self, run, d, phases=('open', 'intraday', 'close')):
        day = str(run.px['dates'][d])
        return [tuple(x.values()) for x in run.track['phases'] if x['day'] == day and x['phase'] in phases]

    def test_cash_gross_prices_and_phases_reconcile(self):
        run = self.run_to()
        whys = {e['action'] for t in run.trades for e in t['executions']}
        for action in ('entry', 'add', 'stop_day0', 'stop', 'trail'):
            self.assertIn(action, whys)
        I.executions_in_range(run.px, run.trades)
        ceilings = {x['day']: x for x in run.track['budgets']}

        def ceiling(d, phase, trade, fill):
            return ceilings[str(run.px['dates'][d])]['add_gross' if fill['action'] == 'add' else 'entry_gross']
        I.audit_capital(run.px, self.rules, run.curve, run.dates, run.trades, run.audit, run.track, ceiling)

    def test_prefix_is_exact_and_lists_the_orders_that_came_to_rest(self):
        full = self.run_to()
        for cut in (90, 121, 150):
            short = self.run_to(cut)
            np.testing.assert_array_equal(short.curve, full.curve[:cut])
            day = str(full.px['dates'][cut - 1])
            self.assertEqual(short.track['phases'], [x for x in full.track['phases'] if x['day'] <= day])
            pending = {o['code']: o for o in short.track['pending_orders']}
            for x in full.track['phases']:
                if x['action'] == 'entry' and x['day'] == str(full.px['dates'][cut]):
                    self.assertGreaterEqual(x['price'], pending[x['code']]['price'])

    def test_the_days_own_bar_reaches_only_its_phase(self):
        base = self.run_to()
        for d in range(60, 170, 7):
            def later(px, volume):
                px['high'][d] *= 1.04
                px['low'][d] *= .96
                volume[d] *= 3

            def at_close(px, volume):
                px['close'][d] = .3 * px['low'][d] + .7 * px['high'][d]
                volume[d] *= 3

            changed = self.run_to(change=later)
            np.testing.assert_array_equal(changed.curve[:d], base.curve[:d])
            self.assertEqual(self.events(changed, d, ('open',)), self.events(base, d, ('open',)))
            changed = self.run_to(change=at_close)
            self.assertEqual(self.events(changed, d, ('open', 'intraday')), self.events(base, d, ('open', 'intraday')))


class AuditFixTests(unittest.TestCase):
    """M1 blind-audit regressions (Codex, efbfed70)."""

    def test_open_batch_ignores_the_days_close_through_registered_risk_scales(self):
        from studies.trader_replication.study import BurstStudy, with_next_session
        bars = I.board_panel()
        d = 270
        for name, st in (('idxhalf20', Plain()), ('lighthalf', BurstStudy())):
            changed = {k: v.copy() if hasattr(v, 'copy') else v for k, v in bars.items()}
            changed['close'][d] *= .8
            for panel in (bars, changed):
                A = I.array_view(panel, 'us')
                row = st.named(A, None, name)[d]
                if panel is bars:
                    base = row
                np.testing.assert_array_equal(row, base, name)      # row d is known before session d opens
        px = market()
        rows = book(px, (1, (0, 0, 1, 100., 98., 'go', None)))
        scale = np.ones(6)
        scale[1] = .5                                               # as of the prior close
        shares = []
        for close in (99.5, 101.):
            px['close'][1, 0] = close
            run = replay(px, free(risk_scale='s'), rows, {'s': scale})
            shares.append(run.trades[0]['executions'][0]['shares'])
        self.assertEqual(shares[0], shares[1])

    def test_open_batch_ignores_the_days_rank(self):
        px = market()
        rows = book(px, (1, (0, 0, 1, 100., 95., 'go', None)), (1, (0, 1, 1, 100., 95., 'go', None)))
        picks = []
        for today in ([1., 2., 0.], [2., 1., 0.]):
            px['entry_rank'] = np.array([[0., 0., 0.], today, *[[0., 0., 0.]] * 4])
            px['entry_rank'][0] = [1., 2., 0.]                      # the prior close's rank
            picks.append([t['code'] for t in replay(px, free(max_open=1), rows).trades])
        self.assertEqual(picks, [['US.A'], ['US.A']])

    def test_declared_intraday_at_the_open_price_stays_intraday(self):
        px = market()
        bar(px, 1, 0, 100., 103., 99., 102.)
        rows = book(px, (1, (0, 0, 1, 100., 98., 'touch', None)))
        run = replay(px, free(intraday_kinds=(), phase_by_kind={'touch': 'intraday'}), rows,
                     track=dict(phases=[], fill_gross=[]))
        self.assertEqual(run.audit.decisions[0].fill.phase, 'intraday')
        self.assertEqual(run.track['phases'][0]['phase'], 'intraday')
        self.assertEqual(run.track['fill_gross'][0]['at'], 'intraday')
        self.assertEqual(run.trades[0]['why'], 'end')               # no stop at 98 inside 99 .. 103

    def test_placebo_keeps_the_funded_prefix_reservation(self):
        px = market()
        bar(px, 1, 0, 100., 101., 99., 100.5)
        px['resting_orders'] = [[], [(0., 0, 1, 100., 96., 'rest')], [], [], [], [], []]
        pool = np.zeros((6, 3), bool)
        pool[:, 0] = True
        px['kind_pools'] = {'rest': pool}
        rules = free(resting='funded_prefix', risk=.01, buy_cost=.002, sell_cost=.002)   # sized by the reservation

        def notional(**options):
            run = replay(px, rules, **options)
            entry = run.trades[0]['executions'][0]
            return entry['shares'] * entry['price']
        live = notional()
        self.assertLess(live, .25)                                  # the risk at the stop with fees: .2277, not .25
        self.assertEqual(notional(placebo=np.random.default_rng(1)), live)

    def test_next_open_entry_waits_for_the_next_valid_open(self):
        px = market()
        px['open'][2, 0] = np.nan
        bar(px, 3, 0, 101., 102., 100., 101.)
        rows = book(px, (1, (0, 0, 1, 100., 95., 'at_close', None)))
        run = replay(px, free(next_open_actions=('entry',)), rows)
        self.assertEqual(fills(run.trades[0])[0], ('entry', DAYS[3], 101.))

    def test_next_open_add_and_exit_wait_too(self):
        px = market()
        bar(px, 2, 0, 103., 104., 102., 103.)
        px['open'][3, 0] = np.nan
        bar(px, 4, 0, 104., 105., 103., 104.)
        out = np.zeros((6, 3), bool)
        out[4, 0] = True
        px['open'][5, 0] = np.nan
        rows = book(px, (1, (0, 0, 1, 100., 98., 'at_close', None)))
        run = replay(px, free(add_r=1., add_frac=.5, exit_signal='out', next_open_actions=('add', 'exit')), rows,
                     {'out': out}, end=DAYS[5])
        self.assertEqual([x[:2] for x in fills(run.trades[0])], [('entry', DAYS[1]), ('add', DAYS[4])])
        held, = replay(px, free(add_r=1., add_frac=.5, exit_signal='out', next_open_actions=('add', 'exit')),
                       rows, {'out': out}, end=DAYS[5], track=dict(positions=[])).track['positions']
        self.assertEqual(held['exit_pending'][0]['at'], 'next_open')

    def test_deferred_add_at_the_open_takes_the_signal_days_low(self):
        px = market()
        bar(px, 1, 0, 100., 101., 99., 100.)
        bar(px, 2, 0, 102., 104., 101., 103.)                       # the add signal: its low is 101
        px['open'][3, 0] = np.nan
        bar(px, 4, 0, 104., 106., 101.5, 105.)                      # the open fills it; the day's low comes later
        sig = np.zeros((6, 3), bool)
        sig[2, 0] = True
        rows = book(px, (1, (0, 0, 1, 100., 95., 'at_close', None)))
        run = replay(px, free(add_signal='sig', add_signal_stop='low', next_open_actions=('add',)), rows, {'sig': sig},
                     end=DAYS[4])
        self.assertEqual([x[:2] for x in fills(run.trades[0])], [('entry', DAYS[1]), ('add', DAYS[4])])
        self.assertEqual(run.trades[0]['why'], 'end')               # the stop is 101, not that day's own 101.5 ...
        bar(px, 5, 0, 103., 104., 100.8, 101.)
        run = replay(px, free(add_signal='sig', add_signal_stop='low', next_open_actions=('add',)), rows, {'sig': sig})
        self.assertEqual(fills(run.trades[0])[-1], ('stop', DAYS[5], 101.))     # ... and holds from the next bar

    def gapped_add(self, opening, **options):
        px = market()
        bar(px, 1, 0, 100., 101., 99., 100.)
        bar(px, 2, 0, 102., 104., 101., 103.)                       # the add signal: its low is 101
        px['open'][3, 0] = np.nan
        bar(px, 4, 0, opening, max(opening, 100.), 98., 99.5)       # resumes under the signal day's low
        sig = np.zeros((6, 3), bool)
        sig[2, 0] = True
        rows = book(px, (1, (0, 0, 1, 100., 95., 'at_close', None)))
        rules = free(**dict(dict(add_signal='sig', add_signal_stop='low', next_open_actions=('add',)), **options))
        run = replay(px, rules, rows, {'sig': sig}, end=DAYS[4])
        I.executions_in_range(px, run.trades)
        return run.trades[0]

    def test_deferred_add_is_cancelled_by_an_open_through_its_stop(self):
        for opening in (99., 101.):                                 # under the stop it would set, and at it
            with self.subTest(opening=opening):
                trade = self.gapped_add(opening)
                self.assertEqual([x[0] for x in fills(trade)], ['entry'])
                self.assertEqual(trade['why'], 'end')               # kept on its own stop, 95
                self.assertEqual(trade['state']['stop'], 95.)

    def test_deferred_r_add_is_cancelled_when_the_open_is_at_its_new_stop(self):
        px = market()
        bar(px, 1, 0, 100., 101., 99., 100.)
        bar(px, 2, 0, 106., 107., 105., 106.)                       # a 1R close: add at the next open, stop to 100
        px['open'][3, 0] = np.nan
        bar(px, 4, 0, 100., 101., 98., 99.)
        rows = book(px, (1, (0, 0, 1, 100., 95., 'at_close', None)))
        run = replay(px, free(add_r=1., next_open_actions=('add',)), rows, end=DAYS[4])
        I.executions_in_range(px, run.trades)
        self.assertEqual([x[0] for x in fills(run.trades[0])], ['entry'])

    def test_deferred_entry_keeps_the_close_it_was_confirmed_on(self):
        px = market()
        px['open'][2:4, 0] = np.nan
        bar(px, 4, 0, 101., 102., 100., 101.)
        rows = book(px, (1, (0, 0, 1, 100., 95., 'at_close', None)))
        run = replay(px, free(next_open_actions=('entry',)), rows)
        decision = run.audit.decisions[0]
        self.assertEqual((decision.known.session, decision.order.session, decision.fill.session), (1, 1, 4))
        self.assertEqual((decision.known.phase, decision.fill.phase), ('close', 'open'))

    def test_capital_trace_states_the_declared_phase(self):
        px = market()
        bar(px, 1, 0, 100., 103., 99., 102.)
        rows = book(px, (1, (0, 0, 1, 100., 98., 'touch', None)))
        track = dict(entry_attempts=[], capital_trace=[])
        replay(px, free(intraday_kinds=(), phase_by_kind={'touch': 'intraday'}), rows, track=track)
        self.assertEqual(track['entry_attempts'][0]['phase'], 'intraday')

    def test_provisional_lists_no_reserved_orders(self):
        from studies.trader_replication import panels
        cfg = dict(IntentTests.CFG, rule_opts=dict(trail='ema10', trims=[], resting='funded_prefix', trial_weight=.1))
        bars = I.board_panel()
        A = I.array_view(bars, 'us')
        n = len(A['days'])
        A['resting_orders'] = [[] for _ in range(n)] + [[(0., 0, 1, float(A['high'][-1, 0]) * 1.01,
                                                          float(A['low'][-1, 0]), 'rest')]]
        registered = SimpleNamespace(id='plain', name='Plain', version='test', status='research', label='test',
                                     study=Plain(), config=cfg, strategy={}, freeze='2025-12-31', registered='',
                                     comparison=None)
        with mock.patch.object(runner, 'reference', return_value=None):
            full = runner.run(registered, 'us', 'frozen', 1, dict(A))
            self.assertEqual([o['status'] for o in full['pending_orders']], ['reserved'])
            with mock.patch.object(panels.load, 'provisional', True, create=True):
                early = runner.run(registered, 'us', 'frozen', 1, dict(A))
        self.assertEqual(early['pending_orders'], [])
        self.assertFalse(early['pending_scope']['listed'])


class Plain(study.SetupStudy):
    id = name = 'plain'
    market_ok = lambda self, A, cfg: None

    def short_setups(self, A, sc):
        F = A['F']
        armed = study.lag(F.c > 0)
        return dict(line=dict(armed=armed, level=study.lag(F.h))), armed


class IntentTests(unittest.TestCase):
    CFG = dict(setups=['pb_c'], entry='causal_stop', priority='turnover', stop_ref='l1', max_stop=.08, stop_min=.01,
               pool=dict(turnover=1e6, adr=0., above50=False), max_new=3,
               rule_opts=dict(trail='ema10', trims=[]))

    @classmethod
    def setUpClass(cls):
        cls.bars = I.board_panel()

    def test_tonights_list_is_tomorrows_armed_row(self):
        st, seen = Plain(), 0
        full = I.array_view(self.bars, 'us')
        entries = st.build(full, self.CFG)[0]
        armed, pivot = full['v5']['pb_c']['armed'], full['v5']['pb_c']['pivot']
        for d in range(250, 285):
            cut = I.array_view(I.prefix(self.bars, self.bars['days'][d - 1]), 'us')
            orders, _ = st.next_orders(study.with_next_session(cut), self.CFG)
            got = {o['code']: o for o in orders}
            self.assertEqual(set(got), {str(full['codes'][j]) for j in np.flatnonzero(armed[d])}, d)
            for j in np.flatnonzero(armed[d]):
                self.assertAlmostEqual(got[str(full['codes'][j])]['price'], float(pivot[d, j]))
            for e in entries[d]:
                self.assertIn(str(full['codes'][e[1]]), got)
                if e[3] == got[str(full['codes'][e[1]])]['price']:
                    self.assertAlmostEqual(e[4], got[str(full['codes'][e[1]])]['stop'])
            seen += len(orders)
        self.assertGreater(seen, 0)

    def test_reservation_keeps_the_top_n(self):
        st = Plain()
        cfg = dict(self.CFG, orders=1)
        for d in range(250, 285):
            cut = I.array_view(I.prefix(self.bars, self.bars['days'][d - 1]), 'us')
            orders, _ = st.next_orders(study.with_next_session(cut), cfg)
            self.assertLessEqual(len(orders), 1)
            self.assertTrue(all(o['status'] == 'reserved' for o in orders))

    def test_short_levels_rest_with_their_stop(self):
        from studies.trader_replication import shorts
        cfg = dict(self.CFG, short=dict(stop_w=.03, open_first=True))
        A = I.array_view(self.bars, 'us')
        orders, _ = shorts.wrap(Plain()).next_orders(study.with_next_session(A), cfg)
        sold = {o['code']: o for o in orders if o['side'] < 0}
        self.assertEqual(len(sold), 12)
        first = sold[str(A['codes'][0])]
        self.assertEqual(first['price'], float(A['high'][-1, 0]))
        self.assertAlmostEqual(first['stop'], first['price'] * 1.03)

    def test_runner_states_intents_and_places_nothing(self):
        from studies.trader_replication import systems
        st = Plain()
        registered = SimpleNamespace(id='plain', name='Plain', version='test', status='research', label='test',
                                     study=st, config=self.CFG, strategy={}, freeze='2025-12-31', registered='',
                                     comparison=None)
        A = I.array_view(self.bars, 'us')
        expected, _ = st.next_orders(study.with_next_session(I.array_view(self.bars, 'us')), self.CFG)
        with mock.patch.object(runner, 'reference', return_value=None):
            out = runner.run(registered, 'us', 'frozen', 5, A)
        self.assertEqual(systems.START, '2024-01-02')
        self.assertEqual([o['code'] for o in out['pending_orders']], [o['code'] for o in expected])
        self.assertTrue(out['pending_scope']['listed'])
        self.assertEqual(len(out['exposure_path']), 5)
        self.assertIn('gross_today', out['account'])
        for held in out['holdings']:
            self.assertIsNotNone(held['stop_in_force'])
            self.assertEqual(held['stop_in_force'], held['stop'])
        for fill in out['buys'] + out['sells']:
            self.assertIn(fill['stage'], ('open', 'intraday', 'close'))
        json.dumps({k: out[k] for k in ('pending_orders', 'pending_scope', 'exposure_path')})
        with mock.patch.object(runner, 'reference', return_value=None):
            quick = runner.run(registered, 'us', 'frozen', 5, I.array_view(self.bars, 'us'), pending=False)
        self.assertEqual((quick['pending_orders'], quick['pending_scope']['listed']), ([], False))
        self.assertEqual(quick['holdings'], out['holdings'])
        from studies.trader_screens import intraday
        with intraday.shared(self.bars, 'us'), mock.patch.object(runner, 'reference', return_value=None):
            early = runner.run(registered, 'us', 'frozen', 5, I.array_view(self.bars, 'us'))
        self.assertFalse(early['pending_scope']['listed'])          # the provisional pre-close panel
        source = inspect.getsource(runner)
        for word in ('place_order', 'OpenSecTradeContext', 'from custody', 'import custody'):
            self.assertNotIn(word, source)


if __name__ == '__main__':
    unittest.main()
