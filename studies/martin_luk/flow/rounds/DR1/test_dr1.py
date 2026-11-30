"""Check prior-close gating, long fill phases and the inherited short clock."""
import sys
from unittest import SkipTest, TestCase

import numpy as np

from studies.martin_luk.flow.rounds.RG1.lights import market_rows
from studies.trader_replication.system import Rules

from . import run, shorts


class DeepRedTest(TestCase):
    def test_only_deep_red_changes_long_opens(self):
        days = ['2025-03-03', '2025-03-04', '2025-03-05']
        closes = np.array([[10., 10., 10., 10.], [11., 9., 9., 9.], [99., 99., 99., 99.]])
        below = {name: [False, True, False] for name in ('QQQ', 'IWM')}
        market = dict(market_rows(days, closes, below, [1, 2]))
        self.assertEqual(market[2]['cutoff'], days[1])
        self.assertEqual(market[2]['breadth'], .25)
        self.assertFalse(run.deep_red(dict(index_below=2, breadth=.30)))
        self.assertFalse(run.deep_red(dict(index_below=1, breadth=.20)))
        gate = run.Gate('R-idx', days, below, market=market)
        rules = Rules(max_gross=2.8, max_new_long=5, max_new_all=5)
        self.assertEqual(gate.start(1, [], rules), rules)
        gated = gate.start(2, [], rules)
        self.assertEqual((gated.max_new_long, gated.max_new_all, gated.max_gross), (0, 0, 1.))
        closes[-1] = 1
        below['QQQ'][-1] = True
        self.assertEqual(dict(market_rows(days, closes, below, [1, 2])), market)

    def test_selection_guard_blocks_holdout(self):
        guard = sys.modules['sitecustomize']
        holdout = next(path for path in guard.protected if path.name == '2026.json')
        with self.assertRaisesRegex(SkipTest, 'selection-only guard'):
            holdout.open('rb')


class ExecutionTest(TestCase):
    def test_kpre_open_marks_exclude_intraday_fills(self):
        prior, day = '2025-03-03', '2025-03-04'
        panel = dict(open=np.array([[10., 20., 30.], [10.5, 20., 30.]]),
                     close=np.array([[11., 21., 31.], [11., 22., 31.]]),
                     low=np.array([[9., 19., 29.], [9., 19., 29.]]),
                     high=np.array([[12., 23., 32.], [12., 23., 32.]]))
        context = dict(ci={'US.A': 0, 'US.B': 1, 'US.C': 2}, di={prior: 0, day: 1})

        def execution(time, action, price):
            return dict(time=time, action=action, price=price, shares=.01)

        trades = [dict(side=1, code='US.A', executions=[
            execution(prior, 'entry', 10.), execution(day, 'stop', 9.5)])]
        entries = [dict(day=prior, code='US.A', phase='open')]
        for code, phase, price in (('US.B', 'intraday', 21.), ('US.C', 'open', 30.)):
            trades.append(dict(side=1, code=code, executions=[execution(day, 'entry', price)]))
            entries.append(dict(day=day, code=code, phase=phase))
        tape = dict(trades=trades, entries=entries, margin=0.,
                    curve=dict(days=[prior, day], equity=[1.01, 1.015]),
                    gate=[dict(gross_close=.11/1.01, entries=1, max_new=5),
                          dict(gross_close=.53/1.015, entries=2, max_new=5)])
        _, marks = shorts.long_marks(tape, panel, context, dict(buy_cost=0., sell_cost=0., margin_rate=0.))
        self.assertEqual(set(marks[1]), {0, 2})
        self.assertAlmostEqual(marks[1][0], .105)
        self.assertAlmostEqual(marks[2], 1.005)
        self.assertEqual(marks[3], {1: .22, 2: .31})

    def test_only_a_close_over_anchor_triggers_next_open_full_cover(self):
        days = ['2025-03-03', '2025-03-04', '2025-03-05', '2025-03-06']
        panel = dict(open=np.array([[9.], [9.], [8.], [11.]]),
                     close=np.array([[9.], [9.], [10.5], [11.]]),
                     high=np.array([[10.], [10.2], [11.], [12.]]),
                     low=np.array([[8.], [8.], [7.], [10.]]))
        context = dict(days=days, di={day: d for d, day in enumerate(days)}, codes=['US.A'], ci={'US.A': 0})
        long = [(d, {}, 1., {}, 1., 0) for d in range(1, len(days))]
        settings = dict(buy_cost=.0005, sell_cost=.0005, borrow_rate=.03, max_gross=1.)
        orders = {1: [(0, 10.)]}
        trades, curve, audit, fee = shorts.replay('DR-b', panel, context, long, orders, settings)
        trade, = trades
        self.assertEqual([e['action'] for e in trade['executions']],
                         ['entry', 'short_half_open', 'short_close_stop'])
        self.assertEqual(trade['executions'][-1]['signal_day'], days[2])
        self.assertEqual(trade['executions'][-1]['price'], 11.)
        tape = dict(trades=trades, curve=dict(days=days[1:], equity=curve), short_audit=audit, short_end_fee=fee)
        long_tape = dict(trades=[], curve=dict(equity=[1.] * 3))
        verified = shorts.audit(dict(variant='DR-b', settings=settings), tape, long_tape,
                                panel, context, {1}, orders)
        self.assertEqual(verified['intraday_only_touch_days'], 1)

    def test_reserves_long_slots_with_a_four_short_cap(self):
        self.assertEqual(shorts.short_room(4, 0, 0), 4)
        self.assertEqual(shorts.short_room(4, 0, 4), 0)
        self.assertEqual(shorts.short_room(9, 0, 0), 1)
        self.assertEqual(shorts.book.MAX_SHORT_NEW, 2)
